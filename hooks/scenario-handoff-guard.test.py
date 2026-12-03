#!/usr/bin/env python3
"""Exercise the real Stop adapter with isolated walk state and no service calls."""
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
MESSAGE = 'Step 1 of 1 · Free member\nDo: Open the free link.\nExpect: Free offer.\nReply "done".'


class ScenarioHandoffGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="scenario-handoff-hook-")
        self.addCleanup(self.tmp.cleanup)
        self.cwd = Path(self.tmp.name)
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
                                          onboarding_complete=True)}
        self.actual = dict(account="fixture-a", step="step-1", revision="r2", environment="test",
                           account_kind="existing", mirror="ok", switches={"PAYWALL": True},
                           entry="/free-link", sources={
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

    def stop(self, message=MESSAGE, active=False, transcript=None):
        payload = dict(cwd=str(self.cwd), session_id="fixture-session", stop_hook_active=active)
        if message is not None:
            payload["last_assistant_message"] = message
        if transcript:
            payload["transcript_path"] = str(transcript)
        result = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True,
                                capture_output=True, cwd=self.cwd, env=dict(os.environ))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def test_walk_without_checker_packet_blocks_including_continuation(self):
        self.assertEqual(self.stop().get("decision"), "block")
        self.assertEqual(self.stop(active=True).get("decision"), "block")

    def test_non_walk_status_and_research_messages_pass(self):
        for message in ("No action needed. Config checks are running.",
                        "The precondition checker compares actual account state with the scenario.", ""):
            with self.subTest(message=message):
                self.assertEqual(self.stop(message), {})

    def test_exact_draft_with_fresh_preconditions_passes(self):
        self.authorize_draft()
        self.assertEqual(self.stop(), {})

    def test_changed_draft_does_not_reuse_another_handoff(self):
        self.authorize_draft()
        self.assertEqual(self.stop(MESSAGE.replace("free link", "signup link")).get("decision"), "block")

    def test_changed_account_state_is_rechecked_at_stop(self):
        self.authorize_draft()
        self.actual["sources"]["backend"]["state"]["profile_ready"] = False
        self.save_observation()
        self.assertEqual(self.stop().get("decision"), "block")

    def test_stale_observation_is_rechecked_at_stop(self):
        self.authorize_draft()
        # Model elapsed time without changing the hashed observations: the packet's
        # preflight began too long ago, so a matching draft is no longer enough.
        packet_file = next((self.cwd / ".context/scenario-handoffs").glob("*.json"))
        packet = json.loads(packet_file.read_text())
        packet["started_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)).isoformat()
        packet_file.write_text(json.dumps(packet))
        self.assertEqual(self.stop().get("decision"), "block")

    def test_another_native_session_cannot_borrow_the_same_draft(self):
        self.authorize_draft()
        original = next((self.cwd / ".context/scenario-handoffs").glob("*.json"))
        packet = json.loads(original.read_text())
        packet['session_id'] = 'other-session'
        original.write_text(json.dumps(packet))
        self.assertEqual(self.stop().get('decision'), 'block')

    def test_quoted_research_examples_do_not_become_live_walk_steps(self):
        for message in ('Example:\n```\n' + MESSAGE + '\n```',
                        '\n'.join('> ' + line for line in MESSAGE.splitlines())):
            self.assertEqual(self.stop(message), {})

    def test_transcript_fallback_uses_existing_reader(self):
        transcript = self.cwd / "transcript.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "message": {"content": MESSAGE}}) + "\n")
        self.assertEqual(self.stop(None, transcript=transcript).get("decision"), "block")
        self.authorize_draft()
        self.assertEqual(self.stop(None, transcript=transcript), {})


if __name__ == "__main__":
    unittest.main()
