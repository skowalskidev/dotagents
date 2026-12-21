#!/usr/bin/env python3
"""bin/ship_on.py: a brief, Deploy TLDR or reply that ships a new feature switched off is found; Simon's
quoted keep-off, rollbacks, lock-in removals, mentions in quotes and a same-merge turn-on are not.

The MUST-NOT-FIRE half comes from real text: the 79 orchestrator briefs and 120 recorded Stop replies on
2026-12-21 produced zero findings apart from the two switched-off offers listed in MUST_FIRE.
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
SPEC = importlib.util.spec_from_file_location("ship_on", HERE / "ship_on.py")
ship_on = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ship_on)

MUST_FIRE = [
    "Moving the cash price under the points on fare cards will ship switched off until you approve it.",
    "**Draft PRs for the best ones:** each behind a switch at 0% or test users only, with a readout and SRE row.",
    "Your call: 1. Merge #2407 now, shipping switched off; decide later when to turn it on (recommended).",
    "Merge #2410: it ships at 0% and you choose later.",
    "Recommended: merge #2410 and keep the feature off until next week.",
    "Build the new onboarding behind a flag that defaults to off.",
    "Dark launch the new paywall, then we turn it on later.",
    "2. Seed the rollout at 0 in the migration.",
]
MUST_NOT_FIRE = [
    # Simon asked for it.
    'Held: the switch stays off. Simon: "merge but keep it off". Merged #2407.',
    '2. Leave the switch at 0. Keep-off: Simon, 2026-12-21: "merge but keep it off".',
    "Simon said keep the new paywall off until the store review clears, so the switch stays at 0.",
    # Rollback, failure and lock-in removal are not defaults.
    "On a failed smoke set it to 0 and report.",
    "Rollback: set the switch to 0%.",
    "Rolled back: set the switch to 0% after the 5xx spike; revert PR #2411 merging.",
    "Where the switch is live at 50 and stray deals happen, set it to 0 in prod first, then the removal PR.",
    "a sub-test living inside an arm that later went to 0 or 100",
    # Negated or quoted mentions.
    "Never ship a new feature switched off.",
    'The orchestrator used to offer "merge, shipping switched off" as an option.',
    # The same merge turns it on.
    "It ships at 0 in the migration. If you're good with it, merge it and set it live at 33% (the SQL is in the PR).",
    # Live shapes.
    "Merging #2407 (ships live, watcher on at +15 min).",
    "Merge #2427 at 50/50 per your word; the step sets the split live.",
    "Highlights default off and restore on toggle.",
    '"Roame off on purpose": keep it off, and the new check stays red.',
]


class Detector(unittest.TestCase):
    def test_fires_on_each_switched_off_default(self):
        for text in MUST_FIRE:
            with self.subTest(text=text):
                self.assertTrue(ship_on.problems(text), text)

    def test_quiet_on_asked_rollback_quoted_and_live_text(self):
        for text in MUST_NOT_FIRE:
            with self.subTest(text=text):
                self.assertEqual(ship_on.problems(text), [], text)

    def test_negation_in_one_sentence_cannot_hide_the_next(self):
        self.assertTrue(ship_on.problems("Never skip the tests. Ship the offer switched off."))

    def test_message_names_the_phrase_and_the_section(self):
        msg = ship_on.message(["ships switched off"], "the brief")
        self.assertIn("'ships switched off'", msg)
        self.assertIn("§ Ship live by default", msg)

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad, good = Path(tmp, "bad.md"), Path(tmp, "good.md")
            bad.write_text(MUST_FIRE[0])
            good.write_text(MUST_NOT_FIRE[-3])
            run = lambda p: subprocess.run([sys.executable, str(HERE / "ship_on.py"), "check", str(p)],
                                           capture_output=True, text=True)
            self.assertEqual(run(bad).returncode, 1)
            self.assertIn("ship-off default:", run(bad).stdout)
            self.assertEqual(run(good).returncode, 0)


class Callers(unittest.TestCase):
    def test_landing_gate_fails_a_switched_off_deploy_tldr(self):
        spec = importlib.util.spec_from_file_location("_gate", HERE / "pr-landing-gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        self.assertTrue(gate.check_ship_live("1. Merge #2410. The new paywall ships switched off."))
        self.assertEqual(gate.check_ship_live("2. Set the switch to 100%.\n   Rollback: set the switch to 0%."), [])

    def test_worker_launch_refuses_a_switched_off_brief_file(self):
        import worker_launch
        with tempfile.TemporaryDirectory(dir=Path.home()) as tmp:
            brief = Path(tmp, "b.md")
            brief.write_text("Build the quiz skip arm. It ships switched off; Simon decides later.")
            self.assertIsNone(worker_launch.ship_off_problem("Fix the flaky test in the quiz suite."))
            self.assertIn("brief file", worker_launch.ship_off_problem(f"Read and do the brief in {brief}") or "")
            brief.write_text("Build the quiz skip arm live on merge, watcher on.")
            self.assertIsNone(worker_launch.ship_off_problem(f"Read and do the brief in {brief}"))

    def test_stop_check_refuses_a_switched_off_merge_offer_once(self):
        import obligations
        with mock.patch.dict(os.environ, {"AGENT_DELEGATED_WORKER": ""}):
            self.assertTrue(obligations.ship_off_offer_reason(MUST_FIRE[2], {}))
            self.assertEqual(obligations.ship_off_offer_reason(MUST_FIRE[2], {"stop_hook_active": True}), "")
            self.assertEqual(obligations.ship_off_offer_reason("Merging #2407 (ships live, watcher on).", {}), "")
        with mock.patch.dict(os.environ, {"AGENT_DELEGATED_WORKER": "1"}):
            self.assertEqual(obligations.ship_off_offer_reason(MUST_FIRE[2], {}), "")


if __name__ == "__main__":
    unittest.main()
