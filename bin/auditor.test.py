#!/usr/bin/env python3
"""bin/auditor.py with the model stubbed: what a caller sees, what is recorded, and what a bad answer or disk does."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
import auditor as aud  # noqa: E402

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


class ByItself(unittest.TestCase):
    """tick: nobody has to remember the check, and a check that did not run is written down."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "shop"
        (self.root / ".context").mkdir(parents=True)
        self.plan = self.root / ".context" / "main-plan.md"
        self.plan.write_text("a plan")
        self.now, self.sections, self.sent, self.calls = self.plan.stat().st_mtime + 60, [], [], []
        self.live, self.full, self.answer = True, None, ({"findings": [EARLY], "advice": []}, {"seconds": 1, "tokens": 2})
        state = Path(tmp.name) / "state"
        quiet = patch.dict(os.environ, AGENT_HEAVY_HOLD_FILE=str(Path(tmp.name) / "heavy-hold.json"),
                           AGENT_ORCHESTRATOR_LOG=str(state / 'observations.jsonl'))
        quiet.start()
        self.addCleanup(quiet.stop)
        import ask_audit
        import quota_resume
        board = SimpleNamespace(read_plan=lambda path: ("", "", {"sections": self.sections}))
        for where, name, value in ((aud, "STATE", state), (aud, "LOG", state / "log.jsonl"), (aud, "CONFIG", Path(tmp.name) / "config"),
                                   (aud, "dashboards", lambda: board), (aud, "call", lambda text: (self.calls.append(text), self.answer)[1]),
                                   (ask_audit, "read_chats", lambda root, since, until: ([{"t": self.now - 60, "text": "remove it, then fix it"}], [])),
                                   (ask_audit, "workers", lambda until: [{"id": "w1", "state": "working", "t": 1, "text": "removes the old page"}]),
                                   (ask_audit, "pull_requests", lambda root, until: []), (ask_audit, "commits", lambda until: []),
                                   (ask_audit, "rows", lambda root, until: []), (quota_resume, "soft_stop", lambda runtime: self.full)):
            p = patch.object(where, name, value)
            p.start()
            self.addCleanup(p.stop)

    def steps(self, *states):
        self.sections = [{"id": f"s{i}", "title": f"step {i}", "status": s, "summary": "", "next": ""} for i, s in enumerate(states)]

    def tick(self, after=0):
        aud.tick(SimpleNamespace(root=str(self.root)), self.now + after, lambda root, scope, text: self.live and not self.sent.append((scope, text)))
        return len(self.calls)

    def test_three_new_steps_are_checked_once_before_they_start(self):
        self.steps("todo", "blocked", "doing")
        self.assertEqual(self.tick(), 0, "two steps that have not begun are no plan to order")
        self.steps("todo", "blocked", "todo")
        self.assertEqual((self.tick(), self.tick(1800)), (1, 1), "the same steps cost one look")
        self.assertIn("Moment: before", self.calls[0])
        for text in ("remove it, then fix it", "2. [blocked] step 1", "[w1] working: removes the old page"):
            self.assertIn(text, self.calls[0])
        scope, text = self.sent[0]
        self.assertEqual((scope, len(self.sent)), ("project", 1))
        self.assertIn("It holds nothing up", text)
        self.assertIn("1. premature, 1:", text)
        self.steps("todo", "blocked", "todo", "todo", "todo")
        self.assertEqual(self.tick(3600), 1, "two more are not enough")
        self.steps("todo", "blocked", "todo", "todo", "todo", "todo")
        self.assertEqual(self.tick(5400), 2)

    def test_an_open_row_that_leaves_the_plan_is_named_once_and_a_finished_one_is_not(self):
        self.steps("todo", "doing", "done")
        self.tick()
        self.sections = self.sections[1:2]
        self.assertEqual((self.tick(60), self.tick(120)), (0, 0), "no model is asked")
        (_, text), = self.sent
        self.assertIn("1 open row(s) left the plan without DONE: step 0.", text)
        self.sections = [dict(self.sections[0], id="renamed")]
        self.tick(180)
        self.assertEqual(len(self.sent), 1, "the same row under another id is still there")
        self.sections, aud_board = [], aud.dashboards()
        with patch.object(aud, "dashboards", lambda: SimpleNamespace(read_plan=lambda p: ('Decisions: step 1, "drop it"', "", {"sections": []}))):
            self.tick(240)
        self.assertEqual(len(self.sent), 1, "his words stand in the plan")

    def test_a_list_with_boxes_is_watched_too_and_one_that_is_deleted_is_named(self):
        plan = self.root / ".context/config-scope.md"
        plan.parent.mkdir(exist_ok=True)
        now = lambda text: (plan.write_text(text), os.utime(plan, (self.now, self.now)))
        now("- [ ] A | keep the lamp\n- [ ] B | paint the door\n- [ ] C | oil the hinge\n- [x] D | done\n")
        self.assertEqual((self.tick(), self.sent), (0, []))
        now("- [x] (abc1234) A | keep the lamp\n- [ ] C | oil the hinge\nDecisions: none\n")
        self.tick(60)
        self.assertIn("config-scope.md: 1 open row(s) left the plan without DONE: B | paint the door.", self.sent[-1][1])
        self.tick(120)
        self.assertEqual(len(self.sent), 1, "named once")
        plan.unlink()
        self.tick(180)
        self.assertIn("1 open row(s) left the plan without DONE: C | oil the hinge", self.sent[-1][1])
        self.tick(240)
        self.assertEqual((len(self.sent), len(self.calls)), (2, 0), "no model is asked")

    def test_what_github_and_the_plans_own_log_say_is_done_reaches_the_check(self):
        import ask_audit
        pr = lambda n, state, t, title: {"id": f"PR#{n}", "kind": "pr", "number": n, "state": state, "t": t, "text": f"{title}\nbody"}
        commits = [{"id": f"COMMIT {i}", "state": "on main", "t": self.now - i, "text": "x" * 240} for i in range(400)]  # crowds the rest out
        log = [f"- {i // 60:02}:{i % 60:02} note {i} " + "y" * 200 for i in range(400)] + ["- [x] 14:05 cleaned the branches of the theme repo", "- a loose remark"]
        board = SimpleNamespace(read_plan=lambda path: ("\n".join(log), "", {"sections": self.sections}))
        self.steps("todo", "todo", "todo")
        self.sections[0]["summary"] = "waits for #7"
        with patch.object(aud, "dashboards", lambda: board), patch.object(ask_audit, "commits", lambda until: commits), \
                patch.object(ask_audit, "read_chats", lambda *a: ([{"t": self.now - 60, "text": "merge https://github.com/o/r/pull/12"}], [])), \
                patch.object(ask_audit, "pull_requests", lambda root, until: [pr(12, "merged", 1, "old one"), pr(7, "closed, not merged", 2, "other"), pr(9, "open", 3, "unnamed")]):
            self.tick()
        text = self.calls[0]
        for want in ("[PR#12] merged: old one", "[PR#7] closed, not merged: other", "- [x] 14:05 cleaned the branches of the theme repo", "note 399 "):
            self.assertIn(want, text)
        for gone in ("[PR#9]", "a loose remark", "note 0 "):   # older than what fits, or no log line
            self.assertNotIn(gone, text)
        self.assertIn("a dated log line that covers it ends that finding", aud.role()["instructions"])

    def test_a_long_summary_that_fits_is_audited_whole_and_measured(self):
        self.steps('todo', 'todo', 'todo')
        summary = 'First line\n' + 'required evidence ' * 80
        self.sections[0]['summary'] = summary
        self.tick()
        self.assertIn(summary, self.calls[0])
        signals = [json.loads(line) for line in Path(os.environ['AGENT_ORCHESTRATOR_LOG']).read_text().splitlines()]
        row = next(row for row in signals if row['t'] == 'auditor-plan-input')
        self.assertTrue(row['long_summary'] and row['fits'] and row['whole_summaries'] and row['audited'])

    def test_twenty_large_steps_keep_the_audit_and_the_original_log_room(self):
        self.steps(*(['todo'] * 20))
        for i, section in enumerate(self.sections):
            section['summary'] = str(i).zfill(2) + 'x' * 3123
        full_log = '\n'.join(f'- 14:05 log {i} ' + 'y' * 220 for i in range(200))
        for content in ('', full_log):
            with self.subTest(full_log=bool(content)):
                self.calls.clear()
                board = SimpleNamespace(read_plan=lambda path: (content, '', {'sections': self.sections}))
                kept = dict(steps=[], end=self.now, text='', tries=0, waiting=[], error='')
                with patch.object(aud, 'dashboards', lambda: board):
                    aud.look(self.plan, self.root, kept, self.now, lambda *_: None)
                self.assertEqual(len(self.calls), 1)
                text = aud.rows()[-1]['texts']['plan']
                self.assertLessEqual(len(text), aud.CAP)
                if content:
                    self.assertIn(aud.plan_log(content), text)
                    self.assertIn("THE PLAN'S OWN LOG", text)
                self.assertIn('summary shortened; full text remains in the plan', text)
                counts = []
                for i, section in enumerate(self.sections):
                    line = next(line for line in text.splitlines() if line.startswith(f'{i + 1}. [todo] step {i}: '))
                    summary = line.partition(': ')[2].split(' [summary shortened;')[0]
                    self.assertGreaterEqual(len(summary), min(400, len(section['summary'])), f'step {i} lost main\'s visible prefix')
                    self.assertTrue(summary.startswith(section['summary'][:400]))
                    counts.append(len(summary))
                self.assertEqual(len(set(counts)), 1, 'long summaries share one common retained length')
                signals = [json.loads(line) for line in Path(os.environ['AGENT_ORCHESTRATOR_LOG']).read_text().splitlines()]
                row = [row for row in signals if row['t'] == 'auditor-plan-input'][-1]
                self.assertTrue(row['summary_shortened'] and row['floors_fit'] and row['audited'])
                self.assertEqual(row['min_shortened_summary_chars'], min(counts))
                self.assertGreaterEqual(row['min_shortened_summary_chars'], 400)
        self.assertFalse(any('skipped' in row for row in aud.rows()))

    def test_a_changed_plan_gets_one_look_at_the_end_of_the_day(self):
        self.steps("doing", "doing")
        self.tick()
        self.steps("done", "doing")
        self.assertEqual(self.tick(3600), 0)
        os.utime(self.plan, (self.now + 86000, self.now + 86000))
        self.assertEqual((self.tick(86401), self.tick(88000)), (1, 1))
        self.assertIn("Moment: the end", self.calls[0])
        self.assertEqual(self.tick(3 * 86400), 1, "an untouched plan costs nothing")

    def test_findings_wait_for_the_orchestrator_and_nobody_is_started(self):
        self.steps("todo", "todo", "todo")
        self.live = False
        self.tick()
        self.assertEqual(self.sent, [])
        self.live = True
        self.assertEqual(self.tick(1800), 1, "delivered later without a second look")
        self.assertEqual(len(self.sent), 1)
        self.tick(3600)
        self.assertEqual(len(self.sent), 1, "and once")

    def test_a_config_plan_with_nobody_live_starts_no_agent_and_shows_its_findings_as_waiting(self):
        import agent_roles
        (aud.CONFIG / ".context").mkdir(parents=True)
        (aud.CONFIG / ".context" / "main-plan.md").write_text("a plan")
        self.steps("todo", "todo", "todo")
        with patch.object(agent_roles, "find", return_value=None), patch.object(agent_roles, "start") as start, \
                patch.object(agent_roles, "profile_here", return_value=("personal", True)), \
                patch.object(agent_roles, "_one_at_a_time", return_value=nullcontext()):
            aud.tick(SimpleNamespace(root=str(aud.CONFIG)), self.now)
        start.assert_not_called()
        out = io.StringIO()
        with redirect_stdout(out):
            aud.report(SimpleNamespace(days=1))
        self.assertIn("1 finding message(s) waiting", out.getvalue())

    def test_a_mac_told_to_be_quiet_gets_no_check(self):
        self.steps("todo", "todo", "todo")
        Path(os.environ["AGENT_HEAVY_HOLD_FILE"]).write_text('{"quiet": true}')
        self.assertEqual(self.tick(), 0)
        Path(os.environ["AGENT_HEAVY_HOLD_FILE"]).unlink()
        self.assertEqual(self.tick(1800), 1)

    def test_a_call_runs_on_the_login_it_names_and_no_key_stands_in(self):
        seen = []

        def run(argv, **kw):
            seen.append(kw["env"])
            return SimpleNamespace(stdout='{"result": "{}"}')
        with patch.dict(os.environ, CLAUDE_CONFIG_DIR="/login/own", ANTHROPIC_API_KEY="k", CLAUDE_CODE_OAUTH_TOKEN="t"), patch.object(aud.subprocess, "run", run):
            for login in ("/login/home", "", None):
                aud.model("s", "t", "mechanic", **({} if login is None else {"login": login}))
        self.assertEqual([e.get("CLAUDE_CONFIG_DIR") for e in seen], ["/login/home", None, "/login/own"])
        self.assertFalse([e for e in seen[:2] if "ANTHROPIC_API_KEY" in e or "CLAUDE_CODE_OAUTH_TOKEN" in e])

    def test_a_check_that_could_not_run_shows_in_the_report_and_runs_later(self):
        self.steps("todo", "todo", "todo")
        self.full = ("week", 99, 1)
        self.assertEqual((self.tick(), self.tick(1800)), (0, 0))
        out = io.StringIO()
        with redirect_stdout(out):
            aud.report(SimpleNamespace(days=1))
        self.assertIn("1 SKIPPED", out.getvalue(), "once, not at every pass")
        self.assertIn("near its limit", out.getvalue())
        self.full = None
        self.assertEqual(self.tick(3600), 1)

    def test_no_answer_is_tried_three_times_and_then_called_skipped(self):
        self.steps("todo", "todo", "todo")
        self.answer = (None, {"error": "unreadable"})
        self.assertEqual([self.tick(i * 1800) for i in range(5)], [1, 2, 3, 3, 3])
        self.assertEqual(sum("skipped" in r for r in aud.rows()), 1)
        self.assertEqual(self.sent, [])

    def test_a_broken_plan_is_written_down_and_does_not_hide_the_next(self):
        (self.root / ".context" / "a-plan.md").write_text("broken")
        self.steps("todo", "todo", "todo")
        def read(path):
            if path.name == "a-plan.md":
                raise ValueError("no state block")
            return "", "", {"sections": self.sections}
        with patch.object(aud, "dashboards", lambda: SimpleNamespace(read_plan=read)):
            self.assertEqual((self.tick(), self.tick(1800)), (1, 1))
        self.assertEqual([r["plan"] for r in aud.rows() if "skipped" in r], ["a-plan.md"])


class CompletePlanText(unittest.TestCase):
    def test_common_length_preserves_summary_and_next_floors_including_markers(self):
        state = dict(sections=[dict(status='todo', title=f'Step {i}', summary='s' * 1000, next='n' * 1000) for i in range(20)])
        text = aud.plan_text(state, room=20_000)
        self.assertLessEqual(len(text), 20_000)
        for line in text.splitlines():
            summary, next_step = line.partition(': ')[2].split(' Next: ')
            self.assertGreaterEqual(len(summary.split(' [summary shortened;')[0]), 400)
            self.assertGreaterEqual(len(next_step.split(' [next shortened;')[0]), 300)
        self.assertEqual(aud.plan_text(state, room=100_000), aud.plan_text(state, room=None))

    def test_the_auditor_receives_whole_summaries_and_next_steps(self):
        summary = 'first line\n' + 'all required summary details ' * 100
        next_step = 'all required next steps ' * 100
        text = aud.plan_text({'sections': [{'status': 'todo', 'title': 'Check', 'summary': summary, 'next': next_step}]})
        self.assertIn(summary, text)
        self.assertIn(next_step, text)
        self.assertEqual(aud.plan_text({'sections': []}), '')


if __name__ == "__main__":
    unittest.main()
