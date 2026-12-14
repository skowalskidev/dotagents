#!/usr/bin/env python3
"""Guarded rollback fixtures and the real exact-inverse proof. No service or production writes."""
import copy
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import guarded_rollback as gr

spec = importlib.util.spec_from_file_location("rollback_guard", ROOT / "hooks/git-commit-guard.py")
guard = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = guard
spec.loader.exec_module(guard)

A, B, C = "a" * 40, "b" * 40, "c" * 40
HARD = dict(metric_kind="hard_errors", new_errors=40, new_requests=200, control_errors=0,
            control_requests=200, baseline_errors=0, baseline_requests=200,
            min_errors=5, min_rate_excess=.05, test_traffic_excluded=True,
            telemetry_complete=True, provider_outage=False, other_deploy=False)


def receipt(row=None):
    return dict(t="data-broker-result", at=dt.datetime.now(dt.timezone.utc).isoformat(),
                session_id="watch-session", template=dict(thresholds=dict(min_errors=5,
                min_rate_excess=.05, expected_new_fraction=.5, srm_alpha=.01)),
                scope=dict(repo="acme/app", original_pr="10", original_merge_sha=A,
                           session_id="owner-session", switch=None), result=[dict(row or HARD)])


class Assessment(unittest.TestCase):
    def test_confirmed_hard_reverts(self):
        self.assertEqual(gr.action(receipt()), "revert")

    def test_soft_signal_does_nothing(self):
        self.assertEqual(gr.action(receipt(dict(metric_kind="conversion", confirmed=True))), "none")

    def test_equal_control_drop_does_nothing(self):
        row = dict(HARD, control_errors=40)
        self.assertEqual(gr.action(receipt(row)), "none")

    def test_noise_and_missing_evidence_do_nothing(self):
        for change in (dict(new_errors=1), dict(provider_outage=True), dict(other_deploy=True),
                       dict(test_traffic_excluded=False), dict(telemetry_complete=False),
                       dict(new_requests=0), dict(new_requests=True), dict(new_errors=float("nan"))):
            with self.subTest(change=change):
                self.assertEqual(gr.action(receipt(dict(HARD, **change))), "none")

    def test_thresholds_must_match_home_template(self):
        data = receipt()
        data["template"]["thresholds"]["min_errors"] = 100
        self.assertEqual(gr.action(data), "none")

    def test_srm_is_computed(self):
        row = dict(HARD, metric_kind="srm", new_assignments=900, control_assignments=100,
                   expected_new_fraction=.5, srm_alpha=.01)
        self.assertEqual(gr.assess(receipt(row)), "srm")
        row["new_assignments"] = 510
        row["control_assignments"] = 490
        self.assertEqual(gr.assess(receipt(row)), "none")

    def test_switch_off_precedes_revert(self):
        data = receipt()
        data["scope"]["switch"] = dict(adapter="supabase-flag")
        self.assertEqual(gr.action(data), "switch-off")
        data["result"][0].update(switch_state="zero", still_broken=True)
        self.assertEqual(gr.action(data), "revert")
        del data["scope"]["switch"]
        self.assertEqual(gr.action(data), "none")

    def test_dispatch_never_uses_orchestrator_turn(self):
        with patch.object(gr, "verified", return_value=True), patch.object(gr, "github", return_value=Mock()), \
             patch.object(gr, "owned_merge", return_value=True), patch.object(gr, "repository_matches", return_value=True), \
             patch.object(gr.dl, "_guard", return_value=Mock(guarded_rollback_hold=Mock(return_value=""))), \
             patch.object(gr, "queue_revert", return_value="revert queued") as queue:
            self.assertEqual(gr.dispatch_result(receipt(), "/fixture"), "revert queued")
            queue.assert_called_once()
            queue.reset_mock()
            self.assertIn("no action", gr.dispatch_result(receipt(dict(HARD, control_errors=40)), "/fixture"))
            self.assertIn("no action", gr.dispatch_result(receipt(dict(metric_kind="soft", confirmed=True)), "/fixture"))
            queue.assert_not_called()


class NativeOwnership(unittest.TestCase):
    def test_native_tool_result_required(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "native.jsonl"
            command = "gh pr merge 10 -R acme/app --match-head-commit " + B
            rows = [dict(type="assistant", message=dict(content=[dict(type="text", text=command)])),
                    dict(type="assistant", message=dict(content=[dict(type="tool_use", id="ok", name="Bash", input=dict(command=command))])),
                    dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="ok", is_error=False, content="queued")])),
                    dict(type="assistant", message=dict(content=[dict(type="tool_use", id="bad", name="Bash", input=dict(command=command))])),
                    dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="bad", is_error=True, content="failed")]))]
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
            self.assertEqual(gr.native_merges(str(path)), {"ok": dict(pr="10", repo="acme/app", head=B)})
            self.assertFalse(gr.native_path(str(path), "fake-session"))

    def test_agent_marker_is_not_merge_provenance(self):
        for text in ("echo gh pr merge 10", "gh pr merge 10 -R acme/app --admin --match-head-commit " + B,
                     "gh pr merge 10 -R acme/app --match-head-commit $HEAD"):
            self.assertIsNone(gr.merge_command(text))

    def test_github_dispatch_must_pin_deployed_sha(self):
        command = "gh workflow run deploy.yml -R acme/app --ref " + A
        self.assertEqual(gr.deployment_command(command), dict(workflow="deploy.yml", repo="acme/app", head=A))
        self.assertIsNone(gr.deployment_command(command.replace(A, "main")))

    def test_merge_must_actually_have_merged(self):
        data = receipt()
        record = dict(t="guarded-native-merge", session_id="owner-session", repo="acme/app", pr="10", head=B,
                      native_id="ok", transcript="/native")
        original = dict(merged=True, merge_commit_sha=A, base=dict(repo=dict(full_name="acme/app")), head=dict(sha=B))
        with patch.object(gr, "signed_rows", return_value=[record]), patch.object(gr, "native_path", return_value=True), \
             patch.object(gr, "native_merges", return_value={"ok": dict(pr="10", repo="acme/app", head=B)}):
            self.assertTrue(gr.owned_merge(data, "/fixture", lambda args: original))
            original["merged"] = False
            self.assertFalse(gr.owned_merge(data, "/fixture", lambda args: original))
            original["merged"] = True
            data["scope"]["session_id"] = "unrelated"
            self.assertFalse(gr.owned_merge(data, "/fixture", lambda args: original))


class ActualMergeGuard(unittest.TestCase):
    def setUp(self):
        self.data = receipt()
        self.command = "gh pr merge 11 -R github.com/acme/app --squash --match-head-commit " + C
        self.payload = dict(cwd="/fixture", session_id="watch-session", tool_input=dict(command=self.command))
        self.pr = dict(headRefName="guarded-revert/10-" + A[:12], headRefOid=C, baseRefName="main",
                       author=dict(login="session-account"), isCrossRepository=False)
        self.raw = dict(base=dict(sha=B), labels=[])
        self.native = dict(session_id="owner-session", transcript="/native", pr="10", repo="acme/app")
        self.patches = [patch.object(gr, "verified", return_value=True),
            patch.object(gr, "owned_merge", return_value=True), patch.object(gr, "exact_inverse", return_value=True),
            patch.object(gr, "signed_rows", return_value=[self.native]),
            patch.object(guard, "monitoring_pr", return_value=self.pr),
            patch.object(guard, "monitoring_not_ready", return_value=""),
            patch.object(guard, "monitoring_default_branch", return_value="main"),
            patch.object(guard, "monitoring_merge_method", return_value=""),
            patch.object(guard, "policy_checkout", return_value=Path("/fixture")),
            patch.object(guard, "policy_native_control", return_value=None),
            patch.object(gr.dl, "policy_states", return_value={}),
            patch.object(guard, "_own_login", return_value="session-account"),
            patch.object(guard, "_gh_json", side_effect=lambda *args: self.raw),
            patch.object(guard, "_session_gates", return_value=(True, [(self.pr["headRefName"], C, "PASS", "hotfix", "All stages ran", "2026-12-15T01:00:00Z")])),
            patch.object(guard, "_head_committed_at", return_value="2026-12-15T00:00:00Z")]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def call(self):
        return guard.guarded_rollback_merge(self.payload, self.command, self.command.split(),
                                             "/fixture", "acme/app", "11", receipt=self.data)

    def test_confirmed_break_allows_queue_without_merge_word(self):
        self.assertEqual(self.call(), (True, ""))

    def test_confirmed_break_reaches_pinned_queue_call(self):
        calls = []
        def github(args):
            calls.append(args)
            if args[:2] == ["pr", "list"]:
                return [dict(number=11, state="OPEN", headRefOid=C)]
            return "queued"
        with patch.object(gr.dl, "_guard", return_value=guard):
            output = gr.queue_revert(self.data, "/fixture", github)
        self.assertIn("queued", output)
        self.assertEqual(calls[-1], ["pr", "merge", "11", "-R", "github.com/acme/app", "--squash", "--match-head-commit", C])

    def test_no_gate_never_queues(self):
        guard._session_gates.return_value = (True, [])
        module = Mock(spec_for=Mock(return_value=(None, "")))
        with patch.object(guard, "_monitoring_module", return_value=module), \
             patch.object(guard, "_remote_gate", return_value=(False, "no gate")):
            self.assertFalse(self.call()[0])

    def test_soft_signal_does_not_queue(self):
        self.data["result"] = [dict(metric_kind="soft", confirmed=True)]
        self.assertFalse(self.call()[0])

    def test_equal_control_does_not_queue(self):
        self.data["result"][0]["control_errors"] = 40
        self.assertFalse(self.call()[0])

    def test_tamper_holds_stale_heads_and_extra_changes_refuse(self):
        for target, value in ((gr.verified, False), (gr.owned_merge, False), (gr.exact_inverse, False)):
            target.return_value = value
            self.assertFalse(self.call()[0])
            target.return_value = True
        guard.policy_native_control.return_value = (dt.datetime.now(), False, {})
        self.assertFalse(self.call()[0])
        guard.policy_native_control.return_value = None
        self.raw["labels"] = [dict(name="do-not-merge")]
        self.assertFalse(self.call()[0])
        self.raw["labels"] = []
        self.pr["headRefOid"] = B
        self.assertFalse(self.call()[0])


class InverseProof(unittest.TestCase):
    def test_preserves_newer_unrelated_work_rejects_extra_change(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            def git(*args):
                out = subprocess.run(["git", "-C", folder, *args], check=True, capture_output=True, text=True)
                return out.stdout.strip()
            git("init", "-b", "main")
            message = root / "message.txt"
            message.write_text("test: fixture\n")
            def commit():
                git("add", "--", "feature.txt", "unrelated.txt")
                git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-F", str(message))
                return git("rev-parse", "HEAD")
            (root / "feature.txt").write_text("old\n")
            (root / "unrelated.txt").write_text("keep\n")
            commit()
            (root / "feature.txt").write_text("new\n")
            original = commit()
            (root / "unrelated.txt").write_text("newer work\n")
            base = commit()
            (root / "feature.txt").write_text("old\n")
            reverted = commit()
            self.assertTrue(gr.exact_inverse(root, original, base, reverted))
            (root / "unrelated.txt").write_text("unwanted edit\n")
            extra = commit()
            self.assertFalse(gr.exact_inverse(root, original, base, extra))


if __name__ == "__main__":
    unittest.main()
