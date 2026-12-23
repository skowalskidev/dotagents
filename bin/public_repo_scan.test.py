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
        self.identity = self.home / ".agents" / "identity.local.json"
        self.identity.parent.mkdir()
        self.identity.write_text(json.dumps({"keptLikeConfig": [self.REPO]}))
        self.addCleanup(patch.stopall)
        patch.object(prs, "system_home", return_value=self.home, create=True).start()
        patch.object(prs, "AGENTS", self.identity.parent).start()  # exact prior version's fixture root for base-red replay
        self.payload = {"session_id": "fixture-session", "transcript_path": str(self.home / "native.jsonl")}
        self.context = patch.object(prs, "current_session", return_value=self.payload, create=True).start()
        import guarded_rollback
        self.labels = patch.object(guarded_rollback, "hold_label_reason", return_value="", create=True).start()
        self.facts = {"number": 17, "state": "open", "draft": False, "user": {"login": "example"},
                      "head": {"sha": self.HEAD, "ref": "feature", "repo": {"full_name": self.REPO, "fork": False}},
                      "base": {"ref": "main", "repo": {"full_name": self.REPO}}, "mergeable_state": "clean", "labels": []}
        self.calls = []
        self.race = False
        self.deletion_failed = False
        self.reviews = [[]]
        self.views = []
        self.sleep = patch.object(prs.time, "sleep").start()
        self.scan_result = (self.HEAD, [])
        self.hold = patch.object(prs, "native_hold", create=True).start()
        self.gate = patch.object(prs, "local_gate", create=True).start()
        self.live = patch.object(prs, "live_gate", create=True, return_value=False).start()
        self.gate.return_value = "All stages ran"
        self.scanner = patch.object(prs, "scan", side_effect=lambda *_: self.scan_result).start()
        patch.object(prs, "record").start()
        patch.object(prs, "run", side_effect=self.gh).start()

    def gh(self, args, **kwargs):
        self.calls.append(args)
        if args[:3] == ["gh", "api", "user"]:
            out = "example\n"
        elif args[:2] == ["gh", "api"]:
            if args[2].endswith("/reviews"):
                out = json.dumps(self.reviews)
            else:
                out = json.dumps(self.views.pop(0) if self.views else self.facts)
        elif args[:3] == ["gh", "pr", "merge"]:
            if self.deletion_failed:
                self.facts.update(state="closed", merged=True)
                return subprocess.CompletedProcess(args, 1, "", "failed to delete remote branch")
            if self.race:
                return subprocess.CompletedProcess(args, 1, "", "head does not match")
            out = "merged\n"
        elif args[:3] == ["git", "check-ref-format", "--branch"]:
            return subprocess.CompletedProcess(args, 1 if args[3] in ("bad ref", "-option", "bad..ref") else 0, "", "invalid branch")
        elif args[:4] == ["git", "remote", "get-url", "origin"]:
            out = "https://github.com/" + self.REPO + ".git\n"
        else:
            raise AssertionError("unexpected command: " + repr(args))
        return subprocess.CompletedProcess(args, 0, out, "")

    def go(self, repo=None, pr="17"):
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = prs.main(["merge", "--repo", repo or self.REPO, "--pr", pr, "--clone", str(self.clone)])
        except SystemExit as error:
            code = error.code
        return code, output.getvalue()

    def refused(self, phrase, repo=None, pr="17"):
        code, text = self.go(repo, pr)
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
        self.facts["head"]["repo"]["full_name"] = "contributor/tooling"
        self.refused("another repository")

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
        with patch.object(prs, "run", side_effect=gate_run) as called, patch.object(prs, "local_gate", return_value="no CI workflows: local gate list passed at " + self.HEAD):
            _REAL_LIVE_GATE(self.clone, self.REPO, "17", self.HEAD, "no CI workflows: local gate list passed at " + self.HEAD)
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


    def test_environment_cannot_supply_an_authorizing_policy(self):
        self.identity.write_text(json.dumps({"keptLikeConfig": ["example/different"]}))
        alternate = self.home / "supplied-home"
        supplied = alternate / ".agents" / "identity.local.json"
        supplied.parent.mkdir(parents=True)
        supplied.write_text(json.dumps({"keptLikeConfig": [self.REPO]}))
        with patch.dict(os.environ, {"AGENT_IDENTITY_FILE": str(supplied), "AGENT_HOME": str(supplied.parent), "HOME": str(alternate)}):
            self.refused("policy")

    def test_command_prefix_environment_is_ignored_at_fresh_import(self):
        import pwd
        from types import SimpleNamespace
        self.identity.write_text(json.dumps({"keptLikeConfig": ["example/different"]}))
        alternate = self.home / "prefix-home"
        injected = alternate / ".agents" / "identity.local.json"
        injected.parent.mkdir(parents=True)
        injected.write_text(json.dumps({"keptLikeConfig": [self.REPO]}))
        env = {"HOME": str(alternate), "AGENT_HOME": str(injected.parent), "AGENT_IDENTITY_FILE": str(injected)}
        source = Path(prs.__file__)
        with patch.dict(os.environ, env), patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.home))):
            spec = importlib.util.spec_from_file_location("policy_prefix_fixture", source)
            command = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(command)
            with patch.object(command, "run", side_effect=self.gh), patch.object(command, "native_hold"), \
                 patch.object(command, "local_gate", return_value="All stages ran"), patch.object(command, "live_gate", return_value=False), \
                 patch.object(command, "scan", return_value=(self.HEAD, [])), patch.object(command, "record"), \
                 contextlib.redirect_stderr(io.StringIO()) as errors:
                code = command.main(["merge", "--repo", self.REPO, "--pr", "17", "--clone", str(self.clone)])
        self.assertNotEqual(code, 0)
        self.assertIn("policy", errors.getvalue())
        self.assertFalse(any(a[:3] == ["gh", "pr", "merge"] for a in self.calls))

    def test_listed_work_repository_refuses(self):
        self.identity.write_text(json.dumps({"keptLikeConfig": [self.REPO], "workOrgMatch": "example/"}))
        self.refused("work")

    def test_unknown_native_session_refuses_without_calling_merge(self):
        self.hold.side_effect = lambda *args: _REAL_NATIVE_HOLD(*args)
        self.context.side_effect = RuntimeError("native session unknown")
        self.refused("session unknown")

    def test_running_session_transcript_is_found_without_path_environment(self):
        import human_record, session_learning
        sid = "11111111-1111-4111-8111-111111111111"
        path = self.home / ".codex/sessions/2026/12/23" / ("rollout-fixture-" + sid + ".jsonl")
        path.parent.mkdir(parents=True)
        path.write_text('{"type":"session_meta"}\n')
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": sid, "CLAUDE_TRANSCRIPT_PATH": ""}), \
             patch.object(human_record, "transcript_for", return_value=str(path)) as lookup:
            self.assertEqual(_REAL_CURRENT_SESSION(self.clone), {"session_id": sid, "transcript_path": str(path)})
        lookup.assert_called_once_with(sid, "")

    def test_current_unnumbered_hold_refuses_before_merge(self):
        import human_record, decision_ledger
        self.hold.side_effect = lambda *args: _REAL_NATIVE_HOLD(*args)
        with patch.object(decision_ledger, "policy_states", return_value={}), \
             patch.object(decision_ledger, "policy_native_control", return_value=None), \
             patch.object(human_record, "_typed_texts", return_value=["hold off merging this for now"]):
            self.refused("hold")

    def test_recorded_unnumbered_hold_refuses_before_merge(self):
        import human_record, decision_ledger
        self.hold.side_effect = lambda *args: _REAL_NATIVE_HOLD(*args)
        state = {"held": {"action": "hold", "pr": "", "quote": "hold off merging this for now"}}
        with patch.object(decision_ledger, "policy_states", return_value=state), \
             patch.object(decision_ledger, "policy_native_control", return_value=None), \
             patch.object(human_record, "_typed_texts", return_value=["continue the implementation"]):
            self.refused("hold")

    def test_journal_key_home_prefix_cannot_hide_a_recorded_hold(self):
        import human_record, decision_ledger
        self.hold.side_effect = lambda *args: _REAL_NATIVE_HOLD(*args)
        expected = str(self.home / ".agents" / "state")
        def states(*_):
            return {"held": {"action": "hold", "pr": "17"}} if os.environ.get("DECISION_LEDGER_HOME") == expected else {}
        with patch.dict(os.environ, {"DECISION_LEDGER_HOME": str(self.home / "supplied-state")}), \
             patch.object(decision_ledger, "policy_states", side_effect=states), \
             patch.object(decision_ledger, "policy_native_control", return_value=None), \
             patch.object(human_record, "_typed_texts", return_value=["continue the implementation"]):
            self.refused("hold")
            self.assertEqual(os.environ["DECISION_LEDGER_HOME"], str(self.home / "supplied-state"))

    def test_hold_labels_use_existing_reader_and_prevent_merge(self):
        import guarded_rollback
        for label in ("hold", "do-not-merge", "WIP"):
            with self.subTest(label=label):
                self.facts["labels"] = [{"name": label}]
                self.labels.side_effect = _REAL_HOLD_LABEL_REASON
                self.refused("hold label")
                self.calls.clear()

    def test_latest_decisive_review_per_person_must_allow_merge(self):
        self.reviews = [[{"id": 50, "user": {"login": "reviewer"}, "state": "APPROVED"}],
                        [{"id": 4, "user": {"login": "reviewer"}, "state": "CHANGES_REQUESTED"}]]
        self.refused("changes requested")
        self.calls.clear()
        self.reviews[1].append({"id": 6, "user": {"login": "reviewer"}, "state": "COMMENTED"})
        self.refused("changes requested")
        self.calls.clear()
        self.reviews[1].append({"id": 7, "user": {"login": "reviewer"}, "state": "APPROVED"})
        self.assertEqual(self.go()[0], 0)

    def test_no_ci_requires_pass_record_naming_the_passed_local_gatelist(self):
        self.live.side_effect = lambda *args: _REAL_LIVE_GATE(*args)
        old = self.gh
        def response(args, **kwargs):
            if str(args[1]).endswith("pr-landing-gate.py"):
                return subprocess.CompletedProcess(args, 0, "PASS", "")
            if str(args[1]).endswith("pr-ci-wait.py"):
                return subprocess.CompletedProcess(args, 7, "no workflows", "")
            return old(args, **kwargs)
        self.gate.return_value = "All stages ran"
        with patch.object(prs, "run", side_effect=response):
            self.refused("local gate list")
        self.assertFalse(self.scanner.called)

    def test_no_ci_full_merge_requires_current_matching_gatelist_clause(self):
        self.live.side_effect = lambda *args: _REAL_LIVE_GATE(*args)
        old = self.gh
        def response(args, **kwargs):
            if str(args[1]).endswith("pr-landing-gate.py"):
                return subprocess.CompletedProcess(args, 0, "PASS", "")
            if str(args[1]).endswith("pr-ci-wait.py"):
                return subprocess.CompletedProcess(args, 7, "no workflows", "")
            return old(args, **kwargs)
        with patch.object(prs, "run", side_effect=response):
            self.gate.return_value = "no CI workflows: local gate list passed at " + self.NEXT
            self.refused("local gate list")
            self.gate.return_value = "no CI workflows: local gate list passed at " + self.HEAD
            self.gate.side_effect = [self.gate.return_value, "All stages ran"]
            self.refused("local gate list")
            self.gate.side_effect = None
            self.assertEqual(self.go()[0], 0)

    def test_pr_argument_is_positive_decimal_and_matches_returned_number(self):
        for value in ("0", "-1", "01", "17.0", "17/../18", "wrong"):
            with self.subTest(pr=value):
                self.refused("PR", pr=value)
                self.calls.clear()
        self.facts["number"] = 18
        self.refused("number")

    def test_unknown_mergeability_has_three_bounded_reads_before_scan(self):
        unknown = copy.deepcopy(self.facts)
        unknown["mergeable_state"] = "unknown"
        self.views = [unknown, unknown, unknown]
        self.refused("unknown")
        self.assertEqual(self.sleep.call_args_list, [unittest.mock.call(2), unittest.mock.call(2)])
        self.scanner.assert_not_called()
        self.views = [unknown, copy.deepcopy(self.facts)]
        self.assertEqual(self.go()[0], 0)
        self.scanner.assert_called_once()

    def test_unknown_mergeability_after_scan_does_not_repeat_scan(self):
        unknown = copy.deepcopy(self.facts)
        unknown["mergeable_state"] = "unknown"
        self.views = [copy.deepcopy(self.facts), unknown, unknown, unknown]
        self.refused("unknown")
        self.scanner.assert_called_once()

    def test_successful_merge_with_failed_branch_deletion_is_not_hold(self):
        self.deletion_failed = True
        code, text = self.go()
        self.assertEqual(code, 0, text)
        self.assertIn("merged", text)
        self.assertIn("branch deletion failed", text)
        self.assertNotIn("HOLD", text)
        self.assertEqual(len([a for a in self.calls if a[:3] == ["gh", "pr", "merge"]]), 1)

    def test_same_repository_head_is_allowed_when_listed_repository_is_a_fork(self):
        self.facts["head"]["repo"]["fork"] = True
        self.assertEqual(self.go()[0], 0)

    def test_origin_base_head_branch_and_second_read_fail_closed(self):
        original = copy.deepcopy(self.facts)
        old = self.gh
        def wrong_origin(args, **kwargs):
            if args[:4] == ["git", "remote", "get-url", "origin"]:
                return subprocess.CompletedProcess(args, 0, "https://github.com/example/different.git", "")
            return old(args, **kwargs)
        with patch.object(prs, "run", side_effect=wrong_origin):
            self.refused("origin")
        for field, value, phrase in (("base", {"repo": {"full_name": "example/different"}}, "base"),
                                     ("head", {**original["head"], "sha": "not-a-sha"}, "head"),
                                     ("head", {**original["head"], "ref": ""}, "branch"),
                                     ("head", {**original["head"], "ref": "bad..ref"}, "branch")):
            self.facts = {**copy.deepcopy(original), field: value}
            self.refused(phrase)
            self.scanner.assert_not_called()
        self.facts = copy.deepcopy(original)
        after = copy.deepcopy(original)
        after["head"]["sha"] = self.NEXT
        self.views = [copy.deepcopy(original), after]
        self.refused("head changed after")

    def test_second_local_gate_and_journal_hold_prevent_merge(self):
        self.gate.side_effect = ["All stages ran", RuntimeError("gate changed after scan")]
        self.refused("gate changed after scan")
        self.gate.side_effect = None
        self.hold.side_effect = lambda *args: _REAL_NATIVE_HOLD(*args)
        import decision_ledger, human_record
        with patch.object(decision_ledger, "policy_states", return_value={"x": {"action": "hold", "pr": "17"}}), \
             patch.object(decision_ledger, "policy_native_control", return_value=None), \
             patch.object(human_record, "_typed_texts", return_value=["continue the implementation"]):
            self.refused("hold")

    def test_real_live_gate_rejects_landing_failure_and_every_red_ci_code(self):
        self.live.side_effect = lambda *args: _REAL_LIVE_GATE(*args)
        old = self.gh
        for landing, ci in ((1, 0), *[(0, code) for code in (1, 2, 3, 4, 5, 6)]):
            def response(args, **kwargs):
                if str(args[1]).endswith("pr-landing-gate.py"):
                    return subprocess.CompletedProcess(args, landing, "", "landing failed")
                if str(args[1]).endswith("pr-ci-wait.py"):
                    return subprocess.CompletedProcess(args, ci, "", "CI failed")
                return old(args, **kwargs)
            with self.subTest(landing=landing, ci=ci), patch.object(prs, "run", side_effect=response):
                self.refused("landing failed" if landing else "CI")

    def test_existing_gate_parser_covers_worker_file_branch_and_unclosed_fence(self):
        proof = self.clone / ".context"
        proof.mkdir()
        target = proof / "worker-ship-evidence.md"
        line = f"## 2026-12-23T15:00:00Z · session fixture · gate\ngate: feature {self.HEAD} PASS light All stages ran\n"
        target.write_text(line)
        self.assertIn("All stages ran", _REAL_LOCAL_GATE(self.clone, self.HEAD, "feature"))
        self.gate.side_effect = _REAL_LOCAL_GATE
        target.write_text(line.replace("gate: feature", "gate: different"))
        self.refused("gate")
        target.write_text(line + "```\n")
        self.refused("fence")


import guarded_rollback
_REAL_HOLD_LABEL_REASON = getattr(guarded_rollback, "hold_label_reason", None)
_REAL_CURRENT_SESSION = getattr(prs, "current_session", None)
_REAL_SCAN = prs.scan
_REAL_LOCAL_GATE = getattr(prs, "local_gate", None)
_REAL_NATIVE_HOLD = getattr(prs, "native_hold", None)
_REAL_LIVE_GATE = getattr(prs, "live_gate", None)
if FAILS:
    print("\n".join("FAIL " + f for f in FAILS))
    sys.exit(1)
if __name__ == "__main__":
    unittest.main()
