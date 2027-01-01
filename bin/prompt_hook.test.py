#!/usr/bin/env python3
"""Exercise the prompt latency budget offline with disposable state and synthetic input."""
import contextlib
import fcntl
import hashlib
import json
import math
import os
os.environ['PR_STATUS_PRINTS'] = os.devnull  # a printed table of these tests never reaches the live check
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import prompt_hook
from reply_shape import CONTEXT
import transcript_index

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {
    "machine_allocator.py", "task-intake.sh", "intent-ledger.sh", "scheduled_tasks.py", "decision_ledger.py",
    "obligations.py", "stop_blocks.py", "work_queue.py", "supervisor.py", "repo_freshness.py",
    "agent_roles.py", "quota_resume.py",
    "worker_liveness.py",
}
MIB = 1024 * 1024


def wait_for_refresh(producer, payload, timeout=10):
    """Join the test-owned monitor through its existing lock, outside frontend timing."""
    lock = prompt_hook._directory(producer, payload, create=False) / "worker.lock"
    if not lock.is_file():
        return
    code = "import fcntl,sys\nwith open(sys.argv[1], 'rb') as lock: fcntl.flock(lock, fcntl.LOCK_EX)"
    subprocess.run([sys.executable, "-c", code, str(lock)], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout, check=True)


@contextlib.contextmanager
def cpu_load():
    deadline = time.monotonic() + 12
    code = "import sys,time\nend=float(sys.argv[1])\nwhile time.monotonic()<end: pass"
    jobs = []
    try:
        for _ in range(2):
            jobs.append(subprocess.Popen([sys.executable, "-c", code, str(deadline)],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL))
        yield
    finally:
        for job in jobs:
            if job.poll() is None:
                job.terminate()
            job.wait(timeout=2)


class PromptBudget(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(self.workers_ended)  # runs first: a detached worker writes until it lets go of its lock
        self.home = Path(temporary.name).resolve()
        self.project = self.home / "fixture"
        self.project.mkdir()
        env = {"HOME": str(self.home), "PATH": os.defpath,
               "CODEX_HOME": str(self.home / ".codex"), "PYTHONDONTWRITEBYTECODE": "1",
               "AGENT_PROMPT_STATE": str(self.home / "state")}
        scope = patch.dict(os.environ, env, clear=True)
        scope.start()
        self.addCleanup(scope.stop)
        self.payload = {"cwd": str(self.project), "session_id": "fixture", "hook_event_name": "UserPromptSubmit",
                        "prompt": "Synthetic prompt fixture."}

    def workers_ended(self, wait=10):
        """Every background worker this test started has ended; one that is left behind fails the test instead of its clean-up."""
        end, held = time.monotonic() + wait, list(self.home.rglob("worker.lock"))
        while held and time.monotonic() < end:
            free = [path for path in held if (fd := prompt_hook._locked(path)) is not None and os.close(fd) is None]
            held = [path for path in held if path not in free]
            time.sleep(.01 if held else 0)
        self.assertEqual([str(path.parent.name) for path in held], [], "a background worker outlived its test")

    def worker_transcript(self, task, *, admitted=True):
        path = self.home / '.claude/projects/fixture/fixture.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = dict(sessionId='fixture', timestamp='2026-12-16T18:15:00Z')
        frames = [dict(type='queue-operation', operation='enqueue', content=self.payload['prompt']),
                  dict(type='queue-operation', operation='dequeue')]
        if admitted:
            frames += [dict(type='user', message={'role': 'user', 'content': [{'type': 'text', 'text': task}]}),
                       dict(type='user', message={'role': 'user', 'content': 'second task'})]
        path.write_text(''.join(json.dumps({**meta, **frame}) + '\n' for frame in frames))
        self.payload['transcript_path'] = str(path)
        return path

    def test_first_worker_prompt_receipt_and_unavailable_log(self):
        digest = hashlib.sha256(self.payload['prompt'].encode()).hexdigest()
        transcript = self.worker_transcript(self.payload['prompt'])
        self.payload['prompt'] = 'second task'
        path = self.home / 'orchestrator-log.jsonl'
        with patch.dict(os.environ, AGENT_CLAUDE_FIRST_TASK='a' * 32 + ':' + digest,
                        AGENT_DELEGATED_WORKER='1', AGENT_ORCHESTRATOR_LOG=str(path)):
            prompt_hook.publish_first_worker_prompt(self.payload)
            prompt_hook.publish_first_worker_prompt(self.payload)
            with patch.dict(os.environ, AGENT_CLAUDE_FIRST_TASK='b' * 32 + ':' + digest):
                self.payload['prompt'] = 'Synthetic prompt fixture.'
                self.worker_transcript('wrong first prompt')
                prompt_hook.publish_first_worker_prompt(self.payload)
            rows = list(map(json.loads, path.read_text().splitlines()))
            self.assertEqual([r['brief_matches'] for r in rows], [True, False])
            self.assertEqual([r['start_text'] for r in rows], ['full', 'full'])
            self.assertEqual({r['host_os'] for r in rows}, {sys.platform})
            self.assertEqual({r['epoch'] for r in rows}, {1797444900.0})
            self.assertNotIn('second task', path.read_text())
            pipe = self.home / 'unavailable'
            os.mkfifo(pipe)
            with patch.dict(os.environ, AGENT_CLAUDE_FIRST_TASK='c' * 32 + ':' + digest,
                            AGENT_ORCHESTRATOR_LOG=str(pipe)):
                started = time.monotonic()
                prompt_hook.publish_first_worker_prompt(self.payload)
                self.assertLess(time.monotonic() - started, 1)
            with patch.dict(os.environ, AGENT_CLAUDE_FIRST_TASK='d' * 32 + ':' + digest):
                self.worker_transcript('blocked first prompt', admitted=False)
                prompt_hook.publish_first_worker_prompt(self.payload)
                transcript.unlink()
                prompt_hook.publish_first_worker_prompt(self.payload)
            self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_slow_regular_receipt_log_leaves_native_prompt_free(self):
        digest = hashlib.sha256(self.payload['prompt'].encode()).hexdigest()
        transcript = self.worker_transcript(self.payload['prompt'])
        path = self.home / 'orchestrator-log.jsonl'
        path.touch()
        # Verify that blocking the first telemetry read OR its eventual write cannot skip intake.
        for letter, blocked in [('a', transcript), ('b', path)]:
            with self.subTest(blocked=blocked.name):
                entered, release = self.home / ('entered-' + letter), self.home / ('release-' + letter)
                release.touch()
                for mark in (self.home / 'state').glob('agents-started-*'):  # a worker's brief: each round gets its pass
                    mark.unlink()
                script = (
                    'import fcntl,os,sys\nfrom pathlib import Path\n'
                    'sys.path.insert(0,sys.argv[1])\nimport prompt_hook\nreal_open=os.open\n'
                    'def slow_open(path,*args,**kwargs):\n'
                    ' if str(path)==sys.argv[2]:\n'
                    '  Path(sys.argv[3]).touch()\n'
                    '  with open(sys.argv[4]) as gate: fcntl.flock(gate,fcntl.LOCK_SH)\n'
                    ' return real_open(path,*args,**kwargs)\n'
                    'os.open=slow_open\n'
                    'sys.exit(prompt_hook.main(["first-task-receipt"]))\n'
                )
                cmd = [sys.executable, '-c', script, str(Path(prompt_hook.__file__).parent),
                       str(blocked), str(entered), str(release)]
                defer = prompt_hook.deferred_context
                def schedule(name, data, argv, budget, after_save_argv):
                    self.assertEqual(after_save_argv[-1], 'first-task-receipt')
                    refresh = ['/bin/echo', 'completed advisory']
                    return defer(name, data, refresh, budget=budget, after_save_argv=cmd)
                handler = dict(command='fixture-intake', foreground=True)
                with patch.dict(os.environ, AGENT_CLAUDE_FIRST_TASK=letter*32+':'+digest,
                                AGENT_DELEGATED_WORKER='1', AGENT_ORCHESTRATOR_LOG=str(path)), \
                     patch.object(prompt_hook, 'catalog', return_value=[handler]), \
                     patch.object(prompt_hook, '_invoke', return_value='required intake ran') as intake, \
                     patch.object(prompt_hook, 'deferred_context', side_effect=schedule):
                    with release.open() as gate:
                        fcntl.flock(gate, fcntl.LOCK_EX)
                        start = time.monotonic()
                        out = json.loads(prompt_hook.dispatch(self.payload))
                        self.assertEqual(out['hookSpecificOutput']['additionalContext'], 'required intake ran\n\n' + CONTEXT)
                        intake.assert_called_once()
                        self.assertLess(time.monotonic() - start, prompt_hook.PROMPT_BUDGET)
                        deadline = time.monotonic() + 4
                        while not entered.exists() and time.monotonic() < deadline:
                            time.sleep(.02)
                        self.assertTrue(entered.is_file())
                        # Keep the observation blocked beyond the receipt child's real deadline.
                        wait_for_refresh('advisory-bundle', self.payload, timeout=1)
                        time.sleep(2.1)
                        ready = prompt_hook.take_ready('advisory-bundle', self.payload)
                        self.assertEqual(json.loads(ready)['hookSpecificOutput']['additionalContext'], 'completed advisory')
            self.assertEqual(path.read_bytes(), b'')

    def test_timeout_reaps_same_process_group(self):
        late = self.home / "escaped"
        cmd = ["/bin/sh", "-c", '(sleep 0.55; touch "$1") & wait', "fixture", str(late)]
        start = time.monotonic()
        self.assertEqual(prompt_hook.run(cmd, b"{}", budget=.15), b"")
        self.assertLess(time.monotonic() - start, 2)
        time.sleep(0.6)
        self.assertFalse(late.exists(), "A descendant survived the hook timeout")

    def test_fixture_join_fails_on_timeout_and_waits_for_owned_lock_release(self):
        folder = prompt_hook._directory("fixture", self.payload)
        owner = prompt_hook._locked(folder / "worker.lock")
        self.assertIsNotNone(owner)
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                wait_for_refresh("fixture", self.payload, timeout=.1)
        finally:
            os.close(owner)
        wait_for_refresh("fixture", self.payload)

    def test_status_refresh_does_not_queue_another_pass_while_reader_is_locked(self):
        folder = prompt_hook._directory('status-fixture', self.payload)
        owner = prompt_hook._locked(folder/'worker.lock')
        self.assertIsNotNone(owner)
        try:
            with patch.object(os, 'fork', side_effect=AssertionError('second reader launched')):
                for _ in range(2):
                    self.assertEqual(prompt_hook.deferred_context('status-fixture', self.payload,
                        [sys.executable, '-c', 'print("fixture")'], coalesce=False), '')
            self.assertFalse((folder/'dirty').exists(), 'a status ask must not queue a second reader')
        finally:
            os.close(owner)

    def test_status_prints_before_single_slow_refresh_finishes(self):
        import argparse, io, pr_status
        stamp = '2026-12-23T12:00:00+00:00'
        row = dict(number=101, title='Retain saved choice', url='https://github.com/org/repo/pull/101',
                   state='OPEN', isDraft=False, updatedAt=stamp, headRefOid='a'*40,
                   mergeable='MERGEABLE', mergeStateStatus='CLEAN', reviewDecision='APPROVED',
                   autoMergeRequest=None, commits=dict(nodes=[]))
        snapshot = dict(repo='org/repo', viewer='owner', at=stamp, prs=[row], authored_open=[101],
                        review_requested=[], session_prs=[])
        facts = dict(actions={}, owners={}, history={'101': dict(questions=[], unread=0)})
        saved = dict(snapshot=snapshot, facts=facts, questions_at=time.time())
        record, release, done = [self.home/name for name in ('launches', 'release', 'finished')]
        code = ('from pathlib import Path; import sys,time\n'
                'record,release,done=map(Path,sys.argv[1:])\n'
                'with record.open("a") as f: f.write("launched\\n")\n'
                'while not release.exists(): time.sleep(.01)\n'
                'done.write_text(str(time.monotonic()))\n')
        argv = [sys.executable, '-c', code, str(record), str(release), str(done)]
        original = prompt_hook.deferred_context
        output = io.StringIO()
        def delayed(producer, payload, ignored, **options):
            self.assertIn(pr_status.GLANCE_TITLES['needs'], output.getvalue())
            return original(producer, payload, argv, budget=4, coalesce=False)
        args = argparse.Namespace(root=self.project, snapshot=None, repo=None, gh='gh', history_seconds=120)
        try:
            with patch.object(pr_status, 'saved_facts', return_value=saved), patch.object(pr_status, 'record_qa'), \
                    patch.object(pr_status, 'collect', side_effect=TimeoutError('fixture live list')), \
                    patch.object(prompt_hook, 'deferred_context', side_effect=delayed), contextlib.redirect_stdout(output):
                self.assertEqual(pr_status.fast_orchestrator(args), 0)
                self.assertFalse(done.exists(), 'the first output must precede refresh completion')
                self.assertEqual(pr_status.fast_orchestrator(args), 0)
            release.touch()
            wait_for_refresh('pr-status', dict(cwd=str(self.project), session_id='pr-status'))
            self.assertEqual(record.read_text().splitlines(), ['launched'])
            self.assertTrue(done.is_file())
        finally:
            release.touch()
            wait_for_refresh('pr-status', dict(cwd=str(self.project), session_id='pr-status'))

    def test_nobody_waits_for_a_refresh_or_for_what_follows_the_answer(self):
        """31 Dec 2026: ten to fifteen of these programs ran at the priority of the chat he types in."""
        import host_platform
        said = []
        with patch.object(host_platform, "lower", side_effect=lambda: said.append("lowered")), \
             patch.object(prompt_hook, "hand_over", side_effect=lambda *a: said.append("answered")):
            prompt_hook.answered(self.payload, "out", "late")
        self.assertEqual(said, ["answered", "lowered"])
        argv = [sys.executable, "worker.py"]
        self.assertEqual(prompt_hook._apart(argv), host_platform.apart(argv))
        if sys.platform == "darwin":
            prompt_hook.deferred_context("apart", self.payload, ["/bin/sh", "-c", "echo pri $(ps -o pri= -p $$)"], budget=60)
            wait_for_refresh("apart", self.payload, timeout=90)
            ready = prompt_hook._take(prompt_hook._directory("apart", self.payload))
            said = json.loads(ready)["hookSpecificOutput"]["additionalContext"]
            self.assertLessEqual(int(said.split()[1]), 20, "the worker gives way")

    def test_one_worker_per_producer_context_delivered_once(self):
        record = self.home / "launches"
        release = self.home / "release"
        argv = ["/bin/sh", "-c", 'echo launched >> "$1"; while [ ! -f "$2" ]; do sleep .02; done; echo ready',
                "fixture", str(record), str(release)]
        def submit():
            return prompt_hook.deferred_context("fixture", self.payload, argv, budget=4)
        self.assertEqual(submit(), "")
        self.assertEqual([submit() for _ in range(3)], [""] * 3)
        deadline = time.monotonic() + 2
        while not record.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(record.read_text().splitlines(), ["launched"])
        release.touch()
        folder = prompt_hook._directory("fixture", self.payload)
        deadline = time.monotonic() + 3
        ready = ""
        while not ready and time.monotonic() < deadline:
            ready = prompt_hook._take(folder)
            if not ready:
                time.sleep(.01)
        self.assertTrue(ready, "The coalesced worker did not publish in time")
        self.assertEqual(json.loads(ready)["hookSpecificOutput"]["additionalContext"], "ready")
        self.assertEqual(prompt_hook._take(folder), "")
        self.assertFalse(any(b"Synthetic prompt" in p.read_bytes() for p in folder.iterdir() if p.is_file()))

    def test_a_line_counts_as_told_only_once_it_is_saved(self):
        """Marked before that, 17 of 63 lines never reached their chat (31 Dec 2026)."""
        import obligations
        chat, folder = self.payload['session_id'], prompt_hook._directory('lines', self.payload)
        gives = ("import sys, time; sys.path.insert(0, %r); import obligations as o\n"
                 "print(o.quiet_context(%r, %r, 'ledger', ['gate open']), o.pending_context(%r, %r), sep='\\n', flush=True)\n"
                 % (str(Path(__file__).parent), str(self.home), chat, str(self.home), chat))

        def one_pass(then='', budget=10, **patched):
            with patch.multiple(prompt_hook, **(patched or dict(SAVE_PATIENCE=0))):
                prompt_hook.deferred_context('lines', self.payload, [sys.executable, '-c', gives + then], budget=budget)
            deadline, lock = time.monotonic() + 15 * prompt_hook.SLOWED, None
            while lock is None and time.monotonic() < deadline:  # the pass holds it until it has ended
                time.sleep(.02)
                lock = prompt_hook._locked(folder / 'worker.lock')
            self.assertIsNotNone(lock, 'the pass did not end')
            os.close(lock)
            self.assertEqual(list(folder.glob('offered-*')), [])

        def shown():
            return prompt_hook._text(prompt_hook._take(folder)).splitlines()

        with patch.dict(os.environ, AGENT_QUIET_CONTEXT_STATE=str(self.home / 'quiet')):
            obligations.queue_context(self.home, chat, 'fleet', ['a machine is full'])
            one_pass('time.sleep(60)', budget=1)
            self.assertEqual(shown(), [], 'ended at its time limit')
            held = prompt_hook._locked(folder / 'context.lock')
            one_pass()
            os.close(held)
            self.assertEqual(shown(), [], 'its file was taken')
            with patch.object(obligations, 'mark_told', side_effect=SystemExit):
                one_pass()  # ended between the save and the mark
                one_pass()
            self.assertEqual(shown(), ['gate open', 'a machine is full'], 'each line once in one message')
            one_pass()
            self.assertEqual(shown(), ['gate open', 'a machine is full'], 'not marked, so it comes again')
            one_pass()
            self.assertEqual(shown(), [], 'told')
            # The count that shows a loss in real use: one line stands in the chat, one waits for its next message, one never came.
            transcript = self.home / '.claude/projects/fixture' / (chat + '.jsonl')
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps(dict(cwd=str(self.home), attachment=dict(
                type='hook_additional_context', content=['gate open'])), separators=(',', ':')) + '\n')
            with patch.object(obligations, '_root', return_value=self.home):
                obligations.queue_context(self.home, chat, 'fleet', ['a second machine is full'])
                obligations.quiet_context(self.home, chat, 'landing', ['never came'])
                self.assertEqual(obligations.told_lines(1), (3, 1, 1, 0, {chat[:8]: 1}))

    def test_a_list_too_long_for_one_message_is_counted(self):
        """381 KB for one chat were dropped whole and marked as told (31 Dec 2026)."""
        import obligations
        rows = {str(n): f'{n} ' + 'x' * 50 for n in range(10)}

        def said():
            return obligations.quiet_context(self.home, 'fixture', 'rows', list(rows.items()), rest='the list').splitlines()

        with patch.dict(os.environ, AGENT_QUIET_CONTEXT_STATE=str(self.home / 'quiet')), patch.object(obligations, 'SAID_AT_ONCE', 220):
            self.assertEqual(said(), [rows[str(n)] for n in range(4)] + ['and 6 more rows, `the list` lists them'])
            self.assertEqual(said(), [], 'neither the rows bit by bit nor the number again')
            rows['7'] = 'its date moved'
            self.assertEqual(said(), ['its date moved'], 'a counted row whose text changes')
            now = time.time()
            with patch('time.time', return_value=now + 86401):
                self.assertEqual(said(), ['and 5 more rows, `the list` lists them'], 'the number once a day')
            for n in (4, 5, 6, 8, 9):
                del rows[str(n)]
            self.assertEqual(said(), [])
            self.assertEqual(list((self.home / 'quiet').rglob('*.counted')), [])
            # A sender without such a command: a merge word that lapsed is never a number, it comes with the next message.
            rows = {str(n): f'{n} ' + 'x' * 50 for n in range(10)}
            said_all = [obligations.quiet_context(self.home, 'fixture', 'decisions', list(rows.items())).splitlines() for _ in range(4)]
            self.assertEqual([len(part) for part in said_all], [4, 4, 2, 0])
            self.assertEqual(sum(said_all, []), list(rows.values()))

    def test_one_message_never_outgrows_what_the_host_shows(self):
        """Past 10,000 characters the chat gets a preview of 2,000 and a file nobody is asked to read."""
        folder, lines = prompt_hook._directory('advisory-bundle', self.payload), [f'{n} ' + 'y' * 480 for n in range(40)]
        prompt_hook._save(folder, '\n'.join(lines[:30]))
        prompt_hook._save(folder, '\n'.join(lines[30:]))
        came = []
        with patch.object(prompt_hook, 'catalog', return_value=[]), patch.object(prompt_hook, 'deferred_context', lambda *a, **k: ''):
            for _ in range(5):
                text = prompt_hook._text(prompt_hook.dispatch(self.payload))
                self.assertLessEqual(len(text), prompt_hook.CONTEXT_ROOM)
                came.append([line for line in text.split('\n') if line in lines])
        self.assertEqual(sum(came, []), lines)
        self.assertGreater(len(came[0]), 10)
        self.assertEqual(prompt_hook._cut('z' * 20000, prompt_hook.CONTEXT_ROOM)[0], 'z' * prompt_hook.CONTEXT_ROOM)

    def test_a_full_message_takes_nothing_more(self):
        """A text of exactly the room left less than none, and the next one was cut from its far end: 25,990 characters more."""
        folder, rest = prompt_hook._directory('advisory-bundle', self.payload), 'a\n' * 13000
        for size in (99, 100, 101):
            with self.subTest(size=size):
                prompt_hook._write_pending(folder, ['b' * 40 + '\n' + 'b' * (size - 41), rest])
                first = prompt_hook._text(prompt_hook._take(folder, 100))
                self.assertEqual((len(first), first.count('a')), (40 if size == 101 else size, 0))
                left = json.loads((folder / 'context').read_text())
                self.assertEqual([len(text) for text in left], ([60] if size == 101 else []) + [len(rest)])
        for room in (0, -1, -2):
            self.assertEqual(prompt_hook._cut(rest, room), ('', rest))

    def test_what_waits_has_a_bound(self):
        """No message comes for hours and the passes go on: past two messages' worth a line stays untold and comes later."""
        folder, note = prompt_hook._directory('advisory-bundle', self.payload), [dict(lines=['new'])]
        prompt_hook._write_pending(folder, ['w' * prompt_hook.CONTEXT_ROOM, 'v' * (prompt_hook.CONTEXT_ROOM - 1)])
        self.assertTrue(prompt_hook._save(folder, 'new', note))
        prompt_hook._write_pending(folder, ['w' * prompt_hook.CONTEXT_ROOM] * 2)
        self.assertFalse(prompt_hook._save(folder, 'new\na notice nobody says again', note))
        self.assertTrue(prompt_hook._save(folder, 'another one'))
        self.assertTrue(prompt_hook._save(folder, 'another one\n'))
        self.assertEqual(json.loads((folder / 'context').read_text())[2:], ['a notice nobody says again', 'another one'])

    def test_a_handler_ended_at_its_limit_gave_nothing_out(self):
        import obligations
        chat, offered = self.payload['session_id'], self.home / 'offered'
        offered.mkdir()
        said = 'cd %s && %s -c "import obligations as o; print(o.quiet_context(%r, %r, \'{0}\', [\'{0}\']), flush=True)"{1}' % (
            Path(__file__).parent, sys.executable, str(self.home), chat)
        env = dict(AGENT_QUIET_CONTEXT_STATE=str(self.home / 'quiet'), AGENT_PROMPT_OFFERED=str(offered), AGENT_PROMPT_CHAT=chat)
        with patch.dict(os.environ, env):
            self.assertEqual(prompt_hook._invoke(dict(command=said.format('spoke', '')), self.payload, 10), 'spoke')
            self.assertEqual(prompt_hook._invoke(dict(command=said.format('slow', '; sleep 60')), self.payload, 1.5), '')
            self.assertEqual([note['lines'] for note in obligations.offered(offered)], [['spoke']])
            # A chat that such a pass started keeps the variables, and hands its own lines over itself.
            self.assertEqual(obligations.quiet_context(self.home, 'another chat', 'ledger', ['x']), 'x')
            self.assertEqual(obligations.quiet_context(self.home, 'another chat', 'ledger', ['x']), '')

    def test_quota_notice_does_not_consume_other_prompt_context(self):
        bundle = prompt_hook._directory('advisory-bundle',self.payload)
        quota = prompt_hook._directory('quota-post',self.payload)
        prompt_hook._save(bundle,'other notice')
        prompt_hook._save(quota,f'{time.time()+300}\nquota notice')
        def ready_bundle(producer,payload,*args,**kwargs):
            return prompt_hook.take_ready(producer,payload)
        with patch.object(prompt_hook,'catalog',return_value=[]), patch.object(prompt_hook,'deferred_context',ready_bundle):
            text = json.loads(prompt_hook.dispatch(self.payload))['hookSpecificOutput']['additionalContext']
            self.assertEqual(text, 'other notice\n\nquota notice\n\n' + CONTEXT)
            again = json.loads(prompt_hook.dispatch(self.payload))['hookSpecificOutput']['additionalContext']
            self.assertEqual(again, CONTEXT)  # every prompt carries the reply shape, and only that when nothing waits

    def test_a_stop_notice_kept_past_its_reset_is_not_shown(self):
        import quota_resume
        bundle = prompt_hook._directory('advisory-bundle', self.payload)
        for hit, seen in ((('five_hour', 96, time.time() + 300), True), (None, False)):
            prompt_hook._save(bundle, 'other notice\n\nQUOTA SOFT STOP: 5h at 96%, end the turn.\n\nlast notice')
            with patch.object(prompt_hook, 'catalog', return_value=[]), patch.object(quota_resume, 'soft_stop', return_value=hit), \
                    patch.object(prompt_hook, 'deferred_context', lambda producer, payload, *a, **k: prompt_hook.take_ready(producer, payload)):
                text = json.loads(prompt_hook.dispatch(self.payload))['hookSpecificOutput']['additionalContext']
            self.assertEqual('QUOTA SOFT STOP' in text, seen)
            self.assertTrue('other notice' in text and 'last notice' in text)

    def test_an_order_past_its_owner_tells_the_reader_and_a_failure_there_costs_nothing(self):
        import decision_owner
        for answer, seen in ((['WHOSE DECISION: the queue'], 'WHOSE DECISION: the queue\n\n' + CONTEXT), (OSError('gone'), CONTEXT)):
            with patch.object(prompt_hook, 'catalog', return_value=[]), patch.object(prompt_hook, 'deferred_context', lambda *a, **k: ''), \
                    patch.object(decision_owner, 'arrival', side_effect=answer) as asked:
                text = json.loads(prompt_hook.dispatch(self.payload))['hookSpecificOutput']['additionalContext']
            self.assertEqual(text, seen)
            asked.assert_called_once_with(self.payload['prompt'])

    def test_the_days_first_prompt_carries_the_kpi_line(self):
        import finish_time
        import kpi
        with patch.object(prompt_hook,'catalog',return_value=[]), patch.object(prompt_hook,'deferred_context',lambda *a,**k: ''), \
             patch.object(kpi,'first_prompt_line',return_value='KPI LINE'), patch.object(finish_time,'priority_line',return_value='PRIORITY LINE'):
            text = json.loads(prompt_hook.dispatch(self.payload))['hookSpecificOutput']['additionalContext']
        self.assertEqual(text, 'KPI LINE\n\nPRIORITY LINE\n\n' + CONTEXT)
        with patch.object(prompt_hook,'catalog',return_value=[]), patch.object(prompt_hook,'deferred_context',lambda *a,**k: ''), \
             patch.object(kpi,'first_prompt_line',return_value=''), patch.object(finish_time,'priority_line',return_value='PRIORITY LINE'), \
             patch.dict(os.environ, {'CLAUDE_CODE_ENTRYPOINT': 'sdk-cli'}):
            text = prompt_hook.dispatch(self.payload)
        self.assertEqual(text, '', 'a headless agent reader received human priority or reply-shape instructions')

    def test_large_context_is_delivered_across_two_prompts(self):
        folder = prompt_hook._directory("fixture", self.payload)
        messages = [letter * (150 * 1024) for letter in ("a", "b")]
        for message in messages:
            prompt_hook._save(folder, message)
        for message in messages:
            output = prompt_hook._take(folder)
            self.assertLessEqual(len(output.encode()), prompt_hook.MAX_OUTPUT)
            self.assertEqual(json.loads(output)["hookSpecificOutput"]["additionalContext"], message)
        self.assertEqual(prompt_hook._take(folder), "")

    def test_a_message_outlives_a_front_door_that_is_ended_before_its_row(self):
        """22 of his messages of 24 to 27 Dec 2026 got their row only at night: on a busy Mac the hook was over before it wrote one."""
        there = self.home / "kept"
        for rel, text in (("hooks/prompt-intake.sh", (ROOT / "hooks/prompt-intake.sh").read_text()), ("bin/prompt_hook.py", "import time\ntime.sleep(20)\n")):
            (there / rel).parent.mkdir(parents=True, exist_ok=True)
            (there / rel).write_text(text)
        def typed(words, **env):
            subprocess.run(["bash", str(there / "hooks/prompt-intake.sh")], input=json.dumps({"prompt": words}), text=True, timeout=10,
                           env={"PATH": os.environ["PATH"], "HOME": str(self.home), **env})
        typed("add the \\n export button, it's 50% \"done\"", CLAUDE_PROJECT_DIR="/work/shop", HC_TERMINAL_ID="t4")
        kept, = (there / "state/prompts").glob("*.json")
        self.assertEqual(kept.read_text().split("\n")[:3], ["/work/shop", "t4", ""], "whose message it is: folder, terminal, login")
        self.assertEqual(json.loads(kept.read_text().split("\n", 3)[3])["prompt"], "add the \\n export button, it's 50% \"done\"")
        self.assertEqual(kept.parent.stat().st_mode & 0o777, 0o700, "nobody else can look; its program makes the file his alone too")
        typed("a worker's brief", AGENT_DELEGATED_WORKER="1")
        typed("a program's prompt", CLAUDE_CODE_ENTRYPOINT="sdk-cli")
        self.assertEqual(len(list((there / "state/prompts").iterdir())), 1, "an agent's prompt is no message of his")

    def test_his_message_starts_its_pass_at_once_and_agents_share_one_per_login_in_five_minutes(self):
        import obligations
        handlers = [dict(command=f'x/{name}', foreground=False) for name in ('task-intake.sh submit', 'work_queue.py hook', 'other.py hook')]
        handlers += [dict(command='$HOME/.agents/bin/obligations.py hook', foreground=True),
                     dict(command='$HOME/.agents/bin/decision_ledger.py hook', foreground=True)]
        passes, saved, ordered, ran = [], [], [], []
        report = '<hc from="t1">READY: the branch is pushed</hc>'
        words = ['add the export button', 'and a test for it', '<hc from="t2">the build is green</hc>', report, 'SESSION WAKE [quota]']
        with patch.object(prompt_hook, 'catalog', return_value=handlers), patch.object(prompt_hook, 'read_orders'), \
             patch.object(obligations, 'capture_prompt', side_effect=lambda p: saved.append(p['prompt'])), \
             patch.object(obligations, 'left_prompts'), \
             patch.object(prompt_hook, '_to_ledger', side_effect=lambda p: ordered.append(p['prompt'])), \
             patch.object(prompt_hook, 'run', side_effect=lambda argv, data, *a, **k: ran.append((argv[-1], json.loads(data).get('prompt'))) or b''), \
             patch.object(prompt_hook, 'deferred_context', side_effect=lambda producer, payload, *a, **k: passes.append(payload['prompt']) or ''):
            for text in words:
                prompt_hook.dispatch(dict(self.payload, prompt=text))
            self.assertEqual(passes, words[:3], "his two at once, and the first of an agent's")
            self.assertEqual((saved, ordered), (words, words), 'his words, asks and orders are written down for every message')
            self.assertEqual(ran, [('x/work_queue.py hook', report), ('x/work_queue.py hook', words[-1])], 'a report or a wake moves the queue')
            del passes[:], ran[:]
            agent = dict(self.payload, prompt='a brief')
            with patch.dict(os.environ, CLAUDE_CONFIG_DIR='/another/login'):
                prompt_hook.background_pass(agent)
            self.assertEqual(passes, ['a brief'], 'another login has its own pass')
            with patch.dict(os.environ, AGENT_DELEGATED_WORKER='1'):
                prompt_hook.background_pass(agent, ['receipt'])
            self.assertEqual((passes, ran), (['a brief'], [('x/task-intake.sh submit', 'a brief'), ('receipt', None)]), "a worker's brief is noted")
            del ran[:]
            for mark in (self.home / 'state').glob('agents-started-*'):
                os.utime(mark, (0, 0))
            busy = prompt_hook._locked(prompt_hook._directory('advisory-bundle', self.payload) / 'worker.lock')
            prompt_hook.background_pass(dict(self.payload, prompt=report))
            os.close(busy)
            self.assertEqual((passes, [r[1] for r in ran]), (['a brief'], [report]), 'no room: the message still does its part')
            prompt_hook.background_pass(agent)
            self.assertEqual(passes, ['a brief', 'a brief'], 'and the next one tries again')

    def test_a_missing_optional_reader_is_logged_and_keeps_later_producers(self):
        import obligations
        import orchestrator_log
        handlers = [dict(command='$HOME/.agents/bin/obligations.py hook', foreground=True),
                    dict(command='another-producer', foreground=True)]
        with patch.object(prompt_hook, 'catalog', return_value=handlers), patch.object(obligations, 'capture_prompt'), \
             patch.dict(sys.modules, {'blocked_work': None}), patch.object(orchestrator_log, 'signal') as logged, \
             patch.object(prompt_hook, '_invoke', return_value='OTHER PRODUCER'), \
             patch.object(prompt_hook, 'deferred_context', return_value=''):
            result = prompt_hook.dispatch(self.payload)
        self.assertIn('OTHER PRODUCER', result)
        logged.assert_any_call('prompt-producer-error', producer='blocked-work', error='ModuleNotFoundError')

    def test_native_front_door_runs_all_producers_with_bounded_host_latency(self):
        import agent_runtime
        installation = self.home / ".agents"
        catalog = json.loads((ROOT / "contracts/prompt_hooks.json").read_text())
        names = set()
        for rel in ("bin/prompt_hook.py", "hooks/prompt-intake.sh", "contracts/prompt_hooks.json"):
            target = installation / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, target)
        # Real runners and original dispatch catalog, replacing each underlying producer with
        # a local shell receipt. These timings exercise orchestration, not production services.
        for h in catalog["handlers"]:
            command = shlex.split(h["command"])
            rel = command[0].removeprefix("$HOME/.agents/")
            self.assertFalse(Path(rel).is_absolute())
            target = installation / rel
            name = target.name
            self.assertNotIn(name, names)
            names.add(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("#!/bin/sh\n"
                              'sample="$HOME/samples/${0##*/}"\n'
                              ': > "$sample.start"\n'
                              'read -r payload || :\n'
                              'case "$payload" in *fixture*) ;; *) exit 1;; esac\n'
                              'printf "%s" "${0##*/}"\n'
                              ': > "$sample.finish"\n')
            target.chmod(0o700)
        # The durable producers run as canonical Python functions in the same
        # dispatcher process. Use their actual call signatures and record before return.
        for filename, function, name in (
            ("machine_allocator.py", "trigger_event", "machine_allocator.py"),
            ("intent_intake.py", "fast_submit", "intent-ledger.sh"),
            ("decision_ledger.py", "foreground_intake", "decision_ledger.py"),
            ("scheduled_tasks.py", "capture_prompt", "scheduled_tasks.py"),
            ("obligations.py", "capture_prompt", "obligations.py"),
        ):
            module = installation / "bin" / filename
            module.write_text("#!/usr/bin/python3\nfrom pathlib import Path\n"
                              "import os\n"
                              "def intake_root(cwd): return Path(cwd)\n"
                              "def peer_transport_only(words): return False\n"
                              f"def {function}(*args):\n"
                              "    payload = args[-1]\n"
                              f"    sample = Path(os.environ['HOME']) / 'samples' / '{name}'\n"
                              "    assert payload['session_id'].startswith('fixture')\n"
                              "    sample.with_name(sample.name + '.start').touch()\n"
                              "    sample.with_name(sample.name + '.finish').touch()\n"
                              f"    return '{name}'\n"
                              "if __name__ == '__main__': print('Refreshed fixture')\n")
            module.chmod(0o700)
        self.assertEqual(names, EXPECTED)
        settings = json.loads((ROOT / "settings.json").read_text())
        commands = [h["command"] for g in settings["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
        self.assertEqual(commands, ["$HOME/.agents/hooks/prompt-intake.sh"])
        samples = self.home / "samples"
        samples.mkdir()
        times = []
        walls = []
        with patch.object(agent_runtime, "project", return_value=(None, None, "personal")), \
                patch.object(agent_runtime, "subscription_home", return_value=self.home / ".codex"):
            for i in range(4):
                for item in samples.iterdir():
                    item.unlink()
                payload = dict(self.payload, session_id=f"fixture-{i}")
                try:
                    start = time.monotonic()
                    with cpu_load() if i else contextlib.nullcontext():
                        result, status = agent_runtime.hook("UserPromptSubmit", payload)
                    walls.append(time.monotonic() - start)
                    self.assertEqual(status, 0)
                    self.assertLess(walls[-1], 5, "the host throws the output away then")
                finally:
                    end = time.monotonic() + 20  # what the answer doesn't need runs on behind the hook
                    while {p.stem for p in samples.glob("*.finish")} != EXPECTED and time.monotonic() < end:
                        time.sleep(.05)
                    # The detached monitor owns worker.lock until all producer pipes close.
                    # Join once before the next iteration deletes receipts or teardown prunes HOME.
                    wait_for_refresh("advisory-bundle", payload)
                self.assertEqual({p.stem for p in samples.glob("*.finish")}, EXPECTED)
                for name in EXPECTED:
                    before = (samples / (name + ".start")).stat().st_mtime_ns
                    after = (samples / (name + ".finish")).stat().st_mtime_ns
                    times.append((after - before) / 1e9)
        p99 = sorted(times)[math.ceil(.99 * len(times)) - 1]
        self.assertLess(p99, 2)
        print("%d synthetic handlers, n=%d p99=%.3fs; Codex aggregate n=%d max=%.3fs" %
              (len(EXPECTED), len(times), p99, len(walls), max(walls)))

    def test_large_index_cold_warm_append_and_lock(self):
        trace = self.home / "large.jsonl"
        # A valid 360 MiB append-only fixture without allocating a 360 MiB Python object.
        line = b'{"type":"fixture","text":"' + b'x' * (MIB - 29) + b'"}\n'
        with trace.open("wb") as out:
            for _ in range(361):
                out.write(line)
        self.assertGreater(trace.stat().st_size, 356 * MIB)
        init = lambda: 0
        step = lambda state, row, streams: state + 1
        def call():
            return transcript_index.fold(str(trace), "fixture", 1, init, step, max_bytes=MIB)[0]
        with patch.object(transcript_index, "HOME", str(self.home / "index")):
            with cpu_load():
                times = []
                start = time.monotonic()
                with self.assertRaises(transcript_index.Deferred):
                    call()
                times.append(time.monotonic() - start)
                # Install a known-good warm snapshot for the generated prefix; cold rebuilding
                # all 361 MiB is deliberately outside the foreground timing measurement.
                base = transcript_index.key_dir(str(trace)) / "fixture"
                end = trace.stat().st_size
                with trace.open("rb") as f:
                    state = dict(v=1, ino=trace.stat().st_ino, offset=end, head=transcript_index._head(f),
                                 tail=transcript_index._tail(f, end), state=361)
                Path(str(base) + ".json").write_text(json.dumps(state))
                with trace.open("ab") as out:
                    out.write(b'{"type":"fixture"}\n')
                start = time.monotonic()
                self.assertEqual(call(), 362)
                times.append(time.monotonic() - start)
                with Path(str(base) + ".lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    start = time.monotonic()
                    with self.assertRaises(transcript_index.Deferred):
                        call()
                    times.append(time.monotonic() - start)
                self.assertLess(max(times), 2)
                print("360 MiB index, cold/warm/contended milliseconds:", [round(t*1000, 1) for t in times])


class CaptureStoreReads(unittest.TestCase):
    """Disposable obligation-store repro; never reads a live project or inbox.

    Server CPU repro: AGENT_PROMPT_REPRO_ROWS=27007 python3 bin/prompt_hook.test.py CaptureStoreReads
    """
    def setUp(self):
        import obligations
        self.ob = obligations
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / 'repo'
        self.root.mkdir()
        self.file = self.root / obligations.STORE
        self.file.parent.mkdir()
        count = int(os.environ.get('AGENT_PROMPT_REPRO_ROWS', '32'))
        with self.file.open('w') as out:
            for i in range(count):
                out.write(json.dumps(dict(t='open', id='watch-' + str(i % 7), ts=i,
                                          source='reply-watch', item='synthetic', owner='fixture')) + '\n')
        for target, name, value in ((obligations.record_sync, 'fresh', None),
                                    (obligations.record_sync, 'is_shared', False),
                                    (obligations.record_sync, 'poke', False),
                                    (obligations.record_sync.db, 'files', self.home / 'db')):
            scope = patch.object(target, name, return_value=value)
            scope.start()
            self.addCleanup(scope.stop)
        scope = patch.dict(os.environ, AGENT_IDENTITY_FILE=str(self.home / 'identity.json'),
                           AGENT_PROMPT_STATE=str(self.home / 'prompt-state'))
        scope.start()
        self.addCleanup(scope.stop)

    def test_seven_identical_reads_fold_once_and_next_message_reads_again(self):
        ob = self.ob
        started = time.process_time()
        with patch.object(ob, 'store_rows', wraps=ob.store_rows) as reads:
            with ob.capture_store_reads():
                results = [ob.store_state(self.root) for _ in range(7)]
                self.assertTrue(all(r == results[0] for r in results))
                self.assertEqual(reads.call_count, 1)
            with ob.capture_store_reads():
                self.assertEqual(ob.store_state(self.root), results[0])
                self.assertEqual(reads.call_count, 2)
            ob.store_state(self.root)
            self.assertEqual(reads.call_count, 3, 'outside capture every read remains fresh')
        print('capture store reads: 7 -> 1 folds; total CPU %.3fs' % (time.process_time() - started))

    def test_append_replace_truncate_and_store_add_are_seen_immediately(self):
        ob = self.ob
        with patch.object(ob.record_sync, 'ending', side_effect=lambda root, row: row), ob.capture_store_reads():
            self.assertIn('watch-0', ob.store_state(self.root)[0])
            ob.store_add(self.root, dict(t='close', id='watch-0', evidence='synthetic proof'))
            self.assertEqual(ob.store_state(self.root)[0]['watch-0']['state'], 'closed')
            with self.file.open('a') as out:
                out.write(json.dumps(dict(t='block', id='watch-1', ts=999, why='synthetic')) + '\n')
            self.assertEqual(ob.store_state(self.root)[0]['watch-1']['state'], 'blocked')
            replacement = self.file.with_suffix('.replacement')
            replacement.write_text(json.dumps(dict(t='open', id='new', ts=999)) + '\n')
            os.replace(replacement, self.file)
            self.assertEqual(set(ob.store_state(self.root)[0]), {'new'})
            self.file.write_text('')
            self.assertEqual(ob.store_state(self.root)[0], {})

    def test_roots_and_nested_captures_keep_independent_entries(self):
        ob = self.ob
        other = self.home / 'second-repo'
        second = other / ob.STORE
        second.parent.mkdir(parents=True)
        second.write_text(json.dumps(dict(t='open', id='second', ts=1)) + '\n')
        with patch.object(ob, 'store_rows', wraps=ob.store_rows) as reads, ob.capture_store_reads():
            self.assertIn('watch-0', ob.store_state(self.root)[0])
            self.assertEqual(set(ob.store_state(other)[0]), {'second'})
            with ob.capture_store_reads():
                self.assertIn('watch-0', ob.store_state(self.root)[0])
            ob.store_state(self.root)
            ob.store_state(other)
            self.assertEqual(reads.call_count, 3)

    def test_load_trying_buffer_and_identity_changes_invalidate(self):
        ob = self.ob
        note = self.home / 'buffer.json'
        buffer = self.home / 'buffer.read-obligations'
        changing = [note.with_suffix('.load'), note.with_suffix('.trying'), buffer, self.home / 'identity.json']
        rows = [dict(t='open', id='initial', ts=1)]
        with patch.object(ob.record_sync, 'is_shared', return_value=True), \
             patch.object(ob.record_sync, 'known', return_value=('fixture', 'fixture/repo')), \
             patch.object(ob.record_sync, 'notes', return_value=note), \
             patch.object(ob.record_sync, 'buffer_file', return_value=buffer), \
             patch.object(ob.record_sync, 'kept_reports', return_value=set()), \
             patch.object(ob, 'store_rows', side_effect=lambda root: list(rows)) as reads, ob.capture_store_reads():
            self.assertEqual(set(ob.store_state(self.root)[0]), {'initial'})
            for i, path in enumerate(changing):
                rows.append(dict(t='open', id=str(i), ts=i))
                path.write_text(str(i))
                self.assertIn(str(i), ob.store_state(self.root)[0])
                ob.store_state(self.root)
            self.assertEqual(reads.call_count, 1 + len(changing))

    def test_changes_during_fold_and_failed_reads_are_not_cached(self):
        ob = self.ob
        original = ob.store_rows
        def changing(root):
            result = original(root)
            with self.file.open('a') as out:
                out.write(json.dumps(dict(t='open', id='late', ts=999)) + '\n')
            return result
        with ob.capture_store_reads():
            with patch.object(ob, 'store_rows', side_effect=changing):
                self.assertNotIn('late', ob.store_state(self.root)[0])
            self.assertIn('late', ob.store_state(self.root)[0])
        with ob.capture_store_reads():
            with patch.object(ob.record_sync, 'load', side_effect=OSError('synthetic read error')):
                self.assertEqual(ob.store_state(self.root)[0], {})
            self.assertIn('late', ob.store_state(self.root)[0])

    def test_context_is_only_around_reply_watch_and_resets_after_errors(self):
        ob = self.ob
        import reply_watch
        import typed_messages
        scopes = []
        def watch(payload):
            scopes.append(ob._CAPTURE_STATES.get() is not None)
            ob.store_state(self.root)
            ob.store_state(self.root)
            raise RuntimeError('synthetic capture failure')
        with patch.dict(os.environ, AGENT_DELEGATED_WORKER='0'), \
             patch.object(reply_watch, 'capture_prompt', side_effect=watch), \
             patch.object(typed_messages, 'headless', return_value=True), \
             patch.object(ob.record_sync, 'reply_watch_rows', wraps=ob.record_sync.reply_watch_rows) as reads:
            for _ in range(2):
                ob.capture_prompt(dict(hook_event_name='UserPromptSubmit', prompt='', cwd=str(self.root)))
                self.assertIsNone(ob._CAPTURE_STATES.get())
                self.assertFalse(ob._CAPTURE_REPLY.get())
            self.assertEqual(scopes, [True, True])
            self.assertEqual(reads.call_count, 2)


if __name__ == "__main__":
    unittest.main()
