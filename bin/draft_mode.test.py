#!/usr/bin/env python3
"""Pins draft_mode.py's trigger and its wiring into hooks/task-intake.sh for prompts and worker briefs."""

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("draft_mode", ROOT / "bin" / "draft_mode.py")
dm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dm)


class TriggerTests(unittest.TestCase):
    def test_handoff_and_parent_status_are_not_visual_feedback(self):
        # Reduced from the three worker ledgers, with generic addresses.
        for prompt in (
            'PR#2123. No merge order.',
            'PR#2048. No merge order. Reuse existing captures.',
            '<hc from="t1">#2122 queued now, main will move again</hc>',
            '<hc from="t1">Identify/quote the latest actual feedback/hold that puts #2123 in draft mode.</hc>',
            '<hc from="t1">#2048 status, not a merge order</hc>',
            'The report mentioned "draft mode" on PR #42.',
            'The log says "stay in draft mode".',
            'Which PR is next in the queue order?',
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(dm.line(prompt), "")

    def test_human_feedback_and_exit_are_classified_without_peer_text(self):
        feedback = "Hold #42 in draft mode."
        for peer in ("Ship it.", "implementation mode", "restore the original header"):
            with self.subTest(peer=peer):
                self.assertEqual(dm.line(f'<hc from="t1">{peer}</hc>\n{feedback}'), dm.LINE)
        self.assertEqual(dm.line("On #42 change the order of the cards"), dm.LINE)
        self.assertEqual(dm.line("On #42 the tab order is wrong"), dm.LINE)
        self.assertEqual(dm.line("Do not leave draft mode."), dm.LINE)
        self.assertEqual(dm.line('Stay in draft mode. The log says "implementation mode".'), dm.LINE)
        self.assertEqual(dm.line('<hc from="t1">hold #42 in draft mode</hc>\nship it'), dm.EXIT_LINE)

    def test_visual_feedback_on_open_work_starts_draft_mode(self):
        for prompt in ("on #1938 move the X to an overlay on the photo",
                       "the close button on the preview is too close to the edge",
                       "in the screenshot the title looks clipped, make it smaller",
                       "PR 1931: padding on the card header is off",
                       "stay in draft mode"):
            self.assertEqual(dm.line(prompt), dm.LINE, prompt)
        self.assertIn("Mode: draft", dm.LINE)
        for phrase in ("agent holding the walk stack", "no ack in 2 minutes", "background PR head watch"):
            self.assertIn(phrase, dm.LINE)

    def test_new_work_and_questions_do_not(self):
        for prompt in ("build a settings page with a show/hide toggle",
                       "why did the nightly job fail?"):
            self.assertEqual(dm.line(prompt), "", prompt)

    def test_exit_words_merge_orders_and_leaving_end_draft_mode(self):
        # The guarantee moved (2026-12-11): an exit used to print nothing and leave the held mode to memory, so a
        # draft mode entered overnight held every PR's review, gate and push until Simon woke.
        for prompt in ("done, implement it all", "ship it", "the preview looks good, implementation mode now",
                       "merge #2128", "ok merge https://github.com/o/r/pull/2125", "merge #2131 when ready",
                       "going to bed, keep shipping", "I'm off, back tomorrow", "goodnight",
                       "keep going overnight while I'm asleep"):
            self.assertEqual(dm.line(prompt), dm.EXIT_LINE, prompt)
        for phrase in ("review, gate and push now", "keep shipping while he is away", "his next own typed design"):
            self.assertIn(phrase, dm.EXIT_LINE)

    def test_relayed_worker_reports_never_enter_or_leave_draft_mode(self):
        for prompt in (
            '<hc from="box/t6q">READY #2128: screenshot evidence posted; the button moved to the bottom</hc>',
            '<hc from="t6q" to="t6g">EVIDENCE #2131: before/after screenshots show the card header layout</hc>',
            "REPORT TO ORCHESTRATOR: #2128 evidence screenshots posted, the button moved to the bottom",
            "READY #2128 screenshot evidence: padding on the card header fixed, preview updated",
            "EVIDENCE: #2131 screenshot of the preview, the label is smaller now",
            "[from box/t6q] #2128 screenshot evidence: padding on the card header fixed",
            '<hc from="t6q">merge #2128 when ready, going to bed</hc>',
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(dm.line(prompt), "")
        # Simon's own lower-case words stay his.
        self.assertEqual(dm.line("ready? on #2128 the button should move to the bottom"), dm.LINE)

    def test_a_worker_brief_carries_the_mode(self):
        self.assertEqual(dm.line("PR #1938\nMode: draft\nMove the X to an overlay.", worker=True), dm.WORKER_LINE)
        self.assertEqual(dm.line("PR #1938\nMove the X to an overlay.", worker=True), "")
        self.assertIn("10-minute time box", dm.WORKER_LINE)
        self.assertIn("no full build", dm.WORKER_LINE)


class BaselineTests(unittest.TestCase):
    def test_a_restore_ask_compares_to_the_earliest_approved_image(self):
        prompt = "on #1938 keep the design as originally, the X was fine as it was"
        out = dm.line(prompt)
        self.assertTrue(out.startswith(dm.LINE) and dm.BASELINE in out, out)
        for phrase in ("earliest approved image", "never the previous head", "never main", "names the baseline file"):
            self.assertIn(phrase, dm.BASELINE)
        brief = "Mode: draft\nPR #1938: restore the original header."
        self.assertIn(dm.BASELINE, dm.line(brief, worker=True))
        self.assertNotIn("BASELINE", dm.line("on #1938 move the X to an overlay"))


class IntakeTests(unittest.TestCase):
    def intake(self, prompt, **env):
        with tempfile.TemporaryDirectory() as tmp:
            e = dict(os.environ, AGENT_HOME=str(ROOT), AGENT_INTAKE_STATE_DIR=tmp,
                     AGENT_SESSION_LEARNING_DIR=tmp + "/learning", AGENT_SESSION_ROOT_DIR=tmp + "/roots",
                     AGENT_INTAKE_BUDGET_S="-1", **env)
            e.pop("AGENT_INTAKE_GATE", None)
            e.pop("AGENT_SESSION_RESUMED", None)
            payload = json.dumps({"session_id": "draftmodetest", "prompt": prompt, "cwd": tmp})
            out = subprocess.run(["bash", str(ROOT / "hooks" / "task-intake.sh"), "submit"], input=payload,
                                 capture_output=True, text=True, env=e, timeout=60).stdout
            return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""

    def test_simons_visual_pr_feedback_routes_to_draft_mode(self):
        context = self.intake("on #1938 move the X to an overlay")
        self.assertTrue(context.startswith("DRAFT MODE"), context[:200])
        self.assertNotIn("DRAFT MODE", self.intake("build a new billing export job"))

    def test_relay_is_routed_without_a_human_draft_instruction(self):
        prompt = '<hc from="t1">#42 is in draft mode. No merge order.</hc>'
        context = self.intake(prompt)
        self.assertIn("TASK ROUTING", context)
        self.assertNotIn("DRAFT MODE", context)

    def test_a_draft_worker_brief_gets_the_draft_bounds(self):
        context = self.intake("Mode: draft\nPR #1938: move the X to an overlay.", AGENT_DELEGATED_WORKER="1")
        self.assertIn(dm.WORKER_LINE, context)
        self.assertNotIn("DRAFT MODE", self.intake("PR #1938: full proof.", AGENT_DELEGATED_WORKER="1"))


if __name__ == "__main__":
    unittest.main()
