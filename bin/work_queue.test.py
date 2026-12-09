#!/usr/bin/env python3
"""work_queue.py: a finishing worker gets the next fitting item at once; Mac-only items never go to the server; an
idle slot beside a fitting item is a finding with the fix applied; ready/blocked waits name a human-only step.
Replays 2026-12-10: remote workers sat at 'done' for hours while items were queued."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SOURCE = HERE / 'work_queue.py'
_T = Path(tempfile.mkdtemp())
os.environ.update(AGENT_MACHINE_REGISTRY=str(_T / 'machines.json'), AGENT_OBLIGATION_EVENTS=str(_T / 'ev.jsonl'))
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location('work_queue', SOURCE)
wq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wq)

MAC = {'name': 'mac', 'local': True, 'boundary': 'personal', 'audit': {'os': 'macos'}}
BOX = {'name': 'box', 'local': False, 'boundary': 'work', 'audit': {'os': 'linux'}}
MACHINES = {'mac': MAC, 'box': BOX}


def row(label, priority='normal', where='any', at=0, state='queued', owner=None, boundary=None):
    return {'label': label, 'state': state, 'priority': priority, 'machine': None, 'worker': None, 'at': at,
            'brief': 'Simon: "%s"' % label, 'owner': owner, 'where': where, 'boundary': boundary}


class FinishPullsNext(unittest.TestCase):
    def test_a_worker_finishing_with_two_queued_items_takes_the_higher_priority_one_and_leaves_the_other(self):
        rows = [row('pip tests', 'normal', at=1), row('#2036 last test', 'high', at=2),
                dict(row('#2032 timing', state='running'), worker='box/t3', to='box')]
        lines, rows, workers = wq.apply_report(rows, {}, 'box/t3', 'done', ts=1000, machines=MACHINES)
        self.assertTrue(lines[0].startswith('launch: #2036 last test (high) on box'), lines)
        self.assertIn('worker_launch.py --name 2036-last-test --on box', lines[0])
        states = {r['label']: r['state'] for r in rows}
        self.assertEqual(states, {'pip tests': 'queued', '#2036 last test': 'running'})  # the done row is gone
        self.assertEqual(workers, {})  # the slot is taken again
        lines, rows, workers = wq.apply_report(rows, workers, 'box/t5', 'done', ts=1100, machines=MACHINES)
        self.assertTrue(lines[0].startswith('launch: pip tests (normal) on box'), lines)

    def test_the_worker_s_own_follow_up_goes_to_it_before_higher_priority_work(self):
        rows = [row('#2040 other', 'high', at=1), row('#2036 fix round', 'normal', at=2, owner='box/t3')]
        _, line, rows, _ = wq.take_next(rows, {}, 'box', 'box/t3', ts=10, machines=MACHINES)
        self.assertTrue(line.startswith('send: #2036 fix round (normal) to its owner: hc send box/t3'), line)

    def test_mac_only_items_never_go_to_the_server_and_the_mac_takes_them(self):
        rows = [row('#1923 phone walk', 'high', where='mac', at=1), row('#2050 unit tests', 'low', at=2)]
        _, line, rows, _ = wq.take_next(rows, {}, 'box', 'box/t2', ts=10, machines=MACHINES)
        self.assertIn('#2050 unit tests', line)  # the high Mac-only walk is skipped on the Linux box
        _, line, rows, _ = wq.take_next(rows, {}, 'mac', 't7', ts=20, machines=MACHINES)
        self.assertTrue(line.startswith('launch: #1923 phone walk (high) on mac'), line)
        self.assertNotIn('--on', line)  # local machine: no --on

    def test_a_server_with_only_mac_items_left_records_its_slot_idle(self):
        rows = [row('#1923 phone walk', where='mac')]
        r, line, rows, workers = wq.take_next(rows, {}, 'box', 'box/t2', ts=10, machines=MACHINES)
        self.assertIsNone(r)
        self.assertEqual(workers['box/t2']['idle_since'], 10)


class IdleFinding(unittest.TestCase):
    def test_an_idle_slot_beside_a_fitting_item_is_a_finding_and_apply_hands_it_out(self):
        workers = {'box/t2': {'machine': 'box', 'idle_since': 0}}
        rows = [row('#1923 phone walk', where='mac')]
        found, _, _ = wq.findings(rows, workers, ts=20 * 60, machines=MACHINES)
        self.assertEqual(found, [])  # nothing it can take: not a finding
        rows.append(row('pip review', at=5))
        found, _, _ = wq.findings(rows, workers, ts=9 * 60, machines=MACHINES)
        self.assertEqual(found, [])  # under IDLE_MIN
        found, rows, workers = wq.findings(rows, workers, ts=12 * 60, machines=MACHINES, apply=True)
        self.assertEqual(len(found), 1)
        self.assertIn('IDLE: box/t2 on box for 12 min while "pip review"', found[0])
        self.assertIn('launch: pip review (normal) on box', found[0])
        self.assertEqual([r['state'] for r in rows if r['label'] == 'pip review'], ['running'])
        self.assertEqual(workers, {})

    def test_an_unlaunched_handout_and_an_unnamed_wait_are_findings(self):
        rows = [dict(row('a', state='running'), started_at=0, to='box'), dict(row('b', state='waiting-human'), on='')]
        found, _, _ = wq.findings(rows, {}, ts=11 * 60, machines=MACHINES)
        self.assertTrue(any(f.startswith('NOT LAUNCHED: a') for f in found), found)
        self.assertTrue(any(f.startswith('UNNAMED WAIT: b') for f in found), found)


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

    def test_cli_park_report_and_hook_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENT_MACHINE_REGISTRY=str(Path(tmp) / 'machines.json'),
                       AGENT_OBLIGATION_EVENTS=str(Path(tmp) / 'ev.jsonl'), CLAUDE_PROJECT_DIR=tmp)
            (Path(tmp) / 'machines.json').write_text(json.dumps({'machines': [MAC, BOX]}))
            alloc = [sys.executable, str(HERE / 'machine_allocator.py')]
            run = lambda *a: subprocess.run([sys.executable, str(SOURCE)] + list(a), capture_output=True,  # noqa: E731
                                            text=True, env=env)
            for label, where in (('#1923 phone walk', 'mac'), ('#2036 last test', 'any')):
                subprocess.run(alloc + ['park', '--label', label, '--state', 'queued', '--where', where,
                                        '--brief', 'Simon: "finish %s"' % label], check=True, env=env,
                               capture_output=True)
            bad = run('report', '--worker', 'box/t3', '--status', 'blocked')
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn('needs --on', bad.stderr)
            payload = {'hook_event_name': 'UserPromptSubmit', 'session_id': 's', 'cwd': tmp,
                       'prompt': '<hc from="box/t3">done, preserved: 0fddb7db0</hc>'}
            out = subprocess.run([sys.executable, str(SOURCE), 'hook'], input=json.dumps(payload),
                                 capture_output=True, text=True, env=env)
            self.assertIn('QUEUE NEXT (box/t3 done): launch: #2036 last test (normal) on box', out.stdout)
            parked = json.loads((Path(tmp) / 'parked.json').read_text())
            self.assertEqual({r['label']: r['state'] for r in parked},
                             {'#1923 phone walk': 'queued', '#2036 last test': 'running'})
            self.assertEqual(run('started', '--label', '#2036 last test', '--worker', 'box/t8').returncode, 0)
            check = run('check')
            self.assertEqual(check.returncode, 0, check.stdout)
            self.assertIn('queue: 1 queued, 1 running', check.stdout)


if __name__ == '__main__':
    unittest.main()
