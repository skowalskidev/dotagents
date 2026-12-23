#!/usr/bin/env python3
"""bin/auditor.py with the model stubbed: what a caller sees, what is recorded, and what a bad answer or disk does."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EARLY = {"kind": "premature", "step": "1", "why": "the removal it learns from is still running", "fix": "swap 1 and 2"}


class Auditor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = self.state = Path(tmp.name)
        for name, text in (("words", "fix it after we finished everything"), ("plan", "1. start the fix\n2. finish the removal")):
            (self.d / name).write_text(text)

    def run_tool(self, *args, stub="{}"):
        return subprocess.run([sys.executable, str(ROOT / "bin/auditor.py"), *args], capture_output=True, text=True,
                              env={**os.environ, "AGENT_AUDITOR_STATE": str(self.state), "AGENT_AUDITOR_STUB": stub})

    def ask(self, stub, plan="plan"):
        return self.run_tool("ask", "--caller", "config", "--moment", "before", "--words", str(self.d / "words"),
                             "--plan", str(self.d / plan), stub=stub)

    def test_a_plan_in_the_wrong_order_is_named_and_recorded(self):
        got = self.ask("```json\n" + json.dumps({"findings": [EARLY, {**EARLY, "kind": "not-worth-it", "step": "9"}], "advice": ["drop 7"]}) + "\n```")
        self.assertEqual(got.returncode, 0, got)
        self.assertIn("1. premature | 1", got.stdout)
        self.assertIn("swap 1 and 2", got.stdout)
        self.assertIn("Advice, holds nothing: drop 7; 9:", got.stdout, "worth-building views are advice")
        self.assertNotIn("2. ", got.stdout, "and never findings")
        run_id = got.stdout.split()[1].rstrip(":")
        self.assertEqual(self.ask('{"findings": []}').stdout.count("0 finding(s)"), 1, "no findings is an answer")
        self.assertNotEqual(self.run_tool("mark", run_id, "2", "right").returncode, 0, "no such finding")
        self.run_tool("mark", run_id, "1", "wrong")
        self.run_tool("mark", run_id, "1", "right")
        self.assertEqual(self.run_tool("miss", run_id, "the repair should wait for all work").returncode, 0)
        case = json.loads((self.state / "cases" / f"{run_id}.json").read_text())
        self.assertTrue(case["must_say"].startswith("the repair") and case["texts"]["plan"].startswith("1. start"), case)
        self.assertIn("must say: the repair", self.run_tool("cases", stub=json.dumps({"findings": [EARLY]})).stdout)
        self.assertIn("config: 2 runs (0 failed), 1 findings: 1 right, 0 wrong, 0 not marked; 1 runs missed something",
                      self.run_tool("report").stdout)

    def test_a_bad_answer_never_reads_as_a_pass(self):
        for bad in ("I cannot", '{"findings": "x"}', '{"findings": [{"kind": "missing"}]}'):
            got = self.ask(bad)
            self.assertEqual(got.returncode, 3, bad)
            self.assertIn("Go on without it and say so", got.stdout)
        (self.d / "long").write_text("x" * 60_001)
        self.assertIn("hand it the plan", self.ask("{}", "long").stderr, "a transcript is refused")
        self.assertEqual(self.run_tool("ask", "--caller", "worker", "--moment", "before", "--words", "x", "--plan", "x").returncode, 2,
                         "only the four callers may ask")

    def test_a_record_that_cannot_be_written_costs_no_finding(self):
        self.state = self.d / "plan"  # a file, so no folder can be made there
        got = self.ask(json.dumps({"findings": [EARLY]}))
        self.assertEqual(got.returncode, 0, got)
        self.assertIn("1. premature | 1", got.stdout)
        self.assertIn("not recorded", got.stderr)
        self.assertNotIn("then record it", got.stdout)

    def test_the_auditor_replaces_no_judge(self):
        skill = (ROOT / "skills/sk/skills/agent-config-update/SKILL.md").read_text()
        self.assertIn("one Claude, one Codex, raw docs, no conclusion", skill)
        section = (ROOT / "references/parallelization.md").read_text().split("### The plan check")[1].split("\n### ")[0]
        self.assertIn("replaces none of them", section)
        self.assertNotIn("no longer runs", section)


if __name__ == "__main__":
    unittest.main()
