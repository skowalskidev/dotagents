#!/usr/bin/env python3
"""Tests for bin/session_park.py: who is parked, oldest idle first, the measured verdict and the tune."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_park as park  # noqa: E402

NOW = 10_000_000_000.0
MIN = 60_000


def term(address, status='done', agent='claude-code', where='Task / 1'):
    return {'address': address, 'agent': agent, 'status': status, 'where': where, 'cwd': '/w/' + address}


def detail(address, idle_min, pid, status='done'):
    return {'status': {'state': status}, 'status_ms': NOW - idle_min * MIN,
            'foreground': {'pid': pid, 'cwd': '/w/' + address}}


def setUpModule():
    """A restart recorded on the machine that runs this must not add a call to the ones counted here."""
    import session_rotate
    nobody = mock.patch.object(session_rotate, "latest", return_value={})
    nobody.start()
    unittest.addModuleCleanup(nobody.stop)


class Holds(unittest.TestCase):
    def test_every_held_lease_is_read_from_the_real_gate(self):
        """30 Dec 2026: the gate's fixed list of slots went, and parking said "capacity state unreadable" for every session."""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, LOCAL_CAPACITY_ROOT=tmp + '/capacity'):
            spec = park.importlib.util.spec_from_file_location('gate_here', park.HERE / 'local-capacity.py')
            gate = park.importlib.util.module_from_spec(spec)
            spec.loader.exec_module(gate)
            root = gate.root_path(tmp + '/capacity')
            gate.secure_root(root)
            with mock.patch.object(gate, 'slots', return_value=['a', 'b', 'c']), \
                    mock.patch.object(gate, 'read_state', side_effect=lambda root, slot: {'pid': ord(slot)}), \
                    mock.patch.object(park.importlib.util, 'module_from_spec', return_value=gate), \
                    mock.patch.object(type(spec.loader), 'exec_module'):
                self.assertEqual(park.capacity_holds(), ({97, 98, 99}, set()))


class Candidates(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(park, 'descendants', side_effect=lambda pid: [pid + 1])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_parks_done_and_idle_sessions_oldest_first_and_keeps_the_rest_with_a_reason(self):
        terms = [term('t1', where='Orchestrator / 1'), term('t2'), term('t3', status='idle', agent='codex'),
                 term('t4', status='working'), term('t5'), term('t6'), term('t7'), term('t8'),
                 term('box/t9'), term('t10', agent='zsh')]
        details = {'t1': detail('t1', 300, 10), 't2': detail('t2', 45, 20), 't3': detail('t3', 120, 30, 'idle'),
                   't4': detail('t4', 300, 40, 'working'), 't5': detail('t5', 10, 50), 't6': detail('t6', 90, 60),
                   't7': detail('t7', 90, 70), 't8': detail('t8', 90, 80)}
        holds = ({71}, {'/w/t8'})   # t7's claude child holds a heavy lease; t8's workspace holds a stack
        rows, kept = park.candidates(terms, details, holds, own_pids=[61], now_ms=NOW, idle_min=30)
        self.assertEqual([r['address'] for r in rows], ['t3', 't2'])
        self.assertIn('Orchestrator', kept['t1'])
        self.assertEqual(kept['t4'], 'status working')
        self.assertIn('under 30', kept['t5'])
        self.assertEqual(kept['t6'], 'this session')
        self.assertIn('holds', kept['t7'])
        self.assertIn('holds', kept['t8'])
        self.assertNotIn('box/t9', kept)  # remote: parked by its own machine
        self.assertNotIn('t10', kept)

    def test_unreadable_capacity_state_parks_nothing(self):
        with mock.patch.object(park, 'hc_json', return_value={'terminals': []}), \
             mock.patch.object(park, 'capacity_holds', side_effect=ValueError('bad')):
            with self.assertRaises(RuntimeError):
                park.gather()


class LoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / 'parked.jsonl'
        self.thresholds = Path(self.tmp.name) / 'thresholds.json'
        quiet = mock.patch.object(park, 'pressure_reason', return_value='')  # the host's real load never decides
        quiet.start()
        self.addCleanup(quiet.stop)
        env = mock.patch.dict(os.environ, {'AGENT_PARK_LEDGER': str(self.ledger), 'AGENT_PARK_SETTLE_S': '0',
                                           'AGENT_RESUME_NOTES': str(Path(self.tmp.name) / 'park-notes')})
        env.start()
        self.addCleanup(env.stop)

    def test_verdict_keeps_on_freed_memory_or_halved_paging_and_reverts_otherwise(self):
        before = {'free_gib': 7.5, 'swap_io_mib_s': 10.0}
        self.assertEqual(park.verdict(before, {'free_gib': 10.0, 'swap_io_mib_s': 9.0}, 12), ('keep', 2.5))
        self.assertEqual(park.verdict(before, {'free_gib': 7.5, 'swap_io_mib_s': 4.0}, 4)[0], 'keep')
        self.assertEqual(park.verdict(before, {'free_gib': 7.6, 'swap_io_mib_s': 9.0}, 4)[0], 'revert')

    def run_auto(self, before, after, rows, args=None):
        readings = iter([before, after])
        with mock.patch.object(park, 'memory_reading', side_effect=lambda: next(readings)), \
             mock.patch.object(park, 'gather', return_value=(rows, {})), \
             mock.patch.object(park, 'claude_session', return_value=('sid-1', '/w/t2')), \
             mock.patch.object(park.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run, \
             mock.patch.object(park.orchestrator_log, 'THRESHOLDS', str(self.thresholds)), \
             mock.patch.object(park.machine_allocator, 'agents_home', return_value=Path(self.tmp.name)):
            park.set_threshold_path = str(self.thresholds)
            with mock.patch.object(park.orchestrator_log, 'set_threshold',
                                   side_effect=lambda k, v, e: park.orchestrator_log.__dict__['set_threshold'].__wrapped__(k, v, e, str(self.thresholds))
                                   if hasattr(park.orchestrator_log.set_threshold, '__wrapped__') else
                                   self.tune.append((k, v, e))):
                self.tune = []
                code = park.cmd_auto(args)
        return code, run

    def test_load_only_pressure_also_parks(self):
        row = {'address': 't2', 'where': 'Task / 1', 'cwd': '/w/t2', 'idle_s': 3600, 'agent': 'claude-code', 'tree': [5]}
        with mock.patch.object(park, 'pressure_reason', return_value='load 3.1 per core at or over 1.5'):
            code, run = self.run_auto({'swap_io_mib_s': 0.0, 'free_gib': 9}, {'swap_io_mib_s': 0.0, 'free_gib': 9.5}, [row])
        self.assertEqual(run.call_args_list[0].args[0], ['hc', 'kill', 't2'])

    def test_no_pressure_parks_nothing(self):
        code, run = self.run_auto({'swap_io_mib_s': 0.0, 'free_gib': 9}, None, [{'address': 't2'}])
        self.assertEqual(code, 0)
        run.assert_not_called()

    def test_a_step_without_room_parks_an_idle_chat_before_any_line_is_passed(self):
        row = {'address': 't2', 'where': 'Task / 1', 'cwd': '/w/t2', 'idle_s': 3600, 'agent': 'claude-code', 'tree': [5]}
        calm = {'swap_io_mib_s': 0.0, 'free_gib': 9}
        with mock.patch.object(park, 'pressure_reason', return_value=''):
            _, run = self.run_auto(calm, calm, [row], mock.Mock(room=True))
        self.assertEqual(run.call_args_list[0].args[0], ['hc', 'kill', 't2'])
        self.assertEqual(self.tune, [], 'each step without room doubled the idle bar, until nothing was parked any more')

    def test_pressure_parks_records_resume_and_keeps_when_memory_returns(self):
        row = {'address': 't2', 'where': 'Task / 1', 'cwd': '/w/t2', 'idle_s': 3600, 'agent': 'claude-code', 'tree': [5]}
        code, run = self.run_auto({'swap_io_mib_s': 10.0, 'free_gib': 7.5}, {'swap_io_mib_s': 1.0, 'free_gib': 8.5}, [row])
        self.assertEqual(run.call_args_list[0].args[0], ['hc', 'kill', 't2'])
        lines = [json.loads(l) for l in self.ledger.read_text().splitlines()]
        self.assertEqual(lines[0]['resume'], 'cd /w/t2 && claude --resume sid-1')
        self.assertEqual(lines[-1]['verdict'], 'keep')
        self.assertEqual(self.tune, [])
        with mock.patch.object(park, 'ledger_path', return_value=self.ledger):
            self.assertEqual(park.cmd_resume(mock.Mock(terminal='t2')), 0)
            self.assertEqual(park.parked_rows(), {})

    def test_a_park_that_frees_nothing_is_reverted_by_raising_the_idle_bar(self):
        row = {'address': 't2', 'where': 'Task / 1', 'cwd': '/w/t2', 'idle_s': 3600, 'agent': 'claude-code', 'tree': [5]}
        self.run_auto({'swap_io_mib_s': 10.0, 'free_gib': 7.5}, {'swap_io_mib_s': 9.5, 'free_gib': 7.5}, [row])
        self.assertEqual([(k, v) for k, v, _ in self.tune], [('park_idle_min', 60)])


class ParkWithItem(unittest.TestCase):
    def test_park_writes_a_resume_note_and_a_waiting_queue_row_then_kills(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / 'wt'
            cwd.mkdir()
            queue = Path(tmp) / 'parked.json'
            queue.write_text('[]')
            row = {'address': 't7', 'where': 'pr-2432 push', 'cwd': str(cwd), 'idle_s': 7200, 'agent': 'codex',
                   'tree': [], 'item': 'PR #2432 is open; this terminal is its resume point', 'session': 'sess-7',
                   'parent': 'mac/t1'}
            queue.write_text(json.dumps([{'label': 'resume old', 'kind': 'resume', 'at': 1.0},
                                         {'label': 'other work', 'state': 'queued', 'at': 1.0}]))
            os.environ['AGENT_RESUME_NOTES'] = str(Path(tmp) / 'notes')
            self.addCleanup(os.environ.pop, 'AGENT_RESUME_NOTES', None)
            killed = mock.Mock(returncode=0)
            with mock.patch.object(park.subprocess, 'run', return_value=killed) as run, \
                    mock.patch.object(park.machine_allocator, 'parked_path', return_value=queue), \
                    mock.patch.object(park.machine_allocator, 'read_parked',
                                      side_effect=lambda: json.loads(queue.read_text())):
                out = park.park([row], path=Path(tmp) / 'ledger.jsonl')
            self.assertEqual(run.call_args_list[0].args[0], ['hc', 'kill', 't7'])
            send, label = run.call_args_list[1].args[0], run.call_args_list[2].args[0]
            self.assertEqual(send[:3], ['hc', 'send', 'mac/t1'])
            for want in ('was parked by cleanup: PR #2432 is open', 'codex resume sess-7', 'not a crash'):
                self.assertIn(want, send[3])
            self.assertEqual(label[:3], ['hc', 'label', 't7'])
            for want in ('cleanup.ended=parked', 'cleanup.why=' + row['item'], 'where=parked by cleanup',
                         'cleanup.note=' + str(Path(tmp) / 'notes' / 't7-sess-7.md')):
                self.assertIn(want, label)
            self.assertNotIn('cleanup.told=no', label, 'its parent has the message')
            with mock.patch.object(park.subprocess, 'run', return_value=mock.Mock(returncode=1)) as run:
                park.mark_ended('t7', 'parked', 'x', parent='mac/t1')
            self.assertIn('cleanup.told=no', run.call_args.args[0], 'an unreached parent is left to the home pass')
            note = Path(tmp) / 'notes' / 't7-sess-7.md'
            self.assertTrue(note.is_file())
            self.assertIn('PR #2432 is open', note.read_text())
            self.assertIn("codex resume sess-7", note.read_text(), 'the exact conversation, never --last')
            self.assertFalse((cwd / '.context').exists(), 'no note inside the repo')
            rows = json.loads(queue.read_text())
            self.assertEqual([(r.get('state'), r.get('on'), r.get('kind')) for r in rows],
                             [('queued', None, None), ('waiting-parent', row['item'], 'resume')],
                             'a resume row past the 30-day transcript window goes; other work stays')
            self.assertEqual(rows[1]['owner'], 'mac/t1', 'its parent resumes it, never a person')
            self.assertEqual(out[0]['note'], str(note))

    def test_a_failed_kill_leaves_no_queue_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / 'parked.json'
            queue.write_text('[]')
            row = {'address': 't8', 'where': '', 'cwd': tmp, 'idle_s': 7200, 'agent': 'codex', 'tree': [],
                   'item': 'has an open obligation'}
            with mock.patch.object(park.subprocess, 'run', return_value=mock.Mock(returncode=1)), \
                    mock.patch.object(park.machine_allocator, 'parked_path', return_value=queue):
                os.environ['AGENT_RESUME_NOTES'] = str(Path(tmp) / 'notes')
                self.assertEqual(park.park([row], path=Path(tmp) / 'ledger.jsonl'), [])
                os.environ.pop('AGENT_RESUME_NOTES')
            self.assertEqual(json.loads(queue.read_text()), [])
            self.assertEqual(list((Path(tmp) / 'notes').glob('*')), [], 'a failed kill leaves no note')

    def test_a_failed_queue_write_or_a_resumed_turn_kills_nothing_and_leaves_no_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ['AGENT_RESUME_NOTES'] = str(Path(tmp) / 'notes')
            self.addCleanup(os.environ.pop, 'AGENT_RESUME_NOTES', None)
            row = {'address': 't9', 'where': '', 'cwd': tmp, 'idle_s': 7200, 'agent': 'codex', 'tree': [],
                   'item': 'has an open obligation', 'session': 's9', 'status_ms': 1000}
            with mock.patch.object(park.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run, \
                    mock.patch.object(park, 'queue_row', return_value=False):
                self.assertEqual(park.park([row], path=Path(tmp) / 'l.jsonl'), [])
            run.assert_not_called()
            with mock.patch.object(park.subprocess, 'run', return_value=mock.Mock(returncode=0)) as run, \
                    mock.patch.object(park, 'queue_row', return_value=True) as q, \
                    mock.patch.object(park, 'hc_json', return_value={'status': {'state': 'blocked'}, 'status_ms': 2000}):
                self.assertEqual(park.park([row], path=Path(tmp) / 'l.jsonl'), [])
            run.assert_not_called()
            self.assertTrue(q.call_args.kwargs.get('remove'), 'the queue row is taken back')
            self.assertEqual(list((Path(tmp) / 'notes').glob('*')), [])

    def test_reviewer_by_name_and_walk_owner_by_label_are_never_candidates(self):
        terms = [term('t1', where='Task / 1'), term('t2', where='Task / 2')]
        details = {'t1': dict(detail('t1', 300, 10), name='Reviewer'),
                   't2': dict(detail('t2', 300, 20), labels={'queue.role': 'walk'})}
        with mock.patch.object(park, 'descendants', return_value=[]):
            rows, kept = park.candidates(terms, details, (set(), set()), [], NOW, 30)
        self.assertEqual(rows, [])
        self.assertIn('role', kept['t1'])
        self.assertEqual(kept['t2'], 'walk owner')

    def test_a_child_in_the_reviewer_tab_is_a_worker_and_the_top_level_role_stays_protected(self):
        """A child inherits its parent's `where`; only the role label, name, pin or a top-level terminal protects
        (2026-12-21: two Reviewer children idle 90 h were never pressure-parked)."""
        self.assertEqual(park.protected_reason({'parent': 't14j'}, 'project / Reviewer'), '')
        self.assertIn('Reviewer', park.protected_reason({}, 'project / Reviewer'))
        self.assertIn('Orchestrator', park.protected_reason({}, 'Orchestrator / 1'))
        self.assertIn('Reviewer', park.protected_reason({'parent': 't1', 'labels': {'role': 'reviewer'}}, 'x / 1'))
        self.assertEqual(park.protected_reason({'labels': {'herdr.pinned': '1'}}), 'pinned terminal')
        terms = [term('t2', where='project / Reviewer')]
        details = {'t2': dict(detail('t2', 300, 20), parent='t14j')}
        with mock.patch.object(park, 'descendants', return_value=[]):
            rows, kept = park.candidates(terms, details, (set(), set()), [], NOW, 30)
        self.assertEqual([r['address'] for r in rows], ['t2'])

    def test_lowest_queue_priority_is_parked_first_then_longest_idle(self):
        terms = [term('t2'), term('t3'), term('t4')]
        details = {'t2': detail('t2', 300, 20), 't3': detail('t3', 60, 30), 't4': detail('t4', 90, 40)}
        with mock.patch.object(park, 'descendants', return_value=[]):
            rows, _ = park.candidates(terms, details, (set(), set()), [], NOW, 30,
                                      {'t2': 'high', 't3': 'low'})
        self.assertEqual([(r['address'], r['priority']) for r in rows],
                         [('t3', 'low'), ('t4', 'normal'), ('t2', 'high')])

    def test_pass_telemetry_counts_failed_parks_and_never_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'orch.jsonl'
            with mock.patch.object(park.orchestrator_log, 'log_path', return_value=str(log)):
                park.record_pass({'ended': ['t1'], 'parked': ['t2: x'], 'kept': {'t3': 'park failed', 't4': 'walk owner'}}, 2.34)
                row = json.loads(log.read_text().splitlines()[-1])
                with mock.patch.object(park.orchestrator_log, '_append', side_effect=OSError('disk full')):
                    park.record_pass({})  # must not raise
            self.assertEqual((row['t'], row['ended'], row['parked'], row['kept'], row['park_failed'], row['cpu_s']),
                             ('idle-agents', 1, 1, 2, 1, 2.3))

    def test_resume_command_quotes_the_folder(self):
        cmd = park.resume_command({'cwd': '/a b/c', 'agent': 'claude-code'}, 'abc')
        self.assertEqual(cmd, "cd '/a b/c' && claude --resume abc")


class OpenSteps(unittest.TestCase):
    def path(self, *events):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / 's.jsonl'
        path.write_text(''.join(json.dumps(e) + '\n' for e in events))
        return path

    def said(self, text):
        return {'type': 'user', 'message': {'role': 'user', 'content': text}}

    def ran(self, command):
        return {'type': 'assistant', 'message': {'role': 'assistant', 'content': [
            {'type': 'tool_use', 'name': 'Bash', 'input': {'command': command}}]}}

    def test_a_report_counts_until_someone_writes_back(self):
        brief, report = self.said('<hc from="t1">do it</hc>'), self.ran('hc send mac/t1 "PR #9 is green, may I merge?"')
        note = self.said('<task-notification>build done</task-notification>')
        for events, open_ in (((brief, report), True), ((brief, report, note), True),
                              ((brief, report, self.said('<hc from="t1">yes</hc>')), False),
                              ((brief, report, self.said('go on')), False), ((brief,), False),
                              ((brief, self.ran('hc send mac/t2 "hello"')), False),
                              ((brief, self.ran('hc send mac/t1 "done, preserved: abc, learned: s"')), False)):
            with self.subTest(events=len(events), open=open_):
                self.assertEqual(bool(park.unanswered_report([self.path(*events)], 'mac/t1')), open_)
        self.assertEqual(park.unanswered_report([self.path(brief, report)], None), '', 'no parent, nobody to answer')
        why = park.open_step('t7', {'parent': 'mac/t1'}, [self.path(brief, report)])
        self.assertIn('its report to mac/t1 is unanswered: PR #9 is green', why)

    def test_a_worker_with_its_own_pending_timers_is_kept(self):
        import datetime as dt
        now = dt.datetime.now()
        def stamp(days):
            return (now + dt.timedelta(days=days)).astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        def tool(name, data, days=-1, result=None):
            rows = [{'type': 'assistant', 'timestamp': stamp(days), 'message': {'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': 'call-' + name, 'name': name, 'input': data}]}}]
            if result:
                rows.append({'type': 'user', 'timestamp': stamp(days), 'message': {'role': 'user', 'content': [
                    {'type': 'tool_result', 'tool_use_id': 'call-' + name, 'content': result}]}})
            return rows
        soon, past = now + dt.timedelta(days=2), now - dt.timedelta(hours=12)
        once = lambda t: {'cron': '%d %d %d %d *' % (t.minute, t.hour, t.day, t.month), 'recurring': False, 'prompt': 'check it'}
        daily = {'cron': '7 9 * * *', 'recurring': True, 'prompt': 'daily check to 28 Dec'}
        made = 'Scheduled recurring job fd6dfffe (Every day). Next run: soon.'
        for name, events, kept in (
                ('daily', tool('CronCreate', daily, result=made), True),
                ('daily, expired', tool('CronCreate', daily, days=-31, result=made), False),
                ('daily, deleted', tool('CronCreate', daily, result=made) + tool('CronDelete', {'id': 'fd6dfffe'}), False),
                ('once, ahead', tool('CronCreate', once(soon), result='Scheduled one-shot task 193c4dc8'), True),
                ('once, ran', tool('CronCreate', once(past), result='Scheduled one-shot task 193c4dc8'), False),
                ('refused', tool('CronCreate', daily, result='Invalid cron'), False),
                ('wake ahead', tool('ScheduleWakeup', {'delaySeconds': 3600, 'prompt': 'go'}, days=0), True),
                ('wake past', tool('ScheduleWakeup', {'delaySeconds': 60, 'prompt': 'go'}), False)):
            with self.subTest(name):
                self.assertEqual(bool(park.pending_timers([self.path(*events)])), kept)
        why = park.open_step('t7', {}, [self.path(*tool('CronCreate', daily, result=made))])
        self.assertIn('has 1 timer(s) still to run: repeats "7 9 * * *": daily check to 28 Dec', why)

    def test_a_codex_report_counts_too(self):
        call = {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'shell',
                                                     'arguments': json.dumps({'command': 'hc send t1 "ready?"'})}}
        answer = {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user', 'content': [
            {'type': 'input_text', 'text': '<hc from="t1">yes</hc>'}]}}
        self.assertTrue(park.unanswered_report([self.path(call)], 'mac/t1'))
        self.assertFalse(park.unanswered_report([self.path(call, answer)], 'mac/t1'))

    def test_the_pressure_path_keeps_a_worker_with_an_open_step_or_an_unreadable_one(self):
        terms, details = [term('t1'), term('t2')], {'t1': detail('t1', 300, 10), 't2': detail('t2', 300, 20)}
        with mock.patch.object(park, 'descendants', return_value=[]):
            rows, kept = park.candidates(terms, details, (set(), set()), [], NOW, 30,
                                         steps=lambda a, _info, _cwd: 'its report is unanswered' if a == 't1' else '')
        self.assertEqual([r['address'] for r in rows], ['t2'])
        self.assertEqual(kept['t1'], 'its report is unanswered')
        with mock.patch.object(park, 'open_step', side_effect=OSError):
            self.assertIn('unreadable', park.local_step('t1', {'agent': 'codex'}, ''))


class Pressure(unittest.TestCase):
    def reason(self, load, os_name='linux'):
        machine = {'name': 'box', 'local': True, 'audit': {'os': os_name}}
        with mock.patch.object(park.machine_allocator, 'read_registry', return_value={'machines': [machine]}), \
                mock.patch.object(park.machine_allocator, 'probe_load', return_value=load), \
                mock.patch.object(park.machine_allocator, 'thrash_reason', return_value=None):
            return park.pressure_reason()

    def test_load_per_core_over_the_allocator_line_is_pressure(self):
        limit = park.machine_allocator.BUSY_LOAD_PER_CORE.get('linux', 1.0)
        self.assertIn('per core', self.reason({'load_per_core': limit + 0.5}))
        self.assertEqual(self.reason({'load_per_core': limit - 0.5}), '')

    def test_a_mac_whose_processor_is_idle_is_not_under_pressure(self):
        """It parked idle agents at a load of disk waits, beside a processor with half its time free."""
        high = {'load_per_core': 24.0}
        self.assertEqual(self.reason({**high, 'cpu_idle_percent': 53.0}, 'macos'), '')
        self.assertIn('per core', self.reason({**high, 'cpu_idle_percent': 2.0}, 'macos'))
        self.assertIn('per core', self.reason(high, 'macos'), 'an unread processor counted as idle')
        self.assertIn('per core', self.reason({**high, 'cpu_idle_percent': 53.0}), 'the allocator reads only macOS that way')

    def test_memory_thrash_is_pressure_and_an_unreadable_machine_is_not(self):
        machine = {'name': 'box', 'local': True, 'audit': {'os': 'macos'}}
        with mock.patch.object(park.machine_allocator, 'read_registry', return_value={'machines': [machine]}), \
                mock.patch.object(park.machine_allocator, 'probe_load', return_value={'load_per_core': 0.1}), \
                mock.patch.object(park.machine_allocator, 'thrash_reason', return_value='macOS memory pressure warn'):
            self.assertIn('memory pressure', park.pressure_reason())
        self.assertEqual(self.reason(None), '')


if __name__ == '__main__':
    unittest.main()
