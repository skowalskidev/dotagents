#!/usr/bin/env python3
"""Verify silent Stop and quiet next-prompt scenario guidance in isolated fixtures."""
import copy
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "hooks/scenario-handoff-guard.py"
ENGINE = ROOT / "bin/scenario_preconditions.py"
BRIEFING = dict(new='a free offer', today='no offer', then='an offer on the page', look='https://example.com/both.png', judge='whether the price is clear')
MESSAGE = '**New:** a free offer\n**Today → new:** no offer → an offer ([picture](https://example.com/both.png))\n**You judge:** the price\n\nStep 1 of 1 · Free member\nDo: Open the free link.\nExpect: Free offer.\nReply "done".'


class ScenarioHandoffGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="scenario-handoff-hook-")
        self.addCleanup(self.tmp.cleanup)
        self.cwd = Path(self.tmp.name)
        self.plan = self.cwd / '.context/fixture-plan.md'
        self.plan.parent.mkdir()
        self.plan.write_text('role: reviewer\n\n## Review belt\n\nCurrent: fixture-item · next: step-1\n')
        self.table = self.cwd / "table.json"
        self.observation = self.cwd / "observation.json"
        self.draft = self.cwd / "draft.md"
        self.draft.write_text(MESSAGE)
        self.started = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=2)).isoformat()
        common = dict(account="fixture-a", environment="test", revision="r2", complete=True,
                      observed_at=dt.datetime.now(dt.timezone.utc).isoformat())
        state = {"profile_ready": True}
        self.expected = {"free-link": dict(tier="free", account_kind="existing", switches={"PAYWALL": True},
                                          stripe_active=False, entry="/free-link", state=state, signed_in=True,
                                          onboarding_complete=True, briefing=BRIEFING, steps={'step-1': {'route': '/free-link'}})}
        self.actual = dict(account="fixture-a", step="step-1", revision="r2", environment="test",
                           account_kind="existing", mirror="ok", switches={"PAYWALL": True},
                           entry="/free-link", route="/free-link", sources={
                               "runtime": dict(common, signed_in=True, onboarding_complete=True),
                               "entitlement": dict(common, tier="free"),
                               "stripe": dict(common, active=False, test_mode=True),
                               "backend": dict(common, state=copy.deepcopy(state)),
                           })
        self.save_observation()

    def save_observation(self):
        self.table.write_text(json.dumps(self.expected))
        self.observation.write_text(json.dumps(self.actual))

    def authorize_draft(self):
        run = subprocess.run([sys.executable, str(ENGINE), "--table", str(self.table),
                              "--scenario", "free-link", "--observation", str(self.observation),
                              "--account", "fixture-a", "--step", "step-1", "--revision", "r2",
                              "--started-at", self.started, "--handoff-message", str(self.draft),
                              "--session-id", "fixture-session"],
                             cwd=self.cwd, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)

    def lifecycle(self, action, session='fixture-session'):
        command = [sys.executable, str(ENGINE), action, '--session-id', session]
        if action == 'begin-walk':
            command += ['--table', str(self.table), '--scenario', 'free-link']
        run = subprocess.run(command, cwd=self.cwd, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)

    def stop(self, message=MESSAGE, active=False, transcript=None):
        payload = dict(cwd=str(self.cwd), session_id="fixture-session", stop_hook_active=active, hook_event_name="Stop")
        if message is not None:
            payload["last_assistant_message"] = message
        if transcript:
            payload["transcript_path"] = str(transcript)
        env = dict(os.environ, AGENT_QUIET_CONTEXT_STATE=tempfile.mkdtemp(dir=self.cwd))
        result = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True,
                                capture_output=True, cwd=self.cwd, env=env)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        payload['hook_event_name'] = 'UserPromptSubmit'
        result = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True,
                                capture_output=True, cwd=self.cwd, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def test_walk_without_checker_packet_is_only_quiet_guidance(self):
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))
        self.assertTrue(self.stop(active=True).get("hookSpecificOutput", {}).get("additionalContext"))

    def test_manual_connector_steps_without_a_walk_are_not_gated(self):
        self.plan.unlink()
        message = 'Step 1 of 2 · Connector setup\nDo: Authorize the local connector.\nExpect: Connected.\nReply "done".'
        self.assertEqual(self.stop(message), {})

    def test_active_walk_without_checker_packet_has_quiet_guidance(self):
        self.plan.unlink()
        self.lifecycle('begin-walk')
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))
        self.assertTrue(self.stop(active=True).get("hookSpecificOutput", {}).get("additionalContext"))

    def test_reviewer_fallback_requires_both_role_and_current_item(self):
        for current in ('none', 'Idle', 'DONE', 'held · reason: unavailable', '', '\nNext: fixture-item'):
            self.plan.write_text('role: reviewer\n\n## Review belt\n\nCurrent: ' + current + '\n')
            self.assertEqual(self.stop(), {})
        self.plan.write_text('role: builder\n\n## Review belt\n\nCurrent: fixture-item\n')
        self.assertEqual(self.stop(), {})
        self.plan.write_text('role: reviewer (Herdr space "Reviewer", terminal fixture). Brief: current item\n\n## Review belt\n\nCurrent: fixture-item\n')
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))
        self.plan.write_text('```dashboard-state\n{"role":"reviewer"}\n```\n\n## Review belt\n\nCurrent: fixture-item\n')
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))

    def test_successful_checker_activates_context_for_later_steps(self):
        self.plan.unlink()
        self.authorize_draft()
        self.assertEqual(len(list((self.cwd / '.context/scenario-walks').glob('*.json'))), 1)
        next((self.cwd / '.context/scenario-handoffs').glob('*.json')).unlink()
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))

    def test_begin_end_lifecycle_preserves_another_native_session(self):
        self.plan.unlink()
        self.authorize_draft()
        self.lifecycle('begin-walk', session='another-native-session')
        self.lifecycle('end-walk')
        contexts = [json.loads(p.read_text()) for p in (self.cwd / '.context/scenario-walks').glob('*.json')]
        self.assertEqual([p['session_id'] for p in contexts], ['another-native-session'])
        self.assertEqual(list((self.cwd / '.context/scenario-handoffs').glob('*.json')), [])
        self.assertEqual(self.stop(), {})

    def test_malformed_active_context_guides_next_prompt(self):
        self.plan.unlink()
        self.lifecycle('begin-walk')
        next((self.cwd / '.context/scenario-walks').glob('*.json')).write_text('{')
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))

    def test_packet_must_match_active_scenario_and_table(self):
        self.authorize_draft()
        context_file = next((self.cwd / '.context/scenario-walks').glob('*.json'))
        context = json.loads(context_file.read_text())
        for change in ({'scenario': 'another-scenario'}, {'table': str(self.cwd / 'another-table.json')}):
            context_file.write_text(json.dumps({**context, **change}))
            self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))

    def test_non_walk_status_and_research_messages_pass(self):
        for message in ("No action needed. Config checks are running.",
                        "The precondition checker compares actual account state with the scenario.", ""):
            with self.subTest(message=message):
                self.assertEqual(self.stop(message), {})

    def test_exact_draft_with_fresh_preconditions_passes(self):
        self.authorize_draft()
        self.assertEqual(self.stop(), {})

    def test_beginning_a_new_walk_cannot_reuse_previous_proof(self):
        self.authorize_draft()
        run = subprocess.run([sys.executable, str(ENGINE), 'begin-walk', '--session-id', 'fixture-session',
                              '--table', str(self.table), '--scenario', 'free-link'], cwd=self.cwd,
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))

    def test_changed_draft_does_not_reuse_another_handoff(self):
        self.authorize_draft()
        self.assertTrue(self.stop(MESSAGE.replace("free link", "signup link")).get("hookSpecificOutput", {}).get("additionalContext"))

    def test_changed_account_state_is_rechecked_at_stop(self):
        self.authorize_draft()
        self.actual["sources"]["backend"]["state"]["profile_ready"] = False
        self.save_observation()
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))

    def test_stale_observation_is_rechecked_at_stop(self):
        self.authorize_draft()
        # Model elapsed time without changing the hashed observations: the packet's
        # preflight began too long ago, so a matching draft is no longer enough.
        packet_file = next((self.cwd / ".context/scenario-handoffs").glob("*.json"))
        packet = json.loads(packet_file.read_text())
        packet["started_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)).isoformat()
        packet_file.write_text(json.dumps(packet))
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))

    def test_another_native_session_cannot_borrow_the_same_draft(self):
        self.authorize_draft()
        original = next((self.cwd / ".context/scenario-handoffs").glob("*.json"))
        packet = json.loads(original.read_text())
        packet['session_id'] = 'other-session'
        original.write_text(json.dumps(packet))
        self.assertTrue(self.stop().get("hookSpecificOutput", {}).get("additionalContext"))

    def test_quoted_research_examples_do_not_become_live_walk_steps(self):
        for message in ('Example:\n```\n' + MESSAGE + '\n```',
                        '\n'.join('> ' + line for line in MESSAGE.splitlines())):
            self.assertEqual(self.stop(message), {})

    def test_transcript_fallback_uses_existing_reader(self):
        transcript = self.cwd / "transcript.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "message": {"content": MESSAGE}}) + "\n")
        self.assertTrue(self.stop(None, transcript=transcript).get("hookSpecificOutput", {}).get("additionalContext"))
        self.authorize_draft()
        self.assertEqual(self.stop(None, transcript=transcript), {})


if __name__ == "__main__":
    unittest.main()
