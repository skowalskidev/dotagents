#!/usr/bin/env python3
"""Focused regression checks for done-worker retention; all service/process reads are mocked."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
os.environ["AGENT_STEP_ASIDE"] = "off"  # upkeep under test never waits for the real machine
os.environ["AGENT_HERDR_UPDATE"] = "off"  # and a pass under test never asks for or updates its Herdr
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("reaper_workers", HERE / "session-reaper.py")
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
_KEPT = tempfile.TemporaryDirectory()  # no hand-over of a test reads the texts this machine really keeps
os.environ.update(WORKER_LIVENESS_STATE=_KEPT.name + "/live", AGENT_DOOR_STATE=_KEPT.name + "/door", AGENT_ORCHESTRATOR_LOG=_KEPT.name + "/log.jsonl")
r.STATE = Path(_KEPT.name) / "reaper"
import config_home  # noqa: E402
config_home.others = dict  # no test here asks a real machine


# 25 Dec 2026: a wake pass in a test found a real terminal, sent its Orchestrator a message and changed its label. No call of a
# test reaches the real `hc`; one that needs an answer gives it itself.
REAL_HC = []
r.hc = lambda *args, **_: REAL_HC.append(args) or (-1, None)


def tearDownModule():
    if REAL_HC:
        raise AssertionError("a test asked the real hc: %s" % REAL_HC[:5])

import session_park
import supervisor
import machine_status


class OrphanWorkers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.receipts = self.root / 'receipts'
        self.receipts.mkdir()
        self.sid = '11111111-2222-4333-8444-555555555555'
        self.transcript = self.root / ('rollout-' + self.sid + '.jsonl')
        self.transcript.write_text('\n'.join(json.dumps(x) for x in [
            {'type': 'session_meta', 'payload': {'id': self.sid, 'cwd': str(self.root)}},
            {'type': 'event_msg', 'payload': {'type': 'task_complete'}}]) + '\n')
        self.receipt = {'address': 't9', 'created_ms': 1000, 'name': 'finished-task',
                        'process_births': {'99001': 'boot:100'}, 'transcripts': [str(self.transcript)]}
        self.receipt_path = self.receipts / 'receipt.json'
        self.receipt_path.write_text(json.dumps(self.receipt))
        self.procs = {99001: {'pid': 99001, 'ppid': 1, 'pgid': 99001, 'tpgid': -1, 'name': 'codex'}}
        self.native = {'address': 't9', 'created_ms': 1000, 'name': 'finished-task', 'state': 'finished'}
        self.terms = []
        def native(*args, **kw):
            return (0, {'terminals': self.terms}) if args[0] == 'ls' else (0, self.native)
        for obj, name, value in [(r, 'orphan_receipt_dir', self.receipts),
                                 (supervisor, 'ps_table', self.procs), (r.learning, 'covered', True),
                                 (r, 'transcript_process_holders', {99001}),
                                 (r, 'worker_open_obligations', False), (supervisor, 'task_files', []),
                                 (session_park, 'capacity_holds', (set(), set())),
                                 (r, 'git', (0, '')), (r, 'tip_merged', True), (r, 'worktrees', [])]:
            p = patch.object(obj, name, return_value=value)
            self.addCleanup(p.stop); p.start()
        for obj, name, fn in [(r, 'hc', native), (machine_status, 'process_birth', lambda pid: 'boot:100')]:
            p = patch.object(obj, name, side_effect=fn)
            self.addCleanup(p.stop); p.start()
        r.git.side_effect = lambda path, *a, **kw: (0, 'abc' if 'rev-parse' in a else '')
        self.kill = patch.object(r.os, 'kill')
        self.signal = self.kill.start()
        self.addCleanup(self.kill.stop)

    def run_cleanup(self, dry=False):
        return r.orphan_workers(str(self.root), dry)

    def test_complete_bound_orphan_is_cleaned_without_a_human_paste(self):
        out = self.run_cleanup()
        self.assertEqual(out['signalled'], [99001])
        self.signal.assert_called_once_with(99001, r.signal.SIGTERM)

    def test_live_or_adopted_native_owner_is_retained(self):
        self.native['state'] = 'live'
        self.assertIn('native owner', self.run_cleanup()['kept']['99001'])
        self.native['state'] = 'finished'
        self.terms[:] = [{'address': 't10', 'state': 'live', 'agent': 'codex'}]
        with patch.object(r, 'hc', side_effect=lambda *a, **k: (0, {'terminals': self.terms}) if a[0] == 'ls'
                          else (0, {'state': 'live', 'pid': 99001}) if a[1] == 't10' else (0, self.native)):
            self.assertIn('live terminal', self.run_cleanup()['kept']['99001'])
        self.signal.assert_not_called()

    def test_reused_pid_missing_learning_and_resumed_task_are_retained(self):
        with patch.object(machine_status, 'process_birth', return_value='new-boot:100'):
            self.assertIn('birth', self.run_cleanup()['kept']['99001'])
        with patch.object(r.learning, 'covered', return_value=False):
            self.assertIn('learning', self.run_cleanup()['kept']['99001'])
        with self.transcript.open('a') as fh:
            fh.write(json.dumps({'type': 'event_msg', 'payload': {'type': 'task_started'}}) + '\n')
        self.assertIn('completion', self.run_cleanup()['kept']['99001'])
        self.signal.assert_not_called()

    def test_unknown_receipt_native_reads_and_obligations_are_retained(self):
        self.receipt_path.unlink()
        self.assertIn('receipt', self.run_cleanup()['kept']['99001'])
        self.receipt_path.write_text(json.dumps(self.receipt))
        with patch.object(r, 'hc', return_value=(-1, None)):
            self.assertIn('unavailable', self.run_cleanup()['skipped'])
        with patch.object(r, 'worker_open_obligations', return_value=True):
            self.assertIn('obligation', self.run_cleanup()['kept']['99001'])
        self.signal.assert_not_called()

    def test_permission_denial_is_reported_and_never_retried(self):
        self.signal.side_effect = PermissionError(1, 'Operation not permitted')
        out = self.run_cleanup()
        self.assertIn('PermissionError', out['kept']['99001'])
        self.assertEqual(self.signal.call_count, 1)
        self.assertEqual(out['signalled'], [])

    def test_unknown_native_owner_address_retains_orphan(self):
        self.terms[:] = [{'state': 'live', 'agent': 'codex'}]
        self.assertIn('ownership unavailable', self.run_cleanup()['kept']['99001'])
        self.signal.assert_not_called()

    def test_dry_run_and_changed_birth_before_signal_do_not_signal(self):
        self.assertEqual(self.run_cleanup(True)['eligible'], [99001])
        self.signal.assert_not_called()
        calls = iter(['boot:100', 'boot:100', 'new-boot:100'])
        with patch.object(machine_status, 'process_birth', side_effect=lambda pid: next(calls, 'new-boot:100')):
            self.assertIn('birth', self.run_cleanup()['kept']['99001'])
        self.signal.assert_not_called()
        calls = iter(['boot:100', 'new-boot:100'])
        with patch.object(machine_status, 'process_birth', side_effect=lambda pid: next(calls, 'new-boot:100')):
            self.assertIn('birth', self.run_cleanup()['kept']['99001'])
        self.signal.assert_not_called()

    def test_standalone_adoption_and_failed_holder_reads_are_retained(self):
        with patch.object(r, 'transcript_process_holders', return_value={99001, 99002}):
            self.assertIn('adopted', self.run_cleanup()['kept']['99001'])
        with patch.object(r, 'transcript_process_holders', return_value=None):
            self.assertIn('unavailable', self.run_cleanup()['kept']['99001'])
        self.signal.assert_not_called()

    def test_holds_tasks_dirty_work_and_failed_owner_get_are_retained(self):
        with patch.object(session_park, 'capacity_holds', return_value=({99001}, set())):
            self.assertIn('lease', self.run_cleanup()['kept']['99001'])
        with patch.object(supervisor, 'task_files', return_value=[{'sid': self.sid}]):
            self.assertIn('background task', self.run_cleanup()['kept']['99001'])
        with patch.object(r, 'git', return_value=(0, ' M important')):
            self.assertIn('uncommitted', self.run_cleanup()['kept']['99001'])
        with patch.object(r, 'hc', side_effect=lambda *a, **k: (0, {'terminals': []}) if a[0] == 'ls' else (-1, None)):
            self.assertIn('unavailable', self.run_cleanup()['kept']['99001'])
        self.signal.assert_not_called()

    def test_holder_probe_treats_errors_as_unknown(self):
        # Exercise the real probe while the cleanup fixture normally mocks it.
        other = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(other)
        with patch.object(supervisor, 'run', return_value=(-1, '')):
            self.assertIsNone(other.transcript_process_holders([self.transcript]))
        with patch.object(supervisor, 'run', return_value=(1, '')):
            self.assertEqual(other.transcript_process_holders([self.transcript]), set())

    def test_malformed_completion_evidence_is_retained(self):
        self.transcript.write_text('[]\n')
        self.assertIn('completion', self.run_cleanup()['kept']['99001'])
        self.signal.assert_not_called()


class Workers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.rollout = Path(self.root) / ("rollout-" + "a" * 36 + ".jsonl")
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {
            "cwd": self.root + "/wt", "git": {"branch": "fix"}}}) + "\n")
        self.term = {"address": "t2", "status": "done", "agent": "codex", "cwd": self.root,
                     "name": "pr-123", "state": "live"}
        self.info = {"address": "t2", "name": "pr-123", "status": {"state": "done"},
                     "status_ms": 1000, "foreground": {"pid": 987654}, "labels": {}}
        self.prs = r.pr_index([{"number": 123, "state": "MERGED", "headRefOid": "abc", "headRefName": "fix"}])
        for obj, name, value in [(r, "hc", (0, self.info)), (r, "worker_transcripts", [self.rollout]),
                                 (r, "worker_open_obligations", False), (session_park, "descendants", []),
                                 (session_park, "capacity_holds", (set(), set())),
                                 (supervisor, "task_files", []), (r, "git", (0, "")),
                                 (r, "tip_merged", True)]:
            p = patch.object(obj, name, return_value=value)
            self.addCleanup(p.stop)
            p.start()

    def verdict(self):
        return r.worker_verdict(self.term, self.root, self.prs, [self.root + "/wt"], "acme/repo", 100000)

    def test_clean_merged_worktree_does_not_deadlock_terminal_cleanup(self):
        self.assertEqual(self.verdict(), "")

    def test_a_worker_with_an_unanswered_report_is_kept_and_a_quiet_one_is_parked(self):
        self.prs["state"][123] = "OPEN"
        self.info["parent"] = "mac/t1"
        self.assertTrue(self.verdict().startswith(r.PARK))
        with self.rollout.open("a") as f:
            f.write(json.dumps({"type": "response_item", "payload": {"type": "function_call", "name": "shell",
                "arguments": json.dumps({"command": 'hc send mac/t1 "PR #123 is green, may I merge?"'})}}) + "\n")
        self.assertIn("its report to mac/t1 is unanswered: PR #123 is green", self.verdict())
        self.assertFalse(self.verdict().startswith(r.PARK))

    def test_codex_facts_use_payload_not_claude_record(self):
        facts = r.transcript_facts(self.rollout)
        self.assertEqual(facts["branches"], {"fix"})
        self.assertEqual(facts["cwds"], {self.root + "/wt"})

    def test_facts_parse_only_what_the_transcript_grew_by(self):
        chat, parsed, step = Path(self.root) / "chat.jsonl", [], r.facts_step
        def add(*rows, end="\n"):
            with chat.open("a") as f:
                f.write("\n".join(json.dumps(x) for x in rows) + end)
        def facts():
            parsed.clear()
            with patch.object(r, "facts_step", side_effect=lambda s, x, o=None: parsed.append(x) or step(s, x)):
                return r.transcript_facts(chat)
        said = lambda text: {"type": "assistant", "cwd": self.root + "/b", "message": {"content": [{"type": "text", "text": text}]}}  # noqa: E731
        add({"type": "user", "cwd": self.root + "/a", "gitBranch": "one"}, *[{"type": "user", "n": n} for n in range(500)])
        self.assertEqual(facts(), {"cwds": {self.root + "/a"}, "branches": {"one"}, "links": []})
        add(said("done https://github.com/acme/app/pull/7"))
        got = facts()
        self.assertEqual((got["cwds"], got["branches"], got["links"]),
                         ({self.root + "/a", self.root + "/b"}, {"one"}, [("acme", "app", "7")]))
        self.assertLessEqual(len(parsed), 2, "the new line, and the last one once more")
        add(said("now https://github.com/acme/app/pull/8"), end="")
        self.assertEqual(facts()["links"], [("acme", "app", "8")], "a last line with no line end counts too")
        chat.write_text(json.dumps({"type": "user", "cwd": self.root + "/c"}) + "\n")
        self.assertEqual(facts(), {"cwds": {self.root + "/c"}, "branches": set(), "links": []}, "a shorter file starts anew")
        with patch.object(r, "FACTS_WAIT_S", 0), patch("transcript_index.fold", side_effect=__import__("transcript_index").Busy("held")):
            with self.assertRaises(ValueError):  # a type both callers catch, and then they keep the terminal
                r.transcript_facts(chat)

    def test_dirty_or_unmerged_worktree_is_parked_not_ended(self):
        r.git.return_value = (0, " M wip")
        self.assertTrue(self.verdict().startswith(r.PARK) and "uncommitted" in self.verdict())
        r.git.side_effect = lambda path, *a, **k: (0, "" if "status" in a else "unique")
        r.tip_merged.return_value = False
        self.assertTrue(self.verdict().startswith(r.PARK) and "unmerged" in self.verdict())

    def test_open_source_is_resume_point_but_completed_helper_can_close(self):
        self.prs["state"][123] = "OPEN"
        self.assertEqual(self.verdict(), r.PARK + "PR #123 is open; this terminal is its resume point")
        self.info["labels"] = {"queue.role": "helper", "queue.state": "done"}
        self.assertEqual(self.verdict(), "")

    def open_draft(self, name="voice-rest-a", tip="feed01", head="feed01", history=("feed01",), holding=("origin/fix-the-rest",), here="feed01 commit: one"):
        """A worker whose own branch has another name than the pull request it pushes to; all it has is its commits."""
        self.term["name"], self.info["status_ms"] = name, 99000000
        self.prs = r.pr_index([{"number": 415, "state": "OPEN", "isDraft": True, "headRefOid": head, "headRefName": "fix-the-rest"}])
        os.makedirs(self.root + "/wt", exist_ok=True)
        r.git.side_effect = lambda path, *a, **k: (0, tip if "rev-parse" in a else "\n".join(history) if "rev-list" in a else here if "reflog" in a else
                                                   "\n".join(holding) if "for-each-ref" in a else "")
        return r.worker_verdict(self.term, self.root, self.prs, [self.root + "/wt"], "acme/repo", 107000)

    def test_a_draft_pushed_from_a_branch_of_another_name_is_found(self):
        """30 Dec 2026: two workers with open drafts were parked as having no pull request, because only the branch names were compared."""
        found = r.PARK + "PR #415 is open; this terminal is its resume point"
        self.assertEqual(self.open_draft(), found, "the same commit")
        self.assertEqual(self.open_draft(tip="feed02", history=("feed02", "feed01"), holding=()), found, "one commit further here")
        self.assertEqual(self.open_draft(head="feed09"), found, "one commit further there")
        self.assertEqual(self.open_draft(name="double-415-c", head="feed09", history=(), holding=()), found, "its own name says it")
        for here in ("feed01 checkout: moving from main to feed01", "feed01 merge origin/x: Fast-forward", "feed01 pull: Fast-forward", "feed77 commit: of its own", ""):
            self.assertEqual(self.open_draft(here=here), r.PARK + "reads PR #415, which is open and not its own", here)
        for here in ("commit (amend): one", "commit (merge): one", "rebase (pick): one", "rebase -i (squash): one", "cherry-pick: one", "merge origin/main: Merge made by the 'ort' strategy."):
            self.assertEqual(self.open_draft(here="feed01 " + here), found, here)
        nobody = self.open_draft(name="ticket-3706-a", head="feed09", holding=("origin/another",))
        self.assertIn("no PR of this repo found", nobody)
        self.assertIn("no PR of this repo found", self.open_draft(head="feed09", history=()), "a branch that adds nothing belongs to no pull request")

    def test_a_done_helper_with_a_commit_nobody_else_has_is_parked(self):
        """Its own commit lay on top of somebody else's open pull request, and its terminal would have ended with no resume note."""
        self.info["labels"] = {"queue.role": "helper", "queue.state": "done"}
        r.tip_merged.return_value = False
        for name in ("read-it-a", "pr-415"):
            with self.subTest(name), patch.object(r, "github_heads"), patch.object(r, "on_github", side_effect=lambda path, tip, heads: tip == "feed01"):
                self.assertEqual(self.open_draft(name=name, here=""), "", "it only read what the remote has")
                self.assertIn("unmerged work", self.open_draft(name=name, here="feed02 commit: mine", tip="feed02", history=("feed02", "feed01"), holding=()))

    def test_what_cannot_be_read_parks_nobody(self):
        self.term["name"], self.info["status_ms"] = "voice-rest-a", 99000000
        self.prs = r.pr_index([])
        os.makedirs(self.root + "/wt")
        look = lambda: r.worker_verdict(self.term, self.root, self.prs, [self.root + "/wt"], "acme/repo", 107000)  # noqa: E731
        self.assertIn("no PR of this repo found", look())
        r.git.side_effect = lambda path, *a, **k: (128, "")
        self.assertIn("could not be read", look())
        self.assertFalse(look().startswith(r.PARK))
        r.git.side_effect = None
        with patch.object(supervisor, "task_files", return_value=[{"sid": self.rollout.stem[-36:], "path": "/task"}]), \
                patch.object(supervisor, "run", return_value=(-1, "")):
            self.assertIn("could not be read", look(), "a background job nobody could look for")
        with self.assertRaises(ValueError):  # both callers keep the terminal then
            r.transcript_facts(Path(self.root) / "gone.jsonl")

    def listing(self, *answers):
        """pr_list on these answers of gh, in turn: (exit code, rows or text)."""
        left = list(answers)
        def run(cmd, **_):
            code, rows = left.pop(0)
            return subprocess.CompletedProcess(cmd, code, rows if isinstance(rows, str) else json.dumps(rows), "")
        with tempfile.TemporaryDirectory() as folder, patch.object(r, "STATE", Path(folder)), patch.object(r, "PR_LIMIT", 2), \
                patch.dict(os.environ, AGENT_SESSION_REAPER_PRS=""), patch.object(r.subprocess, "run", side_effect=run):
            got = r.pr_list(self.root)
            self.assertEqual(got is None, not list(Path(folder).glob("*.prs.json")), "what could not be read is kept as an answer")
        self.assertEqual(left, [])
        return got

    def test_an_unread_or_cut_list_of_pull_requests_is_not_an_empty_one(self):
        row = lambda n, state="MERGED": {"number": n, "state": state, "headRefName": "b%d" % n, "headRefOid": "c%d" % n}  # noqa: E731
        self.assertEqual(self.listing((0, [])), [])
        for bad in ((1, ""), (0, ""), (0, {"message": "API rate limit exceeded"})):
            self.assertIsNone(self.listing(bad), bad)
        self.assertEqual([x["number"] for x in self.listing((0, [row(9), row(8)]), (0, [row(8, "OPEN"), row(3, "OPEN")]))], [9, 8, 3], "an old open one is past the limit")
        self.assertIsNone(self.listing((0, [row(9), row(8)]), (1, "")), "a cut list says nothing about old ones")
        with patch.object(r, "hc", return_value=(0, {"terminals": [self.term]})), patch.object(r, "pr_list", return_value=None):
            self.assertEqual(r.finished_workers(self.root, False), {"skipped": "PR list unavailable"})
        for rows, open_ in (([row(7, "OPEN")], True), ([row(7)], False), (None, True)):
            with patch.object(r, "pr_list", return_value=rows):
                self.assertIs(r.pr_still_open(self.root, "7"), open_, rows)

    def test_superseded_source_needs_live_replacement(self):
        self.prs["state"][123] = "OPEN"
        self.info["labels"] = {"queue.state": "superseded", "queue.resume": "t3"}
        r.hc.side_effect = lambda *a, **k: (0, self.info if a[1] == "t2" else {"state": "live"})
        self.assertEqual(self.verdict(), "")
        r.hc.side_effect = lambda *a, **k: (0, self.info if a[1] == "t2" else {"state": "exited"})
        self.assertTrue(self.verdict().startswith(r.PARK))

    def test_protected_or_resumed_or_recent_terminal_stays(self):
        self.info["labels"] = {"role": "orchestrator"}
        self.assertIn("protected", self.verdict())
        self.info["labels"] = {"role": "reviewer"}
        self.assertIn("protected", self.verdict())
        self.info["labels"] = {"queue.role": "walk"}
        self.assertEqual(self.verdict(), "walk owner")
        self.info["status"]["state"] = "blocked"   # a live permission or question prompt waits on a human
        self.assertIn("active", self.verdict())
        self.info["status"]["state"] = "done"
        self.info["labels"] = {}
        self.info["status"]["state"] = "working"
        self.assertIn("active", self.verdict())
        self.info["status"]["state"] = "done"
        self.info["status_ms"] = 100000000
        self.assertIn("finished less", self.verdict())

    def test_open_obligation_capacity_hold_and_live_task_each_retain(self):
        r.worker_open_obligations.return_value = True
        self.assertEqual(self.verdict(), "has an open obligation", "open work is kept, never parked as idle")
        supervisor.task_files.return_value = [{"sid": "a" * 36, "path": "/task"}]
        with patch.object(supervisor, "holders_of", return_value={"/task": [1234]}):
            self.assertIn("background", self.verdict(), "a live background job is never parked, item or not")
        supervisor.task_files.return_value = []
        r.worker_open_obligations.return_value = False
        session_park.capacity_holds.return_value = ({987654}, set())
        self.assertIn("lease", self.verdict())
        session_park.capacity_holds.return_value = (set(), set())
        supervisor.task_files.return_value = [{"sid": "a" * 36, "path": "/task"}]
        with patch.object(supervisor, "holders_of", return_value={"/task": [1234]}):
            self.assertIn("background", self.verdict())

    def test_missing_transcript_and_unknown_pr_keep(self):
        r.worker_transcripts.return_value = []
        self.assertIn("transcript", self.verdict())
        r.worker_transcripts.return_value = [self.rollout]
        self.term["name"] = "pr-999"
        self.assertIn("unavailable", self.verdict())

    def test_process_bound_codex_rollouts_only(self):
        # Use a real descriptor belonging to this test process, not a cwd/latest guess.
        actual = self.rollout.open()
        self.addCleanup(actual.close)
        # The function itself is available by reloading, while all other tests mock discovery.
        other = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(other)
        paths = other.worker_transcripts({"foreground": {"pid": os.getpid()}}, "codex")
        self.assertIn(self.rollout, paths)

    def test_claude_launcher_binds_only_live_child_session_records(self):
        other = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(other)
        sessions = Path(self.root) / 'sessions'
        sessions.mkdir()
        projects = Path(self.root) / 'projects' / 'repo'
        projects.mkdir(parents=True)
        sid = '11111111-2222-4333-8444-555555555555'
        transcript = projects / (sid + '.jsonl')
        transcript.write_text('{}\n')
        (sessions / '222.json').write_text(json.dumps({'sessionId': sid}))
        with patch.object(other, 'AGENT_SESSIONS_DIR', sessions), patch.object(other.learning, 'PROJECTS', projects.parent), \
                patch.object(session_park, 'descendants', return_value=[222]):
            self.assertEqual(other.worker_transcripts({'foreground': {'pid': 111}}, 'claude-code'), [transcript])
        with patch.object(other, 'AGENT_SESSIONS_DIR', sessions), patch.object(other.learning, 'PROJECTS', projects.parent), \
                patch.object(session_park, 'descendants', return_value=[]):
            self.assertEqual(other.worker_transcripts({'foreground': {'pid': 111}}, 'claude-code'), [])

    def test_resumed_turn_is_rechecked_before_kill(self):
        calls = []
        self.term["_proof_status_ms"], self.term["_proof_pid"] = 1000, 987654
        def hc(*args, **kwargs):
            calls.append(args)
            if args[0] == "ls":
                return 0, {"terminals": [self.term]}
            return 0, dict(self.info, status_ms=2000)
        with patch.object(r, "hc", side_effect=hc), patch.object(r, "pr_list", return_value=[]), \
                patch.object(r, "origin_slug", return_value="acme/repo"), \
                patch.object(r, "worktrees", return_value=[]), patch.object(r, "worker_verdict", return_value=""), \
                patch.object(session_park, "record_pass"):
            out = r.finished_workers(self.root, False)
        self.assertFalse(any(a[0] == "kill" for a in calls))
        self.assertIn("changed", out["kept"]["t2 pr-123"])

    def finished(self, verdict, pressure_hours=None):
        calls = []
        self.term.update(_proof_status_ms=1000, _proof_pid=987654)
        def hc(*args, **kwargs):
            calls.append(args)
            return (0, {"terminals": [self.term]}) if args[0] == "ls" else (0, self.info)
        with patch.object(r, "hc", side_effect=hc), patch.object(r, "pr_list", return_value=[]), \
                patch.object(r, "origin_slug", return_value="acme/repo"), patch.object(r, "child_receipts", return_value={}), \
                patch.object(r, "worktrees", return_value=[]), patch.object(r, "worker_verdict", return_value=verdict), \
                patch.object(session_park, "park", return_value=[{"address": "t2"}]) as park, \
                patch.object(session_park, "record_pass") as record:
            out = r.finished_workers(self.root, False, pressure_hours)
        self.assertEqual([c.args[0] for c in record.call_args_list], [out])
        return out, calls, park

    def test_open_item_worker_is_parked_with_its_item_and_not_killed_directly(self):
        out, calls, park = self.finished(r.PARK + "PR #123 is open; this terminal is its resume point")
        self.assertEqual(out["parked"], ["t2 pr-123: PR #123 is open; this terminal is its resume point"])
        self.assertFalse(any(a[0] == "kill" for a in calls), "parking goes through session_park.park")
        row = park.call_args.args[0][0]
        self.assertEqual((row["address"], row["item"]), ("t2", "PR #123 is open; this terminal is its resume point"))

    def test_finished_worker_is_ended_and_kept_worker_is_untouched(self):
        out, calls, park = self.finished("")
        self.assertEqual(out["ended"], ["t2 pr-123"])
        park.assert_not_called()
        out, calls, park = self.finished("walk owner")
        self.assertEqual(out["kept"], {"t2 pr-123": "walk owner"})
        self.assertFalse(any(a[0] == "kill" for a in calls))
        park.assert_not_called()

    def test_pressure_lowers_the_idle_line_only_for_that_pass(self):
        seen = []
        with patch.object(r, "worker_verdict", side_effect=lambda *a: seen.append(r.DONE_IDLE_HOURS) or "kept"), \
                patch.object(session_park, "record_pass"), \
                patch.object(r, "hc", return_value=(0, {"terminals": [self.term]})), \
                patch.object(r, "pr_list", return_value=[]), patch.object(r, "worktrees", return_value=[]), \
                patch.object(r, "origin_slug", return_value="acme/repo"):
            r.finished_workers(self.root, False, 0.5)
        self.assertEqual(seen, [0.5])
        self.assertEqual(r.DONE_IDLE_HOURS, 2.0)
        import machine_allocator
        # The tuned bar is this machine's own state: read live, the test failed on the one machine where it stands over 2 h.
        for minutes, hours in ((30, 0.5), (240, 2.0)):
            with patch.object(session_park, "pressure_reason", return_value="load 3.10 per core at or over 1.5"), \
                    patch.object(machine_allocator, "thresholds", return_value={"park_idle_min": minutes}):
                self.assertEqual(r.pressure_idle_hours(), hours)
        with patch.object(session_park, "pressure_reason", return_value=""):
            self.assertIsNone(r.pressure_idle_hours())

    def test_children_are_signalled_only_with_the_same_birth_receipt(self):
        with patch.object(r, 'process_birth', side_effect=lambda pid: {12001: 'same', 12002: 'new'}.get(pid, '')), \
                patch.object(r.os, 'kill') as kill:
            out = r.stop_owned_children({12001: 'same', 12002: 'old', 12003: 'gone'})
        self.assertEqual(out['signalled'], [12001])
        self.assertEqual(kill.call_count, 1)
        self.assertEqual(kill.call_args.args, (12001, r.signal.SIGTERM))



class OnePass(unittest.TestCase):
    """One cleanup pass per machine: an owed one waits for its turn, any other leaves its repo due."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state, self.swept, self.parked, self.logged = Path(tmp.name) / "state", [], [], []
        self.pressure = None
        for name, value in [("STATE", self.state), ("MACHINE_WAIT_S", 20), ("ENDED_WAIT_S", 0), ("MERGE_LAG_S", 0)]:
            p = patch.object(r, name, value)
            p.start()
            self.addCleanup(p.stop)
        for name, fn in [("fixture_repo", lambda repo: False), ("sim_lifecycle", lambda *a: {}), ("floor_check", lambda: []),
                         ("sweep", lambda repo, *a: self.swept.append(repo) or {"removed": []}),
                         ("finished_workers", lambda repo, dry, hours=None: self.parked.append(repo) or {}),
                         ("stale_spaces", lambda dry: {}), ("pressure_idle_hours", lambda: self.pressure),
                         ("trigger_remotes", lambda repo: {}), ("pr_still_open", lambda *a: False), ("log", self.logged.append)]:
            p = patch.object(r, name, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)
        self.state.mkdir()

    def other_pass(self):
        """Another process at work: a lock taken through its own open file."""
        fh = open(self.state / "machine.lock", "a")
        r.fcntl.flock(fh, r.fcntl.LOCK_EX)
        self.addCleanup(fh.close)
        return fh

    def after(self, seconds, do):
        import threading
        timer = threading.Timer(seconds, do)
        timer.start()
        self.addCleanup(timer.join)

    def test_an_ordinary_event_leaves_its_repo_due_while_another_pass_works(self):
        busy = self.other_pass()
        began = time.monotonic()
        r.run_once("/repo/a", [], "SessionStart", "s")
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual((self.swept, self.parked), ([], []))
        self.assertIn("another cleanup pass", self.logged[-1]["skipped"])
        busy.close()
        r.run_once("/repo/a", [], "SessionStart", "s")
        self.assertEqual(self.swept, ["/repo/a"], "the next event sweeps it: nothing was marked as done")
        r.run_once("/repo/a", [], "SessionStart", "s")
        self.assertEqual(self.swept, ["/repo/a"], "and then the hourly rest holds")

    def test_a_merge_waits_for_its_turn_and_gets_its_run(self):
        busy = self.other_pass()
        self.after(1.5, busy.close)
        r.run_once("/repo/a", [], "PRDone", "s")
        self.assertEqual(self.swept, ["/repo/a"])

    def test_the_end_of_a_task_worktree_waits_too_and_its_repo_is_due_when_its_turn_never_came(self):
        r.run_once("/repo/a", [], "SessionStart", "s")
        busy = self.other_pass()
        with patch.object(r, "MACHINE_WAIT_S", 0):
            r.run_once("/repo/a", ["/wt/one"], "SessionEnd", "s")
        self.assertEqual(self.swept, ["/repo/a"])
        busy.close()
        r.run_once("/repo/a", [], "SessionStart", "s")
        self.assertEqual(self.swept, ["/repo/a"] * 2, "the hourly rest does not hide the pass that never came")

    def test_one_pass_serves_the_merges_asked_before_it_began(self):
        busy, key = self.other_pass(), r.hashlib.sha1(b"/repo/a").hexdigest()[:16]
        self.after(1.2, lambda: ((self.state / f"{key}.merge-stamp").touch(), busy.close()))
        with patch.object(r, "floor_check", return_value=[("/", 0.1)]), patch("state_retention.record_sweep") as missed:
            r.run_once("/repo/a", [], "PRDone", "s")
        self.assertEqual(self.swept, [], "the pass that began meanwhile has seen this merge")
        missed.assert_not_called()
        time.sleep(0.05)
        r.run_once("/repo/a", [], "PRDone", "s")
        self.assertEqual(self.swept, ["/repo/a"], "a later merge gets its own")

    def test_a_pressured_machine_parks_each_repo_at_most_every_few_minutes(self):
        for repo in ("/repo/a", "/repo/b"):
            r.run_once(repo, [], "SessionStart", "s")
        self.parked.clear()
        self.pressure = 0.5
        for stamp in self.state.glob("*.pressure-stamp"):
            os.utime(stamp, (time.time() - r.PRESSURE_AGAIN_S - 1,) * 2)
        for repo in ("/repo/a", "/repo/a", "/repo/b", "/repo/b"):
            r.run_once(repo, [], "SessionStart", "s")
        self.assertEqual(self.parked, ["/repo/a", "/repo/b"], "one repo's events never use up another repo's turn")

    def test_two_starts_at_once_give_one_pass(self):
        code = ("import importlib.util,sys,time,pathlib\n"
                "s=importlib.util.spec_from_file_location('m',sys.argv[1]);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n"
                "m.fixture_repo=lambda r:False;m.sim_lifecycle=lambda *a:{};m.floor_check=lambda:[];m.stale_spaces=lambda d:{}\n"
                "m.finished_workers=lambda *a:{};m.pressure_idle_hours=lambda:None\n"
                "m.sweep=lambda repo,*a:(print('sweep',flush=True),time.sleep(4),{'removed':[]})[-1]\n"
                "m.run_once(sys.argv[2],[],'SessionStart','s')\n")
        env = {**os.environ, "AGENT_SESSION_REAPER_STATE": str(self.state)}
        started = [subprocess.Popen([sys.executable, "-c", code, str(HERE / "session-reaper.py"), repo], env=env,
                                    stdout=subprocess.PIPE, text=True) for repo in ("/repo/a", "/repo/b")]
        self.assertEqual(sum(p.communicate(timeout=60)[0].count("sweep") for p in started), 1)

    def test_a_pass_waits_for_simons_share_before_it_takes_the_turn_and_parking_waits_for_nothing(self):
        order, free = [], [False]

        def step_aside(what, seconds):
            with open(self.state / "machine.lock", "a") as other:
                r.fcntl.flock(other, r.fcntl.LOCK_EX | r.fcntl.LOCK_NB)  # raises when this pass holds the turn while it waits
            order.append(("waits", seconds))
            return free[0]
        with patch.object(r.host_platform, "step_aside", side_effect=step_aside), patch.object(r, "docker_firewall", return_value={}), \
                patch.object(r, "supervise"), patch.object(r, "pressure_park", side_effect=lambda event: order.append("parks") or {}), \
                patch.object(r, "tick_passes", side_effect=lambda event: order.append("works") or []):
            r.tick("MachineHealth")
            self.assertEqual(order, ["parks", ("waits", 60), "works"], "its caller ends it after 125 s")
            order.clear()
            os.utime(self.state / "tick.pressure-stamp", (time.time() - 400,) * 2)
            with open(self.state / "tick.lock", "a") as waits:
                r.fcntl.flock(waits, r.fcntl.LOCK_EX)
                self.assertEqual((r.tick("Wake"), r.tick("Wake"), order), ([], [], ["parks"]), "a tick beside one that waits parks, once in five minutes")
            with r.machine_turn() as mine:
                self.assertFalse(mine, "a pass that may not wait leaves the work to a later one")
            with r.machine_turn(parks=True) as mine:
                self.assertTrue(mine)
            free[0] = True
            with r.machine_turn() as mine:
                self.assertTrue(mine)

    def test_a_merge_reaches_the_other_machines_before_it_waits_for_a_turn(self):
        order = []
        with patch.object(r, "trigger_remotes", side_effect=lambda repo: order.append("servers") or {}), \
                patch.object(r.host_platform, "step_aside", side_effect=lambda *a: order.append("waits") or True), \
                patch.object(r, "MERGE_LAG_S", 0):
            r.run_once("/repo/a", [], "PRDone", "s", pr="7")
            self.assertEqual(order, ["servers", "waits"])
            order.clear()
            with patch.object(r, "pr_still_open", return_value=True):
                r.run_once("/repo/a", [], "PRDone", "s", pr="7")
            self.assertEqual(order, ["waits", "servers", "waits"])

    def test_a_tick_waits_for_its_turn_and_a_second_tick_does_not_queue_behind_it(self):
        with patch.object(r, "docker_firewall", return_value={}), patch.object(r, "supervise") as supervise, \
                patch.object(r, "pressure_park", return_value={}), patch.object(r, "tick_passes", return_value=["done"]) as passes:
            busy = self.other_pass()
            self.after(1.5, busy.close)
            self.assertEqual(r.tick("Wake"), ["done"])
            busy = self.other_pass()
            began = time.monotonic()
            with patch.object(r, "TICK_WAIT_S", {"MachineHealth": 0}):
                self.assertEqual(r.tick("MachineHealth"), [], "a caller with little time leaves the work to the pass at it")
            self.assertLess(time.monotonic() - began, 10, "and does not wait as long as the other ticks")
            self.assertEqual(supervise.call_count, 2)
            with open(self.state / "tick.lock", "a") as one:
                r.fcntl.flock(one, r.fcntl.LOCK_EX)
                self.assertEqual(r.tick("Wake"), [])
            self.assertEqual((passes.call_count, supervise.call_count), (1, 2))


class StackHandoff(unittest.TestCase):
    """A done worker beside a quiet preview stack (2026-12-21: two Reviewer children idle 90 h kept by a stack lease
    quiet 95 h, the stack kept because its owner's terminal lived): it no longer protects the worker forever. Its own
    stack is stopped with it after a hand-off check with its parent; a stack in use, a keep marker or a simulator
    claim still keeps it."""
    SID = "a" * 36

    def setUp(self):
        Workers.setUp(self)
        self.ws = self.root + "/wt"
        session_park.capacity_holds.return_value = (set(), {self.ws})
        self.stacks = {self.ws: {"owner": self.SID, "kept": False, "quiet_min": 5700, "quiet_line_min": 120}}
        p = patch.object(session_park, "stack_holds", side_effect=lambda now=None: self.stacks)
        self.addCleanup(p.stop)
        p.start()
        self.info["parent"] = "t14j"

    verdict = Workers.verdict

    def test_a_walk_owner_never_gets_a_hand_off_label(self):
        self.info["labels"] = {"queue.role": "walk"}
        self.assertEqual(self.verdict(), "walk owner")

    def test_a_stack_in_use_a_keep_marker_or_a_simulator_claim_keeps_the_worker(self):
        self.stacks[self.ws]["quiet_min"] = 30
        self.assertIn("in use", self.verdict())
        self.stacks[self.ws].update(quiet_min=5700, kept=True)
        self.assertIn("kept", self.verdict())
        self.stacks.clear()
        self.assertIn("simulator claim", self.verdict())

    def test_another_sessions_quiet_stack_does_not_hold_the_worker(self):
        self.stacks[self.ws]["owner"] = "b" * 36
        self.assertEqual(self.verdict(), "")

    def test_own_quiet_stack_opens_the_hand_off_then_waits_then_stops_with_the_worker(self):
        self.assertTrue(self.verdict().startswith(r.HANDOFF))
        self.info["labels"] = {"cleanup.handoff": "90000"}
        self.assertIn("waiting for the fleet pass", self.verdict())
        self.info["labels"]["cleanup.notified"] = str(100000 - 60)
        self.assertIn("open until", self.verdict())
        self.info["labels"]["cleanup.keep"] = "1"
        self.assertIn("kept its stack", self.verdict())
        del self.info["labels"]["cleanup.keep"]
        self.info["labels"]["cleanup.notified"] = str(100000 - r.HANDOFF_WAIT_S - 1)
        term = dict(self.term)
        self.assertEqual(r.worker_verdict(term, self.root, self.prs, [self.ws], "acme/repo", 100000), "")
        self.assertEqual(term["_stacks"], {self.ws: self.SID})

    def test_no_parent_counts_the_wait_from_the_hand_off_label(self):
        del self.info["parent"]
        self.info["labels"] = {"cleanup.handoff": str(100000 - r.HANDOFF_WAIT_S - 1)}
        self.assertEqual(self.verdict(), "")

    def run_pass(self, verdict, stacks=None):
        calls = []
        def fake_verdict(term, *a):
            if stacks:
                term["_stacks"] = stacks
            if verdict.startswith(r.HANDOFF):
                term["_handoff"] = [self.ws]
            return verdict
        def hc(*args, **kwargs):
            calls.append(args)
            return (0, {"terminals": [self.term]}) if args[0] == "ls" else (0, self.info)
        self.term.update(_proof_status_ms=1000, _proof_pid=987654)
        with patch.object(r, "hc", side_effect=hc), patch.object(r, "pr_list", return_value=[]), \
                patch.object(r, "origin_slug", return_value="acme/repo"), patch.object(r, "child_receipts", return_value={}), \
                patch.object(r, "worktrees", return_value=[]), patch.object(r, "worker_verdict", side_effect=fake_verdict), \
                patch.object(r, "stop_worker_stacks", return_value=["stopped stack wt"]) as stop, \
                patch.object(session_park, "record_pass"):
            out = r.finished_workers(self.root, False)
        return out, calls, stop

    def test_the_pass_labels_the_hand_off_and_kills_nothing(self):
        out, calls, stop = self.run_pass(r.HANDOFF + "stack hand-off check opened with its parent: x")
        labels = [a for a in calls if a[0] == "label"]
        self.assertEqual(len(labels), 1)
        self.assertTrue(labels[0][2].startswith("cleanup.handoff="))
        self.assertFalse(any(a[0] == "kill" for a in calls))
        stop.assert_not_called()
        self.assertIn("hand-off", out["kept"]["t2 pr-123"])

    def test_an_ended_worker_stops_its_own_stack_after_the_kill(self):
        out, calls, stop = self.run_pass("", {self.ws: self.SID})
        self.assertEqual(out["ended"], ["t2 pr-123"])
        self.assertTrue(any(a[0] == "kill" for a in calls))
        self.assertEqual(out["stacks"], {"t2": ["stopped stack wt"]})

    def test_a_login_helper_tab_idle_past_the_line_ends_without_a_transcript(self):
        r.worker_transcripts.return_value = []
        self.term["name"] = self.info["name"] = "claude-login-mac"
        self.assertEqual(self.verdict(), "")
        self.term["name"] = self.info["name"] = "pr-123"
        self.assertIn("transcript", self.verdict())


class Fleet(unittest.TestCase):
    """The wake cadence: one detached tick per registry machine at most every FLEET_DEBOUNCE_S, and the stack
    hand-off relayed to the worker's parent exactly once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for obj, name, value in [(r, "STATE", Path(self.tmp.name)), (r, "log", None)]:
            p = patch.object(obj, name, value) if name == "STATE" else patch.object(obj, name)
            self.addCleanup(p.stop)
            p.start()
        import machine_allocator
        reg = {"machines": [{"name": "mac", "local": True}, {"name": "box", "herdr": "box-h", "local": False}]}
        p = patch.object(machine_allocator, "read_registry", return_value=reg)
        self.addCleanup(p.stop)
        p.start()
        import ended_sessions
        p = patch.object(ended_sessions, "named_here", return_value={"027699948789", "/tmp/demo"})
        self.named = p.start()
        self.addCleanup(p.stop)

    def test_the_pass_carries_the_names_and_none_goes_out_when_they_are_unreadable(self):
        sent = []
        def popen(argv, **kw):
            sent.append((argv, kw["stdin"].read().decode()))
        with patch.multiple(r, relay_handoffs=lambda *_: {}, relay_ended=lambda *_: {}, relay_lost=lambda *_: {}):
            r.fleet("Wake", now=1_000_000, popen=popen)
            self.named.side_effect = OSError("unreadable")
            r.fleet("Wake", now=r.time.time() + 1e6, popen=popen)
        self.assertEqual(sent[1][0][4], "-i")
        self.assertIn("027699948789\n", sent[1][1])
        with tempfile.TemporaryDirectory() as home:
            subprocess.run(["sh", "-c", "true" + r.SWEEP_PASS % {"now": 1}], input=sent[1][1], text=True, check=True, env=dict(os.environ, HOME=home))
            self.assertIn("/tmp/demo", (Path(home) / ".config/agents/ended-sessions-sweep.pass").read_text().split())
        self.assertNotIn("ended-sessions-sweep", sent[3][0][-1])
        self.assertEqual((sent[0][1], sent[3][1]), ("", ""))

    def test_the_remote_start_runs_before_the_shell_exits(self):
        """Run the real command under sh with fakes: the unit start must have run when sh returns, since hc exec ends
        everything left behind (a trailing `&` once backgrounded the whole list and nothing started)."""
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp)
            (fake / "systemctl").write_text('#!/bin/sh\necho "$@" > "%s/started"\n' % tmp)
            (fake / "systemctl").chmod(0o755)
            cmd = r.REMOTE_TICK % {"unit": r.UNIT, "event": "Wake"}
            env = dict(os.environ, PATH=str(fake) + os.pathsep + os.environ["PATH"], HOME=tmp)
            subprocess.run(["sh", "-c", cmd], env=env, timeout=10, check=True)
            self.assertIn("start --no-block agents-session-reaper.service", (fake / "started").read_text())
            (fake / "systemctl").write_text("#!/bin/sh\nexit 1\n")  # no unit: the nohup fallback, still a child
            fallback = subprocess.run(["sh", "-c", cmd + "; echo after"], env=env, timeout=10, capture_output=True,
                                      text=True)
            self.assertEqual(fallback.stdout.strip(), "after")

    def test_each_machine_gets_one_detached_tick_per_window(self):
        started = []
        popen = lambda argv, **kw: started.append((argv, kw.get("start_new_session")))
        with patch.multiple(r, relay_handoffs=lambda *_: {}, relay_ended=lambda *_: {}, relay_lost=lambda *_: {}):
            out = r.fleet("Wake", now=1_000_000, popen=popen)
            self.assertEqual(out["kicked"], ["mac", "box"])
            self.assertEqual(started[0][0][-3:], ["tick", "--event", "Wake"])
            self.assertEqual(started[1][0][:4], ["hc", "exec", "--on", "box-h"])
            remote = started[1][0][-1]
            # hc exec ends a nohup child on return; the box's own installed reaper unit outlives it, nohup only
            # where that unit is absent (the fix for a first fleet kick that started no remote tick).
            self.assertTrue(remote.startswith("systemctl --user start --no-block agents-session-reaper.service"))
            self.assertIn("|| { nohup python3", remote)
            self.assertIn("session-reaper.py\" tick --event Wake", remote)
            self.assertTrue(all(detached for _, detached in started))
            again = r.fleet("Wake", popen=popen)
        self.assertEqual(again["kicked"], [])
        self.assertEqual(sorted(again["skipped"]), ["box", "mac"])

    def test_the_nightly_run_gives_the_other_machines_their_yes_and_starts_nothing_here(self):
        started = []
        with patch.multiple(r, relay_handoffs=lambda *_: {}, relay_ended=lambda *_: {}, relay_lost=lambda *_: {}):
            out = r.fleet("Nightly", now=1_000_000, popen=lambda argv, **kw: started.append(argv), others=True)
        self.assertEqual((out["kicked"], len(started)), (["box"], 1))

    def test_a_mac_elsewhere_gets_its_hour_from_here_over_ssh(self):
        """31 Dec 2026: `hc exec` ended the round it had started on a Mac, so "kicked" stood here and nothing ran there."""
        started, rows = [], [dict(name="mac", local=True, audit={"os": "macos"}), dict(name="box", herdr="box-h", ssh="u@box", audit={"os": "linux"}),
                             dict(name="mini", herdr="mini-h", ssh="u@mini", audit={"os": "macos"})]
        with patch.multiple(r, relay_handoffs=lambda *_: {}, relay_ended=lambda *_: {}, relay_lost=lambda *_: {}), \
                patch("machine_allocator.read_registry", return_value={"machines": rows}):
            out = r.fleet("Hourly", now=1_000_000, popen=lambda argv, **kw: started.append(argv), no_timer=True)
        self.assertEqual((out["kicked"], len(started), started[0][0]), (["mini"], 1, "ssh"))
        self.assertIn("u@mini", started[0])
        self.assertIn("tick --event Hourly", started[0][-1])

    def test_the_hand_off_reaches_the_parent_once(self):
        info = {"address": "box/t11w", "name": "preview-worker", "parent": "t14j", "status": {"state": "done"},
                "status_ms": 1000, "labels": {"cleanup.handoff": "5000", "cleanup.stack": "/w/preview"}}
        calls = []
        def hc(*args, **kwargs):
            calls.append(args)
            if args[0] == "ls":
                return 0, {"terminals": [{"address": "box/t11w", "agent": "claude-code", "state": "live"}]}
            return 0, info
        with patch.object(r, "hc", side_effect=hc):
            out = r.relay_handoffs(9000)
            self.assertEqual(out["sent"], ["box/t11w -> t14j"])
            send = next(a for a in calls if a[0] == "send")
            self.assertEqual(send[1], "t14j")
            self.assertIn("hc label box/t11w cleanup.keep=1", send[2])
            self.assertIn(("label", "box/t11w", "cleanup.notified=9000"), calls)
            info["labels"]["cleanup.notified"] = "9000"
            calls.clear()
            self.assertEqual(r.relay_handoffs(9500)["sent"], [])
            self.assertFalse(any(a[0] == "send" for a in calls))

    def test_a_report_that_arrived_after_all_is_not_sent_again(self):
        text = 'PR 1757 is done:\n"PASS" on every check, nothing left for you to do'
        entry = lambda kind, stamp: json.dumps({"type": kind, "timestamp": stamp, "message": {"content": "[from box/t9] " + text}}) + "\n"  # noqa: E731
        at = 1766534400.0  # 2025-12-24T00:00:00Z
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "s.jsonl"
            with patch.object(r, "hc", return_value=(0, {"state": "live", "agent": "claude-code"})), \
                    patch.object(r, "worker_transcripts", return_value=[path]):
                for lines, want, why in ((entry("user", "2025-12-23T23:58:00.000Z"), True, "read 2 minutes before the refusal"),
                                         (entry("assistant", "2025-12-23T23:58:00.000Z"), False, "only quoted by the reader"),
                                         (entry("user", "2025-12-23T20:00:00.000Z"), False, "an older message with the same words"),
                                         ('{"type": "user"}\n', False, "absent")):
                    path.write_text(lines)
                    self.assertEqual(r.arrived("t1", text, at - r.ARRIVED_EARLY_S), want, why)
                path.write_text(entry("user", "2025-12-23T23:58:00.000Z"))
                self.assertFalse(r.arrived("t1", "PASS", at - 600), "a short text proves nothing")
                import machine_allocator
                said, asked = {"out": "arrived\n"}, []
                def there(argv, **kw):
                    asked.append((argv, kw.get("input")))
                    return subprocess.CompletedProcess(argv, 0, said["out"], "")
                with patch.object(machine_allocator, "run_hc", side_effect=there), patch.object(machine_allocator, "left_alone", return_value={}):
                    self.assertTrue(r.arrived("box/t1", text, at - 600), "its own machine shows that it was read")
                    said["out"] = "not shown\n"
                    self.assertFalse(r.arrived("box/t1", text, at - 600))
                    with patch.object(machine_allocator, "left_alone", return_value={"box": "quiet on his order"}):
                        self.assertFalse(r.arrived("box/t1", text, at - 600))
                self.assertEqual([(a[:4], a[-2:], given) for a, given in asked], [(["hc", "exec", "--on", "box"], ["t1", repr(at - 600)], text)] * 2,
                                 "asked there, and not on a machine he put to sleep or ruled out")
                out = io.StringIO()
                with patch.object(sys, "stdin", io.StringIO(text)), contextlib.redirect_stdout(out):
                    r.main(["arrived", "t1", repr(at - r.ARRIVED_EARLY_S)])
                self.assertEqual(out.getvalue(), "arrived\n", "what the other machine is asked")
        labels, kept = {"report.lost": "1", "report.file": "/h/.agents/state/worker-liveness/lost-reports/t9.json"}, []
        info = {"address": "t9", "name": "pr-1757", "parent": "t1", "state": "live", "cwd": "/r"}
        def hc(*a, **kw):
            kept.append(a[0])
            return (0, {"to": "t1", "text": text, "at": at}) if a[0] == "file" else (0, {})
        with patch.object(r, "labelled", return_value=[("t9", info, labels)]), patch.object(r, "hc", side_effect=hc), \
                patch.object(r, "arrived", return_value=True):
            self.assertEqual(r.relay_lost(at)["sent"], ["t9 -> sent before"])
        self.assertEqual(kept, ["file", "label", "label", "get"], "it was sent a second time")

    def test_a_lost_report_reaches_whoever_leads_now(self):
        kept = "/h/.agents/state/worker-liveness/lost-reports/t9.json"
        labels = {"report.lost": "1", "report.file": kept}
        rows = {"box/t9": {"address": "box/t9", "name": "pr-1757", "parent": "t1", "state": "finished", "cwd": "/r", "labels": labels},
                "t1": {"address": "t1", "state": "finished", "parent": None}, "t17y": {"address": "t17y", "state": "live"}}
        files, sent, calls = {kept: {"to": "t17y", "text": "#1757 done, PASS", "at": 1000}}, [], []
        code = {"send": 1, "label": 0}
        def hc(*a, **kw):
            calls.append(a)
            if a[0] == "ls":
                return 0, {"terminals": [{"address": "box/t9"}] if labels["report.lost"] == "1" else []}
            if a[0] == "get":
                return 0, rows[a[1]]
            if a[0] == "file":
                self.assertEqual(a[1:4], ("read", "--on", "box"))
                return (0, files[a[4]]) if a[4] in files else (1, None)
            if a[0] == "send":
                sent.append(a[1:])
                return code["send"], {}
            if not code["label"]:
                labels.update(x.split("=", 1) for x in a[2:])
            return code["label"], {}
        passed = lambda now: {k: v for k, v in r.relay_lost(now).items() if k in ("sent", "failed")}  # noqa: E731
        import machine_allocator
        out_of_bounds = {"box"}
        with patch.object(r, "hc", side_effect=hc), patch.object(r, "lead", return_value="t17y"), \
                patch.object(machine_allocator, "ruled_out", side_effect=lambda *_: out_of_bounds), patch.object(r, "CLAIM_S", 0), \
                patch.object(r, "arrived", return_value=False):
            self.assertEqual(passed(8900), {"sent": [], "failed": []})
            self.assertEqual([c[0] for c in calls], ["ls"], "a machine Simon ruled out got a call")
            self.assertEqual(labels["report.lost"], "1", "its worker lost the mark")
            out_of_bounds.clear()
            self.assertEqual(passed(9000), {"sent": [], "failed": ["box/t9"]})
            code.update(send=0, label=1)
            self.assertEqual(r.relay_lost(9100)["failed"], ["box/t9"])
            self.assertEqual(len(sent), 1, "nothing is sent that could not be marked first: the other machine would send it too")
            code.update(label=0)
            self.assertEqual(r.relay_lost(9200)["sent"], ["box/t9 -> t17y"], "a failed hand-over is tried again")
            self.assertEqual(passed(9250), {"sent": [], "failed": []}, "it is handed over once")
            self.assertEqual(len(sent), 2)
            for path, why in ((kept[:-7] + "gone.json", "an unreadable one stays marked"), ("/h/.ssh/id_x", "a file elsewhere is read"),
                              ("/h/.agents/state/worker-liveness/lost-reports/../../x.json", "a way out of the folder is followed")):
                labels.update({"report.lost": "1", "report.file": path})
                calls.clear()
                self.assertEqual(r.relay_lost(9300)["failed"], ["box/t9"], why)
                self.assertEqual(any(c[0] == "file" for c in calls), path.endswith("gone.json"), why)
            with patch.object(machine_allocator, "ruled_out", side_effect=ValueError):
                self.assertIn("skipped", r.relay_lost(9400), "an unreadable registry lets every machine through")
        self.assertEqual([to for to, _ in sent], ["t17y", "t17y"])
        import agent_roles
        boss = {"address": "t17y", "state": "live", "agent": "claude-code", "labels": {"role": "orchestrator", "profile": "p"}}
        with patch.object(agent_roles, "profile_here", return_value=("p", True)), \
                patch.object(agent_roles, "_terminals", side_effect=lambda *label: [boss] if not label or label == ("role=orchestrator",) else []), \
                patch.object(agent_roles, "space_for", return_value="s"):
            self.assertEqual(r.lead("/r"), "t17y", "the real role table names no such role")
        self.assertTrue(sent[1][1].startswith("[from lost-report] box/t9 (pr-1757) could not deliver this to t17y at "), sent)
        self.assertIn("#1757 done, PASS", sent[1][1])

    config_lead = area_lead = ""
    stored = {}  # the shared database's messages to a role; None: it is away

    def fleet_of(self, folder, rows, codes=None):
        """relay_lost on stand-in terminals {address: record} and folders of this test alone. Returns what was sent."""
        sent = []
        def hc(*a, **kw):
            if a[0] == "ls":
                return 0, {"terminals": []}
            if a[0] == "get":
                return (0, rows[a[1]]) if a[1] in rows else (3, {"error": {}})
            if a[0] == "send":
                sent.append(a[1:])
                return (codes or {}).get("send", 0), {}
            return 0, {}
        for wrap in (patch.dict(os.environ, WORKER_LIVENESS_STATE=folder + "/live", AGENT_DOOR_STATE=folder + "/door"),
                     patch.object(r, "STATE", Path(folder) / "reaper"), patch.object(r, "hc", side_effect=hc), patch.object(r, "labelled", return_value=[]),
patch.object(r, "arrived", return_value=False), patch("config_home.is_home", return_value=(True, "")), patch("config_home.others", return_value={}),
                     patch("config_feed.role_messages", side_effect=lambda: None if self.stored is None else [("p", dict(x)) for x in self.stored.values() if not x.get("read_at")]),
                     patch("config_feed.role_message", side_effect=lambda _, row, read_at=None: self.stored is not None and self.stored.setdefault(row["id"], dict(row)).update(read_at=read_at)),
                     patch.object(r, "lead", side_effect=lambda cwd, profile="", role="orchestrator", scope="project", area="":
                                  self.area_lead if area else self.config_lead if scope == "config" else "t17y" if profile == "p" else "")):
            wrap.start()
            self.addCleanup(wrap.stop)
        return sent

    def test_every_text_the_summary_windows_held_goes_out_at_the_first_look(self):
        with tempfile.TemporaryDirectory() as folder:
            live = lambda address, **more: dict(address=address, state="live", **more)  # noqa: E731
            sent = self.fleet_of(folder, {"t1": live("t1"), "t2": live("t2", name="lead-a", parent="t1"), "t3": dict(address="t3", state="finished", name="lead-b")})
            boxes = Path(folder) / "door" / "kept"
            boxes.mkdir(parents=True)
            held = lambda sender, to, *texts: json.dumps(dict(sender=sender, profile="p", told=[], kept=[  # noqa: E731 - as the old program wrote it
                dict(id=str(n), sender=sender, at=1000 + n, to=to, text=text) for n, text in enumerate(texts)]))
            (boxes / "t2.json").write_text(held("t2", "t1", "CORRECTION: the number was wrong", "DONE: the table"))
            (boxes / "t3.json").write_text(held("t3", "t0", "DONE: by a lead that ended, to a chat that ended"))
            (boxes / "t4.json").write_text("{broken")
            (boxes / "looked").touch()
            got = r.relay_lost(2000)
            self.assertEqual([(to, text.rsplit("\n\n", 1)[1]) for to, text in sent], [("t1", "CORRECTION: the number was wrong"), ("t1", "DONE: the table"),
                                                                                       ("t17y", "DONE: by a lead that ended, to a chat that ended")])
            self.assertEqual(sorted(p.name for p in boxes.glob("*.json")), ["t4.json"], "a file nobody can read stays")
            self.assertEqual([("t4.json" in line) for line in got["late"]], [True], "and is named")
            r.relay_lost(2300)
            self.assertEqual(len(sent), 3, "each goes once")

    def test_a_kept_text_waits_for_the_dialog_and_never_gets_lost(self):
        import worker_liveness as wl
        with tempfile.TemporaryDirectory() as folder:
            rows, codes = {"t1": dict(address="t1", state="live", status=dict(state="blocked")), "t2": dict(address="t2", state="live", name="lead-a")}, {"send": 0}
            sent = self.fleet_of(folder, rows, codes)
            wl.keep_texts("t2", [dict(to="t1", text="RISK: the plan is wrong", at=1000), dict(to="t1", text="and a second one", at=1000.001)])
            with patch.object(wl.time, "time", return_value=1100):
                self.assertEqual((r.relay_lost(1100)["failed"], sent), (["t2"], []), "nothing is typed into an open dialog")
            rows["t1"]["status"] = dict(state="idle")
            codes["send"] = 1
            log = Path(folder) / "log.jsonl"
            os.environ["AGENT_ORCHESTRATOR_LOG"] = str(log)
            self.addCleanup(os.environ.update, AGENT_ORCHESTRATOR_LOG=_KEPT.name + "/log.jsonl")
            late = r.relay_lost(1000 + r.LOST_LATE_S + 60)["late"]
            self.assertTrue(len(late) == 1 and "messages of t2" in late[0], late)
            sent.clear()
            codes["send"] = 0
            r.relay_lost(6000)
            self.assertEqual([text.rsplit("\n\n", 1)[1] for _, text in sent], ["RISK: the plan is wrong", "and a second one"])
            self.assertEqual([(row["late"], row["sent"]) for row in map(json.loads, log.read_text().splitlines())], [(1, 0), (0, 1)])

    def test_home_and_the_senders_machine_never_both_send_one_text(self):
        """30 Dec 2026: each kept its own memory of what it had sent, and one mark for all texts of a terminal ended with the next one."""
        import worker_liveness as wl
        path = "/h/.agents/state/worker-liveness/lost-reports/t9.json"
        labels, sent, wrote = {wl.LOST: "1", wl.LOST_FILE: path}, [], []
        texts = [dict(to="t1", text="the plan is wrong", at=1000.0)]
        info = lambda addr: dict(address=addr, state="live", parent="t1", labels=dict(labels))  # noqa: E731
        def hc(*a, **kw):
            if a[0] == "get":
                return 0, info(a[1]) if a[1].endswith("t9") else dict(address=a[1], state="live", status=dict(state=there["state"]))
            if a[0] == "file":
                return 0, texts
            if a[0] == "send":
                sent.append(a[2].rsplit("\n\n", 1)[1])
                return there["send"], {}
            wrote.append(a[2:])
            labels.update(x.split("=", 1) for x in a[2:])
            for name in [k for k, v in labels.items() if not v]:
                del labels[name]
            return 0, {}
        there = {"state": "blocked", "send": 0}
        def look(machine, now, between=lambda _: None):
            with patch.object(r, "STATE", Path(folder) / machine), patch.object(r, "labelled", return_value=[(addr := "box/t9" if machine == "home" else "t9", info(addr), dict(labels))]
                              if labels[wl.LOST] == "1" else []), patch.object(r.time, "sleep", side_effect=between), patch.dict(os.environ, WORKER_LIVENESS_STATE=folder):
                return r.relay_lost(now)
        with tempfile.TemporaryDirectory() as folder, patch.object(r, "hc", side_effect=hc), patch.object(r, "arrived", return_value=False), \
                patch.object(r, "lead", return_value=""):
            look("home", 1010)
            self.assertEqual((sent, wrote), ([], []), "nothing goes into an open dialog of the starter, and nothing is claimed for it")
            there["state"] = "idle"
            look("home", 1020, between=lambda _: look("box", 1020, between=lambda _: None) if len(wrote) == 1 else None)
            self.assertEqual(sent, ["the plan is wrong"], "both looked at once, and both sent it")
            labels[wl.LOST] = "1"  # the sender keeps a second text
            texts.append(dict(to="t1", text="and the price too", at=1100.0))
            look("box", 1110)
            labels[wl.LOST] = "1"
            look("home", 1120)
            self.assertEqual(sent, ["the plan is wrong", "and the price too"], "the machine that did not send the first one sends it again")
            texts.append(dict(to="t1", text="a third", at=1200.0))
            labels[wl.LOST], there["send"] = "1", 1
            look("home", 1210)
            there["send"] = 0
            look("box", 1220)
            self.assertEqual(sent[2:], ["a third", "a third"], "a send that failed is free for the other machine")
            texts.append(dict(to="t1", text="a fourth", at=1300.0))
            labels.update({wl.LOST: "1", r.text_mark(texts[-1]): "deadbeef 1310"})
            look("home", 1320)
            self.assertEqual(len(sent), 4, "a text another machine holds is left to it")
            look("home", 1310 + r.CLAIM_KEEP_S)
            self.assertEqual(sent[4:], ["a fourth"], "a machine that stopped before it sent keeps the text for ever")

    def test_a_text_between_two_that_hc_does_not_know_wakes_nobody(self):
        """30 Dec 2026: a test's 'hello' from one made-up terminal to another woke the Orchestrator."""
        import worker_liveness as wl
        with tempfile.TemporaryDirectory() as folder:
            sent = self.fleet_of(folder, {"t1": dict(address="t1", state="live"), "t3": dict(address="t3", state="finished")})
            wl.keep_texts("t8", [dict(to="t9", text="hello", at=1000, profile="p"), dict(to="t1", text="for a reader hc knows", at=1001, profile="p")])
            wl.keep_texts("t3", [dict(to="t9", text="DONE: by a worker that ended", at=1002, profile="p")])
            wl.keep_texts("program", [dict(to="t91", text="the landing failed", at=1003, profile="p")])
            got = r.relay_lost(1100)
            self.assertEqual(sorted((to, text.rsplit("\n\n", 1)[1]) for to, text in sent), [("t1", "for a reader hc knows"), ("t17y", "DONE: by a worker that ended"), ("t17y", "the landing failed")])
            self.assertFalse(any("hc send program" in text for _, text in sent), "nobody can answer a program")
            self.assertEqual((got["late"], wl.nobody_kept()), ([], ["hello"]))
            self.assertEqual(r.relay_lost(1000 + r.LOST_LATE_S + 60)["late"], [], "it waits for nobody")
            self.assertEqual(len(sent), 3)
            self.assertIn('"hello"', (wl.lost_dir() / "t8.json").read_text(), "it stays kept")

    def test_a_kept_text_for_a_role_goes_to_that_role_only(self):
        """A server keeps what it wrote to the Orchestrator; the home machine finds that one, and never gives it to the starter instead."""
        import worker_liveness as wl
        with tempfile.TemporaryDirectory() as folder:
            rows = {"t2": dict(address="t2", state="live", name="worker-a", parent="t3"), "t3": dict(address="t3", state="live"), "t17y": dict(address="t17y", state="live")}
            sent = self.fleet_of(folder, rows)
            text = dict(to="orchestrator", role="orchestrator", text="RISK: the plan is wrong", at=1000)
            wl.keep_texts("t2", [dict(text, profile="gone")])
            r.relay_lost(1100)
            self.assertEqual(sent, [], "with no such role live it waits")
            wl.keep_texts("t2", [dict(text, profile="p")])
            wl.keep_texts("t99", [dict(text, profile="p", text="from one hc has forgotten")])
            rows["t17y"]["status"] = dict(state="blocked")
            r.relay_lost(1100)
            self.assertEqual(sent, [], "nothing is typed into an open dialog")
            rows["t17y"]["status"] = dict(state="idle")
            r.relay_lost(1200)
            r.relay_lost(1300)
            self.assertEqual(sorted((to, words.rsplit("\n\n", 1)[1]) for to, words in sent), [("t17y", "RISK: the plan is wrong"), ("t17y", "from one hc has forgotten")])
            with patch.object(r, "arrived", side_effect=lambda addr, *_: addr == "t17y"):
                wl.keep_texts("t2", [dict(text, profile="p", at=1400)])
                r.relay_lost(1500)
            self.assertEqual(len(sent), 2, "it had arrived there after all")

    def test_a_kept_text_for_the_config_lead_goes_there_else_to_the_senders_own_orchestrator(self):
        import worker_liveness as wl
        with tempfile.TemporaryDirectory() as folder:
            rows = {"t2": dict(address="t2", state="live", name="worker-a", parent="t3"), **{a: dict(address=a, state="live") for a in ("t3", "t8", "t17y")}}
            sent, self.config_lead = self.fleet_of(folder, rows), "t8"
            report = lambda *of: wl.keep_texts("t2", [dict(to="config Sub-orchestrator", role="sub-orchestrator", scope="config", profile=profile,  # noqa: E731
                                                           text=f"the check lies {at}", at=at) for at, profile in of])
            report((1000, "other"))
            r.relay_lost(1100)
            self.assertEqual([to for to, _ in sent], ["t8"], "one config lead for every profile")
            self.assertTrue(sent[0][1].startswith("[from role-mail] t2 (worker-a) to config at "), sent[0][1])
            rows["t8"]["status"] = dict(state="blocked")
            report((1200, "p"), (1201, "other"))
            r.relay_lost(1300)
            self.assertEqual(len(sent), 1, "an open dialog there is waited for")
            self.config_lead = ""
            r.relay_lost(1400)
            self.assertEqual(len(sent), 1, "a lead that restarts gets ten minutes")
            r.relay_lost(1200 + r.LEAD_AWAY_S + 60)
            r.relay_lost(1200 + r.LEAD_AWAY_S + 120)
            self.assertEqual([to for to, _ in sent[1:]], ["t17y"], "with none live: the Orchestrator of the sender's profile, never one of another")
            self.assertIn("the check lies 1200", sent[1][1])

    def test_a_message_to_a_role_waits_in_the_database_for_whoever_holds_it(self):
        """31 Dec 2026: workers wrote to their lead's terminal, and a replaced lead has another one."""
        import config_feed
        with tempfile.TemporaryDirectory() as folder:
            rows = {"box/t2": dict(address="box/t2", state="live", name="worker-a", parent="t3", labels={}), "t17y": dict(address="t17y", state="live")}
            sent, self.stored = self.fleet_of(folder, rows), {}
            words = lambda: [(to, text.rsplit("\n\n", 1)[1]) for to, text in sent]  # noqa: E731

            def writes(text, at):
                row = dict(config_feed.role_row(dict(role="sub-orchestrator", area="checks", text=text, at=at), "t2"), sender="t2 on box")
                self.stored[row["id"]] = row
                rows["box/t2"]["labels"].update({"report.lost": "1", "report.stored": "1", "report.at": str(at)})
            look = lambda now: r.relay_lost(now)  # noqa: E731
            with patch.object(r, "labelled", side_effect=lambda *_: [(a, i, i["labels"]) for a, i in rows.items() if (i.get("labels") or {}).get("report.lost") == "1"]):
                self.area_lead, rows["t10"] = "t10", dict(address="t10", state="live", status=dict(state="idle"))
                writes("one", 1000)
                self.assertNotIn("again_s", look(1001))
                self.assertEqual(words(), [("t10", "one")])
                self.assertIn("box/t2 (worker-a) to checks at ", sent[0][1])
                self.assertIn("`hc send box/t2`", sent[0][1])
                self.area_lead, rows["t11"] = "t11", dict(address="t11", state="live", foreground=dict(name="zsh"))
                writes("two", 1100)
                with patch("ended_sessions.etimes", return_value={7: 5}):
                    self.assertEqual((look(1101)["again_s"], len(sent)), (10, 1), "nothing is typed into a shell whose agent ended")
                    rows["t11"]["foreground"] = dict(name="claude", pid=7)
                    self.assertEqual((look(1102)["again_s"], len(sent)), (10, 1), "nor into a chat that started five seconds ago")
                self.area_lead = ""
                writes("three", 1150)
                look(1160)
                self.stored, there = None, self.stored
                self.assertEqual((look(1200)["again_s"], len(sent)), (10, 1), "read once, it needs no second question while it waits")
                # 31 Dec 2026: a living Orchestrator, idle for three hours since its restart, had no status, and its texts would have waited for ever
                self.area_lead, rows["t11"] = "t11", dict(address="t11", state="live", status=None, foreground=dict(name="Python", pid=7))
                with patch("ended_sessions.etimes", return_value={7: r.START_S}):
                    look(1210)
                self.assertEqual(words()[1:], [("t11", "two"), ("t11", "three")], "whoever holds the role now, in their order")
                self.stored = there
                for now in (1220, 5000, 9000):
                    look(now)
                self.assertEqual(len(sent), 3, "the note that it arrived was refused; it is not told twice")
                self.assertEqual([bool(row["read_at"]) for row in self.stored.values()], [True] * 3, "and is noted later")
                self.area_lead = ""
                writes("four", 10000)
                look(10001)
                look(10000 + r.LEAD_AWAY_S + 1)
                self.assertEqual(words()[3:], [("t17y", "four")], "nobody for ten minutes: the Orchestrator of its profile")
                self.area_lead, rows["t11"] = "t11", dict(address="t11", state="live", foreground=dict(name="zsh", pid=7))
                writes("five", 20000)
                look(20001)
                self.assertEqual(len(sent), 4)
                look(20000 + r.LEAD_AWAY_S + 1)
                self.assertEqual(words()[4:], [("t17y", "five")], "a shell that stays under a lead's name holds nothing for ever")

    def test_a_fault_of_the_hand_over_is_written_down_and_loses_nothing(self):
        """31 Dec 2026: an argument too many was swallowed here, and only the suite after the landing showed that nothing went out."""
        import config_health
        import worker_liveness as wl
        with tempfile.TemporaryDirectory() as folder:
            sent = self.fleet_of(folder, {"t2": dict(address="t2", state="live", name="a"), "t17y": dict(address="t17y", state="live")})
            row = dict(id="r1", role="orchestrator", sender="t9 on box", body="from the database", at=1000)
            self.stored = {"r1": row}
            wl.keep_texts("t2", [dict(to="orchestrator", role="orchestrator", profile="p", text="from a file", at=time.time())])
            with patch.object(r, "lead", side_effect=TypeError("5 were given")):
                now = time.time()
                for at in (now, now + 60):
                    r.relay_lost(at)
            log = Path(folder) / "reaper" / "relay-lost.log"
            self.assertEqual((sent, len(log.read_text().splitlines())), ([], 1), "one line a day for one fault")
            spec = next(dict(s, log=log) for s in config_health.LOG_OUTCOMES if s["part"].endswith("relay-lost"))
            with patch.object(config_health, "LOG_OUTCOMES", [spec]):
                self.assertIn(spec["part"], [f["part"] for f in config_health.outcome_findings(now + 60)])
            r.relay_lost(now + 120)
            self.assertEqual(sorted(text.rsplit("\n\n", 1)[1] for _, text in sent), ["from a file", "from the database"])

    def test_a_message_read_before_its_senders_mark_still_names_the_sender(self):
        """31 Dec 2026, two workers wrote within a second: the read at the first mark found both, and the second had no address to answer to."""
        with tempfile.TemporaryDirectory() as folder:
            info = lambda name, at: dict(address="box/" + name, state="live", name="w-" + name, labels={"report.lost": "1", "report.stored": "1", "report.at": at})  # noqa: E731
            rows = {"t10": dict(address="t10", state="live", status=dict(state="idle"))}
            sent, self.area_lead = self.fleet_of(folder, rows), ""
            self.stored = {name: dict(id=name, role="checks", sender=name + " on box", body="by " + name, at=1000) for name in ("t2", "t3")}
            for marked in (("t2",), ("t3",)):
                with patch.object(r, "labelled", return_value=[("box/" + n, info(n, "1"), info(n, "1")["labels"]) for n in marked]):
                    r.relay_lost(1001)
            self.area_lead = "t10"
            with patch.object(r, "labelled", return_value=[]):
                r.relay_lost(1010)
            self.assertEqual([("`hc send box/%s`" % n in text) for n, (_, text) in zip(("t2", "t3"), sent)], [True, True], sent)

    def test_a_message_the_database_did_not_answer_for_keeps_its_mark(self):
        with tempfile.TemporaryDirectory() as folder:
            info = dict(address="box/t2", state="live", labels={"report.lost": "1", "report.stored": "1", "report.at": "1"})
            self.fleet_of(folder, {"box/t2": info})
            self.stored = None
            with patch.object(r, "labelled", return_value=[("box/t2", info, info["labels"])]):
                self.assertEqual(r.relay_lost(1000)["failed"], ["box/t2"])
                self.stored = {}
                self.assertEqual(r.relay_lost(1100)["failed"], [])

    def test_the_config_lead_is_found_by_its_labels(self):
        import agent_roles
        there = dict(address="t8", state="live", agent="claude-code", parent="t17y")
        full = subprocess.CompletedProcess([], 0, json.dumps(dict(there, labels=dict(role="sub-orchestrator", scope="config", area="config", profile="q"))), "")
        with patch.object(agent_roles, "profile_here", return_value=("p", False)), patch.object(agent_roles, "_run", return_value=full), \
                patch.object(agent_roles, "_terminals", side_effect=lambda *label: [dict(there)] if label in (("role=sub-orchestrator",), ("scope=config",)) else []):
            self.assertEqual((r.lead("/r", "p", "sub-orchestrator", "config"), r.lead("/r", "p", "sub-orchestrator")), ("t8", ""))

    def test_real_git_ties_a_checkout_to_the_pull_request_that_holds_its_commits(self):
        with tempfile.TemporaryDirectory() as folder:
            up, tree = folder + "/up.git", folder + "/tree"
            def g(*args, at=tree):
                return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", at, *args], check=True, capture_output=True, text=True).stdout.strip()
            def commit(name):
                g("commit", "-q", "--allow-empty", "-m", name)
                return g("rev-parse", "HEAD")
            os.makedirs(tree)
            g("init", "-q", "--bare", "-b", "main", up, at=folder)
            g("init", "-q", "-b", "main")
            g("remote", "add", "origin", up)
            commit("base")
            g("push", "-q", "origin", "main")
            g("remote", "set-head", "origin", "main")
            index = lambda head: r.pr_index([{"number": 415, "state": "OPEN", "headRefOid": head, "headRefName": "fix-the-rest"}])  # noqa: E731
            g("checkout", "-q", "-b", "local/voice-rest-a")
            first = commit("one")
            g("push", "-q", "origin", "HEAD:fix-the-rest")
            self.assertEqual(r.open_prs_at(tree, index(first)), ({415}, set()))
            self.assertEqual(r.open_prs_at(tree, index("0" * 40)), ({415}, set()), "somebody pushed on top: the branch there still holds it")
            self.assertTrue(r.on_github(tree, first, r.github_heads(tree)))
            second = commit("two, not pushed")
            self.assertEqual(r.open_prs_at(tree, index(first)), ({415}, set()))
            self.assertFalse(r.on_github(tree, second, r.github_heads(tree)))
            g("checkout", "-q", "--detach", "origin/main")
            self.assertEqual(r.open_prs_at(tree, index(first)), (set(), set()), "the default branch itself is no pull request's work")
            other = folder + "/reader"  # a second checkout of the same repository, as a reader has it
            g("worktree", "add", "-q", "--detach", other, first)
            self.assertEqual(r.open_prs_at(other, index(first)), (set(), {415}), "it reads what another checkout made")
            g("commit", "-q", "--allow-empty", "-m", "a try on top", at=other)
            self.assertEqual(r.open_prs_at(other, index(first)), (set(), {415}), "a commit on top does not make the pull request its own")
            self.assertIsNone(r.open_prs_at(folder, index(first)), "no repository there: unread, not none")

    def test_a_count_that_cannot_be_written_costs_no_hand_over(self):
        import orchestrator_log
        import worker_liveness as wl
        with tempfile.TemporaryDirectory() as folder:
            sent = self.fleet_of(folder, {"t1": dict(address="t1", state="live"), "t2": dict(address="t2", state="live")})
            wl.keep_texts("t2", [dict(to="t1", text="the plan is wrong", at=1000)])
            with patch.object(orchestrator_log, "_append", side_effect=OSError("disk full")):
                self.assertEqual(r.relay_lost(1100)["sent"], ["t2 -> t1"])
            self.assertEqual(len(sent), 1)

    def test_the_hourly_wake_leaves_a_quiet_machine_alone(self):
        import machine_allocator
        started = []
        machines = [{"name": "home", "local": True}, {"name": "box", "_quiet_order": {"quiet": True, "until": None}}, {"name": "rack"}]
        with tempfile.TemporaryDirectory() as td, patch.object(r, "STATE", Path(td)), patch.object(r, "log"), \
                patch.object(r, "sweep_names", return_value=os.devnull), \
                patch.object(machine_allocator, "read_registry", return_value={"machines": machines}), \
                patch.object(machine_allocator, "ruled_out", return_value=set()), \
                patch.multiple(r, relay_handoffs=lambda *_: {}, relay_ended=lambda *_: {}, relay_lost=lambda *_: {}):
            got = r.fleet("test", popen=lambda argv, **kw: started.append(argv), now=5000)
            self.assertEqual((got["kicked"], got["skipped"]), (["home", "rack"], {"box": "quiet on his order"}))
            self.assertFalse(any("box" in argv for argv in started), "a quiet machine was woken")
            machines[1]["_quiet_order"]["until"] = 4000
            self.assertIn("box", r.fleet("test", popen=lambda argv, **kw: started.append(argv))["kicked"], "it stays asleep after the order ended")

    def test_cleanup_tells_the_parent_once_about_every_worker_it_ended(self):
        def info(addr, name, parent, state="finished", **labels):
            return {"address": addr, "name": name, "parent": parent, "state": state,
                    "labels": {"cleanup." + k: v for k, v in labels.items()}}
        rows = {i["address"]: i for i in (
            info("box/t7", "fix-pay", "t1", ended="parked", why="PR #9 is open", note="/n/t7.md", told="no",
                 resume="cd /w && claude --resume s7"),
            info("box/t8", "pr-12-copy", "t5", ended="closed", why="its work is finished", told="no"),
            info("box/t9", "old", "t1", ended="closed", why="x", told="5"),
            info("t5", "gone", "t1"), info("t1", "Orchestrator", None, "live"))}
        sent, ok = [], [1]
        def hc(*a, **kw):
            if a[0] == "ls":
                return 0, {"terminals": [dict(address=k) for k, v in rows.items() if v["labels"].get("cleanup.told") == "no"]}
            if a[0] == "get":
                return 0, rows[a[1]]
            if a[0] == "send":
                sent.append(a[1:])
                return ok[0], {}
            rows[a[1]]["labels"].update(x.split("=", 1) for x in a[2:])
            return 0, {}
        with patch.object(r, "hc", side_effect=hc):
            self.assertEqual(sorted(r.relay_ended(9000)["failed"]), ["box/t7", "box/t8"])
            ok[0] = 0
            self.assertEqual(len(r.relay_ended(9100)["sent"]), 2, "a failed send is tried again")
            self.assertEqual(r.relay_ended(9200)["sent"], [])
        self.assertEqual([to for to, _ in sent], ["t1", "t1"], "one message for both; a gone parent passes it up")
        self.assertTrue(sent and all(text.startswith("[from cleanup] ") for _, text in sent), "a notice with no sender reads as Simon")
        text = sent[1][1]
        for want in ("box/t7 (fix-pay) was parked by cleanup: PR #9 is open", "/n/t7.md", "not a crash",
                     "Resume it on its machine with: cd /w && claude --resume s7",
                     "box/t8 (pr-12-copy) was closed by cleanup", "PR #12"):
            self.assertIn(want, text)

    def test_pressure_parks_through_session_park_auto_and_no_pressure_does_nothing(self):
        with patch.object(session_park, "pressure_reason", return_value=""):
            self.assertEqual(r.pressure_park("Wake"), {})
        done = type("R", (), {"stdout": "parked t2 (x), idle 90 min; resume: ...\n", "returncode": 0})()
        with patch.object(session_park, "pressure_reason", return_value="available RAM 0.6 GiB under 1"), \
                patch.object(r.subprocess, "run", return_value=done) as run:
            out = r.pressure_park("Wake")
        self.assertEqual(run.call_args.args[0][-1], "auto")
        self.assertIn("0.6 GiB", out["pressure"])
        self.assertTrue(out["auto"][0].startswith("parked t2"))


class Unclear(unittest.TestCase):
    """What the tick can't decide goes on one list with its owner and reason; only a proven ended owner's things go."""
    ENDED, LIVE = "aaaaaaaa-1111-4111-8111-111111111111", "bbbbbbbb-2222-4222-8222-222222222222"

    def setUp(self):
        import ended_sessions
        self.e = ended_sessions
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / "state"
        self.projects = self.root / "projects"
        logs = {}
        for sid in (self.ENDED, self.LIVE):
            logs[sid] = self.root / (sid + ".jsonl")
            logs[sid].write_text("{}\n")
        for obj, name, value in [(r, "STATE", self.state), (r, "SESSION_ENV", self.root / "session-env"),
                                 (r.learning, "PROJECTS", self.projects)]:
            p = patch.object(obj, name, value)
            self.addCleanup(p.stop)
            p.start()
        for obj, name, value in [(self.e, "live_sessions", {self.LIVE}), (self.e, "paused_sessions", set()),
                                 (self.e, "transcripts", logs)]:
            p = patch.object(obj, name, return_value=value)
            self.addCleanup(p.stop)
            p.start()
        env = patch.dict(os.environ, {"HOME": str(self.root), "GIT_AUTHOR_NAME": "t", "GIT_COMMITTER_NAME": "t",
                                      "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                                      "AGENT_STATE_RETENTION": "off", "AGENT_SESSION_REAPER_DOCKER": "off"})
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "repo"
        self.git(self.root, "init", "-q", "-b", "main", str(self.repo))
        self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "one")
        self.git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    def git(self, where, *args):
        return subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True, check=True).stdout.strip()

    def test_a_temporary_ref_goes_only_when_its_session_ended_and_its_commit_is_held(self):
        import task_refs
        lone = self.git(self.repo, "commit-tree", self.git(self.repo, "write-tree"), "-m", "lone")
        for sid, ref, target in [(self.ENDED, "refs/tmp/held", "HEAD"), (self.ENDED, "refs/tmp/lone", lone),
                                 (self.LIVE, "refs/tmp/live", "HEAD"), ("", "refs/tmp/nobody", "HEAD")]:
            with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": sid}):
                task_refs.create(str(self.repo), "task-" + ref.rsplit("/", 1)[1], ref, target)
        refs = lambda: self.git(self.repo, "for-each-ref", "--format=%(refname)", "refs/tmp").split()
        dry = r.task_ref_pass(str(self.repo), True)
        self.assertEqual(len(refs()), 4, "a preview deletes nothing")
        self.assertEqual([x.split()[2] for x in dry["removed"]], ["refs/tmp/held"])
        out = r.task_ref_pass(str(self.repo), False)
        self.assertEqual(refs(), ["refs/tmp/live", "refs/tmp/lone", "refs/tmp/nobody"])
        self.assertEqual(out["removed"], ["refs/tmp/held " + self.git(self.repo, "rev-parse", "HEAD")])
        whys = {row["item"].split()[0]: row["why"] for row in out["unclear"]}
        self.assertEqual(sorted(whys), ["refs/tmp/lone", "refs/tmp/nobody"], "a live session's ref is not unclear")
        self.assertIn("no branch or tag", whys["refs/tmp/lone"])
        with patch.object(self.e, "live_sessions", return_value=None):
            self.assertEqual(r.task_ref_pass(str(self.repo), False)["removed"], [], "no session list, nothing goes")

    def test_a_kept_worktree_is_listed_only_when_no_owner_is_plain(self):
        tree = self.root / "kept"
        tree.mkdir()
        used = patch.object(r, "newest_activity", return_value=time.time() - 30 * 3600).start()
        self.addCleanup(patch.stopall)
        ctx = {"main": str(self.repo), "exclude": [], "cwds": set(), "now": time.time()}
        wt = {"worktree": str(tree)}
        row = lambda why="commits GitHub does not have", c=ctx, w=wt: r.unclear_worktree(w, why, c, {self.LIVE})
        self.assertEqual((row()["owner"], row()["why"], row()["class"]), ("unknown", "commits GitHub does not have", "worktree"))
        folder = r.project_dir(str(tree))
        folder.mkdir(parents=True)
        (folder / (self.ENDED + ".jsonl")).write_text("{}")
        self.assertEqual(row()["owner"], "ended session " + self.ENDED)
        (folder / (self.LIVE + ".jsonl")).write_text("{}")
        self.assertIsNone(row(), "a live session owns it")
        (folder / (self.LIVE + ".jsonl")).unlink()
        for why in ("a program runs or has a file open inside", "can't read the process list", "active in the last 6 h", "main checkout"):
            self.assertIsNone(row(why), why)
        self.assertIsNone(row(w={**wt, "locked": "agent (pid 1 start Sat Dec  5 22:00:12 2026)"}, why="locked"))
        self.assertEqual(row(w={**wt, "locked": "evidence held"}, why="locked")["why"], "locked")
        used.return_value = time.time()
        self.assertIsNone(row(), "written today")

    def test_a_process_list_without_a_single_folder_proves_nothing(self):
        for code, text, want in ((1, "", None), (0, "p1\nfcwd\n", None), (0, "p1\nfcwd\nn/\n", {"/"}), (2, "n/\n", None)):
            with patch.object(r.subprocess, "run", return_value=subprocess.CompletedProcess([], code, text, "")):
                self.assertEqual(r.cwd_snapshot(), want)

    def test_a_preview_lists_the_kept_worktree_and_writes_no_learning_record(self):
        tree = self.root / "wt"
        self.git(self.repo, "worktree", "add", "-q", "-b", "side", str(tree))
        (tree / "f.txt").write_text("unique")
        self.git(tree, "add", "f.txt")
        self.git(tree, "commit", "-q", "-m", "unique")
        (self.root / "session-env" / self.ENDED).mkdir(parents=True)
        os.utime(self.root / "session-env" / self.ENDED, (0, 0))
        old = time.time() - 30 * 3600
        with patch.object(r, "pr_list", return_value=[]), patch.object(r, "cwd_snapshot", return_value=set()), \
             patch.object(r, "newest_activity", return_value=old), patch.object(self.e, "in_scope", return_value=True), \
             patch.object(r, "github_heads", return_value={self.git(self.repo, "rev-parse", "HEAD")}), patch.object(r, "containers", return_value=[]), \
             patch.object(self.e, "live_sessions", return_value=set()), patch.object(self.e, "open_paths", return_value=set()), \
             patch.object(session_park, "capacity_holds", return_value=(set(), set())), \
             patch.object(r.learning, "classify") as classify, patch.object(r.learning, "covered", return_value=False), \
             patch.object(r.learning, "classify_state", return_value=0) as states, \
             patch.object(r.learning, "pending", return_value=[]), patch.object(r.learning, "prune_state", return_value={}):
            dry = r.sweep(str(self.repo), [], True)
            self.assertEqual((classify.call_count, states.call_count), (0, 0), "a preview classifies nothing")
            r.sweep(str(self.repo), [], False)
            self.assertEqual(states.call_count, 1)
        self.assertEqual([(x["item"], x["why"], x["since"]) for x in dry["unclear"]], [(str(tree), "commits GitHub does not have", old)])
        self.assertGreaterEqual(dry["cpu_s"], 0)

    def test_the_list_keeps_what_an_unrun_source_said_and_counts_day_old_leftovers(self):
        repo, other = str(self.repo), str(self.root / "gone")
        first = [{"repo": repo, "unclear": [{"class": "worktree", "item": "/w", "owner": "unknown", "why": "commits GitHub does not have",
                                             "since": 1000}], "refs_without_receipt": ["refs/qg/x", "unread: OSError"],
                  "orphan_workers": {"kept": {"41": "no launch receipt binds this orphan to an ended task", "42": "live"}}},
                 {"repo": other, "refs_without_receipt": ["refs/qg/y"]},
                 {"repo": "", "ended_sessions": {"after": {}, "kept": {"/tmp/a": "waits to be read, it holds files of its own: x",
                                                              "/tmp/b": self.e.NAMED,
                                                              "/tmp/c": "a program runs or has a file open in it"},
                                                  "retained_owners": {"/tmp/a": {"session": self.ENDED}},
                                                  "programs": {"unknown_owner": {"43": "node in /tmp/z"}}}},
                 {"repo": "", "test_browser": {"ports": {"9222": {"unclear": [{"item": "tab x", "owner": "unknown",
                                                                              "why": "unlabelled"}]}}}}]
        numbers = r.tick_numbers(first, [repo], 5000)
        items = json.loads((self.state / "unclear.json").read_text())["items"]
        self.assertEqual(sorted(x["item"] for x in items),
                         sorted(["/w", f"refs/qg/x in {repo}", "process 41", f"refs/qg/y in {other}", "/tmp/a",
                                 "process 43: node in /tmp/z", "tab x"]))
        self.assertEqual({x["item"]: x["owner"] for x in items}["/tmp/a"], self.ENDED)
        self.assertEqual((numbers["unclear"], numbers["over_24h"], numbers["wrongly_removed"]), (7, 0, 0))
        later = 5000 + 2 * 86400
        (self.state / self.e.PUT_BACKS).write_text(json.dumps({"at": later - 60, "path": "/tmp/a"}) + "\n"
                                                   + json.dumps({"at": later - 9 * 86400, "path": "/tmp/old"}) + "\n")
        # only the ended pass ran this time: the repo's rows stay, the gone repo's rows drop, its own are replaced
        numbers = r.tick_numbers([{"repo": "", "ended_sessions": {"after": {}, "kept": {}}}], [repo], later)
        items = json.loads((self.state / "unclear.json").read_text())["items"]
        self.assertEqual(sorted(x["item"] for x in items), sorted(["/w", f"refs/qg/x in {repo}", "process 41", "tab x"]))
        self.assertEqual((numbers["over_24h"], numbers["over_24h_by_class"]["worktree"], numbers["wrongly_removed"]), (4, 1, 1))
        r.tick_numbers(first[:1], [repo], later + 60)
        self.assertEqual({x["first_seen"] for x in json.loads((self.state / "unclear.json").read_text())["items"]
                          if x["class"] == "ref"}, {5000}, "a row keeps the day it was first seen")
        self.assertIn("unlabelled", r.unclear_text(later))

    def test_the_tick_sweeps_the_test_browser_and_logs_the_numbers(self):
        with patch.dict(os.environ, {"AGENT_SESSION_REAPER_STATE": str(self.state)}):
            self.assertEqual(r.test_browser_pass(), {}, "a run with its own state leaves the machine's browser alone")
            with patch.dict(os.environ, {"AGENT_TEST_BROWSER_SWEEP_PORTS": "1", "AGENT_TEST_BROWSER_TABS_ANY_BROWSER": "1"}):
                self.assertEqual(r.test_browser_pass(), {"ports": {"1": {"skipped": "browser could not be read"}}})
        with patch.dict(os.environ, {}), patch.object(self.e, "listening", return_value={}):
            os.environ.pop("AGENT_SESSION_REAPER_STATE", None)
            self.assertEqual(r.test_browser_pass(), {"ports": {}})
        found = {"ports": {"9222": {"unclear": [{"item": "test browser on port 9222", "owner": "unknown", "why": "w"}]}}}
        logged = []
        with patch.object(r, "machine_repos", return_value=[]), patch.object(r, "sweep_ended", return_value={}), \
             patch.object(r, "stale_spaces", return_value={}), patch.object(r, "pressure_park", return_value={}), \
             patch.object(r, "abandoned_stacks", return_value=[]), patch.object(r, "floor_check", return_value=[]), \
             patch.object(r, "docker_firewall", return_value={}), patch.object(r, "supervise"), \
             patch.object(r, "test_browser_pass", return_value=found), patch.object(r, "log", side_effect=logged.append):
            r.tick("Wake")
        self.assertEqual([x["class"] for x in json.loads((self.state / "unclear.json").read_text())["items"]], ["browser"])
        numbers = next(x["numbers"] for x in logged if "numbers" in x)
        self.assertEqual((numbers["unclear"], numbers["over_24h"]), (1, 0))
        self.assertIn("cpu_s", numbers)
        with patch.object(r, "machine_repos", return_value=[]), patch.object(r, "sweep_ended", return_value={}), \
             patch.object(r, "stale_spaces", return_value={}), patch.object(r, "pressure_park", return_value={}), \
             patch.object(r, "abandoned_stacks", return_value=[]), patch.object(r, "floor_check", return_value=[]), \
             patch.object(r, "docker_firewall", return_value={}), patch.object(r, "supervise"), \
             patch.object(r, "test_browser_pass", return_value={"ports": {}}), patch.object(r, "log"):
            r.tick("Wake")
        self.assertEqual(json.loads((self.state / "unclear.json").read_text())["items"], [],
                         "the browser is gone, so its row leaves the list")

    def test_a_broken_list_never_fails_the_tick(self):
        logged = []
        with patch.object(r, "machine_repos", return_value=[]), patch.object(r, "sweep_ended", return_value={}), \
             patch.object(r, "stale_spaces", return_value={}), patch.object(r, "pressure_park", return_value={}), \
             patch.object(r, "abandoned_stacks", return_value=[]), patch.object(r, "floor_check", return_value=[]), \
             patch.object(r, "docker_firewall", return_value={}), patch.object(r, "supervise") as supervise, \
             patch.object(r, "test_browser_pass", return_value={}), patch.object(r, "log", side_effect=logged.append), \
             patch.object(r, "tick_numbers", side_effect=OSError):
            r.tick("Wake")
        self.assertIn({"error": "OSError"}, [x.get("numbers") for x in logged])
        supervise.assert_called_once()


class OrphanServers(unittest.TestCase):
    """Dev servers an ended session left in a task worktree (2026-12-21: wrangler servers 11 and 19 days old,
    adopted by systemd, still on ports and pinning their worktrees). Pure decision over a process table."""
    W = "/r/.wt/c5"

    def procs(self, **over):
        rows = {1: dict(pid=1, ppid=0, pgid=1, tpgid=-1, name="systemd"),
                50: dict(pid=50, ppid=1, pgid=50, tpgid=-1, name="systemd"),
                100: dict(pid=100, ppid=50, pgid=100, tpgid=-1, name="sh"),
                101: dict(pid=101, ppid=100, pgid=100, tpgid=-1, name="node-MainThread"),
                102: dict(pid=102, ppid=101, pgid=100, tpgid=-1, name="workerd")}
        for pid, fields in over.items():
            rows[int(pid[1:])].update(fields)
        return rows

    def decide(self, procs=None, cwds=None, held=(), lease=(), quiet_h=48):
        cwds = {100: self.W + "/site", 101: self.W + "/site"} if cwds is None else cwds
        return r.orphan_server_groups("/r", procs or self.procs(), cwds, [self.W], set(held), set(lease),
                                      lambda w: 1_000_000 - quiet_h * 3600, 1_000_000)

    def test_an_adopted_quiet_server_group_in_a_task_worktree_is_stopped(self):
        stop, kept = self.decide()
        self.assertEqual([(g["pgid"], g["worktree"], g["members"]) for g in stop], [(100, self.W, [100, 101, 102])])

    def test_live_owner_foreground_lease_other_worker_or_recent_write_keeps_it(self):
        self.assertEqual(self.decide(self.procs(p100=dict(ppid=777)))[0], [], "parent alive: owner not ended")
        self.assertEqual(self.decide(self.procs(p101=dict(name="claude")))[0], [], "an agent is never a server")
        self.assertIn("foreground", self.decide(self.procs(p100=dict(tpgid=100)))[1][100])
        self.assertIn("lease", self.decide(lease={101})[1][100])
        self.assertIn("lease", self.decide(held={self.W})[1][100])
        self.assertIn("another process", self.decide(cwds={100: self.W, 999: self.W + "/x"})[1][100])
        self.assertIn("written to", self.decide(quiet_h=2)[1][100])

    def test_two_left_over_groups_in_one_worktree_do_not_keep_each_other(self):
        procs = self.procs()
        procs[200] = dict(pid=200, ppid=50, pgid=200, tpgid=-1, name="npm exec wrangl")
        stop, kept = self.decide(procs, cwds={100: self.W + "/site", 200: self.W + "/site/web"})
        self.assertEqual(sorted(g["pgid"] for g in stop), [100, 200])

    def test_a_phone_preview_in_a_worktree_is_never_stopped(self):
        import ended_sessions
        import session_park
        import supervisor
        group = {"pgid": 100, "worktree": self.W, "members": [100, 101], "names": ["node"]}
        for phones, stopped in ((set(), 1), ({"3104"}, 0)):
            with patch.object(supervisor, "ps_table", return_value=self.procs()), patch.object(r, "pid_cwds", return_value={}), \
                    patch.object(session_park, "capacity_holds", return_value=(set(), set())), \
                    patch.object(r, "worktrees", return_value=[]), \
                    patch.object(r, "orphan_server_groups", return_value=([dict(group)], {})), \
                    patch.object(ended_sessions, "listening", return_value={101: {"3104"}}), \
                    patch.object(ended_sessions, "phone_ports", return_value=phones):
                self.assertEqual(len(r.orphan_servers("/r", True)["stopped"]), stopped)

    def test_main_checkout_or_outside_any_worktree_is_ignored(self):
        self.assertEqual(self.decide(cwds={100: "/r", 101: "/r/site"}), ([], {}))
        self.assertEqual(self.decide(cwds={100: "/home/u"}), ([], {}))



class OrphanTests(unittest.TestCase):
    """What a killed test of the config left running: on 28 Dec 2026 five loops, 6 to 20 days old, on a Mac at load 330."""
    F = os.path.join(os.path.realpath("/tmp"), "agent-setups-test-ab12cd34/work space")

    def decide(self, cwds=None, lease=(), age_h=5.0, child_s=1, previews=(), **over):
        rows = {1: dict(pid=1, ppid=0, pgid=1, tpgid=-1, name="launchd"), 100: dict(pid=100, ppid=1, pgid=100, tpgid=-1, name="bash"),
                101: dict(pid=101, ppid=100, pgid=100, tpgid=-1, name="sleep"), 900: dict(pid=900, ppid=1, pgid=900, tpgid=-1, name="bash")}
        for pid, fields in over.items():
            rows[int(pid[1:])].update(fields)
        return r.orphan_test_groups(rows, {100: self.F, 101: self.F, 900: "/home/u"} if cwds is None else cwds, set(lease), {100: age_h * 3600, 101: child_s}, set(previews))

    def test_only_an_adopted_old_group_in_a_test_folder_ends(self):
        self.assertEqual([g["members"] for g in self.decide()[0]], [[100, 101]])
        self.assertEqual([g["members"] for g in self.decide({100: self.F + " (deleted)", 101: self.F + " (deleted)"})[0]], [[100, 101]], "as Linux names a deleted folder")
        self.assertEqual([g["members"] for g in self.decide({100: self.F})[0]], [[100, 101]], "its child ended before its folder was read")
        self.assertEqual([g["members"] for g in self.decide({100: self.F, 101: self.F, 102: self.F})[0]], [[100, 101]], "its next child was born between the two readings")
        two = self.F.replace("ab12cd34", "x_y2z3w4")
        self.assertEqual([g["members"] for g in self.decide({100: self.F, 101: self.F, 900: two}, p900=dict(pgid=100, name="bash"))[0]], [], "900 is too young")
        self.assertEqual([g["members"] for g in self.decide({100: self.F, 101: two})[0]], [[100, 101]], "one run, two test folders")
        self.assertIn("another program", self.decide({100: self.F, 101: self.F, 900: self.F}, p900=dict(ppid=777))[1][100])
        self.assertIn("lease", self.decide(lease={101})[1][100])
        self.assertIn("terminal", self.decide(p100=dict(tpgid=100))[1][100])
        self.assertIn("younger", self.decide(age_h=3.9)[1][100])
        self.assertIn("phone preview", self.decide(previews={101})[1][100])
        self.assertIn("unread", self.decide({100: self.F}, child_s=61)[1][100], "a child that lives, and nobody knows where")
        self.assertIn("started by it", self.decide(p900=dict(ppid=101))[1][100], "a terminal server and its pane elsewhere")
        with patch.object(r.os, "getpgrp", return_value=100):
            self.assertEqual(self.decide(), ([], {}), "its own group")
        for name, got in (("its parent lives", self.decide(p100=dict(ppid=777))), ("an agent", self.decide(p101=dict(name="claude"))),
                          ("one member stands elsewhere", self.decide({100: self.F, 101: "/home/u"})), ("its own folder cannot be read", self.decide({101: self.F}))):
            self.assertEqual(got, ([], {}), name)

    def test_who_stays_protects_its_helper_and_the_helpers_of_that(self):
        """Three groups: the first holds a lease, the second works in its folder and in the third's."""
        two = self.F.replace("ab12cd34", "x_y2z3w4")
        rows = {1: dict(pid=1, ppid=0, pgid=1, tpgid=-1, name="launchd"), **{n: dict(pid=n, ppid=1, pgid=g, tpgid=-1, name="bash") for n, g in ((300, 300), (200, 200), (201, 200), (100, 100))}}
        cwds, ages = {100: self.F, 200: self.F, 201: two, 300: two}, dict.fromkeys(rows, 5 * 3600)
        self.assertEqual(len(r.orphan_test_groups(rows, cwds, set(), ages)[0]), 3)
        stop, kept = r.orphan_test_groups(rows, cwds, {100}, ages)
        self.assertEqual((stop, sorted(kept)), ([], [100, 200, 300]))

    def test_only_folders_the_configs_tests_make_count(self):
        base = os.path.realpath("/tmp")
        for name, counts in (("cfgsuite-1wg7kd1t", True), ("reaper-test-x1b2c3d4", True), ("atomic-file-test.Ab3xYz", True), ("reaper-test-x1", False), ("rdr-shop-test-server.r1", False), ("shop-test-ab12cd34", False), ("flow-test-server", False), ("flow-test-k3x9qa", True), ("claude-501", False), ("tmpab12cd34", False), ("contest-x", False), ("shop", False)):
            self.assertEqual(r.test_folder_of(f"{base}/{name}/deep"), f"{base}/{name}" if counts else "", name)
        self.assertEqual(r.test_folder_of(base), "")
        self.assertEqual(r.test_folder_of("/home/u/reaper-test-x1b2c3d4"), "")

    def test_what_a_killed_runner_left_is_gone_and_a_living_ones_stays(self):
        import session_park
        import shutil
        import signal
        runner = "import subprocess, sys, time\nprint(subprocess.Popen(['bash', '-c', 'while :; do sleep 5; done'], start_new_session=True).pid, flush=True)\ntime.sleep(60)"
        made = []
        for kill in (True, False):
            folder = os.path.join(tempfile.gettempdir(), f"reaper-test-{os.getpid() * 10 % 10 ** 7 + kill:08d}")
            os.mkdir(folder)
            process = subprocess.Popen([sys.executable, "-c", runner], cwd=folder, stdout=subprocess.PIPE, text=True)
            loop = int(process.stdout.readline())
            made.append((process, loop))
            self.addCleanup(process.stdout.close)
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
            self.addCleanup(lambda pid=loop: self.end(pid))
            if kill:
                process.send_signal(signal.SIGKILL)
                process.wait()
                shutil.rmtree(folder)
            else:
                self.addCleanup(shutil.rmtree, folder, True)
        (_, left), (_, living) = made
        with patch.object(r, "program_ages", return_value={left: 5 * 3600, living: 5 * 3600}), patch.object(session_park, "capacity_holds", return_value=(set(), set())):
            out = r.orphan_tests(False)
        self.assertEqual(len(out.get("stopped", [])), 1, out)
        self.assertEqual((self.lives(left), self.lives(living)), (False, True))

    def lives(self, pid):
        return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1] not in ("", "Z")

    def end(self, pid):
        import contextlib
        import signal
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)

    def test_the_age_of_a_program_is_read_in_every_form(self):
        from types import SimpleNamespace
        with patch.object(r.subprocess, "run", return_value=SimpleNamespace(stdout="  7 01:05\n 8 02:00:01\n 9 19-13:00:00\n")):
            self.assertEqual(r.program_ages(), {7: 65, 8: 7201, 9: 19 * 86400 + 13 * 3600})
        self.assertIn(os.getpid(), r.program_ages())


class FixtureRepos(unittest.TestCase):
    """A test's temp repo never reaches this machine's live terminals (2026-12-21: a config-suite PRDone kick on a
    temp repo ended a real login tab, and the nightly tick swept leftover suite repos)."""

    def setUp(self):
        p = patch.dict(os.environ)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("AGENT_SESSION_REAPER_STATE", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_temp_dir_repo_is_a_fixture_unless_the_run_isolates_its_state(self):
        self.assertTrue(r.fixture_repo(self.tmp.name))
        self.assertTrue(r.fixture_repo("/private/tmp/cfgsuite-x/carry-project"))
        self.assertFalse(r.fixture_repo(str(Path.home() / "dev" / "repo")))
        os.environ["AGENT_SESSION_REAPER_STATE"] = self.tmp.name
        self.assertFalse(r.fixture_repo(self.tmp.name))

    def test_kick_and_run_on_a_fixture_repo_never_judge_live_terminals(self):
        with patch.object(r, "repo_root", return_value=self.tmp.name), patch.object(r.subprocess, "Popen") as popen:
            r.kick(self.tmp.name, "7")
        popen.assert_not_called()
        with patch.object(r, "sim_lifecycle", return_value={}), patch.object(r, "finished_workers") as workers, \
                patch.object(r, "sweep") as sweep, patch.object(r, "log"):
            r.run_once(self.tmp.name, [], "PRDone", "", "7")
        workers.assert_not_called()
        sweep.assert_not_called()

    def test_the_tick_stops_proven_abandoned_stacks_but_a_test_run_never_does(self):
        done = type("R", (), {"stdout": "stopped idle stack p (/w): no live session, quiet 70 min; data volumes kept\n"})()
        with patch.object(r.subprocess, "run", return_value=done) as run:
            self.assertEqual(r.abandoned_stacks(), ["stopped idle stack p (/w): no live session, quiet 70 min; data volumes kept"])
        self.assertEqual(run.call_args.args[0][-3:], ["stack-sweep", "--apply", "--leased-only"])
        os.environ["AGENT_SESSION_REAPER_STATE"] = self.tmp.name
        with patch.object(r.subprocess, "run") as run:
            self.assertEqual(r.abandoned_stacks(), [])
        run.assert_not_called()

    def test_a_login_tab_is_judged_only_by_its_own_repos_sweep(self):
        info = {"address": "t13n", "name": "claude-login-mac", "status": {"state": "idle"}, "status_ms": 1000,
                "foreground": {"pid": 5, "cwd": "/home/u/dev/app"}, "labels": {}}
        term = {"address": "t13n", "name": "claude-login-mac", "status": "idle", "agent": "claude-code",
                "cwd": "/home/u/dev/app", "state": "live"}
        with patch.object(r, "hc", return_value=(0, info)):
            self.assertEqual(r.worker_verdict(dict(term), "/other/repo", {}, [], "", 100000), "not this repo's worker")
            self.assertEqual(r.worker_verdict(dict(term), "/home/u/dev/app", {}, [], "", 100000), "")


class CleanupTimer(unittest.TestCase):
    """25 Dec 2026: the hourly cleanup timer of a server was stopped by hand for a sleep order; the order ended that
    afternoon and nothing started it again. Every call goes to a fake systemctl."""

    def setUp(self):
        import machine_allocator
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.rows = []
        (self.tmp / "systemctl").write_text(
            '#!/bin/sh\ncd "%s"\necho "$2 $3" >> calls\ncase "$2" in\n  is-enabled|is-active) cat $2 ;;\n'
            '  start) if [ -f refuse ]; then echo "Failed to start" >&2; exit 1; fi; echo active > is-active ;;\nesac\n' % self.tmp)
        (self.tmp / "systemctl").chmod(0o755)
        units = self.tmp / "units"
        units.mkdir()
        for p in (patch.dict(os.environ, {"PATH": str(self.tmp) + os.pathsep + os.environ["PATH"],
                                          "AGENT_SYSTEMD_USER_DIR": str(units),
                                          "AGENT_HEAVY_HOLD_FILE": str(self.tmp / "heavy-hold.json"),
                                          "AGENT_MACHINE_REGISTRY": str(self.tmp / "machines.json")}),
                  patch.object(r, "SYSTEMD_DIR", units), patch.object(r, "RULED_OUT", self.tmp / "ruled-out"),
                  patch.object(r, "log", self.rows.append)):
            p.start()
            self.addCleanup(p.stop)
        self.alloc, self.units = machine_allocator, units
        for name, text in r.timer_units().items():
            (units / name).write_text(text)
        self.systemd("enabled", "inactive")
        self.order(quiet=False)

    def systemd(self, enabled, active):
        (self.tmp / "is-enabled").write_text(enabled + "\n")
        (self.tmp / "is-active").write_text(active + "\n")
        (self.tmp / "calls").write_text("")

    def order(self, **order):
        (self.tmp / "sleep-order.json").write_text(json.dumps(order))

    def starts(self):
        return (self.tmp / "calls").read_text().count("start ")

    def test_a_timer_an_ended_order_left_stopped_is_started_again(self):
        self.assertEqual(r.heal_timer("Wake")["state"], "running")
        self.assertIn("start agents-session-reaper.timer", (self.tmp / "calls").read_text())
        self.assertEqual([row["timer"] for row in self.rows], [{"found": "stopped", "why": "inactive"}, {"started": True}])
        self.assertEqual((r.heal_timer("Wake")["state"], self.starts(), len(self.rows)), ("running", 1, 2))
        self.systemd("enabled", "inactive")
        self.order(quiet=True, until=time.time() - 1)  # an order that ran out by its own time is over too
        self.assertEqual(r.heal_timer("Wake")["state"], "running")

    def test_nothing_starts_under_his_order_or_on_a_ruled_out_machine(self):
        self.order(quiet=True, until=None)
        self.assertIn("sleep order", r.heal_timer("Wake")["why"])
        (self.tmp / "sleep-order.json").write_text("half a fi")
        self.assertEqual(r.heal_timer("Wake")["state"], "skip")
        self.order(quiet=False)
        (self.tmp / "ruled-out").write_text("")
        self.assertIn("ruled out", r.heal_timer("Wake")["why"])
        self.assertEqual((self.starts(), self.rows), (0, []))

    def test_the_registrys_own_order_counts_and_a_silent_systemd_is_no_skip(self):
        with patch.object(self.alloc, "read_registry", return_value={"machines": [{"name": "box", "local": True, "_quiet_order": {"quiet": True, "until": None}}]}):
            self.assertIn("sleep order", r.heal_timer("Wake")["why"])
        (self.tmp / "systemctl").write_text("#!/bin/sh\nexit 1\n")
        self.assertEqual((r.heal_timer("Wake")["state"], self.starts()), ("unknown", 0))

    def test_a_timer_that_cannot_be_read_never_stops_the_cleanup(self):
        with patch.object(r, "heal_timer", side_effect=OSError), patch.object(r, "run_once") as ran, patch.object(r.os, "nice"), \
                patch.object(sys, "argv", ["x", "run", "--repo", str(self.tmp), "--event", "Wake"]):
            self.assertEqual(r.main(), 0)
        ran.assert_called_once()
        self.assertEqual(self.rows[-1]["timer"], {"skipped": "OSError"})

    def test_a_timer_he_switched_off_or_never_installed_is_never_started(self):
        for enabled in ("disabled", "masked"):
            self.systemd(enabled, "inactive")
            self.assertEqual(r.heal_timer("Wake")["state"], "skip")
            self.assertEqual(self.starts(), 0)
        self.systemd("enabled", "inactive")
        (self.units / "agents-session-reaper.timer").unlink()
        self.assertEqual(r.heal_timer("Wake")["state"], "skip")
        self.assertEqual((self.tmp / "calls").read_text(), "")

    def test_a_unit_that_differs_from_the_template_is_not_started(self):
        with (self.units / "agents-session-reaper.service").open("a") as unit:
            unit.write("ExecStartPost=/usr/bin/true\n")
        got = r.heal_timer("Wake")
        self.assertEqual((got["state"], self.starts()), ("changed", 0))
        self.assertIn("agents-session-reaper.service differs", got["why"])
        self.assertEqual([row["timer"]["found"] for row in self.rows], ["changed"])

    def test_a_failed_start_is_logged_and_tried_again(self):
        (self.tmp / "refuse").write_text("")
        self.assertEqual(r.heal_timer("Wake")["state"], "stopped")
        self.assertEqual(self.rows[-1]["timer"], {"started": False, "failed": "Failed to start"})
        self.assertEqual((r.heal_timer("Wake")["state"], self.starts()), ("stopped", 2))
        (self.tmp / "refuse").unlink()
        self.assertEqual(r.heal_timer("Wake")["state"], "running")

    def test_no_answer_from_systemd_is_unknown(self):
        (self.tmp / "is-enabled").write_text("")
        self.assertEqual(r.heal_timer("Wake")["state"], "unknown")
        self.assertEqual(self.starts(), 0)

    def test_every_tick_and_session_event_asks_and_a_preview_does_not(self):
        with patch.object(r, "heal_timer") as heal, patch.object(r, "tick"), patch.object(r, "run_once"), \
                patch.object(r.os, "nice"), patch.object(r, "own_scope") as moved:
            r.main(["tick", "--event", "Nightly"])
            r.main(["run", "--event", "SessionStart"])
            moved.assert_not_called()  # it replaces the program: loaded into a test, it would start the real clean-up
            self.assertEqual([c.args for c in heal.call_args_list], [("Nightly",), ("SessionStart",)])
            heal.reset_mock()
            (self.tmp / "ruled-out").write_text("")
            r.main(["tick"])
            heal.assert_not_called()


if __name__ == "__main__":
    unittest.main()
