#!/usr/bin/env python3
"""Guarded rollback fixtures and the real exact-inverse proof. No service or production writes."""
import copy
import datetime as dt
import importlib.util
import io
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
import data_broker
import human_record

TEST_STATE = tempfile.TemporaryDirectory(prefix="guarded-state-")
os.environ["DECISION_LEDGER_HOME"] = TEST_STATE.name
gr.ACTIONS = Path(TEST_STATE.name) / "actions.jsonl"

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
    now = dt.datetime.now(dt.timezone.utc)
    evidence = dict(HARD if row is None else row)
    evidence.setdefault("window_start", (now - dt.timedelta(minutes=20)).isoformat())
    evidence.setdefault("window_end", (now - dt.timedelta(seconds=5)).isoformat())
    return dict(t="data-broker-result", at=dt.datetime.now(dt.timezone.utc).isoformat(),
                session_id="watch-session", template_id="assessment", template=dict(id="assessment", thresholds=dict(min_errors=5,
                min_rate_excess=.05, expected_new_fraction=.5, srm_alpha=.001, srm_min_samples=200)),
                scope=dict(repo="acme/app", original_pr="10", original_merge_sha=A,
                           session_id="owner-session", switch=None,
                           exposed_at=(now - dt.timedelta(minutes=30)).isoformat()), result=[evidence])


class Assessment(unittest.TestCase):
    def test_manual_operator_hold_prevents_any_automatic_mutation(self):
        data=receipt()
        data["scope"]["mitigation_mode"]="manual"
        self.assertEqual(gr.action(data),"none")
        with patch.object(gr,"verified",return_value=True),patch.object(gr,"github") as github, \
             patch.object(gr,"zero_switch") as zero,patch.object(gr,"queue_revert") as revert:
            self.assertIn("manual operator hold",gr.dispatch_checked(data,"/fixture"))
            github.assert_not_called()
            zero.assert_not_called()
            revert.assert_not_called()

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
                   expected_new_fraction=.5, srm_alpha=.001)
        self.assertEqual(gr.assess(receipt(row)), "srm")
        row["new_assignments"] = 510
        row["control_assignments"] = 490
        self.assertEqual(gr.assess(receipt(row)), "none")
        row.update(new_assignments=99,control_assignments=1)
        self.assertEqual(gr.assess(receipt(row)), "none")

    def test_switch_off_precedes_revert(self):
        data = receipt()
        data["scope"]["switch"] = dict(adapter="supabase-flag")
        self.assertEqual(gr.action(data), "switch-off")
        data["result"][0].update(switch_state="zero", still_broken=True)
        with patch.object(gr, "zero_time", return_value=gr.instant(data["result"][0]["window_start"]) - dt.timedelta(seconds=1)):
            self.assertEqual(gr.action(data), "revert")
        del data["scope"]["switch"]
        self.assertEqual(gr.action(data), "none")

    def test_dispatch_never_uses_orchestrator_turn(self):
        with patch.object(gr, "verified", return_value=True), patch.object(gr, "github", return_value=Mock()), \
             patch.object(gr, "owned_merge", return_value=True), patch.object(gr, "repository_matches", return_value=True), \
             patch.object(gr.dl, "_guard", return_value=Mock(guarded_rollback_hold=Mock(return_value=""))), \
             patch.object(gr, "queue_revert", return_value="revert queued") as queue:
            self.assertEqual(gr.dispatch_checked(receipt(), "/fixture"), "revert queued")
            queue.assert_called_once()
            queue.reset_mock()
            self.assertIn("no action", gr.dispatch_checked(receipt(dict(HARD, control_errors=40)), "/fixture"))
            self.assertIn("no action", gr.dispatch_checked(receipt(dict(metric_kind="soft", confirmed=True)), "/fixture"))
            queue.assert_not_called()

    def test_confounded_zero_row_and_empty_switch_do_not_skip_switch_off(self):
        data = receipt()
        data["scope"]["switch"] = dict(adapter="supabase-flag")
        data["result"].append(dict(data["result"][0], provider_outage=True, switch_state="zero", still_broken=True))
        with patch.object(gr, "zero_time", return_value=dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)):
            self.assertEqual(gr.action(data), "switch-off")
        data["scope"]["switch"] = {}
        self.assertEqual(gr.action(data), "none")

    def test_cumulative_pre_zero_data_cannot_revert(self):
        data = receipt()
        data["scope"]["switch"] = dict(adapter="supabase-flag")
        data["result"][0]["switch_state"] = "zero"
        with patch.object(gr, "zero_time", return_value=dt.datetime.now(dt.timezone.utc)):
            self.assertEqual(gr.action(data), "switch-off")

    def test_old_measurement_in_fresh_receipt_is_not_fresh(self):
        data = receipt()
        now = dt.datetime.now(dt.timezone.utc)
        data["scope"]["exposed_at"] = (now - dt.timedelta(hours=4)).isoformat()
        data["result"][0].update(window_start=(now-dt.timedelta(hours=3)).isoformat(), window_end=(now-dt.timedelta(hours=2)).isoformat())
        with patch.object(data_broker, "verify_result_receipt", return_value=True, create=True), patch.object(gr, "newest", return_value=True):
            self.assertFalse(gr.verified(data, now))

    def test_batch_details_do_not_supersede_but_new_assessment_does(self):
        hard = receipt()
        hard["sig"] = "hard"
        switch = copy.deepcopy(hard)
        switch.update(template_id="switch-state", sig="switch", at=(gr.instant(hard["at"])+dt.timedelta(seconds=1)).isoformat(), result=[dict(percent=0)])
        logs = copy.deepcopy(switch)
        logs.update(template_id="logs-offset-1", sig="logs", at=(gr.instant(hard["at"])+dt.timedelta(seconds=2)).isoformat())
        with patch.object(gr, "signed_rows", return_value=[hard, switch, logs]), patch.object(data_broker, "verify_result_receipt", return_value=True, create=True):
            self.assertTrue(gr.newest(hard))
            healthy = copy.deepcopy(hard)
            healthy.update(sig="healthy", at=(gr.instant(hard["at"])+dt.timedelta(seconds=3)).isoformat())
            healthy["result"][0]["new_errors"] = 0
            gr.signed_rows.return_value.append(healthy)
            self.assertFalse(gr.newest(hard))

    def test_refetching_old_harm_cannot_revive_after_newer_healthy_window(self):
        hard = receipt()
        hard["sig"] = "hard"
        hard["result"][0]["window_end"] = (gr.instant(hard["at"])-dt.timedelta(minutes=5)).isoformat()
        healthy = copy.deepcopy(hard)
        healthy.update(sig="healthy",at=(gr.instant(hard["at"])+dt.timedelta(seconds=1)).isoformat())
        healthy["result"][0].update(new_errors=0,window_end=hard["at"])
        refetch = copy.deepcopy(hard)
        refetch.update(sig="refetched-old",at=(gr.instant(hard["at"])+dt.timedelta(seconds=2)).isoformat())
        with patch.object(gr,"signed_rows",return_value=[hard,healthy,refetch]), patch.object(data_broker,"verify_result_receipt",return_value=True,create=True):
            self.assertFalse(gr.newest(refetch))
            self.assertTrue(gr.newest(healthy))

    def test_boolean_switch_key_is_canonical(self):
        self.assertEqual(gr.canonical_scalar(True), gr.canonical_scalar("true"))
        self.assertEqual(gr.canonical_scalar(False), "false")

    def test_existing_zero_epoch_does_not_trigger_another_patch(self):
        data = receipt()
        data["scope"]["switch"] = dict(adapter="supabase-flag")
        with patch.object(gr,"verified",return_value=True), patch.object(gr,"repository_matches",return_value=True), \
             patch.object(gr,"github",return_value=Mock()), patch.object(gr,"owned_merge",return_value=True), \
             patch.object(gr.dl,"_guard",return_value=Mock(guarded_rollback_hold=Mock(return_value=""))), \
             patch.object(gr,"zero_time",return_value=dt.datetime.now(dt.timezone.utc)), patch.object(gr,"zero_switch") as write:
            self.assertIn("await a fresh recovery window",gr.dispatch_checked(data,"/fixture"))
            write.assert_not_called()

    def test_malformed_new_assessment_vetoes_old_harm(self):
        hard=receipt()
        hard["sig"]="old"
        malformed=copy.deepcopy(hard)
        malformed.update(sig="bad",at=(gr.instant(hard["at"])+dt.timedelta(seconds=1)).isoformat(),result=[dict(incomplete=True)])
        with patch.object(gr,"signed_rows",return_value=[hard,malformed]), patch.object(data_broker,"verify_result_receipt",return_value=True,create=True):
            self.assertFalse(gr.newest(hard))

    def test_harm_without_its_own_source_window_is_not_fresh(self):
        data=receipt()
        healthy=copy.deepcopy(data["result"][0])
        healthy["new_errors"]=0
        data["result"][0].pop("window_start")
        data["result"].append(healthy)
        with patch.object(data_broker,"verify_result_receipt",return_value=True,create=True), patch.object(gr,"newest",return_value=True):
            self.assertFalse(gr.verified(data))

    def test_fresh_healthy_row_cannot_refresh_old_harm_in_same_receipt(self):
        data=receipt()
        now=gr.instant(data["at"])
        healthy=dict(data["result"][0],new_errors=0)
        data["scope"]["exposed_at"]=(now-dt.timedelta(hours=4)).isoformat()
        data["result"][0].update(window_start=(now-dt.timedelta(hours=3)).isoformat(),window_end=(now-dt.timedelta(hours=2)).isoformat())
        data["result"].append(healthy)
        with patch.object(data_broker,"verify_result_receipt",return_value=True,create=True),patch.object(gr,"newest",return_value=True):
            self.assertFalse(gr.verified(data))

    def test_worker_receives_attempted_action_outcome_directly(self):
        data = receipt()
        data.update(terminal="worker/t2", terminal_birth=42, task="watch", sig="home-proof")
        import worker_liveness
        with patch.object(data_broker, "verify_result_receipt", return_value=True, create=True), \
             patch.object(gr, "dispatch_checked", return_value="revert queued"), \
             patch.object(gr, "signed_rows", return_value=[]), patch.object(gr, "append_receipt") as record, \
             patch.object(worker_liveness, "hc_json", return_value=dict(created_ms=42)), \
             patch.object(data_broker, "reply") as send:
            self.assertEqual(gr.dispatch_result(data, "/fixture"), "revert queued")
            record.assert_called_once()
            send.assert_called_once_with("watch", "worker/t2", "revert queued")


class ActualNestedCheckpoint(unittest.TestCase):
    def checkpoint(self):
        data = receipt()
        start, end = data["result"][0]["window_start"], data["result"][0]["window_end"]
        counts = dict(start=450, paywall=450, control=100)
        data["template"]["thresholds"] = dict(allocation=dict(start=.25, paywall=.25, control=.5), srm_min_samples=200, srm_alpha=.001)
        data["result"] = [dict(checkpoint=dict(window=dict(t0=start,t1=end),
            switch=dict(percent=50,updated_at=data["scope"]["exposed_at"]), traffic_test_reasons_execute=True,
            other_config_changes=[], arms=[dict(day=0,platform="web",flow="chat",arm=k,dealt=v) for k,v in counts.items()],
            srm=dict(n=1000,duplicate_platform_rows=0,fails=True,p=0,**counts)))]
        return data

    def test_actual_nested_srm_shape_is_supported(self):
        self.assertEqual(gr.assess(self.checkpoint()), "srm")

    def test_nested_srm_missing_confounder_checks_never_mutates(self):
        data=self.checkpoint()
        data["scope"]["switch"]=dict(adapter="supabase-flag")
        self.assertEqual(gr.action(data),"none")
        with patch.object(gr,"verified",return_value=True),patch.object(gr,"repository_matches",return_value=True), \
             patch.object(gr,"github") as github,patch.object(gr,"zero_switch") as zero,patch.object(gr,"queue_revert") as revert:
            self.assertIn("no action",gr.dispatch_checked(data,"/fixture"))
            github.assert_not_called()
            zero.assert_not_called()
            revert.assert_not_called()

    def test_source_complete_nested_srm_clamps_switch_first(self):
        data=self.checkpoint()
        data["scope"]["switch"]=dict(adapter="supabase-flag")
        data["result"][0]["checkpoint"].update(telemetry_complete=True,provider_outage=False,other_deploy=False)
        self.assertEqual(gr.action(data),"switch-off")
        data["result"][0]["checkpoint"]["provider_outage"]=True
        self.assertEqual(gr.action(data),"none")

    def test_recomputes_counts_and_requires_source_guards(self):
        for field, value in (("traffic_test_reasons_execute",False), ("other_config_changes",[dict(table="other",utc="now")])):
            data = self.checkpoint()
            data["result"][0]["checkpoint"][field] = value
            self.assertEqual(gr.assess(data), "none")
        data = self.checkpoint()
        data["result"][0]["checkpoint"]["srm"]["duplicate_platform_rows"] = 1
        self.assertEqual(gr.assess(data), "none")
        data = self.checkpoint()
        data["result"][0]["checkpoint"]["switch"]["percent"] = 0
        self.assertEqual(gr.assess(data), "none")
        data = self.checkpoint()
        cp = data["result"][0]["checkpoint"]
        cp["srm"].update(start=250,paywall=250,control=500)
        for arm in cp["arms"]:
            arm["dealt"] = cp["srm"][arm["arm"]]
        self.assertEqual(gr.assess(data), "none")  # The supplied fails/p fields are ignored.


class NativeOwnership(unittest.TestCase):
    def test_deploy_requires_exact_native_dispatch_and_successful_production_deployment(self):
        data=receipt()
        data["scope"]["production_deployment"]=dict(workflow="deploy.yml",environment="production")
        record=dict(t="guarded-native-deploy",session_id="owner-session",repo="acme/app",workflow="deploy.yml",native_id="run",transcript="/native")
        original=dict(merged=True,merge_commit_sha=A,base=dict(repo=dict(full_name="acme/app")),head=dict(sha=B))
        run=dict(head_sha=A,status="completed",conclusion="success",event="workflow_dispatch",path=".github/workflows/deploy.yml")
        status=dict(state="success",log_url="https://github.com/acme/app/actions/runs/123")
        def gh(args):
            endpoint=args[1]
            if endpoint.endswith("/pulls/10"): return original
            if endpoint.endswith("/actions/runs/123"): return run
            if "/deployments?" in endpoint: return [dict(id=7,sha=A,environment="production")]
            if endpoint.endswith("/deployments/7/statuses?per_page=100"):
                return [status]
            raise AssertionError(endpoint)
        native=dict(workflow="deploy.yml",repo="acme/app",ref="main",transition="123")
        with patch.object(gr,"signed_rows",side_effect=lambda path: [record] if path==gr.MERGES else []), \
             patch.object(gr,"native_path",return_value=True),patch.object(gr,"native_merges",return_value={"run":native}):
            self.assertTrue(gr.owned_merge(data,"/fixture",gh))
            for url in ("https://example.invalid/acme/app/actions/runs/123", "https://github.com/other/repo/actions/runs/123"):
                status["log_url"]=url
                self.assertFalse(gr.owned_merge(data,"/fixture",gh))
            status["log_url"]="https://github.com/acme/app/actions/runs/123"
            run["event"]="push"
            self.assertFalse(gr.owned_merge(data,"/fixture",gh))
            run["event"]="workflow_dispatch"
            run["path"]=".github/workflows/lint.yml"
            self.assertFalse(gr.owned_merge(data,"/fixture",gh))
            run["path"]=".github/workflows/deploy.yml"
            native["transition"]=None
            self.assertFalse(gr.owned_merge(data,"/fixture",gh))

    def test_successful_already_merged_noop_is_not_owned(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "native.jsonl"
            command = "gh pr merge 10 -R acme/app --match-head-commit " + B
            rows = [dict(message=dict(content=[dict(type="tool_use",id="noop",name="Bash",input=dict(command=command))])),
                    dict(message=dict(content=[dict(type="tool_result",tool_use_id="noop",is_error=False,
                        content="Pull request acme/app#10 was already merged")]))]
            path.write_text("".join(json.dumps(r)+"\n" for r in rows))
            self.assertEqual(gr.native_merges(str(path)), {})
    def test_native_tool_result_required(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "native.jsonl"
            command = "gh pr merge 10 -R acme/app --match-head-commit " + B
            rows = [dict(type="assistant", message=dict(content=[dict(type="text", text=command)])),
                    dict(type="assistant", message=dict(content=[dict(type="tool_use", id="ok", name="Bash", input=dict(command=command))])),
                    dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="ok", is_error=False,
                        content="Pull request acme/app#10 will be added to the merge queue for main when ready")])),
                    dict(type="assistant", message=dict(content=[dict(type="tool_use", id="bad", name="Bash", input=dict(command=command))])),
                    dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="bad", is_error=True, content="failed")]))]
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
            done = gr.native_merges(str(path))
            self.assertEqual(set(done), {"ok"})
            self.assertEqual(done["ok"]["transition"], "queued")
            self.assertFalse(gr.native_path(str(path), "fake-session"))

    def test_agent_marker_is_not_merge_provenance(self):
        for text in ("echo gh pr merge 10", "gh pr merge 10 -R acme/app --admin --match-head-commit " + B,
                     "gh pr merge 10 -R acme/app --match-head-commit $HEAD"):
            self.assertIsNone(gr.merge_command(text))

    def test_github_dispatch_must_pin_deployed_sha(self):
        command = "gh workflow run deploy.yml -R acme/app --ref " + A
        self.assertEqual(gr.deployment_command(command), dict(workflow="deploy.yml", repo="acme/app", ref=A))
        self.assertEqual(gr.deployment_command(command.replace(A, "main"))["ref"], "main")
        self.assertEqual(gr.transition_output(dict(workflow="deploy.yml", repo="acme/app"),
            "https://github.com/acme/app/actions/runs/123"), "123")

    def test_merge_must_actually_have_merged(self):
        data = receipt()
        record = dict(t="guarded-native-merge", session_id="owner-session", repo="acme/app", pr="10", head=B,
                      native_id="ok", transcript="/native")
        original = dict(merged=True, merge_commit_sha=A, base=dict(repo=dict(full_name="acme/app")), head=dict(sha=B))
        with patch.object(gr, "signed_rows", return_value=[record]), patch.object(gr, "native_path", return_value=True), \
             patch.object(gr, "native_merges", return_value={"ok": dict(pr="10", repo="acme/app", head=B, transition="merged")}):
            self.assertTrue(gr.owned_merge(data, "/fixture", lambda args: original))
            original["merged"] = False
            self.assertFalse(gr.owned_merge(data, "/fixture", lambda args: original))
            original["merged"] = True
            data["scope"]["session_id"] = "unrelated"
            self.assertFalse(gr.owned_merge(data, "/fixture", lambda args: original))


class CompanionSources(unittest.TestCase):
    def setUp(self):
        self.primary=receipt()
        self.role="rollout-deploy-history"
        self.adapter="github-deploy-history"
        self.rows=[]
        self.addCleanup(patch.stopall)
        patch.object(gr,"signed_rows",side_effect=lambda path: self.rows).start()

    def sign(self,row):
        row["result_sha256"]=data_broker.digest(row["result"])
        row["template_sha256"]=data_broker.digest(row["template"])
        row["sig"]=gr.dl._sig(row)
        return row

    def source(self,role=None,adapter=None,**changes):
        row=copy.deepcopy(self.primary)
        role,adapter=role or self.role,adapter or self.adapter
        row["template"]=dict(id=role,role=role,adapter=adapter,providers=[
            dict(host="status.supabase.com",components=["fixture-region"]),
            dict(host="www.cloudflarestatus.com",components=["fixture-workers"])])
        row["template_id"]=role
        row["result"]=[dict(window_start=self.primary["result"][0]["window_start"],window_end=self.primary["result"][0]["window_end"],
            read_complete=True,source_gap_count=0,other_deploy_count=0,other_code_change_count=0,
            provider_incident_count=0,provider_maintenance_count=0,providers_checked=2,providers_expected=2,**changes)]
        return self.sign(row)

    def test_complete_same_rollout_window_and_source_role_join(self):
        self.rows=[self.source()]
        self.assertTrue(gr.deploy_history_clear(self.primary))
        self.rows=[self.source("rollout-provider-history","provider-status-history")]
        self.assertTrue(gr.provider_history_clear(self.primary))

    def test_missing_signature_role_adapter_or_window_refuses(self):
        original=self.source()
        self.assertIsNone(gr.companion(self.primary,self.role,self.adapter))
        for change in ("signature","role","adapter","window"):
            row=copy.deepcopy(original)
            if change=="signature": row["sig"]="forged"
            elif change=="role": row["template"]["role"]="arbitrary-worker-status"
            elif change=="adapter": row["template"]["adapter"]="supabase-sql"
            else: row["result"][0]["window_start"]=(gr.instant(row["result"][0]["window_start"])-dt.timedelta(minutes=1)).isoformat()
            if change!="signature": self.sign(row)
            self.rows=[row]
            self.assertIsNone(gr.companion(self.primary,self.role,self.adapter),change)

    def test_different_immutable_rollout_never_joins(self):
        for key,value in (("repo","other/repo"),("original_pr","999"),("original_merge_sha",B),("session_id","other-session"),
                          ("exposed_at","2026-01-01T00:00:00Z"),("switch",dict(adapter="other"))):
            row=self.source()
            row["scope"][key]=value
            self.rows=[self.sign(row)]
            self.assertFalse(gr.deploy_history_clear(self.primary),key)

    def test_latest_failed_or_incomplete_read_vetoes_older_clear(self):
        good=self.source()
        for key,value in (("read_complete",False),("source_gap_count",1),("other_deploy_count",1),("other_code_change_count",1)):
            bad=copy.deepcopy(good)
            bad["at"]=(gr.instant(good["at"])+dt.timedelta(microseconds=1)).isoformat()
            bad["result"][0][key]=value
            self.rows=[good,self.sign(bad)]
            self.assertFalse(gr.deploy_history_clear(self.primary),key)

    def test_malformed_latest_result_is_a_veto(self):
        good=self.source()
        bad=copy.deepcopy(good)
        bad["at"]=(gr.instant(good["at"])+dt.timedelta(microseconds=1)).isoformat()
        bad["result"]=[dict(read_complete=False,source_gap_count=1)]
        self.rows=[good,self.sign(bad)]
        self.assertFalse(gr.deploy_history_clear(self.primary))

    def test_stale_source_window_and_future_receipt_refuse(self):
        row=self.source()
        now=dt.datetime.now(dt.timezone.utc)
        row["at"]=(now+dt.timedelta(hours=1)).isoformat()
        self.rows=[self.sign(row)]
        self.assertFalse(gr.deploy_history_clear(self.primary))
        self.primary["result"][0].update(window_start=(now-dt.timedelta(hours=3)).isoformat(),window_end=(now-dt.timedelta(hours=2)).isoformat())
        self.rows=[self.source()]
        self.assertFalse(gr.deploy_history_clear(self.primary))

    def test_provider_counts_and_immutable_provider_set_must_be_complete(self):
        good=self.source("rollout-provider-history","provider-status-history")
        for key,value in (("providers_checked",1),("providers_expected",1),("provider_incident_count",1),("provider_maintenance_count",1),
                          ("provider_incident_count",False),("source_gap_count",False)):
            bad=copy.deepcopy(good)
            bad["result"][0][key]=value
            self.rows=[self.sign(bad)]
            self.assertFalse(gr.provider_history_clear(self.primary),key)
        bad=copy.deepcopy(good)
        bad["template"]["providers"]=[bad["template"]["providers"][0]]*2
        self.rows=[self.sign(bad)]
        self.assertFalse(gr.provider_history_clear(self.primary))

    def complete_policy(self):
        self.primary["template"]["requires_companions"]=["rollout-deploy-history","rollout-provider-history"]
        self.sign(self.primary)
        self.rows=[self.primary,self.source(),self.source("rollout-provider-history","provider-status-history")]

    def test_policy_requires_both_source_owners_and_rechecks_newest_failure(self):
        self.complete_policy()
        self.assertEqual(gr.action(self.primary),"revert")
        self.assertTrue(gr.verified(self.primary))
        latest=copy.deepcopy(self.rows[-1])
        latest["at"]=(gr.instant(latest["at"])+dt.timedelta(microseconds=1)).isoformat()
        latest["result"][0].update(read_complete=False,source_gap_count=1)
        self.rows.append(self.sign(latest))
        self.assertEqual(gr.action(self.primary),"none")
        self.assertFalse(gr.verified(self.primary))

    def test_diagnostic_or_unknown_coverage_never_satisfies_policy(self):
        self.complete_policy()
        for role in ("rollout-telemetry-coverage","rollout-config-coverage","rollout-audit-capture"):
            self.primary["template"]["requires_companions"]=["rollout-deploy-history","rollout-provider-history",role]
            self.sign(self.primary)
            self.rows.append(self.source(role,"supabase-sql"))
            self.rows.append(self.source(role.replace("coverage","diagnostic").replace("capture","diagnostic"),"supabase-sql"))
            self.assertEqual(gr.action(self.primary),"none",role)
            self.assertFalse(gr.verified(self.primary),role)

    def test_companion_arrival_redispatches_primary_without_orchestrator(self):
        self.complete_policy()
        trigger=self.rows[-1]
        with patch.object(gr,"dispatch_checked",return_value="revert queued") as dispatch,patch.object(gr,"record_outcome"):
            self.assertEqual(gr.dispatch_result(trigger,"/fixture"),"revert queued")
            dispatch.assert_called_once_with(self.primary,"/fixture")

    def test_companion_does_not_revive_superseded_harm(self):
        self.complete_policy()
        healthy=copy.deepcopy(self.primary)
        healthy["result"][0]["new_errors"]=0
        healthy["at"]=(gr.instant(healthy["at"])+dt.timedelta(microseconds=1)).isoformat()
        self.rows.append(self.sign(healthy))
        with patch.object(gr,"dispatch_checked",return_value="no action") as dispatch,patch.object(gr,"record_outcome"):
            gr.dispatch_result(self.rows[2],"/fixture")
            dispatch.assert_called_once_with(healthy,"/fixture")

    def test_manual_source_cannot_redispatch_an_automatic_action(self):
        self.complete_policy()
        trigger=copy.deepcopy(self.rows[-1])
        trigger["scope"]["mitigation_mode"]="manual"
        self.sign(trigger)
        with patch.object(gr,"github") as github,patch.object(gr,"zero_switch") as zero,patch.object(gr,"queue_revert") as revert:
            self.assertIn("manual operator hold",gr.dispatch_result(trigger,"/fixture"))
            github.assert_not_called()
            zero.assert_not_called()
            revert.assert_not_called()

    def test_manual_source_latches_across_later_auto_callbacks_and_direct_retry(self):
        self.complete_policy()
        manual=copy.deepcopy(self.rows[-1])
        manual["scope"]["mitigation_mode"]="manual"
        self.rows.append(self.sign(manual))
        later=copy.deepcopy(self.rows[1])
        later["at"]=(gr.instant(later["at"])+dt.timedelta(microseconds=1)).isoformat()
        self.rows.append(self.sign(later))
        self.assertFalse(gr.verified(self.primary))
        self.assertEqual(gr.action(self.primary),"none")
        with patch.object(gr,"github") as github,patch.object(gr,"zero_switch") as zero,patch.object(gr,"queue_revert") as revert:
            self.assertIn("manual operator hold",gr.dispatch_result(later,"/fixture"))
            self.assertIn("manual operator hold",gr.dispatch_checked(self.primary,"/fixture"))
            github.assert_not_called()
            zero.assert_not_called()
            revert.assert_not_called()
        new_rollout=copy.deepcopy(self.primary)
        new_rollout["scope"]["original_merge_sha"]=B
        self.assertFalse(gr.manual_held(new_rollout))


class ActualMergeGuard(unittest.TestCase):
    def setUp(self):
        self.data = receipt()
        self.command = "gh pr merge 11 -R github.com/acme/app --squash --match-head-commit " + C
        self.payload = dict(cwd="/fixture", session_id="watch-session", tool_input=dict(command=self.command))
        self.pr = dict(headRefName="guarded-revert/10-" + A[:12], headRefOid=C, baseRefName="main",
                       author=dict(login="session-account"), isCrossRepository=False, labels=[])
        self.raw = dict(base=dict(sha=B), labels=[])
        self.native = dict(session_id="owner-session", transcript="/native", pr="10", repo="acme/app")
        self.patches = [patch.object(gr, "verified", return_value=True),
            patch.object(gr,"native_path",return_value=True),
            patch.object(human_record,"_is_codex",return_value=False),
            patch.object(gr, "owned_merge", return_value=True), patch.object(gr, "exact_inverse", return_value=True),
            patch.object(gr, "complete_landed_delta", return_value=True),
            patch.object(gr, "signed_rows", return_value=[self.native]),
            patch.object(guard, "monitoring_pr", return_value=self.pr),
            patch.object(guard, "monitoring_not_ready", return_value=""),
            patch.object(guard, "monitoring_default_branch", return_value="main"),
            patch.object(guard, "monitoring_merge_method", return_value=""),
            patch.object(guard, "policy_checkout", return_value=Path("/fixture")),
            patch.object(guard, "policy_native_control", return_value=None),
            patch.object(gr.dl, "policy_states", return_value={}),
            patch.object(guard, "_own_login", return_value="session-account"),
            patch.object(guard, "_run", return_value=subprocess.CompletedProcess([], 0, '[{"bucket":"pass"}]', "")),
            patch.object(guard, "_monitoring_module", return_value=Mock(spec_for=Mock(return_value=({"gateOwners": []}, "")))),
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

    def test_native_guard_ignores_later_detail_receipts_in_actual_batch(self):
        detail=copy.deepcopy(self.data)
        detail.update(template_id="switch-state",result=[dict(percent=0)])
        gr.signed_rows.return_value=[self.native,self.data,detail]
        self.assertEqual(guard.guarded_rollback_merge(self.payload,self.command,self.command.split(),
                            "/fixture","acme/app","11"),(True,""))

    def test_confirmed_break_reaches_pinned_queue_call(self):
        calls = []
        def github(args):
            calls.append(args)
            if args[:2] == ["pr", "list"]:
                return [dict(number=11, state="OPEN", headRefOid=C)]
            return "queued"
        with patch.object(gr.dl, "_guard", return_value=guard), patch.object(gr, "start_verifier", return_value="recovery owned") as verifier:
            output = gr.queue_revert(self.data, "/fixture", github)
            verifier.assert_called_once()
        self.assertIn("queued", output)
        self.assertEqual(calls[-1], ["pr", "merge", "11", "-R", "github.com/acme/app", "--squash", "--match-head-commit", C])

    def test_no_gate_never_queues(self):
        guard._session_gates.return_value = (True, [])
        self.assertFalse(self.call()[0])

    def test_higher_tier_and_newer_remote_veto_remain_binding(self):
        branch = self.pr["headRefName"]
        guard._session_gates.return_value = (True, [(branch,B,"PASS","deep","older", "2026-12-14T23:00:00Z"),
            (branch,C,"PASS","hotfix","new", "2026-12-15T01:00:00Z")])
        self.assertFalse(self.call()[0])
        guard._session_gates.return_value = (True, [(branch,C,"PASS","deep","new", "2026-12-15T01:00:00Z")])
        guard._monitoring_module.return_value.spec_for.return_value = ({"gateOwners":[dict(machine="owner",ledgerPath="/ledger")]}, "")
        with patch.object(guard,"_hc",return_value="hc"), patch.object(guard,"_owner_records",return_value=(
                [(branch,C,"BLOCKED","deep","veto", "2026-12-15T01:00:01Z")],"")):
            self.assertFalse(self.call()[0])

    def test_pending_ci_is_typed_verifier_work(self):
        guard.monitoring_not_ready.return_value = "Build is still in_progress"
        outcome = {}
        allowed, _ = guard.guarded_rollback_merge(self.payload,self.command,self.command.split(),
                "/fixture","acme/app","11",receipt=self.data,outcome=outcome)
        self.assertFalse(allowed)
        self.assertTrue(outcome["verification"])

    def test_codex_native_hold_blocks_standing_rollback(self):
        import human_record
        self.native["t"]="guarded-native-deploy"
        self.native.pop("pr")
        with patch.object(human_record,"_is_codex",return_value=True),patch.object(human_record,"_codex_typed",return_value=["hold #10, don't merge it"]):
            self.assertIn("Codex hold",guard.guarded_rollback_hold(self.payload,"/fixture","acme/app","11",self.pr,self.data))

    def test_required_ci_failure_cannot_queue(self):
        guard._run.return_value=subprocess.CompletedProcess([],1,'[{"bucket":"fail"}]',"")
        self.assertFalse(self.call()[0])

    def test_soft_signal_does_not_queue(self):
        self.data["result"] = [dict(metric_kind="soft", confirmed=True)]
        self.assertFalse(self.call()[0])

    def test_signed_manual_source_blocks_direct_merge_guard(self):
        manual=copy.deepcopy(self.data)
        manual["scope"]["mitigation_mode"]="manual"
        manual["result_sha256"]=data_broker.digest(manual["result"])
        manual["template_sha256"]=data_broker.digest(manual["template"])
        manual["sig"]=gr.dl._sig(manual)
        gr.signed_rows.return_value=[self.native,manual]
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
    def test_partial_rebase_delta_refused_but_full_squash_proved(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            def git(*args):
                return subprocess.run(["git","-C",folder,*args],check=True,capture_output=True,text=True).stdout.strip()
            git("init","-b","main")
            message=root/"message"
            message.write_text("test: source fixture\n")
            def commit(value):
                (root/"feature").write_text(value)
                git("add","feature")
                git("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-F",str(message))
                return git("rev-parse","HEAD")
            base=commit("old\n")
            commit("first\n")
            head=commit("first\nsecond\n")
            original=dict(number=10,merge_commit_sha=head,commits=2,head=dict(sha=head),base=dict(repo=dict(full_name="acme/app")))
            before=dict(t="guarded-native-before",repo="acme/app",pr="10",head=head,source_base_sha=base)
            with patch.object(gr,"signed_rows",return_value=[before]):
                self.assertFalse(gr.complete_landed_delta(root,original))
                git("checkout","-b","squash",base)
                original["merge_commit_sha"]=commit("first\nsecond\n")
                self.assertTrue(gr.complete_landed_delta(root,original))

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


class ReaderIntegration(unittest.TestCase):
    def test_real_history_adapter_uses_real_verified_read_helper_offline(self):
        import connector_registry as cr
        import rollout_sources as rs
        at=dt.datetime(2026,12,15,3,5,tzinfo=dt.timezone.utc)
        window=["2026-12-15T02:00:00+00:00","2026-12-15T03:00:00+00:00"]
        scope=dict(receipt()["scope"],exposed_at=window[0],mitigation_mode="manual",
                   original_deploy_run_id=1,original_deploy_run_attempt=1,original_deploy_job_ids=[101])
        template=dict(id="fixture.history.v1",capability="github.read",role="rollout-deploy-history",
            adapter="github-deploy-history",query="github-deploy-history",cost="unmetered",bindings="rollout-checkpoint",
            window=window,columns=sorted(rs.DEPLOY_COLUMNS),schema=rs.schema("github-deploy-history"),
            workflows=[dict(file="deploy.yml",blob_sha=C,mutation_jobs=[dict(name="database",steps=["Apply migrations"])])])
        config=dict(version=1,task="integration",terminal="fixture/t1",terminal_birth=1,session_id="fixture",
            cwd="/fixture",origin="https://example.invalid/acme/app",boundary="work",project="fixture",
            expires="2026-12-15T04:00:00Z",rollout_scope=scope,templates=[template])
        route=dict(provider="github",route="fixture-native",kind="cli",readOnly=True)
        calls=[]
        def transport(args,**kwargs):
            if args[1:3]==["auth","token"]:
                return subprocess.CompletedProcess(args,0,"fixture-private-value\n","")
            if args==["gh","api","user"]:
                return subprocess.CompletedProcess(args,0,'{"login":"session-account"}',"")
            self.assertEqual(len(args),3)
            self.assertEqual(args[:2],["gh","api"])
            endpoint=args[2]
            self.assertTrue(endpoint.startswith("repos/acme/app/"))
            calls.append(endpoint)
            if "/contents/" in endpoint: body=dict(sha=C)
            elif "/actions/workflows/" in endpoint:
                body=dict(total_count=1,workflow_runs=[dict(id=1,head_sha=A,run_attempt=1,status="completed",
                    updated_at=window[1],created_at="2020-01-01T00:00:00Z")])
            elif "/jobs?" in endpoint:
                body=dict(total_count=1,jobs=[dict(id=101,run_id=1,head_sha=A,name="database",steps=[dict(
                    name="Apply migrations",started_at="2026-12-15T01:55:00Z",completed_at="2026-12-15T02:05:00Z",
                    status="completed",conclusion="success")])])
            else: raise AssertionError("unexpected fixture endpoint")
            return subprocess.CompletedProcess(args,0,json.dumps(body),"")
        with patch.object(cr,"origin",return_value=config["origin"]), \
             patch.object(cr,"resolve",return_value=([route],"work","fixture")) as resolve, \
             patch.object(cr,"locate",return_value=({},dict(cli=dict(name="gh",profile="session-account")),"fixture")), \
             patch.object(cr,"route_windows",return_value=[]),patch.object(cr,"quiet_block",return_value=False), \
             patch.object(cr,"quiet_now",return_value=at),patch.object(cr,"record"),patch.object(gr.subprocess,"run",side_effect=transport):
            result=data_broker.execute_template(config,template,registry=cr,now=at)
            resolve.assert_any_call("github.read","/fixture")
        self.assertEqual(result["verdict"],"ran")
        self.assertEqual(result["route"],dict(provider="github",route="fixture-native"))
        self.assertTrue(calls)
        row=result["rows"][0]
        self.assertFalse(row["read_complete"])
        self.assertGreaterEqual(row["source_gap_count"],1)
        signed=data_broker.result_receipt(config,template,result["rows"],result["route"],now=at)
        self.assertTrue(data_broker.verify_result_receipt(signed))
        self.assertEqual(gr.action(signed),"none")


class ScopedWrites(unittest.TestCase):
    def test_github_quiet_window_precedes_token_and_identity(self):
        import connector_registry as cr
        with patch.object(cr,"resolve",return_value=([dict(provider="github",route="session")],None,None)), \
             patch.object(cr,"locate",return_value=({},dict(cli=dict(name="gh",profile="session-account")),None)), \
             patch.object(cr,"route_windows",return_value=[]),patch.object(cr,"quiet_block",return_value=True), \
             patch.object(gr.subprocess,"run") as execute:
            with self.assertRaises(RuntimeError): gr.github("/fixture",capability="github.read")
            execute.assert_not_called()

    def test_read_capability_never_executes_a_mutation(self):
        import connector_registry as cr
        def run(args,**kwargs):
            if args[1:3]==["auth","token"]:
                return subprocess.CompletedProcess(args,0,"fixture-private-value\n","")
            return subprocess.CompletedProcess(args,0,'{"login":"session-account"}',"")
        with patch.object(cr,"resolve",return_value=([dict(provider="github",route="session",readOnly=True)],None,None)) as resolve, \
             patch.object(cr,"locate",return_value=(None,dict(cli=dict(name="gh",profile="session-account")),None)), \
             patch.object(cr,"route_windows",return_value=[]),patch.object(cr,"quiet_block",return_value=False), \
             patch.object(cr,"record"),patch.object(gr.subprocess,"run",side_effect=run) as execute:
            selected=gr.github("/fixture",capability="github.read")
            self.assertEqual(selected.route,dict(provider="github",route="session"))
            resolve.assert_called_once_with("github.read","/fixture")
            for args in (["pr","merge","10"],["api","repos/acme/app/actions/runs","-f","event=push"],["api","-XPOST"]):
                with self.assertRaises(RuntimeError): selected(args)
            self.assertEqual(execute.call_count,2)
            self.assertEqual(selected(["api","repos/acme/app/actions/runs?per_page=100"]),dict(login="session-account"))

    def test_named_github_login_excludes_ambient_token(self):
        import connector_registry as cr
        calls=[]
        def run(args,**kwargs):
            calls.append((args,kwargs["env"]))
            if args[1:3]==["auth","token"]:
                self.assertNotIn("GH_TOKEN",kwargs["env"])
                self.assertEqual(args[-1],"session-account")
                return subprocess.CompletedProcess(args,0,"fixture-private-value\n","")
            self.assertEqual(kwargs["env"]["GH_TOKEN"],"fixture-private-value")
            return subprocess.CompletedProcess(args,0,'{"login":"session-account"}',"")
        with patch.dict(os.environ,{"GH_TOKEN":"wrong-ambient","GH_CONFIG_DIR":"/wrong"}), \
             patch.object(cr,"resolve",return_value=([dict(provider="github",route="session")],None,None)), \
             patch.object(cr,"locate",return_value=(None,dict(cli=dict(name="gh",profile="session-account")),None)), \
             patch.object(cr,"route_windows",return_value=[]),patch.object(cr,"quiet_block",return_value=False), \
             patch.object(cr,"record"),patch.object(gr.subprocess,"run",side_effect=run):
            selected=gr.github("/fixture")
            self.assertEqual(selected.environment["GH_TOKEN"],"fixture-private-value")
            self.assertNotIn("GH_CONFIG_DIR",selected.environment)
        self.assertEqual(len(calls),2)

    def test_actual_boolean_row_preflight_and_strict_one_row_patch(self):
        import connector_registry as cr
        import urllib.request
        data=receipt()
        data["scope"]["switch"]=dict(adapter="supabase-flag",provider="supabase",route="prod",table="flags",key="id",value="true",field="percent",zero_value=0)
        opener=Mock()
        opener.open.side_effect=[io.StringIO('[{"id":true,"percent":50}]'),io.StringIO('[{"id":true,"percent":0}]')]
        with patch.object(cr,"resolve",return_value=([dict(provider="supabase",route="prod")],None,None)), \
             patch.object(cr,"locate",return_value=({}, {}, "fixture")),patch.object(cr,"select",return_value=(None,dict(monitor=dict(supabase=dict(ref="abcdefghijklmno"))),None)), \
             patch.object(cr,"quiet_block",return_value=False),patch.object(cr,"route_windows",return_value=[]), \
             patch.object(cr,"route_env",return_value={"SUPABASE_SERVICE_KEY":"fixture-private"}),patch.object(cr,"record"), \
             patch.object(urllib.request,"build_opener",return_value=opener),patch.object(gr,"verified",return_value=True), \
             patch.object(gr,"append_receipt") as record,patch.object(gr,"zero_time",return_value=None):
            self.assertIn("set to 0",gr.zero_switch(data,"/fixture"))
            request=opener.open.call_args_list[1].args[0]
            self.assertEqual(request.method,"PATCH")
            self.assertIn("handling=strict,max-affected=1",request.get_header("Prefer"))
            self.assertEqual(json.loads(request.data),dict(percent=0))
            self.assertIn("id=eq.true",request.full_url)
            record.assert_called_once()
            opener.open.reset_mock()
            opener.open.side_effect=[io.StringIO('[{"id":true,"percent":0}]')]
            record.reset_mock()
            with patch.object(gr,"zero_time",return_value=dt.datetime.now(dt.timezone.utc)):
                self.assertIn("already at 0",gr.zero_switch(data,"/fixture"))
            self.assertEqual(opener.open.call_count,1)
            record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
