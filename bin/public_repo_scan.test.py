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
import uuid
from types import SimpleNamespace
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
        self.home = Path(self.tmp.name).resolve()
        self.clone = self.home / "clone"
        self.clone.mkdir()
        (self.clone / ".git").mkdir()
        self.identity = self.home / ".agents" / "identity.local.json"
        self.identity.parent.mkdir()
        self.identity.write_text(json.dumps({"keptLikeConfig": [self.REPO]}))
        self.addCleanup(patch.stopall)
        patch.object(prs, "system_home", return_value=self.home, create=True).start()
        patch.object(prs, "AGENTS", self.identity.parent).start()  # exact prior version's fixture root for base-red replay
        subprocess.run(["git", "-C", str(self.clone), "init", "-q", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.clone), "remote", "add", "origin", "https://github.com/" + self.REPO + ".git"], check=True)
        self.sid = "11111111-1111-4111-8111-111111111111"
        self.other_sid = "22222222-2222-4222-8222-222222222222"
        patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": self.sid,
                               "CODEX_HOME": str(self.home / ".codex"), "HC_TERMINAL_ID": "",
                               "AGENT_SENDS_STORE": str(self.home / "agent-sends.jsonl")}).start()
        self.payload = self.native(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        self.context = patch.object(prs, "current_session", return_value=self.payload, create=True).start()
        import agent_sends
        patch.object(agent_sends, "_remotes", return_value=[]).start()  # Keep release provenance tests local.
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

    def native(self, sid, messages, root=None, source="cli"):
        root = root or self.clone
        path = self.home / ".codex/sessions/2001/01/01" / ("rollout-fixture-" + sid + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "session_meta", "payload": {"id": sid, "cwd": str(root), "source": source}}]
        for stamp, text, *role in messages:
            rows.append({"type": "response_item", "timestamp": stamp, "payload": {"type": "message",
                         "role": role[0] if role else "user", "content": [{"type": "input_text", "text": text}]}})
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return {"session_id": sid, "transcript_path": str(path)}

    def claude(self, sid, messages, human=True, root=None):
        import human_record
        root = root or self.clone
        project = "".join(c if c.isascii() and c.isalnum() else "-" for c in str(root))
        path = self.home / ".claude/projects" / project / (sid + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "user", "isSidechain": False, "sessionId": sid, "cwd": str(root),
                 "origin": {"kind": "human" if human else "agent"}, "promptSource": "typed", "turnOrigin": "human",
                 "uuid": str(uuid.uuid4()), "timestamp": stamp, "message": {"role": "user", "content": text}}
                for stamp, text in messages]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        patch.object(human_record.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.home))).start()
        return {"session_id": sid, "transcript_path": str(path)}

    def append_claude(self, payload, text, stamp, cwd, *, queued=False, sdk=False):
        path = Path(payload["transcript_path"])
        row = {"type": "user", "isSidechain": False, "sessionId": payload["session_id"], "cwd": str(cwd),
               "origin": {"kind": "human"}, "promptSource": "typed", "turnOrigin": "human",
               "uuid": str(uuid.uuid4()), "timestamp": stamp, "message": {"role": "user", "content": text}}
        if queued:
            row.pop("message")
            row.update(type="attachment", promptSource="queued", attachment={"type": "queued_command",
                       "origin": {"kind": "human"}, "humanTurn": True, "commandMode": "prompt",
                       "prompt": text, "timestamp": stamp})
        if sdk:
            row.update(origin={"kind": "sdk"}, promptSource="sdk", turnOrigin="sdk")
            if queued:
                row["attachment"]["origin"] = {"kind": "sdk"}
                row["attachment"]["humanTurn"] = False
        with path.open("a") as stream:
            stream.write(json.dumps(row) + "\n")

    def append_enqueue(self, payload, text, stamp):
        row = {"type": "queue-operation", "operation": "enqueue", "sessionId": payload["session_id"],
               "content": text, "timestamp": stamp}
        with Path(payload["transcript_path"]).open("a") as stream:
            stream.write(json.dumps(row) + "\n")

    def journal_hold(self, root=None, quote="don't merge before i tell you", target="", stamp="2001-01-01T00:00:01Z", kind=None):
        import decision_ledger
        root = root or self.clone
        with patch.dict(os.environ, {"DECISION_LEDGER_HOME": str(self.home / ".agents/state")}):
            row = {"t": "decision", "id": uuid.uuid4().hex[:8], "session": self.other_sid,
                "action": "hold", "target": target, "target_text": "" if target else quote,
                "exclude": [], "condition": "now", "quote": quote,
                "supersedes": [], "open_before": [], "head": "", "ts": stamp}
            if kind is not None:
                row["kind"] = kind
            decision_ledger.append(root, row)  # Same shape as _log_extracted, through the real signed writer.

    def real_hold(self):
        self.hold.side_effect = lambda *args: _REAL_NATIVE_HOLD(*args)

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

    def test_local_gate_reads_the_ledger_of_a_config_session(self):
        home = self.clone / "home"
        kept = home / ".agents/.intent-ledger"
        kept.mkdir(parents=True)
        line = f"## 2026-12-26T08:55:49Z · session fixture · gate\ngate: feature {self.HEAD} PASS light All stages ran\n"
        with patch.object(prs.Path, "home", return_value=home):
            with self.assertRaisesRegex(RuntimeError, "missing for this exact head"):
                _REAL_LOCAL_GATE(self.clone, self.HEAD, "feature")
            (kept / "config.md").write_text(line)
            self.assertIn("All stages ran", _REAL_LOCAL_GATE(self.clone, self.HEAD, "feature"))
            for other in (line.replace(self.HEAD, self.NEXT), line.replace("PASS", "BLOCKED"), line.replace("feature", "else")):
                (kept / "config.md").write_text(other)
                with self.assertRaisesRegex(RuntimeError, "gate"):
                    _REAL_LOCAL_GATE(self.clone, self.HEAD, "feature")

    def test_native_hold_uses_the_existing_policy_reader(self):
        import decision_ledger
        real = _REAL_NATIVE_HOLD
        with patch.object(decision_ledger, "policy_states", return_value={}), \
             patch.object(decision_ledger, "policy_native_control", return_value=(1, False, {"message": "hold #17", "ts": "2001-01-01T00:00:01Z"})) as control:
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
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": sid}), \
             patch.object(human_record, "transcript_for", return_value=str(path)) as lookup:
            self.assertEqual(_REAL_CURRENT_SESSION(self.clone), {"session_id": sid, "transcript_path": str(path)})
        lookup.assert_called_once_with(sid, "")

    def test_current_unnumbered_hold_refuses_before_merge(self):
        self.real_hold()
        self.native(self.sid, [("2001-01-01T00:00:01Z", "hold off merging this for now")])
        self.refused("hold off merging this for now")

    def test_recorded_unnumbered_hold_refuses_before_merge(self):
        # Real model-shaped empty target: 2b0d5917 ignores it because it has no kind and actually merges.
        self.real_hold()
        self.journal_hold()
        self.refused("don't merge before i tell you")
        self.assertFalse(self.scanner.called)
        code, text = self.go()
        self.assertNotEqual(code, 0)
        self.assertIn("2001-01-01", text)
        self.assertIn('type "merge #17"', text)
        self.assertIn("in this session, or in a session of this repository you already typed in", text)
        self.assertIn("a first message does not count", text)

    def test_sibling_worktree_signed_unnumbered_hold_refuses(self):
        self.real_hold()
        subprocess.run(["git", "-C", str(self.clone), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=/dev/null",
                        "commit", "-q", "--allow-empty", "-m", "fixture"], check=True, capture_output=True)
        sibling = self.home / "sibling"
        subprocess.run(["git", "-C", str(self.clone), "worktree", "add", "-q", "-b", "sibling", str(sibling)],
                       check=True, capture_output=True)
        self.journal_hold(sibling)
        self.refused("don't merge before i tell you")
        self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                     ("2001-01-01T00:00:02Z", "merge #17")], root=sibling)
        code, text = self.go()
        self.assertEqual(code, 0, text)

    def test_later_native_release_in_any_repo_session_clears_unnumbered_hold(self):
        self.real_hold()
        self.journal_hold()
        self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                     ("2001-01-01T00:00:02Z", "merge #17")])
        code, text = self.go()
        self.assertEqual(code, 0, text)

    def test_verified_claude_release_and_agent_origin_do_not_get_confused(self):
        self.real_hold()
        self.journal_hold()
        for human in (False, True):
            with self.subTest(human=human):
                self.claude(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                             ("2001-01-01T00:00:02Z", "merge #17")], human=human)
                if human:
                    code, text = self.go()
                    self.assertEqual(code, 0, text)
                else:
                    self.refused("don't merge before i tell you")
                self.calls.clear()

    def test_current_claude_hold_uses_the_same_cross_session_release(self):
        self.real_hold()
        self.context.return_value = self.claude(self.sid, [
            ("2001-01-01T00:00:00Z", "work on the feature"),
            ("2001-01-01T00:00:01Z", "don't merge before i tell you")])
        self.refused("don't merge before i tell you")
        self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                     ("2001-01-01T00:00:02Z", "merge #17")])
        code, text = self.go()
        self.assertEqual(code, 0, text)

    def test_current_session_uses_the_same_release_rule(self):
        self.real_hold()
        self.native(self.sid, [("2001-01-01T00:00:01Z", "don't merge before i tell you"),
                               ("2001-01-01T00:00:02Z", "merge #17")])
        code, text = self.go()
        self.assertEqual(code, 0, text)

    def test_running_session_holds_apply_outside_the_target_repo(self):
        self.real_hold()
        for host in ("codex", "claude"):
            with self.subTest(host=host):
                make = self.native if host == "codex" else self.claude
                self.context.return_value = make(self.sid, [
                    ("2001-01-01T00:00:00Z", "work on the feature"),
                    ("2001-01-01T00:00:01Z", "hold off merging this")], root=self.home)
                self.refused("hold off merging this")
                self.assertFalse(self.scanner.called)
                self.context.return_value = make(self.sid, [
                    ("2001-01-01T00:00:00Z", "work on the feature"),
                    ("2001-01-01T00:00:01Z", "hold off merging this"),
                    ("2001-01-01T00:00:02Z", "merge #17")], root=self.home)
                code, text = self.go()
                self.assertEqual(code, 0, text)
                self.calls.clear()
                self.scanner.reset_mock()

    def test_a_hold_in_a_running_headless_chat_still_holds(self):
        self.real_hold()
        payload = self.claude(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        self.context.return_value = payload
        row = {"type": "user", "entrypoint": "sdk-cli", "timestamp": "2001-01-01T00:00:01Z",
               "message": {"role": "user", "content": "hold off merging this"}}
        with open(payload["transcript_path"], "a") as stream:
            stream.write(json.dumps(row) + "\n")
        self.refused("hold off merging this")

    def test_running_claude_hold_after_folder_change_blocks_merge(self):
        self.real_hold()
        payload = self.claude(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        self.context.return_value = payload
        moved = self.home / "moved"
        moved.mkdir()
        self.append_claude(payload, "hold off merging this", "2001-01-01T00:00:01Z", moved)
        self.refused("hold off merging this")
        self.assertFalse(self.scanner.called)

    def test_running_claude_named_release_after_folder_change_counts(self):
        self.real_hold()
        self.journal_hold()
        payload = self.claude(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        self.context.return_value = payload
        moved = self.home / "moved"
        moved.mkdir()
        self.append_claude(payload, "merge #17", "2001-01-01T00:00:02Z", moved)
        code, text = self.go()
        self.assertEqual(code, 0, text)

    def test_queued_claude_hold_and_release_after_folder_change(self):
        self.real_hold()
        payload = self.claude(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        self.context.return_value = payload
        moved = self.home / "moved"
        moved.mkdir()
        self.append_claude(payload, "hold off merging this", "2001-01-01T00:00:01Z", moved, queued=True)
        self.refused("hold off merging this")
        self.append_claude(payload, "merge #17", "2001-01-01T00:00:02Z", moved, queued=True)
        code, text = self.go()
        self.assertEqual(code, 0, text)

    def test_sdk_claude_prompt_after_folder_change_never_releases(self):
        self.real_hold()
        self.journal_hold()
        moved = self.home / "moved"
        moved.mkdir()
        for queued in (False, True):
            with self.subTest(queued=queued):
                payload = self.claude(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
                self.context.return_value = payload
                self.append_claude(payload, "merge #17", "2001-01-01T00:00:02Z", moved, queued=queued, sdk=True)
                self.refused("don't merge before i tell you")
                self.calls.clear()

    def test_first_claude_human_message_after_sdk_prompt_never_releases(self):
        self.real_hold()
        self.journal_hold()
        payload = self.claude(self.sid, [])
        self.append_claude(payload, "work on the feature", "2001-01-01T00:00:00Z", self.clone, sdk=True)
        self.context.return_value = payload
        moved = self.home / "moved"
        moved.mkdir()
        self.append_claude(payload, "merge #17", "2001-01-01T00:00:02Z", moved)
        self.refused("don't merge before i tell you")

    def test_cached_native_pages_keep_the_launch_brief_filter(self):
        import human_record
        self.real_hold()
        self.journal_hold()
        payload = self.claude(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        self.context.return_value = payload
        self.append_claude(payload, "please merge #17 when ready", "2001-01-01T00:00:02Z", self.clone)
        with patch.dict(os.environ, {"HC_TERMINAL_ID": "fixture-terminal"}), \
                patch.object(human_record, "is_brief", return_value=True) as brief:
            self.refused("don't merge before i tell you")
            self.assertTrue(brief.called)
            self.assertTrue(all(call.args[1] == "fixture-terminal" for call in brief.call_args_list))
        with patch.object(human_record, "is_brief", return_value=False):
            code, text = self.go()
            self.assertEqual(code, 0, text)

    def test_after_scan_reuses_native_cursor_and_sees_queue_only_hold(self):
        import human_record
        self.real_hold()
        payload = self.claude(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        self.context.return_value = payload
        before_scan = Path(payload["transcript_path"]).stat().st_size
        moved = self.home / "moved"
        moved.mkdir()
        def scan(*_):
            # Claude does not publish a normal user/attachment frame until this command ends.
            self.append_enqueue(payload, "hold off merging this", "2001-01-01T00:00:01Z")
            return self.HEAD, []
        self.scanner.side_effect = scan
        with patch.object(human_record, "standing_page", wraps=human_record.standing_page) as pages:
            self.refused("hold off merging this")
        calls = [call for call in pages.call_args_list if call.kwargs.get("same_project") is False]
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(calls[0].kwargs["cursor"], {})
        self.assertEqual(calls[1].kwargs["cursor"]["offset"], before_scan)
        self.assertEqual(self.scanner.call_count, 1)
        rows = [json.loads(line) for line in Path(payload["transcript_path"]).read_text().splitlines()]
        self.assertEqual([row["type"] for row in rows], ["user", "queue-operation"])
        self.assertEqual(rows[-1]["operation"], "enqueue")

    def test_queue_only_named_merge_never_releases(self):
        self.real_hold()
        self.journal_hold()
        payload = self.claude(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        self.context.return_value = payload
        self.append_enqueue(payload, "merge #17", "2001-01-01T00:00:02Z")
        self.refused("don't merge before i tell you")

    def test_recorded_agent_codex_message_never_releases(self):
        import agent_sends, decision_ledger
        self.real_hold()
        self.journal_hold()
        payload = self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                             ("2001-01-01T00:00:02Z", "merge #17")])
        stamp = decision_ledger._instant("2001-01-01T00:00:02Z").timestamp()
        agent_sends.note([("t1", "merge #17")], now=stamp)
        self.assertTrue(agent_sends.store().is_file())
        with patch.object(agent_sends, "not_his", wraps=agent_sends.not_his) as provenance:
            self.refused("don't merge before i tell you")
        provenance.assert_called_once_with("merge #17", payload["transcript_path"], at=stamp)

    def test_recorded_agent_claude_message_never_releases(self):
        import agent_sends, decision_ledger
        self.real_hold()
        self.journal_hold()
        payload = self.claude(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                             ("2001-01-01T00:00:02Z", "merge #17")])
        stamp = decision_ledger._instant("2001-01-01T00:00:02Z").timestamp()
        agent_sends.note([("t1", "merge #17")], now=stamp)
        with patch.object(agent_sends, "not_his", wraps=agent_sends.not_his) as provenance:
            self.refused("don't merge before i tell you")
        provenance.assert_called_once_with("merge #17", payload["transcript_path"], at=stamp)

    def test_human_same_words_after_agent_send_window_still_release(self):
        import agent_sends, decision_ledger
        self.real_hold()
        self.journal_hold()
        self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                     ("2001-01-01T00:00:02Z", "merge #17")])
        stamp = decision_ledger._instant("2001-01-01T00:00:02Z").timestamp()
        agent_sends.note([("t1", "merge #17")], now=stamp-agent_sends.WINDOW_S-1)
        code, text = self.go()
        self.assertEqual(code, 0, text)

    def test_model_shaped_unnumbered_holds_without_kind_block_merge(self):
        import decision_ledger
        self.real_hold()
        journal = self.clone / decision_ledger.STORE
        for words in ("hold off merging this for now", "don't merge the theme pr until i looked at it", "dont ship it yet"):
            with self.subTest(words=words):
                if journal.exists():
                    journal.write_text("")  # Only this test's temporary journal.
                self.journal_hold(quote=words)
                self.assertNotIn("kind", json.loads(journal.read_text().splitlines()[0]))
                self.refused(words)
                self.calls.clear()

    def test_agent_started_codex_cannot_release_but_its_holds_count(self):
        self.real_hold()
        self.journal_hold(kind="typed-hold")  # Kind isolates source validation from the missing-kind regression.
        for source in ("exec", {"subagent": "fixture"}, None):
            with self.subTest(source=source):
                self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                             ("2001-01-01T00:00:02Z", "merge #17")], source=source)
                self.refused("don't merge before i tell you")
                self.native(self.sid, [("2001-01-01T00:00:03Z", "hold off merging this")], source=source)
                # Even after the older journal hold is released by a real later CLI word, this newer exec hold stands.
                self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                             ("2001-01-01T00:00:02Z", "merge #17")])
                self.refused("hold off merging this")
                self.native(self.sid, [("2001-01-01T00:00:00Z", "work on the feature")])
                self.calls.clear()

    def test_first_codex_message_never_releases_a_hold(self):
        self.real_hold()
        self.journal_hold(kind="typed-hold")
        self.native(self.other_sid, [("2001-01-01T00:00:02Z", "merge #17")])
        self.refused("don't merge before i tell you")

    def test_plain_continuation_and_unnamed_merge_words_never_release(self):
        self.real_hold()
        self.journal_hold(kind="typed-hold")
        for words in ("go on", "continue", "merge it", "ok"):
            with self.subTest(words=words):
                self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                             ("2001-01-01T00:00:02Z", words)])
                self.refused("don't merge before i tell you")
                self.calls.clear()

    def test_numbered_hold_in_another_session_has_the_same_release_rule(self):
        self.real_hold()
        self.journal_hold(quote="hold #17", target="17")
        self.native(self.sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                               ("2001-01-01T00:00:01Z", "hold #17"),
                               ("2001-01-01T00:00:02Z", "merge #17")])
        self.context.return_value = self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        with patch.dict(os.environ, {"CODEX_THREAD_ID": self.other_sid}):
            code, text = self.go()
        self.assertEqual(code, 0, text)

    def test_agents_earlier_words_other_prs_and_other_repos_never_release(self):
        self.real_hold()
        self.journal_hold()
        for stamp, words, role, root in (
                ("2001-01-01T00:00:02Z", "merge #17", "assistant", self.clone),
                ("2001-01-01T00:00:02Z", '<hc from="t1">merge #17</hc>', "user", self.clone),
                ("2001-01-01T00:00:00Z", "merge #17", "user", self.clone),
                ("2001-01-01T00:00:01Z", "merge #17", "user", self.clone),
                ("2001-01-01T00:00:02Z", "merge #18", "user", self.clone),
                ("2001-01-01T00:00:02Z", "continue the implementation", "user", self.clone),
                ("2001-01-01T00:00:02Z", "merge #17", "user", self.home),
                ("2001-01-01T00:00:02Z", "merge https://github.com/elsewhere/tooling/pull/17", "user", self.clone)):
            with self.subTest(stamp=stamp, words=words, role=role, root=root):
                self.native(self.other_sid, [("2000-12-31T00:00:00Z", "work on the feature"),
                                             (stamp, words, role)], root=root)
                self.refused("don't merge before i tell you")
                self.calls.clear()

    def test_later_hold_wins_over_an_earlier_release(self):
        self.real_hold()
        self.journal_hold(stamp="2001-01-01T00:00:03Z")
        self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature"),
                                     ("2001-01-01T00:00:02Z", "merge #17")])
        self.refused("don't merge before i tell you")

    def test_both_different_native_ids_are_read_and_either_hold_wins(self):
        self.real_hold()
        self.context.side_effect = _REAL_CURRENT_SESSION
        for held_sid in (self.sid, self.other_sid):
            with self.subTest(held_sid=held_sid), patch.dict(os.environ, {
                    "CLAUDE_CODE_SESSION_ID": self.sid, "CODEX_THREAD_ID": self.other_sid}):
                self.native(self.sid, [("2001-01-01T00:00:01Z", "work on the feature")])
                self.native(self.other_sid, [("2001-01-01T00:00:01Z", "work on the feature")])
                self.native(held_sid, [("2001-01-01T00:00:02Z", "don't merge before i tell you")])
                self.refused("don't merge before i tell you")
                self.calls.clear()

    def test_either_unknown_id_refuses_when_both_are_set(self):
        self.real_hold()
        self.context.side_effect = _REAL_CURRENT_SESSION
        for missing in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            env = {"CLAUDE_CODE_SESSION_ID": self.sid, "CODEX_THREAD_ID": self.sid}
            env[missing] = self.other_sid
            with self.subTest(missing=missing), patch.dict(os.environ, env):
                self.refused("transcript unknown")
                self.calls.clear()

    def test_wrong_session_id_prefix_cannot_hide_a_signed_hold(self):
        self.real_hold()
        self.journal_hold()
        self.native(self.other_sid, [("2001-01-01T00:00:00Z", "work on the feature")])
        self.context.side_effect = _REAL_CURRENT_SESSION
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": self.other_sid}):
            self.refused("don't merge before i tell you")

    def test_unreadable_active_transcript_cannot_supply_a_release(self):
        self.real_hold()
        Path(self.payload["transcript_path"]).write_text("{broken\n")
        self.refused("transcript unreadable")

    def test_journal_key_home_prefix_cannot_hide_a_recorded_hold(self):
        self.real_hold()
        self.journal_hold()
        supplied = str(self.home / "supplied-state")
        with patch.dict(os.environ, {"DECISION_LEDGER_HOME": supplied}):
            self.refused("don't merge before i tell you")
            self.assertEqual(os.environ["DECISION_LEDGER_HOME"], supplied)

    def test_signed_agent_release_row_cannot_release_a_hold(self):
        import decision_ledger
        self.real_hold()
        self.journal_hold()
        with patch.dict(os.environ, {"DECISION_LEDGER_HOME": str(self.home / ".agents/state")}):
            decision_ledger.append(self.clone, {"t": "decision", "id": "agent-release", "action": "merge",
                "kind": "explicit", "target": "17", "quote": "merge #17", "ts": "2001-01-01T00:00:02Z"})
        self.refused("don't merge before i tell you")

    def test_hold_labels_use_existing_reader_and_prevent_merge(self):
        import guarded_rollback
        for label in ("hold", "do-not-merge", "WIP"):
            with self.subTest(label=label):
                self.facts["labels"] = [{"name": label}]
                self.labels.side_effect = _REAL_HOLD_LABEL_REASON
                self.refused("hold label")
                self.calls.clear()

    def test_unknown_reviewers_cannot_approve_or_dismiss_requested_changes(self):
        for unknown in ("APPROVED", "DISMISSED", "COMMENTED", "PENDING"):
            with self.subTest(unknown=unknown):
                self.reviews = [[{"id": 1, "user": {"login": "reviewer"}, "state": "CHANGES_REQUESTED"},
                                 {"id": 2, "user": None, "state": unknown}]]
                self.refused("changes requested")
                self.calls.clear()
        self.reviews = [[{"id": 1, "user": None, "state": "CHANGES_REQUESTED"}]]
        self.refused("unknown reviewer")
        self.reviews = [[{"id": 1, "user": None, "state": "APPROVED"}]]
        self.assertEqual(self.go()[0], 0)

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
