#!/usr/bin/env python3
"""Focused regression checks for done-worker retention; all service/process reads are mocked."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("reaper_workers", HERE / "session-reaper.py")
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
import session_park
import supervisor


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

    def test_codex_facts_use_payload_not_claude_record(self):
        facts = r.transcript_facts(self.rollout)
        self.assertEqual(facts["branches"], {"fix"})
        self.assertEqual(facts["cwds"], {self.root + "/wt"})

    def test_dirty_or_unmerged_worktree_stays(self):
        r.git.return_value = (0, " M wip")
        self.assertIn("uncommitted", self.verdict())
        r.git.side_effect = lambda path, *a, **k: (0, "" if "status" in a else "unique")
        r.tip_merged.return_value = False
        self.assertIn("unmerged", self.verdict())

    def test_open_source_is_resume_point_but_completed_helper_can_close(self):
        self.prs["state"][123] = "OPEN"
        self.assertIn("resume point", self.verdict())
        self.info["labels"] = {"queue.role": "helper", "queue.state": "done"}
        self.assertEqual(self.verdict(), "")

    def test_superseded_source_needs_live_replacement(self):
        self.prs["state"][123] = "OPEN"
        self.info["labels"] = {"queue.state": "superseded", "queue.resume": "t3"}
        r.hc.side_effect = lambda *a, **k: (0, self.info if a[1] == "t2" else {"state": "live"})
        self.assertEqual(self.verdict(), "")
        r.hc.side_effect = lambda *a, **k: (0, self.info if a[1] == "t2" else {"state": "exited"})
        self.assertIn("resume point", self.verdict())

    def test_protected_or_resumed_or_recent_terminal_stays(self):
        self.info["labels"] = {"role": "orchestrator"}
        self.assertIn("protected", self.verdict())
        self.info["labels"] = {}
        self.info["status"]["state"] = "working"
        self.assertIn("active", self.verdict())
        self.info["status"]["state"] = "done"
        self.info["status_ms"] = 100000000
        self.assertIn("finished less", self.verdict())

    def test_open_obligation_capacity_hold_and_live_task_each_retain(self):
        r.worker_open_obligations.return_value = True
        self.assertIn("obligation", self.verdict())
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
                patch.object(r, "worktrees", return_value=[]), patch.object(r, "worker_verdict", return_value=""):
            out = r.finished_workers(self.root, False)
        self.assertFalse(any(a[0] == "kill" for a in calls))
        self.assertIn("changed", out["kept"]["t2 pr-123"])

    def test_children_are_signalled_only_with_the_same_birth_receipt(self):
        with patch.object(r, 'process_birth', side_effect=lambda pid: {12001: 'same', 12002: 'new'}.get(pid, '')), \
                patch.object(r.os, 'kill') as kill:
            out = r.stop_owned_children({12001: 'same', 12002: 'old', 12003: 'gone'})
        self.assertEqual(out['signalled'], [12001])
        self.assertEqual(kill.call_count, 1)
        self.assertEqual(kill.call_args.args, (12001, r.signal.SIGTERM))


if __name__ == "__main__":
    unittest.main()
