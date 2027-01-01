#!/usr/bin/env python3
"""work_queue.py: a finishing worker gets the next fitting item at once; Mac-only items never go to the server; an
idle slot beside a fitting item is a finding with the fix applied; ready/blocked waits name a human-only step.
Replays 2026-12-10: remote workers sat at 'done' for hours while items were queued."""
import argparse
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import github_fake  # noqa: E402
import herdr_fake  # noqa: E402
herdr_fake.quiet()  # its prompt events start no background reader

HERE = Path(__file__).resolve().parent
SOURCE = HERE / 'work_queue.py'
_T = Path(tempfile.mkdtemp())
os.environ.update(AGENT_MACHINE_REGISTRY=str(_T / 'machines.json'), AGENT_OBLIGATION_EVENTS=str(_T / 'ev.jsonl'))
# The fixtures hold codex logins: a launching chat's native provider marker (CLAUDECODE inside Claude Code) must
# not pick the queue's agent.
for _name in ('CLAUDECODE', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'AGENT_MODEL_PROVIDER'):
    os.environ.pop(_name, None)
os.environ['AGENT_ADMISSION_PACING'] = 'off'
os.environ['AGENT_SEATS'] = '[]'  # no case reads the live fleet's roles
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location('work_queue', SOURCE)
wq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wq)

MAC = {'state': 'ready', 'name': 'mac', 'local': True, 'boundary': 'personal', 'audit': {'os': 'macos', 'capabilities': {'ios-simulator': True}}}
BOX = {'state': 'ready', 'name': 'box', 'local': False, 'boundary': 'work', 'audit': {'os': 'linux'}}
MACHINES = {'mac': MAC, 'box': BOX}


for m in MACHINES.values():
    m['subscriptions'] = [{'agent': 'codex', 'boundary': 'work'}]
    m['audit']['hardware'] = {'cores': 8, 'ram_gib': 32}
LOAD = {'load_per_core': .1, 'cpu_idle_percent': 90, 'mem_available_gib': 24,
        'agents': 0, 'swap_io_mib_s': 0, 'ram_gib': 32, 'cores': 8}
(_T / 'load.json').write_text(json.dumps({'mac': {'load': dict(LOAD, load_per_core=.4, memory_pressure_level=1)},
                                          'box': {'load': LOAD}}))
os.environ.update(AGENT_ALLOCATOR_PROBE_FIXTURE=str(_T / 'load.json'),
                  AGENT_SUBSCRIPTIONS_FILE=str(_T / 'subs.json'), AGENT_ORCHESTRATOR_LOG=str(_T / 'events.jsonl'))
fakebin = _T / 'bin'
fakebin.mkdir()
for command in ('hc', 'gh', 'ssh'):
    fake = fakebin / command
    fake.write_text('#!/bin/sh\nexit 1\n')
    fake.chmod(0o755)
os.environ['PATH'] = str(fakebin) + os.pathsep + os.environ['PATH']
os.environ['AGENT_HOME'] = str(_T)
def row(label, priority='normal', where='any', at=0, state='queued', owner=None, boundary='work'):
    return {'label': label, 'state': state, 'priority': priority, 'machine': None, 'worker': None, 'at': at,
            'brief': 'Simon: "%s"' % label, 'owner': owner, 'where': where, 'boundary': boundary}


class Pause(unittest.TestCase):
    """24 Dec 2026: every row was held by hand during a repair; a hook then ordered `check --apply`, which added five
    new rows that could start."""

    def setUp(self):
        self.addCleanup(wq.pause_path().unlink, missing_ok=True)
        self.told, self.everywhere = [], wq.on_every_machine
        others = patch.object(wq, 'on_every_machine', side_effect=lambda *words: self.told.append(words) or [])
        others.start()
        self.addCleanup(others.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('HC_TERMINAL_ID', None)  # a person's shell; the cases below that speak as an agent set it

    def run_cmd(self, *argv):
        with io.StringIO() as out, wq.redirect_stdout(out):
            return wq.main(list(argv)), out.getvalue()

    def test_a_pause_stands_with_its_reason_and_whatever_else_it_says(self):
        with patch.dict(os.environ, HC_TERMINAL_ID='t9'):
            self.assertEqual(self.run_cmd('pause', 'two go first', '--protects', 'the site build', '--lets', 'every other machine', '--hours', '30')[0], 0)
            said = 'two go first; protects the site build; goes on: every other machine'
            self.assertIn('by t9: ' + said, wq.paused())
            self.assertEqual(self.told[-1], ('pause', '--hours', '30.0', said))

    def test_a_pause_stops_every_path_that_starts_work_and_says_why(self):
        import argparse
        rows = [row('ship the export')]
        chat = _T / 'chat.jsonl'
        chat.write_text('work_queue.py')
        wq.write(rows, {})
        event = argparse.Namespace(root=str(_T), session='s', event_id=None)
        prompt = lambda text: wq.hook({'hook_event_name': 'UserPromptSubmit', 'prompt': text, 'cwd': str(_T), 'session_id': text, 'transcript_path': str(chat)})
        with patch('worker_launch.repo_boundary', return_value='work'), patch('worker_launch.launch') as launch, \
                patch('worker_liveness.hc_json', return_value={}), patch.object(wq, 'open_prs', return_value=[]), \
                patch.object(wq, 'project_key', return_value='key'), \
                patch('session_rotate.restart_running', return_value=False), patch('subscription_balance.load_subs', return_value=[]), \
                patch('quota_resume.soft_stop', return_value=False), patch.object(wq.alloc, 'kick_cleanup') as kick, \
                patch.dict(os.environ, AGENT_DELEGATED_WORKER='0'):  # a worker's shell gets no queue lines
            self.assertIn('check --apply', prompt('hello'))
            self.assertEqual(self.run_cmd('pause', 'the clock repair', '--hours', '1')[0], 0)
            self.assertIn('the clock repair', wq.take_next(copy_rows(rows), {}, 'mac')[1])
            self.assertIn('the clock repair', wq.reconcile_event(event)['held'])
            self.assertEqual(self.run_cmd('launch', '--claim', 'x')[0], 75)
            self.assertNotIn('QUEUE NEXT', prompt('hello again'))
            wake = prompt('SESSION WAKE [s]: reconcile workers')
            self.assertIn('the clock repair', wake)
            self.assertNotIn('check --apply', wake)
            before = wq.alloc.parked_path().read_text()
            self.assertIn('PAUSED', self.run_cmd('check', '--apply', '--root', str(_T))[1])
            self.assertEqual(wq.alloc.parked_path().read_text(), before)
            launch.assert_not_called()
            kick.assert_called_once_with('Wake')  # 24 Dec 2026: the pause also stopped every machine's cleanup pass
            self.run_cmd('check', '--root', str(_T))
            kick.assert_called_once()
            self.assertEqual(self.run_cmd('resume')[0], 0)
            self.assertIn('check --apply', prompt('hello once more'))

    def test_a_closed_ask_takes_its_row_along_in_a_pause_and_nothing_else_moves(self):
        """30 Dec 2026: a pause stops starts, but it also kept the rows of asks closed long ago."""
        base = dict(at=1, cwd=str(_T))
        rows = [dict(row('ob shut'), **base), dict(row('ob open'), **base), dict(row('merge-100'), **base),
                dict(row('ob shut', state='running'), **base, worker='box/t1', to='box', started_at=1), dict(row('ob shut'), at=1, cwd='/p/third')]
        with patch('obligations.collect', return_value=([], None)), patch('obligations.pr_states', return_value={'100': 'MERGED'}), \
                patch('obligations.settled', return_value=({'shut': 'obligation closed'}, {})), patch.object(wq, 'open_prs', return_value=[]), \
                patch('worker_liveness.hc_json', return_value={}), patch.object(wq.alloc, 'kick_cleanup'):
            wq.write(rows)
            self.assertEqual(self.run_cmd('pause', 'he looks at the list', '--hours', '1')[0], 0)
            self.run_cmd('check', '--root', str(_T))
            self.assertEqual(wq.alloc.read_parked(), rows)      # a plain look changes nothing
            self.assertIn('1 finished row(s) retired', self.run_cmd('check', '--apply', '--root', str(_T))[1])
            self.assertEqual(wq.alloc.read_parked(), rows[1:])  # no hold, claim or merged row is touched

    def test_a_pause_is_his_only_on_his_own_words(self):
        """28 Dec 2026: an agent's "nothing else runs" left two servers idle; the alarm for that stays quiet for his order alone."""
        self.run_cmd('pause', 'the walkthrough first')
        self.assertRegex(wq.pause_owner(), r'^pause by .+ until \d')
        said = 'please stop everything on the servers tonight'
        with patch('human_record.typed_message', side_effect=lambda words, hours=24: said if words in said else ''):
            for words in ('he said stop everything', 'on the servers tonight please'):
                code, out = self.run_cmd('pause', 'x', '--his-words', words)
                self.assertEqual((code, 'not as his' in out), (0, True))
                self.assertNotEqual(wq.pause_owner(), wq.HIS_PAUSE)
            self.assertEqual(self.run_cmd('pause', 'x', '--his-words', 'stop everything on the servers')[0], 0)
            self.assertEqual(wq.pause_owner(), wq.HIS_PAUSE)
            self.assertEqual(self.told[-1][-1], '--is-his', 'the others get the mark')
            self.assertNotIn('stop everything on the servers', self.told[-1], 'and not his words')
        with patch('decision_owner.typed_by_him', side_effect=lambda words: words), patch('decision_owner.machines', return_value=['box', 'mini']):
            for words in ('keep both servers empty tonight', 'no builds tonight on the servers', 'park all work on the servers tonight'):
                self.assertEqual(self.run_cmd('pause', 'x', '--his-words', words)[0], 0, words)
            for words, why in (("don't stop the builds", 'order no stop'), ('why did you stop all the builds on the servers?', 'order no stop'), ('stop the tests on mini tonight', 'name only mini')):
                code, out = self.run_cmd('pause', 'x', '--his-words', words)
                self.assertEqual((code, why in out, wq.pause_owner() == wq.HIS_PAUSE), (0, True, False), out)

        with patch('decision_owner.typed_by_him', return_value="don't stop all the builds on the servers"):
            code, out = self.run_cmd('pause', 'x', '--his-words', 'stop all the builds on the servers')
            self.assertEqual((code, 'the whole sentence he typed orders no stop' in out), (0, True), out)

    def test_another_machine_can_say_that_a_pause_is_his_and_an_agent_cannot(self):
        with patch.dict(os.environ, HC_TERMINAL_ID='t9'):
            self.run_cmd('pause', 'x', '--is-his', '--here')
        self.assertNotEqual(wq.pause_owner(), wq.HIS_PAUSE)
        with patch.dict(os.environ):
            os.environ.pop('CLAUDECODE', None)
            self.assertEqual(self.run_cmd('pause', 'x', '--is-his', '--here')[0], 0)
        self.assertEqual(wq.pause_owner(), wq.HIS_PAUSE)

    def test_words_not_found_here_name_the_machine_he_types_on(self):
        fleet = {'machines': [{'name': 'box', 'local': True}, {'name': 'home', 'role': 'orchestrator'}]}
        with patch('human_record.typed_message', return_value=''), patch.object(wq.alloc, 'read_registry', return_value=fleet):
            out = self.run_cmd('pause', 'x', '--his-words', 'stop everything now')[1]
        self.assertIn('only the messages of this machine were read, so run it on home', out)
        with patch('human_record.typed_message', return_value='the servers look fine to me today'):
            self.assertIn('these words order no stop', self.run_cmd('pause', 'x', '--his-words', 'the servers look fine')[1])

    def test_a_dry_run_shows_the_pause_and_what_would_start_without_it(self):
        wq.write([dict(row('ship the export'), boundary='work', where='any')], {})
        seen = lambda: [p.read_bytes() for p in (wq.alloc.parked_path(), wq.workers_path())]  # noqa: E731
        with patch.object(wq, 'machines_by_name', return_value=MACHINES), patch.object(wq, 'fleet_loads', side_effect=lambda *a: {'mac': dict(LOAD), 'box': dict(LOAD)}), \
                patch.object(wq, 'agent_terminals', return_value=[]), patch('session_rotate.restart_running', return_value=False), \
                patch('subscription_balance.load_subs', return_value=[]), patch('quota_resume.soft_stop', return_value=False) as limit, \
                patch.object(wq.alloc, 'log_queued_placement') as claimed, patch.object(wq.alloc, 'reserve') as reserved, \
                patch.object(wq, 'read_folders') as looked:
            code, plain = self.run_cmd('next', '--machine', 'mac', '--dry-run')
            looked.assert_called_once()
            self.assertEqual(code, 0)
            self.assertNotIn('pause', plain)
            self.run_cmd('pause', 'the clock repair', '--hours', '1')
            before = seen()
            code, said = self.run_cmd('next', '--machine', 'mac', '--dry-run')
            self.assertEqual(code, 1, 'nothing can start now')
            self.assertTrue(said.startswith('The queue is paused until '), said)
            self.assertTrue(said.endswith('without the pause: ' + plain), said)
            told = json.loads(self.run_cmd('next', '--machine', 'mac', '--dry-run', '--json')[1])
            self.assertEqual((told['row']['label'], 'the clock repair' in told['paused']), ('ship the export', True))
            limit.return_value = True
            code, said = self.run_cmd('next', '--machine', 'mac', '--dry-run')
            self.assertEqual((code, said.strip().split('without the pause: ')[1]), (1, 'held: subscription quota holds queued work'))
            limit.return_value = False
            self.assertEqual(seen(), before)
            claimed.assert_not_called()
            reserved.assert_not_called()
            code, said = self.run_cmd('next', '--machine', 'mac')
            self.assertEqual((code, said.startswith('held: paused until ')), (1, True), 'the command itself starts nothing')
            self.assertEqual(json.loads(before[0]), json.loads(seen()[0]))

    def test_no_line_asks_for_a_start_while_the_queue_is_paused(self):
        import ask_watch
        rows = [row('ship the export')]
        order = dict(id='m1', source='decision', merge_order=True, pr='41', item='merge #41', owner='', since=1, status='pending')
        def lines():
            found, *_ = wq.findings([], {}, machines=MACHINES, work=[('ship the export', 'b', 'w')], active={}, hold=wq.quota_hold())
            owned = wq.bind_live_owners(copy_rows(rows), [{'address': 'box/t4'}], wq.now_ts(), apply=False)
            asks = ask_watch.watch([order], [], {}, 10**6, lambda *_: False, {})[0]
            return found, owned, asks
        with patch.object(wq, 'terminal_for_row', return_value=('box/t4', 'same name')), patch.object(ask_watch, 'pr_facts', return_value=('open', {})), \
                patch('quota_resume.soft_stop', return_value=False):
            before = lines()
            self.run_cmd('pause', 'the clock repair', '--hours', '1')
            after = lines()
        for was, now in zip(before, after):
            self.assertIn('check --apply', ' '.join(was))
            self.assertNotIn('check --apply', ' '.join(now))
            self.assertIn('the clock repair', ' '.join(now))

    def test_a_pause_and_its_end_reach_every_machine_and_name_the_one_they_miss(self):
        """28 Dec 2026: a pause stood on one machine, and a second one had a row of the same queue that it could start."""
        self.run_cmd('pause', "he looks at the list; it's his", '--hours', '2')
        self.run_cmd('resume')
        self.assertEqual(self.told, [('pause', '--hours', '2.0', "he looks at the list; it's his"), ('resume',)])
        self.run_cmd('pause', 'x', '--here')
        self.run_cmd('resume', '--here')
        self.assertEqual(len(self.told), 2, 'a machine that is told tells nobody')
        rows = [{'name': 'me', 'local': True}, {'name': 'one'}, {'name': 'away'}, {'name': 'out'}]
        asked = {}

        def run(argv, **_):
            asked[argv[0]] = argv[1]
            return subprocess.CompletedProcess(argv, 255 if argv[0] == 'away' else 0)
        with patch.object(wq.alloc, 'read_registry', return_value={'machines': rows}), patch.object(wq.alloc, 'is_ruled_out', side_effect=lambda m: m['name'] == 'out'), \
                patch.object(wq.alloc, 'ssh_argv', side_effect=lambda m: [m['name']]), patch.object(wq.subprocess, 'run', side_effect=run):
            missed = self.everywhere('pause', '--hours', '2', "it's his")
        self.assertEqual((missed, sorted(asked)), (['away'], ['away', 'one']))
        self.assertEqual(wq.shlex.split(asked['one'])[2:], ['pause', '--hours', '2', "it's his", '--here'])
        with patch.object(wq, 'on_every_machine', return_value=['away']):
            code, said = self.run_cmd('pause', 'x')
        self.assertEqual((code, 'NOT on away' in said, 'x' in wq.paused()), (1, True, True), 'it holds here, and says where it does not')

    def test_a_pause_names_its_exceptions_and_a_new_one_or_the_end_drops_them(self):
        self.assertEqual(self.run_cmd('pause', 'a repair', '--except', '#2001', '2002,2003')[0], 0)
        self.assertEqual(self.told[-1], ('pause', '--hours', '4', 'a repair', '--except', '2001', '2002', '2003'), 'every machine gets the list')
        self.assertTrue(wq.paused().endswith(': a repair; except #2001, #2002, #2003'), wq.paused())
        self.assertIn('start nothing else', wq.next_command())
        for wrong in (['merge-2001'], ['0'], [',']):
            self.assertEqual(self.run_cmd('pause', 'x', '--except', *wrong)[0], 2)
        self.assertEqual(wq.excepted(), {'2001', '2002', '2003'}, 'a refused call changed the pause')
        self.run_cmd('pause', 'a repair', '--except', '2004')
        self.assertEqual(wq.excepted(), {'2004'})
        self.run_cmd('pause', 'a repair')
        self.assertEqual((wq.excepted(), 'except' in wq.paused()), (set(), False))
        self.run_cmd('pause', 'a repair', '--except', '2004')
        with patch.object(wq, 'now_ts', return_value=wq.now_ts() + 5 * 3600):
            self.assertEqual(wq.excepted(), set(), 'its own end')
        self.run_cmd('resume')
        self.assertEqual((wq.excepted(), wq.paused()), (set(), ''))
        wq.pause_path().write_text(json.dumps({'reason': 'r', 'by': 't1', 'until': wq.now_ts() + 60, 'except': 7}))
        self.assertEqual((wq.excepted(), 'cannot be read' in wq.paused()), (set(), True))

    def test_only_the_row_of_an_excepted_pull_request_passes(self):
        own = [row('merge-2001'), dict(row('the export'), source_id='p/pr/2001', refilled=True), dict(row('its repair'), source_id='p/repair/2001')]
        others = [row('merge-2002'), row('merge-20011'), row('look at #2001'), row('#2001 and more'), dict(row('the docs'), brief='After #2001: merge-2001'),
                  dict(row('merge-2002'), brief='Continue PR #2001')]
        loads = {'mac': dict(LOAD), 'box': dict(LOAD)}
        first = lambda rows, **more: wq.take_next(copy_rows(rows), {}, 'box', machines=MACHINES, loads=loads, reserve=False, **more)  # noqa: E731
        with patch('session_rotate.restart_running', return_value=False), patch('subscription_balance.load_subs', return_value=[]), \
                patch('quota_resume.soft_stop', return_value=False) as limit, patch.object(wq, 'machines_by_name', return_value=MACHINES), \
                patch.object(wq, 'agent_terminals', return_value=[]), \
                patch.object(wq, 'fleet_loads', side_effect=lambda *a: loads):
            self.run_cmd('pause', 'the clock repair', '--except', '2001')
            for r in own:
                r.update(boundary='work', where='any')
                self.assertTrue(wq.passes_pause(r), r['label'])
                self.assertEqual((first([*others, r])[0] or {}).get('label'), r['label'])
            for r in others:
                r.update(boundary='work', where='any')
                self.assertFalse(wq.passes_pause(r), r)
                self.assertIn('the clock repair', first([r])[1])
            self.assertIsNone(first(own, candidates=[others[0]])[0], 'a candidate the caller did not offer')
            wq.write(copy_rows([*others, *own]), {})
            self.assertIn('lets start now: merge-2001, the export, its repair\n', self.run_cmd('pause', 'the clock repair', '--except', '2001')[1])
            wq.write(copy_rows([row('#2001 fix the login'), dict(own[0], state='running')]), {})
            self.assertIn('lets start now: none', self.run_cmd('pause', 'the clock repair', '--except', '2001')[1])
            self.assertNotIn('start now', self.run_cmd('pause', 'a repair')[1])
            self.run_cmd('pause', 'the clock repair', '--except', '2001')
            wq.write(copy_rows([others[0], own[0]]), {})
            code, said = self.run_cmd('next', '--machine', 'box', '--dry-run')
            self.assertEqual((code, 'merge-2001' in said, 'merge-2002' in said), (0, True, False), said)
            limit.return_value = True
            self.assertIsNone(first(own)[0], 'the subscription limit still holds it')
            limit.return_value = False
            self.run_cmd('pause', 'the clock repair', '--except', '2002')
            self.assertIn('the clock repair', first(own)[1], 'the list was replaced')
            self.run_cmd('resume')
            self.assertIsNotNone(first([row('merge-2003') | {'boundary': 'work', 'where': 'any'}])[0])

    def test_a_pause_ends_by_itself_and_a_broken_one_still_holds(self):
        self.assertEqual(self.run_cmd('pause', ' ')[0], 2)
        self.assertEqual(wq.paused(), '')
        self.run_cmd('pause', 'a repair', '--hours', '1')
        self.assertIn('a repair', wq.paused())
        with patch.object(wq, 'now_ts', return_value=wq.now_ts() + 3601):
            self.assertEqual(wq.paused(), '')
        wq.pause_path().write_text('{')
        self.assertIn('cannot be read', wq.paused())
        self.assertTrue(wq.quota_hold())


def copy_rows(rows):
    return json.loads(json.dumps(rows))


class LostMachine(unittest.TestCase):
    """22 Dec 2026: a server went silent with five PR workers on it, and came back with all of them alive."""

    def setUp(self):
        import lost_machine
        self.lm = lost_machine
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        p = patch.object(lost_machine, 'path', return_value=Path(folder.name) / 'lost.json')
        p.start()
        self.addCleanup(p.stop)
        self.sent, self.rows, self.priority, self.holder = [], [], 'high', None
        self.prs = [{'number': 2684, 'headRefName': 'abc-1'}]

    def look(self, ts, up=True, status='working', prs=True, name='finish-2684', delivered=True, out=None):
        terms = [{'address': 'box/t1', 'name': name, 'status': status, 'state': 'live', 'agent': 'claude-code'}] if up else []
        hc = {'machines': [{'name': 'box', 'state': 'connected' if up else 'unreachable'}], 'terminals': terms}
        saved = {'brief': 'Finish PR 2684.', 'boundary': 'work', 'needs': 'any', 'parent': 't1'}
        self.rows, notes = self.lm.step(self.rows, hc, self.prs if prs else None, ts, '/repo', lambda w, s: self.priority,
                                        lambda n, skip: self.holder, receipt_of=lambda a: saved, signed_out={'box': {out}} if out else {},
                                        send=lambda a, text: self.sent.append((a, text)) or delivered)
        return notes

    def test_five_silent_minutes_restart_the_pr_from_its_pushed_head_once(self):
        self.look(0)
        for ts in (60, 200, 359):
            self.look(ts, up=False)
            self.assertEqual(self.rows, [], 'moved too early')
        self.look(361, up=False)
        self.look(700, up=False)
        self.assertEqual([(r['priority'], r['state'], r['cwd'], r['boundary']) for r in self.rows],
                         [('high', 'queued', '/repo', 'work')])
        self.assertIn('Finish PR 2684.', self.rows[0]['brief'])
        self.assertIn('pushed head: fetch origin and check out branch abc-1', self.rows[0]['brief'])

    def test_work_leaves_a_login_that_ended_and_no_other(self):
        self.look(0)
        self.look(3000, status='idle', out='codex'), self.look(3400, status='idle', out='codex')
        self.assertEqual(self.rows, [], 'the other login ended')
        self.look(3500, out='claude'), self.look(3900, out='claude')
        self.assertEqual(self.rows, [], 'it still works')
        self.assertIn('signed out', self.look(6000, status='idle', out='claude')[0])
        self.assertEqual([r['kind'] for r in self.rows], ['lost-machine'])
        self.look(6100, status='idle', out='claude')
        self.assertEqual((len(self.rows), self.sent), (1, []), 'one restart, and nobody is told to stop while it cannot work')
        self.assertIn('cancelled', self.look(6200, status='idle')[0])

    def test_a_machine_that_returns_first_keeps_its_worker(self):
        self.look(0), self.look(60, up=False), self.look(361, up=False)
        self.assertIn('cancelled', self.look(400)[0])
        self.assertEqual((self.rows, self.sent), ([], []))

    def test_the_workers_own_queue_row_never_blocks_or_doubles_the_restart(self):
        own = dict(row('#2684 finish'), state='running', worker='box/t1')
        self.rows = [own]
        self.look(0), self.look(60, up=False), self.look(361, up=False)
        self.assertEqual([r['kind'] for r in self.rows], ['lost-machine'])
        self.look(400)
        self.assertEqual(self.rows, [own], 'the worker carries on, so its row is back')

    def test_a_restarted_pr_never_keeps_two_writers(self):
        self.look(0), self.look(60, up=False), self.look(361, up=False)
        self.rows[0].update(state='running', worker='other/t9')
        self.look(900, delivered=False)
        self.look(960)
        self.look(1020)
        self.assertEqual([a for a, _ in self.sent], ['box/t1', 'box/t1'], 'an undelivered stop is sent again, a delivered one never')
        self.assertIn('STOP work on PR #2684', self.sent[1][1])
        self.assertIn('other/t9', self.sent[1][1])
        self.assertEqual(len(self.rows), 1)

    def test_nothing_moves_without_proof(self):
        def silent():
            self.look(60, up=False), self.look(361, up=False)
            return self.rows
        self.look(0, status='done')
        self.assertEqual(silent(), [], 'a finished worker')
        self.look(1000)
        self.priority = 'normal'
        self.look(1100, up=False), self.look(1500, up=False)
        self.assertEqual(self.rows, [], 'normal priority waits for its machine')
        self.priority, self.holder = 'high', ('other/t9', '2684')
        self.look(1600, up=False)
        self.assertEqual(self.rows, [], 'another live worker holds the PR')
        self.holder = None
        self.look(1700, up=False, prs=False)
        self.assertEqual(self.rows, [], 'the PR list was unreadable')
        self.prs = []
        self.look(1800, up=False)
        self.assertEqual(self.rows, [], 'the PR is no longer open')

    def test_the_pr_is_read_from_the_name_else_from_a_brief_naming_one(self):
        prs = [{'number': n} for n in (2339, 2701, 2684)]
        def held(name, brief=''):
            return [p['number'] for p in self.lm.held_prs({'name': name}, {'brief': brief}, prs)]
        self.assertEqual(held('signup-split-2339'), [2339])
        self.assertEqual(held('sre-upgrade-alert', 'Finish PR #2701 before noon.'), [2701])
        self.assertEqual(held('sre-upgrade-alert', 'Finish #2701 after #2684 merges.'), [])
        self.assertEqual(held('build-12339', 'no number'), [])

    def test_a_failure_never_stops_the_queue(self):
        with patch.object(self.lm, 'step', side_effect=ValueError):
            rows, notes = wq.restart_from_lost_machines([row('a')], '/repo', {}, [], [], 1)
        self.assertEqual((len(rows), notes), (1, ['lost-machine pass skipped: ValueError']))


class ReadyMachine(unittest.TestCase):
    def test_setup_queue_is_handed_out_on_ready_without_a_worker_or_window(self):
        machine = dict(BOX, audit={'os': 'linux', 'hardware': {'cores': 8, 'ram_gib': 32}})
        rows = [row('native', where='mac', priority='high'), row('portable', where='any')]
        load = dict(load_per_core=.001, cpu_idle_percent=99.9, mem_available_gib=24,
                    agents=0, swap_io_mib_s=0)
        with patch.object(wq, 'machines_by_name', return_value={'box': machine}), \
                patch.object(wq.alloc, 'read_parked', return_value=rows), \
                patch.object(wq, 'read_workers', return_value={}), \
                patch.object(wq, 'quota_hold', return_value=False), \
                patch.object(wq.alloc, 'probe_load', return_value=load), patch.object(wq, 'write') as write:
            line = wq.ready_machine('box')
        self.assertIn('QUEUE NEXT: launch: portable', line)
        self.assertEqual(rows[1]['state'], 'running')
        self.assertEqual(rows[0]['state'], 'queued')
        write.assert_called_once()

    def test_the_next_provider_takes_a_row_the_first_has_no_room_for(self):
        machine = dict(BOX, audit={'os': 'linux', 'hardware': {'cores': 8, 'ram_gib': 32}})
        def placed(task, machines, loads, holds):
            ok = task['agent'] == 'codex'
            return {'placements': [{'name': 'box'}] if ok else [], 'refused': {}, 'busy': {} if ok else {'box': 'account'}}
        with patch.object(wq.alloc, 'queued_placement', side_effect=placed), \
                patch('worker_launch.agent_setup.worker_provider_order', return_value=['anthropic', 'openai']), \
                patch('worker_launch.agent_setup.current_provider', return_value='anthropic'):
            free, pinned = row('open'), dict(row('pinned'), agent='claude', agent_why='his words')
            free.pop('agent', None)
            args = ({'box': machine}, {'box': {}}, 1)
            self.assertEqual(wq.select([free], *args, holds=[], provider_check=lambda a: False)[1]['agent'], 'codex')
            self.assertIsNone(wq.select([dict(free)], *args, holds=[], provider_check=lambda a: a == 'codex')[0])
            self.assertIsNone(wq.select([pinned], *args, holds=[], provider_check=lambda a: False)[0])

    def test_a_parked_row_of_a_claude_lead_starts_on_the_first_of_the_balance(self):
        """28 Dec 2026: rows kept their lead's provider, so every start of a day ran on Claude."""
        both = lambda task, *_: {'placements': [{'name': 'box'}], 'refused': {}, 'busy': {}}  # noqa: E731
        with patch.object(wq.alloc, 'queued_placement', side_effect=both), \
                patch('worker_launch.agent_setup.worker_provider_order', return_value=['openai', 'anthropic']), \
                patch('worker_launch.agent_setup.current_provider', return_value='anthropic'):
            lead = dict(row('open'), agent='claude', brief='Provider: claude\nfix it')
            picked = lambda r, held=(): wq.select([dict(r)], MACHINES, {}, 1, holds=[], provider_check=lambda a: a in held)[1]  # noqa: E731
            self.assertEqual(picked(lead)['agent'], 'codex')
            self.assertEqual(picked(lead, held=('codex',))['agent'], 'claude', 'a provider at its stop hands the row on')
            self.assertEqual(picked(dict(lead, state='paused', machine='box'))['agent'], 'claude', 'a paused session keeps its own')

    def test_a_row_that_goes_to_its_live_owner_keeps_that_sessions_provider(self):
        for runs, first, want in (('codex', 'anthropic', 'codex'), (None, 'openai', None)):
            with self.subTest(runs=runs), patch.object(wq, 'session_agent', return_value=runs), patch.object(wq, 'provider_hold', return_value=False), \
                    patch('worker_launch.agent_setup.worker_provider_order', return_value=[first, 'openai' if first == 'anthropic' else 'anthropic']):
                lines, rows, _ = wq.apply_report([row('mine', owner='box/t3')], {}, 'box/t3', 'done', ts=1000, machines=MACHINES)
                self.assertEqual((rows[0]['state'], rows[0]['worker'], rows[0].get('agent')), ('running', 'box/t3', want), lines)

    def test_one_report_keeps_a_session_provider_only_on_the_row_it_hands_over(self):
        import worker_launch
        rows = [row('mine', owner='box/t3'), row('next', owner='box/t3')]
        kept = lambda rows: sorted((r['state'], r.get('agent'), r.get('agent_why'), r.get('session_agent')) for r in rows)  # noqa: E731
        with patch.object(wq, 'session_agent', return_value=None), patch.object(wq, 'provider_hold', return_value=False), \
                patch('worker_launch.agent_setup.worker_provider_order', return_value=['anthropic', 'openai']):
            _, rows, _ = wq.apply_report(rows, {}, 'box/t3', 'ready', ts=1000, machines=MACHINES, agent='codex')
            self.assertEqual(kept(rows), [('queued', None, None, None)] * 2, 'a report that hands nothing over pins nothing')
            _, rows, _ = wq.apply_report(rows, {}, 'box/t3', 'done', ts=1000, machines=MACHINES, agent='codex')
            self.assertEqual(kept(rows), [('queued', None, None, None), ('running', 'codex', worker_launch.CONTINUES, None)])
            ended = dict(row('cont'), agent='codex', agent_why=worker_launch.CONTINUES)   # requeued: its worker is gone
            self.assertEqual(wq.own_hold(ended, 1000)[1:3], (None, 'claude'), 'a row whose worker ended starts by the balance')

    def test_ready_event_preserves_quota_and_capacity_holds(self):
        machine = dict(BOX, audit={'os': 'linux', 'hardware': {'cores': 8, 'ram_gib': 32}})
        for quota, load, reason in ((True, {}, 'quota'),
                                    (False, dict(load_per_core=3, mem_available_gib=.5), 'headroom')):
            rows = [row('portable')]
            with patch.object(wq, 'machines_by_name', return_value={'box': machine}), \
                    patch.object(wq.alloc, 'read_parked', return_value=rows), \
                    patch.object(wq, 'quota_hold', return_value=quota), \
                    patch.object(wq.alloc, 'probe_load', return_value=load), patch.object(wq, 'write') as write:
                line = wq.ready_machine('box')
            self.assertIn('held:', line)
            self.assertEqual(rows[0]['state'], 'queued')
            write.assert_not_called()


class FinishPullsNext(unittest.TestCase):
    def test_a_worker_finishing_with_two_queued_items_takes_the_higher_priority_one_and_leaves_the_other(self):
        rows = [row('pip tests', 'normal', at=1), row('#2036 last test', 'high', at=2),
                dict(row('#2032 timing', state='running'), worker='box/t3', to='box')]
        lines, rows, workers = wq.apply_report(rows, {}, 'box/t3', 'done', ts=1000, machines=MACHINES)
        self.assertTrue(lines[0].startswith('launch: #2036 last test (high) on box'), lines)
        self.assertIn('work_queue.py launch --claim ', lines[0])
        states = {r['label']: r['state'] for r in rows}
        self.assertEqual(states, {'pip tests': 'queued', '#2036 last test': 'running'})  # the done row is gone
        self.assertEqual(workers, {})  # the slot is taken again
        lines, rows, workers = wq.apply_report(rows, workers, 'box/t5', 'done', ts=1100, machines=MACHINES)
        self.assertTrue(lines[0].startswith('launch: pip tests (normal) on box'), lines)

    def test_merge_ordered_rows_all_launch_at_once_ahead_of_normal_work(self):
        # 2026-12-21: #2561, #2072 and #2607 had Simon's merge order and never started behind unrelated queue work.
        rows = [row('pip tests', 'normal', at=1), row('#2561 merge prep', 'normal', at=5),
                row('#2072 merge prep', 'low', at=6), row('#2600 unrelated', 'normal', at=2)]
        out, rows, _ = wq.findings(rows, {}, ts=1000, machines=MACHINES, apply=True, active={},
                                   merge_prs={'2561', '2072'})
        states = {r['label']: (r['state'], r['priority']) for r in rows}
        self.assertEqual(states['#2561 merge prep'], ('running', 'high'), out)
        self.assertEqual(states['#2072 merge prep'], ('running', 'high'), out)
        self.assertEqual(states['#2600 unrelated'][1], 'normal')
        self.assertEqual(wq.merge_lane([row('#2600 unrelated')], {'2561'}), [])
        self.assertEqual(len(wq.merge_lane([row('merge-2607')], {'2607'})), 1)  # the live queue's label shape

    def test_a_held_row_in_the_merge_lane_is_no_stuck_work(self):
        held = 'source no longer confirmed actionable in this project'
        rows = [row('merge-2607'), dict(row('merge-2608'), discovery_hold=held)]
        found = wq.findings(rows, {}, 0, {}, merge_prs={'2607', '2608'})[0]
        self.assertIn('HELD IN THE MERGE LANE: "merge-2608": ' + held, found)
        self.assertEqual(wq.actionable_findings(found), ['MERGE LANE: "merge-2607" waits; fix: work_queue.py check --apply'])
        self.assertEqual(wq.actionable_findings(['ORDER NOT MOVING #7 (40 min, no live owner) -> x']), ['ORDER NOT MOVING #7 (40 min, no live owner) -> x'])

    def test_a_row_leaves_the_merge_lane_with_its_order(self):
        rows = [dict(row('merge-2399', 'low'), cwd='/r'), dict(row('merge-2777', 'low'), cwd='/other'),
                dict(row('#2399 old', 'high'), cwd='/r', merge_lane=True), dict(row('ob ask-1', 'high'), cwd='/r', merge_lane=True, ask_id='1')]
        wq.merge_lane(rows, {'2399', '2777'}, '/r')
        lane = lambda: [(r['priority'], r.get('merge_lane')) for r in rows]
        self.assertEqual(lane(), [('high', True)] * 4)
        with tempfile.TemporaryDirectory() as tmp:
            import decision_ledger
            ledger = Path(tmp) / decision_ledger.STORE
            ledger.parent.mkdir()
            for text in (None, '', '{"t": "decision", "id": "a", "sig": "another key"}\n'):  # missing, empty, unverifiable
                if text is not None:
                    ledger.write_text(text)
                self.assertIsNone(wq.alloc.merge_orders(tmp), text)
                self.assertEqual(wq.alloc.merge_order_prs(tmp), set())
                wq.merge_lane(rows, wq.alloc.merge_orders(tmp), '/r')
                self.assertEqual(lane(), [('high', True)] * 4, 'one failed read took ordered work out of the lane')
            with patch.dict(os.environ, DECISION_LEDGER_HOME=tmp):
                decision_ledger.append(Path(tmp), {'t': 'decision', 'id': 'h', 'session': 's', 'action': 'hold', 'kind': 'explicit',
                                                   'target': '9', 'target_text': '', 'quote': 'hold 9', 'supersedes': []})
                self.assertEqual(wq.alloc.merge_orders(tmp), set(), 'a readable ledger with no order')
                wq.merge_lane(rows, wq.alloc.merge_orders(tmp), '/r')
        self.assertEqual(lane(), [('low', None), ('high', True), ('high', None), ('high', True)],
                         'another project and his own ask keep theirs')

    def test_priority_precedes_owner_affinity(self):
        rows = [row('#2040 other', 'high', at=1), row('#2036 fix round', 'normal', at=2, owner='box/t3')]
        _, line, rows, _ = wq.take_next(rows, {}, 'box', 'box/t3', ts=10, machines=MACHINES)
        self.assertTrue(line.startswith('launch: #2040 other'), line)

    def test_mac_only_items_never_go_to_the_server_and_the_mac_takes_them(self):
        rows = [row('#1923 phone walk', 'high', where='mac', at=1), row('#2050 unit tests', 'low', at=2)]
        _, line, rows, _ = wq.take_next(rows, {}, 'box', 'box/t2', ts=10, machines=MACHINES)
        self.assertIn('launch: #1923 phone walk (high) on mac', line)
        self.assertEqual(rows[0]['where'], 'mac')
        _, line, rows, _ = wq.take_next(rows, {}, 'mac', 't7', ts=20, machines=MACHINES)
        self.assertIn('launch: #2050 unit tests (low) on box', line)

    def test_a_server_with_only_mac_items_left_records_its_slot_idle(self):
        rows = [row('#1923 phone walk', where='mac')]
        r, line, rows, workers = wq.take_next(rows, {}, 'box', 'box/t2', ts=10, machines=MACHINES)
        self.assertEqual(r['to'], 'mac')
        self.assertEqual(workers['box/t2']['idle_since'], 10)


class ProcessorTaken(unittest.TestCase):
    """Simon, 31 Dec 2026: "you know not to do all of them at once and get choked up on all machines as well", and "it was too conservative"."""

    def night(self, there, uses, cores=4, priority='normal', others=(), lasts=30):
        """Ten rows thrown in within a minute beside `there` chats that take `uses` cores each and end one every ten minutes; the queue
        looks once a minute. Returns [(minute, how many started)], the labels in the order they started and what the first wait said."""
        box = dict(BOX, audit={'os': 'linux', 'hardware': {'cores': cores, 'ram_gib': 32}})
        wq.alloc.reservations_path().unlink(missing_ok=True)
        self.addCleanup(wq.alloc.reservations_path().unlink, missing_ok=True)
        rows, chats = [row('part %02d' % n, priority, at=n) for n in range(10)], ['chat%d' % n for n in range(there)]
        began, when, order, said, started = wq.now_ts(), {}, [], '', {}
        value = [r['label'] for r, _, _ in wq.by_value(copy_rows(rows), began)]
        for minute in range(200):
            if len(order) == len(value):
                break
            ts = began + minute * 60
            if minute and minute % 10 == 0 and there and chats and chats[0].startswith('chat'):
                chats.pop(0)
            chats = [c for c in chats if minute < started.get(c, minute) + lasts]
            old = [c for c in chats if minute >= started.get(c, -9) + 2]   # the others don't show in the average yet
            load = dict(LOAD, cores=cores, cpu_idle_percent=0, load_per_core=11, cpu_taken_share=min(1, len(old) * uses / cores),
                        active_workers=len(chats), active_worker_names=list(chats))
            load.update(others)
            with patch.object(wq.alloc, 'live_loads', side_effect=lambda data: ({'box': dict(load)}, [])):
                while True:
                    got, line, rows, _ = wq.take_next(rows, {}, 'box', ts=ts, machines={'box': box}, hold=False)
                    if not got:
                        said = said or (line if any(r['state'] == 'queued' for r in rows) else '')
                        break
                    name = wq.worker_name(got['label'], got['decision_id'])
                    wq.alloc.reserve([{'name': 'box'}], ts, dict(got, worker_name=name), got['label'])
                    got['worker'], started[name] = name, minute
                    chats.append(name)
                    load.update(active_workers=len(chats), active_worker_names=list(chats))
                    when[minute] = when.get(minute, 0) + 1
                    order.append(got['label'])
        self.assertEqual(order, value, 'the order of the list, and none is lost')
        return sorted(when.items()), said

    def test_ten_rows_on_a_full_server_start_as_chats_end_and_on_an_empty_one_several_at_once(self):
        full, said = self.night(5, .75)
        self.assertGreaterEqual(full[0][0], 10, 'one started before a chat ended: %s' % full)
        self.assertLessEqual(max(count for _, count in full), 2, 'two only where two ended: %s' % full)
        self.assertIn('the processor is full: 3.8 of 4.0 cores', said)
        empty, said = self.night(0, .3)
        self.assertEqual(empty[0], (0, 4), empty)
        self.assertLessEqual(empty[-1][0], 20, 'chats that wait for their model leave room for more: %s' % empty)
        self.assertIn('4.0 are promised', said)

    def test_a_pass_asks_once_whether_a_provider_is_at_its_stop(self):
        """31 Dec 2026: 21 of the 52 s of one check went into this question, asked anew for every row."""
        rows = [dict(row('merge %d' % n, 'normal', at=n), merge_lane=True) for n in range(6)]
        for apply in (False, True):
            with patch.object(wq, 'provider_hold', return_value=False) as asked, patch.object(wq, 'merge_lane', return_value=[r for r in rows if apply]), \
                    patch.object(wq.alloc, 'reserve'):
                wq.findings(copy_rows(rows), {}, 1000, MACHINES, apply=apply, loads={'mac': dict(LOAD), 'box': dict(LOAD)}, active={'box': 0, 'mac': 0})
            self.assertLessEqual(asked.call_count, len({c.args for c in asked.call_args_list}), (apply, asked.call_args_list))
            self.assertTrue(asked.called)

    def test_what_a_wait_does_not_look_at(self):
        started = lambda **more: self.night(5, .75, **more)[0][0]  # noqa: E731
        self.assertEqual(started(priority='high'), (0, 10), 'number one waits for nobody')
        self.assertEqual(started(others=[('cpu_taken_share', None), ('cpu_idle_percent', None)]), (0, 10), 'a machine that does not measure it')
        self.assertEqual(self.night(0, 0, others=[('cpu_taken_share', 1)], lasts=3)[0][0], (0, 1), 'no chat works there, so none would free it')
        self.assertEqual(self.night(5, .25)[0][0], (0, 3), 'an idle reading of 0 with our nice checks in it holds nobody')
        box = dict(BOX, audit={'os': 'linux', 'hardware': {'cores': 4, 'ram_gib': 32}})
        load = {'cpu_taken_share': .9, 'active_workers': 3, 'active_worker_names': ['a', 'b', 'c']}
        held = [{'name': 'box', 'task': {'worker_name': name, 'priority': 'low'}} for name in ('b', 'c', 'gone')]
        self.assertIsNone(wq.alloc.processor_taken(box, load, {'priority': 'normal'}, held), 'two of the three do lower work')
        self.assertIn('3.6 of 4.0 cores', wq.alloc.processor_taken(box, load, {'priority': 'low'}, held))
        # A server that may use half of itself is full at 45 % of the whole.
        half = {'cpu_taken_share': .46, 'active_workers': 9, 'room': {'share': .5}}
        self.assertIn('1.8 of 4.0 cores', wq.alloc.processor_taken(box, half, {'priority': 'normal'}, []))
        self.assertIsNone(wq.alloc.processor_taken(box, dict(half, room={'share': 1.0}), {'priority': 'normal'}, []))


class FleetDispatch(unittest.TestCase):
    def test_cool_machine_claims_hot_or_unreachable_owner_followup(self):
        for hot in (None, dict(LOAD, load_per_core=5, cpu_idle_percent=2)):
            rows = [dict(row('fix tests', owner='box/t9'), agent='codex')]
            loads = {'mac': dict(LOAD), 'box': hot}
            fleet = dict(MACHINES, mac=dict(MACHINES['mac'], role='worker'))  # nobody works at it
            r, line, _, workers = wq.take_next(rows, {}, 'box', 'box/t9', machines=fleet, loads=loads, hold=False)
            self.assertEqual(r['to'], 'mac')
            self.assertTrue(line.startswith('launch:'))
            self.assertEqual(r['agent'], 'codex')
            self.assertIn('box/t9', workers)
            self.assertEqual(loads['mac']['reserved_workers'], 1)

    def test_explicit_provider_requires_headroom_on_its_subscription(self):
        tasks = [dict(row('fix using Claude'), agent='claude', agent_why='his words')]
        with patch('subscription_balance.load_subs', return_value=[{'provider': 'openai'}]), \
                patch('subscription_balance.decide', return_value={'order': ['openai']}):
            picked, line, _, _ = wq.take_next(tasks, {}, 'box', machines=MACHINES,
                                              loads={'box': dict(LOAD)}, hold=False)
        self.assertIsNone(picked)
        self.assertIn('claude subscription quota', line)

    def test_concurrent_dispatch_claims_one_row_and_completion_joins_original_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'machines.json').write_text(json.dumps({'machines': list(MACHINES.values())}))
            (root / 'parked.json').write_text(json.dumps([row('one fix')]))
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(root / 'machines.json'),
                       AGENT_ORCHESTRATOR_LOG=str(root / 'events.jsonl'), WORK_QUEUE_NOW='100')
            base = [sys.executable, str(SOURCE)]
            attempts = [subprocess.Popen(base + ['next', '--machine', 'box'], env=env,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
            for p in attempts:
                p.communicate(timeout=10)
            self.assertEqual(sorted(p.returncode for p in attempts), [0, 1])
            for args in (['started', '--label', 'one fix', '--worker', 't8'],
                         ['report', '--status', 'done', '--worker', 't8']):
                r = subprocess.run(base + args, env=dict(env, WORK_QUEUE_NOW='135'), capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
            events = [json.loads(line) for line in (root / 'events.jsonl').read_text().splitlines()]
            group = [e for e in events if e.get('label') == 'one fix']
            self.assertEqual(len(set(e['decision_id'] for e in group)), 1)
            self.assertEqual(group[-1]['actual_machine'], 'mac')
            self.assertEqual(group[-1]['actual_s'], 35)
            self.assertIn('mac', group[-1]['load_observed'])

    def test_refused_boundary_quota_and_paused_owner_remain_in_queue(self):
        for r, hold in ((row('unknown', boundary=None), False), (row('quota'), True),
                        (dict(row('resume', state='paused'), worker='box/t9'), False)):
            loads = {'mac': dict(LOAD), 'box': None}
            picked, why, _, _ = wq.take_next([r], {}, 'box', machines=MACHINES, loads=loads, hold=hold)
            self.assertIsNone(picked, why)
            self.assertNotEqual(r['state'], 'running')

    def test_nothing_fits_anywhere_preserves_priority_and_state(self):
        rows = [row('fix tests', owner='box/t9'), row('native', 'high', where='mac')]
        hot = dict(LOAD, mem_available_gib=.5)
        r, why, _, _ = wq.take_next(rows, {}, 'box', machines=MACHINES, loads={'mac': None, 'box': hot}, hold=False)
        self.assertIsNone(r)
        self.assertIn('fix tests', why)
        self.assertIn('native', why)
        self.assertEqual([r['state'] for r in rows], ['queued', 'queued'])


class AuditFindings(unittest.TestCase):
    def test_audit_keys_keep_entities_and_ignore_elapsed_values(self):
        rows=[row('run portable tests')]
        first=['NOT LAUNCHED: run portable tests was handed to box 15 min ago and no worker took it']
        later=[first[0].replace('15 min','85 min')]
        self.assertEqual(wq.actionable_keys(first,rows,MACHINES,{}),wq.actionable_keys(later,rows,MACHINES,{}))
        moved=[later[0].replace('to box','to mac')]
        self.assertNotEqual(wq.actionable_keys(first,rows,MACHINES,{}),wq.actionable_keys(moved,rows,MACHINES,{}))

    def test_read_only_check_exposes_fitting_and_stuck_work_but_not_human_or_quota_waits(self):
        with patch.object(wq,'provider_hold',return_value=False):
            lines,_,_=wq.findings([row('portable work')],{},ts=100,machines=MACHINES,apply=False,
                                  loads={'mac':LOAD,'box':LOAD},active={'box':0})
        self.assertTrue(wq.actionable_findings(lines),lines)
        self.assertEqual(wq.actionable_findings(['HELD: subscription quota','WAITING HUMAN: approval',
                                                'queue: empty','OTHER PROJECT: 2 rows']),[])
        self.assertEqual(wq.actionable_findings(['STALLED: worker has failed checks']),['STALLED: worker has failed checks'])


class DurablePlatform(unittest.TestCase):
    def test_a_stored_native_constraint_is_not_a_new_cli_preference(self):
        native = dict(row('native validation'), platform='macos', brief='Perform its queued validation')
        with patch.object(wq, 'provider_hold', return_value=False):
            picked, _, reason = wq.select([native], {'box': BOX}, {'box': LOAD}, 100)
        self.assertIsNone(picked, reason)
        self.assertEqual(native['platform'], 'macos')


class PriorityResume(unittest.TestCase):
    """Priority triage retains authorized work; READY and wakes resume it without a human word."""

    def setUp(self):  # a session that owns the queue, also when a worker runs this file
        env = patch.dict(os.environ, AGENT_DELEGATED_WORKER='0')
        env.start()
        self.addCleanup(env.stop)

    def test_high_ready_resumes_low_paused_while_human_item_stays_waiting(self):
        high = dict(row('urgent fix', 'high', state='running'), worker='box/t1', to='box')
        low = dict(row('background fix', 'low', state='paused'), worker='box/t2', machine='box')
        held = dict(row('explicit human hold', 'high', state='waiting-human'), on='Simon explicitly said hold')
        lines, rows, _ = wq.apply_report([high, low, held], {}, 'box/t1', 'ready',
                                        on="Simon's look", ts=1000, machines=MACHINES)
        self.assertTrue(any(line.startswith('resume: background fix') for line in lines), lines)
        self.assertEqual(high['state'], 'waiting-human')
        self.assertEqual(low['state'], 'running')
        self.assertEqual(held['state'], 'waiting-human')

    def test_paused_resume_keeps_quota_and_capacity_controls(self):
        for quota, loads in ((True, {'box': dict(LOAD)}), (False, {'box': None, 'mac': dict(LOAD)})):
            low = dict(row('paused fix', 'low', state='paused'), worker='box/t2', machine='box')
            picked, line, _, _ = wq.take_next([low], {}, 'box', ts=1000, machines=MACHINES,
                                             loads=loads, hold=quota)
            self.assertIsNone(picked, line)
            self.assertIn('held:', line)
            self.assertEqual(low['state'], 'paused')

    def test_each_wake_names_paused_work_even_when_quiet_context_suppresses_repeats(self):
        payload = dict(hook_event_name='UserPromptSubmit', prompt='SESSION WAKE [priority]: reconcile workers',
                       cwd=str(_T), session_id='priority')
        rows = [dict(row('background fix', 'low', state='paused'), worker='box/t2', machine='box'),
                dict(row('human hold', 'high', state='waiting-human'), on='human decision')]
        with patch.object(wq.alloc, 'read_parked', return_value=rows), \
                patch.object(wq, 'read_workers', return_value={}), patch.object(wq, 'write'), \
                patch.object(wq, 'uses_queue', return_value=True), \
                patch('obligations.quiet_context', return_value=''):
            for _ in range(2):
                context = json.loads(wq.hook(payload))['hookSpecificOutput']['additionalContext']
                self.assertIn('QUEUE NEXT: background fix (low, paused)', context)
                self.assertIn('work_queue.py check --apply', context)
                self.assertNotIn('human hold', context)
        self.assertEqual(rows[0]['state'], 'paused')  # Hook gives an action; the fresh check owns dispatch.

    def test_unrelated_session_gets_no_queue_dispatch_and_human_only_queue_gets_no_resume(self):
        payload = dict(hook_event_name='UserPromptSubmit', prompt='SESSION WAKE [other]: reconcile',
                       cwd=str(_T), session_id='other')
        rows = [dict(row('human hold', state='waiting-human'), on='human decision')]
        with patch.object(wq.alloc, 'read_parked', return_value=rows), \
                patch.object(wq, 'read_workers', return_value={}), patch.object(wq, 'write'), \
                patch.object(wq, 'uses_queue', return_value=False), \
                patch('obligations.quiet_context', return_value=''):
            self.assertNotIn('QUEUE NEXT', wq.hook(payload))
        self.assertEqual(wq.queue_reminder(rows), '')

    def test_a_terminal_without_a_name_leaves_the_list_readable(self):
        """25 Dec 2026: 4 of 17 terminals on his machine had none, so a claim whose launch died could never be given back there."""
        claimed = row('next fix')
        def listed(*terms):
            answer = subprocess.CompletedProcess([], 0, json.dumps({'terminals': list(terms)}), '')
            with patch.object(wq.alloc, 'run_hc', return_value=answer):
                return wq.target_inventory({'local': True})
        his, claim = dict(address='t1', state='live'), dict(address='t2', state='live', name=wq.worker_name('next fix', 'c' * 40))
        self.assertFalse(wq.claim_present(claimed, 'c' * 40, listed(his)))
        self.assertTrue(wq.claim_present(claimed, 'c' * 40, listed(his, claim)), 'a live launch was called gone')
        self.assertIsNone(listed(his, dict(state='live')), 'a cut-off list was taken as whole')

    def test_a_worker_without_a_seat_is_handed_no_queue_row(self):
        rows, lead = [dict(row('next fix'))], {'me': {'role': 'worker', 'address': 't9'}, 'subs': {}}
        for seat in (None, lead):
            with patch('agent_roles.area_seats', return_value=seat), patch.dict(os.environ, HC_TERMINAL_ID='t9'):
                with patch.dict(os.environ, AGENT_DELEGATED_WORKER='1'):
                    self.assertEqual(wq.handed_queue(rows)[0], [], 'a worker was told to work the queue')
                with patch.dict(os.environ, AGENT_DELEGATED_WORKER='0'):
                    self.assertEqual(wq.handed_queue(rows)[0], rows, 'a session of his lost the queue')

    def test_queue_rows_and_the_wake_belong_to_the_standing_area_while_it_is_live(self):
        def term(address, parent, **labels):
            return dict(address=address, parent=parent, name='', state='live', agent='codex', labels=labels)
        fleet = json.dumps([term('t1', None, role='orchestrator', profile='fixture'), term(
            't10', 't1', role='sub-orchestrator', scope='project', profile='fixture', area='pr-checks')])
        rows = [dict(row('fix export #700', 'high'), owner=None)]
        payload = dict(hook_event_name='UserPromptSubmit', prompt='SESSION WAKE [priority]: reconcile', cwd=str(_T), session_id='area')
        def told(terminal):
            with patch.dict(os.environ, AGENT_SEATS=fleet, HC_TERMINAL_ID=terminal), \
                    patch.object(wq.alloc, 'read_parked', return_value=rows), \
                    patch.object(wq, 'read_workers', return_value={}), patch.object(wq, 'write'), \
                    patch.object(wq, 'uses_queue', return_value=terminal == 't1'), \
                    patch('obligations.quiet_context', return_value=''):
                out = wq.hook(payload)
            return json.loads(out)['hookSpecificOutput']['additionalContext'] if out else ''
        top, lead = told('t1'), told('t10')
        self.assertNotIn('#700', top)
        self.assertNotIn('rebalance', top)
        self.assertIn('QUEUE NEXT: fix export #700 (high, queued)', lead)
        self.assertIn('rebalance --event wake', lead)

    def test_busy_queue_lock_keeps_wake_resume_action(self):
        import io
        payload = dict(hook_event_name='UserPromptSubmit', prompt='SESSION WAKE [priority]: reconcile',
                       cwd=str(_T), session_id='priority')
        rows = [dict(row('background fix', 'low', state='paused'), worker='box/t2', machine='box')]
        output = io.StringIO()
        with patch.object(wq, 'queue_lock', side_effect=BlockingIOError), \
                patch.object(wq, 'uses_queue', return_value=True), \
                patch.object(wq.alloc, 'read_parked', return_value=rows), \
                patch('sys.stdin', io.StringIO(json.dumps(payload))), patch('sys.stdout', output):
            self.assertEqual(wq.main(['hook']), 0)
        context = json.loads(output.getvalue())['hookSpecificOutput']['additionalContext']
        self.assertIn('QUEUE NEXT: background fix (low, paused)', context)
        self.assertIn('work_queue.py check --apply', context)

    def test_triage_prompt_and_orchestrator_keep_resume_trigger(self):
        root = HERE.parent
        limits = (root / 'references/usage-limits.md').read_text()
        triage = limits.split('## Priority triage at a reset', 1)[1].split('## Resume after the reset', 1)[0]
        for phrase in ('QUOTA RESET TRIAGE', 'park --state paused', 'READY/done', 'every session wake',
                       'work_queue.py check --apply', 'without asking Simon', 'explicit human holds'):
            self.assertIn(phrase, triage)
        skill = (root / 'skills/sk/skills/orchestrator-status/SKILL.md').read_text()
        self.assertIn('Priority triage at a reset', skill)
        area = (root / 'skills/sk/skills/work-sub-orchestrator/SKILL.md').read_text()
        self.assertIn('Priority triage at a reset', area)


class AutomaticBacklog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(self.root / 'machines.json'),
                              AGENT_ORCHESTRATOR_LOG=str(self.root / 'events.jsonl'))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.job = dict(label='busy-script', cwd=str(self.root), project_root=str(self.root), boundary='work',
                        brief='Fix the script, then a reviewer walks it elsewhere.', size='small', agent='codex',
                        platform='any', priority='high', kind='general', role='implementer', task_tier='light')

    def test_busy_job_survives_restart_and_starts_once_when_capacity_returns(self):
        created = wq.enqueue_busy_launch(self.job)
        self.assertTrue(created['created'])
        self.assertFalse(wq.enqueue_busy_launch(self.job)['created'])
        rows = wq.alloc.read_parked()  # a new dispatcher process reads exactly these durable fields
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['size'], rows[0]['platform'], rows[0]['boundary']), ('small', 'any', 'work'))
        hot = {k: dict(LOAD, mem_available_gib=.5) for k in MACHINES}
        hot['mac'] = None  # it takes work at any load and memory, so here it is off
        with patch.object(wq, 'provider_hold', return_value=False):
            picked, why, rows, workers = wq.take_next(rows, {}, 'box', machines=MACHINES,
                                                      loads=hot, hold=False, reserve=False)
            self.assertIsNone(picked)
            self.assertEqual(rows[0]['state'], 'queued')
            cold = {k: dict(LOAD) for k in MACHINES}
            picked, why, rows, workers = wq.take_next(rows, {}, 'box', machines=MACHINES,
                                                      loads=cold, hold=False, reserve=False)
            self.assertIsNotNone(picked, why)
            self.assertEqual(picked['label'], 'busy-script')
            self.assertEqual(rows[0]['size'], 'small')
            wq.write(rows, workers)
            self.assertFalse(wq.enqueue_busy_launch(self.job)['created'])
            self.assertEqual(len(wq.alloc.read_parked()), 1)

    def test_native_and_human_constraints_survive_automatic_queueing(self):
        native = dict(self.job, label='native', size='big', platform='macos', where='mac')
        wq.enqueue_busy_launch(native)
        row = wq.alloc.read_parked()[0]
        self.assertIn('requires macos', wq.alloc.queue_fits(row, BOX))
        row.update(state='waiting-human', on='human approval', worker='mac/t2')
        wq.write([row])
        self.assertFalse(wq.enqueue_busy_launch(native)['created'])
        self.assertEqual(wq.alloc.read_parked()[0]['state'], 'waiting-human')

    def test_failed_journal_write_never_reports_a_durable_job(self):
        with patch.object(wq, 'write', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                wq.enqueue_busy_launch(self.job)
        self.assertEqual(wq.alloc.read_parked(), [])

    def test_different_projects_and_declared_sizes_are_not_combined(self):
        wq.enqueue_busy_launch(self.job)
        other = dict(self.job, cwd=str(self.root / 'other'), project_root=str(self.root / 'other'), size='big')
        wq.enqueue_busy_launch(other)
        self.assertEqual([r['size'] for r in wq.alloc.read_parked()], ['small', 'big'])


class ClaimedLaunch(unittest.TestCase):
    def setUp(self):
        import argparse
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'machines.json').write_text(json.dumps({'machines': list(MACHINES.values())}))
        self.env = patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(root / 'machines.json'),
                              AGENT_ORCHESTRATOR_LOG=str(root / 'events.jsonl'))
        self.env.start()
        self.addCleanup(self.env.stop)
        subprocess.run(['git', 'init', '-q', str(root)], check=True)
        subprocess.run(['git', '-C', str(root), 'remote', 'add', 'origin', 'git@example.test:team/test.git'], check=True)
        self.row = dict(row('run pinned suite', state='running'), decision_id='claim123',
                        machine='mac', to='box', agent='codex', size='big', stage='code',
                        cwd=str(root), started_at=12, needs=[], kind='general')
        self.args = argparse.Namespace(claim='claim123')
        wq.write([self.row])

    def test_persisted_composite_and_preexisting_claim_clean_only_generated_source(self):
        # Serialized output from ff24e274^ discovery after DIRTY becomes CLEAN with a failing unit check.
        primary = 'Continue PR #2116 (feature) in its isolated checkout. failing check unit: fix it and push.'
        obsolete = 'Continue PR #2116 (feature) in its isolated checkout. merge conflicts (DIRTY): merge origin/main, resolve, rerun its gates.'
        requirement = 'Implement search, integrate the named stack parent now and refresh main at final prep.'
        original = primary+'\nOriginal assignment: '+obsolete+'\nOriginal assignment: '+requirement
        persisted = dict(self.row, source_id='p/pr/2116', refilled=True, brief=original)
        loads = {'box':dict(LOAD),'mac':dict(LOAD)}
        direct, _, why = wq.select([dict(persisted,state='queued')],MACHINES,loads,100)
        self.assertIsNotNone(direct,why)
        expected=primary+'\nOriginal assignment: '+requirement
        self.assertEqual(direct['brief'],expected)
        user, _, why = wq.select([dict(persisted,state='queued',source_id=None,refilled=False)],MACHINES,loads,100)
        self.assertEqual(user['brief'],original,why)
        held, _, why = wq.select([dict(persisted,state='queued',brief=obsolete+'\nOriginal assignment: '+requirement)],MACHINES,loads,100)
        self.assertIsNone(held,why)
        wq.write([persisted])
        def start(args, *, placement, before_start):
            self.assertEqual((args.brief, args.required_provider), (expected, 'openai'))
            before_start()
            return 0,{'address':'t1'}
        with patch('worker_launch.launch',side_effect=start), patch('worker_launch.agent_setup.worker_provider_order',return_value=[]):
            self.assertEqual(wq.cmd_launch(self.args),0)
        self.assertEqual(wq.alloc.read_parked()[0]['brief'],expected)

    def test_a_start_by_the_queue_tries_the_balance_and_may_fall_through(self):
        wq.write([dict(self.row, brief='Provider: claude\nrun pinned suite')])
        def start(args, *, placement, before_start):
            self.assertEqual((args.brief, getattr(args, 'required_provider', None), args.passed_over), ('run pinned suite', None, []))
            self.assertNotIn('agent', args.queue_constraints)
            before_start()
            before_start()   # the first provider's start was refused: the next one of the same launch goes on
            return 0, {'address': 't1', 'provider': 'anthropic'}
        with patch('worker_launch.launch', side_effect=start), \
                patch('worker_launch.agent_setup.worker_provider_order', return_value=['openai', 'anthropic']), \
                patch.object(wq, 'provider_hold', return_value=False):
            self.assertEqual(wq.cmd_launch(self.args), 0)
        self.assertEqual(wq.alloc.read_parked()[0]['agent'], 'claude', 'the row names what started')

    def test_native_brief_selects_mac_and_supplies_platform_to_launcher(self):
        self.row.update(machine=None, brief='Run xcodebuild for the fix', where='any')
        wq.write([self.row])
        def start(args, *, placement, before_start):
            self.assertEqual(args.needs, 'macos')
            self.assertEqual(placement['name'], 'mac')
            before_start()
            return 0, {'address': 't1'}
        with patch('worker_launch.launch', side_effect=start):
            self.assertEqual(wq.cmd_launch(self.args), 0)

    def test_source_only_worktree_falls_back_to_verified_clone_or_next_host(self):
        self.row.update(machine=None, stalled_followup=True, cwd='/repo/worktrees/pr12',
                        project_root='/repo', brief='Finish PR #12 on its existing branch')
        for remote_root_origin, expected in [('git@example.test:team/test.git', 'box'),
                                             ('git@example.test:other/project.git', 'mac')]:
            wq.write([self.row])
            def origin(path, on, run, strict=False):
                if on and path.endswith('pr12'):
                    return ''
                return remote_root_origin if on else 'git@example.test:team/test.git'
            def start(args, *, placement, before_start):
                self.assertEqual(placement['name'], expected)
                self.assertEqual(args.cwd, '/repo' if expected == 'box' else '/repo/worktrees/pr12')
                if expected == 'box':
                    self.assertIn('own isolated worktree', args.brief)
                before_start()
                return 0, {'address': 'box/t5' if expected == 'box' else 't5'}
            with patch('boundaries.origin', return_value='git@example.test:team/test.git'), \
                    patch('worker_launch.destination_cwd', side_effect=lambda cwd, on, run, **kw: cwd), \
                    patch('worker_launch.targets', side_effect=lambda on, run: (on, on)), \
                    patch('worker_launch.checkout_origin', side_effect=origin), \
                    patch('worker_launch.launch', side_effect=start):
                self.assertEqual(wq.cmd_launch(self.args), 0)
            wq.alloc._write_rows(wq.alloc.reservations_path(), [])

    def test_transient_receipt_hold_recovers_and_permits_unrelated_refill(self):
        terminal = dict(address='box/t4', name='codex-2116', agent='codex', status='done')
        path = Path(self.row['cwd']) / 'receipt.json'
        path.write_text(json.dumps(dict(terminal, created_ms=99, needs='macos', cwd='/repo',
                                        provider='openai', brief='verify on Mac')))
        pr = dict(number=2116, title='native suite', isDraft=True)
        tasks = [row('legacy', boundary=None)]
        with patch('worker_launch.receipt_path', return_value=path), \
                patch('worker_liveness.hc_json', side_effect=[{}, dict(terminal, created_ms=99)]):
            wq.stalled([terminal], [pr], 100, apply=True, rows=tasks, boundary='work')
            self.assertTrue(tasks[-1]['constraints_pending'])
            self.assertTrue(wq.needs_refill(tasks))
            _, tasks, _ = wq.findings(tasks, {}, 100, MACHINES, apply=True, work=[('unrelated', 'fix')],
                                      boundary='work', hold=True)
            self.assertIn('unrelated', [r['label'] for r in tasks])
            wq.stalled([terminal], [pr], 120, apply=True, rows=tasks, boundary='work')
        followups = [r for r in tasks if r.get('stalled_followup')]
        self.assertEqual(len(followups), 1)
        self.assertNotIn('constraints_pending', followups[0])
        self.assertEqual(followups[0]['platform'], 'macos')

    def test_fresh_pinned_placement_reaches_launcher_and_binds_exactly_once(self):
        def start(args, *, placement, before_start):
            self.assertEqual(placement['name'], 'mac')  # box is cooler but outside this task's pin.
            self.assertEqual(args.queue_constraints['size'], 'big')
            self.assertEqual(args.queue_constraints['stage'], 'code')
            self.assertEqual(args.queue_constraints['machine'], 'mac')
            self.assertEqual(args.queue_constraints['kind'], 'general')
            self.assertEqual(args.queue_constraints['needs'], [])
            before_start()
            return 0, {'address': 't7'}
        with patch('worker_launch.launch', side_effect=start) as launch:
            self.assertEqual(wq.cmd_launch(self.args), 0)
            self.assertEqual(wq.cmd_launch(self.args), 1)
            self.assertEqual(launch.call_count, 1)
        self.assertEqual(len(wq.alloc._reserved(wq.now_ts())), 1)
        self.assertEqual(wq.alloc.read_parked()[0]['worker'], 't7')

    def test_before_start_refusal_releases_claim_and_reservation(self):
        with patch('worker_launch.launch', return_value=(2, {'error': 'checkout unavailable'})):
            self.assertEqual(wq.cmd_launch(self.args), 1)
        self.assertEqual(wq.alloc.read_parked()[0]['state'], 'queued')
        self.assertEqual(wq.alloc._reserved(wq.now_ts()), [])

    def test_all_absent_reclaims_only_claims_missing_from_a_readable_inventory(self):
        import argparse
        live_old = dict(self.row, label='#2464 live old name', decision_id='claimlive01', launch_attempted=True)
        live_new = dict(self.row, label='#2465 live new name', decision_id='claimlive02', launch_attempted=True)
        gone = dict(self.row, label='#2466 never started', decision_id='claimgone01', launch_attempted=True)
        dead = dict(self.row, label='dead terminal', decision_id='claimdead01', launch_attempted=True)
        elsewhere = dict(self.row, label='unreadable box', decision_id='claimelse01', launch_attempted=True, to='mac')
        unattempted = dict(self.row, label='not attempted', decision_id='claimnone01')
        wq.write([live_old, live_new, gone, dead, elsewhere, unattempted])
        terms = [{'name': wq.slug(live_old['label']) + '-claimlive0', 'state': 'live'},
                 {'name': wq.worker_name(live_new['label'], 'claimlive02'), 'state': 'live'},
                 {'name': wq.worker_name(dead['label'], 'claimdead01'), 'state': 'exited'}]
        def inventory(target):
            return terms if target and target['name'] == 'box' else None
        import contextlib
        import io
        out = io.StringIO()
        with patch.object(wq, 'target_inventory', side_effect=inventory) as read, contextlib.redirect_stdout(out):
            rc = wq.cmd_reclaim(argparse.Namespace(claim=None, confirmed_absent=False, all_absent=True))
        self.assertEqual(rc, 1)   # one claim's machine was unreadable
        self.assertEqual(read.call_count, 2)   # one inventory read per machine
        self.assertIn('reclaimed 2 absent claim(s); kept 2 live, 1 unverified (inventory unreadable: mac)', out.getvalue())
        state = {r['label']: r['state'] for r in wq.alloc.read_parked()}
        self.assertEqual(state, {'#2464 live old name': 'running', '#2465 live new name': 'running',
                                 '#2466 never started': 'queued', 'dead terminal': 'queued',
                                 'unreadable box': 'running', 'not attempted': 'running'})
        self.assertEqual(wq.cmd_reclaim(argparse.Namespace(claim=None, confirmed_absent=False, all_absent=False)), 2)
        # The CLI path: no per-claim lock wraps the bulk mode, so it never needs --claim and never self-deadlocks.
        out = io.StringIO()
        with patch.object(wq, 'target_inventory', side_effect=inventory), contextlib.redirect_stdout(out):
            self.assertEqual(wq.main(['reclaim', '--all-absent']), 1)
        self.assertIn('reclaimed 0 absent claim(s); kept 2 live, 1 unverified', out.getvalue())

    def test_a_brief_guard_refusal_steps_aside_so_the_next_item_takes_the_slot(self):
        refusal = 'Branch held: live worker box/t19h holds this branch.'
        with patch('worker_launch.launch', return_value=(2, {'error': refusal})):
            self.assertEqual(wq.cmd_launch(self.args), 1)
        refused = wq.alloc.read_parked()[0]
        self.assertEqual(refused['state'], 'queued')
        self.assertTrue(refused['brief_refused']['reason'].startswith('Branch held:'))
        loads = {'box': dict(LOAD), 'mac': dict(LOAD)}
        ts = refused['brief_refused']['at']
        nxt = dict(row('next item', at=99), cwd=self.row['cwd'], agent='codex')
        picked, _, why = wq.select([dict(refused, at=0), nxt], MACHINES, loads, ts + 60)
        self.assertEqual(picked['label'], 'next item', why)
        found, _, _ = wq.findings([refused], {}, ts=ts + 60, machines=MACHINES)
        self.assertTrue(any(f.startswith('run pinned suite waits, retried within 5 min: Branch held:') for f in found), found)
        picked, _, why = wq.select([dict(refused, at=0), nxt], MACHINES, loads, ts + wq.BRANCH_RETRY_S + 1)
        self.assertEqual(picked['label'], 'run pinned suite', why)
        # Every refusal steps aside, a claim nobody finds a worker for does not: its start is due again at once.
        wq.write([self.row])
        with patch('worker_launch.launch', return_value=(2, {'error': 'checkout unavailable'})):
            wq.cmd_launch(self.args)
        self.assertEqual(wq.alloc.read_parked()[0]['brief_refused']['reason'], 'checkout unavailable')

    def test_uncertain_start_requires_reconciliation_and_never_launches_twice(self):
        def unknown(args, *, placement, before_start):
            before_start()
            raise subprocess.TimeoutExpired('hc run', 60)
        with patch('worker_launch.launch', side_effect=unknown) as launch:
            self.assertEqual(wq.cmd_launch(self.args), 1)
            self.assertEqual(wq.cmd_launch(self.args), 1)
            self.assertEqual(launch.call_count, 1)
        def listing(rows):
            return subprocess.CompletedProcess([], 0, json.dumps({'terminals': rows}))
        with patch.object(wq.subprocess, 'run', side_effect=OSError()):
            self.assertEqual(wq.cmd_reclaim(self.args), 1)
        name = wq.worker_name(self.row['label'], self.args.claim)
        with patch.object(wq.subprocess, 'run', return_value=listing([{'name': name, 'state': 'live'}])):
            self.assertEqual(wq.cmd_reclaim(self.args), 1)
        with patch.object(wq.subprocess, 'run', return_value=listing([])):
            self.assertEqual(wq.cmd_reclaim(self.args), 0)
        self.assertEqual(wq.alloc.read_parked()[0]['state'], 'queued')

    def test_spare_capacity_dispatches_while_every_machine_has_active_workers(self):
        tasks = [row('open work'), row('another task')]
        found, _, _ = wq.findings(tasks, {}, ts=10, machines=MACHINES, apply=True,
                                   loads={'box': dict(LOAD), 'mac': dict(LOAD)}, active={'box': 2, 'mac': 1})
        self.assertTrue(any('CAPACITY:' in f and 'launch --claim' in f for f in found), found)
        self.assertEqual(sum(r['state'] == 'running' for r in tasks), 1)

    def test_stalled_followup_keeps_native_platform_and_portable_receipt_does_not_pin(self):
        terminal = dict(address='box/t4', name='codex-2116', created_ms=99, agent='codex', status='done')
        receipt = dict(terminal, on='box', cwd='/repo', provider='openai', needs='macos', brief='finish native tests')
        path = Path(self.row['cwd']) / 'receipt.json'
        pr = dict(number=2116, title='native suite', isDraft=True)
        with patch('worker_launch.receipt_path', return_value=path):
            path.write_text(json.dumps(receipt))
            tasks = []
            wq.stalled([terminal], [pr], ts=100, apply=True, rows=tasks, boundary='work')
            picked, result, why = wq.select(tasks, MACHINES, {'box': dict(LOAD), 'mac': dict(LOAD)}, 100)
            self.assertEqual(result['placements'][0]['name'], 'mac', why)
            self.assertIn('finish native tests', picked['brief'])
            path.write_text(json.dumps(dict(receipt, needs='any')))
            info = wq.source_constraints(terminal, [], 'work', '/repo')
            self.assertIsNone(info.get('machine'))
            path.write_text(json.dumps(dict(receipt, needs='linux')))
            info = wq.source_constraints(terminal, [], 'work', '/repo')
            self.assertEqual(info['platform'], 'linux')
            self.assertTrue(wq.alloc.queue_fits(info, MAC))


class DeferredPrQuestionProvenance(unittest.TestCase):
    def setUp(self):
        ClaimedLaunch.setUp(self)
        import obligations
        self.ob = obligations
        self.sid = 'native-answer'
        self.path = Path(self.row['cwd']) / 'native-answer.jsonl'
        self.question = 'Reply `fix voice` or `shelve voice`. #2383 work is paused.'
        self.env = patch.dict(os.environ, AGENT_DELEGATED_WORKER='0')
        self.env.start()
        self.addCleanup(self.env.stop)
        register = patch.object(obligations, 'register')
        register.start()
        self.addCleanup(register.stop)
        self.hold = obligations.capture_pr_question(self.row['cwd'], self.sid, self.question, 100)

    def frame(self, kind, text, at, origin='human'):
        import datetime
        return dict(type=kind, sessionId=self.sid, uuid=f'{kind}-{at}',
                    timestamp=datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat(),
                    origin={'kind':origin}, message=dict(content=text, **({'stop_reason':'end_turn'} if kind=='assistant' else {})))

    def write_frames(self, rows):
        self.path.write_text(''.join(json.dumps(row)+'\n' for row in rows))

    def intake(self, prompt="fix voice"):
        captured = []
        payload = dict(hook_event_name='UserPromptSubmit', session_id=self.sid, cwd=self.row['cwd'],
                       transcript_path=str(self.path), prompt=prompt)
        with patch.object(self.ob, '_now', return_value=200.5), patch.object(self.ob, 'capture_prompt'), \
                patch('prompt_hook.deferred_context', side_effect=lambda name,payload,*a,**kw: captured.append(payload) or ''):
            self.ob.hook(payload)
        return captured[0]

    def test_a_final_reply_after_intake_cannot_hide_the_native_answer(self):
        frames = [self.frame('assistant',self.question,100),self.frame('user','fix voice',200)]
        self.write_frames(frames)
        payload = self.intake()
        self.write_frames(frames+[self.frame('assistant','Work is resuming.',210)])
        self.ob.settle_pr_question(self.row['cwd'],payload)
        self.assertEqual(self.ob.store_state(self.row['cwd'])[0][self.hold['id']]['state'],'closed')

    def test_a_newer_prompt_cannot_hide_the_original_native_answer(self):
        frames = [self.frame('assistant',self.question,100),self.frame('user','fix voice',200)]
        self.write_frames(frames)
        payload = self.intake()
        self.write_frames(frames+[self.frame('user','one more thing',210)])
        self.ob.settle_pr_question(self.row['cwd'],payload)
        self.assertEqual(self.ob.store_state(self.row['cwd'])[0][self.hold['id']]['state'],'closed')

    def test_agent_quoted_older_and_shared_answers_keep_the_hold(self):
        for kind,text,at,origin in [('user','fix voice',200,'peer'),('user','fix voice',90,'human'),
                                   ('user','> fix voice',200,'human')]:
            self.write_frames([self.frame(kind,text,at,origin)])
            self.ob.settle_pr_question(self.row['cwd'],self.intake())
            self.assertEqual(self.ob.store_state(self.row['cwd'])[0][self.hold['id']]['state'],'open')
        self.ob.capture_pr_question(self.row['cwd'], self.sid, self.question.replace('#2383','#2399'), 100)
        self.write_frames([self.frame('user','fix voice',200)])
        self.ob.settle_pr_question(self.row['cwd'],self.intake())
        self.assertEqual(self.ob.store_state(self.row['cwd'])[0][self.hold['id']]['state'],'open')

    def test_a_merge_answer_is_noted_after_a_final_and_still_holds_the_work(self):
        question = self.question.replace('`fix voice`','`yes, merge it`')
        held = self.ob.capture_pr_question(self.row['cwd'],self.sid,question,100)
        frames=[self.frame('assistant',question,100),self.frame('user','yes, merge it',200)]
        self.write_frames(frames)
        payload=self.intake('yes, merge it')
        self.write_frames(frames+[self.frame('assistant','Acknowledged.',210)])
        self.ob.settle_pr_question(self.row['cwd'],payload)
        self.assertEqual(self.ob.store_state(self.row['cwd'])[0][held['id']]['state'],'open')
        self.assertIn('Simon chose yes, merge it',self.ob.store_state(self.row['cwd'])[0][held['id']]['next'])

    def test_a_relay_does_not_reuse_an_older_human_answer_with_the_same_words(self):
        self.write_frames([self.frame('user','fix voice',150),self.frame('user','fix voice',200,'peer')])
        self.ob.settle_pr_question(self.row['cwd'],self.intake())
        self.assertEqual(self.ob.store_state(self.row['cwd'])[0][self.hold['id']]['state'],'open')

    def test_a_native_input_from_another_session_is_never_borrowed(self):
        frame=self.frame('user','fix voice',200)
        frame['sessionId']='other-session'
        self.write_frames([frame])
        self.ob.settle_pr_question(self.row['cwd'],self.intake())
        self.assertEqual(self.ob.store_state(self.row['cwd'])[0][self.hold['id']]['state'],'open')
        self.write_frames([dict(type='session_meta',payload={'id':'other-session'}),
                           dict(type='event_msg',timestamp=frame['timestamp'],payload={'type':'user_message','message':'fix voice'})])
        self.ob.settle_pr_question(self.row['cwd'],self.intake())
        self.assertEqual(self.ob.store_state(self.row['cwd'])[0][self.hold['id']]['state'],'open')
        self.write_frames([dict(type='session_meta',payload={'id':self.sid}),
                           dict(type='event_msg',timestamp=frame['timestamp'],origin={'kind':'peer'},
                                payload={'type':'user_message','message':'fix voice'})])
        self.ob.settle_pr_question(self.row['cwd'],self.intake())
        self.assertEqual(self.ob.store_state(self.row['cwd'])[0][self.hold['id']]['state'],'open')

    def test_prior_question_retry_uses_the_same_intake_boundary(self):
        old = self.frame('assistant',self.question,100)
        self.write_frames([old,self.frame('user','fix voice',200)])
        payload=self.intake()
        self.write_frames([old,self.frame('user','fix voice',200),
                           self.frame('assistant',self.question.replace('#2383','#2399'),210)])
        self.ob.capture_prior_pr_question(self.row['cwd'],payload)
        questions=[row for row in self.ob.store_state(self.row['cwd'])[0].values() if row.get('source')=='pr-question']
        self.assertEqual([row['pr'] for row in questions],['2383'])


class ProactiveReconciliation(unittest.TestCase):
    setUp = ClaimedLaunch.setUp

    def test_both_producers_remove_nested_generated_repairs_but_preserve_source_requirements(self):
        root = self.row['cwd']
        pr = dict(number=2116, title='feature', statusCheckRollup=[dict(name='unit', conclusion='FAILURE')])
        term = dict(address='box/t4', name='codex-2116', agent='codex', status='done')
        requirement = 'Implement the feature. Integrate its named parent now and refresh main during final prep.'
        source = ('Continue PR #2116 (feature) in its isolated checkout. merge conflicts (DIRTY): '
                  'merge origin/main, resolve, rerun its gates. Keep the exact labels.'
                  '\nOriginal assignment: Repair PR #2116 in its isolated checkout: failing check Select work: '
                  'fix it and push. Return the repaired head for review. Leave merge and close pending.'
                  '\nOriginal assignment: ' + requirement)
        receipt = dict(cwd=root, boundary='work', brief=source, platform='any')
        with patch.object(wq,'source_constraints',side_effect=lambda *a: dict(receipt)):
            for via_event in (True, False):
                tasks = []
                if via_event:
                    wq.discover_event_work(tasks,root,wq.project_key(root),'work',[pr],[],[term],100)
                else:
                    wq.stalled([term],[pr],100,apply=True,rows=tasks,boundary='work',cwd=root)
                picked, _, reasons = wq.select(tasks,MACHINES,{'box':dict(LOAD),'mac':dict(LOAD)},100)
                self.assertIsNotNone(picked,reasons)
                self.assertIn('failing check unit',picked['brief'])
                self.assertIn('Keep the exact labels.',picked['brief'])
                self.assertIn(requirement,picked['brief'])
                self.assertNotIn('merge origin/main',picked['brief'])
                self.assertNotIn('failing check Select work',picked['brief'])

    def test_capacity_event_launches_an_automatically_queued_job_once_after_restart(self):
        import argparse
        from contextlib import ExitStack
        root = self.row['cwd']
        wq.write([])
        job = dict(label='automatic-capacity-job', cwd=root, project_root=root, boundary='work',
                   brief='Fix the script.', size='small', agent='codex', platform='any', priority='high', kind='general')
        wq.enqueue_busy_launch(job)
        args = argparse.Namespace(root=root, session='queue-owner', event_id='capacity-returned', json=True)
        def start(request, *, placement, before_start):
            self.assertEqual(request.job, 'small')
            self.assertEqual(placement['name'], 'box')
            before_start()
            return 0, {'address': 'box/t5'}
        with ExitStack() as stack:
            for target, value in [('worker_launch.repo_boundary', 'work'), ('worker_liveness.hc_json', {'terminals': []}),
                                  ('obligations.collect', ([], 0)), ('obligations._ledger_text', ''),
                                  ('worker_launch.checkout_origin', 'git@example.test:team/test.git')]:
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch('worker_launch.targets', side_effect=lambda on, run: (on, on)))
            stack.enter_context(patch('worker_launch.destination_cwd', side_effect=lambda cwd, on, run, **kw: cwd))
            stack.enter_context(patch.object(wq, 'open_prs', return_value=[]))
            launch = stack.enter_context(patch('worker_launch.launch', side_effect=start))
            result = wq.reconcile_event(args)
            self.assertTrue(result['launched'], result)
            self.assertEqual(wq.alloc.read_parked()[0]['size'], 'small')
            self.assertEqual(wq.reconcile_event(args), {'duplicate': True})
            launch.assert_called_once()

    def start_by_itself(self, event, clock=False, obligation_rows=(), terms=(), labels=None, prs=(), authors={}, run=wq.reconcile_event):
        """One real reconcile event against this queue with a fake native start: (result, addresses started)."""
        import argparse
        from contextlib import ExitStack
        started, self.asked_for = [], []
        def start(request, *, placement, before_start, parent_scope=None):
            before_start()
            self.asked_for.append(request)
            started.append('box/t%d' % (90 + len(started)))
            return 0, {'address': started[-1]}
        with ExitStack() as stack:
            for target, value in [('worker_launch.repo_boundary', 'work'), ('worker_liveness.hc_json', {'terminals': list(terms)}),
                                  ('obligations.collect', (list(obligation_rows), 0)), ('obligations._ledger_text', ''),
                                  ('worker_launch.checkout_origin', 'git@example.test:team/test.git'),
                                  ('scheduled_tasks.observer_parent', 't1')]:
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch('worker_launch.targets', side_effect=lambda on, run: (on, on)))
            stack.enter_context(patch('worker_launch.destination_cwd', side_effect=lambda cwd, on, run, **kw: cwd))
            # A folder that is not on this machine answers nothing, as git and gh do there.
            stack.enter_context(patch.object(wq, 'open_prs', side_effect=lambda root, **kw: [dict(p) for p in prs] if Path(root).is_dir() else []))
            stack.enter_context(patch.object(wq, 'known_prs', return_value={'': dict(at=wq.now_ts(), prs={str(p['number']): dict(p) for p in prs})}))
            stack.enter_context(patch('monitoring_only.origin_slug', return_value='o/r'))
            stack.enter_context(patch('obligations.pr_authors', side_effect=lambda root, asked: {n: authors.get(n, '') for n in asked if Path(root).is_dir()}, create=True))
            stack.enter_context(patch.object(wq, 'terminal_labels', side_effect=lambda *a, **kw: labels))
            stack.enter_context(patch('worker_launch.launch', side_effect=start))
            stack.enter_context(patch.dict(os.environ, AGENT_FLEET_CLOCK_EVENT='1' if clock else '0'))
            result = run(argparse.Namespace(root=self.row['cwd'], session='s', event_id=event,
                                                           drain_capacity=True, json=True))
        return result, started

    def test_a_job_that_rested_for_room_goes_on_before_any_new_one(self):
        """31 Dec 2026: four unfinished jobs rested by a message alone, and nothing woke them when their machine stood 82 % idle."""
        import lost_machine
        def rests(**more):
            return dict(row('half done', state='paused'), worker='box/t4', machine='box', agent='codex', cwd=self.row['cwd'], rested=1, **more)
        new = dict(row('new work'), agent='codex', cwd=self.row['cwd'], platform='any')
        chat = dict(address='box/t4', name='half-done', agent='codex', status='idle', labels={})
        def go(event, rows, told=True, terms=(chat,)):
            wq.write(rows)
            with patch.object(lost_machine, 'tell', return_value=told) as tell:
                result, started = self.start_by_itself(event, terms=terms)
            return [c.args[0] for c in tell.call_args_list], started, {r['label']: r['state'] for r in wq.alloc.read_parked()}, result
        said, started, states, result = go('room', [new, rests()])
        self.assertEqual((said, started, states), (['box/t4'], [], {'half done': 'running', 'new work': 'queued'}), result)
        for rested, wants in ((1, None), (None, 'half done')):   # a report leaves the one the pass wakes, so nobody wakes it twice
            kept = dict(rests(), rested=rested)
            taken = wq.take_next([kept], {}, 'box', ts=100, machines=MACHINES, loads={'box': dict(LOAD), 'mac': dict(LOAD)}, hold=False, reserve=False, to_pass=lambda r: True)[0]
            self.assertEqual(((taken or {}).get('label'), kept['state']), (wants, 'running' if wants else 'paused'), rested)
        said, started, states, result = go('deaf', [rests()], told=False)
        self.assertEqual((said, started, states), (['box/t4'], [], {'half done': 'paused'}), result)
        for why, rows, terms in (('a rest for another reason', [{k: v for k, v in rests().items() if k != 'rested'}], [chat]), ('it still saves its place', [rests()], [dict(chat, status='working')]),
                                 ('a hold', [rests(discovery_hold='his word')], [chat])):
            said, started, states, result = go(why, rows, terms=terms)
            self.assertEqual((said, started, states), ([], [], {'half done': 'paused'}), (why, result))

    def test_a_plan_used_too_fast_holds_normal_work_and_lets_high_work_start(self):
        ts = 1_800_000_000
        fast = {'box': dict(LOAD, accounts={'codex': {'primary': {'pct': 60, 'resets_at': ts + 5.5 * 86400, 'window_minutes': 10080}}})}
        def picked(*others, **more):
            return wq.select([dict(row('a job', at=ts), agent='codex', **more), *others], {'box': BOX}, fast, ts, provider_check=lambda agent: None)
        chosen, _, said = picked(dict(row('another', 'low', at=ts), agent='codex'))
        self.assertIsNone(chosen)
        self.assertEqual(said, 'held: 2 wait for the plan (codex plan 60% used after 21% of its week); high priority, money or access, and what he ordered start', 'one line for all')
        for more in (dict(priority='high'), dict(auto_launch=True), dict(past_queue='money-fault'), dict(merge_lane=True), dict(typed='work-ask-1')):
            self.assertEqual((picked(**more)[0] or {}).get('label'), 'a job', more)
        fast['box']['accounts'] = {}
        self.assertEqual(picked()[0]['label'], 'a job', 'no reading holds nothing')

    def test_a_worker_the_clock_starts_reports_to_who_asked_for_its_row(self):
        """30 Dec 2026: a lead's row was started by the clock on a server; the Orchestrator stood as its parent and no line named the lead."""
        import boundaries
        mine = boundaries.profile_of('git@example.test:team/test.git', self.row['cwd'])
        def seat(address, parent, state='live', **labels):
            return dict(address=address, parent=parent, name='', state=state, agent='codex', labels=labels)
        def lead(address, area, profile=mine, state='live'):
            return seat(address, 't1', state, role='sub-orchestrator', scope='project', profile=profile, area=area)
        top = seat('t1', None, role='orchestrator', profile=mine)
        checks, search, gone = lead('t10', 'pr-checks'), lead('t20', 'search'), lead('t20', 'search', state='exited')
        cases = [
            ('the lead that asked', dict(asked_by='t20'), [top, checks, search], ('t20', 'search')),
            ('a worker of a lead asked', dict(asked_by='t21'), [top, checks, search, seat('t21', 't20')], ('t20', 'search')),
            ('the lead is gone, its area has a new one', dict(asked_by='t20', asked_area='search'), [top, checks, gone, lead('t30', 'search')], ('t30', 'search')),
            ('the lead and its area are gone', dict(asked_by='t20', asked_area='search'), [top, checks, gone], ('t1', '')),
            ('a lead of another profile', dict(asked_by='t20'), [top, lead('t20', 'search', profile='elsewhere')], ('t1', '')),
            ('nobody asked, the standing area is live', {}, [top, checks, search], ('t10', 'pr-checks')),
            ('the Orchestrator asked', dict(asked_by='t1'), [top, checks], ('t1', '')),
            ('nobody could read the terminals', dict(asked_by='t20'), None, ('t1', ''))]
        for n, (why, asked, fleet, want) in enumerate(cases):
            wq.write([dict(self.row, state='queued', worker=None, decision_id=None, label='clock row %d' % n, auto_launch=True, machine=None, asked_at=1, told_late=1, **asked)])
            with patch.dict(os.environ, AGENT_SEATS='not json' if fleet is None else json.dumps(fleet)):
                result, started = self.start_by_itself('seat%d' % n, clock=True)
            self.assertEqual(started, ['box/t90'], (why, result))
            request, kept = self.asked_for[0], wq.alloc.read_parked()[0]
            self.assertEqual(request.parent, 't1', why + ': the verified parent stays')
            self.assertEqual((request.report_to['address'], request.report_to['area']), want, why)
            self.assertEqual(kept['reports_to'], want[0], why)
            self.assertEqual(kept.get('asked_by'), asked.get('asked_by'), why + ': the row lost its caller')
            self.assertFalse({'asked_at', 'told_late'} & set(kept), why + ': a late message would still be owed')

    def test_a_report_leaves_a_new_start_to_the_pass(self):
        """31 Dec 2026: a report claimed the next row and printed its launch line into a chat that was compacted 49 s later; nobody started it."""
        import scheduled_tasks
        def queue(**extra):
            wq.write([dict(self.row, state='running', worker='box/t3', to='box', label='done one', decision_id='d' * 32, started_at=1),
                      dict(self.row, state='queued', worker=None, decision_id=None, label='free one', machine=None, **extra)])
        for root, claimed in ((self.row['cwd'], False), ('', True)):   # no watch: nobody else would start it
            queue()
            out, asked = io.StringIO(), []
            def ask():
                with wq.queue_lock(wait=False):   # the pass it asks for must find the queue free
                    asked.append(1)
            with patch.object(scheduled_tasks, 'watched_root', return_value=root), patch.object(scheduled_tasks, 'ask_pass', side_effect=ask), \
                    patch('worker_launch.checkout_origin', return_value='git@example.test:team/test.git'), patch('boundaries.origin', return_value='git@example.test:team/test.git'), \
                    patch('sys.stdout', out):
                self.assertEqual(wq.main(['report', '--worker', 'box/t3', '--status', 'done']), 0)
            kept, = wq.alloc.read_parked()
            self.assertEqual((kept['state'] == 'running', bool(kept.get('decision_id')), 'launch: ' in out.getvalue()), (claimed,) * 3, out.getvalue())
            self.assertEqual(asked, [1])
            if not claimed:
                self.assertIn('stays queued', out.getvalue())
                self.assertEqual(self.start_by_itself('after-report', clock=True)[1], ['box/t90'])

    def test_a_report_still_hands_a_live_chat_its_own_work(self):
        mine = dict(self.row, state='queued', worker=None, decision_id=None, label='follow-up', machine=None)
        done = dict(self.row, state='running', worker='box/t3', to='box', label='done one', decision_id='d' * 32, started_at=1)
        with patch('boundaries.origin', return_value='git@example.test:team/test.git'), patch('agent_roles.role_of', return_value='worker'):
            lines, rows, _ = wq.apply_report([dict(done), dict(mine, owner='box/t3')], {}, 'box/t3', 'done', watched=self.row['cwd'])
            self.assertTrue(lines[0].startswith('send: follow-up'), lines)
            lines, rows, _ = wq.apply_report([dict(done), dict(mine, state='paused', worker='box/t4', machine='box', agent='codex')], {}, 'box/t3', 'done', watched=self.row['cwd'])
            self.assertTrue(lines[0].startswith('resume: follow-up'), lines)
            lines, rows, _ = wq.apply_report([dict(done), dict(mine, owner='box/t7')], {}, 'box/t3', 'done', watched=self.row['cwd'])
            self.assertEqual((rows[0]['state'], 'owner' in rows[0]), ('queued', False), 'a row its worker cannot take is a new start')
            for more in (dict(stalled_followup=True), dict(project_key='another/project')):   # no pass of this watch would start these
                lines, rows, _ = wq.apply_report([dict(done), dict(mine, **more)], {}, 'box/t3', 'done', watched=self.row['cwd'])
                self.assertTrue(lines[0].startswith('launch: follow-up'), (more, lines))
            found, rows, _ = wq.findings([dict(mine)], {}, apply=True, active={}, watched=self.row['cwd'])
            self.assertEqual((rows[0]['state'], [l for l in found if 'launch' in l], sum('stays queued' in l for l in found)), ('queued', [], 1), found)
            for own, more in ((mine, 0), (dict(mine, owner='box/t3'), 1)):   # the message hook hands out by the same rule
                lines, _, _ = wq.apply_report([dict(done), dict(own)], {}, 'box/t3', 'done', watched=self.row['cwd'], defer=True)
                self.assertEqual(len(lines), more, lines)

    def test_a_job_a_lead_wrote_starts_by_itself_and_reports_to_that_lead(self):
        """31 Dec 2026: a job queued with its lead as owner was left out of every pass without a word, while two machines had room."""
        import boundaries
        mine = boundaries.profile_of('git@example.test:team/test.git', self.row['cwd'])
        fleet = [dict(address=a, parent=p, name='', state='live', status='working', agent='claude-code', labels=dict(role=role, scope='project', profile=mine, **more)) for a, p, role, more in (
            ('t1', None, 'orchestrator', {}), ('t10', 't1', 'sub-orchestrator', dict(area='checks')), ('t11', 't1', 'reviewer', {}), ('t12', 't10', 'worker', {}))]
        roles = {t['address']: t['labels'] for t in fleet}
        for n, (owner, starts, told) in enumerate((('t1', True, 't1'), ('t10 checks', True, 't10'), ('t11', True, None), ('orchestrator', True, None),
                                                   ('t12', False, 't12'), ('t99', False, 't99'))):
            row = dict(self.row, state='queued', worker=None, decision_id=None, label='lead row %d' % n, machine=None, owner=owner, discovery_hold=None)
            wq.write([row])
            with patch.dict(os.environ, AGENT_SEATS=json.dumps(fleet)), patch.object(wq.alloc, 'log_rows') as log:
                result, started = self.start_by_itself('lead%d' % n, clock=True, terms=fleet, labels=roles, run=wq.cmd_reconcile)
            kept, line = wq.alloc.read_parked()[0], next(r for c in log.call_args_list for r in c.args[0] if r.get('t') == 'queue-reconcile-result')
            self.assertEqual(bool(started), starts, (owner, line))
            if starts:
                if told:
                    self.assertEqual(self.asked_for[0].report_to['address'], told, owner)
                self.assertNotIn('left_out', line)
            else:
                why = f'its owner {told} goes on with it'
                self.assertEqual((line['left_out'], kept['left_out']), ({why: [row['label']]}, why), owner)
                self.assertEqual(wq.left_out_line([kept]), f'LEFT OUT: 1: {why} ({row["label"]})')

    def test_a_row_left_out_says_why_and_a_held_or_offered_one_does_not(self):
        rows = [dict(label='held', discovery_hold='x', left_out='old'), dict(label='far', cwd='/b'), dict(label='mine', boundary='personal'), dict(label='old', stalled_followup=True),
                dict(label='gone', source_id='p/ob/1'), dict(label='offered'), dict(label='runs', state='running')]
        for r in rows:
            r.setdefault('state', 'queued')
        got = wq.left_out(rows, [rows[5]], lambda r: r.get('cwd') != '/b', 'work', set())
        self.assertEqual(list(got.values()), [['far'], ['mine'], ['old'], ['gone']])
        self.assertEqual([r['label'] for r in rows if 'left_out' in r], ['far', 'mine', 'old', 'gone'])
        self.assertFalse(wq.left_out_line([]))

    def test_whoever_waits_for_the_queue_says_so(self):
        """31 Dec 2026: a `park` stood 25 s without a word while a pass held the queue."""
        import threading
        out, inside = io.StringIO(), []
        def wait():
            with wq.queue_lock():
                inside.append(1)
        with patch.object(wq, 'LOCK_TELL_S', .3), patch('sys.stderr', out):
            with wq.queue_lock():
                other = threading.Thread(target=wait)
                other.start()
                other.join(1)
                self.assertEqual((inside, out.getvalue().count('waits until it is free')), ([], 1))
            other.join(5)
            said = out.getvalue()
            with wq.queue_lock():
                pass
        self.assertEqual((inside, out.getvalue()), ([1], said), 'a free queue says nothing')

    def test_a_claim_launched_by_hand_goes_to_the_lead_of_its_area_too(self):
        import argparse
        seen, leads = [], {'subs': {}, 'tops': []}
        with patch('agent_roles.seats', return_value=leads), patch.object(wq, 'paused', return_value=''), patch.object(wq, 'agent_terminals', return_value=[]), \
                patch.object(wq, 'prepare_launch', side_effect=lambda args: seen.append(args.live) or 75):
            self.assertEqual(wq.cmd_launch(argparse.Namespace(claim='by-hand')), 75)
        self.assertEqual(seen, [leads], 'the launch did not read who leads')

    def draft_start(self, question='', paused=None, event='e1', **pr):
        """Does the clock start a worker on a draft PR, given the Orchestrator's question list and an ended session?"""
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        (folder / 'questions-1-jan.md').write_text('# old list\n| **design yes** | [#4100](https://github.com/o/r/pull/4100) |\n')
        os.utime(folder / 'questions-1-jan.md', (1, 1))
        (folder / 'questions-2-jan.md').write_text('See https://github.com/o/r\n' + question)
        ended = [{'address': 'box/t8', 'agent': 'env', 'state': 'finished', 'name': 'pr-4100-new-table-1a2b'}] if paused is not None else []
        wq.write([])
        with patch.dict(os.environ, AGENT_QUESTIONS_DIR=str(folder)):
            result, started = self.start_by_itself(event, clock=True, terms=ended, labels=paused,
                                                   prs=[dict(dict(number=4100, title='New table', isDraft=True, headRefOid='a', state='OPEN'), **pr)])
        return started, next((r for r in wq.alloc.read_parked() if '4100' in r['label']), None), result

    def test_the_clock_starts_nobody_on_a_draft_that_waits_for_his_answer(self):
        asks = '| **design yes** / changes | [#4100](https://github.com/o/r/pull/4100), the new table | design yes |\n'
        self.assertEqual(self.draft_start(event='e0')[0], ['box/t90'], 'a draft nobody waits for goes on')
        for event, line in enumerate((asks, '- #4100 (new table): `merge 4100` (rec) / `hold 4100`.\n')):
            started, held, result = self.draft_start(line, event='q%d' % event)
            self.assertEqual((started, held), ([], None), result)
        other = '| **merge 4000** / wait | #4000 the first table | After #4100 |\n'
        self.assertEqual(self.draft_start(other, event='q9')[0], ['box/t90'], 'only named beside another question')
        listed = '## Our open PRs with no question for you yet\n| [#4100](https://github.com/o/r/pull/4100) new table | Checks. Owner t7 |\n'
        self.assertEqual(self.draft_start(listed, event='q10')[0], [], 'its owner has it')
        broken = dict(isDraft=False, statusCheckRollup=[dict(name='unit', conclusion='FAILURE')])
        self.assertEqual(self.draft_start(event='q11', **broken)[0], ['box/t90'], 'a repair nobody waits for goes on')
        self.assertEqual(self.draft_start(asks, event='q12', **broken)[0], [], 'a repair is a start too')
        real, looks = wq.pr_waits, []
        def later(*args, strict=False, **kw):   # the question came after the pass had chosen it: only the look at the start sees it
            looks.append(strict)
            return real(*args, strict=strict, **kw) if strict else {}
        with patch.object(wq, 'human_pr_actions', side_effect=lambda items: {'4100': 'repair'}):   # this one gives a row its repair label
            self.assertEqual(self.draft_start(event='q14', **broken)[0], ['box/t90'], 'a repair nobody waits for goes on')
            self.assertTrue(any(r['label'].startswith('Repair prerequisites') for r in wq.alloc.read_parked()))
            with patch.object(wq, 'pr_waits', side_effect=later):
                self.assertEqual(self.draft_start(asks, event='q15', **broken)[0], [], 'a repair is asked about again at the start')
                self.assertIn(True, looks, 'the pass itself chose it')
        with patch.object(wq, 'pr_waits', side_effect=later):
            self.assertEqual(self.draft_start(asks, event='q13', **broken)[0], [], 'and so is any other row')

    def test_a_live_agent_keeps_its_own_pull_request(self):
        # 24 Dec 2026, #2838: one minute after its own agent opened it, the queue sent a second worker to it.
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        ago = lambda **kw: (datetime.now(timezone.utc) - timedelta(**kw)).strftime('%Y-%m-%dT%H:%M:%SZ')
        old, new = (dict(createdAt=ago(**at), headRefName='new-table') for at in (dict(days=3), dict(minutes=1)))
        agent = [{'address': 'box/t7', 'agent': 'claude-code', 'state': 'live', 'labels': {}, 'name': 'another-task', 'cwd': '/home/me/' + Path(self.row['cwd']).name}]
        answers = []
        with patch('worker_launch.on_machine', side_effect=lambda on, command, run: answers and answers.pop() or None) as asked:
            for event, (reply, want) in enumerate(((SimpleNamespace(stdout='chat 1 in /w/new-table\n'), []), (None, []), (SimpleNamespace(stdout=''), ['box/t90']))):
                answers[:] = [reply] if reply else []
                started, held, result = self.start_with(agent, 'z%d' % event, old)
                self.assertEqual(started, want, (event, result))
                if not want:
                    self.assertIn(wq.LIVE_BRANCH, result['result'])
            self.assertIn("branch-users o/r new-table", asked.call_args[0][1])
            self.assertEqual(self.start_with([], 'z9', old)[0], [], 'an unreadable list of live agents starts nobody')
            answers[:] = [SimpleNamespace(stdout='')]
            started, held, result = self.start_with(agent, 'y1', new)
            self.assertEqual(started, [], 'the agent that opened it today is in the cloud or on a machine nobody asked')
            self.assertIn(wq.YOUNG_PULL, str(result) + str(held))
            answers[:] = [SimpleNamespace(stdout='')]
            with patch.object(wq, 'owner_gone', return_value=True):
                self.assertEqual(self.start_with(agent, 'y2', new)[0], ['box/t90'], 'an owner known to be gone holds nothing')
        rows = [dict(row('#4100 New table'), cwd=self.row['cwd'], source_id='p/pr/4100'), dict(row('merge #4100'), cwd=self.row['cwd'], source_id='p/ob/h1')]
        for hours, want in ((2, wq.YOUNG_PULL), (25, None)):
            wq.hold_waiting(rows, self.row['cwd'], [dict(number=4100, createdAt=ago(hours=hours))], {})
            self.assertEqual([r.get('discovery_hold') for r in rows], [want, None], 'an order that names it is somebody else\'s word')

    def test_a_row_that_waits_for_a_person_or_is_given_back_never_ends_the_pass(self):
        """31 Dec 2026: 112 passes in 3.2 hours took the same first row, gave it back and ended; 20 of the 38 rows said to be next were ready."""
        import contextlib
        from datetime import datetime, timedelta, timezone
        ago = lambda hours: (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime('%Y-%m-%dT%H:%M:%SZ')
        first, free = (dict(number=n, title=title, isDraft=True, headRefOid=str(n)[0] * 40, state='OPEN', createdAt=ago(hours))
                       for n, title, hours in ((4100, 'New table', 2), (4200, 'Free work', 72)))
        gates = Path(os.environ['AGENT_ORCHESTRATOR_LOG']).with_name('landing-gates.jsonl')
        def drain(args):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                wq.cmd_reconcile(args)
            return json.loads(out.getvalue())
        def start(event, *prs, ordered=(), refuse=()):
            wq.write([dict(row(f"#{p['number']} {p['title']}", at=i), cwd=self.row['cwd'], project_root=self.row['cwd'], boundary='work', platform='any', agent='codex',
                           source_id=f"{wq.project_key(self.row['cwd'])}/pr/{p['number']}", refilled=True) for i, p in enumerate(prs)])
            with patch.object(wq, 'branch_in_use', side_effect=lambda near, branch, *a: refuse and refuse.pop()), \
                    patch.object(wq.alloc, 'merge_order_prs', return_value=set(ordered)):
                result, _ = self.start_by_itself(event, clock=True, prs=[dict(p, headRefName='b') for p in prs], labels={}, run=drain)
            return [request.name.split('-')[0] for request in self.asked_for], result, {r['label'][:5]: r.get('discovery_hold') or (r.get('brief_refused') or {}).get('reason')
                                                                                          for r in wq.alloc.read_parked()}
        self.addCleanup(lambda: gates.unlink(missing_ok=True))
        gates.unlink(missing_ok=True)
        for event, prs, more, why in (
                ('young', (first, free), {}, wq.YOUNG_PULL),
                ('given back', (dict(first, createdAt=ago(72)), free), dict(refuse=[wq.LIVE_BRANCH + ': box']), wq.LIVE_BRANCH + ': box')):
            started, result, held = start(event, *prs, **more)
            self.assertEqual((len(started), held['#4100']), (1, why), (event, result))
            self.assertEqual(result['launched_count'], 1, (event, result))
            self.assertIsNone(held['#4200'], event)
        gates.write_text(json.dumps(dict(repo='o/r', pr=4100, head='4' * 40, source='gate', result='PASS')) + '\n')
        ready = dict(first, createdAt=ago(72))
        started, result, held = start('ready', ready, free)
        self.assertEqual((len(started), held), (1, {'#4100': wq.MERGE_WORD, '#4200': None}), result)
        reminder = wq.queue_reminder([dict(row('#4100 New table'), discovery_hold=wq.MERGE_WORD), row('#4200 Free work')])
        self.assertIn('#4200', reminder)
        self.assertNotIn('#4100', reminder)
        self.assertIn(wq.MERGE_WORD + ': #4100', wq.waits_line([dict(row('#4100 New table'), discovery_hold=wq.MERGE_WORD)]))
        self.assertEqual(len(start('pushed again', dict(ready, headRefOid='5' * 40))[0]), 1, 'a new commit makes it work again')
        self.assertEqual(len(start('his word', ready, ordered={'4100'})[0]), 1, 'his order makes it work again')
        asked = [dict(row('repair the table of #4100'), cwd=self.row['cwd'], source_id='p/ob/h1')]
        with patch('monitoring_only.origin_slug', return_value='o/r'):
            wq.hold_waiting(asked, self.row['cwd'], [ready], {})
        self.assertIsNone(asked[0].get('discovery_hold'), 'what somebody asked for never waits for the merge word')

    def test_an_hour_without_a_start_says_why(self):
        def log(*rows):
            Path(os.environ['AGENT_ORCHESTRATOR_LOG']).write_text(''.join(json.dumps(r, separators=(',', ':')) + '\n' for r in rows))
        back = [dict(t='queue-requeued', at='2026-12-31T05:%02d:00Z' % m, label='#4100 New table', reason='opened today') for m in range(3)]
        end = dict(t='queue-reconcile-result', at='2026-12-31T05:10:00Z', held='paused by his order')
        since = wq.log_epoch(back[0])
        kept = Path(os.environ['AGENT_ORCHESTRATOR_LOG'])
        before = kept.read_text() if kept.exists() else ''
        self.addCleanup(lambda: kept.write_text(before))
        log(*back, end, dict(end, held='queue busy'))
        self.assertEqual(wq.no_start(since), '3 x #4100 New table opened today; 1 x paused by his order')
        self.assertEqual(wq.no_start(since + 60), '2 x #4100 New table opened today; 1 x paused by his order', 'only what was said since then')
        log(*back, dict(t='queue-started', at='2026-12-31T05:20:00Z', label='x'))
        self.assertEqual(wq.no_start(since), '')
        log()
        self.assertEqual(wq.no_start(since), 'no pass gave a reason')

    def test_a_brief_that_starts_after_a_merge_waits_for_it(self):
        from datetime import datetime, timedelta, timezone
        old, cwd = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime('%Y-%m-%dT%H:%M:%SZ'), self.row['cwd']
        def holds(brief, *open_, hold=None, label='repair the export'):
            r = dict(row(label), cwd=cwd, brief=brief, **({'discovery_hold': hold} if hold else {}))
            wq.hold_waiting([r], cwd, [dict(number=n, createdAt=old) for n in open_], {})
            return r.get('discovery_hold')
        both = 'Read and do export.md. Start only after #4100 and #4200 are merged. Report to t9.'
        self.assertEqual(holds(both, 4100, 4200, 4300), wq.AFTER_PULL + '#4100, #4200')
        self.assertEqual(holds(both, 4200, hold=wq.AFTER_PULL + '#4100, #4200'), wq.AFTER_PULL + '#4200', 'one is in, the other is still open')
        self.assertIsNone(holds(both, 4300, hold=wq.AFTER_PULL + '#4200'), 'both are in: it starts')
        for text in ('Start it once #4100 is live.', 'Do not start before #4100 is merged', 'Start after #4100 merges.', 'Start only after the merge of #4100.', 'Start once PR 4100 is on main', 'Start when v1.2 is out and https://example.com/a/b/pull/4100 is merged'):
            self.assertEqual(holds(text, 4100), wq.AFTER_PULL + '#4100', text)
        for text in ('Repair #4100. Only after the tests are green push it.', 'After #4100 was opened the page broke.', 'Start now. #4100 is live.', 'Merge #4100, wait until #4100 is live, then smoke it', 'Do not wait until #4100 is merged', 'Repair it. Wait until CI is green and #4100 is merged, then clean up'):
            self.assertIsNone(holds(text, 4100), text)
        self.assertEqual(holds('Start only after #4100 and #4200 are merged', 4100, 4200, label='merge-4100'), wq.AFTER_PULL + '#4200', 'it never waits for its own pull request')
        self.assertEqual(holds(both, hold=wq.AFTER_PULL + '#4200'), wq.AFTER_PULL + '#4200', 'a list that could not be read frees nothing')
        self.assertEqual(holds(both, 4100, hold='kept by another reason'), 'kept by another reason')

    def test_the_chats_of_a_branch_are_the_live_ones_that_work_on_it(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        repo, folder = home / 'repo', home / 'trees' / 'new-table'
        git = lambda *a: subprocess.run(['git', '-C', str(repo), '-c', 'user.name=x', '-c', 'user.email=x@example.test', *a], check=True, capture_output=True)
        repo.mkdir()
        git('init', '-q'), git('commit', '-q', '--allow-empty', '-m', 'one'), git('worktree', 'add', '-q', '-b', 'new-table', str(folder))
        folder = folder.resolve()
        def claude(name, pid, **entry):
            for part, text in (('sessions/%s.json' % name, json.dumps(dict(pid=pid, sessionId=name))), ('projects/p/%s.jsonl' % name, json.dumps(entry, separators=(',', ':')) + '\n')):
                (home / '.claude-own' / part).parent.mkdir(parents=True, exist_ok=True)
                (home / '.claude-own' / part).write_text(text)
        gone = subprocess.Popen(['true'])
        gone.wait()
        claude('on-branch', os.getpid(), gitBranch='new-table', cwd='/elsewhere')
        claude('in-folder', os.getpid(), gitBranch='HEAD', cwd=str(folder) + '/site')
        claude('longer-name', os.getpid(), gitBranch='new-table-2', cwd=str(folder) + '-2', text='see ' + str(folder))
        claude('ended', gone.pid, gitBranch='new-table', cwd=str(folder))
        day = home / '.codex/sessions/2026/12/24'
        day.mkdir(parents=True)
        for name, text, hours in (('works', '{"arguments":"{\\"workdir\\":\\"%s\\"}"}' % folder, 1), ('quiet', '{"cwd":"%s"}' % folder, 5), ('mentions', 'worktree %s' % folder, 1)):
            (day / f'rollout-{name}.jsonl').write_text(text)
            os.utime(day / f'rollout-{name}.jsonl', (wq.now_ts() - hours * 3600,) * 2)
        with patch('repo_freshness.locate', return_value=repo):
            self.assertEqual(sorted(line.split()[1] for line in wq.branch_users('o/r', 'new-table', home)), ['in-folder', 'on-branch', 'rollout-works'])
            self.assertEqual(wq.branch_users('o/r', 'no-such-branch', home), [])

    def test_what_a_round_reads_over_a_network_is_read_at_the_same_time(self):
        """31 Dec 2026: one after the other they took 12 to 18 of a round's 26 s, and at a load of 65 two rounds of four ended at their limit."""
        import threading
        there = {name: threading.Event() for name in ('loads', 'pulls', 'folders')}
        def read(name, answer):
            def look(*a, **k):
                there[name].set()
                self.assertTrue(all(other.wait(20) for other in there.values()), f'{name} was read alone')
                return answer
            return look
        def run(args):
            with patch.object(wq.alloc, 'live_loads', side_effect=read('loads', ({'mac': dict(LOAD), 'box': dict(LOAD)}, []))), \
                    patch.object(wq, 'open_prs', side_effect=read('pulls', [])), patch.object(wq, 'read_folders', side_effect=read('folders', None)):
                return wq.reconcile_event(args)
        with patch.object(wq, 'quota_hold', return_value='held'):
            self.assertIn('held', self.start_by_itself('quota', labels={}, run=run)[0])
        self.assertFalse(any(other.is_set() for other in there.values()), 'a round that may start nothing reads nothing')
        self.start_by_itself('together', labels={}, run=run)
        self.assertTrue(all(other.is_set() for other in there.values()))

    def test_a_pass_picks_by_the_last_pull_requests_while_the_next_read_runs(self):
        """31 Dec 2026: two rows waited ten minutes beside a free machine; every pass was cut while it waited for GitHub."""
        import threading
        read, seen = threading.Event(), []
        def slow(*a, **k):
            self.assertTrue(read.wait(20), 'the pass waited for the slow read')
            return [dict(number=2)]
        def discover(rows, root, project, boundary, prs, *a):
            seen.append(prs)
            read.set()
            return [], []
        args = argparse.Namespace(root=self.row['cwd'], session='s', event_id=None, pass_facts={}, check_snapshot=[])
        with patch('worker_launch.repo_boundary', return_value='work'), patch.object(wq, 'quota_hold', return_value=False), patch.object(wq, 'paused', return_value=''), \
                patch('worker_liveness.hc_json', return_value={'terminals': []}), patch.object(wq, 'terminal_labels', return_value={}), \
                patch('obligations.collect', return_value=([], 0)), patch('obligations._ledger_text', return_value=''), patch.object(wq, 'read_folders'), \
                patch.object(wq, 'hold_waiting', return_value={}), patch.object(wq, 'discover_event_work', side_effect=discover), \
                patch.object(wq, 'open_prs', side_effect=slow), patch.object(wq, 'last_prs', side_effect=lambda root, age=None: None if age else [dict(number=1)]) as last:
            wq.prepare_reconcile(args)
            self.assertEqual((seen, args.check_snapshot), ([[dict(number=1)]], []), 'only a fresh read is evidence for the check')
            self.assertEqual(args.pass_facts['prs'].result(), [dict(number=2)])
            wq.prepare_reconcile(args)   # the next claim of the same drain has the new answer
            self.assertEqual((seen[1], last.call_count), ([dict(number=2)], 2))
            args.pass_facts = {}
            with patch.object(wq, 'last_prs', return_value=[dict(number=1)]), patch.object(wq, 'open_prs') as opened:   # an answer of the last two minutes
                wq.prepare_reconcile(args)
            self.assertEqual((seen[2], opened.call_count, args.check_snapshot), ([dict(number=1)], 0, [dict(number=2)]), 'a pass this soon reads none')

    def test_the_last_pull_requests_count_for_five_minutes_and_only_when_the_read_was_good(self):
        with tempfile.TemporaryDirectory() as d, patch('monitoring_only.origin_slug', return_value='o/r'), patch.dict(os.environ):
            os.environ.pop('WORK_QUEUE_PRS', None)
            for more, want in ((dict(ok=True, at=time.time() - 200), []), (dict(ok=True, at=time.time() - wq.PR_LAST_S - 1), None), (dict(ok=False, at=time.time()), None)):
                with patch.object(wq, 'read_pr_cache', return_value=dict(prs=[], **more)):
                    self.assertEqual(wq.last_prs(d), want, more)

    def test_a_pass_rests_only_on_a_good_answer_of_two_minutes(self):
        with tempfile.TemporaryDirectory() as d, patch('monitoring_only.origin_slug', return_value='o/r'), patch.dict(os.environ):
            os.environ.pop('WORK_QUEUE_PRS', None)
            for ok, age, want in ((True, 20, []), (True, wq.PR_REST_S + 1, None), (False, 20, None)):
                with patch.object(wq, 'read_pr_cache', return_value=dict(prs=[], ok=ok, at=time.time() - age)):
                    self.assertEqual(wq.last_prs(d, wq.PR_REST_S), want, (ok, age))

    def test_a_cut_pass_says_where_it_stood(self):
        def cut(args):
            args.stage('history')
            args.stage('pull requests')
            raise wq.ReconcileDeadline()
        with patch.object(wq, 'reconcile_event', side_effect=cut), patch.object(wq, 'tell_late'), patch.object(wq, 'check_window', return_value=None), \
                patch.object(wq.alloc, 'log_rows') as log, redirect_out():
            wq.cmd_reconcile(argparse.Namespace(event_id='e', session='s', json=True))
        row = log.call_args.args[0][0]
        self.assertIn('event deadline', row['held'])
        self.assertEqual([name for name, _, _ in row['stages']], ['begin', 'history', 'pull requests'])

    def test_a_row_whose_work_waits_says_for_what(self):
        """31 Dec 2026: 30 rows said that their source was gone; 20 stood in the list of questions and 10 were open asks."""
        cwd, key = self.row['cwd'], wq.project_key(self.row['cwd'])
        rows = [dict(row(label), cwd=cwd, source_id=f'{key}/{sid}', refilled=True) for label, sid in (
            ('#4100 New table', 'pr/4100'), ('ob a', 'ob/a'), ('ob b', 'ob/b'), ('ob c', 'ob/c'))]
        listed = wq.LISTED_OWNER + ': t9'
        asks = [dict(id='a', kind='self', status='blocked', state='blocked', next='wait for the bank'), dict(id='b', kind='self', status='waiting', state='open', item='read ABC-12 again', at=wq.now_ts(), when='2027-01-02')]
        for _ in range(2):   # the second pass finds the reasons of the first
            wq.discover_event_work(rows, cwd, key, 'work', [dict(number=4100, title='New table', headRefOid='a' * 40)], asks, [], wq.now_ts(), waits={'4100': listed})
            self.assertEqual([r['discovery_hold'] for r in rows], [listed, wq.BLOCKED_HOLD + 'wait for the bank', wq.OPEN_ASK, wq.SOURCE_GONE])

    def test_the_lead_of_an_area_says_whether_a_pull_request_the_queue_chose_starts(self):
        """31 Dec 2026: all 16 drafts that looked free had a worker, saved work or a hold of his that no record named."""
        cwd, key = self.row['cwd'], wq.project_key(self.row['cwd'])
        pick, repair, asked = (dict(row(label), cwd=cwd, source_id=f'{key}/{sid}', **more) for label, sid, more in (
            ('#4100 New table', 'pr/4100', {}), ('Repair prerequisites #4200', 'repair/4200', {}), ('#4300 Asked for', 'pr/4300', dict(auto_launch=True))))
        rows, lead = [pick, repair, asked], dict(terms={}, subs={'t5': dict(scope='project', profile='work', area='checks', blocked=False)}, tops={'t1'}, reviewers=set(), me={})
        said, heads = [], [dict(number=n, headRefOid='a' * 40) for n in (4100, 4200, 4300)]
        def held(leads, prs=heads, sent=True, order=()):
            for r in rows:
                r.pop('discovery_hold', None)
            with patch('agent_roles.seats', return_value=leads), patch('boundaries.profile_of', return_value='work'), patch('agent_roles.load', return_value={'sub-orchestrator': dict(standing_area='checks')}), \
                    patch.object(wq, 'lead_order', return_value=dict(prs=list(order))), patch('lost_machine.tell', side_effect=lambda to, text: said.append((to, text)) or sent):
                wq.ask_leads(rows, rows, cwd, prs, {})
            return [r.get('discovery_hold') for r in rows]
        self.assertEqual(held(lead, sent=False), [wq.LEAD_ASKED + 't5', None, None], 'a repair and a row somebody asked for go on')
        self.assertEqual(held(lead)[0], wq.LEAD_ASKED + 't5')
        self.assertEqual(([to for to, _ in said], said[1][1].count('#4')), (['t5', 't5'], 1), 'one the lead never got is asked again')
        held(lead)
        self.assertEqual(len(said), 2, 'once per head')
        held(lead, [dict(heads[0], headRefOid='b' * 40)])
        self.assertEqual(len(said), 3, 'a new commit asks again')
        self.assertEqual(held(lead, order=['4100']), [None] * 3, 'the written order is his lead agent\'s word')
        self.assertEqual(held(dict(lead, subs={})), [None] * 3, 'no live lead: the launch\'s own checks decide')
        self.assertIn('cannot be read', held(None)[0], 'unknown leads start nothing')
        self.assertEqual(len(said), 3)
        self.assertTrue(str(held(lead)[0]).startswith(wq.START_WAITS), 'the hold goes with its reason')

    def start_with(self, terms, event, pull):
        wq.write([])
        with patch.object(wq, 'agent_terminals', return_value=terms):
            result, started = self.start_by_itself(event, clock=True, terms=terms, labels={}, prs=[dict(dict(number=4100, title='New table', isDraft=True, headRefOid='a', state='OPEN'), **pull)])
        return started, None, result

    def test_a_row_whose_folder_stands_on_another_machine_starts_by_the_folder_here(self):
        import obligations
        root, far = self.row['cwd'], '/home/nobody/worktrees/fix-4100'
        ask = dict(row('#4100 our table'), brief='Finish it', cwd=far, project_root=far, agent='codex', platform='any', kind='general')
        ledgers = Path(root) / 'ledgers.txt'
        ledgers.write_text(f'/home/nobody/other/.context/intent-ledger.md\n{root}/.context/intent-ledger.md\n')
        with patch.object(obligations, 'REGISTRY', ledgers):
            for n, (origin, says, start) in enumerate((
                    ('git@example.test:team/test.git', {}, ['box/t90']),            # the same repository stands here
                    ('git@example.test:team/other.git', {}, []), ('', {}, []),      # another one, or none said: it cannot be read, so it waits
                    ('git@example.test:team/test.git', {'4300': 'someone-else'}, []))):
                wq.write([dict(ask, **({'project_origin': origin} if origin else {}), **({'label': '#4300 their table'} if says else {}))])
                result, started = self.start_by_itself('f%d' % n, clock=True, authors=says)
                self.assertEqual(started, start, (origin, result))
            self.assertEqual(wq.alloc.read_parked()[0]['discovery_hold'], 'another person opened it: someone-else')
            self.assertEqual(wq.folder_here(dict(ask, project_origin='git@example.test:team/test.git')), root)
            self.assertEqual([wq.folder_here(r) for r in (ask, dict(ask, cwd=root), dict(ask, project_root=root))], [far, root, root])
            # A live worker of this repository holds the pull request: nobody starts beside it, wherever the row's own folder stands.
            holder = [dict(name='design', address='box/t1', status='working', state='live', agent='claude-code', cwd=root, labels={'queue.pr': '4100'})]
            here = dict(ask, label='finish-4100-our-table', project_origin='git@example.test:team/test.git')
            for n, cwd in enumerate((root, far)):
                wq.write([dict(here, cwd=cwd, project_root=cwd)])
                with patch.object(wq, 'agent_terminals', return_value=holder):
                    result, started = self.start_by_itself('h%d' % n, clock=True, terms=holder)
                self.assertEqual(started, [], (cwd, result))
                self.assertIn('Branch held', wq.alloc.read_parked()[0].get('discovery_hold') or str(result), cwd)
            # The place is asked for in the profile of its repository, not in the owner's.
            import boundaries, config_rooms
            wq.write([dict(here, decision_id='c1', state='running', to='box')])
            with patch.object(wq, 'machines_by_name', return_value={'box': dict(name='box')}), patch.object(config_rooms, 'on_for', return_value=['work']), \
                 patch.object(boundaries, 'profile_of', side_effect=lambda origin, cwd: 'work' if origin == 'git@example.test:team/test.git' else 'owner'), \
                 patch.object(config_rooms, 'place_for', return_value=('', lambda: None)) as place:
                wq.machine_says([], 'c1')
            self.assertEqual(place.call_args.args[2], 'work')

    def test_nobody_starts_on_a_pull_request_of_another_person_on_any_path(self):
        root = self.row['cwd']
        ask = dict(row('ob h1'), cwd=root, project_root=root, agent='codex', platform='any', kind='general')
        for n, (label, brief) in enumerate((('#4300 their table', 'Finish it'), ('ob h1', 'Open obligation h1: READY https://github.com/o/r/pull/4300 abc'))):
            for clock in (True, False):
                wq.write([dict(ask, label=label, brief=brief)])
                result, started = self.start_by_itself('a%d%d' % (n, clock), clock=clock, authors={'4300': 'someone-else'})
                self.assertEqual(started, [], result)
                if not n:
                    self.assertEqual(wq.alloc.read_parked()[0]['discovery_hold'], 'another person opened it: someone-else')
                    self.assertIn('another person opened it: #4300', wq.waits_line(wq.alloc.read_parked()))
        wq.write([dict(ask, label='#4300 their table', brief='Finish it')])
        self.assertEqual(self.start_by_itself('a9', clock=True)[1], ['box/t90'], 'our own goes on')

    def test_a_queued_row_waits_with_his_reply_words_and_goes_on_after_the_answer(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        root, asks = self.row['cwd'], folder / 'questions-2-jan.md'
        rows = [dict(row('#4100 New table'), cwd=root), dict(row('Repair prerequisites for #4100'), cwd=root), dict(row('#4200 Other'), cwd=root)]
        with patch.dict(os.environ, AGENT_QUESTIONS_DIR=str(folder)), patch('monitoring_only.origin_slug', return_value='o/r'), \
                patch('worker_liveness.hc_json', return_value={'terminals': []}):
            asks.write_text('o/r\n- #4100: `design yes` / `changes`\n')
            wq.hold_waiting(rows, root, [dict(number=4100), dict(number=4200)])
            self.assertEqual([r.get('discovery_hold') for r in rows], ['waits for his answer: design yes / changes'] * 2 + [None])
            for older, want in ((wq.WATCH_HOLD + ' (t9)', 'waits for his answer: design yes / changes'), (wq.PR_UNREAD, 'waits for his answer: design yes / changes'),
                                ('may have started: look first', 'may have started: look first')):
                rows[0]['discovery_hold'] = older
                wq.hold_waiting(rows, root, [dict(number=4100), dict(number=4200)])
                self.assertEqual(rows[0]['discovery_hold'], want, 'a hold taken off later in the pass must not leave his question unheld')
            rows[0].pop('discovery_hold')
            asks.write_text('o/r\n')
            wq.hold_waiting(rows, root, [dict(number=4100), dict(number=4200)])
            self.assertEqual([r.get('discovery_hold') for r in rows], [None] * 3)

    def test_a_pull_request_that_waits_for_him_gets_no_worker_not_even_for_a_repair(self):
        # 25 Dec 2026: a dry run would have sent a worker to repair one that waits for his yes or no to the whole feature.
        import finish_line_ledger
        wait = {'4200': 'waits for his answer: merge 4200 / hold 4200'}
        broken = dict(statusCheckRollup=[dict(name='unit', conclusion='FAILURE')])
        with patch('monitoring_only.origin_slug', return_value='o/r'), \
                patch.object(finish_line_ledger, 'merge_status', return_value=dict(state='review', reason='no verdict for this head')) as status:
            for waits, more, state, want in ((wait, {}, 'review', None), (wait, broken, 'review', None), (wait, broken, 'clear', None),
                                             ({}, {}, 'review', 'Judge this current head'), ({}, broken, 'clear', 'failing check unit')):
                status.return_value = dict(state=state, reason='no verdict for this head')
                pr = dict(number=4200, state='OPEN', headRefOid='a' * 40, isDraft=False, title='change', mergeStateStatus='CLEAN', **more)
                got = wq.pr_assignment(pr, wq.finish_line_holds(Path('/fixture'), [pr], [], waits))
                self.assertEqual(got and got[2][:len(want or got[2])], want)
            root = self.row['cwd']
            rows = [dict(row(label), cwd=root, brief='Repair PR #4200: failing check unit') for label in ('Repair prerequisites for #4200', '#4200 change')]
            wq.hold_waiting(rows, root, [dict(number=4200)], wait)
            self.assertEqual([r.get('discovery_hold') for r in rows], [wait['4200']] * 2)
            wq.hold_waiting(rows, root, [dict(number=4200)], {})
            self.assertEqual([r.get('discovery_hold') for r in rows], [None] * 2, 'his answer frees it')

    def test_a_paused_session_still_owns_its_branch(self):
        self.assertEqual(self.draft_start(paused={'cleanup.ended': 'parked'}, event='p1')[0], [])
        self.assertEqual(self.draft_start(paused={}, event='p2')[0], ['box/t90'], 'one that was closed owns nothing')

    def listed(self):
        """What `work_queue.py starts` prints, one list of fields per line."""
        out = io.StringIO()
        with patch('sys.stdout', out), patch('sys.stderr', io.StringIO()):
            try:
                rc = wq.main(['starts'])
            except SystemExit as exc:
                rc = exc.code
        self.assertEqual(rc, 0, 'no command lists the starts the queue made by itself')
        return [line.split(' | ') for line in out.getvalue().splitlines()]

    def test_each_automatic_start_writes_one_line_with_its_path_and_a_start_by_hand_none(self):
        import argparse
        import ask_watch
        root = self.row['cwd']
        def queue(label):
            wq.write([dict(row(label), cwd=root, project_root=root, agent='codex', platform='any', kind='general', at=1766534400)])
        queue('from the clock')
        self.assertEqual(self.start_by_itself('e1', clock=True)[1], ['box/t90'])
        queue('from a finished worker')
        self.assertEqual(self.start_by_itself('e2')[1], ['box/t90'])
        def native(request, *, placement, before_start):
            before_start()
            return 0, {'address': 't7'}
        for label, launch in (('from the check', None), ('by hand', ['launch', '--claim', 'claim123'])):
            wq.write([dict(self.row, label=label)])
            argv = []
            ask_watch.run_actions(['claim123'], [], start=lambda command, log: argv.extend(command[2:]))
            with patch('worker_launch.launch', side_effect=native), patch.object(wq, 'agent_terminals', return_value=[]), \
                    patch('sys.stdout', io.StringIO()):
                self.assertEqual(wq.main(launch or argv), 0)
            wq.alloc._write_rows(wq.alloc.reservations_path(), [])
        lines = self.listed()
        self.assertEqual([line[1:5] for line in lines], [
            ['clock #1', 'from the clock', 'box', 'box/t90'],
            ['worker event #1', 'from a finished worker', 'box', 'box/t90'],
            ['check --apply #1', 'from the check', 'mac', 't7']], lines)
        self.assertRegex(lines[0][0], r'^20\d\d-\d\d-\d\dT')
        self.assertIn('normal priority, queued since 24 Dec 00:00 UTC; box is the best ranked machine', lines[0][5])

    def test_a_start_from_the_check_names_its_path_machine_and_what_was_passed_over(self):
        def native(request, *, placement, before_start):
            before_start()
            return 0, {'address': 't7'}
        with patch('worker_launch.launch', side_effect=native), patch.object(wq, 'agent_terminals', return_value=[]), \
                patch('sys.stdout', io.StringIO()):
            self.assertEqual(wq.cmd_launch(type(self.args)(claim='claim123', path='check --apply')), 0)
        line, = self.listed()
        self.assertEqual(line[1:5], ['check --apply #1', 'run pinned suite', 'mac', 't7'])
        self.assertIn('not box: pinned to mac', line[5])

    def test_a_launch_given_back_before_any_worker_ran_is_no_start(self):
        with patch('worker_launch.launch', return_value=(1, {'error': 'refused'})), \
                patch.object(wq, 'agent_terminals', return_value=[]), patch('sys.stdout', io.StringIO()):
            self.assertEqual(wq.cmd_launch(type(self.args)(claim='claim123', path='clock')), 1)
        self.assertEqual(self.listed(), [['no automatic start on record']])

    def test_a_merged_pr_with_a_live_watcher_gets_no_second_one(self):
        """24 Dec 2026, 00:21 UTC: the clock started a second worker for a merged PR whose check already had an owner."""
        due = dict(id='product-missing-2723-' + 'a' * 40, source='product', pr='2723', owner='orchestrator', kind='self',
                   state='open', status='overdue', watch_due=True, since=wq.now_ts(), item='Verify merged PR #2723 on production',
                   next='Watch check')
        agent = dict(address='t17', name=None, state='live', agent='claude-code', cwd=self.row['cwd'])
        waits = {'queue.pr': '2723', 'queue.role': 'verifier', 'queue.state': 'waiting', 'queue.on': 'the next real sale'}
        cases = [('waits for a real event', 'idle', waits, 0), ('works on it', 'working', dict(waits, **{'queue.state': 'active'}), 0),
                 ('ownership unreadable', 'idle', None, 0), ('its idle merge worker', 'idle', {'queue.pr': '2723'}, 1),
                 ('replaced', 'idle', dict(waits, **{'queue.state': 'superseded'}), 1),
                 ('watches another PR', 'idle', dict(waits, **{'queue.pr': '2724'}), 1)]
        for what, status, labels, starts in cases:
            with self.subTest(what):
                parked = dict(row('ob ' + due['id']), cwd=self.row['cwd'], project_root=self.row['cwd'], refilled=True)
                wq.write([parked])
                wq.alloc._write_rows(wq.alloc.reservations_path(), [])
                result, started = self.start_by_itself(what, obligation_rows=[dict(due)], terms=[dict(agent, status=status)], labels=labels)
                self.assertEqual(len(started), starts, result)
                kept, = wq.alloc.read_parked()
                self.assertEqual((kept['label'], kept['state']), (parked['label'], 'running' if starts else 'queued'))
                if not starts and labels:
                    self.assertIn('already watches this PR on production (t17)', kept['discovery_hold'])

    def test_a_pr_check_given_to_a_live_worker_waits_for_it_without_any_label(self):
        """24 Dec 2026: one worker watched about 20 merged PRs, and one queue.pr label names one."""
        due = dict(id='product-missing-2723-' + 'a' * 40, source='product', pr='2723', kind='worker', state='open',
                   status='overdue', since=wq.now_ts(), item='Verify merged PR #2723 on production', next='Run the smoke')
        agent = dict(address='t17', name=None, state='live', status='idle', agent='claude-code', cwd=self.row['cwd'])
        for what, owner, starts in (('its owner lives', 't17', 0), ('its owner ended', 't16', 1), ('nobody has it', 'orchestrator', 1)):
            with self.subTest(what):
                parked = dict(row('ob ' + due['id']), cwd=self.row['cwd'], project_root=self.row['cwd'], refilled=True)
                wq.write([parked])
                wq.alloc._write_rows(wq.alloc.reservations_path(), [])
                item = dict(due, owner=owner, kind='self' if owner == 'orchestrator' else 'worker')
                result, started = self.start_by_itself(what, obligation_rows=[item], terms=[dict(agent)], labels={})
                self.assertEqual(len(started), starts, result)
                if not starts:
                    self.assertIn('already watches this PR on production (t17)', wq.alloc.read_parked()[0]['discovery_hold'])

    def test_a_priority_job_sends_other_rows_elsewhere_while_it_fills_its_machine_and_holds_none(self):
        root = self.row['cwd']
        def command(*argv):
            with patch('sys.stdout', io.StringIO()) as out, patch('sys.stderr', io.StringIO()):
                try:
                    return wq.alloc.main(['priority-job', '--machine', 'box', '--label', 'big suite', *argv]), out.getvalue()
                except SystemExit as exc:
                    return exc.code, out.getvalue()
        def pick(idle, mac=None):
            rows = [dict(row('other'), agent='codex', cwd=root)]
            fleet = dict(MACHINES, mac=dict(MACHINES['mac'], role='worker'))
            chosen, placed, why = wq.select(rows, fleet, {'box': dict(LOAD, cpu_idle_percent=idle), 'mac': mac}, wq.now_ts())
            return placed and placed['placements'][0]['name']
        room = dict(LOAD, cpu_idle_percent=90)
        self.assertEqual(command('--hours', '1')[0], 0)
        self.assertEqual([pick(10, room), pick(90, room), pick(10)], ['mac', 'box', 'box'])  # alone, the full one still takes it
        later = wq.now_ts() + 3601
        with patch.object(wq, 'now_ts', return_value=later):
            self.assertEqual(wq.alloc._held(later), [])    # it ends by itself
        self.assertEqual(command('--clear')[0], 0)
        self.assertEqual(command('--clear')[0], 1)
        self.assertNotIn(command('--hours', '25')[0], (0, None))

    def test_genuine_ci_failure_fills_cool_host_past_held_and_running_work_once(self):
        import argparse
        from contextlib import ExitStack
        self.row.update(worker='t2', to='mac')
        root = self.row['cwd']
        wq.write([dict(row('missing boundary', boundary=None), cwd=root), self.row])
        pr = dict(number=1302, title='fix issue', isDraft=False, mergeStateStatus='DIRTY', statusCheckRollup=[dict(name='unit', conclusion='FAILURE')], headRefOid='a')
        args = argparse.Namespace(root=root, session='source-session', event_id='wake1', json=True)
        def start(args, *, placement, before_start):
            self.assertEqual(placement['name'], 'box')
            with wq.queue_lock(wait=False):
                workers = wq.read_workers()
                workers['other'] = {'machine': 'mac', 'idle_since': 99}
                wq.write(workers=workers)
            before_start()
            return 0, {'address': 'box/t5'}
        with ExitStack() as stack:
            for target, value in [('worker_launch.repo_boundary', 'work'), ('worker_liveness.hc_json', {'terminals': []}),
                                  ('obligations.collect', ([], 0)), ('obligations._ledger_text', ''),
                                  ('worker_launch.checkout_origin', 'git@example.test:team/test.git')]:
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch('worker_launch.targets', side_effect=lambda on, run: (on, on)))
            stack.enter_context(patch('worker_launch.destination_cwd', side_effect=lambda cwd, on, run, **kw: cwd))
            stack.enter_context(patch.object(wq, 'open_prs', return_value=[pr]))
            launch = stack.enter_context(patch('worker_launch.launch', side_effect=start))
            result = wq.reconcile_event(args)
            self.assertEqual((result['launched'], result['worker'], result['machine']), (True, 'box/t5', 'box'))
            self.assertEqual(wq.reconcile_event(args), {'duplicate': True})
            args.event_id = 'wake2'
            pr['title'] = 'updated title'
            self.assertNotIn('claim', wq.reconcile_event(args))
            tasks = wq.alloc.read_parked()
            self.assertEqual(len(tasks), 3)
            self.assertEqual(tasks[0]['state'], 'queued')
            updated = next(r for r in tasks if r.get('source_id'))
            _, tasks, _ = wq.apply_report(tasks, {}, 'box/t5', 'done', updated['label'], machines=MACHINES, defer=True)
            wq.write(tasks)
            args.event_id = 'wake3'
            self.assertNotIn('claim', wq.reconcile_event(args))
            launch.assert_called_once()

    def test_a_final_pr_choice_holds_discovery_before_any_manual_obligation(self):
        import obligations
        import os
        said = ("Your part: reply `fix voice` or `shelve voice`. I recommend `fix voice`.\n\n"
                "The last review of #2383 found no proven way past the daily limit. I've paused the work.\n"
                "Should I have the worker make the three changes without merging?")
        pr = dict(number=2383, title='voice', isDraft=False, headRefOid='a', mergeStateStatus='CLEAN',
                  statusCheckRollup=[dict(name='unit', conclusion='FAILURE')])
        root = self.row['cwd']
        with patch.dict(os.environ, AGENT_DELEGATED_WORKER='0'), patch.object(obligations, 'register'):
            self.assertIsNone(obligations.pr_question('> ' + said.replace('\n', '\n> '), root))
            self.assertIsNone(obligations.pr_question(said.replace("I've paused the work.", 'The work continues.'), root))
            self.assertIsNone(obligations.pr_question(said + ' Also #2399.', root))
            self.assertIsNone(obligations.pr_question(said.replace('#2383', 'https://github.com/other/repo/pull/2383'), root))
            held = obligations.capture_pr_question(root, 'source-session', said, 100)
            self.assertEqual(held['pr'], '2383')
            self.assertEqual(obligations.capture_pr_question(root, 'source-session', said, 101)['id'], held['id'])
            items = list(obligations.store_state(root)[0].values())
            self.assertEqual(len(items), 1)
            self.assertEqual(wq.human_pr_actions(items), {'2383': 'hold'})
            with patch.object(obligations, '_decisions', return_value=[]):
                collected, _ = obligations.collect(root, session='new-session', now=102,
                                                   facts={'2383': {'state': 'OPEN'}})
            self.assertEqual(wq.human_pr_actions(collected), {'2383': 'hold'})
            self.assertEqual(wq.open_work(root, prs=[pr], obligation_rows=items), [])
            rows = [dict(row('#2383 voice'), cwd=root, source_id='project/pr/2383')]
            eligible, added = wq.discover_event_work(rows, root, 'project', 'work', [pr], items, [], 102)
            self.assertEqual((eligible, added), ([], []))
            self.assertIn('discovery_hold', rows[0])
            payload = dict(hook_event_name='UserPromptSubmit', session_id='new-session', prompt='fix voice')
            with patch.object(obligations, 'unanswered_input', return_value=''):
                self.assertEqual(obligations.settle_pr_question(root, payload), [])
            self.assertEqual(obligations.store_state(root)[0][held['id']]['state'], 'open')
            native = Path(root) / 'native-question.jsonl'
            payload['transcript_path'] = str(native)
            for answer, origin in (('fix voice', 'agent'), ('yes', 'human'), ('shelve voice', 'human')):
                native.write_text(json.dumps(dict(type='user', sessionId='new-session', uuid='typed-1', timestamp='1970-01-01T00:01:41Z',
                                                 origin={'kind': origin}, message={'content': answer})) + '\n')
                obligations.settle_pr_question(root, dict(payload, prompt=answer))
                self.assertEqual(obligations.store_state(root)[0][held['id']]['state'], 'open')
            native.write_text(json.dumps(dict(type='user', sessionId='new-session', uuid='typed-2', timestamp='1970-01-01T00:01:41Z',
                                             origin={'kind': 'human'}, message={'content': 'fix voice'})) + '\n')
            obligations.settle_pr_question(root, payload)
            self.assertEqual(obligations.store_state(root)[0][held['id']]['state'], 'closed')
            self.assertEqual(obligations.capture_pr_question(root, 'source-session', said, 100)['state'], 'closed')
            remaining = [r for r in obligations.store_state(root)[0].values() if r['state'] == 'open']
            self.assertTrue(wq.open_work(root, prs=[pr], obligation_rows=remaining))

    def test_busy_question_capture_retries_next_pass_without_a_new_stop_block(self):
        import obligations
        import os
        import outcome_verification
        said = 'Your part: reply `fix voice` or `shelve voice`. #2383 work is paused.'
        native = Path(self.row['cwd']) / 'native-final.jsonl'
        native.write_text(json.dumps(dict(type='assistant', sessionId='source-session', timestamp='2026-12-23T05:10:12Z',
                                         message=dict(stop_reason='end_turn', content=said))) + '\n')
        payload = dict(hook_event_name='Stop', session_id='source-session', cwd=self.row['cwd'],
                       transcript_path=str(native), last_assistant_message=said, stop_hook_active=True)
        with patch.dict(os.environ, AGENT_DELEGATED_WORKER='0'), patch.object(obligations, 'register'), \
                patch.object(obligations, '_root', return_value=Path(self.row['cwd'])), \
                patch.object(outcome_verification, 'completion_problem', return_value='outcome still open'):
            with patch.object(obligations, 'store_lock', side_effect=obligations.StoreContention('busy')):
                reply = obligations.hook(payload)
            self.assertEqual(reply, '')
            self.assertNotIn('decision wait could not', reply)
            self.assertEqual(obligations.store_state(self.row['cwd'])[0], {})
            obligations.capture_prior_pr_question(self.row['cwd'], payload)
        items = list(obligations.store_state(self.row['cwd'])[0].values())
        self.assertEqual(wq.human_pr_actions(items), {'2383': 'hold'})

    def test_terminal_pr_ends_question_and_near_reply_tells_parent_without_releasing(self):
        import obligations
        import os
        root = self.row['cwd']
        said = 'Your part: reply `fix voice` or `shelve voice`. #2383 work is paused.'
        with patch.dict(os.environ, AGENT_DELEGATED_WORKER='0'), patch.object(obligations, 'register'):
            held = obligations.capture_pr_question(root, 'source-session', said, 100)
            payload = dict(session_id='new-session', prompt='fix voice please')
            with patch.object(obligations, 'unanswered_input', return_value='native-human-id'):
                obligations.settle_pr_question(root, payload)
            item = obligations.store_state(root)[0][held['id']]
            self.assertEqual(item['state'], 'open')
            self.assertIn('Tell the parent', item['next'])
            for terminal in ('MERGED', 'CLOSED'):
                if terminal == 'CLOSED':
                    held = obligations.capture_pr_question(root, 'source-session', said + ' New question.', 103)
                with patch.object(obligations, '_decisions', return_value=[]):
                    rows, _ = obligations.collect(root, session='new-session', now=104,
                                                   facts={'2383': {'state': terminal}})
                self.assertNotIn('2383', wq.human_pr_actions(rows))
                self.assertEqual(obligations.store_state(root)[0][held['id']]['state'], 'closed')

    def test_active_source_and_human_hold_do_not_become_assignments(self):
        pr = dict(number=1302, title='fix', isDraft=False, mergeStateStatus='DIRTY', statusCheckRollup=[dict(name='unit', conclusion='FAILURE')])
        sources = [dict(name='source', status='working', labels={'queue.pr': '1302', 'queue.role': 'source'})]
        held = dict(id='human', pr='1303', owner='Simon', kind='simon', status='simon')
        blocked = dict(id='waiting', item='waiting', status='overdue', state='blocked')
        tasks = []
        result = wq.discover_event_work(tasks, self.row['cwd'], 'project', 'work',
                                        [pr, dict(pr, number=1303)], [held, blocked], sources, 100)
        self.assertEqual((result, tasks), (([], []), []))

    def test_feedback_or_merge_wait_allows_only_current_ci_or_conflict_repairs(self):
        root = self.row['cwd']
        for kind in ('feedback', 'merge'):
            for dirty in (True, False):
                with self.subTest(kind=kind, dirty=dirty):
                    pr = dict(number=1303, title='checkout', isDraft=False, headRefOid='a',
                              mergeStateStatus='DIRTY' if dirty else 'CLEAN',
                              statusCheckRollup=[{'name': 'tests', 'conclusion': 'FAILURE' if not dirty else 'SUCCESS'}])
                    hold = dict(id='human', pr='1303', owner='Simon', kind='simon', status='simon',
                                needs_you={'kind': kind, 'head': 'a'})
                    human_row = dict(row('#1303 checkout', state='waiting-human'), on='Review the repaired head',
                                     project_key='project')
                    tasks = [human_row]
                    eligible, added = wq.discover_event_work(tasks, root, 'project', 'work', [pr], [hold], [], 100)
                    if dirty:
                        self.assertEqual((eligible,added),([],[]))
                        self.assertEqual(human_row['state'],'waiting-human')
                        continue
                    self.assertEqual(added, ['Repair prerequisites for #1303'])
                    self.assertEqual([r['source_id'] for r in eligible], ['project/repair/1303'])
                    self.assertIn('Leave merge and close pending', eligible[0]['brief'])
                    self.assertEqual(human_row['state'], 'waiting-human')
                    self.assertNotEqual(human_row, eligible[0])
                    clean = dict(pr, mergeStateStatus='CLEAN', statusCheckRollup=[])
                    eligible, added = wq.discover_event_work(tasks, root, 'project', 'work', [clean], [hold], [], 101)
                    self.assertEqual((eligible, added), ([], []))
                    self.assertIn('discovery_hold', tasks[1])

    def test_explicit_whole_hold_unknown_wait_decision_and_active_source_precede_review_scope(self):
        pr = dict(number=1303, title='fix', isDraft=False, mergeStateStatus='DIRTY', statusCheckRollup=[dict(name='unit', conclusion='FAILURE')])
        review = dict(pr='1303', kind='simon', status='simon', needs_you={'kind': 'feedback'})
        blocked = [dict(review, state='blocked'), dict(review, next='Stop all work until my decision'),
                   dict(review, needs_you={}), dict(review, needs_you={'kind': 'decision'}),
                   dict(review, needs_you={'kind': 'close'})]
        cases = [([review, other], []) for other in blocked]
        cases.append(([review], [dict(status='working', labels={'queue.pr': '1303', 'queue.role': 'source'})]))
        for holds, terms in cases:
            tasks = []
            result = wq.discover_event_work(tasks, self.row['cwd'], 'project', 'work', [pr], holds, terms, 101)
            self.assertEqual((result, tasks), (([], []), []))
        for other in blocked:
            self.assertEqual(wq.open_work(self.row['cwd'], prs=[pr], obligation_rows=[review, other]), [])

    def test_manual_unattempted_claim_relocates_on_next_event(self):
        from contextlib import ExitStack, redirect_stdout
        import copy
        import io
        root = self.row['cwd']
        fleet = [dict(BOX, name=n, herdr=n, role='worker') for n in ('asus', 'vps')]
        wq.alloc._write_rows(wq.alloc.registry_path(), {'machines':fleet})
        wq.write([dict(row('research'), agent='codex', cwd=root, platform='any')])
        loads = {'asus':dict(LOAD), 'vps':None}
        with ExitStack() as stack:
            for target, value in [('worker_launch.repo_boundary', 'work'), ('worker_liveness.hc_json', {'terminals':[]}),
                                  ('obligations.collect', ([], 0)), ('obligations._ledger_text', ''),
                                  ('worker_launch.checkout_origin', 'git@example.test:team/test.git')]:
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch.object(wq.alloc,'live_loads',side_effect=lambda _: (copy.deepcopy(loads), [])))
            stack.enter_context(patch.object(wq,'open_prs',return_value=[]))
            stack.enter_context(patch('worker_launch.targets',side_effect=lambda on,run:(on,on)))
            stack.enter_context(patch('worker_launch.destination_cwd',side_effect=lambda cwd,on,run,**kw:cwd))
            def start(args, *, placement, before_start):
                self.assertEqual(placement['name'], 'vps')
                before_start()
                return 0, {'address':'vps/t4'}
            launch = stack.enter_context(patch('worker_launch.launch',side_effect=start))
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(wq.main(['next','--machine','asus']),0)
                before, = wq.alloc.read_parked()
                self.assertEqual((before['to'],before['worker']),('asus',None))
                loads.update(asus=dict(LOAD,load_per_core=2.25,cpu_idle_percent=2),vps=dict(LOAD,load_per_core=.55))
                argv = ['reconcile','--drain-capacity','--root',root,'--session','sid','--event-id','wake']
                expected_name = wq.slug(before['label']) + '-' + before['decision_id'][:10]
                with patch('worker_liveness.hc_json',return_value={'terminals':[{'name':expected_name}]}):
                    self.assertEqual(wq.main(argv),0)
                launch.assert_not_called()
                wq.write([dict(before, launch_attempted=True)])
                self.assertEqual(wq.main(argv),0)
                launch.assert_not_called()
                wq.write([before])
                def unnamed(age_s):   # a terminal without a name, made this long before the claim
                    return patch('worker_liveness.hc_json', return_value={'terminals': [dict(address='t9', agent='zsh', name=None,
                        created_ms=None if age_s is None else int((before['started_at'] - age_s) * 1000))]})
                for age_s in (-5, None):   # it can be this claim's worker: younger, or nobody can read its age
                    with unnamed(age_s), patch.object(wq, 'terminal_labels', return_value=None):
                        self.assertEqual(wq.main(argv),0)
                    launch.assert_not_called()
                with unnamed(3600):   # a lead that stood here before the claim is not its worker
                    self.assertEqual(wq.main(argv),0)
            after, = wq.alloc.read_parked()
            self.assertEqual((after['decision_id'],after['worker']), (before['decision_id'],'vps/t4'),output.getvalue())
            launch.assert_called_once()

    def test_native_drain_fills_two_free_workers_and_resumes_partial_event_without_duplicates(self):
        self.check_native_drain(('node-a', 'node-b'))

    def test_native_drain_fills_two_slots_on_one_healthy_vps(self):
        self.check_native_drain(('node-a',))

    def check_native_drain(self, names):
        import io
        from contextlib import ExitStack, redirect_stdout
        root = str(Path(self.row['cwd']).resolve())
        fleet = [dict(BOX, name=name, herdr=name, role='worker', audit=dict(BOX['audit'], hardware={'cores':4, 'ram_gib':15.6})) for name in names]
        wq.alloc._write_rows(wq.alloc.registry_path(), {'machines': fleet})
        wq.write([dict(row(f'research {i}'), agent='codex', cwd=root, platform='any') for i in range(2)])
        argv = ['reconcile', '--drain-capacity', '--root', root, '--session', 'sid', '--event-id', 'wake', '--json']
        def event():
            with redirect_stdout(io.StringIO()) as output:
                rc = wq.main(argv)
            return rc, json.loads(output.getvalue())
        started, workers, seen = [], {}, {}   # one start at a time: the next one waits until the last is seen at work
        def start(args, *, placement, before_start):
            before_start()
            started.append(placement['name'])
            workers.setdefault(placement['name'], []).append(args.name)
            if len(names) == 1:
                seen.update({k: list(v) for k, v in workers.items()})
            return 0, {'address': placement['name'] + '/t' + str(len(started))}
        with ExitStack() as stack:
            for target, value in [('worker_launch.repo_boundary', 'work'), ('worker_liveness.hc_json', {'terminals': []}),
                                  ('obligations.collect', ([], 0)), ('obligations._ledger_text', ''),
                                  ('worker_launch.checkout_origin', 'git@example.test:team/test.git')]:
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch.object(wq.alloc, 'live_loads', side_effect=lambda data:
                                ({m['name']: dict(LOAD, load_per_core=.55, cpu_idle_percent=75, mem_available_gib=11, active_workers=len(seen.get(m['name'], ())),
                                                  active_worker_names=seen.get(m['name'], [])) for m in data['machines']}, [])))
            stack.enter_context(patch('worker_launch.targets', side_effect=lambda on, run: (on, on)))
            stack.enter_context(patch('worker_launch.destination_cwd', side_effect=lambda cwd, on, run, **kw: cwd))
            stack.enter_context(patch('worker_launch.launch', side_effect=start))
            with patch.object(wq, 'quota_hold', return_value=True):
                self.assertEqual(event()[1]['launched_count'], 0)
            with patch.object(wq, 'open_prs', return_value=[]):
                rc, result = event()
                self.assertEqual((rc, result['launched_count'], set(started)), (0, 2, set(names)), result)
                self.assertEqual(event()[1]['launched_count'], 0)
                self.assertEqual(len(started), 2)
                self.assertEqual(len({r['decision_id'] for r in wq.alloc.read_parked()}), 2)
                if len(names) == 1:
                    return
                seen.update({k: list(v) for k, v in workers.items()})
                # A new native event has two more explicitly parked assignments. Memory pressure holds both.
                argv[argv.index('wake')] = 'next-wake'
                wq.write(wq.alloc.read_parked() + [dict(row(f'check {i}'), agent='codex', cwd=root) for i in range(2)])
                with patch.object(wq.alloc, 'live_loads', side_effect=lambda data:
                                  ({m['name']: dict(LOAD, mem_available_gib=.5) for m in data['machines']}, [])):
                    self.assertEqual(event()[1]['launched_count'], 0)
                reconcile = wq.reconcile_event
                def interrupted(sub_event):
                    if len(started) == 3:
                        raise wq.ReconcileDeadline()
                    return reconcile(sub_event)
                with patch.object(wq, 'reconcile_event', side_effect=interrupted):
                    rc, result = event()
                    self.assertEqual((rc, result['launched_count']), (75, 1))
                rc, result = event()
                self.assertEqual((rc, result['launched_count'], len(started)), (0, 1, 4))
                self.assertTrue(result['passes'][0]['duplicate'])


    def test_deferred_event_reads_large_fleet_bindings_before_dispatch(self):
        import argparse
        import threading
        from contextlib import ExitStack
        root = self.row['cwd']
        terms = [dict(address=f'box/t{i}', name=f'worker-{i}', state='live', agent='codex', status='working')
                 for i in range(24)]
        prs = [dict(number=n, title=f'fix {n}', isDraft=False, mergeStateStatus='DIRTY', statusCheckRollup=[dict(name='unit', conclusion='FAILURE')], headRefOid='rev')
               for n in (2116, 2117)]
        first_wave = threading.Barrier(4, timeout=6)
        inspected = set()
        def lookup(terminal, deadline, strict=False):
            i = int(terminal['address'].split('/t')[1])
            self.assertTrue(strict)
            self.assertGreater(deadline - wq.time.monotonic(), wq.LABEL_READ_BUDGET_S)
            if i < 4:
                first_wave.wait()
            inspected.add(i)
            return {'queue.pr': '2116', 'queue.role': 'source'} if i == 23 else {}
        def start(args, *, placement, before_start):
            self.assertEqual(inspected, set(range(24)))
            self.assertIn('2117', args.label)
            before_start()
            return 0, {'address': 'box/t99'}
        with ExitStack() as stack:
            for target, value in [('worker_launch.repo_boundary', 'work'), ('worker_liveness.hc_json', {'terminals': terms}),
                                  ('obligations.collect', ([], 0)), ('obligations._ledger_text', ''),
                                  ('worker_launch.checkout_origin', 'git@example.test:team/test.git')]:
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch('worker_launch.targets', side_effect=lambda on, run: (on, on)))
            stack.enter_context(patch('worker_launch.destination_cwd', side_effect=lambda cwd, on, run, **kw: cwd))
            stack.enter_context(patch.object(wq, 'open_prs', return_value=prs))
            stack.enter_context(patch.object(wq, 'terminal_labels', side_effect=lookup))
            stack.enter_context(patch('worker_launch.launch', side_effect=start))
            result = wq.reconcile_event(argparse.Namespace(root=root, session='sid', event_id='fleet'))
            self.assertEqual(result['worker'], 'box/t99')
            self.assertEqual(result['added'], ['#2117 fix 2117'])

    def test_reconcile_cli_retries_unknown_native_binding_and_recovers_prestart_timeout(self):
        import io
        from contextlib import ExitStack, redirect_stdout
        root = self.row['cwd']
        pr = dict(number=2116, title='fix auth', isDraft=False, mergeStateStatus='DIRTY', statusCheckRollup=[dict(name='unit', conclusion='FAILURE')], headRefOid='rev')
        term = dict(name='fix-auth', address='box/t6', status='working', state='live', agent='codex')
        def event(key, sid='sid'):
            with redirect_stdout(io.StringIO()) as output:
                rc = wq.main(['reconcile', '--root', root, '--session', sid, '--event-id', key, '--json'])
            return rc, json.loads(output.getvalue())
        with ExitStack() as stack:
            for target, value in [('worker_launch.repo_boundary', 'work'), ('worker_liveness.hc_json', {'terminals': [term]}),
                                  ('obligations.collect', ([], 0)), ('obligations._ledger_text', ''),
                                  ('worker_launch.checkout_origin', 'git@example.test:team/test.git')]:
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch('worker_launch.targets', side_effect=lambda on, run: (on, on)))
            stack.enter_context(patch('worker_launch.destination_cwd', side_effect=lambda cwd, on, run, **kw: cwd))
            prs = stack.enter_context(patch.object(wq, 'open_prs', return_value=[pr]))
            with patch.object(wq, 'terminal_labels', return_value=None):
                rc, result = event('one')
                self.assertEqual((rc, result['retryable']), (75, True))
                prs.assert_not_called()
            term['labels'] = {'queue.pr': '2116', 'queue.role': 'source'}
            rc, result = event('one')
            self.assertEqual(rc, 0)
            self.assertNotIn('claim', result)
            self.assertEqual(len(wq.alloc.read_parked()), 1)
            term['labels'] = {}
            with patch('worker_launch.launch', side_effect=wq.ReconcileDeadline()):
                rc, result = event('two')
            self.assertEqual((rc, result['retryable']), (75, True))
            pending = next(r for r in wq.alloc.read_parked() if r.get('source_id'))
            self.assertFalse(pending.get('launch_attempted'))
            self.assertEqual(len(wq.alloc._reserved(wq.now_ts())), 1)
            def start(args, *, placement, before_start):
                before_start()
                return 0, {'address': 'box/t5'}
            with patch('worker_launch.launch', side_effect=start) as launch:
                with wq.launch_lock(pending['decision_id']):
                    rc, result = event('three', 'replacement-sid')
                    self.assertEqual((rc, result['retryable']), (75, True))
                    launch.assert_not_called()
                    self.assertEqual(len(wq.alloc._reserved(wq.now_ts())), 1)
                rc, result = event('three', 'replacement-sid')
                self.assertEqual((rc, result['claim'], result['worker']), (0, pending['decision_id'], 'box/t5'))
                self.assertEqual(event('two'), (0, {'duplicate': True}))
                self.assertEqual(event('three', 'replacement-sid'), (0, {'duplicate': True}))
                self.assertEqual(len(wq.alloc._reserved(wq.now_ts())), 1)
                launch.assert_called_once()

    def test_unknown_binding_lets_only_independent_explicit_queue_assignment_launch(self):
        import argparse
        from contextlib import ExitStack
        root = self.row['cwd']
        research = dict(row('Research portable packaging'), agent='codex', platform='any', cwd=root)
        pr = dict(row('#2116 fix auth'), agent='codex', platform='any', cwd=root)
        wq.write([pr, research])
        terms = [dict(name='fix-auth', agent='codex', address='box/t1', status='working', labels={'queue.pr': '2116'}),
                 dict(name='opaque', agent='codex', address='box/t2', status='working')]
        with ExitStack() as stack:
            for target, value in [('worker_launch.repo_boundary', 'work'), ('worker_liveness.hc_json', {'terminals': terms}),
                                  ('worker_launch.checkout_origin', 'git@example.test:team/test.git')]:
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch('worker_launch.targets', side_effect=lambda on, run: (on, on)))
            stack.enter_context(patch('worker_launch.destination_cwd', side_effect=lambda cwd, on, run, **kw: cwd))
            stack.enter_context(patch.object(wq, 'terminal_labels', return_value=None))
            discover = stack.enter_context(patch.object(wq, 'open_prs'))
            def start(args, *, placement, before_start):
                self.assertEqual(args.label, research['label'])
                before_start()
                return 0, {'address': 'box/t5'}
            launch = stack.enter_context(patch('worker_launch.launch', side_effect=start))
            result = wq.reconcile_event(argparse.Namespace(root=root, session='sid', event_id='unknown'))
            self.assertEqual((result['launched'], result['worker']), (True, 'box/t5'))
            self.assertEqual(wq.alloc.read_parked()[0]['state'], 'queued')
            discover.assert_not_called()
            launch.assert_called_once()

    def test_current_orchestrator_research_and_fresh_source_revalidation(self):
        root = self.row['cwd']
        tasks = [self.row, dict(row('legacy hold', boundary=None), cwd=root)]
        pr = dict(number=1291, title='xcodebuild evidence', isDraft=False, mergeStateStatus='DIRTY', statusCheckRollup=[dict(name='unit', conclusion='FAILURE')])
        research = dict(id='research12', state='open', owner='t1', kind='self', status='waiting',
                        item='APP-7: Research existing Linux packaging', next='Report findings without deployment')
        with patch.object(wq, 'provider_hold', return_value=False):
            eligible, _ = wq.discover_event_work(tasks, root, 'project', 'work', [pr], [research], [], 100)
            self.assertEqual(len(eligible), 3)
            native = next(r for r in eligible if r.get('source_id') == 'project/pr/1291')
            _, place, _ = wq.select([native], MACHINES, {'mac': LOAD, 'box': LOAD}, 100)
            self.assertEqual(place['platform'], 'macos')
            eligible, _ = wq.discover_event_work(tasks, root, 'project', 'work', [], [research], [], 102)
            self.assertNotIn(native, eligible)
            self.assertIn('source no longer', native['discovery_hold'])
            readable_loads = {'mac': dict(LOAD), 'box': dict(LOAD)}
            picked, reason, _, _ = wq.take_next([native], {}, 'mac', ts=103, machines=MACHINES,
                                                loads=readable_loads, hold=False)
            self.assertIsNone(picked)
            self.assertIn('source no longer', reason)
            self.assertEqual(native['state'], 'queued')
            self.assertIn(native, wq.discover_event_work(tasks, root, 'project', 'work', [pr], [research], [], 104)[0])
            self.assertNotIn('discovery_hold', native)
            job, place, _ = wq.select(eligible, MACHINES, {'mac': dict(LOAD, load_per_core=30), 'box': LOAD}, 102)
            self.assertEqual((job['label'], place['placements'][0]['name']), ('ob research12', 'box'))

    def test_event_candidate_pressure_filter_applies_before_claim(self):
        task = dict(row('candidate'), agent='codex')
        loads = {name: dict(LOAD) for name in MACHINES}
        with patch.object(wq, 'provider_hold', return_value=False), \
                patch.object(wq.alloc, 'start_refusal', return_value='under pressure'):
            chosen, reason, _, _ = wq.take_next([task], {}, 'mac', ts=10, machines=MACHINES, loads=loads,
                                                hold=False, candidates=[task])
        self.assertIsNone(chosen)
        self.assertIn('under pressure', reason)
        self.assertNotIn('decision_id', task)

    def test_quota_and_unavailable_inventory_never_claim_or_launch(self):
        import argparse
        args = argparse.Namespace(root=self.row['cwd'], session='s', event_id=None)
        with patch('worker_launch.repo_boundary', return_value='work'), patch.object(wq, 'cmd_launch') as launch, \
                patch('worker_liveness.hc_json', return_value={}) as inventory:
            with patch.object(wq, 'quota_hold', return_value=True):
                self.assertIn('quota', wq.reconcile_event(args)['held'])
                inventory.assert_not_called()
            with patch.object(wq, 'quota_hold', return_value=False):
                self.assertIn('ownership inventory', wq.reconcile_event(args)['held'])
            launch.assert_not_called()


class SourceSettlesRow(unittest.TestCase):
    """2026-12-22: 694 rows, 73 for merged or closed PRs, 230 for ended obligations, 386 running with no live
    worker, and 267 queued rows held by PR reads that missed a 5 s limit. SHAPES are that snapshot's groups."""
    setUp = ClaimedLaunch.setUp
    NOW, DAY = 1797934800.0, 86400
    UP = {'machines': [{'name': 'box', 'state': 'connected'}], 'terminals': [
        {'address': 'box/t1', 'name': 'live', 'agent': 'codex', 'state': 'live'},
        {'address': 't2', 'name': 'here', 'agent': 'codex', 'state': 'live'}]}
    SHAPES = [   # (count, state, source, worker, source is finished)
        (34, 'queued', 'pr/100', None, True), (4, 'queued', 'pr/101', None, True), (6, 'queued', 'pr/200', None, False),
        (130, 'queued', 'ob/closed1', None, True), (90, 'queued', 'ob/open1', None, False),
        (58, 'running', 'ob/closed1', 'box/t9', True), (264, 'running', 'ob/open1', 'box/t9', False),
        (2, 'running', 'pr/101', 't9', True), (2, 'running', 'pr/200', 'box/t9', False),
        (1, 'running', 'pr/200', 'box/t1', False), (1, 'running', 'pr/100', 'box/t1', False)]

    def rows(self):
        root, project = self.row['cwd'], wq.project_key(self.row['cwd'])
        made = []
        for count, state, source, worker, finished in self.SHAPES:
            for _ in range(count):
                kind, ident = source.split('/')
                r = dict(row(('#%s work' if kind == 'pr' else 'ob %s') % ident, state=state, at=self.NOW - 3600),
                         source_id=project + '/' + source, project_key=project, cwd=root, refilled=True, finished=finished)
                if state == 'running':
                    r.update(worker=worker, to='box', started_at=self.NOW - 3600, launch_attempted=True, decision_id='d' * 32)
                made.append(r)
        return made

    def settle(self, rows, hc_state=None, states=None, ended=None, ts=None, prs=(), reports=None, items=None):
        states = {'100': 'MERGED', '101': 'CLOSED', '200': 'OPEN'} if states is None else states
        ended = {'closed1': 'obligation closed'} if ended is None else ended
        with patch('obligations.settled', return_value=(ended, reports or {})), \
                patch('obligations.pr_states', return_value=states):
            return wq.settle_rows(rows, self.row['cwd'], self.UP if hc_state is None else hc_state, prs, items or {},
                                  self.NOW if ts is None else ts)

    def journal(self):
        return [json.loads(x) for x in Path(os.environ['AGENT_ORCHESTRATOR_LOG']).read_text().splitlines()]

    def test_a_check_holds_what_discovery_would_hold_and_lets_go_when_the_reason_ends(self):
        """24 Dec 2026: 22 rows stood free to start after a pause, nine of them blocked under a named owner."""
        import obligations
        base = dict(state='open', owner='t1', kind='self', status='overdue', item='APP-7: the export page is slow', next='measure it', since=self.NOW - 60, source='request')
        items = {'blocked': dict(base, state='blocked', next='waits for his pick'), 'typed': dict(base, next=obligations.TYPED_NEXT),
                 'ledger': dict(base, source='ask', next=obligations.LEDGER_NEXT), 'timed': dict(base, source='scheduled', next='run it'),
                 'lives': dict(base, source='handoff', ts=self.NOW - 60, **{'from': 'box/t7'}), 'order': dict(base, merge_order=True, next=obligations.TYPED_NEXT),
                 'planned': base}
        items = {i: dict(o, id=i) for i, o in items.items()}
        rows = [dict(row('ob ' + i, at=self.NOW - 60), cwd=self.row['cwd']) for i in items]
        live = json.dumps([dict(address='box/t7', agent='codex', state='live')])
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {'OBLIGATIONS_LIVE': live, 'AGENT_SENDS_STORE': temp + '/sends'}):
            kept, _ = self.settle(rows, items=items)
            holds = {r['label'][3:]: r.get('discovery_hold') for r in kept}
            self.assertEqual(holds, {'blocked': wq.BLOCKED_HOLD + 'waits for his pick', 'typed': wq.TYPED_HOLD, 'ledger': wq.TYPED_HOLD,
                                     'timed': wq.CHECK_HOLD, 'lives': wq.ASKER_HOLD, 'order': None, 'planned': None})
            for o in items.values():
                o.update(state='open', source='request', next='measure it')
            kept, _ = self.settle(kept, items=items)
        self.assertFalse([r for r in kept if r.get('discovery_hold')])

    def test_a_row_names_its_pull_request_without_the_sign(self):
        self.assertEqual([wq.row_about(dict(label=l, brief=b)) for l, b in (('PR 1968 walk', None), ('PR2468 sign-up check', ''), ('nightly', 'see PR 77'))],
                         ['1968', '2468', None])

    def test_a_recorded_smoke_takes_its_row_out_of_the_queue(self):
        """A pass ends the check. A fail leaves it open for the Orchestrator, and nobody is sent to run it again."""
        ident = 'product-missing-2723-abc'
        made = dict(row('ob ' + ident, at=self.NOW - 60), cwd=self.row['cwd'], project_root=self.row['cwd'])
        item = dict(id=ident, source='product', pr='2723', state='open', status='overdue', since=self.NOW - 60)
        for what, items, ended, stays in (('no result yet', {ident: item}, {}, 1), ('pass', {}, {ident: 'obligation closed'}, 0),
                                          ('fail', {ident: dict(item, smoke_failed=True)}, {}, 0)):
            with self.subTest(what):
                kept, _ = self.settle([dict(made)], items=items, ended=ended)
                self.assertEqual(len(kept), stays)

    def test_snapshot_shapes_retire_finished_rows_and_requeue_open_ones(self):
        rows = self.rows()
        kept, notes = self.settle(rows)
        self.assertEqual(len(rows) - len(kept), 34 + 4 + 130 + 58 + 2)
        self.assertFalse([r for r in kept if r['finished']])
        self.assertIn('228 finished row(s) retired', notes[0])
        reasons = {r['reason'] for r in self.journal() if r['t'] == 'queue-retired'}
        self.assertEqual(reasons, {'PR #100 merged', 'PR #101 closed', 'obligation closed'})
        self.assertEqual(sum(r['state'] == 'running' for r in kept), 264 + 2 + 2)   # one grace period first
        kept, _ = self.settle(kept, ts=self.NOW + wq.HAND_CLAIM_S)
        running = [r for r in kept if r['state'] == 'running']
        self.assertEqual({r['worker'] for r in running}, {'box/t1'})   # a live worker keeps even a merged PR's row
        back = next(r for r in kept if r.get('last_claim'))
        self.assertEqual((back['state'], back['worker'], back['attempts']), ('queued', None, 1))
        self.assertNotIn('decision_id', back)

    def test_failed_and_partial_reads_retire_nothing(self):
        rows = self.rows()
        listed = {i: dict(id=i, item='APP-7', since=self.NOW) for i in ('open1', 'closed1')}
        for hc_state in ({}, {'terminals': None}):
            kept, notes = self.settle(rows, hc_state, states={}, ended={}, items=listed, prs=None)
            self.assertEqual((len(kept), notes), (len(rows), []))
        self.assertFalse(any(r.get('discovery_hold') for r in rows if '/ob/' in r['source_id']))
        self.assertEqual({r['discovery_hold'] for r in rows if '/pr/' in r['source_id'] and r['state'] == 'queued'},
                         {wq.PR_UNREAD})
        self.settle(rows, {}, states={}, ended={}, items=listed)   # the next read succeeds
        self.assertFalse(any(r.get('discovery_hold') for r in rows))

    def test_unreachable_machine_never_proves_its_worker_gone(self):
        rows = self.rows()
        for machines in ([], [{'name': 'box', 'state': 'reconnecting'}]):
            state = dict(self.UP, machines=machines)
            kept, _ = self.settle(rows, state, ended={})
            kept, _ = self.settle(kept, state, ended={}, ts=self.NOW + 9999)
            self.assertEqual(sum(r['state'] == 'running' and '/' in r['worker'] for r in kept), 58 + 264 + 2 + 2)

    def test_unbound_launch_needs_its_own_machine_read(self):
        claim = dict(self.row, label='#200 work', worker=None, launch_attempted=True, started_at=self.NOW - 3600, at=self.NOW - 3600)
        name = wq.worker_name(claim['label'], claim['decision_id'])
        machines = {'box': dict(BOX, herdr='box')}
        present = dict(self.UP, terminals=[{'address': 'box/t5', 'name': name, 'agent': 'codex', 'state': 'live'}])
        own = dict(self.UP, terminals=[{'address': 'box/t5', 'agent': 'codex', 'state': 'live'}])
        self.assertFalse(wq.worker_gone(claim, present, machines))
        self.assertTrue(wq.worker_gone(claim, own, machines))   # an unnamed terminal is someone's own session
        self.assertFalse(wq.worker_gone(claim, dict(self.UP, machines=[]), machines))
        self.assertTrue(wq.worker_gone(claim, self.UP, machines))

    def test_another_projects_pr_number_and_post_merge_work_stay(self):
        root = self.row['cwd']
        keep = [dict(row('merge-100'), cwd='/elsewhere', project_key='other'), row('merge-101'),
                dict(row('ob closed1'), cwd='/elsewhere'), dict(row('verify-100-return'), cwd=root),
                dict(row('sim checks #100 #101'), cwd=root), dict(row('pr100-deploy-smoke'), cwd=root),
                dict(row('finish 100 tax imports'), cwd=root)]
        ordered = dict(row('merge-101'), cwd=root, ask_id='o-1', brief="Simon's merge order for #101")
        kept, _ = self.settle(keep + [dict(row('finish-100'), cwd=root), dict(row('merge-100'), cwd=root), ordered])
        self.assertEqual([r['label'] for r in kept], [r['label'] for r in keep])
        self.assertFalse(any(r.get('discovery_hold') for r in kept))
        made = dict(row('#100 title'), cwd=root, refilled=True, brief='Continue PR #100 (title) in its checkout')
        self.assertEqual(self.settle([made])[0], [])     # a generated row, even with no source id
        other = dict(made, brief='Repair PR https://github.com/other/app/pull/100 in its checkout')
        with patch('monitoring_only.origin_slug', return_value='org/app'):
            self.assertEqual(len(self.settle([other])[0]), 1)     # another repository's #100
        self.assertEqual(len(self.settle([dict(made)], prs=None)[0]), 1)     # no open list: a cached state may be stale

    def test_an_ask_is_judged_by_the_one_list_that_holds_it(self):
        """30 Dec 2026: a row stayed after its ask was closed, because the check read another project's list."""
        import obligations
        with tempfile.TemporaryDirectory() as temp:
            root, other = Path(self.row['cwd']), Path(temp) / 'other'
            here = Path(temp) / 'here'
            for home, asks in ((other, {'gone': True, 'both': True, 'open': False}), (here, {'both': False})):
                (home / '.context').mkdir(parents=True)
                (home / obligations.STORE).write_text(''.join(json.dumps(r) + '\n' for ident, shut in asks.items() for r in [
                    dict(t='open', id=ident, ts=self.NOW - 90, item='x', next='y', owner='t1'),
                    *([dict(t='close', id=ident, ts=self.NOW - 60, evidence='seen')] if shut else [])]))
            rows = [dict(row('ob gone'), cwd=str(root)), row('ob gone'), dict(row('ob both'), cwd=str(root)),
                    dict(row('ob open'), cwd=str(root)), dict(row('ob gone'), cwd='/p/third', at=1), row('gone by name')]

            def left(unread=None):
                with patch('obligations.store_roots', return_value=[here, other]), patch('obligations.pr_states', return_value={}):
                    kept, notes = wq.settle_rows([dict(r) for r in rows], root, self.UP, (), {}, self.NOW)
                self.assertEqual([n.split(' in ')[1] for n in notes if 'list of asks' in n], [f"{unread} can't be read whole"] if unread else [])
                return [(r['label'], r.get('cwd')) for r in kept]
            kept = [(r['label'], r.get('cwd')) for r in rows]
            self.assertEqual(left(), kept[2:])      # in two lists, open, another project's row and a plain name all stay
            whole = (here / obligations.STORE).read_text()
            (here / obligations.STORE).write_text(whole + '{"t": "open", "id": "go')
            self.assertEqual(left(here), kept)      # the ask can stand in the list that can't be read whole
            (here / obligations.STORE).write_text(whole)
            (other / obligations.STORE).write_bytes(b'\xff\xfe not a list')
            self.assertEqual(left(other), kept)     # a list nobody can read deletes nothing, and the check names it

    def test_hand_work_naming_a_finished_pr_waits_by_name_and_is_never_deleted(self):
        root = self.row['cwd']
        job = dict(row('#200 backup email', at=self.NOW - 60), cwd=root, brief='do it in #201, then close #200')
        wait = dict(row('#200 backfill', state='waiting-human', at=self.NOW - 60), cwd=root, on='approve the backfill')
        fresh = dict(row('#100 follow-up: refund test', at=self.NOW - 60), cwd=root)
        self.settle([job, wait, fresh])                                   # seen open
        kept, _ = self.settle([job, wait, fresh], states={'100': 'MERGED', '200': 'CLOSED'})
        self.assertEqual([r.get('discovery_hold') for r in kept], [wq.PR_DONE_HOLD, wq.PR_DONE_HOLD, None])
        self.assertIn('[#200 backup email, #200 backfill]', wq.held_line(kept))
        kept, _ = self.settle(kept, prs=[{'number': 200}])
        self.assertFalse(any(r.get('discovery_hold') for r in kept))

    def test_a_claim_whose_launcher_is_running_is_left_alone(self):
        claim = dict(self.row, label='#200 work', worker=None, launch_attempted=True, decision_id='e' * 32, state='running',
                     to='gone', started_at=self.NOW - 3600, at=self.NOW - 3600, gone_since=self.NOW - 3600)
        with patch.object(wq, 'worker_gone', return_value=True):
            with wq.launch_lock('e' * 32):
                self.assertEqual(self.settle([claim])[0][0]['state'], 'running')
            claim['gone_since'] = self.NOW - 3600
            self.assertEqual(self.settle([claim])[0][0]['state'], 'queued')

    def test_a_sibling_worktrees_journal_never_ends_this_ones_ask(self):
        with tempfile.TemporaryDirectory() as other:
            (Path(other) / '.context').mkdir()
            mine = dict(row('ob closed1'), cwd=other, project_key=wq.project_key(self.row['cwd']))
            self.assertEqual(len(self.settle([mine])[0]), 0)      # no journal of its own, so this one speaks for it
            (Path(other) / '.context' / 'obligations.jsonl').write_text('{}')
            self.assertEqual(len(self.settle([mine])[0]), 1)

    def test_a_late_report_never_closes_the_newer_claim(self):
        claim = dict(worker='box/t9', decision_id='a' * 32, to='box', started_at=self.NOW - 60, source_generation='A')
        r = dict(row('ob ask1', state='running'), worker=None, decision_id='b' * 32, source_id='p/ob/ask1',
                 source_generation='B', to='box', started_at=self.NOW, last_claim=claim)
        _, rows, _ = wq.apply_report([r], {}, 'box/t9', 'done', label='ob ask1', machines=MACHINES, worker_alive=False, defer=True)
        self.assertEqual(rows, [r])
        with wq.alloc.migration_log() as (history, _):
            self.assertEqual([h['source_generation'] for h in history if h.get('t') == 'queue-report'], ['A'])
        waiting = dict(r, state='queued', decision_id=None)
        other = dict(row('job B', state='running'), worker='box/t9', to='box', started_at=self.NOW)   # the address, reused
        _, rows, _ = wq.apply_report([waiting, other], {}, 'box/t9', 'done', machines=MACHINES, worker_alive=False, defer=True)
        self.assertEqual(rows, [waiting])

    def test_an_existing_old_ask_row_is_held_before_any_dispatch(self):
        unlisted = dict(row('ob open1', at=self.NOW - 3 * self.DAY), cwd=self.row['cwd'])
        self.assertEqual(self.settle([unlisted])[0][0]['discovery_hold'], wq.UNLISTED_HOLD)
        old = dict(row('ob open1'), cwd=self.row['cwd'])
        item = dict(id='open1', item='APP-7', since=self.NOW - 2 * self.DAY)
        self.assertEqual(self.settle([old], items={'open1': item})[0][0]['discovery_hold'], wq.TRIAGE_HOLD)
        self.assertNotIn('discovery_hold', self.settle([old], items={'open1': dict(item, since=self.NOW)})[0][0])

    def test_reopened_pr_and_a_report_for_a_merged_pr(self):
        rows = [dict(row('merge-101'), cwd=self.row['cwd']), dict(row('ob relay1'), cwd=self.row['cwd'])]
        self.assertEqual(self.settle(rows, prs=None, states={})[0], rows)
        rows[0].pop('discovery_hold')
        kept, _ = self.settle(rows, prs=[{'number': 101}], reports={'relay1': '100'})
        self.assertEqual([r['label'] for r in kept], ['merge-101'])

    def gone(self, **fields):
        r = dict(row('hand job', state='running', at=self.NOW - 3600), worker='box/t9', to='box', cwd=self.row['cwd'],
                 gone_since=self.NOW - wq.HAND_CLAIM_S, **fields)     # no started_at: old rows lack it
        back = self.settle([r])[0][0]
        self.assertEqual(back['last_claim']['started_at'], r['at'])
        return back

    def test_requeued_work_that_may_be_finished_or_keeps_ending_waits_for_a_look(self):
        self.assertEqual(self.gone()['discovery_hold'], wq.RESULT_HOLD)
        self.assertNotIn('discovery_hold', self.gone(source_id='p/pr/200'))
        self.assertEqual(self.gone(source_id='p/pr/200', attempts=1)['discovery_hold'], wq.LIMIT_HOLD)
        old = self.gone(source_id='p/ob/open1')
        old = self.settle([dict(old, label='ob open1', state='running', worker='box/t9', at=self.NOW - 5 * self.DAY, attempts=0,
                                started_at=self.NOW - 3600, gone_since=self.NOW - 3600)])[0][0]
        self.assertEqual(old['discovery_hold'], wq.TRIAGE_HOLD)   # relaunched an hour ago, asked five days ago
        self.assertIn('WAITS FOR A LOOK: 1 row(s)', wq.held_line([old]))

    def test_late_done_report_closes_the_requeued_row_and_a_parked_worker_keeps_its_row(self):
        back = self.gone()
        _, rows, _ = wq.apply_report([back], {}, 'box/t9', 'done', machines=MACHINES, worker_alive=False, defer=True)
        self.assertEqual(rows, [])
        project = wq.project_key(self.row['cwd'])
        ask = dict(id='ask1', state='open', owner='t1', kind='self', status='overdue', item='APP-7', next='y', since=self.NOW - 60)
        rows = []
        self.discover(rows, [], [ask])
        rows[0].update(state='running', worker='box/t9', to='box', decision_id='f' * 32, started_at=self.NOW - 3600,
                       at=self.NOW - 3600, gone_since=self.NOW - 3600)
        rows = self.settle(rows, items={'ask1': ask})[0]
        self.assertEqual(rows[0]['state'], 'queued')
        moved = [dict(rows[0], source_generation='newer')]
        self.assertEqual(wq.apply_report(moved, {}, 'box/t9', 'done', machines=MACHINES, worker_alive=False, defer=True)[1], moved)
        _, rows, _ = wq.apply_report(rows, {}, 'box/t9', 'done', machines=MACHINES, worker_alive=False, defer=True)
        with wq.alloc.migration_log() as (history, _):
            done = {(h.get('source_id'), h.get('source_generation')) for h in history if h.get('t') == 'queue-report'}
        self.assertIn(project + '/ob/ask1', {s for s, _ in done})
        again = wq.discover_event_work(rows, self.row['cwd'], project, 'work', [], [ask], [], self.NOW, completed=done)
        self.assertEqual((rows, again[0]), ([], []))   # finished work is not offered a second time
        r = dict(row('hand job', state='running'), worker='box/t9', started_at=self.NOW - 3600, gone_since=0)
        note = dict(row('resume box/t9 space abcd1234', state='waiting-human'), kind='resume')
        self.assertEqual(self.settle([r, note])[0][0]['state'], 'running')

    def discover(self, rows, prs, items, terms=()):
        return wq.discover_event_work(rows, self.row['cwd'], wq.project_key(self.row['cwd']), 'work', prs, items,
                                      list(terms), self.NOW)

    def test_automatic_followup_rule_keeps_manual_selection_and_stale_text_separate(self):
        project = wq.project_key(self.row['cwd'])
        followup = dict(row('fixture follow-up'), cwd=self.row['cwd'], project_key=project,
                        stalled_followup=True, owner='box/t77')
        ordinary = dict(followup, label='ordinary', stalled_followup=False, owner=None,
                        left_out='its owner box/t77 goes on with it')
        manual = dict(ordinary, label='manual', auto_launch=True)
        rows = [followup, ordinary, manual]
        eligible, added = self.discover(rows, [], [])
        self.assertEqual((eligible, added), ([ordinary, manual], []))
        starts = wq.pass_starts(self.row['cwd'])
        self.assertEqual([starts(r) for r in rows], [False, True, True])
        why = 'its owner box/t77 goes on with it'
        self.assertEqual(wq.left_out(rows, eligible, lambda r: True, 'work', set()), {why:[followup['label']]})
        self.assertIn(why, wq.left_out_line(rows))
        # The general selector still serves an explicit/manual request for that follow-up.
        with patch.object(wq, 'known_prs', return_value={}), \
             patch.object(wq, 'by_value', return_value=[(followup, (), '')]), \
             patch.object(wq, 'own_hold', return_value=(dict(agent='codex', platform='linux'), 'codex', 'codex', None)), \
             patch.object(wq.alloc, 'queued_placement', return_value=dict(placements=[dict(machine='box')])), \
             patch.object(wq, 'log_held'):
            selected, _, _ = wq.select([followup], MACHINES, {}, self.NOW, holds=[], provider_check=lambda a: False)
        self.assertIs(selected, followup)

    def test_failed_pr_read_holds_pr_rows_only(self):
        ask = dict(id='ask1', state='open', owner='t1', kind='self', status='overdue', item='APP-7: Compare vendors', next='Report',
                   since=self.NOW - 60)
        relay = dict(ask, id='relay1', pr='200')
        pr = dict(number=200, title='x', isDraft=True, headRefOid='a')
        rows = [dict(row('Research packaging'), cwd=self.row['cwd']), dict(row('merge-300'), cwd=self.row['cwd'], brief='Finish'),
                dict(row('pip fixes', at=1), cwd=self.row['cwd'], brief='Fix PR 200 copy')]
        self.discover(rows, [pr], [ask, relay])
        eligible, _ = self.discover(rows, None, [ask, relay])
        self.assertEqual({r['label'] for r in eligible}, {'Research packaging', 'ob ask1'})
        holds = {r['label']: r.get('discovery_hold') for r in rows}
        self.assertEqual((holds['#200 x'], holds['ob relay1'], holds['ob ask1']), (wq.PR_UNREAD, wq.PR_UNREAD, None))
        self.discover(rows, [pr], [ask, relay])
        self.assertFalse([r for r in rows if r.get('discovery_hold')])

    def test_old_unanswerable_and_exhausted_asks_are_not_launched(self):
        base = dict(state='open', owner='t1', kind='self', status='overdue', item='APP-7', next='y', since=self.NOW - 60)
        items = [dict(base, id='old', since=self.NOW - 2 * self.DAY), dict(base, id='order', since=self.NOW - 2 * self.DAY, merge_order=True),
                 dict(base, id='orphan', worker_request=True, **{'from': 'box/t9'}), dict(base, id='tried')]
        rows = [dict(row('ob old'), cwd=self.row['cwd'], ask_id='old')]
        self.discover(rows, [], items, self.UP['terminals'])
        tried = next(r for r in rows if r['label'] == 'ob tried')
        tried['attempts'] = 2
        tried.pop('source_generation')   # as ask_watch.repair creates it
        eligible, _ = self.discover(rows, [], items, self.UP['terminals'])
        self.assertEqual([r['label'] for r in eligible], ['ob order'])
        self.assertEqual({r['label']: r.get('discovery_hold') for r in rows}['ob tried'], wq.LIMIT_HOLD)
        items[3]['next'] = 'a new step'
        self.assertIn('ob tried', [r['label'] for r in self.discover(rows, [], items, self.UP['terminals'])[0]])

    def test_his_bare_words_and_a_reply_watch_start_nobody(self):
        import obligations
        base = dict(state='open', owner='orchestrator', kind='self', status='overdue', next=obligations.TYPED_NEXT, since=self.NOW - 60, source='request')
        items = [dict(base, id='words', item='so all of it will be done like i asked for the export page'), dict(base, id='planned', item='the export page is slow', next='measure the export page for APP-7'),
                 dict(base, id='order', item='merge the export page', merge_order=True), dict(base, id='watch', item='Reply watch on a thread', source='reply-watch', next='read it'),
                 dict(base, id='said', item="I'll read src/export.py at 13:00", source='promise', said=True, next='read it')]
        rows = [dict(row('ob words'), cwd=self.row['cwd'])]
        self.assertEqual([r['label'] for r in self.discover(rows, [], items)[0]], ['ob planned', 'ob order'])
        self.assertEqual(rows[0]['discovery_hold'], wq.TYPED_HOLD)
        with patch.object(wq, 'finish_line_holds', return_value={}), patch.object(wq, 'now_ts', return_value=self.NOW):
            self.assertEqual([label for label, _ in wq.open_work(self.row['cwd'], prs=[], obligation_rows=items)], ['ob planned', 'ob order'])

    def test_a_row_for_what_he_typed_leaves_with_his_ask(self):
        rows = [dict(row(ident), typed=ident, cwd=self.row['cwd']) for ident in ('closed1', 'open1')]
        self.assertEqual([r['label'] for r in self.settle(rows)[0]], ['open1'])

    def test_his_one_list_orders_the_queue_and_names_the_first_three(self):
        ts, known = 1000, {'a/b': {'at': 1000, 'folder': 'b', 'prs': {n: dict(title='x', headRefName='h' + n) for n in ('11', '12', '13')}}}
        rows = [dict(row(label), cwd='/w/b') for label in ('#11 x', 'not listed', 'menu', '#12 y', 'broken')]
        rows[-1].update(priority='live')
        rows[1]['brief'] = 'Start only after #12 is merged. Then build it'
        places = {'a/b': {'menu': 1, '#12': 2, '#13': 3, '#11': 4}, 'c/d': {'#11': 0}}
        with patch.object(wq, 'listed_places', return_value=places), patch.object(wq, 'lead_order', return_value=dict(repo='a/b', prs=['11'], root=None)):
            ordered = wq.by_value(rows, ts, known)
            self.assertEqual([r['label'] for r, _, _ in ordered], ['broken', 'menu', '#12 y', '#11 x', 'not listed'])
            self.assertIn('number 1 of all open work', ordered[1][2])
            joined = [dict(rows[1], brief=''), dict(rows[1], label='his', typed='w-1', brief='')]
            with patch.object(wq, 'listed_places', return_value={'a/b': {'ob w-1': 9}}):
                self.assertEqual([r['label'] for r, _, _ in wq.by_value(joined, ts, known)], ['his', 'not listed'], 'a row for what he typed has the place of his words')
            with patch.object(wq.alloc, 'read_parked', return_value=[]):
                self.assertEqual([x['pr'] for x in wq.first_items(ts, known)], ['12', '13', '11'])
        for brief, own in ((rows[1]['brief'], ''), ('Row 1 first (base #12), then row 2', ''), ('Finish #12: its last check', '12')):
            self.assertEqual(wq.job_pr(dict(rows[1], brief=brief), known), own, brief)

    def test_the_first_of_the_list_that_can_start_does_and_none_waits_for_the_ones_above(self):
        rows = [dict(row(label), cwd='/w/b') for label in ('last', 'Repair prerequisites for #12', 'waits', 'unknown', 'second')]
        rows[2]['discovery_hold'] = 'his merge word'
        places, known = {'a/b': {'waits': 1, 'second': 2, '#12': 3, 'last': 4}}, {'a/b': {'at': 1000, 'folder': 'b', 'prs': {'12': dict(title='x', headRefName='h')}}}
        began = []
        with patch.object(wq, 'listed_places', return_value=places), patch.object(wq, 'known_prs', return_value=known), patch.object(wq, 'provider_hold', return_value=None):
            while True:
                got, why, rows, _ = wq.take_next(rows, {}, 'box', ts=1000, machines=MACHINES, loads={'mac': dict(LOAD), 'box': dict(LOAD)}, hold=False, reserve=False)
                if not got:
                    break
                began.append(got['label'])
        self.assertEqual(began, ['second', 'Repair prerequisites for #12', 'last', 'unknown'])
        self.assertIn('waits: his merge word', why)

    def test_an_unclear_text_and_work_on_this_config_start_nobody(self):
        import obligations
        base = dict(state='open', owner='orchestrator', kind='self', status='overdue', next='act on it', since=self.NOW - 60, source='handoff')
        cut = 'Accepted: hole 1 will run the exact-head gate for #41 when PASS is missing, name the resulting open ro'
        cases = (
            # both wrong starts of 24 Dec 2026, word for word where it matters
            ('fault', dict(source='symptom', item='done but my screen locked on the failed test 19', next=obligations.SYMPTOM_NEXT), wq.TYPED_HOLD),
            ('config', dict(item='t9 cfg-judges: ' + cut, report=cut + 'ws, and keep the order pending', **{'from': 't9 cfg-judges'}), wq.CONFIG_HOLD),
            ('cut', dict(item='t9: ' + cut, report=cut + 'ws, and keep the order pending'), wq.CUT_HOLD),
            ('dots', dict(item='read APP-7 and …'), wq.CUT_HOLD),
            ('branch', dict(item='finish config-update/some-unit'), wq.CONFIG_HOLD),
            ('nameless', dict(item='the last test failed on the phone'), wq.NAMELESS_HOLD),
            ('number', dict(item='test 19 failed at 14:30 with 200 rows'), wq.NAMELESS_HOLD),
            ('how-to', dict(item='the last test failed', next='answer it (references/connectors-setup.md)'), wq.NAMELESS_HOLD),
            # a worker may start: the thing to open is named
            ('bound', dict(source='symptom', item='my screen is blank after the payment', next='open the payment page of #41 and read its log'), None),
            ('ticket', dict(item='APP-7: the export page is slow'), None),
            ('pull', dict(item='the export page is slow', pr='41'), None),
            ('file', dict(item='src/export/page.tsx renders twice'), None),
            ('alert', dict(item='take https://chat.example.com/archives/C1/p2 and fix it'), None),
            ('whole', dict(item='t9: #41 needs a test for refunds', report='#41 needs a test for refunds'), None),
            ('mentions', dict(item='#41 fails; its log is in ~/.agents/state', pr='41'), None),
            ('order', dict(item='merge it', merge_order=True), None))
        items = [{**base, 'id': name, **over} for name, over, _ in cases]
        terms = self.UP['terminals']
        self.assertEqual({o['id']: wq.starts_nobody(o, terms) for o in items}, {n: hold for n, _, hold in cases})
        rows = [dict(row('ob ' + n), cwd=self.row['cwd']) for n, _, hold in cases if hold]
        started = [r['label'] for r in self.discover(rows, [], items, terms)[0]]
        self.assertFalse({'ob ' + n for n, _, hold in cases if hold} & set(started), started)
        self.assertEqual({r['label'][3:]: r.get('discovery_hold') for r in rows}, {n: hold for n, _, hold in cases})

    def test_a_live_or_answered_workers_report_starts_no_second_worker(self):
        import agent_sends
        base = dict(state='open', owner='t1', kind='self', status='overdue', item='which plan for #41?', next='answer it', since=self.NOW - 60, ts=self.NOW - 60, source='handoff')
        items = [dict(base, id='live', **{'from': 'box/t7'}), dict(base, id='answered', **{'from': 'box/t8'}), dict(base, id='gone', **{'from': 'box/t9'}),
                 dict(base, id='earlier', **{'from': 'box/t6'}), dict(base, id='own')]
        terms = self.UP['terminals'] + [dict(address='box/t7', agent='codex', state='live')]
        with tempfile.TemporaryDirectory() as temp, patch.object(agent_sends, 'store', return_value=Path(temp) / 'sends.jsonl'):
            agent_sends.note([('box/t8', 'plan two')], self.NOW - 30)
            agent_sends.note([('box/t6', 'start with plan one')], self.NOW - 90)
            rows = []
            self.assertEqual([r['label'] for r in self.discover(rows, [], items, terms)[0]], ['ob gone', 'ob earlier', 'ob own'])
            rows += [dict(row('ob live'), cwd=self.row['cwd']), dict(row('ob answered'), cwd=self.row['cwd'])]
            self.discover(rows, [], items, terms)
            self.assertEqual([r['discovery_hold'] for r in rows[-2:]], [wq.ASKER_HOLD, wq.ANSWERED_HOLD])

    def test_a_chat_reply_that_names_no_task_never_goes_to_a_worker(self):
        base = dict(state='open', owner='t1', kind='self', status='overdue', next='y', since=self.NOW - 60, source='request')
        rows = []
        self.discover(rows, [], [dict(base, id='task', item='write the refund test for members in refund.test.ts')])
        chat = dict(base, id='chat', item='ok then finish it all to completion')
        rows.append(dict(row('ob chat'), cwd=self.row['cwd']))
        eligible, _ = self.discover(rows, [], [chat, dict(base, id='task', item='write the refund test for members in refund.test.ts')])
        self.assertEqual([r['label'] for r in eligible], ['ob task'])
        self.assertEqual(next(r for r in rows if r['label'] == 'ob chat')['discovery_hold'], wq.CHAT_HOLD)

    def test_one_outage_logs_once_and_names_its_recovery(self):
        from unittest.mock import Mock
        scope = Mock(login='me', authored_prs=Mock(return_value=[]))
        failing = subprocess.TimeoutExpired('gh', 15)
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ), patch.object(wq, 'log_line') as log, \
                patch('monitoring_only.origin_slug', return_value='org/app'), \
                patch.object(wq, '_pr_cache', return_value=Path(temp) / 'cache'), \
                patch('guarded_rollback.github', side_effect=[failing, failing, failing, scope, scope]) as reads:
            os.environ.pop('WORK_QUEUE_PRS', None)
            got = [wq.open_prs(temp, fresh=True) for _ in range(5)]
        self.assertEqual(got, [None, None, None, [], []])
        self.assertEqual(reads.call_count, 5)
        self.assertEqual(log.call_count, 2)
        self.assertIn('readable again after 3 failed', log.call_args.args[0])

    def test_a_drain_reads_prs_once_with_the_deferred_limit(self):
        import argparse
        args = argparse.Namespace(root=self.row['cwd'], session='s', event_id=None, pass_facts={})
        with patch('worker_launch.repo_boundary', return_value='work'), patch.object(wq, 'quota_hold', return_value=False), \
                patch('worker_liveness.hc_json', return_value=self.UP), patch.object(wq, 'terminal_labels', return_value={}), \
                patch('obligations.collect', return_value=([], 0)), patch('obligations._ledger_text', return_value=''), \
                patch.object(wq, 'open_prs', return_value=None) as read:
            for _ in range(3):
                self.assertTrue(wq.prepare_reconcile(args)['retryable'])
        read.assert_called_once_with(Path(args.root).resolve(), timeout=wq.PR_READ_S, fresh=True)
        self.assertGreaterEqual(wq.PR_READ_S, 15)

    def test_a_held_branch_keeps_a_short_retry_until_the_brief_changes(self):
        r = dict(self.row, brief='call the service')
        for tries, wait in ((1, 300), (2, 300), (3, 300)):
            with redirect_out(), patch.object(wq, 'now_ts', return_value=self.NOW):
                wq.release_claim([r], dict_claim(r), 'Branch held: live worker box/t19h')
            self.assertEqual(r['brief_refused']['tries'], tries)
            self.assertTrue(wq.brief_hold(r, self.NOW + wait - 1))
            self.assertIsNone(wq.brief_hold(r, self.NOW + wait))
        self.assertIsNone(wq.brief_hold(dict(r, brief='fixed'), self.NOW))


def dict_claim(r):
    r.update(state='running', decision_id='c' * 32)
    return r


def redirect_out():
    from contextlib import redirect_stdout
    return redirect_stdout(io.StringIO())


class QueueLock(unittest.TestCase):
    """2026-12-22: each held row re-read a 169 MB event log under the queue lock, so report hung with no output, a
    second folder's check stayed blank, and finished rows were still offered with launch commands."""

    def test_appending_never_reads_the_history(self):
        with patch('orchestrator_log._rows', side_effect=AssertionError('read the whole log')):
            held = [dict(row('r%d' % i), discovery_hold='look first') for i in range(50)]
            self.assertIsNone(wq.select(held, MACHINES, {'mac': LOAD, 'box': LOAD}, 1000, record=True)[0])
            claim = dict(row('job', state='running'), worker='box/t3', to='box', decision_id='a' * 32)
            wq.apply_report([claim], {}, 'box/t3', 'done', machines=MACHINES, worker_alive=False, defer=True)
        last = [json.loads(x) for x in Path(os.environ['AGENT_ORCHESTRATOR_LOG']).read_text().splitlines()]
        self.assertEqual([(x['rows'], x['reasons']) for x in last if x['t'] == 'queue-held'][-1], (50, {'look first': 50}))

    def test_a_row_that_finds_no_machine_is_written_down_once_per_reason(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(wq, 'workers_path', return_value=Path(tmp) / 'workers.json'):
            self.assertTrue(wq.refusal_changed('job', {'box': 'load backlog 1.62 per vCPU'}))
            self.assertFalse(wq.refusal_changed('job', {'box': 'load backlog 2.4 per vCPU'}), 'another number is no other reason')
            self.assertTrue(wq.refusal_changed('job', {'box': 'agent cap: 4 of 4'}))
            self.assertTrue(wq.refusal_changed('other', {'box': 'agent cap: 4 of 4'}))
            (Path(tmp) / 'queue-refusals.json').write_text('[')
            self.assertTrue(wq.refusal_changed('job', {'box': 'agent cap: 4 of 4'}), 'an unreadable file writes it again')

    def test_the_prompt_line_never_offers_a_row_that_waits_for_a_look(self):
        held = [dict(row('held %d' % i), discovery_hold=hold) for i, hold in enumerate(wq.LOOK_HOLDS)]
        self.assertEqual(wq.queue_reminder(held), '')
        line = wq.queue_reminder(held + [dict(row('pr unread', at=1), discovery_hold=wq.PR_UNREAD), row('real', at=2)])
        self.assertIn('real', line)
        self.assertNotIn('pr unread', line)    # next is only what can start now
        self.assertNotIn('held', line)

    def test_a_busy_lock_is_said_and_changes_nothing(self):
        out = io.StringIO()
        with wq.queue_lock(), patch.object(wq, 'LOCK_WAIT_S', .3), patch('sys.stderr', out):
            self.assertEqual(wq.main(['report', '--worker', 't1', '--status', 'done']), 75)
        self.assertIn('QUEUE BUSY', out.getvalue())
        with wq.queue_lock(timeout=.3):
            pass    # released again

    def test_a_round_that_asks_its_own_machine_gets_an_answer(self):
        """31 Dec 2026: a round holds the lock and asks this machine too where its chats work. That read waited for the same lock and
        was ended after 8 s, every time, so the workers of this machine counted by name only."""
        out = io.StringIO()
        with wq.queue_lock(), patch.object(wq, 'LOCK_WAIT_S', 0), patch.object(wq, 'working_on', return_value={'t1': {}}), \
                patch.object(wq, 'branch_users', return_value=['t2']), patch('sys.stdout', out):
            self.assertEqual([wq.main(['working-on']), wq.main(['branch-users', 'o/r', 'b'])], [0, 0])
        self.assertEqual(out.getvalue().split('\n'), ['{"t1": {}}', 't2', ''])

    def test_only_a_queue_worker_reports_ready(self):
        text = 'Both review points are fixed, ready to land'
        held = dict(row('job', state='running'), worker='box/t3')
        self.assertIsNone(wq.queue_report('t17', text, [held], {}))                 # a parent or peer
        self.assertEqual(wq.queue_report('box/t3', text, [held], {})[0], 'ready')
        self.assertEqual(wq.queue_report('box/t4', text, [], {'box/t4': {}})[0], 'ready')
        self.assertEqual(wq.queue_report('t17', 'done, preserved: abc1234', [], {}), ('done', None))
        waiting = [row('next one')]
        lines, rows, workers = wq.apply_report(waiting, {}, 't17', 'ready', on='look', machines=MACHINES)
        self.assertEqual((rows, workers), ([row('next one')], {}))                  # and claims nothing
        self.assertIn('nothing recorded', lines[0])

    def test_another_projects_rows_get_no_launch_command(self):
        far = [dict(row('job %d' % i, state='running'), decision_id='b' * 32, started_at=0, cwd='/p/other') for i in (1, 2)]
        near = dict(row('mine', state='running'), decision_id='c' * 32, started_at=0, cwd='/p/here')
        found, _, _ = wq.findings(far + [near], {}, ts=9999, machines=MACHINES, ours=lambda r: r['cwd'] == '/p/here')
        text = '\n'.join(found)
        self.assertEqual(text.count('NOT LAUNCHED'), 1)
        self.assertIn('OTHER PROJECT: 2 unlaunched row(s) belong to /p/other', text)

    def test_a_preview_settles_a_copy_without_a_journal_row(self):
        case = SourceSettlesRow('rows'); case.setUp()
        rows = case.rows(); log = Path(os.environ['AGENT_ORCHESTRATOR_LOG'])
        before = log.read_text() if log.exists() else ''
        with patch('obligations.settled', return_value=({'closed1': 'obligation closed'}, {})), \
                patch('obligations.pr_states', return_value={}):
            kept, notes = wq.settle_rows(rows, case.row['cwd'], case.UP, (), {}, case.NOW, record=False)
        self.assertLess(len(kept), len(rows)); self.assertTrue(notes)
        self.assertEqual(log.read_text() if log.exists() else '', before)


class WorkerName(unittest.TestCase):
    def test_every_claim_name_is_a_valid_herdr_name(self):
        import re
        valid = re.compile(r'[a-z][a-z0-9_.-]{0,31}')
        for label in ('#2464 backup email for everyone, no switch', 'ob product-missing-1885-bec965f1c8684ec73c1440e4f3',
                      '2589', '', 'Pip MCP compatibility (Simon 17 Dec)', 'merge-2561'):
            name = wq.worker_name(label, '962698f8fdc54e3e97d8894aa231361d')
            self.assertRegex(name, valid)
            self.assertTrue(valid.fullmatch(name), name)
            self.assertTrue(name.endswith('-962698f8fd'), name)
        self.assertTrue(wq.worker_name('#2464 backup', 'abcdef0123').startswith('pr-2464-backup'))


class SetupHold(unittest.TestCase):
    def test_a_machine_held_in_setup_beside_queued_work_is_a_loud_finding(self):
        held = dict(BOX, state='setup', setup_reason='sleep hold', setup_since=0)
        machines = {'mac': MAC, 'box': held}
        found, _, _ = wq.findings([row('a')], {}, ts=3 * 3600, machines=machines)
        self.assertTrue(any(f.startswith('SETUP HOLDS IDLE MACHINE: box in setup 3.0 h (sleep hold) beside 1')
                            for f in found), found)
        found, _, _ = wq.findings([row('a')], {}, ts=3600, machines=machines)
        self.assertFalse(any('SETUP HOLDS' in f for f in found), found)
        found, _, _ = wq.findings([], {}, ts=3 * 3600, machines=machines)
        self.assertFalse(any('SETUP HOLDS' in f for f in found), found)


class IdleFinding(unittest.TestCase):
    def test_an_idle_slot_beside_a_fitting_item_is_a_finding_and_apply_hands_it_out(self):
        workers = {'box/t2': {'machine': 'box', 'idle_since': 0}}
        rows = []
        found, _, _ = wq.findings(rows, workers, ts=20 * 60, machines=MACHINES)
        self.assertEqual(found, [])  # nothing it can take: not a finding
        rows.append(row('pip review', at=5))
        found, _, _ = wq.findings(rows, workers, ts=9 * 60, machines=MACHINES)
        self.assertEqual(found, [])  # under IDLE_MIN
        found, rows, workers = wq.findings(rows, workers, ts=12 * 60, machines=MACHINES, apply=True)
        self.assertEqual(len(found), 1)
        self.assertIn('IDLE: box/t2 on box; "pip review"', found[0])
        self.assertIn('launch: pip review (normal) on box', found[0])
        self.assertEqual([r['state'] for r in rows if r['label'] == 'pip review'], ['running'])
        self.assertEqual(workers, {})

    def test_an_unlaunched_handout_and_an_unnamed_wait_are_findings(self):
        rows = [dict(row('a', state='running'), started_at=0, to='box'), dict(row('b', state='waiting-human'), on='')]
        found, _, _ = wq.findings(rows, {}, ts=11 * 60, machines=MACHINES)
        self.assertTrue(any(f.startswith('NOT LAUNCHED: a') for f in found), found)
        self.assertTrue(any(f.startswith('UNNAMED WAIT: b') for f in found), found)


class EmptyQueueIsNotTheEnd(unittest.TestCase):
    """Replay 2026-12-09 ~23:30 UTC: every server worker was done at load 0.97 on 4 cores, the queue had run out, and
    15+ open PRs still had agent work (DIRTY drafts, unfinished gates). Nothing refilled it."""
    PRS = [{'number': 2036, 'title': 'last test', 'isDraft': True, 'mergeStateStatus': 'DIRTY', 'url': 'u/2036'},
           {'number': 2041, 'title': 'pip page', 'isDraft': True, 'mergeStateStatus': 'CLEAN', 'url': 'u/2041'},
           {'number': 2047, 'title': 'failing gate', 'isDraft': False, 'mergeStateStatus': 'BLOCKED', 'url': 'u/2047',
            'statusCheckRollup': [{'name': 'site-unit', 'conclusion': 'FAILURE'}]},
           {'number': 2050, 'title': 'green and ready', 'isDraft': False, 'mergeStateStatus': 'CLEAN', 'url': 'u/2050'}]
    SIMON_OB = {'id': 'o-1', 'kind': 'simon', 'status': 'simon', 'item': 'merge word', 'next': ''}
    T1_OB = {'id': 'h1', 'kind': 'self', 'status': 'overdue', 'item': 'queued analysis of #2036', 'next': 'run it'}

    def test_all_workers_done_beside_open_dirty_prs_is_a_finding_and_apply_refills_and_dispatches(self):
        rows = [dict(row('#2032 timing', state='waiting-human'), on="Simon's look: verdict")]
        workers = {'box/t1': {'machine': 'box', 'idle_since': 0}, 'box/t2': {'machine': 'box', 'idle_since': 0}}
        work = wq.open_work('.', prs=self.PRS, obligation_rows=[self.SIMON_OB, self.T1_OB])
        self.assertEqual([w[0] for w in work], ['#2036 last test', '#2041 pip page', '#2047 failing gate', 'ob h1'])
        found, _, _ = wq.findings(list(rows), dict(workers), ts=30 * 60, machines=MACHINES, work=work)
        self.assertTrue(found and found[0].startswith('QUEUE EMPTY WITH OPEN WORK: every worker is done while 4'),
                        found)
        found, rows, workers = wq.findings(rows, workers, ts=30 * 60, machines=MACHINES, work=work, apply=True,
                                           loads={'box': dict(LOAD, load_per_core=.24)}, boundary='work')
        self.assertEqual(sum(r['state'] == 'running' for r in rows), 2)  # both idle server workers got one
        self.assertEqual(sum(r['state'] == 'queued' for r in rows), 2)
        self.assertTrue(any('launch: #2036 last test' in f for f in found), found)

    def test_a_machine_at_its_core_count_is_held_and_no_open_work_means_no_finding(self):
        rows, _ = wq.refill([], [('#2036', 'b')], 0)
        found, rows, _ = wq.findings(rows, {'box/t1': {'machine': 'box', 'idle_since': 0}}, ts=30 * 60,
                                     machines=MACHINES, apply=True, loads={'box': dict(LOAD, load_per_core=5, swap_io_mib_s=15)}, boundary='work')
        self.assertTrue(found[0].startswith('HELD:'), found)
        self.assertEqual(rows[0]['state'], 'queued')
        found, _, _ = wq.findings([], {}, ts=0, machines=MACHINES,
                                  work=wq.open_work('.', prs=[self.PRS[3]], obligation_rows=[self.SIMON_OB]))
        self.assertEqual(found, [])  # a green ready PR and a Simon-owned item are not agent work

    def test_a_machine_running_no_agent_beside_queued_work_is_a_finding_unless_quota_holds(self):
        rows = [row('fix the pay page'), row('mac walk', where='mac')]
        found, _, _ = wq.findings(list(rows), {}, ts=0, machines=MACHINES, active={'mac': 1, 'box': 0})
        self.assertTrue(any(f.startswith('IDLE MACHINE: box') and 'fix the pay page' in f for f in found), found)
        self.assertFalse(any('IDLE MACHINE: mac' in f for f in found), found)
        found, _, _ = wq.findings(list(rows), {}, ts=0, machines=MACHINES, active={'mac': 1, 'box': 0}, hold=True)
        self.assertFalse(any('IDLE MACHINE' in f for f in found), 'the quota rules are the one reason to sit idle')
        found, rows2, _ = wq.findings([dict(r) for r in rows], {}, ts=0, machines=MACHINES,
                                      active={'mac': 0, 'box': 0}, apply=True)
        self.assertEqual(sum('handed out' in f for f in found), 2, found)
        self.assertTrue(all(r['state'] == 'running' for r in rows2))

    def test_a_done_worker_whose_pr_still_has_work_is_stalled_and_nudged_once(self):
        prs = [{'number': 2116, 'mergeStateStatus': 'DIRTY', 'statusCheckRollup': [{'name':'unit','conclusion':'FAILURE'}], 'isDraft': False},
               {'number': 2200, 'mergeStateStatus': 'CLEAN', 'statusCheckRollup': [], 'isDraft': False}]
        terms = [{'address': 'vps/t6n', 'name': 'codex-2116', 'status': 'done', 'agent': 'codex'},
                 {'address': 'vps/t6p', 'name': 'codex-2200', 'status': 'done', 'agent': 'codex'},
                 {'address': 'vps/t6q', 'name': 'codex-2116-b', 'status': 'working', 'agent': 'codex'}]
        found = wq.stalled(terms, prs, ts=0)
        self.assertEqual(len(found), 1, found)
        self.assertIn('STALLED: vps/t6n (codex-2116) is done while PR #2116 has open work: failing check unit', found[0])
        self.assertEqual(wq.stalled(terms, prs, ts=0, hold=True), [], 'the quota rules may hold a worker')
        with patch('worker_liveness.dispatch', return_value={'delivered': True}) as send:
            first = wq.stalled(terms, prs, ts=100, apply=True, rows=[], boundary='work')
            again = wq.stalled(terms, prs, ts=200, apply=True, rows=[], boundary='work')
        calls = send.call_args_list
        self.assertIn('source placement requirements unverified', first[0])
        self.assertIn('source placement requirements unverified', again[0])
        send.assert_not_called()

    def test_cli_check_fails_on_tonights_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(Path(tmp) / 'machines.json'), CLAUDE_PROJECT_DIR=tmp,
                       AGENT_OBLIGATION_EVENTS=str(Path(tmp) / 'ev.jsonl'), WORK_QUEUE_PRS=json.dumps(self.PRS),
                       OBLIGATIONS_PR_STATES='{}', OBLIGATIONS_LIVE='')
            (Path(tmp) / 'machines.json').write_text(json.dumps({'machines': [MAC, BOX]}))
            (Path(tmp) / 'parked.json').write_text('[]')
            out = subprocess.run([sys.executable, str(SOURCE), 'check', '--root', tmp], capture_output=True,
                                 text=True, env=env)
            self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
            self.assertIn('QUEUE EMPTY WITH OPEN WORK', out.stdout)


class PromptHookBudget(unittest.TestCase):
    """The UserPromptSubmit hook runs under a 10 s timeout; a slow gh (a server PAT that cannot read check statuses
    failed every `gh pr list` after 7-11 s) must not block the prompt (2026-12-11, three prompts "Blocked by hook")."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        fake = self.tmp / 'fakebin'
        fake.mkdir()
        terms = {'terminals': [{'address': 'vps/t6n', 'name': 'codex-2116', 'status': 'done', 'agent': 'codex',
                                'state': 'live'}]}
        (fake / 'hc').write_text('#!/bin/sh\n[ "$1" = ls ] && printf %%s \'%s\'\necho "$@" >> "%s"\n'
                                 % (json.dumps(terms), self.tmp / 'hc-calls'))
        (fake / 'gh').write_text('#!/bin/sh\nexec sleep 30\n')
        for f in ('hc', 'gh'):
            (fake / f).chmod(0o755)
        (self.tmp / 'machines.json').write_text(json.dumps({'machines': [MAC, BOX]}))
        transcript = self.tmp / 't.jsonl'
        transcript.write_text('{"cmd": "python3 ~/.agents/bin/work_queue.py next"}\n')
        self.env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(self.tmp / 'machines.json'),
                        AGENT_OBLIGATION_EVENTS=str(self.tmp / 'ev.jsonl'), CLAUDE_PROJECT_DIR=str(self.tmp),
                        PATH=str(fake) + os.pathsep + os.environ['PATH'], AGENT_SUBSCRIPTIONS_FILE=str(self.tmp / 'none.json'))
        self.env.pop('WORK_QUEUE_PRS', None)
        self.payload = {'hook_event_name': 'UserPromptSubmit', 'session_id': 's', 'cwd': str(self.tmp),
                        'transcript_path': str(transcript), 'prompt': '<hc from="vps/t6g">status?</hc>'}

    def hook(self):
        import time
        start = time.monotonic()
        out = subprocess.run([sys.executable, str(SOURCE), 'hook'], input=json.dumps(self.payload),
                             capture_output=True, text=True, env=self.env, timeout=40)
        return out, time.monotonic() - start

    def test_unverified_origin_fails_open_under_hook_budget(self):
        out, took = self.hook()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertLess(took, 9.0, 'the hook passed its 10 s timeout with gh stubbed slow')
        log = (self.tmp / 'work-queue-hook.log').read_text()
        self.assertIn('no verified GitHub origin', log)
    def test_failure_cache_prevents_a_second_provider_attempt(self):
        with patch.dict(os.environ,self.env), patch('monitoring_only.origin_slug',return_value='fixture/project'), patch(
                'guarded_rollback.github',side_effect=subprocess.TimeoutExpired('fixture gh',2)) as provider:
            self.assertEqual(wq.open_prs(self.tmp,timeout=2),[])
            self.assertIn('timed out', (self.tmp/'work-queue-hook.log').read_text())
            self.assertEqual(wq.open_prs(self.tmp,timeout=2),[])
            provider.assert_called_once()
            self.assertFalse(wq.read_pr_cache(self.tmp,'fixture/project')['ok'])

    def test_a_short_hook_timeout_does_not_blind_a_caller_with_more_time(self):
        with patch.dict(os.environ,self.env), patch('monitoring_only.origin_slug',return_value='fixture/project'), patch(
                'guarded_rollback.github',side_effect=subprocess.TimeoutExpired('fixture gh',4)) as provider:
            wq.open_prs(self.tmp,timeout=4)
            wq.open_prs(self.tmp,timeout=20)
            self.assertEqual(provider.call_count, 2, 'the queue check reads again')
            wq.open_prs(self.tmp,timeout=20)
            wq.open_prs(self.tmp,timeout=4)
            self.assertEqual(provider.call_count, 2, 'its own failure still holds for the next 5 minutes')
            provider.side_effect = OSError('login refused')
            wq.open_prs(self.tmp,timeout=4,fresh=True)
            wq.open_prs(self.tmp,timeout=20)
            self.assertEqual(provider.call_count, 3, 'a refusal is no question of time')

    def test_existing_session_wake_runs_fresh_allocator_check_each_time(self):
        self.payload['prompt'] = 'SESSION WAKE [s]: reconcile workers'
        for _ in range(2):
            out, took = self.hook()
            self.assertLess(took, 5)
            self.assertIn('machine_allocator.py rebalance --event wake', out.stdout)

    def test_a_cached_pr_list_keeps_the_stalled_verdict_and_nudge(self):
        prs = [{'number': 2116, 'url':'https://github.com/fixture/project/pull/2116', 'mergeStateStatus': 'DIRTY', 'statusCheckRollup': [{'name':'unit','conclusion':'FAILURE'}], 'isDraft': False}]
        subprocess.run(['git','init','-q',str(self.tmp)],check=True)
        subprocess.run(['git','-C',str(self.tmp),'remote','add','origin','https://github.com/fixture/project.git'],check=True)
        os.environ['AGENT_MACHINE_REGISTRY'] = self.env['AGENT_MACHINE_REGISTRY']
        try:
            wq._pr_cache(self.tmp).write_text(json.dumps({'at': __import__('time').time(), 'ok': True, 'prs': prs,'repo':'fixture/project','viewer':'fixture-user'}))
        finally:
            os.environ['AGENT_MACHINE_REGISTRY'] = str(_T / 'machines.json')
        out, took = self.hook()
        self.assertLess(took, 9.0)
        self.assertNotIn('send vps/t6n', (self.tmp / 'hc-calls').read_text())
        self.assertIn('work_queue.py check --apply', out.stdout)

    def test_an_exhausted_budget_defers_the_nudge_without_marking_it_sent(self):
        prs = [{'number': 2116, 'mergeStateStatus': 'DIRTY', 'statusCheckRollup': [{'name':'unit','conclusion':'FAILURE'}], 'isDraft': False}]
        terms = [{'address': 'vps/t9z', 'name': 'codex-2116', 'status': 'done', 'agent': 'codex'}]
        import time
        found = wq.stalled(terms, prs, ts=10 ** 9, apply=True, deadline=time.monotonic())
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].endswith('nudge deferred (hook budget)'), found)
        with patch('worker_liveness.dispatch', return_value={'delivered': True}):
            later = wq.stalled(terms, prs, ts=10 ** 9 + 1, apply=True, rows=[], boundary='work')
        self.assertIn('source placement requirements unverified', later[0])


class FinishLineHolds(unittest.TestCase):
    def test_an_old_queued_merge_cannot_outlive_its_flag(self):
        import finish_line_ledger
        task=dict(row('merge-1042'),cwd='/fixture',source_id='key/pr/1042')
        with patch('monitoring_only.origin_slug',return_value='fixture/project'),patch.object(finish_line_ledger,'merge_status',return_value=dict(state='hold',reason='FLAG: open point')):
            self.assertIn('FLAG',wq.finish_line_launch_hold(task))
        with patch('monitoring_only.origin_slug',return_value='fixture/project'),patch.object(finish_line_ledger,'merge_status',return_value=dict(state='clear',reason='no FLAG')),patch.object(wq,'open_prs') as read:
            self.assertIsNone(wq.finish_line_launch_hold(task))
        read.assert_not_called()


    def test_current_flag_blocks_but_new_head_can_be_judged_without_merging(self):
        import finish_line_ledger
        pr=dict(number=42,state='OPEN',headRefOid='a'*40,isDraft=True,title='change')
        with patch('monitoring_only.origin_slug',return_value='fixture/project'),patch.object(finish_line_ledger,'merge_status',return_value=dict(state='hold',reason='FLAG: open point')):
            holds=wq.finish_line_holds(Path('/fixture'),[pr],[])
        self.assertIsNone(wq.pr_assignment(pr,holds))
        with patch('monitoring_only.origin_slug',return_value='fixture/project'),patch.object(finish_line_ledger,'merge_status',return_value=dict(state='review',reason='new head unjudged')):
            holds=wq.finish_line_holds(Path('/fixture'),[pr],[])
        assignment=wq.pr_assignment(pr,holds)
        self.assertIn('Judge this current head',assignment[1])
        self.assertIn('Leave merge and close pending',assignment[1])
        with patch('monitoring_only.origin_slug',return_value='fixture/project'),patch.object(finish_line_ledger,'merge_status',return_value=dict(state='review',reason='new head unjudged')):
            holds=wq.finish_line_holds(Path('/fixture'),[pr],[dict(pr='42',kind='simon',on='hold all work')])
        self.assertIsNone(wq.pr_assignment(pr,holds))

    def test_a_flag_holds_the_merge_order_and_no_other_ask_about_it(self):
        prs=[dict(number=42,finishLineSafety=dict(state='hold')),dict(number=43,finishLineSafety=dict(state='clear'))]
        items=[dict(id='m',pr='42',merge_order=True,status='open'),dict(id='fix',pr='42',status='open'),dict(id='n',pr='43',merge_order=True,status='open')]
        self.assertEqual([o['status'] for o in wq.flag_waits(items,prs)],['blocked','open','open'])

    def test_a_flagged_pull_request_taken_out_of_the_queue_is_never_put_back(self):
        import finish_line_ledger
        pr=dict(github_fake.row(mergeStateStatus='DIRTY',**github_fake.ARMED),
                mergeQueueEvents=[dict(__typename='RemovedFromMergeQueueEvent',createdAt='2026-12-23T01:10:00Z',reason='failed_checks',actor={'__typename':'Bot'})])
        self.assertIsNotNone(wq.pr_assignment(pr,{}))
        with patch('monitoring_only.origin_slug',return_value='fixture/project'),patch.object(finish_line_ledger,'merge_status',return_value=dict(state='hold',reason='FLAG: open point')):
            self.assertIsNone(wq.pr_assignment(pr,wq.finish_line_holds(Path('/fixture'),[pr],[])))


class MergeQueueWaits(unittest.TestCase):
    def test_removal_and_dirty_restart_repair_but_a_human_hold_wins(self):
        pr = dict(github_fake.row(**github_fake.ARMED),
                  mergeQueueEvents=[{'__typename':'AddedToMergeQueueEvent','createdAt':'2026-12-23T01:00:00Z'},
                                    {'__typename':'RemovedFromMergeQueueEvent','createdAt':'2026-12-23T01:10:00Z','reason':'merge_conflict','actor':{'__typename':'Bot'}}])
        found = wq.pr_assignment(pr, {})
        self.assertIsNotNone(found)
        self.assertIn('removed from merge queue', found[2])
        self.assertIsNone(wq.pr_assignment(pr, {'42':'hold'}))

    def test_what_stops_a_merge_at_github_is_offered_once_and_a_healthy_one_never(self):
        order = dict(id='o1', source='decision', owner='t1', pr='42', since=1, merge_order=True, item='merge #42', next='carry out #42', status='overdue', kind='self')
        failed_run = dict(mergeGroupRuns=[dict(id=7, workflow_id=1, status='completed', conclusion='failure', created_at='2026-12-23T02:00:00Z')])
        armed, queued = github_fake.ARMED, github_fake.QUEUED
        for facts, more, why in ((armed, {}, None), (queued, {}, None), (dict(armed, mergeStateStatus='DIRTY'), {}, 'conflict'), (dict(queued, mergeStateStatus='DIRTY'), {}, 'conflict'),
                                 (dict(armed, conclusion='FAILURE'), {}, 'failing check test'), (queued, failed_run, 'merge_group failed (7)'), (dict(mergeStateStatus='DIRTY'), {}, None)):
            pr = dict(github_fake.row(**facts), **more)
            with self.subTest(facts=facts, more=bool(more)):
                offered = wq.open_work('.', prs=[pr], obligation_rows=[])
                self.assertEqual([label for label, _ in offered], ['#42 change'] if why else [])
                self.assertIn(why or '', offered[0][1] if offered else '')
                with_order = [label for label, _ in wq.open_work('.', prs=[pr], obligation_rows=[order])]
                self.assertEqual(with_order, ['#42 change'] if why else [] if pr['landing'] else ['ob o1'], 'his order of it is no second piece of work')
                with patch.object(wq, 'holders', return_value={}), patch.object(wq, 'young', return_value=False), patch.object(wq, 'known_prs', return_value={}):
                    row_of_it = dict(label='ob o1', state='queued', source_id='project/ob/o1', cwd='.', boundary='work')
                    eligible, _ = wq.discover_event_work([row_of_it], '.', 'project', 'work', [pr], [order], [], 102)
                self.assertEqual([r['label'] for r in eligible], with_order)
                self.assertEqual(row_of_it.get('discovery_hold') == wq.GITHUB_HOLD, bool(pr['landing']))

    def test_real_removal_reasons_repair_only_known_automation_failures(self):
        for reason, actor, repair in [('merged','Bot',False),('failed_checks','Bot',True),
                                      ('merge_conflict','Bot',True),('manual','User',False),
                                      ('QUEUE_CLEARED','User',False),('unknown_new_reason','Bot',False),
                                      ('failed_checks','User',False),('failed_checks',None,False),
                                      (None,'Bot',False)]:
            event=dict(__typename='RemovedFromMergeQueueEvent',createdAt='2026-12-23T01:10:00Z',reason=reason,
                       actor={'__typename':actor} if actor else None)
            if reason is None: event.pop('reason')
            if actor is None: event.pop('actor')
            pr=dict(github_fake.row(**github_fake.ARMED),mergeQueueEvents=[event])
            self.assertEqual(wq.pr_assignment(pr,{}) is not None,repair,(reason,actor))
            if not repair:
                self.assertTrue(wq.merge_wait_notice(pr),(reason,actor))

    def test_the_newest_added_removed_pair_wins_over_an_older_failure(self):
        events=[dict(__typename='AddedToMergeQueueEvent',createdAt='2026-12-23T01:00:00Z'),
                dict(__typename='RemovedFromMergeQueueEvent',createdAt='2026-12-23T01:10:00Z',reason='failed_checks',actor={'__typename':'Bot'}),
                dict(__typename='AddedToMergeQueueEvent',createdAt='2026-12-23T02:00:00Z'),
                dict(__typename='RemovedFromMergeQueueEvent',createdAt='2026-12-23T02:10:00Z',reason='merged',actor={'__typename':'Bot'})]
        pr=dict(number=42,state='OPEN',isDraft=False,mergeQueueEvents=events)
        self.assertIsNone(wq.pr_assignment(pr,{}))
        self.assertIn('merged',wq.merge_wait_notice(pr))

    def test_manual_removal_leaves_head_check_repair_available(self):
        pr=dict(number=42,state='OPEN',isDraft=False,headRefOid='a'*40,
                mergeQueueEvents=[dict(__typename='RemovedFromMergeQueueEvent',createdAt='2026-12-23T01:00:00Z',reason='manual',actor={'__typename':'User'})])
        with patch.object(wq,'pr_repair',return_value='head check failed: fix it'):
            assignment=wq.pr_assignment(pr,{})
            self.assertIn('head check failed',assignment[2])
            self.assertIn('Leave merge and close pending',assignment[1])
        self.assertIsNone(wq.merge_wait_repair(pr))

    def test_merge_group_read_skips_under_one_second_and_passes_remaining_budget(self):
        from unittest.mock import Mock
        route=Mock()
        route.graphql.return_value={'data':{'repository':{'p42':{'timelineItems':{'nodes':[]}}}}}
        route.return_value={'workflow_runs':[]}
        prs=[github_fake.row(**github_fake.QUEUED)]
        with patch.object(wq.time,'monotonic',return_value=10),patch.object(wq,'log_line') as log:
            wq.observe_merge_waits(route,prs,'fixture/project',10.5)
        route.assert_not_called();self.assertTrue(log.called)
        with patch.object(wq.time,'monotonic',return_value=10):
            wq.observe_merge_waits(route,prs,'fixture/project',13)
        self.assertEqual(route.call_args.kwargs['timeout'],3)

    def test_reentry_and_new_running_attempt_retire_old_failures(self):
        pr = dict(github_fake.row(**github_fake.QUEUED),
                  mergeQueueEvents=[{'__typename':'RemovedFromMergeQueueEvent','createdAt':'2026-12-23T01:10:00Z'}],
                  mergeGroupRuns=[dict(id=2,event='merge_group',head_branch='gh-readonly-queue/main/pr-42-a',
                                       status='in_progress',conclusion=None,workflow_id=1,created_at='2026-12-23T02:00:00Z')])
        self.assertIsNone(wq.pr_work(pr))
        failed = dict(pr, mergeGroupRuns=[dict(pr['mergeGroupRuns'][0], status='completed',conclusion='failure')])
        self.assertIn('merge_group', wq.pr_work(failed))
        self.assertNotIn('head checks', wq.pr_work(failed))

    def test_merge_wait_read_uses_timeline_and_the_matching_group_run(self):
        import time
        class Route:
            def __init__(self): self.reads=[]
            def graphql(self, query, **kw):
                self.reads.append(query)
                return {'data': {'repository': {'p42': {'timelineItems': {'nodes': [
                    {'__typename':'AddedToMergeQueueEvent','createdAt':'2026-12-23T01:00:00Z'}]}}}}}
            def __call__(self, args, **kwargs):
                self.reads.append(args)
                return {'workflow_runs': [dict(id=n,event='merge_group',head_branch=f'gh-readonly-queue/main/pr-{pr}-a',
                    status='completed',conclusion='failure',workflow_id=1,created_at='2026-12-23T02:00:00Z')
                    for n,pr in ((1,42),(2,43))]}
        route=Route();prs=[github_fake.row(**github_fake.QUEUED)]
        wq.observe_merge_waits(route, prs, 'fixture/project', time.monotonic()+10)
        self.assertEqual([r['id'] for r in prs[0]['mergeGroupRuns']], [1])
        self.assertIn('REMOVED_FROM_MERGE_QUEUE_EVENT', route.reads[0])
        self.assertIn('actor{__typename}',route.reads[0])
        self.assertIn('event=merge_group', route.reads[1][1])


class BaseMergesOnceAtMergePrep(unittest.TestCase):
    """2026-12-13: one PR branch carried 22 'Merge main' commits (12 in two days) because BEHIND and DIRTY drafts
    were queued as 'merge origin/main' work. The base merges in once, at merge prep."""

    def test_behind_is_never_work(self):
        self.assertIsNone(wq.pr_work({'mergeStateStatus': 'BEHIND', 'isDraft': False, 'statusCheckRollup': []}))

    def test_a_draft_conflict_waits_for_merge_prep(self):
        why = wq.pr_work({'mergeStateStatus': 'DIRTY', 'isDraft': True})
        self.assertNotIn('merge origin/main', why)

    def test_a_ready_conflict_creates_no_queue_item_or_stalled_nudge(self):
        pr=dict(number=2116, mergeStateStatus='DIRTY', isDraft=False)
        terms=[dict(address='box/t1',name='worker-2116',status='done')]
        self.assertEqual(wq.open_work('.',prs=[pr],obligation_rows=[]),[])
        self.assertEqual(wq.stalled(terms,[pr],100,apply=True),[])

    def test_legacy_generated_drift_head_never_starves_real_work(self):
        obsolete=dict(row('old'),refilled=True,at=0,brief='Continue PR #42: merge conflicts (DIRTY): merge origin/main, resolve, rerun its gates')
        valid=dict(row('repair unit failure'),at=1)
        with patch.object(wq,'provider_hold',return_value=False):
            picked,_,_=wq.select([obsolete,valid],MACHINES,{'mac':LOAD,'box':LOAD},100)
        self.assertEqual(picked['label'],valid['label'])
        self.assertTrue(wq.needs_refill([obsolete]))
        self.assertFalse(wq.queue_reminder([obsolete]))
        wq.refill([obsolete],[('old','Repair the failed unit test')],100)
        self.assertFalse(wq.obsolete_refresh(obsolete))

    def test_generated_selector_dispatch_waits_for_discovery_and_preserves_explicit_work(self):
        repo='fixture/project'
        link='https://github.com/'+repo+'/pull/42'
        check=dict(name='Select work',conclusion='FAILURE',detailsUrl='https://github.com/'+repo+'/actions/runs/1/job/2')
        pr=dict(number=42,title='fix',url=link,headRefOid='a'*40,statusCheckRollup=[check])
        generated=dict(row('#42 fix'),refilled=True,cwd='/fixture',brief='Continue PR '+link+' (fix) in its isolated checkout. failing check Select work: fix it and push.')
        explicit=dict(generated,label='manual assignment',refilled=False)
        placed=lambda rows:wq.take_next(rows,{},'box',machines=MACHINES,loads={'mac':dict(LOAD),'box':dict(LOAD)},hold=False,reserve=False)[0]
        cache=dict(ok=True,at=__import__('time').time(),prs=[dict(pr,baseFailureChecks=[check['detailsUrl']])])
        with patch('monitoring_only.origin_slug',return_value=repo),patch.object(wq,'read_pr_cache',return_value=cache),patch.object(wq,'provider_hold',return_value=False):
            self.assertIsNone(placed([generated]))
            self.assertIsNotNone(placed([explicit]))
            wq.refill([generated],[wq.pr_assignment(pr,{})[:2]],100,'work')
            self.assertIn('Do not merge main',generated['brief'])
            self.assertIsNone(placed([generated]))
            cache['prs']=[pr]
            self.assertIsNotNone(placed([generated]))
            title_pr = dict(pr, statusCheckRollup=[dict(name='title', conclusion='FAILURE')])
            old_title = dict(row('#42 fix'), refilled=True, cwd='/fixture', brief=wq.pr_assignment(title_pr, {})[1])
            cache['prs'] = [dict(title_pr, statusCheckRollup=[dict(name='title', conclusion='SUCCESS')])]
            self.assertIsNone(placed([old_title]))
            cache['prs'] = [title_pr]
            cache['ok'] = False
            self.assertIsNone(placed([old_title]))
            cache['ok'] = True
            self.assertIsNotNone(placed([old_title]))
        self.assertIn('fix it and push',wq.pr_repair(dict(pr,statusCheckRollup=[dict(name='unit',conclusion='FAILURE')])))

    def test_direct_refill_replaces_superseded_failure_with_current_failure(self):
        repo = 'fixture/project'
        pr = dict(number=42, title='feature', url='https://github.com/fixture/project/pull/42')
        def offer(name):
            fact = dict(pr, statusCheckRollup=[dict(name=name, conclusion='FAILURE')])
            return fact, wq.pr_assignment(fact, {})[:2]
        _, (label, old) = offer('title')
        current, replacement = offer('unit')
        original = 'Preserve the requested scope.'
        parked = dict(row(label), refilled=True, cwd='/fixture', brief=wq.with_source_brief(old, original))
        cache = dict(ok=True, at=__import__('time').time(), prs=[current])
        with patch('monitoring_only.origin_slug', return_value=repo), patch.object(wq, 'read_pr_cache', return_value=cache):
            _, rows, _ = wq.findings([parked], {}, ts=100, machines={}, apply=True, work=[replacement])
        self.assertEqual([r['brief'] for r in rows], [wq.with_source_brief(replacement[1], original)])

    def test_queue_diagnostic_passes_verified_repo_profile_and_deadline(self):
        from types import SimpleNamespace
        repo='fixture/project'
        pr=dict(number=42,url='https://github.com/'+repo+'/pull/42')
        from unittest.mock import Mock
        scope=Mock(login='verified-user')
        scope.authored_prs.return_value=[pr]
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ), patch('monitoring_only.origin_slug',return_value=repo), patch(
                'guarded_rollback.github',return_value=scope) as session, patch.object(wq,'_pr_cache',return_value=Path(temp)/'cache'), patch(
                'pr_status.observe_base_failures') as diagnosis:
            os.environ.pop('WORK_QUEUE_PRS',None)
            self.assertEqual(wq.open_prs(temp,fresh=True),[pr])
            scope.authored_prs.assert_called_once_with(repo)
            self.assertIs(diagnosis.call_args.args[0],scope)
            self.assertEqual(diagnosis.call_args.kwargs,dict(repo=repo))
            self.assertEqual(session.call_args.args,(temp,'github.read'))
            scope.authored_prs.return_value=[dict(pr,url='https://github.com/other/repo/pull/42')]
            self.assertIsNone(wq.open_prs(temp,fresh=True))
            self.assertEqual(diagnosis.call_count,1)
            self.assertEqual(wq.open_prs(temp), [])
            self.assertEqual(scope.authored_prs.call_count, 2)

    def test_selector_only_drift_waits_for_merge_other_failures_remain_actionable(self):
        check=dict(name='Select work',conclusion='FAILURE',detailsUrl='u')
        pr=dict(number=2116,isDraft=False,statusCheckRollup=[check])
        self.assertIn('Do not merge main',wq.pr_work(pr))
        pr['baseFailureChecks']=['u']
        self.assertIsNone(wq.pr_work(pr))
        pr['statusCheckRollup'].append(dict(name='auth',conclusion='FAILURE'))
        self.assertIn('failing check auth',wq.pr_work(pr))
        import record_sync
        for name in ('secrets','api key'):
            said=wq.pr_work({**pr,'statusCheckRollup':[{**c,'name':name} if c.get('name')=='auth' else c for c in pr['statusCheckRollup']]})
            self.assertIn(name+' check: fix it and push',said)
            self.assertFalse(record_sync.private(json.dumps({'brief':said})),'the name of a check is no password, and its row reaches every machine')


class StalledOwnership(unittest.TestCase):
    """A capture helper waits on the source head; it does not own the failing source check."""
    PRS = [{'number': 2128, 'statusCheckRollup': [{'name': 'audit', 'conclusion': 'FAILURE'}]},
           {'number': 2400, 'statusCheckRollup': [{'name':'unit','conclusion':'FAILURE'}], 'isDraft': False}]

    def term(self, address='mac/t7', role='capture', state='waiting', pr='2128', wait='final source head'):
        return {'address': address, 'name': 'worker-2128', 'status': 'done',
                'labels': {'queue.pr': pr, 'queue.role': role, 'queue.state': state, 'queue.on': wait}}

    def test_stalled_uses_latest_attempt_on_current_head(self):
        head = 'a' * 40
        old = dict(workflowName='title', name='PR title issue ID', status='COMPLETED',
                   startedAt='2026-12-17T01:00:00Z', completedAt='2026-12-17T04:00:00Z', conclusion='FAILURE')
        green = dict(old, startedAt='2026-12-17T02:00:00Z', completedAt='2026-12-17T03:00:00Z', conclusion='SUCCESS')
        term = self.term(role='source', state='active', wait='')
        status = dict(context='PR title issue ID', state='ERROR', createdAt=old['startedAt'])
        cases = [
            ([green, old], False), ([dict(green, conclusion='FAILURE'), dict(old, conclusion='SUCCESS')], True),
            ([dict(green, status='IN_PROGRESS', conclusion='FAILURE'), old], False),
            ([green, dict(old, workflowName='release')], True), ([green, status], True),
            ([dict(green, event='push'), dict(old, event='pull_request')], True),
            ([dict(status, state='SUCCESS', createdAt=green['startedAt']), status], False),
            ([dict(old, headSha='b' * 40)], False), ([old, dict(green, head_sha='b' * 40)], True),
        ]
        queued = dict(old, status='QUEUED', startedAt='0001-01-01T00:00:00Z', completedAt=None, conclusion='')
        cases.extend([([queued, old], False), ([old, queued], False)])
        cases.append(([dict(old, checkSuite={'app': {'id': 'red-app'}}),
                       dict(green, checkSuite={'app': {'id': 'green-app'}})], True))
        for checks, stalls in cases:
            with self.subTest(checks=checks):
                pr = dict(number=2128, headRefOid=head, statusCheckRollup=checks)
                findings = wq.stalled([term], [pr], 100)
                self.assertEqual(bool(findings), stalls, findings)
                self.assertEqual(bool(wq.pr_assignment(pr, {})), stalls)

    def test_tied_pending_attempt_prevents_stale_repair(self):
        head = 'a' * 40
        source = self.term(role='source', state='active', wait='')
        failed = dict(name='required-test', status='COMPLETED', conclusion='FAILURE', startedAt='2026-12-17T01:00:00Z')
        running = dict(failed, status='IN_PROGRESS', conclusion=None)
        for pair in ([running, failed], [failed, running]):
            pr = dict(number=2128, headRefOid=head, checkRollupHead=head, checkRollupState='PENDING', statusCheckRollup=pair)
            self.assertEqual(wq.stalled([source], [pr], 100), [])
            self.assertIsNone(wq.pr_assignment(pr, {}))

    def test_queue_window_observes_github_state_and_isolates_broken_metadata(self):
        head = 'a' * 40
        old = dict(id='old', name='private title', status='COMPLETED', conclusion='FAILURE',
                   startedAt='2026-12-17T01:00:00Z')
        new = dict(old, id='new', startedAt='2026-12-17T02:00:00Z', conclusion='SUCCESS')
        pr = dict(number=42, headRefOid=head, checkRollupHead=head, checkRollupState='SUCCESS',
                  statusCheckRollup=[new, old])
        observed = wq.check_window([pr])
        self.assertEqual(observed['mismatches'], 0)
        self.assertEqual(observed['heads'][0]['selected'], [dict(id='new', at=new['startedAt'])])
        self.assertNotIn('private title', json.dumps(observed))
        self.assertEqual(wq.check_window([dict(pr, statusCheckRollup=[old])])['mismatches'], 1)
        for unknown in (dict(pr, checkRollupHead='b'*40), dict(pr, checkRollupState='PENDING'),
                        dict(pr, statusCheckRollup=[]), dict(number=42, statusCheckRollup=[old]),
                        dict(pr, statusCheckRollup=[dict(new, startedAt='0001-01-01T00:00:00Z')]),
                        dict(pr, statusCheckRollup=[dict(new, startedAt='bad-time')])):
            self.assertIsNone(wq.check_window([unknown]))
            self.assertNotIn('mismatches', wq.check_window([pr, unknown]))
        import argparse
        args = argparse.Namespace(event_id='event', session='s', json=True)
        result = {'launched': True}
        with patch.object(wq, 'reconcile_event', return_value=result) as dispatch, patch.object(
                wq, 'check_window', side_effect=ValueError('invalid metadata')), patch.object(wq.alloc, 'log_rows') as log:
            self.assertEqual(wq.cmd_reconcile(args), 0)
            dispatch.assert_called_once()
            self.assertEqual(len(log.call_args.args[0]), 1)
            self.assertTrue(log.call_args.args[0][0]['launched'])

    def test_queue_journal_writes_an_unchanged_list_once(self):
        """Dec 2026: 16,110 head rows held 178 different check lists a day, 48 MB of a 249 MB log."""
        import argparse
        from contextlib import redirect_stdout
        head = 'a' * 40
        pr = dict(number=42, headRefOid=head, checkRollupHead=head, checkRollupState='SUCCESS', statusCheckRollup=[
            dict(id='one', status='COMPLETED', conclusion='SUCCESS', startedAt='2026-12-17T01:00:00Z')])
        log = wq.alloc.registry_path().parent / 'journal.jsonl'
        why = 'held: ' + 'no room; ' * 50
        def event(checks=None, at='2026-12-17T03:00:00Z'):
            def reconcile(args):
                args.check_snapshot[:] = [dict(pr, statusCheckRollup=checks or pr['statusCheckRollup'])]
                return {'held': why}
            before = len(log.read_text().splitlines()) if log.exists() else 0
            with patch.dict(os.environ, {'AGENT_ORCHESTRATOR_LOG': str(log)}), patch.object(
                    wq, 'reconcile_event', side_effect=reconcile), patch.object(wq.alloc, 'now', return_value=at), \
                    redirect_stdout(io.StringIO()) as output:
                wq.cmd_reconcile(argparse.Namespace(event_id='e', session='s', json=True, drain_capacity=False))
            self.assertEqual(json.loads(output.getvalue())['held'], why)
            return {r['t']: r for r in map(json.loads, log.read_text().splitlines()[before:])}
        full = [dict(id='one', at='2026-12-17T01:00:00Z')]
        self.assertEqual(event()['queue-check-head']['selected'], full)
        again = event()
        self.assertNotIn('queue-check-head', again, 'a head that reads as before is not written again')
        self.assertEqual(again['queue-check-window']['mismatches'], 0, 'and its pass still records the comparison')
        two = [*pr['statusCheckRollup'], dict(id='two', name='b', status='COMPLETED', conclusion='FAILURE',
                                             startedAt='2026-12-17T02:00:00Z')]
        changed = event(two)['queue-check-head']
        self.assertEqual((len(changed['selected']), changed['failed']), (2, ['two']), 'a changed reading is written out')
        self.assertEqual(event(at='2026-12-18T00:00:00Z')['queue-check-head']['selected'], full, 'and each head once a day')
        Path(str(log) + '.heads.json').write_text('broken')
        self.assertEqual(event()['queue-check-head']['selected'], full, 'an unreadable memory writes it out again')

    def test_queue_journal_keeps_one_copy_of_a_shared_reason(self):
        import argparse
        from contextlib import redirect_stdout
        why = 'held: ' + 'no room; ' * 50
        fleet = {'mac': {'state': 'ready', 'audit': {'hardware': {'cores': 4, 'ram_gib': 16}}}}
        with patch.object(wq, 'machines_by_name', return_value=fleet), patch.object(wq.alloc, 'slots', return_value=2), \
                patch.object(wq.alloc, 'recover_sleep_references'), patch.object(wq.alloc, 'read_registry', return_value={}), \
                patch.object(wq.alloc, 'read_quiet', return_value=None), patch.object(
                wq, 'reconcile_event', side_effect=[{'launched': True, 'held': 'other'}, {'held': why}]), patch.object(
                wq.alloc, 'log_rows') as log, redirect_stdout(io.StringIO()) as output:
            wq.cmd_reconcile(argparse.Namespace(event_id='e', session='s', json=True, drain_capacity=True))
        self.assertEqual([p.get('held') for p in json.loads(output.getvalue())['passes']], ['other', why])
        written = log.call_args.args[0][0]
        self.assertEqual((written['held'], [p.get('held') for p in written['passes']]), (why, ['other', None]))

    def test_native_list_without_labels_loads_binding_before_escalation(self):
        helper = {'address': 'mac/t7', 'name': 'worker-2128', 'status': 'done', 'agent': 'codex'}
        source = {'address': 'box/t2', 'name': 'no-pr-in-name', 'status': 'idle', 'agent': 'codex'}
        busy = {'address': 'box/t4', 'name': 'worker-2128', 'status': 'working', 'agent': 'codex'}
        def native(cmd, **kwargs):
            if cmd[1] == 'ls':
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'terminals': [helper, source, busy]}))
            self.assertEqual(cmd[:2], ['hc', 'get'])
            self.assertLessEqual(kwargs['timeout'], 5)
            labels = self.term(role='verifier' if cmd[2] == 'mac/t7' else 'source', state='active', wait='')['labels']
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'labels': labels, 'argv': ['private']}))
        with patch.object(wq.subprocess, 'run', side_effect=native) as native_call:
            terms = wq.agent_terminals()
        self.assertEqual(native_call.call_count, 3)  # list, idle source, done verifier; never busy worker
        self.assertTrue(all('argv' not in t for t in terms))
        found = wq.stalled(terms, self.PRS, 100)
        self.assertEqual(len(found), 1, found)
        self.assertIn('box/t2', found[0])

    def test_slow_native_reads_share_one_budget_and_queued_reads_fall_back(self):
        terminals = [{'address': 'box/t%s' % i, 'name': 'worker-2128', 'status': 'idle', 'agent': 'codex'}
                     for i in range(9)]
        clock = {'now': 0.0, 'lookups': 0}
        def native(cmd, **kwargs):
            if cmd[1] == 'ls':
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'terminals': terminals}))
            clock['lookups'] += 1
            self.assertLessEqual(kwargs['timeout'], 2)
            clock['now'] += kwargs['timeout']  # this read consumed the available budget
            raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
        with patch.object(wq, 'LABEL_READ_BUDGET_S', 2, create=True), \
                patch.object(wq.time, 'monotonic', side_effect=lambda: clock['now']), \
                patch.object(wq.subprocess, 'run', side_effect=native):
            terms = wq.agent_terminals()
        self.assertLessEqual(clock['lookups'], 4, 'queued lookups must not start after the shared deadline')
        self.assertEqual(len(wq.stalled(terms, self.PRS, 100)), 9, 'all unknown sources retain fallback')

    def test_native_binding_read_failure_keeps_name_fallback(self):
        terminal = {'address': 'box/t2', 'name': 'worker-2128', 'status': 'idle', 'agent': 'codex'}
        def native(cmd, **kwargs):
            if cmd[1] == 'ls':
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'terminals': [terminal]}))
            raise subprocess.TimeoutExpired(cmd, 5)
        with patch.object(wq.subprocess, 'run', side_effect=native):
            found = wq.stalled(wq.agent_terminals(), self.PRS, 100)
        self.assertEqual(len(found), 1, found)

    def test_capture_helper_is_not_sent_a_source_fix_nudge(self):
        with patch.object(wq.subprocess, 'run') as send:
            self.assertEqual(wq.stalled([self.term()], self.PRS, 100, apply=True), [])
            send.assert_not_called()

    def test_source_is_still_nudged_beside_a_working_verifier(self):
        source = self.term('box/t2', 'source', 'active', wait='')
        helper = dict(self.term('mac/t7', 'verifier'), status='working')
        with patch('worker_liveness.dispatch', return_value={'delivered':True}) as send:
            rows = []
            found = wq.stalled([helper, source], self.PRS, 100, apply=True, rows=rows, boundary='work')
        self.assertEqual(len(found), 1, found)
        self.assertEqual(rows[0]['owner'], 'box/t2')
        send.assert_not_called()
        wq.workers_path().with_name('queue-nudges.json').unlink(missing_ok=True)

    def test_explicit_source_holds_and_supersession_are_not_stalls(self):
        for state in ('paused', 'superseded', 'waiting'):
            with self.subTest(state=state):
                self.assertEqual(wq.stalled([self.term(role='source', state=state)], self.PRS, 100), [])

    def test_wait_needs_an_event_and_unknown_role_keeps_escalation(self):
        for labels in ({'queue.pr': '2128', 'queue.role': 'source', 'queue.state': 'waiting'},
                       {'queue.pr': '2128', 'queue.role': 'unclassified'}):
            with self.subTest(labels=labels):
                self.assertEqual(len(wq.stalled([dict(self.term(), labels=labels)], self.PRS, 100)), 1)

    def test_explicit_pr_binding_overrides_stale_terminal_name(self):
        found = wq.stalled([self.term(role='source', state='active', pr='2400', wait='')], self.PRS, 100)
        self.assertEqual(len(found), 1)
        self.assertIn('PR #2400', found[0])

    def test_released_wait_and_unnamed_pause_resume_source_escalation(self):
        for state in ('active', 'paused'):
            with self.subTest(state=state):
                found = wq.stalled([self.term(role='source', state=state, wait='')], self.PRS, 100)
                self.assertEqual(len(found), 1, found)

    def test_each_helper_role_is_scoped_to_its_own_terminal(self):
        for role in ('capture', 'verifier', 'reviewer', 'helper'):
            with self.subTest(role=role):
                helper = self.term(role=role, state='active', wait='')
                source = self.term('box/t2', 'source', 'active', wait='')
                source['name'] = 'unrelated-name'
                found = wq.stalled([helper, source], self.PRS, 100)
                self.assertEqual(len(found), 1, found)
                self.assertIn('box/t2', found[0])

    def test_invalid_binding_keeps_unknown_owner_name_fallback(self):
        term = dict(self.term(), labels={'queue.pr': 'not-a-pr', 'queue.role': 'verifier'})
        self.assertEqual(len(wq.stalled([term], self.PRS, 100)), 1)

    def test_known_helper_does_not_hide_an_unknown_idle_source(self):
        unknown = {'address': 'box/t3', 'name': 'worker-2128', 'status': 'idle'}
        found = wq.stalled([self.term(), unknown], self.PRS, 100)
        self.assertEqual(len(found), 1, found)
        self.assertIn('box/t3', found[0])


class Reports(unittest.TestCase):
    def test_ready_and_blocked_wait_on_a_named_step_and_free_the_machine(self):
        rows = [dict(row('#2032 timing', state='running'), worker='box/t3', to='box'), row('next one', at=3)]
        lines, rows, _ = wq.apply_report(rows, {}, 'box/t3', 'ready', on="Simon's look: verdict link", ts=5,
                                         machines=MACHINES)
        self.assertEqual(lines[0], "waiting: #2032 timing on Simon: Simon's look: verdict link")
        self.assertIn('launch: next one', lines[1])
        self.assertEqual(wq.parse_report('box/t3', 'REPORT TO ORCHESTRATOR: #2032 READY verdict')[0], 'ready')
        self.assertEqual(wq.parse_report('box/t3', 'BLOCKED: needs Stripe test login')[0], 'blocked')
        self.assertEqual(wq.parse_report('box/t3', 'done, preserved: abc1234'), ('done', None))

    def test_ended_or_already_consumed_worker_report_emits_no_repeat_end_line(self):
        lines,rows,workers=wq.apply_report([],{},'box/t3','done',machines=MACHINES,worker_alive=False)
        self.assertEqual(lines,[])
        self.assertNotIn('box/t3',workers)
        lines,_,_=wq.apply_report([],{'box/t3':{'machine':'box','idle_since':1}},'box/t3','done',machines=MACHINES)
        self.assertEqual(lines,[])

    def test_cli_park_report_and_hook_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(Path(tmp) / 'machines.json'),
                       AGENT_OBLIGATION_EVENTS=str(Path(tmp) / 'ev.jsonl'), CLAUDE_PROJECT_DIR=tmp)
            inventory = Path(tmp) / 'hc'
            inventory.write_text("#!/bin/sh\necho '" + json.dumps({"terminals":[
                {"address":"box/t3","agent":"codex","state":"live"},
                {"address":"t1","agent":"codex","state":"live","status":"working"}]}) + "'\n")
            inventory.chmod(0o755)
            env['PATH'] = tmp + os.pathsep + env['PATH']
            (Path(tmp) / 'machines.json').write_text(json.dumps({'machines': [MAC, BOX]}))
            alloc = [sys.executable, str(HERE / 'machine_allocator.py')]
            run = lambda *a: subprocess.run([sys.executable, str(SOURCE)] + list(a), capture_output=True,  # noqa: E731
                                            text=True, env=env)
            for label, where in (('#1923 phone walk', 'mac'), ('#2036 last test', 'any')):
                subprocess.run(alloc + ['park', '--label', label, '--state', 'queued', '--where', where, '--boundary', 'work',
                                        '--brief', 'Simon: "finish %s"' % label], check=True, env=env,
                               capture_output=True)
            bad = run('report', '--worker', 'box/t3', '--status', 'blocked')
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn('needs --on', bad.stderr)
            payload = {'hook_event_name': 'UserPromptSubmit', 'session_id': 's', 'cwd': tmp,
                       'prompt': '<hc from="box/t3">done, preserved: 0fddb7db0</hc>'}
            out = subprocess.run([sys.executable, str(SOURCE), 'hook'], input=json.dumps(payload),
                                 capture_output=True, text=True, env=env)
            self.assertIn('work_queue.py next --machine box --worker box/t3', out.stdout)
            self.assertNotIn('launch:', out.stdout)
            next_result = run('next', '--machine', 'box', '--worker', 'box/t3')
            self.assertEqual(next_result.returncode, 0, next_result.stderr)
            parked = json.loads((Path(tmp) / 'parked.json').read_text())
            self.assertEqual({r['label']: r['state'] for r in parked},
                             {'#1923 phone walk': 'running', '#2036 last test': 'queued'})
            self.assertEqual(run('started', '--label', '#1923 phone walk', '--worker', 't8').returncode, 0)
            check = run('check')
            self.assertIn(check.returncode, (0, 1), check.stderr)
            self.assertIn('queue: 1 queued, 1 running', check.stdout)



class NoDuplicateLaunch(unittest.TestCase):
    """Replays 2026-12-21: team-testers-split was parked, launched by hand as asus/t64 (worker_launch.py --name
    team-testers-split) without claiming the row, then launched again from the row as t17d, so #2624 and #2625 built
    the same change; and #2561, whose merge claim sat unbound beside the hand relaunch merge-2561."""
    BRIEF = ('Simon (verbatim, 21 Dec), on "Should 20 live switches\' testers count as team traffic?": "keep real '
             'because some are staff but many are real". Do: classify each tester as staff or real, count staff only.')

    def setUp(self):
        import argparse
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'machines.json').write_text(json.dumps({'machines': list(MACHINES.values())}))
        env = patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(self.root / 'machines.json'),
                         AGENT_ORCHESTRATOR_LOG=str(self.root / 'events.jsonl'), WORK_QUEUE_NOW='1000')
        env.start()
        self.addCleanup(env.stop)
        receipts = patch.object(wq, 'launch_receipt_brief', side_effect=lambda a: self.receipts.get(a))
        receipts.start()
        self.addCleanup(receipts.stop)
        self.receipts = {}
        self.argparse = argparse
        self.parked = dict(row('team-testers-split', priority='high', at=500), brief=self.BRIEF, agent='claude',
                           cwd=str(self.root))

    @staticmethod
    def term(address, name, status='working', labels=None):
        return {'address': address, 'name': name, 'state': 'live', 'status': status, 'agent': 'claude-code',
                'labels': labels}

    def check(self, terms, items=()):
        """`work_queue.py check --apply` against this queue and live inventory; (output, launches started)."""
        args = self.argparse.Namespace(root=str(self.root), apply=True, json=False)
        started = []
        out = io.StringIO()
        with patch('obligations.collect', return_value=(list(items), None)), patch('obligations._ledger_text', return_value=''), \
                patch.object(wq, 'open_prs', return_value=[]), patch.object(wq, 'quota_hold', return_value=False), \
                patch('worker_launch.repo_boundary', return_value='work'), patch('worker_launch.identity', return_value={}), \
                patch.object(wq, 'agent_terminals', return_value=terms), \
                patch.object(wq, 'machine_activity', return_value={'mac': 0, 'box': 0}), \
                patch.object(wq.alloc, 'merge_order_prs', return_value=set()), \
                patch.object(wq, 'provider_hold', return_value=False), \
                patch('ask_watch.run_actions', side_effect=lambda launches, reclaims: started.extend(launches)), \
                patch('worker_launch.launch', side_effect=AssertionError('second launch')), patch('sys.stdout', out):
            wq.cmd_check(args)
        return out.getvalue(), started

    def test_each_project_hears_of_its_own_rows_and_one_product_of_those_nobody_can_place(self):
        """30 Dec 2026: the check of the config repo named five rows, all of a product, and both leads were told."""
        folders = [self.root / name for name in ('config', 'product')]
        for folder in folders:
            folder.mkdir()
        config, product = map(str, folders)
        held = dict(state='queued', at=990, discovery_hold=wq.RESULT_HOLD, boundary='work')
        wait = dict(state='waiting-human', at=990, boundary='work')
        rows = [dict(row('config main'), **held, cwd=config), dict(row('config tree'), **held, cwd=config + '/.claude/worktrees/x'),
                dict(row('product main'), **held, cwd=product), dict(row('from afar'), **held, cwd='/far/box/product'),
                dict(row('placeless'), **held), dict(row('personal one'), **dict(held, boundary='personal')),
                dict(row('unnamed wait'), **wait, cwd=product), dict(row('fits a machine', at=990), cwd=product, boundary='work')]

        def named(home):
            wq.write([dict(r) for r in rows])
            args = self.argparse.Namespace(root=home, apply=False, json=True)
            out, loads = io.StringIO(), {m: {'load_per_core': 0} for m in MACHINES}
            with patch('obligations.collect', return_value=([], None)), patch('obligations._ledger_text', return_value=''), \
                    patch('obligations.config_repo', side_effect=lambda r: str(r) == str(Path(config).resolve())), \
                    patch('obligations.named_roots', return_value={Path(product)}), patch.object(wq.alloc, 'agents_home', return_value=Path(config)), \
                    patch.object(wq, 'open_prs', return_value=[]), patch.object(wq, 'quota_hold', return_value=False), \
                    patch('worker_launch.repo_boundary', return_value='work'), patch('worker_launch.identity', return_value={}), \
                    patch.object(wq, 'agent_terminals', return_value=[]), patch.object(wq, 'fleet_loads', return_value=loads), \
                    patch.object(wq, 'machine_activity', return_value={'mac': 0, 'box': 0}), \
                    patch.object(wq.alloc, 'merge_order_prs', return_value=set()), \
                    patch.object(wq, 'provider_hold', return_value=False), patch('sys.stdout', out):
                wq.cmd_check(args)
            told = '\n'.join(json.loads(out.getvalue())['actionable'])
            return [r['label'] for r in rows if r['label'] in told]
        self.assertEqual(named(config), ['config main', 'config tree'])
        self.assertEqual(named(product), ['product main', 'from afar', 'placeless', 'unnamed wait', 'fits a machine'])

    def test_the_check_hands_out_no_second_watch_of_a_merged_pr(self):
        """The same rule at `check --apply`: it reads who is bound and never trusts a binding it could not read."""
        waits = {'queue.pr': '2723', 'queue.role': 'verifier', 'queue.state': 'waiting', 'queue.on': 'the next real sale'}
        for labels, state in ((waits, 'queued'), (None, 'queued'), ({'queue.pr': '2723'}, 'running')):
            wq.write([dict(row('ob product-missing-2723-abc', at=990), cwd=str(self.root))])
            output, _ = self.check([dict(self.term('t17', None, 'idle', labels))], [dict(
                id='product-missing-2723-abc', source='product', pr='2723', state='open', status='overdue', owner='orchestrator',
                kind='self', watch_due=True, since=990, item='Verify merged PR #2723 on production', next='Watch check')])
            self.assertEqual(wq.alloc.read_parked()[0]['state'], state, output)
        self.assertNotIn('discovery_hold', wq.alloc.read_parked()[0])

    def test_a_failed_pr_read_never_releases_a_held_pr_row_at_a_turn_boundary(self):
        held = dict(row('#2339 t', at=990), cwd=str(self.root), brief='Continue PR #2339', discovery_hold=wq.PR_UNREAD)
        cache = self.root / 'prs.json'
        for ok in (False, True):    # open_prs answers [] in both cases
            wq.write([dict(held)])
            cache.write_text(json.dumps({'repo': 'org/app', 'ok': ok, 'prs': []}))
            with patch.object(wq, '_pr_cache', return_value=cache), patch('monitoring_only.origin_slug', return_value='org/app'), \
                    patch.dict(os.environ):
                os.environ.pop('WORK_QUEUE_PRS', None)
                output, _ = self.check([])
            r = wq.alloc.read_parked()[0]
            self.assertEqual((r['state'] == 'queued' and r.get('discovery_hold') == wq.PR_UNREAD), not ok, output)

    def test_hand_launch_claims_the_parked_row_and_check_never_launches_a_second(self):
        wq.write([self.parked])
        token, label = wq.claim_for_hand_launch('team-testers-split', None, self.BRIEF, [])
        self.assertEqual(label, 'team-testers-split')
        held = wq.alloc.read_parked()[0]
        self.assertEqual((held['state'], held['worker']), ('running', None))
        wq.finish_hand_launch(token, 'asus/t64')
        hand = self.term('asus/t64', 'team-testers-split')
        output, started = self.check([hand])
        r = wq.alloc.read_parked()[0]
        self.assertEqual((r['state'], r['worker'], r['to']), ('running', 'asus/t64', 'asus'), output)
        self.assertNotIn('launch:', output)
        self.assertNotIn('handed out', output)
        self.assertEqual(started, [])

    def test_unclaimed_hand_launch_binds_the_queue_claim_instead_of_a_second_worker(self):
        # The incident's order: the row was claimed by the queue after the hand launch never claimed it.
        wq.write([dict(self.parked, state='running', decision_id='44150f30218a4a53', to='mac', started_at=900)])
        args = self.argparse.Namespace(claim='44150f30218a4a53', terms=[self.term('asus/t64', 'team-testers-split')])
        with patch('worker_launch.launch', side_effect=AssertionError('second launch')), patch('sys.stdout', io.StringIO()):
            self.assertEqual(wq.cmd_launch(args), 0)
        r = wq.alloc.read_parked()[0]
        self.assertEqual((r['worker'], r['bound_by']), ('asus/t64', 'name team-testers-split'))
        events = [json.loads(line) for line in (self.root / 'events.jsonl').read_text().splitlines()]
        self.assertTrue(any(e.get('t') == 'queue-started' and e.get('worker') == 'asus/t64' for e in events))

    def test_a_brief_from_before_the_worker_page_keeps_its_key(self):
        import agent_setup
        old = agent_setup.worker_page().split('## File operations\n', 1)[1].lstrip().split('\n\n', 1)[0]
        key = wq.brief_key(self.BRIEF)
        self.assertTrue(key)
        self.assertEqual(wq.brief_key(old + '\n\n' + self.BRIEF), key)

    def test_check_binds_a_queued_row_to_a_live_terminal_by_name_label_or_brief(self):
        cases = [(self.term('asus/t64', 'team-testers-split'), 'name team-testers-split'),
                 (self.term('asus/t70', 'testers', labels={'queue.label': 'team-testers-split'}), 'label'),
                 (self.term('asus/t71', 'staff-vs-real'), 'brief text')]
        self.receipts['asus/t71'] = 'Provider: claude\nWorker file operations ...\n\n' + self.BRIEF
        for terminal, why in cases:
            wq.write([dict(self.parked)])
            output, started = self.check([terminal])
            r = wq.alloc.read_parked()[0]
            self.assertEqual(r['worker'], terminal['address'], output)
            self.assertIn(why, r['bound_by'])
            self.assertIn('BOUND: "team-testers-split"', output)
            self.assertEqual(started, [])

    def test_brief_file_named_for_the_row_binds(self):
        brief = self.root / 'team-testers-split.md'
        brief.write_text(self.BRIEF)
        self.receipts['asus/t72'] = 'Read and do the brief in %s' % brief
        wq.write([dict(self.parked)])
        self.check([self.term('asus/t72', 'testers-fix')])
        self.assertEqual(wq.alloc.read_parked()[0]['bound_by'], 'brief file team-testers-split')

    def test_2561_unbound_merge_claim_binds_to_the_hand_relaunch(self):
        claim = dict(row('merge-2561', priority='high'), state='running', decision_id='056f1abe0000', to='mac',
                     started_at=100, merge_lane=True)
        wq.write([claim])
        output, started = self.check([self.term('t139', 'merge-2561')])
        r = wq.alloc.read_parked()[0]
        self.assertEqual(r['worker'], 't139', output)
        self.assertNotIn('NOT LAUNCHED', output)
        self.assertEqual(started, [])

    def refused(self, why, name, brief='x', terms=(), **kw):
        with self.assertRaisesRegex(ValueError, why):
            wq.claim_for_hand_launch(name, None, brief, list(terms), **kw)

    def starts(self, name, brief='x', terms=(), **kw):
        self.assertEqual(wq.claim_for_hand_launch(name, None, brief, list(terms), **kw), (None, None))

    def test_2630_a_claimed_row_waits_for_the_live_writer_of_its_pr(self):
        # 2026-12-22: finish-2630 was relaunched and seven seconds later the claimed row "#2630 ..." started a
        # second worker, which edited the first one's worktree.
        claim = dict(self.parked, label='#2630 [ABC-12] Demo copy', refilled=True, brief='Continue PR #2630',
                     state='running', decision_id='c559aedc7800', to='mac', started_at=900)
        cases = [(claim['label'], h, held) for h, held in (('finish-2630', True), ('plan-2630-pricing', False), ('verify-2630', False))]
        cases += [(label, 'finish-2630', True) for label in ('merge-2630', 'Merge #2630', 'Resume pr-2630 build')]
        for label, holder, held in cases:
            wq.write([dict(claim, label=label)])
            args = self.argparse.Namespace(claim='c559aedc7800', terms=[self.term('box/t19h', holder)])
            with patch('worker_launch.launch', side_effect=AssertionError('second launch')), patch('sys.stdout', io.StringIO()):
                self.assertEqual(wq.cmd_launch(args), 1)
            back = wq.alloc.read_parked()[0]
            self.assertEqual((back['state'], back['worker']), ('queued', None), holder)  # never bound: its work was not sent
            self.assertEqual('Branch held: live worker box/t19h' in str(back.get('brief_refused')), held, holder)
            if held:
                at = back['brief_refused']['at']
                self.assertTrue(wq.brief_hold(back, at).startswith('Branch held:'))
                self.assertIsNone(wq.brief_hold(back, at + 301))

    def test_hand_launch_refuses_a_second_writer_on_a_held_pr(self):
        live = self.term('box/t19h', 'finish-2630')
        wq.write([])
        self.refused('box/t19h holds the branch of PR #2630', 'pr-2630-rebase', terms=[live])
        self.starts('verify-2630-prod', terms=[live])
        self.starts('finish-2630-claude', terms=[live], succeeds='box/t19h')
        self.starts('fix-2630', terms=[dict(live, cwd='/r/dev/alpha')], cwd='/m/dev/beta')
        wq.write([dict(self.parked, state='running', worker='box/t19h')])
        self.assertEqual(wq.claim_for_hand_launch('demo-split', None, 'x', [live], succeeds='box/t19h'), (None, None))
        for writer in ('pr2630-review-fix', 'fix-2630-security', 'copy-2630-catchup'):
            self.assertEqual(wq.pr_holder(['2630'], [self.term('t5', writer)]), ('t5', '2630'))
        self.assertEqual(wq.pr_holder(['2630'], [self.term('t5', 'copy', labels={'queue.pr': '2630'})]), ('t5', '2630'))
        for labels in ({'queue.pr': '2630', 'queue.state': 'superseded'}, {'queue.pr': '2630', 'queue.role': 'verifier'}):
            self.assertIsNone(wq.pr_holder(['2630'], [self.term('t6', 'pr-2630', labels=labels)]))
        self.assertIsNone(wq.pr_holder(['2630'], [self.term('t5', 'sec-2630')]))
        self.assertEqual([wq.named_prs(n) for n in ('kpi-2026-table', 'report-2026-12', 'fix-2026-totals', 'merge-2072', 'pr-2026')],
                         [[], [], [], ['2072'], ['2026']])

    def test_one_worker_holding_two_prs_is_found_for_both(self):
        # 23 Dec 2026: finish-2629 also held #2708 and said so in its report, so his order for #2708 reached nobody.
        def report(at, pr, source='handoff', **row):
            return json.dumps(dict(t='open', id='h%d' % len(rows), source=source, pr=pr, **{'from': at}, **row))
        with tempfile.TemporaryDirectory() as root:
            rows = []
            rows += [report('box/t1', '2629'), report('box/t1', '2708'), report('box/t2', '2708'), report('box/t3', '2800'),
                     report('box/t9', '2801', source='product'), '{torn']
            store = Path(root) / '.context' / 'obligations.jsonl'
            store.parent.mkdir()
            store.write_text('\n'.join(rows) + '\n')
            here = lambda *a, **k: dict(self.term(*a, **k), cwd=root)
            holder, verifier = here('box/t1', 'finish-2629'), here('box/t2', 'verify-2708')
            terms = [here('box/t0', 'other'), verifier, holder, here('box/t9', 'gift-copy')]
            self.assertEqual([wq.pr_worker(n, terms, root) for n in ('2629', '2708')], ['box/t1'] * 2)
            self.assertIsNone(wq.pr_worker('2708', [verifier], root), 'a verifier that reported on it holds no branch')
            self.assertIsNone(wq.pr_worker('2708', [dict(holder, state='finished')], root), 'an ended worker')
            self.assertIsNone(wq.pr_worker('2708', terms, root, skip=('box/t1',)))
            self.assertIsNone(wq.pr_worker('2801', terms, root), 'only its own hand-off report counts')
            self.receipts['box/t0'] = 'Finish PR #2900.'
            self.assertEqual(wq.pr_worker('2900', terms, root), 'box/t0', 'the only PR its brief names')
            self.assertIsNone(wq.pr_holder(['2708'], terms, root), 'a report never refuses a new writer at launch')
            import lost_machine
            prs = [{'number': n} for n in (2629, 2708, 2900)]
            self.assertEqual([p['number'] for p in lost_machine.held_prs({'name': 'finish-2629', 'address': 'box/t1'},
                             {'brief': 'x'}, prs, wq.reported_prs(root))], [2629, 2708], 'both restart when its machine is lost')

    def test_an_ordered_pr_without_a_live_worker_restarts_first(self):
        import lost_machine
        up = {'machines': [{'name': 'box', 'state': 'connected'}], 'terminals': []}
        prs = [{'number': n, 'headRefName': 'fix-%s' % n, 'isDraft': n != 5, 'mergeStateStatus': 'CLEAN' if n == 5 else 'BLOCKED'}
               for n in (1, 2, 3, 4, 5)]
        def run(ts, hc=up, rows=(), holder=lambda n: 'box/t2' if n == '2' else None, prs=prs):
            return lost_machine.ownerless(list(rows), hc, prs, {'1', '2', '3', '5'}, {'3'}, ts, '/repo', holder,
                                          {'1': ['box/t9']}, lambda a: {'brief': 'Fix the gift copy.'}, ruled_out=('gone',))
        with tempfile.TemporaryDirectory() as tmp, patch.object(lost_machine, 'path', return_value=Path(tmp) / 's.json'), \
                patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(Path(tmp) / 'log.jsonl')):
            log = Path(tmp) / 'log.jsonl'
            self.assertEqual(run(1000), ([], []), 'a relaunch may be on its way')
            down = {'machines': [{'name': 'box', 'state': 'down'}], 'terminals': []}
            self.assertEqual(run(1700, down), ([], []), 'an unreachable machine may hold its worker')
            out = {'machines': up['machines'] + [{'name': 'gone', 'state': 'down'}], 'terminals': []}
            self.assertEqual(run(1700, out, rows=[row('merge-1')])[0], [row('merge-1')], 'it is queued already')
            rows, notes = run(1700, out)
            self.assertEqual(rows, [], 'the clock starts again after it was queued')
            rows, notes = run(2400, out)
            self.assertEqual((lost_machine.unowned_now(2400), lost_machine.unowned_now(1500)), (['5'], []))
            self.assertEqual([(r['pr'], r['minutes']) for r in map(json.loads, log.read_text().splitlines())], [('1', 11)])
            self.assertEqual([(r['label'], r['priority']) for r in rows], [('merge-1 carry on', 'high')],
                             'not #2 (held), #3 (waits on Simon) or #4 (no order)')
            self.assertIn('Fix the gift copy.', rows[0]['brief'])
            self.assertIn('box/t9 worked on it last', rows[0]['brief'])
            self.assertTrue(any('ORDERED AND READY: #5' in n for n in notes))
            self.assertEqual([r['label'] for r in wq.merge_lane(rows, {'1'})], ['merge-1 carry on'], 'it takes the merge lane')
            again, _ = run(3100, out, rows=rows)
            self.assertEqual(len(again), 1, 'never a second copy')

    def test_hand_launch_refuses_a_second_writer_in_a_held_checkout(self):
        tree = '/r/x/.claude/worktrees/demo'
        live = dict(self.term('t60', 'demo-page'), cwd='/r/x')
        wq.write([])
        self.receipts['t60'] = 'Finish the page.\nWorktree: %s\nBranch: `abc-12/demo-page`.\n\nCONNECTOR CATALOG (x)\nroutes' % tree
        for brief in ('Fix the copy.\nWork in %s' % tree, 'Fix it.\n- Branch: abc-12/demo-page'):
            self.refused('live worker t60 works in ', 'demo-copy', brief, [live])
            self.starts('verify-copy', brief, [live])
            self.starts('demo-copy', brief, [dict(live, labels={'queue.role': 'verifier'})])
            self.starts('demo-copy', brief, [live], parent='t60')
        self.starts('demo-copy', 'Do not edit %s; compare with branch abc-12/demo-page and/or main' % tree, [live])
        self.receipts['t60'] = 'Branch: n/a\nWork in your own/new worktree'
        self.starts('other', 'Branch: n/a', [live])
        self.receipts['t60'] = 'x\n\nCONNECTOR CATALOG (x)\nroutes'
        self.refused('live worker t60 works in demo', 'other', 'x', [dict(live, cwd=tree)], cwd=tree)
        for line in ('Work in the worktree %s', 'Work only in %s', 'Your worktree: %s', 'Repo: %s', 'Checkout %s', '- Worktree is `%s`.'):
            self.assertEqual(wq.checkouts('Fix it.\n' + line % tree), {'demo'}, line)
        self.assertEqual(wq.checkouts('Branch: hotfix-pay'), {'hotfix-pay'})
        self.assertEqual(wq.checkouts('Work on branch abc-12/demo-page.'), {'abc-12/demo-page'})
        for line in ('Repo: some-org/some-app', 'Do not work in ' + tree, "Don't touch the worktree " + tree, 'Branch: none',
                     'Branch: w/o', 'Branch off origin/main', 'Checkout the PR', 'Branch: read-only', 'Work in src/pages'):
            self.assertEqual(wq.checkouts(line), set(), line)
        self.assertEqual(wq.checkouts('Branch: origin/master\nWorktree: ~/x/.claude/worktrees/...'), set())

    def test_launch_paths_read_labels_of_working_terminals(self):
        rows = [dict(self.term('t5', 'e2e-2630'), labels=None)]
        out = type('R', (), {'returncode': 0, 'stdout': json.dumps({'terminals': rows})})()
        with patch.object(wq.subprocess, 'run', return_value=out), \
                patch.object(wq, 'terminal_labels', return_value={'queue.role': 'verifier'}):
            self.assertIsNone(wq.agent_terminals()[0]['labels'])
            self.assertEqual(wq.agent_terminals(every_label=True)[0]['labels'], {'queue.role': 'verifier'})

    def test_no_false_owner(self):
        generated = dict(self.parked, label='#2600 fix ci', refilled=True)
        followup = dict(self.parked, label='team-testers-split', owner='asus/t64', stalled_followup=True)
        merge = dict(row('merge-2561'), brief='Simon\'s merge order for #2561')
        self.receipts['t9'] = self.BRIEF
        terms = [self.term('t9', 'other-task'), self.term('t8', 'merge-25610'),
                 self.term('t7', 'team-testers-split-extra')]
        rows = [generated, followup, merge]
        self.assertEqual(wq.bind_live_owners(rows, terms, 1000), [])
        self.assertTrue(all(r.get('worker') is None for r in rows))

    def test_one_pass_reads_each_launch_brief_once_and_the_next_pass_reads_it_afresh(self):
        import worker_launch
        rows = [dict(self.parked, label='other-%d' % i, brief='Something else entirely, long enough to be told apart, number %d' % i)
                for i in range(6)]
        for name in ('t7', 't8', 't9'):
            self.receipts[name] = 'Do the work of ' + name
        terms = [self.term(name, 'chat-' + name) for name in ('t7', 't8', 't9')]
        with patch.object(worker_launch, 'brief_files', wraps=worker_launch.brief_files) as read:
            wq.bind_live_owners(rows, terms, 1000)
            self.assertEqual(read.call_count, 3)   # 3 chats, not 3 chats times 6 rows
            wq.bind_live_owners(rows, terms, 1000)
            self.assertEqual(read.call_count, 6)

    def test_hand_launch_refuses_a_claimed_or_running_row_and_releases_on_failure(self):
        wq.write([dict(self.parked, state='running', decision_id='abc123', to='mac', started_at=900)])
        with self.assertRaisesRegex(ValueError, 'already queued as "team-testers-split"; use work_queue.py launch --claim abc123'):
            wq.claim_for_hand_launch('team-testers-split', None, 'x', [])
        wq.write([dict(self.parked, state='running', worker='t17d')])
        with self.assertRaisesRegex(ValueError, 'already running as t17d'):
            wq.claim_for_hand_launch('other-name', 'team-testers-split', 'x', [self.term('t17d', 'q')])
        wq.write([dict(self.parked)])
        token, _ = wq.claim_for_hand_launch('team-testers-split', None, 'x', [])
        with self.assertRaisesRegex(ValueError, 'being launched by hand'):
            wq.claim_for_hand_launch('team-testers-split', None, 'x', [])
        wq.finish_hand_launch(token, None)
        r = wq.alloc.read_parked()[0]
        self.assertEqual((r['state'], r['worker'], 'hand_claim' in r), ('queued', None, False))

    def test_worker_launch_cli_claims_then_binds(self):
        import worker_launch
        wq.write([dict(self.parked)])
        seen = {}
        def start(args):
            seen['row'] = dict(wq.alloc.read_parked()[0])
            return 0, {'address': 'asus/t64'}
        with patch.dict(sys.modules, {'work_queue': wq}), patch.object(wq, 'agent_terminals', return_value=[]), \
                patch.object(worker_launch, 'launch', side_effect=start), patch('sys.stdout', io.StringIO()), \
                patch('sys.stderr', io.StringIO()):
            rc = worker_launch.main(['--name', 'team-testers-split', '--cwd', str(self.root), self.BRIEF])
        self.assertEqual(rc, 0)
        self.assertEqual(seen['row']['state'], 'running')
        self.assertEqual(wq.alloc.read_parked()[0]['worker'], 'asus/t64')
        with patch.dict(sys.modules, {'work_queue': wq}), \
                patch.object(wq, 'agent_terminals', return_value=[self.term('asus/t64', 'team-testers-split')]), \
                patch.object(worker_launch, 'launch', side_effect=AssertionError('second launch')), \
                patch('sys.stdout', io.StringIO()) as out:
            self.assertEqual(worker_launch.main(['--name', 'team-testers-split', '--cwd', str(self.root), 'x']), 2)
        self.assertIn('already running as asus/t64', out.getvalue())

class MaybeStartedClaim(unittest.TestCase):
    """24 Dec 2026: a launch that ended unverified put its queue row back, ready to start a second worker."""
    setUp = NoDuplicateLaunch.setUp
    BRIEF = NoDuplicateLaunch.BRIEF

    def test_a_start_that_may_exist_holds_the_row_until_the_worker_is_found(self):
        wq.write([dict(self.parked, asked_by='t5', auto_launch=True, asked_at=0)])
        token, _ = wq.claim_for_hand_launch('team-testers-split', None, self.BRIEF, [])
        wq.finish_hand_launch(token, None, 'maybe started, do not launch again: look at box first')
        row = wq.alloc.read_parked()[0]
        self.assertEqual((row['state'], row.get('discovery_hold', '')[:13], row.get('asked_by')),
                         ('queued', 'maybe started', 't5'))
        with patch.object(wq.alloc, 'run_hc') as sent:
            wq.tell_late()
        sent.assert_not_called()   # its caller has the error; "not started" would be false
        row.update(asked_at=0, told_late=1)
        wq.bind_row(row, 't9', 'found by name')
        self.assertNotIn('discovery_hold', row)
        self.assertEqual((row['asked_by'], row.get('asked_at'), row.get('told_late')), ('t5', None, None))


class NamedLaunchBehindAPause(unittest.TestCase):
    """24 Dec 2026: a named high-priority launch found no room, went into a paused queue and never started; nobody
    was told."""
    setUp = ClaimedLaunch.setUp

    def job(self, label='named-fix', **over):
        root = self.row['cwd']
        return dict(dict(label=label, cwd=root, project_root=root, boundary='work', brief='Fix the script.', size='small',
                         agent='codex', platform='any', priority='high', kind='general', asked_by='t5',
                         not_started='all full'), **over)

    def reconcile(self, event, subscriptions=True, restarting=False):
        import argparse
        from contextlib import ExitStack
        started = []
        def start(request, *, placement, before_start):
            before_start()
            started.append(request.label)
            return 0, {'address': 'box/t%d' % (80 + len(started))}
        with ExitStack() as stack:
            for target, value in [('worker_launch.repo_boundary', 'work'), ('worker_liveness.hc_json', {'terminals': []}),
                                  ('obligations.collect', ([], 0)), ('obligations._ledger_text', ''),
                                  ('worker_launch.checkout_origin', 'git@example.test:team/test.git'),
                                  ('session_rotate.restart_running', restarting)]:
                stack.enter_context(patch(target, return_value=value))
            stack.enter_context(patch('worker_launch.targets', side_effect=lambda on, run: (on, on)))
            stack.enter_context(patch('worker_launch.destination_cwd', side_effect=lambda cwd, on, run, **kw: cwd))
            stack.enter_context(patch.object(wq, 'open_prs', return_value=[]))
            stack.enter_context(patch('subscription_balance.load_subs', return_value=[] if subscriptions else ['a']))
            stack.enter_context(patch('subscription_balance.decide', return_value={'order': []}))
            stack.enter_context(patch('quota_resume.soft_stop', return_value=False))
            stack.enter_context(patch('worker_launch.launch', side_effect=start))
            result = wq.reconcile_event(argparse.Namespace(root=self.row['cwd'], session='s', event_id=event, json=True))
        return result, started

    def pause(self, *let):
        self.addCleanup(wq.pause_path().unlink, missing_ok=True)
        wq.atomic_file.write_text(wq.pause_path(), json.dumps({'reason': 'the clock repair', 'until': wq.now_ts() + 3600,
                                                                'by': 't1', 'except': list(let)}))

    def test_a_fleet_event_starts_the_excepted_row_and_holds_the_other(self):
        wq.write([dict(row(label), cwd=self.row['cwd'], agent='codex', platform='any', kind='general', size='small', brief='Do it.')
                  for label in ('merge-2002', 'merge-2001')])
        self.pause('2001')
        with patch.object(wq, 'read_folders') as looked:
            result, started = self.reconcile('e1')
        self.assertEqual(looked.call_count, 2, 'who holds which branch is read at the pick and at the start')
        self.assertEqual(started, ['merge-2001'], result)
        result, started = self.reconcile('e2')
        self.assertEqual(started, [], result)
        self.assertEqual({r['label']: r['state'] for r in wq.alloc.read_parked()}, {'merge-2002': 'queued', 'merge-2001': 'running'})

    def test_a_named_launch_starts_behind_a_pause_and_an_ordinary_row_does_not(self):
        wq.write([dict(row('ordinary row'), cwd=self.row['cwd'], agent='codex', priority='high')])
        wq.enqueue_busy_launch(self.job())
        self.pause()
        result, started = self.reconcile('e1')
        self.assertEqual(started, ['named-fix'], result)
        self.assertEqual({r['label']: r['state'] for r in wq.alloc.read_parked()},
                         {'ordinary row': 'queued', 'named-fix': 'running'})
        named = wq.alloc.read_parked()[1]
        self.assertEqual((named.get('asked_by'), named.get('asked_at')), ('t5', None))   # its caller is kept, no late message is owed
        with patch.object(wq.alloc, 'run_hc') as sent, patch.object(wq, 'now_ts', return_value=wq.now_ts() + 86400):
            wq.write([dict(r, state='queued', worker=None) if r['label'] == 'named-fix' else r for r in wq.alloc.read_parked()])
            wq.tell_late()   # it ran once and came back to the queue: "NOT STARTED" would be false
        sent.assert_not_called()
        wq.write([dict(r, state='running') if r['label'] == 'named-fix' else r for r in wq.alloc.read_parked()])
        result, started = self.reconcile('e2')
        self.assertEqual(started, [], result)
        self.assertIn('the clock repair', result['held'])

    def test_quota_and_a_restart_still_hold_a_named_launch_behind_a_pause(self):
        wq.write([])
        wq.enqueue_busy_launch(self.job())
        self.pause()
        for event, held in (('e1', dict(subscriptions=False)), ('e2', dict(restarting=True))):
            result, started = self.reconcile(event, **held)
            self.assertEqual(started, [], result)
        self.assertEqual(wq.alloc.read_parked()[0]['state'], 'queued')

    def test_the_claimed_launch_of_an_ordinary_row_waits_for_the_pause(self):
        self.pause()
        with patch.object(wq, 'agent_terminals', return_value=[]), patch.object(wq, 'prepare_launch', return_value=1) as prepare, \
                patch('sys.stdout', io.StringIO()):
            self.assertEqual(wq.cmd_launch(self.args), 75)
            prepare.assert_not_called()
            wq.write([dict(self.row, auto_launch=True)])
            wq.cmd_launch(self.args)
            prepare.assert_called_once()

    def test_the_caller_is_told_once_when_a_named_launch_stays_unstarted(self):
        wq.write([dict(row('ordinary row'), at=0)])
        wq.enqueue_busy_launch(self.job())
        wq.enqueue_busy_launch(self.job('slow-fix', priority='normal'))
        sent = []
        def send(argv, **kw):
            sent.append(argv)
            return subprocess.CompletedProcess(argv, 0)
        now = wq.now_ts()
        with patch.object(wq.alloc, 'run_hc', side_effect=send):
            for minutes, want in ((9, 0), (11, 1), (29, 1), (31, 2), (90, 2)):
                with patch.object(wq, 'now_ts', return_value=now + minutes * 60):
                    wq.tell_late()
                self.assertEqual(len(sent), want, minutes)
        self.assertEqual(sent[0][:3], ['hc', 'send', 't5'])
        for words in ('NOT STARTED', 'named-fix', 'all full', 'queue'):
            self.assertIn(words, sent[0][3])

    def test_a_reconcile_event_sends_the_late_notice(self):
        import argparse
        args = argparse.Namespace(root=self.row['cwd'], session='s', event_id=None, json=True, drain_capacity=False)
        with patch.object(wq, 'reconcile_event', return_value={'held': 'x'}), patch.object(wq, 'tell_late') as late, \
                patch('sys.stdout', io.StringIO()):
            wq.cmd_reconcile(args)
        late.assert_called_once()

    def test_asking_again_by_name_marks_a_waiting_row_and_no_other(self):
        wq.write([row('old row'), dict(row('held row', state='waiting-human'), worker='mac/t2')])
        wq.mark_asked('old row', {'asked_by': 't9', 'asked_area': 'search', 'not_started': 'all full'})
        wq.mark_asked('old row', {'asked_by': 't9', 'asked_area': '', 'not_started': 'all full'})   # a read that failed takes no area away
        wq.mark_asked('held row', {'asked_by': 't9'})
        self.assertEqual(wq.mark_asked('gone row', {}), 'queued')
        rows = {r['label']: r for r in wq.alloc.read_parked()}
        self.assertEqual((wq.asked_by_name(rows['old row']), rows['old row']['asked_by']), (True, 't9'))
        self.assertEqual(rows['old row']['asked_area'], 'search')
        wq.mark_asked('old row', {'asked_by': 't7', 'asked_area': ''})
        self.assertFalse(wq.alloc.read_parked()[0]['asked_area'], 'another caller kept the area of the one before')
        self.assertFalse(wq.asked_by_name(rows['held row']))


APP = '/x/dev/app'


class OrderedRefresh(unittest.TestCase):
    def test_missing_ordered_prs_are_read_once_per_refresh_and_never_by_first_items(self):
        import guarded_rollback
        from unittest.mock import Mock
        order = dict(prs=['41', '42', '43', '44'], root='/near/app', repo='o/app', until=wq.now_ts()+3600, reason='the written priority', by='lead')
        calls = []
        class Route:
            login = 'fixture'
            def authored_prs(self, repo):
                return []
            def __call__(self, args):
                calls.append(args)
                n = args[1].rsplit('/', 1)[1]
                if n == '44':
                    raise RuntimeError('unreadable')
                return dict(state='open' if n == '41' else 'closed', merged=n == '43', number=int(n),
                            head=dict(ref='feature/one', sha='a'*40))
        with tempfile.TemporaryDirectory() as raw, patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != 'WORK_QUEUE_PRS'}, clear=True), \
             patch.object(wq, '_pr_cache', return_value=Path(raw)/'queue-prs-app.json'), \
             patch.object(wq, 'workers_path', return_value=Path(raw)/'workers.json'), \
             patch.object(wq, 'lead_order', return_value=order), patch.object(wq.alloc, 'read_parked', return_value=[]), \
             patch.object(wq.alloc, 'merge_order_prs', return_value=set()), patch.object(wq, 'written_values', return_value={}), \
             patch('monitoring_only.origin_slug', return_value='o/app'), patch.object(guarded_rollback, 'github', return_value=Route()) as connect, \
             patch.object(wq.pr_status, 'observe_base_failures'), patch.object(wq, 'observe_merge_waits'), \
             patch('sys.stderr', io.StringIO()) as err, patch('sys.stdout', io.StringIO()) as out:
            wq.open_prs('/near/app', fresh=True)
            self.assertEqual([a[1] for a in calls], ['repos/o/app/pulls/'+n for n in order['prs']], 'the inventory did not read missing ordered numbers')
            saved = json.loads((Path(raw)/'queue-prs-app.json').read_text())
            self.assertEqual(saved['order_states'], {'41': 'open', '42': 'closed', '43': 'merged', '44': 'unread'})
            connect.reset_mock()
            for _ in range(3):
                got = wq.first_items()
                self.assertEqual([r['pr'] for r in got], ['41', '44'], 'open or unread work lost its place, or ended work held it')
                self.assertEqual(got[0]['head'], 'a'*40)
            self.assertEqual(len(calls), 4, 'repeated first_items performed network reads')
            connect.assert_not_called()
            self.assertEqual(err.getvalue(), '', 'priority reads printed the same reasons repeatedly')
            wq.main(['order'])
            self.assertIn('#42 (omitted: closed)', out.getvalue())
            self.assertIn('#43 (omitted: merged)', out.getvalue())
            self.assertIn('#44 (retained: unread)', out.getvalue())
            wq.open_prs('/near/app')
            self.assertEqual(len(calls), 4, 'the cached inventory read retried ordered numbers')
            wq.open_prs('/near/app', fresh=True)
            self.assertEqual(len(calls), 8, 'the next refresh did not read each missing number once')


class ValueAndCap(unittest.TestCase):
    """24 Dec 2026: 70 of 91 rows were `normal`, so age decided; 31 of 60 starts since 23 Dec went past the queue by name.
    30 Dec 2026: how many are in work is a number to read, it holds nothing."""

    def setUp(self):
        self.ts = 1_798_000_000
        self.state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.state)
        self.prs, self.sent = {}, []
        clean = {k: v for k, v in os.environ.items() if k not in ('WORK_QUEUE_PRS', 'AGENT_DELEGATED_WORKER', 'HC_TERMINAL_ID')}
        for p in (patch.dict(os.environ, dict(clean, WORK_QUEUE_NOW=str(self.ts), AGENT_MACHINE_REGISTRY=str(self.state / 'machines.json'),
                                              AGENT_ORCHESTRATOR_LOG=str(self.state / 'log.jsonl')), clear=True),
                  patch.object(wq, 'open_prs', side_effect=self.reads), patch.object(wq, 'quota_hold', return_value=False),
                  patch.object(wq, 'provider_hold', return_value=False), patch.object(wq, 'launch_receipt_brief', return_value=None),
                  patch.object(wq, 'fleet_loads', side_effect=lambda *a: {'mac': dict(LOAD), 'box': dict(LOAD)}),
                  patch.object(wq, 'machines_by_name', return_value=MACHINES),
                  patch.object(wq.alloc, 'merge_order_prs', return_value=set())):
            p.start()
            self.addCleanup(p.stop)
        self.reading = True

    def reads(self, root, timeout=20, fresh=False):
        self.sent.append(root)
        return []

    def pr(self, number, effect=None, age=0, **more):
        self.prs[str(number)] = dict(dict(number=number, title='change', effect=effect, isDraft=False, headRefOid='a', headRefName='b%s' % number,
                                          statusCheckRollup=[], landing=None), **more)
        self.keep(age)

    def keep(self, age=0):
        wq.atomic_file.write_text(self.state / 'queue-prs-x.json', json.dumps(dict(
            at=self.ts - age, read_at=self.ts - age, ok=True, repo='O/App', viewer='me', prs=list(self.prs.values()))))

    def job(self, label, at=None, **more):
        return dict(dict(row(label), cwd=APP, agent='codex', platform='any', kind='general', at=self.ts if at is None else at), **more)

    def order(self, *rows):
        return [r['label'] for r, _, _ in wq.by_value(rows, self.ts)]

    def why(self, r):
        return wq.by_value([r], self.ts)[0][2]

    def worker(self, address, name, status='working', **labels):
        return dict(address=address, name=name, agent='codex', state='live', status=status, cwd='/home/me/dev/app/.claude/worktrees/' + name, labels=labels)

    def crew(self, *numbers):
        for n in numbers:
            self.pr(n)
        return [self.worker('box/t%d' % n, 'finish-%d' % n) for n in numbers]

    def log(self, kind):
        try:
            return [r for r in map(json.loads, (self.state / 'log.jsonl').read_text().splitlines()) if r['t'] == kind]
        except OSError:
            return []

    # --- the order
    def test_the_order_is_buyers_then_urgency_over_the_work_left(self):
        self.pr(501, effect=-40)
        self.pr(502, effect=30)
        self.pr(503, title='Fix the checkout page')
        self.pr(504, title='Rename a helper')
        rows = [self.job('finish-%d' % n) for n in (504, 503, 502, 501)]
        self.assertEqual(self.order(*rows), ['finish-501', 'finish-502', 'finish-503', 'finish-504'])
        self.assertIn('loses 40 buyers a week', self.why(rows[3]))
        self.assertIn('expects +30 buyers a week', self.why(rows[2]))
        for r, step in ((rows[1], 'estimate: payment step, no number'), (rows[0], 'no sales effect, open')):
            self.assertIn(step, self.why(r))
        self.assertNotIn('buyers', self.why(rows[1]), 'a guess is never shown as measured')
        self.pr(506, effect=6)
        self.pr(507, effect=-4)
        self.assertEqual(self.order(self.job('finish-506'), self.job('finish-507'))[0], 'finish-507', 'buyers lost now are a risk too')
        # the biggest effect without a number stays under the smallest with one
        self.pr(505, effect=1)
        self.assertEqual(self.order(rows[1], self.job('finish-505'))[0], 'finish-505')

    def test_the_work_that_is_nearly_done_goes_first(self):
        green = [dict(name='unit', status='COMPLETED', conclusion='SUCCESS'), dict(name='lint', status='IN_PROGRESS')]
        self.pr(501, isDraft=True)
        self.pr(502)
        self.pr(503, statusCheckRollup=green)
        self.pr(504, landing='armed')
        self.pr(505, statusCheckRollup=green + [dict(name='e2e', status='QUEUED')])
        self.pr(506, statusCheckRollup=[dict(name='unit', status='COMPLETED', conclusion='FAILURE')])
        rows = [self.job('finish-%d' % n) for n in (501, 502, 503, 504, 505, 506)]
        self.assertEqual(self.order(rows[0], rows[1], rows[2]), ['finish-503', 'finish-502', 'finish-501'])
        self.assertEqual(['nearly merged' in self.why(r) for r in rows], [False, False, True, True, False, False])
        self.assertIn('draft', self.why(rows[0]))
        self.assertIn('no open PR', self.why(self.job('new idea')))
        new = self.job('new idea', at=self.ts - 60)
        self.assertEqual(self.order(new, rows[0]), ['finish-501', 'new idea'], 'a draft is started work: it goes before new work worth the same')
        begun = self.job('its page', state='paused', worker='box/t1')
        self.assertEqual(self.order(new, begun), ['its page', 'new idea'], 'a worker began it, though no pull request is open yet')

    def test_his_word_and_his_test_and_waiting_raise_a_row(self):
        plain, now = self.job('tidy names'), self.ts
        for raised in (self.job('land it', merge_lane=True, priority='high'), self.job('walk Simon through the page'),
                       self.job('urgent thing', priority='high'), self.job('old thing', at=now - 9 * 86400), self.job('due', past_queue='deadline')):
            self.assertEqual(self.order(plain, raised)[0], raised['label'])
        self.assertIn('his merge word', self.why(self.job('land it', merge_lane=True)))
        self.assertIn('a test he waits for', self.why(self.job('walk Simon through the page')))
        self.assertIn('waits 9 days', self.why(self.job('old thing', at=now - 9 * 86400)))
        self.assertNotIn('a test he waits for', self.why(self.job('mac walk')), 'the label and a brief that opens with his name are two sentences')
        low = self.job('upkeep of the pay page', priority='low')
        self.assertEqual(self.order(low, plain), ['tidy names', low['label']])
        self.assertEqual(self.order(dict(low, at=now - 9 * 86400), plain)[0], low['label'], 'nothing waits for ever')
        self.assertEqual(self.order(self.job('b', at=now - 60), self.job('a', at=now - 61)), ['a', 'b'])

    def test_a_break_goes_before_the_lead_s_order_and_that_before_the_score(self):
        self.pr(501, effect=-900)
        self.pr(502)
        self.pr(503)
        with patch('monitoring_only.origin_slug', return_value='O/App'), patch('sys.stdout', io.StringIO()) as out:
            self.assertEqual(wq.main(['order', '#503', '502', '--reason', 'his list of today', '--root', APP]), 0)
            self.assertEqual(wq.main(['order']), 0)
        self.assertEqual(out.getvalue().count('#503 #502 (his list of today'), 2)
        rows = [self.job('finish-501'), self.job('finish-502'), self.job('finish-503'), self.job('pay page down', priority='live')]
        self.assertEqual(self.order(*rows), ['pay page down', 'finish-503', 'finish-502', 'finish-501'])
        self.assertIn("place 1 in the lead's order", self.why(rows[2]))
        self.assertIn("the lead's order until", '\n'.join(wq.order_lines(rows, [], APP)))
        self.assertEqual(self.order(dict(rows[1], cwd='/x/dev/other'), rows[0])[0], 'finish-501', 'numbers of another repository')
        self.ts += 24 * 3600 + 1
        self.assertEqual(self.order(*rows)[1], 'finish-501', 'it ends by itself')

    def test_the_first_items_are_the_break_the_order_and_the_known_effect(self):
        self.pr(501, effect=-900, headRefName='pay-fix', headRefOid='a' * 40)
        self.pr(502)
        self.pr(503, headRefName='page-test')
        self.pr(504, title='Fix the checkout page')
        numbers = lambda: [x['pr'] for x in wq.first_items(self.ts)]
        self.assertEqual(numbers(), ['501'], 'one without a number came first by itself')
        with patch('monitoring_only.origin_slug', return_value='O/App'), patch('sys.stdout', io.StringIO()), patch.object(wq, 'tell_machines') as told:
            wq.main(['order', '503', '999', '502', '--reason', 'his words', '--root', APP])
        told.assert_called_once()
        cache = next(self.state.glob('queue-prs-*.json'))
        cache.write_text(json.dumps(dict(json.loads(cache.read_text()), order_states={'999': 'merged'})))
        self.assertEqual(numbers(), ['503', '502', '501'], 'a merged one stayed in line')
        self.assertEqual(wq.first_items(self.ts)[0], dict(pr='503', branch='page-test', head='a', why='the written order'))
        with patch.object(wq.alloc, 'merge_order_prs', side_effect=lambda root: {'503'} if root == wq.lead_order(self.ts)['root'] else set()):
            self.assertEqual([x.get('ordered') for x in wq.first_items(self.ts)], [True, None, None], 'his merge word did not travel with its item')
        with patch.object(wq.alloc, 'read_parked', return_value=[dict(self.job('finish-504'), past_queue=wq.BREAKS[0])]):
            self.assertEqual(numbers(), ['504', '503', '502'])

    def test_a_folder_is_tied_to_its_pull_request_by_branch_commit_or_number(self):
        known = {'': {'prs': {'501': dict(headRefName='feat/page', headRefOid='c' * 40), '502': dict(headRefName='other', headRefOid='')}}}
        about = lambda **place: wq.folder_work(dict(dict(repo='app', folder='/x/dev/walk'), **place), known)
        self.assertEqual(about(branch='feat/page'), ('pr', '501'))
        self.assertEqual(about(branch='', head='c' * 40), ('pr', '501'), 'a folder that stands on its commit without a branch')
        self.assertEqual(about(branch='walk', head='c' * 40), ('pr', '501'), 'a branch of another name on its commit')
        self.assertEqual(about(branch='walk', head='d' * 40), ('branch', 'walk'))
        self.assertIsNone(about(branch='', head=''), 'nothing known matched the one without a commit')
        self.assertEqual(about(branch='', folder='/x/dev/page-502'), ('pr', '502'))
        self.assertIsNone(about(branch='', folder='/x/dev/walk-502'), 'a helper that only reads counts for nothing')

    def test_every_item_carries_its_number_or_says_it_has_none(self):
        self.pr(501, effect=3)
        self.pr(502, title='Fix the checkout page')
        self.pr(503, title='Fix the welcome email')
        self.pr(504, title='Rename a helper')
        names = lambda: self.order(*[self.job('finish-%d' % n, at=self.ts - 9 * 86400 if n == 504 else self.ts) for n in (504, 503, 502, 501)])
        self.assertEqual(names(), ['finish-501', 'finish-502', 'finish-503', 'finish-504'], 'waiting lifted one without an effect over a number')
        self.pr(505, effect=900)
        old = self.job('finish-502', at=self.ts - 30 * 86400, priority='high')
        self.assertEqual(self.order(old, self.job('finish-501')), ['finish-501', 'finish-502'], 'a sales step without a number passed one with')
        self.assertEqual(self.order(self.job('finish-505'), self.job('finish-504', merge_lane=True))[0], 'finish-504', 'a number passed his merge word')
        del self.prs['505']
        self.keep()
        said = lambda *argv: (wq.main(['value', *argv, '--root', APP]))
        with patch('monitoring_only.origin_slug', return_value='O/App'), patch('sys.stdout', io.StringIO()) as out:
            for bad in (['503'], ['503', '+6'], ['503', 'x', '--why', 'y'], ['503', 'nan', '--why', 'y'], ['payment', '-4', '--step', '--why', 'y'], ['shoes', '9', '--step', '--why', 'y']):
                self.assertEqual(said(*bad), 2, bad)
            with patch.dict(os.environ, AGENT_DELEGATED_WORKER='1'), patch('agent_roles.area_seats', return_value=None):
                self.assertEqual(said('503', '+6', '--why', 'y'), 2)
            self.assertEqual(wq.written_values(), {})
            self.assertEqual((said('#503', '+6', '--why', 'the funnel of last week'), said('payment', '120', '--step', '--why', 'the same')), (0, 0))
            self.assertEqual(names(), ['finish-503', 'finish-501', 'finish-502', 'finish-504'])
            self.assertIn('estimate: expects +6 buyers a week', self.why(self.job('finish-503')))
            self.assertIn('estimate: payment step, 120 people pass it a week', self.why(self.job('finish-502')), 'a reach was shown as a gain')
            self.assertEqual([x['pr'] for x in wq.first_items(self.ts)], ['503', '501'])
            self.assertEqual(said('502', 'none', '--why', 'only its colour'), 0)
            self.assertIn('no sales effect', self.why(self.job('finish-502')))
            with patch.object(wq.alloc, 'read_parked', return_value=[self.job('finish-501')]):
                self.assertEqual(wq.main(['value']), 0)
        self.assertIn('4 open: 1 measured, 1 estimated, 0 on a sales step without a number, 2 no sales effect', out.getvalue())
        self.assertIn('no sales effect', self.why(self.job('config-update/pay-words', cwd='/x/.agents')), 'config work took a word for a sales step')

    def test_a_test_never_tells_the_real_machines(self):
        with patch.object(wq.subprocess, 'Popen') as started:
            wq.tell_machines()
        started.assert_not_called()

    def test_only_the_lead_writes_the_order(self):
        with patch('monitoring_only.origin_slug', return_value='O/App'), patch('sys.stdout', io.StringIO()):
            with patch.dict(os.environ, AGENT_DELEGATED_WORKER='1'), patch('agent_roles.area_seats', return_value=None):
                self.assertEqual(wq.main(['order', '503', '--reason', 'x', '--root', APP]), 2)
            for bad in (['503'], ['x', '--reason', 'y'], ['503', '--reason', ' ']):
                self.assertEqual(wq.main(['order', *bad, '--root', APP]), 2)
            self.assertEqual(wq.lead_order(self.ts), {})
            self.assertEqual(wq.main(['order', '503', '--reason', 'x', '--root', APP]), 0)
            self.assertEqual(wq.main(['order', '--clear']), 0)
        self.assertEqual(wq.lead_order(self.ts), {})

    def test_a_machine_the_order_was_not_written_on_names_what_goes_first_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            hold = Path(tmp) / 'heavy-hold.json'
            items = [dict(pr='501', why='the written order'), dict(pr='502', why='expects +6 buyers a week')]

            def said(until):
                hold.write_text(json.dumps(dict(first=items, first_until=until, first_from='lead')))
                with patch.dict(os.environ, AGENT_HEAVY_HOLD_FILE=str(hold)), patch('sys.stdout', io.StringIO()) as out:
                    self.assertEqual(wq.main(['order']), 0)
                return out.getvalue()

            line = said(wq.now_ts() + 3600)
            for words in ('sent from lead', '#501 (the written order)', '#502 (expects +6 buyers a week)'):
                self.assertIn(words, line)
            self.assertIn('no written order; the computed value decides', said(wq.now_ts() - 1))

    def test_every_reader_uses_the_one_order(self):
        self.pr(501, effect=-40)
        rows = [self.job('tidy', at=1), self.job('finish-501', priority='low', at=self.ts)]
        rows[1]['priority'] = 'normal'
        reminder = wq.queue_reminder(rows)
        self.assertLess(reminder.index('finish-501'), reminder.index('tidy'))
        self.assertIn('loses 40 buyers a week', reminder)
        self.assertEqual(wq.select(rows, MACHINES, wq.fleet_loads(), self.ts, holds=[])[0]['label'], 'finish-501')
        picks = wq.alloc.fill_decision([BOX], {'box': dict(LOAD)}, [dict(r, boundary='work') for r in rows], [], self.ts)[0]
        self.assertEqual([p['label'] for p in picks], ['finish-501'])

    # --- what is in work: a number, never a hold
    def work(self, terms, rows=()):
        return wq.in_work(terms, list(rows), self.ts, APP, wq.known_prs())

    def test_what_counts_as_in_work(self):
        crew = self.crew(501, 502, 503)
        self.pr(504)
        fourth = self.worker('box/t9', 'finish-504')
        counts = lambda *more: len(self.work(crew + list(more))[0]) == 4
        self.assertTrue(counts(fourth))
        self.assertFalse(counts(dict(fourth, status='done')), 'it waits for him or for CI')
        self.assertTrue(counts(dict(fourth, status='done', records=[dict(state='working')])), 'its background job runs')
        self.assertFalse(counts(dict(fourth, name='verify-504')), 'a read-only helper')
        self.assertFalse(counts(dict(fourth, labels={'queue.pr': '504', 'role': 'sub-orchestrator'})))
        self.assertTrue(counts(dict(fourth, name='table-work', labels={'queue.pr': '504'})))
        self.assertFalse(counts(dict(fourth, name='finish-9999')), 'that one is merged')
        self.assertFalse(counts(dict(fourth, name='finish-503')), 'a second worker on one pull request')
        with patch.object(wq, 'launch_receipt_brief', return_value='Finish PR #504 today.'):
            self.assertTrue(counts(dict(fourth, name='the-table')))
        self.assertTrue(counts(dict(fourth, name='finish-777', cwd='/home/me/dev/unknown')), 'a list nobody read takes the name')
        self.pr(504, landing='queued')
        self.assertFalse(counts(fourth), "it only waits in GitHub's merge queue")
        self.pr(504)
        starting = self.job('finish-504', state='running', started_at=self.ts - 30)
        self.assertEqual(len(self.work(crew, [starting])[0]), 4)
        self.assertEqual(len(self.work(crew, [dict(starting, started_at=self.ts - 3600)])[0]), 3)
        wq.alloc._write_rows(wq.alloc.reservations_path(), [dict(name='box', expires=self.ts + 60, label=None, task={'worker_name': 'finish-504'})])
        self.assertEqual(len(self.work(crew)[0]), 4, 'a start by name under way')

    # --- which folder a worker works in
    def places(self, _age=0, **rows):
        """What the machines answered: {address: (folder, branch, minutes since its last command, role)}."""
        kept = {}
        for address, (folder, branch, idle, *role) in rows.items():
            kept[address.replace('_', '/')] = dict(at=self.ts - idle * 60, folder=folder and '/home/me/work/' + folder, repo='app', branch=branch,
                                                   head='' if branch else 'f00', role=role[0] if role else 'worker')
        wq.atomic_file.write_text(self.state / 'worker-folders.json', json.dumps(dict(box=dict(at=self.ts - _age, tried=self.ts, rows=kept))))

    def seen(self, terms):
        return {number: who for (_, number), who in self.work(terms)[0].items()}

    def test_the_folder_says_what_a_worker_works_on_not_its_old_name(self):
        """25 Dec 2026: three were counted, two of them wrong; six were in work."""
        self.pr(501, headRefName='feat/page')
        self.pr(502)
        self.pr(503, headRefOid='f00')
        old = [self.worker('box/t%d' % n, 'finish-502') for n in range(1, 6)]
        self.places(box_t1=('any', 'feat/page', 0), box_t2=('checks-503-join', '', 0), box_t3=('new-page', 'new-page', 0),
                    box_t4=('verify-502', 'x', 0), box_t5=(None, None, 0))
        self.assertEqual(self.seen(old), {'501': 'box/t1', '503': 'box/t2', 'new-page': 'box/t3', '502': 'box/t5'})
        self.assertIn('#501 box/t1', wq.work_line(*self.work(old)))
        self.assertIn(' new-page box/t3', wq.work_line(*self.work(old)))
        self.places(601, box_t1=('any', 'feat/page', 0))
        self.assertEqual(self.seen(old[:1]), {'502': 'box/t1'}, 'an old answer counts for nothing, the name does')

    def test_a_number_in_the_folder_counts_and_a_worker_between_two_turns_is_at_work(self):
        self.pr(501)
        idle = [self.worker('box/t1', 'old-task', status='done')]
        self.places(box_t1=('fix-501', '', 14))
        self.assertEqual(self.seen(idle), {'501': 'box/t1'})
        self.places(box_t1=('fix-501', '', 16))
        self.assertEqual(self.seen(idle), {})
        self.places(box_t1=('fix-9501', '', 0))
        self.assertEqual(self.seen(idle), {}, 'another number')
        self.pr(501, landing='queued')
        self.places(box_t1=('fix-501', '', 0))
        self.assertEqual(self.seen(idle), {}, "it only waits in GitHub's merge queue")

    def test_a_live_chat_the_terminal_list_leaves_out_counts_and_a_lead_never_does(self):
        self.pr(501)
        self.places(box_t9=('fix-501', '', 1))
        self.assertEqual(self.seen([]), {'501': 'box/t9'})
        self.assertEqual(wq.pr_holder(['501'], [self.worker('box/t1', 'x')], APP), ('box/t9', '501'))
        for seat in wq.SEATS:
            self.places(box_t9=('fix-501', '', 1, seat))
            self.assertEqual(self.seen([]), {})
            self.assertIsNone(wq.pr_holder(['501'], [self.worker('box/t1', 'x')], APP))

    def test_work_on_the_config_never_takes_a_place(self):
        self.pr(502)
        self.places(box_t1=('rules', 'config-update/rules', 0))
        kept = json.loads((self.state / 'worker-folders.json').read_text())
        kept['box']['rows']['box/t1']['repo'] = '.agents'
        wq.atomic_file.write_text(self.state / 'worker-folders.json', json.dumps(kept))
        self.assertEqual(self.seen([self.worker('box/t1', 'finish-502')]), {})

    def test_no_second_worker_on_a_pull_request_or_branch_a_live_one_works_on(self):
        self.pr(501, headRefName='feat/page')
        owner = self.worker('box/t1', 'an-older-task', status='done')
        self.places(box_t1=('a-folder', 'feat/page', 170))
        self.assertIn('live worker box/t1 holds the branch of PR #501', wq.writer_conflict(['501'], 'finish-501', None, [owner], APP))
        self.assertIn('live worker box/t1 works in', wq.writer_conflict([], 'new', 'Branch: feat/page', [owner], APP))
        self.assertIsNone(wq.writer_conflict(['501'], 'verify-501-page', None, [owner], APP))
        self.assertIsNone(wq.writer_conflict(['502'], 'finish-502', None, [owner], APP))
        self.assertIsNone(wq.writer_conflict(['501'], 'finish-501', None, [owner], APP, skip=('box/t1',)), 'its own parent')
        self.places(box_t1=('a-folder', 'feat/page', 181))
        self.assertIsNone(wq.writer_conflict(['501'], 'finish-501', None, [owner], APP), 'idle for over three hours')
        self.assertIsNone(wq.writer_conflict([], 'new', 'Branch: feat/page', [owner], APP))
        self.places(box_t1=('a-folder', 'feat/page', 1))
        rc, said, asked = self.launch([owner], label='finish-501')
        self.assertEqual((rc, asked), (1, []))
        self.assertIn('Branch held', said)

    def test_the_machines_are_asked_at_most_every_five_minutes_and_one_that_is_silent_keeps_its_answer(self):
        from types import SimpleNamespace
        asked, answer = [], {'box': json.dumps({'t1': dict(at=self.ts, folder='/w/fix-501', repo='app', branch='', head='')})}
        def machine(on, command, run):
            asked.append(on)
            self.assertIn('work_queue.py working-on', command)
            return on in answer and SimpleNamespace(returncode=0, stdout=answer[on]) or None
        terms = [self.worker('box/t1', 'x'), self.worker('t2', 'y')]
        with patch('worker_launch.on_machine', side_effect=machine), patch.object(wq, 'log_line') as said:
            wq.read_folders(terms, self.ts, run=object())
            self.assertEqual(set(asked), {'box', None})
            self.assertEqual(wq.folders(self.ts)['box/t1']['folder'], '/w/fix-501')
            self.assertEqual(said.call_count, 1, 'the silent one is named')
            wq.read_folders(terms, self.ts + 299, run=object())
            self.assertEqual(len(asked), 2)
            answer.clear()
            wq.read_folders(terms, self.ts + 301, run=object())
            self.assertEqual(len(asked), 4)
        self.assertIn('box/t1', wq.folders(self.ts + 301), 'its last answer stays')
        self.assertEqual(wq.folders(self.ts + 601), {}, 'for ten minutes')

    def test_a_pull_request_a_lead_sent_a_live_worker_is_never_the_queue_s_pick(self):
        # 25 Dec 2026: a dry run would have sent a second worker to a pull request whose worker sat between two turns, and a
        # worker held three at once while its folder names one.
        prs = [dict(number=n, headRefName='feat/%d' % n, headRefOid='a%d' % n, title='page %d' % n, isDraft=True, createdAt='2026-01-01T00:00:00Z') for n in (501, 502, 503, 504)]
        for pr in prs:
            self.pr(pr['number'], headRefName=pr['headRefName'])
        root = APP
        def places(age=1, **rows):
            kept = {a.replace('_', '/'): dict(at=self.ts - idle, folder=folder and '/w/' + folder, repo=Path(root).name, branch=branch, head='', role=role, **({'told': told} if told else {}))
                    for a, (role, folder, branch, idle, told) in rows.items()}
            wq.atomic_file.write_text(self.state / 'worker-folders.json', json.dumps(dict(box=dict(at=self.ts - age, tried=self.ts, rows=kept))))
        lead = lambda told: ('sub-orchestrator', None, '', 0, told)
        known = wq.known_prs()
        known = {k: dict(v, folder=Path(root).name) for k, v in known.items()}
        who = lambda: wq.holders(self.ts, known, root)
        places(box_t1=('worker', 'x', 'feat/501', 170 * 60, None), box_t2=('worker', None, '', 0, None),
               box_t9=lead({'box/t2': {'502': 3, '503': 1, '501': 9}, 't1': {'502': 1, '504': 1}, 'box/gone': {'504': 5}, 'box/t9': {'504': 2}}))
        self.assertEqual(who(), {'501': 'box/t1', '502': 'box/t2', '503': 'box/t2', '504': 'box/t1'}, 'a folder beats messages, more messages beat fewer, an ended or leading chat holds none')
        # Silence frees nothing: one that waits for his word can be quiet for days.
        quiet = dict(box_t1=('worker', None, '', 5 * 86400, None), box_t2=('worker', None, '', 5 * 86400, None), box_t9=lead(None))
        places(**quiet)
        self.assertEqual(who(), {'501': 'box/t1', '502': 'box/t2', '503': 'box/t2', '504': 'box/t1'}, 'silent for days')
        places(age=601, box_t9=lead(None))
        self.assertEqual(who(), {'501': 'box/t1', '502': 'box/t2', '503': 'box/t2', '504': 'box/t1'}, 'a machine that gives no answer frees nothing')
        places(**dict(quiet, box_t9=lead({'box/t1': {'502': 1}})))
        self.assertEqual(who(), {'501': 'box/t1', '502': 'box/t1', '503': 'box/t2', '504': 'box/t1'}, 'its lead gave it to another')
        known[next(iter(known))]['prs'].pop('503')
        self.assertEqual(who(), {'501': 'box/t1', '502': 'box/t1', '504': 'box/t1'}, 'merged or closed')
        places(box_t2=quiet['box_t2'], box_t9=lead(None))
        self.assertFalse(wq.owner_gone('501', known, root), 'its worker is there')
        self.assertEqual(who(), {}, 'its worker ended')
        self.assertEqual([wq.owner_gone(n, known, root) for n in ('501', '502', '503', '504', '505')], [True, False, False, False, False],
                         'only the one seen on its branch: a worker a lead told about 502 and 504 opened neither')
        places(box_t3=('worker', 'fix-504', 'another', 0, None))
        self.assertEqual(who(), {'504': 'box/t3'})
        places(box_t2=quiet['box_t2'])
        self.assertEqual((who(), wq.owner_gone('504', known, root), wq.owner_gone('501', known, root)), ({}, False, True), 'a folder named after it is not its branch')
        places(box_t1=('worker', 'x', 'feat/501', 190 * 60, None))
        self.assertEqual(who(), {}, 'a folder left over three hours ago starts no hold')
        with patch.object(wq, 'holders', return_value={'501': 'box/t1', '502': 'box/t2'}), patch.object(wq, 'pr_waits', return_value={}):
            rows = [dict(row('#502 page'), cwd=root, source_id='p/pr/502'), dict(row('finish #502'), cwd=root)]
            wq.hold_waiting(rows, root, prs)
            self.assertEqual([r.get('discovery_hold') for r in rows], [wq.HELD_PULL + 'box/t2', None], "a lead's own row is its word")
            with patch.object(wq, 'finish_line_holds', return_value={}):
                fresh = []
                eligible, added = wq.discover_event_work(fresh, root, 'p', 'work', prs, [], [], self.ts, (), [], {})
                self.assertEqual(sorted(a[:4] for a in added), ['#503', '#504'])
                old = [dict(row('#501 page 501'), cwd=root, project_root=root, project_key='p', source_id='p/pr/501', refilled=True)]
                wq.discover_event_work(old, root, 'p', 'work', prs, [], [], self.ts, (), [], {})
                self.assertEqual(old[0]['discovery_hold'], wq.HELD_PULL + 'box/t1')
        with patch.object(wq, 'pr_waits', return_value={}), patch.object(wq, 'holders', return_value={}):
            rows = rows[:1]
            wq.hold_waiting(rows, root, prs)
            self.assertIsNone(rows[0].get('discovery_hold'), 'it goes when the worker does')

    def test_a_lead_s_messages_name_the_pull_requests_of_a_worker(self):
        from datetime import datetime, timezone
        chat, now = self.state / 'lead.jsonl', 1798160000
        def line(text, ago=60, tool='command'):
            return json.dumps(dict(timestamp=datetime.fromtimestamp(now - ago, timezone.utc).isoformat().replace('+00:00', 'Z'), cwd='/w',
                                   message=dict(content=[dict(type='tool_use', input={tool: text})])))
        chat.write_text('\n'.join([
            line('hc send box/t1 "#501 is yours, #502 too; test 12345678 and #42"'), line("hc send box/t1 'go on with #501'"),
            line('hc send box/t2 "#503"', ago=86500), line('grep "hc send box/t3 #504" log'), '{torn "tool_use" hc send', line('hc send box/t4 #505', tool='description'),
            line('hc send t5 "$(cat <<\'E\'\nplease take #506\nE\n)"')]) + '\n')
        self.assertEqual({k: v for k, v in wq.told_in(chat, now).items() if v}, {'box/t1': {'501': 2, '502': 1}, 't5': {'506': 1}})

    def test_a_check_after_a_merge_is_the_lead_s_while_one_lives(self):
        check = dict(id='c', source='product', pr='41', state='open', item='production check of #41', next='read it')
        for lead, hold in (([dict(address='t9', name='after-merge')], wq.AFTER_MERGE_HOLD), ([dict(address='t9', name='x', labels=dict(area='after-merge'))], wq.AFTER_MERGE_HOLD),
                           ([dict(address='t9', name='after-merge', state='ended')], None), ([dict(address='t9', name='pr-checks', labels=dict(area='pr-checks'))], None), ([], None)):
            self.assertEqual(wq.starts_nobody(check, lead), hold, lead)
        self.assertIsNone(wq.starts_nobody(dict(check, source='request'), [dict(address='t9', name='after-merge')]))

    def test_a_merge_order_is_the_pull_requests_lead_s_while_one_lives(self):
        order = dict(id='o', source='decision', merge_order=True, pr='41', state='open', owner='t1', item='merge #41', next='carry out #41')
        for lead, hold in (([dict(address='t9', name='sub-orchestrator-pr-checks')], wq.ORDER_HOLD), ([dict(address='t9', name='after-merge')], None), ([], None)):
            self.assertEqual(wq.starts_nobody(order, lead), hold, lead)
        self.assertIsNone(wq.starts_nobody(dict(order, merge_order=False), [dict(address='t9', name='sub-orchestrator-pr-checks')]))

    def test_a_chat_s_last_commands_say_its_folder(self):
        home, stamp = self.state / 'home', lambda s: '2026-12-25T00:%02d:00.000Z' % s
        main, linked, clone = home / 'dev/app', home / 'work/fix-501', home / 'work/checks'
        for path in (main / '.git/worktrees/fix-501', linked, clone / '.git/refs', home / '.claude/projects/p', home / 'rules'):
            path.mkdir(parents=True)
        origin = '[core]\n\tbare = false\n[remote "origin"]\n\tfetch = +x\n\turl = git@example.com:o/%s.git\n'
        (main / '.git/config').write_text(origin % 'app')
        (main / '.git/HEAD').write_text('ref: refs/heads/main\n')
        (linked / '.git').write_text('gitdir: %s\n' % (main / '.git/worktrees/fix-501'))
        (main / '.git/worktrees/fix-501/HEAD').write_text('abc123\n')
        (clone / '.git/config').write_text(origin % 'app')
        (clone / '.git/HEAD').write_text('ref: refs/heads/feat/page\n')
        def chat(session, terminal, *calls, pid=os.getpid()):
            (home / 'rules' / (session + '.json')).write_text(json.dumps(dict(session=session, terminal=terminal, pid=pid, role='worker', files={})))
            (home / '.claude/projects/p' / (session + '.jsonl')).write_text('{}\n' + ''.join(json.dumps(dict(
                type='assistant', timestamp=stamp(at), cwd=str(main), message=dict(content=[dict(type='tool_use', input=given)]))) + '\n'
                for at, given in calls))
        run = lambda text: dict(command=text)
        chat('a', 't1', *[(1, run('cd %s && make' % clone))] * 9, (50, run('git -C "%s" log' % linked)), (51, run('ls')),
             (52, dict(file_path=str(linked / 'src/x.py'))), (53, run('cd %s' % clone)))
        chat('b', 't2', (5, run('cd %s && ls' % clone)))
        chat('c', 't3', (5, run('cd %s && ls' % main)))
        chat('gone', 't4', (5, run('cd %s && ls' % clone)), pid=2 ** 22 + 1)
        (home / 'rules/lead.json').write_text(json.dumps(dict(session='b', terminal='t8', pid=os.getpid(), role='worker', files={})))
        with patch('rules_reread.state', return_value=home / 'rules'), patch.object(wq, 'told_in', return_value={'t1': {'501': 2}}) as told:
            got = wq.working_on(home, {'t8': 'sub-orchestrator'})
        self.assertEqual((got['t8']['role'], got['t1']['role']), ('sub-orchestrator', 'worker'), 'a label given later beats the chat s own record')
        with patch('agent_roles._terminals', side_effect=lambda label: [dict(address=a) for a in {'role=reviewer': ['t3', 'box/t4']}.get(label, [])]):
            self.assertEqual(wq.seats_here(), {'t3': 'reviewer'})
        with patch('agent_roles._terminals', side_effect=SystemExit('no answer')):
            self.assertEqual(wq.seats_here(), {})
        self.assertEqual((got.pop('t8')['told'], told.call_count, 'told' in got['t1']), ({'t1': {'501': 2}}, 1, False), "only a lead's chat is read for it")
        self.assertEqual(sorted(got), ['t1', 't2', 't3'])
        self.assertEqual([got['t1'][k] for k in ('folder', 'repo', 'branch', 'head')], [str(linked), 'app', '', 'abc123'])
        self.assertEqual([got['t2'][k] for k in ('folder', 'repo', 'branch', 'head')], [str(clone), 'app', 'feat/page', ''])
        self.assertNotIn('folder', got['t3'], 'the main checkout is nobody\'s own folder')

    def test_a_worker_with_a_branch_name_of_its_own_holds_the_pull_request_it_builds_on(self):
        """31 Dec 2026, #3368: its worker had two commits on top in a folder and under a branch named for the task, and the queue called it free."""
        repo = self.state / 'last-steps'
        git = lambda *a: subprocess.run(['git', '-C', str(repo), '-c', 'user.name=x', '-c', 'user.email=x@example.test', *a], check=True, capture_output=True)
        repo.mkdir()
        git('init', '-q', '-b', 'last-steps')
        for name in ('main', 'feat/base', 'feat/page', None):
            git('commit', '-q', '--allow-empty', '-m', str(name))
            if name:
                git('update-ref', 'refs/remotes/origin/' + name, 'HEAD')
        self.assertEqual(wq.pushed_in(str(repo)), [], 'without a default branch nothing is said')
        git('symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/main')
        self.assertEqual(sorted(wq.pushed_in(str(repo))), ['feat/base', 'feat/page'])
        self.pr(501, headRefName='feat/page')
        place = lambda **more: dict(dict(at=self.ts, folder='/w/last-steps', repo='app', branch='last-steps', head='', builds_on=['feat/page', 'feat/base']), **more)
        known = wq.known_prs()
        self.assertEqual(wq.folder_work(place(), known), ('pr', '501'))
        self.assertEqual(wq.folder_work(place(builds_on=[]), known), ('branch', 'last-steps'))
        self.pr(502, headRefName='last-steps')
        self.assertEqual(wq.folder_work(place(), wq.known_prs()), ('pr', '502'), 'its own pull request comes first')

    def test_a_job_finds_its_pull_request_by_its_branch(self):
        self.pr(505, headRefName='feat/new-table')
        known = wq.known_prs()
        self.assertEqual(wq.job_pr(self.job('new table', brief='Branch: feat/new-table'), known), '505')
        self.assertEqual(wq.job_pr(dict(self.job('finish-505'), cwd='/x/dev/unknown'), known), '505', 'without a list its own word counts')

    def test_what_cannot_be_read_is_said(self):
        crew = self.crew(501)
        self.assertIn('the worker list is unread, so there may be more', wq.work_line(*self.work(None)))
        self.keep(age=700)
        self.assertIn('the pull request list is unread', wq.work_line(*self.work(crew)))

    def launch(self, terms, label='finish-505', more=(), path=None, **over):
        """One claimed row through cmd_launch: (exit code, what it printed, the arguments the worker got)."""
        import argparse
        claimed = self.job(label, state='running', decision_id='c1', started_at=self.ts, project_root=APP, **over)
        wq.write([claimed, *more], {})
        asked = []
        def start(request, *, placement, before_start):
            before_start()
            asked.append(request)
            return 0, {'address': 'box/t90'}
        with patch('worker_launch.launch', side_effect=start), patch('boundaries.origin', return_value='o'), \
                patch.object(wq, 'checkout_candidate', return_value=(APP, False)), patch.object(wq, 'pr_waits', return_value={}), \
                patch('sys.stdout', io.StringIO()) as out:
            rc = wq.cmd_launch(argparse.Namespace(claim='c1', terms=terms, path=path))
        return rc, out.getvalue(), asked

    def test_no_number_of_pull_requests_in_work_holds_a_start_and_the_log_keeps_the_number(self):
        self.pr(505, effect=5)
        for crew, count in ((self.crew(*range(601, 631)), 30), (None, None)):   # None: nobody could read the worker list
            for path in ('queue', None):
                rc, out, asked = self.launch(crew, path=path, more=[self.job('tidy')])
                self.assertEqual((rc, len(asked)), (0, 1), out)
                got = asked[0].placement_evidence
                self.assertEqual((got['prs_in_work'], got['in_value_order'], got['past_queue']), (count, True, None))
                self.assertIn('expects +5 buyers a week', got['value'])
        self.assertEqual(self.log('start-refused'), [])
        self.pr(506, effect=-90)
        got = self.launch(crew, more=[self.job('finish-506')])[2][0].placement_evidence
        self.assertIs(got['in_value_order'], False, 'the log says that more value was waiting')

    # --- a start by name
    def by_name(self, label, rows=(), reason=None, terms=(), **job):
        wq.write(list(rows), {})
        return wq.start_by_name(dict(dict(label=label, name=label, brief='Finish it.', cwd=APP, priority=None), **job), list(terms), reason)

    def test_a_start_by_name_goes_and_says_what_is_worth_more(self):
        crew = self.crew(*range(601, 631))
        self.pr(505, effect=-40)
        self.pr(506, effect=3)
        evidence, reason, note = self.by_name('finish-505', [self.job('finish-506')], terms=crew)
        self.assertEqual((evidence['in_value_order'], evidence['prs_in_work'], reason, note), (True, 30, None, ''))
        evidence, reason, note = self.by_name('finish-506', [self.job('finish-505')], terms=crew)
        self.assertFalse(evidence['in_value_order'])
        self.assertRegex(note, '"finish-505" waits and is worth more .loses 40 buyers a week.*; this one: expects .3 buyers')
        evidence, reason, note = self.by_name('finish-506', [self.job('finish-505')], 'he waits for it on the phone', terms=crew)
        self.assertEqual((evidence['past_queue'], evidence['in_value_order'], note), ('he waits for it on the phone', False, ''), 'any reason in words will do')
        self.assertEqual(self.log('start-refused'), [])

    def test_what_is_not_more_value_that_waits(self):
        self.pr(505, effect=-40)
        self.pr(506, effect=3)
        better = self.job('finish-505')
        for held in (dict(better, discovery_hold='waits for his answer'), dict(better, state='waiting-human'), dict(better, state='paused', worker='box/t1'),
                     dict(self.job('hot', priority='live'), cwd='/x/dev/other'), dict(better, owner='box/t3')):
            self.assertEqual(self.by_name('finish-506', [held])[2], '', held)
        self.assertEqual(self.by_name('new-page', [self.job('old page', at=self.ts - 9 * 86400)], brief='Branch: feat/new-page')[2], '',
                         'worth the same, only older')

    def test_a_refused_start_keeps_its_reason_and_its_place(self):
        with patch.object(wq, 'project_key', return_value='key'):
            job = dict(self.job('finish-506'), cwd=str(self.state), asked_by='t5', not_started='x')
            wq.write([], {})
            wq.enqueue_busy_launch(dict(job, past_queue=None))
            self.assertFalse(wq.alloc.read_parked()[0].get('past_queue'))
            wq.enqueue_busy_launch(dict(job, past_queue='money-fault'))
        kept = wq.alloc.read_parked()
        self.assertEqual([(r['past_queue'], r['priority'], r['state']) for r in kept], [('money-fault', 'live', 'queued')])

    def test_the_measures_come_from_the_log(self):
        wq.alloc.log_rows([dict(t='placement', phase='started', prs_in_work=n, in_value_order=o, past_queue=r)
                           for n, o, r in ((2, True, None), (3, False, 'deadline'), (3, None, None), (4, True, None))]
                          + [dict(t='placement', phase='started'), dict(t='start-refused', kind='order'), dict(t='start-refused', kind='heavy-cap')])
        with patch('sys.stdout', io.StringIO()) as out:
            self.assertEqual(wq.main(['starts', '--counts']), 0)
        for words in ('in value order: 2 of 3, 66%', 'at a start: 2: 1, 3: 2, 4: 1', 'by reason: deadline: 1; refused: heavy-cap: 1, order: 1'):
            self.assertIn(words, out.getvalue())

    def test_an_unread_fleet_is_not_an_empty_one(self):
        with patch.object(wq.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '')):
            self.assertIsNone(wq.agent_terminals(unread=None))
            self.assertEqual(wq.agent_terminals(), [])
        with patch.object(wq.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"terminals": []}')):
            self.assertEqual(wq.agent_terminals(unread=None), [])
        term = dict(address='t1', name='x')
        with patch.object(wq.alloc, 'run_hc', return_value=subprocess.CompletedProcess([], 0, json.dumps(dict(term, labels={}, records=[{'state': 'working'}])))):
            wq.terminal_labels(term)
        self.assertTrue(wq.at_work(dict(term, status='done')))


class TaskCounts(unittest.TestCase):
    """Each count has a case that raises it and a control that does not; what no log holds is never a 0."""

    def setUp(self):
        self.ts = 1_798_000_000
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.log, self.ledger = self.dir / 'log.jsonl', self.dir / '.context/obligations.jsonl'
        self.ledger.parent.mkdir()
        self.log.write_text('')
        self.ledger.write_text('')
        p = patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(self.log), AGENT_ROLE_STATE_DIR=str(self.dir / 'marks'))
        p.start()
        self.addCleanup(p.stop)

    def at(self, minutes_ago):
        return wq.time.strftime('%Y-%m-%dT%H:%M:%SZ', wq.time.gmtime(self.ts - minutes_ago * 60))

    def write(self, *events):
        self.log.write_text('not json "cap"\n' + ''.join(json.dumps(dict(t=t, at=self.at(ago), **more)) + '\n' for t, ago, more in events))

    def counts(self, *events, **more):
        self.write(*events)
        return wq.task_counts(ts=self.ts, **dict(dict(launched={}, promises=[]), **more))

    def run_of(self, label, claim, start, end=None, kind='queue-requeued', **more):
        out = [('queue-started', start, dict(label=label, decision_id=claim, worker='box/' + claim))]
        return out + ([(kind, end, dict(label=label, decision_id=claim, worker='box/' + claim, **more))] if end is not None else [])

    def test_a_start_without_a_report_is_false_and_its_stop_has_the_logged_reason(self):
        got = self.counts(*self.run_of('fix-501', 'aa', 90, 60, reason='no live worker (box/aa ended)'),
                          *self.run_of('fix-502', 'bb', 90, 60, 'queue-report', status='done', actual_s=60),
                          *self.run_of('fix-503', 'cc', 90, 60, 'queue-retired', reason='PR #503 merged'),
                          *self.run_of('fix-504', 'dd', 90, 60, 'queue-retired', reason='replaced by another plan'),
                          *self.run_of('fix-505', 'ee', 90, 60, 'queue-report', status='blocked', actual_s=60),
                          *self.run_of('fix-506', 'ff', 3000, 2000, reason='no live worker'),
                          ('queue-requeued', 50, dict(label='fix-507', decision_id='gg', reason='held: no room')),
                          *self.run_of('fix-508', 'hh', 90))['tasks']
        self.assertEqual({k: (t['false_starts'], t['stopped']) for k, t in got.items() if t['false_starts'] or t['stopped']},
                         {'#501': (1, ['no live worker (box/aa ended)']), '#504': (1, ['replaced by another plan']),
                          '#505': (0, ['its worker reported it blocked'])})
        self.assertNotIn('#506', got, 'an event before the window counted')

    def test_a_late_report_makes_no_false_start(self):
        got = self.counts(*self.run_of('fix-501', 'aa', 90, 60, reason='no live worker'),
                          ('queue-report', 55, dict(label='fix-501', decision_id='aa', worker='box/aa', status='done', actual_s=60)))['tasks']['#501']
        self.assertEqual((got['false_starts'], got['stopped']), (0, []))

    def test_work_started_again_after_done_or_ready_is_rework(self):
        got = self.counts(*self.run_of('Repair prerequisites for #501', 'aa', 90, 60, 'queue-report', status='ready', actual_s=60),
                          *self.run_of('finish-501', 'bb', 30),
                          *self.run_of('fix-502', 'cc', 90, 60, reason='no live worker'), *self.run_of('fix-502', 'dd', 30),
                          *self.run_of('fix-503', 'ee', 90, 60, 'queue-report', status='done', actual_s=60),
                          *self.run_of('fix-504', 'ff', 90, 60, 'queue-report', status='blocked', actual_s=60), *self.run_of('fix-504', 'gg', 30))['tasks']
        self.assertEqual({k: t['rework'] for k, t in got.items()}, {'#501': 1, '#502': 0, '#503': 0, '#504': 0})

    def test_minutes_over_need_an_expected_finish(self):
        def launch(n):
            return ('placement', 90, dict(phase='started', launch_id=str(n), finish_s=600))
        claims = {n: '%d' % n * 32 for n in (1, 2, 3)}
        got = self.counts(*[e for n, s in ((1, 1500), (2, 300), (3, 900)) for e in self.run_of('fix-50%d' % n, claims[n], 90, 60, 'queue-report', status='done', actual_s=s)],
                          launch(1), launch(2), launched={str(n): ('fix-50%d-%s' % (n, claims[n][:10]), None) for n in (1, 2)})
        self.assertEqual({k: t['over_min'] for k, t in got['tasks'].items()}, {'#501': 15, '#502': 0, '#503': None})
        self.assertEqual({t['starts'] for t in got['tasks'].values()}, {1}, 'one launch counted twice')
        self.assertIn('the expected finish of 1 reported tasks', got['missing'])
        promise = lambda pr, due: dict(step='promise', key=str(pr), time=self.ts - 9000, due=self.ts - due * 60)
        got = self.counts(promises=[promise(601, 100), promise(601, 70), promise(602, 50), promise(603, 40)], landed={'601': self.ts - 3600, '602': self.ts - 3600})
        self.assertEqual({k: t['over_min'] for k, t in got['tasks'].items()}, {'#601': 40, '#602': 0}, 'the first promise counts')
        self.assertIn('when 1 promised pull requests landed', got['missing'])

    def test_minutes_waited_run_from_the_queue_to_the_start(self):
        pick = lambda label, ago: ('rebalance-decision', ago, dict(label=label, to=None))
        self.assertTrue(json.dumps(dict(t='rebalance-decision', at='x')).startswith('{"t": "rebalance-decision", "at": "'))
        got = self.counts(pick('fix-505', 3000), ('queue-reconcile-result', 90, dict(added=['fix-501'])), pick('fix-502', 80), pick('fix-502', 50),
                          *self.run_of('fix-501', 'aa', 60), *self.run_of('fix-503', 'bb', 60), pick('fix-504', 40),
                          ('queue-retired', 30, dict(label='fix-504', decision_id=None, reason='obligation closed')), pick('fix-505', 5))
        self.assertEqual({k: t['waited_min'] for k, t in got['tasks'].items()}, {'#501': 30, '#502': 30, '#503': None, '#505': 0})
        self.assertIn('when 1 started tasks joined the queue', got['missing'])

    def test_a_start_by_hand_counts_and_its_end_is_not_logged(self):
        got = self.counts(('placement', 60, dict(phase='started', launch_id='x', finish_s=60)), ('placement', 50, {}), launched={'x': ('merge-501', 'box/t9')})
        self.assertEqual((got['tasks']['#501']['starts'], got['tasks']['#501']['over_min']), (1, None))
        self.assertIn('how 1 starts by hand ended', got['missing'])

    def test_the_most_agents_at_once_on_a_machine(self):
        cap = lambda name, agents, ago=60: ('cap', ago, dict(machine=name, agents=agents))
        got = self.counts(cap('a', 5), cap('a', 2), cap('b', 4), cap('c', 9, 3000))
        self.assertEqual(got['machines'], {'a': 5, 'b': 4})

    def test_a_role_shows_its_open_work_and_its_answer_times(self):
        def r(t, i, ago, **more):
            return dict(t=t, id=i, ts=self.ts - ago * 60, **more)
        sent = lambda i, ago, owner='t2': r('open', i, ago, source='handoff', owner=owner, session='s2', **{'from': 't3 checks'})
        rows = [sent('old', 5000), sent('a', 100), sent('a', 99), sent('b', 95), r('block', 'b', 90, owner='t3'), r('close', 'a', 60), r('close', 'b', 50), r('close', 'old', 49),
                sent('c', 80, 't3'), r('close', 'c', 79, evidence='settled by its pull request since it was written: x'),
                sent('d', 45, 't3'), sent('e', 10, 't3'), r('open', 'f', 5, source='after-merge', owner='t3', pr='501', landed_at=7.0)]
        self.ledger.write_text('not json\n' + ''.join(json.dumps(x) + '\n' for x in rows))
        (self.dir / 'marks').mkdir()
        (self.dir / 'marks' / 's2').write_text('orchestrator')
        roles, landed, missing = wq.role_counts(ts=self.ts, ledgers=[str(self.ledger)])
        self.assertEqual(roles['t2 orchestrator'], dict(most_open=2, messages=2, unanswered=0, median_min=22.5, slowest_min=40.0, slow=1))
        self.assertEqual(roles['t3 checks'], dict(most_open=3, messages=2, unanswered=2, median_min=None, slowest_min=None, slow=1))
        self.assertEqual((landed, missing), ({'501': 7.0}, []))
        self.assertEqual(len(wq.role_counts(ts=self.ts, ledgers=[])[2]), 1)

    def shown(self, *argv, ledgers=None):
        import obligations
        with patch.dict(os.environ, WORK_QUEUE_NOW=str(self.ts)), \
                patch.object(obligations, 'store_roots', return_value=[Path(p).parent.parent for p in ledgers or []]), \
                patch.object(wq, 'launch_names', return_value={}), patch('finish_time.step_rows', return_value=[]), patch('sys.stdout', io.StringIO()) as out:
            self.assertEqual(wq.main(['starts', *argv]), 0)
        return out.getvalue()

    def test_the_worst_task_comes_first_and_the_totals_join_the_trial(self):
        self.write(*self.run_of('fix-502', 'bb', 90), ('queue-reconcile-result', 90, dict(added=['fix-503'])), ('rebalance-decision', 10, dict(label='fix-503', to=None)),
                   *self.run_of('fix-501', 'aa', 90, 60, reason='no live worker'))
        text = self.shown('--tasks')
        self.assertTrue(text.startswith('#501: 1 started, 1 false start, 0 min waited; stopped: no live worker\n#503: 80 min waited\n#502: 1 started'), text)
        for words in ('2 starts, 1 false starts, 1 stopped, 0 started again', 'over the expected finish: not logged; waited before the start: 80 min',
                      'messages that waited over 30 min for an answer: not logged', 'not logged: messages between agents'):
            self.assertIn(words, text)
        self.assertIn('in value order', self.shown('--counts'))
        self.assertIn('2 starts, 1 false starts', self.shown('--counts'))
        self.assertEqual(json.loads(self.shown('--counts', '--json'))['tasks']['false_starts'], 1)
        self.assertEqual(json.loads(self.shown('--tasks', '--json', '--hours', '0.1'))['totals']['false_starts'], 0)

    def test_an_unreadable_log_is_unread_and_never_0(self):
        self.log.unlink()
        for flag in ('--tasks', '--counts'):
            text = self.shown(flag, ledgers=[str(self.dir / 'gone/.context/obligations.jsonl')])
            self.assertIn('unread starts, unread false starts, unread stopped', text)
            self.assertIn('for an answer: unread', text)
            self.assertNotRegex(text, r'\b0 ')
        self.assertIsNone(json.loads(self.shown('--tasks', '--json'))['totals']['false_starts'])


if __name__ == '__main__':
    unittest.main()
