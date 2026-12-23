#!/usr/bin/env python3
"""bin/public_repo_scan.py: a private string, home path or private IP in a public repo's diff or image is a hold, and
so is a failing test file of the repo on the scanned head (run in a throwaway worktree)."""
import importlib.util
import contextlib
import copy
import io
import json
import os
import unittest
from unittest.mock import patch
import socket
import subprocess
import tempfile
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("prs", Path(__file__).resolve().parent / "public_repo_scan.py")
prs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prs)
FAILS = []
strings = prs.private_strings()
home = str(Path.home())
if home not in strings or socket.gethostname().split(".")[0] not in strings and len(socket.gethostname().split(".")[0]) > 4:
    FAILS.append(f"private strings miss the home path or hostname: {strings}")
for text, want in ((f"+ cwd {home}/dev/app".encode(), True), (b"+ ssh 100.108.1.2", True), (b"+ host 192.168.0.4", True),
                   (b"+ colour #1e2030, a neutral stand-in agent", False), (b"+ version 1.2.3.4", False)):
    got = bool(prs.hits_in(text, strings))
    if got != want:
        FAILS.append(f"hits_in({text!r}) = {got}, want {want}")
# The repo's own tests run on the head: a passing file adds nothing, a failing one is a hold naming it, and the
# live checkout is left where it was.
with tempfile.TemporaryDirectory() as tmp:
    repo = Path(tmp) / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a], cwd=repo,
                                    capture_output=True, text=True, check=True).stdout.strip()
    git("init", "-q", "-b", "main")
    (repo / "ok.test.py").write_text("print('ok')\n")
    git("add", "-A"); git("commit", "-qm", "pass")
    good = git("rev-parse", "HEAD")
    (repo / "bad.test.py").write_text("raise SystemExit(3)\n")
    git("add", "-A"); git("commit", "-qm", "fail")
    bad = git("rev-parse", "HEAD")
    git("checkout", "-q", good)
    if prs.repo_tests(repo, good):
        FAILS.append(f"a passing test file was a hold: {prs.repo_tests(repo, good)}")
    held = prs.repo_tests(repo, bad)
    if not any("bad.test.py" in h for h in held):
        FAILS.append(f"a failing test file was not a hold: {held}")
    if git("rev-parse", "HEAD") != good or git("worktree", "list").count("\n") != 0:
        FAILS.append("the scan moved the live checkout or left a worktree behind")


class KeptLikeConfig(unittest.TestCase):
    HEAD = "a" * 40
    NEXT = "b" * 40
    REPO = "example/tooling"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.clone = self.home / "clone"
        self.clone.mkdir()
        (self.clone / ".git").mkdir()
        self.identity = self.home / "identity.json"
        self.identity.write_text(json.dumps({"keptLikeConfig": [self.REPO]}))
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {"AGENT_IDENTITY_FILE": str(self.identity)}).start()
        self.facts = {"number": 17, "state": "open", "draft": False, "user": {"login": "example"},
                      "head": {"sha": self.HEAD, "ref": "feature", "repo": {"full_name": self.REPO, "fork": False}},
                      "base": {"ref": "main", "repo": {"full_name": self.REPO}}, "mergeable_state": "clean"}
        self.calls = []
        self.race = False
        self.scan_result = (self.HEAD, [])
        self.hold = patch.object(prs, "native_hold", create=True).start()
        self.gate = patch.object(prs, "local_gate", create=True).start()
        self.live = patch.object(prs, "live_gate", create=True).start()
        self.scanner = patch.object(prs, "scan", side_effect=lambda *_: self.scan_result).start()
        patch.object(prs, "record").start()
        patch.object(prs, "run", side_effect=self.gh).start()

    def gh(self, args, **kwargs):
        self.calls.append(args)
        if args[:3] == ["gh", "api", "user"]:
            out = "example\n"
        elif args[:2] == ["gh", "api"]:
            out = json.dumps(self.facts)
        elif args[:3] == ["gh", "pr", "merge"]:
            if self.race:
                return subprocess.CompletedProcess(args, 1, "", "head does not match")
            out = "merged\n"
        elif args[:4] == ["git", "remote", "get-url", "origin"]:
            out = "https://github.com/" + self.REPO + ".git\n"
        else:
            raise AssertionError("unexpected command: " + repr(args))
        return subprocess.CompletedProcess(args, 0, out, "")

    def go(self, repo=None):
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = prs.main(["merge", "--repo", repo or self.REPO, "--pr", "17", "--clone", str(self.clone)])
        except SystemExit as error:
            self.fail("merge CLI unavailable: " + str(error))
        return code, output.getvalue()

    def refused(self, phrase, repo=None):
        code, text = self.go(repo)
        self.assertNotEqual(code, 0, text)
        self.assertIn(phrase, text)
        self.assertFalse(any(a[:3] == ["gh", "pr", "merge"] for a in self.calls), self.calls)

    def test_worktree_image_uses_git_resolved_path(self):
        # Exact old failure: .git is a file in a worktree. No real gh, repo tests or secret scan runs.
        work = self.home / "worktree"
        work.mkdir()
        (work / ".git").write_text("gitdir: ../metadata\n")
        metadata = self.home / "metadata"
        metadata.mkdir()
        image_path = metadata / "public-scan-image"

        def commands(args, **kwargs):
            if args[:3] == ["gh", "pr", "view"]:
                out = json.dumps({"headRefOid": self.HEAD, "baseRefName": "main"})
            elif args[:2] == ["git", "merge-base"]:
                out = self.NEXT
            elif args[:3] == ["git", "diff", "--name-only"]:
                out = "picture.png\n"
            elif args[:2] == ["git", "rev-parse"]:
                self.assertIn("--git-path", args)
                out = str(image_path)
            else:
                out = ""
            return subprocess.CompletedProcess(args, 0, out, "")

        # Let the real scan execute, with all subprocesses replaced by fixture responses.
        real_scan = _REAL_SCAN
        with patch.object(prs, "run", side_effect=commands), patch.object(prs, "private_strings", return_value=[]), \
             patch.object(prs, "repo_tests", return_value=[]), patch.object(prs, "image_metadata", return_value=b""), \
             patch.object(prs.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            self.assertEqual(real_scan(self.REPO, "17", work), (self.HEAD, []))
        self.assertFalse(image_path.exists())
        self.assertTrue((work / ".git").is_file())

    def test_policy_requires_an_exact_nonempty_string_list(self):
        for data, phrase in (({}, "missing"), ({"keptLikeConfig": []}, "empty"),
                             ({"keptLikeConfig": "example/tooling"}, "list"),
                             ({"keptLikeConfig": [self.REPO, 1]}, "string"),
                             ({"keptLikeConfig": [self.REPO, "example/other.git"]}, "owner/repo")):
            with self.subTest(data=data):
                self.identity.write_text(json.dumps(data))
                self.refused(phrase)
                self.calls.clear()
        self.identity.write_text("{")
        self.refused("malformed")
        self.identity.unlink()
        self.refused("missing")

    def test_similar_case_suffix_fork_and_unlisted_repo_have_no_authority(self):
        for repo in ("other/tooling", "example/tooling-copy", "Example/tooling", "example/Tooling", "example/tooling.git"):
            with self.subTest(repo=repo):
                self.refused("policy", repo)
                self.calls.clear()

    def test_two_entries_allow_the_exact_second_repository(self):
        self.identity.write_text(json.dumps({"keptLikeConfig": ["example/another", self.REPO]}))
        self.assertEqual(self.go()[0], 0)
        merge, = [a for a in self.calls if a[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(merge, ["gh", "pr", "merge", "17", "-R", self.REPO,
                                 "--match-head-commit", self.HEAD, "--squash", "--delete-branch"])
        self.scanner.assert_called_once()
        self.hold.assert_called()
        self.gate.assert_called()
        self.live.assert_called_once()

    def test_closed_merged_draft_foreign_author_fork_and_dirty_pr_refuse(self):
        original = copy.deepcopy(self.facts)
        for change, phrase in (({"state": "closed"}, "not open"), ({"state": "merged"}, "not open"),
                               ({"draft": True}, "draft"), ({"user": {"login": "teammate"}}, "author"),
                               ({"mergeable_state": "dirty"}, "clean")):
            with self.subTest(change=change):
                self.facts = {**copy.deepcopy(original), **change}
                self.refused(phrase)
                self.calls.clear()
        self.facts = copy.deepcopy(original)
        self.facts["head"]["repo"]["fork"] = True
        self.refused("fork")
        self.facts = copy.deepcopy(original)
        self.facts["head"]["repo"]["full_name"] = "contributor/tooling"
        self.refused("fork")

    def test_hold_missing_red_or_stale_gate_and_scan_fail_before_merge(self):
        for helper, reason in ((self.hold, "explicit hold"), (self.gate, "gate missing"),
                               (self.gate, "gate red"), (self.gate, "gate stale"), (self.live, "CI red")):
            with self.subTest(reason=reason):
                helper.side_effect = RuntimeError(reason)
                self.refused(reason)
                helper.side_effect = None
                self.calls.clear()
        self.scan_result = (self.HEAD, ["secret scan failed"])
        self.refused("secret scan failed")
        self.scan_result = (self.NEXT, [])
        self.refused("head changed")

    def test_receipt_never_skips_a_new_scan(self):
        with patch.object(prs, "passed", return_value=True) as receipt:
            self.assertEqual(self.go()[0], 0)
        receipt.assert_not_called()
        self.scanner.assert_called_once()

    def test_head_change_at_the_merge_is_rejected_by_the_pin_without_retry(self):
        self.race = True
        code, text = self.go()
        self.assertNotEqual(code, 0)
        self.assertIn("head does not match", text)
        merge = [a for a in self.calls if a[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(len(merge), 1)
        self.assertIn(self.HEAD, merge[0])

    def test_passed_receipt_refuses_when_the_private_entry_is_missing(self):
        self.identity.write_text("{}")
        receipt = self.home / "receipts.jsonl"
        receipt.write_text(json.dumps({"repo": self.REPO, "head": self.HEAD, "result": "pass"}) + "\n")
        with patch.object(prs, "RECORD", receipt):
            self.assertFalse(prs.passed(self.REPO, self.HEAD))

    def test_local_gate_reuses_existing_records_and_tier_verdict(self):
        proof = self.clone / ".context"
        proof.mkdir()
        ledger = proof / "intent-ledger.md"
        line = f"## 2026-12-23T15:00:00Z · session fixture · gate\ngate: feature {self.HEAD} PASS light All stages ran\n"
        ledger.write_text(line)
        real = _REAL_LOCAL_GATE
        real(self.clone, self.HEAD, "feature")
        ledger.write_text(line + f"## 2026-12-23T16:00:00Z · session fixture · gate\ngate: feature {self.HEAD} BLOCKED light red test\n")
        with self.assertRaisesRegex(RuntimeError, "gate"):
            real(self.clone, self.HEAD, "feature")
        ledger.write_text(line.replace(self.HEAD, self.NEXT))
        with self.assertRaisesRegex(RuntimeError, "gate"):
            real(self.clone, self.HEAD, "feature")

    def test_native_hold_uses_the_existing_policy_reader(self):
        import decision_ledger
        real = _REAL_NATIVE_HOLD
        with patch.object(decision_ledger, "policy_states", return_value={}), \
             patch.object(decision_ledger, "policy_native_control", return_value=(1, False, {})) as control:
            with self.assertRaisesRegex(RuntimeError, "hold"):
                real(self.clone, self.REPO, "17")
        self.assertEqual(control.call_args.args[3], "17")

    def test_no_ci_uses_the_existing_exact_head_pass_and_live_gate_path(self):
        def gate_run(args, **kwargs):
            rc = 7 if "pr-ci-wait.py" in str(args[1]) else 0
            return subprocess.CompletedProcess(args, rc, "no CI workflows" if rc else "PASS", "")
        with patch.object(prs, "run", side_effect=gate_run) as called:
            _REAL_LIVE_GATE(self.clone, self.REPO, "17", self.HEAD)
        self.assertEqual(called.call_count, 2)

    def test_a_policy_revoked_during_the_scan_stops_before_merge(self):
        def revoke(*_):
            self.identity.write_text("{}")
            return self.HEAD, []
        self.scanner.side_effect = revoke
        self.refused("policy missing")

    def test_a_hold_added_during_the_scan_stops_before_merge(self):
        self.hold.side_effect = [None, RuntimeError("explicit hold after scan")]
        self.refused("explicit hold after scan")


_REAL_SCAN = prs.scan
_REAL_LOCAL_GATE = getattr(prs, "local_gate", None)
_REAL_NATIVE_HOLD = getattr(prs, "native_hold", None)
_REAL_LIVE_GATE = getattr(prs, "live_gate", None)
if FAILS:
    print("\n".join("FAIL " + f for f in FAILS))
    sys.exit(1)
if __name__ == "__main__":
    unittest.main()
