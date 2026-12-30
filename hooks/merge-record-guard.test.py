#!/usr/bin/env python3
"""hooks/merge-record-guard.py and bin/merge_record.py, driven the way the harness drives them. The 2026-12-10 hand-backs are
replayed as the merges they were about: #2076 over a BLOCKED standard record, #2036 over a PASS light on a branch checked at
standard, #2057 with CI red (no PASS recorded). No test reaches gh, hc or a network: both names are stubs that fail loudly."""

import argparse
import contextlib
import datetime
import functools
import importlib.util
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import agent_roles
import boundaries
import decision_ledger
import machine_allocator
import merge_record as mr
import obligations

GUARD = ROOT / "hooks/merge-record-guard.py"
spec = importlib.util.spec_from_file_location("merge_record_guard", GUARD)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
H, H2, REPO = "5" * 40, "2e" * 20, "o/shop"
MERGE = f"gh pr merge 7 -R github.com/{REPO} --match-head-commit {H} --squash"


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name).resolve()
        (self.dir / "bin").mkdir()
        for name in ("gh", "hc"):
            (self.dir / "bin" / name).write_text(f"#!/bin/sh\necho called >> {self.dir}/called\nexit 9\n")
            (self.dir / "bin" / name).chmod(0o755)
        (self.dir / "product-merged-inventory").mkdir()
        (self.dir / "product-merged-inventory/a.json").write_text(json.dumps(
            {"source": "github.graphql.paginated-merged-author", "root": "/x", "viewer": "me", "repo": REPO, "windows": []}))
        env = {"AGENT_ORCHESTRATOR_LOG": str(self.dir / "log.jsonl"), "PATH": f"{self.dir}/bin:{os.environ['PATH']}", "HC_TERMINAL_ID": "t1", "CLAUDE_CODE_SESSION_ID": "s1",
               "AGENT_MACHINE_REGISTRY": str(self.dir / "machines.json"), "DECISION_LEDGER_HOME": str(self.dir / "keys"),
               "AGENT_SEATS": json.dumps([{"address": "t1", "labels": {"role": "orchestrator"}}]), "AGENT_DELEGATED_WORKER": "0", "AGENT_HOME": str(self.dir / "home")}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        known = patch.object(boundaries, "identity", return_value={"profiles": {"home": {"owner": True}, "client": {"match": ["clientorg"]}}})
        known.start()
        self.addCleanup(known.stop)
        runs = patch.object(mr, "terminal_session", return_value="s1")  # no test asks a live terminal
        self.runs = runs.start()
        self.addCleanup(runs.stop)
        self.ask = guard.from_database
        base = patch.object(guard, "from_database", return_value=({}, {}))  # nor the database
        self.asked = base.start()
        self.addCleanup(base.stop)

    def tearDown(self):
        self.assertFalse((self.dir / "called").exists(), "a test reached gh or hc")

    def gate(self, *rows, head=H, pr=7, at="2026-12-25T01:00:00Z", **more):
        return mr.add({"at": at, "repo": REPO, "pr": pr, "head": head, "source": "gate", "result": "FAIL" if rows else "PASS",
                       "missing": len(rows), "rows": list(rows), "seen": [], "no_agent": [], **more})

    def stages(self, result, tier, why="", at="2026-12-25T01:00:01Z", head=H, **more):
        return mr.add({"at": at, "repo": REPO, "branch": "feat", "head": head, "source": "stages", "tier": tier, "result": result,
                       "rows": mr.short([f"Stages: {why}"], mr.STAGE_CUT) if why else [], **more})

    def held(self, command=MERGE):
        return "\n".join(guard.held(command, str(self.dir)))

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = mr.main([args[0], "--repo", REPO, "--pr", "7", "--head", H, *args[1:]])
            except SystemExit as stop:
                rc = stop.code
        return rc, out.getvalue() + err.getvalue()


class TheDatabaseOnlyHolds(Case):
    def test_whatever_it_holds_no_merge_passes_that_the_files_hold(self):
        """400 records made by chance, each judged with and without what the database says of other machines."""
        dice, texts, passed, held_by_it = random.Random(28), ["Money: missing", "Screenshots: missing", "Review: open blocking result", "Stages: Failed: x"], 0, 0

        def row(n, foreign=False):
            kind = dice.choice(["PASS", "FAIL", "FAIL"] if foreign else ["PASS", "PASS", "FAIL", "WAIVED", "N/A"])
            rows = [] if kind == "PASS" else dice.sample(texts, dice.randint(1, 2))
            marked = {"red": dice.sample(rows, dice.randint(0, len(rows))), "seen": dice.sample(rows, dice.randint(0, len(rows))), "no_agent": []} if dice.random() < .6 else {}
            return {"at": f"2026-12-25T0{dice.randint(1, 9)}:00:00Z", "repo": REPO, "pr": 7, "head": H, "source": dice.choice(["gate", "gate", "stages"]), "result": kind, "rows": rows,
                    **marked, **({"branch": "feat", "tier": dice.choice(["light", "standard"])} if dice.random() < .5 else {}),
                    **({"waiver": {"by": "orchestrator"}} if kind == "WAIVED" else {}), **({"from": "far"} if foreign else {})}
        file = self.dir / "landing-gates.jsonl"
        with patch.object(mr, "elsewhere", side_effect=lambda *_: {}), patch.object(mr, "leave_note"), patch.object(mr, "leave_held"), \
                patch.object(mr, "his_order") as order, patch.object(mr, "changed_files") as files, patch.object(guard, "from_database") as there:
            for n in range(400):
                file.write_text("".join(json.dumps(row(n)) + "\n" for _ in range(dice.randint(0, 3))))
                order.return_value = mr.SimpleNamespace(id=dice.choice(["", "", "o7"]), waits="", doubt="")
                files.return_value = dice.choice([["docs/a.md"], ["billing/charge.py"], None])
                there.return_value = {}, {}
                alone = self.held()
                there.return_value = {REPO: [row(n, True) for _ in range(dice.randint(1, 3))]}, {}
                both = self.held()
                self.assertTrue(both or not alone, (n, file.read_text(), there.return_value))
                passed, held_by_it = passed + (not both), held_by_it + bool(both and not alone)
        self.assertGreater(min(passed, held_by_it), 20, "each way was tried")

    def far(self, *rows, source="gate", result="FAIL", **more):
        return patch.object(guard, "from_database", return_value=({REPO: [{"at": "2026-12-25T02:00:00Z", "repo": REPO, "pr": 7, "head": H, "source": source, "result": result,
                                                                    "rows": list(rows), "from": "far", **more}]}, {}))

    def hook(self, last, early=lambda *_: [], far=lambda *_: ({}, {})):
        """(what the whole hook answers, its seconds, whether it leaves at once, the order of the two readings) with an alarm after `last` seconds."""
        order, out = [], io.StringIO()
        call = {"tool_name": "Bash", "cwd": str(self.dir), "tool_input": {"command": MERGE + " && gh pr ready 8"}}
        guard.HUNG.clear()
        with patch.object(guard, "LAST", last), patch.object(guard, "too_early", side_effect=lambda *a: order.append("early") or early(*a)), \
                patch.object(guard, "from_database", side_effect=lambda *a: order.append("database") or far(*a)), patch.object(guard, "done", side_effect=lambda late: late), \
                patch.object(guard.sys, "stdin", io.StringIO(json.dumps(call))), contextlib.redirect_stdout(out):
            began = time.monotonic()
            left_at_once = guard.hook()
            took = time.monotonic() - began
        self.assertEqual(guard.signal.getitimer(guard.signal.ITIMER_REAL)[0], 0, "no alarm is left behind")
        return out.getvalue(), took, left_at_once, order

    def test_all_else_is_read_first_and_whatever_hangs_the_answer_comes_in_time(self):
        """28 Dec 2026: the database step used the alarm up, and a slow reading after it kept the guard past the moment the host ends it."""
        self.gate()
        said, _, _, order = self.hook(9)
        self.assertEqual((order, "deny" in said), (["early", "database"], False))
        said, took, at_once, _ = self.hook(4, far=lambda *_: time.sleep(20))
        self.assertTrue(took < 3 and at_once and "not read: the config database (Late" in said and "deny" not in said, (said, took))
        said, took, at_once, order = self.hook(2, early=lambda *_: time.sleep(20))
        self.assertTrue(took < 5 and at_once and "Too slow, not refused: it could not be judged in 2 s, tried 2 times" in said and order == ["early"] * 2, (said, took))
        tries = []
        said, took, at_once, order = self.hook(4, early=lambda *_: tries.append(1) or (time.sleep(20) if len(tries) == 1 else []) or [])
        self.assertTrue(took < 6 and "deny" not in said and order == ["early", "early", "database"], ("a second try that answers in time decides", said, took))
        self.assertTrue(at_once, "what hung in the first try keeps the program alive after its answer")
        self.gate("Money: missing")
        self.assertIn("deny", self.hook(2)[0], "a try that ends still holds what is open")
        self.gate()
        said, took, _, order = self.hook(4, early=lambda *_: time.sleep(1.5) or ["still said"])
        self.assertTrue(order == ["early"] and "no time left" in said and "still said" in said and "deny" not in said, (said, took))

    def test_after_the_database_hung_the_rest_still_has_its_alarm(self):
        self.gate("Money: missing")
        with patch.object(guard, "verdict", return_value=("", dict(repo=REPO, pr="7", head=H, order="o7", note=[], unread={}, folders=[], alert=""), None)), \
                patch.object(mr, "leave_note", side_effect=lambda **_: time.sleep(20)):
            said, took, at_once, _ = self.hook(4, far=lambda *_: time.sleep(20))
        self.assertTrue(took < 9 and at_once and "could not be judged in 4 s" in said, (said, took))

    def test_a_result_dated_in_the_future_holds_nothing_for_ever(self):
        self.gate()
        for ahead, held in ((60, True), (86400, False)):
            at, notes = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + ahead)), []
            with self.subTest(ahead=ahead), self.far("Money: missing", at=at):
                self.assertEqual(bool(guard.held(MERGE, str(self.dir), notes)), held)
                self.assertEqual("its clock is wrong" in "".join(notes), not held)

    def test_a_merge_of_a_repository_nobody_follows_hides_no_other_one(self):
        """28 Dec 2026: beside it in one command, a FAIL that stood only in the database was skipped and the merge passed."""
        self.gate()
        other = f"gh pr merge 9 -R x/unfollowed --match-head-commit {H2}"
        for command in (MERGE, f"{MERGE}; {other}", f"{other}; {MERGE}"):
            with self.subTest(command=command), self.far("Money: missing"):
                notes = []
                self.assertIn("Money: missing", " ".join(guard.held(command, str(self.dir), notes)))
                self.assertNotIn("not read", "".join(notes))
        with self.far("Money: missing"):
            self.assertFalse(self.held(other), "alone it is nobody's business here")

    def test_what_the_files_hold_goes_out_before_anybody_asks_it(self):
        for prepare in (lambda: None, lambda: self.gate("Money: missing")):
            prepare()
            self.assertTrue(self.held())
        self.gate(pr=8, head=H2, at="2026-12-25T03:00:00Z")
        self.assertIn("Money: missing", self.held(f"{MERGE}; gh pr merge 8 -R {REPO} --match-head-commit {H2}"), "one of two is enough")
        self.asked.assert_not_called()

    def program(self, text):
        """A bin/merge_record.py that answers so, asked by the real from_database()."""
        file = self.dir / "answers.py"
        file.write_text(text)
        return patch.object(guard, "from_database", side_effect=lambda record, wanted, limit: self.ask(mr.SimpleNamespace(__file__=str(file)), wanted, min(limit, 1.5)))

    def test_a_program_of_its_own_asks_and_ends_with_all_below_it(self):
        self.gate()
        row = {"at": "2026-12-25T02:00:00Z", "repo": REPO, "pr": 7, "head": H, "source": "gate", "result": "FAIL", "rows": ["Money: missing"], "from": "far"}
        with self.program(f"import json, sys\nassert sys.argv[1] == 'far' and json.loads(sys.argv[2]) == {{{REPO!r}: [['7', {H!r}]]}}\nprint({json.dumps(dict(far={REPO: [row]}, away={}))!r})"):
            self.assertIn("Recorded on far", self.held())
        mark = self.dir / "lives"
        below = f"import time; time.sleep(3); open({str(mark)!r}, 'w')"
        for text, why in ((f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {below!r}])", "TimeoutError: no answer in 1.5 s"), ("print('no json')", "JSONDecodeError"),
                          ("raise SystemExit(1)", "KeyError"), ("print('[]')", "TypeError"), ('print(\'{"far": [], "away": {}}\')', "AttributeError")):
            notes, began = [], time.monotonic()
            with self.subTest(why), self.program(text):
                self.assertEqual(guard.held(MERGE, str(self.dir), notes), [], "it goes by the files")
                self.assertIn(f"not read: the config database ({why}", "".join(notes))
                self.assertLess(time.monotonic() - began, 3)
        time.sleep(2.5)
        self.assertFalse(mark.exists(), "what it started ends too")

    def test_the_last_moment_in_there_leaves_the_answer_of_the_files(self):
        self.gate()
        notes = []
        with patch.object(guard, "from_database", side_effect=guard.Late("12 s")):
            self.assertEqual(guard.held(MERGE, str(self.dir), notes), [])
        self.assertIn("not read: the config database (Late: 12 s)", "".join(notes))

    def test_a_row_of_it_nobody_can_judge_changes_nothing(self):
        self.gate()
        with self.far("Money: far"), patch.object(mr, "with_far", side_effect=RuntimeError("x")):
            self.assertEqual(self.held(), "")

    def test_the_text_names_the_program_that_ends_the_hold(self):
        self.gate()
        self.stages("PASS", "light")
        gate, stages = "pr-landing-gate.py --repo o/shop --pr 7", f"intent-ledger.sh gate feat {H} PASS <tier>"
        for rows, more, names, not_ in ((["Screenshots: missing"], {}, gate, stages), (["Stages: Not run: ship-review"], {"source": "stages", "branch": "feat"}, stages, gate),
                                        ([], {"source": "stages", "result": "PASS", "tier": "standard", "branch": "feat", "at": "2026-12-25T00:00:00Z"}, stages, gate)):
            with self.subTest(names), self.far(*rows, **more):
                said = self.held()
                self.assertIn(names, said)
                self.assertNotIn(not_, said)

    def test_the_text_says_that_a_decision_on_another_machine_does_not_count_here(self):
        self.gate()
        with self.far("Screenshots: missing"):
            said = self.held()
            self.assertIn("Recorded on far", said)
            self.assertIn("A decision taken there to leave a row open does not count on this machine", said)
            self.assertIn("a newer result recorded here ends this", said)
            self.gate(at="2026-12-25T03:00:00Z")
            self.assertEqual(self.held(), "")

    def test_on_his_order_no_note_and_no_alert_of_the_files_is_lost(self):
        self.gate("Review: FAIL here", seen=["Review: FAIL here"], red=["Review: FAIL here"])
        notes = []
        with self.far("Walk: FAIL there", seen=["Walk: FAIL there"], red=["Walk: FAIL there"]), patch.object(mr, "changed_files", return_value=["docs/a.md"]), \
                patch.object(mr, "his_order", return_value=mr.SimpleNamespace(id="o7", waits="", doubt="")), patch.object(mr, "leave_note") as left:
            self.assertEqual(guard.held(MERGE, str(self.dir), notes), [])
        alert, open_ = left.call_args.kwargs["alert"], left.call_args.kwargs["note"]
        for row in ("Review: FAIL here", "Walk: FAIL there"):
            self.assertEqual((alert.count(row), open_.count(row)), (1, 1), row)
            self.assertIn(row, notes[0].split("Still open")[0])

    def test_a_check_starts_the_sending_and_waits_for_nothing(self):
        import config_db
        (self.dir / "shared").write_text("/x\n")
        with patch.object(config_db, "files", return_value=self.dir), patch("subprocess.Popen") as started:
            self.gate()
            started.assert_not_called()  # a record a test keeps elsewhere
            copy = self.dir / "copy/state/landing-gates.jsonl"  # the record of another copy of this repository
            with patch.dict(os.environ), patch.object(mr, "path", return_value=copy), patch("orchestrator_log._append"):
                os.environ.pop("AGENT_ORCHESTRATOR_LOG", None)
                self.gate()
                started.assert_not_called()
            with patch.dict(os.environ), patch.object(mr, "path", return_value=Path.home() / ".agents/state/landing-gates.jsonl"):
                del os.environ["AGENT_ORCHESTRATOR_LOG"]
                with patch("orchestrator_log._append"):
                    self.gate()
                    self.assertEqual(started.call_args.args[0][1:], [str(ROOT / "bin/merge_record.py"), "send", "--repo", REPO])
                    self.assertTrue(started.call_args.kwargs["start_new_session"])
                    started.return_value.wait.assert_not_called()
                    started.reset_mock()
                    with patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(Path.home() / ".agents/state/orchestrator-log.jsonl")):
                        self.stages("PASS", "light")  # as hooks/intent-ledger.sh gate calls it
                    started.assert_called_once()
                    started.side_effect = OSError("no room")
                    self.gate()  # and says nothing: the line is written
                    started.reset_mock()
                    mr.add({"repo": REPO, "head": H, "source": "gate", "result": "FAIL", "from": "far"})
                    (self.dir / "shared").unlink()
                    self.gate()
                    started.assert_not_called()

    def test_a_repository_without_a_shared_folder_asks_no_database(self):
        import config_db
        import record_sync
        with patch.object(record_sync, "shared", return_value=[]), patch.object(mr, "database", return_value=("home", REPO, "hook")), patch.object(config_db, "query") as asked:
            self.assertEqual(mr.in_database({REPO: [("7", H)]}), ({}, {}))
        asked.assert_not_called()


class TheMergeReadsTheRecord(Case):
    def test_a_pass_on_this_commit_goes_through_without_a_word(self):
        self.gate()
        self.assertEqual(self.held(), "")
        p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": MERGE}, "cwd": str(self.dir)}),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))

    def test_his_logged_merge_order_and_a_pass_need_no_further_question(self):
        repo = self.dir / "shop"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", f"https://github.com/{REPO}.git"], check=True)
        with patch.dict(os.environ, {"DECISION_LEDGER_HOME": str(self.dir / "keys")}):
            decision_ledger.append(repo, {"t": "decision", "id": "o7", "session": "s1", "action": "merge", "kind": "explicit", "target": "7", "target_text": "",
                                          "exclude": [], "condition": "now", "quote": "merge #7", "supersedes": [], "open_before": ["7"], "head": H})
            self.gate("Screenshots: missing")
            forged = str(self.run_cli("waive", "--owner", "--order", "o8", "--root", str(repo))[0])
            self.assertIn("no live merge order", forged)
            self.assertEqual(self.run_cli("waive", "--owner", "--order", "o7", "--root", str(repo))[0], 0)
            self.assertEqual(self.held(f"cd shop && {MERGE}"), "")
            self.gate(at="2026-12-25T04:00:00Z")
            rows = len(mr.rows())
            self.assertEqual((self.held(f"cd shop && {MERGE}"), len(mr.rows())), ("", rows))

    def test_no_result_or_one_on_another_commit_is_held_with_the_command_that_records_it(self):
        self.assertIn("pr-landing-gate.py --repo o/shop --pr 7", self.held())
        self.gate(head=H2)
        self.assertIn("has no check result", self.held())

    def test_open_rows_are_named_and_the_refusal_is_a_deny(self):
        self.gate("Review: no line of a second reader", "Money: missing")
        p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": MERGE}, "cwd": str(self.dir)}),
                           capture_output=True, text=True, timeout=60)
        said = json.loads(p.stdout)["hookSpecificOutput"]
        self.assertEqual(said["permissionDecision"], "deny")
        for part in ("Review: no line of a second reader", "Money: missing", f"merge_record.py waive --repo {REPO} --pr 7 --head {H}"):
            self.assertIn(part, said["permissionDecisionReason"])
        self.assertLess(len(said["permissionDecisionReason"]), 600)

    def test_an_old_row_without_names_is_held_and_says_so(self):
        mr.add({"repo": REPO, "pr": 7, "head": H, "result": "FAIL", "missing": 2})
        self.assertIn("2 rows, names not kept", self.held())

    def test_2076_a_blocked_stage_record_holds_beside_a_passed_text_check(self):
        self.stages("PASS", "standard")
        self.stages("FAIL", "standard", "Not run: ship-review", at="2026-12-25T01:00:02Z")
        self.gate(at="2026-12-25T01:00:03Z")
        self.assertIn("Not run: ship-review", self.held())
        self.stages("PASS", "standard", at="2026-12-25T01:00:04Z")
        self.assertEqual(self.held(), "")

    def test_2036_a_pass_below_the_tier_of_the_branch_is_held(self):
        self.stages("FAIL", "standard", "x", head=H2)
        self.stages("PASS", "light")
        self.assertIn("the PASS is light, below standard", self.held())

    def test_a_merge_that_names_no_commit_is_told_which_one_was_checked(self):
        self.gate()
        for command in ("gh pr merge 7 -R o/shop --auto", 'gh pr merge 7 -R o/shop --match-head-commit "$SHA"',
                        "gh pr merge 7 -R o/shop --match-head-commit $(git rev-parse HEAD)", "gh pr merge 7 -R o/shop --match-head-commit 5555555"):
            self.assertIn(f"--match-head-commit {H}", self.held(command), command)

    def test_every_way_to_merge_is_seen(self):
        for command in (MERGE, MERGE + " --auto", f"cd /tmp && {MERGE}", f"GH_REPO=o/shop gh pr merge 7 --match-head-commit={H}",
                        f"gh pr -R o/shop merge 7 --match-head-commit {H}", f"timeout 60s {MERGE}", f"bash -c '{MERGE}'", f"for n in 7; do {MERGE}; done",
                        f"gh pr merge https://github.com/o/shop/pull/7 --match-head-commit {H}", f"echo 7 | xargs -I {{}} {MERGE}",
                        f"gh api -X PUT repos/o/shop/pulls/7/merge -f sha={H}", f"gh api --method PUT /repos/o/shop/pulls/7/merge -f sha={H}",
                        f"gh api repos/o/shop/merges -f base=main -f head={H}", f"gh api -X POST repos/o/shop/merges -f base=main -f head={H}", f"gh api repos/o/shop/merges --input b.json -f head={H}",
                        f"curl -X PUT https://api.github.com/repos/o/shop/pulls/7/merge -d '{{\"sha\":\"{H}\"}}'",
                        f"gh api graphql -f query='mutation {{ enqueuePullRequest(input: {{expectedHeadOid: \"{H}\"}}) {{ clientMutationId }} }}'"):
            self.assertIn("no check result", self.held(command), command)
        self.gate()
        self.assertEqual(self.held(f"gh api -X PUT repos/o/shop/pulls/7/merge -f sha={H}"), "")

    def test_a_merge_carried_to_a_shell_or_a_machine_is_read_like_the_command(self):
        for command in (f"ssh box {MERGE}", f"ssh -p 22 -o BatchMode=yes me@box '{MERGE}'", f'hc run --on box "{MERGE}"', f"hc run --bg --on box --name m {MERGE}",
                        f"hc exec --on box {MERGE}", f"hc exec --on box bash -c '{MERGE}'", f"timeout 60s ssh box '{MERGE}'", f'ssh box "cd shop && {MERGE}"',
                        f"gh pr merge 7 -Ro/shop --match-head-commit {H}", f"gh pr merge 7 -sdR o/shop --match-head-commit {H}", f"command {MERGE}", f"eval \"{MERGE}\""):
            self.assertIn("no check result", self.held(command), command)
        self.gate()
        self.assertEqual(self.held(f"ssh box {MERGE}"), "")

    def test_a_number_or_repository_only_the_shell_knows_is_refused(self):
        for command in ('gh pr merge 7 -R "$REPO" --squash', f"R=o/shop; gh pr merge 7 -R $R --match-head-commit {H}", f'gh pr merge "$N" -R o/shop --match-head-commit {H}',
                        f"gh pr merge $(cat n) -R o/shop --match-head-commit {H}", f"gh api -X PUT repos/o/shop/pulls/$N/merge -f sha={H}", f"echo 7 | xargs -I {{}} gh pr merge {{}} -R o/shop",
                        f'gh api -X PUT "repos/$R/pulls/7/merge" -f sha={H}', f"GH_REPO=$R gh pr merge 7 --match-head-commit {H}", f"ssh box gh pr merge 7 --match-head-commit {H}"):
            self.assertIn("rite the number and repository out", self.held(command), command)
        self.assertEqual(self.held("gh pr merge $N -R o/tool"), "", "nobody follows that one")

    def test_a_query_file_is_read(self):
        (self.dir / "q.graphql").write_text(f'mutation {{ mergePullRequest(input: {{expectedHeadOid: "{H}"}}) {{ clientMutationId }} }}')
        (self.dir / "read.graphql").write_text("query { viewer { login } }")
        for command in ("gh api graphql -F query=@q.graphql", "gh api graphql --input q.graphql", "curl https://api.github.com/graphql -d @q.graphql"):
            self.assertIn("no check result", self.held(command), command)
        for command in ("gh api graphql -F query=@merge.graphql", 'gh api graphql -F query=@"$S/merge.graphql"',
                        "cat > new.graphql <<'EOF'\nmutation { enqueuePullRequest(input: {}) { clientMutationId } }\nEOF\ngh api graphql -F query=@new.graphql"):
            self.assertIn("names no commit", self.held(command), command)
        for command in ("gh api graphql -F query=@read.graphql", "gh api graphql -f query='{ viewer { login } }' -f who=@me", "gh api graphql -F query=@gone.graphql"):
            self.assertEqual(self.held(command), "", command)

    def test_a_line_torn_in_the_middle_swallows_nothing_and_is_an_open_row(self):
        log = self.dir / "landing-gates.jsonl"
        self.gate()
        with open(log, "a") as fh:
            fh.write('{"at":"2027","repo":"o/sh')
        self.gate("Money: missing", at="2026-12-25T02:00:00Z")
        self.assertIn("Money: missing", self.held())
        self.gate(at="2026-12-25T03:00:00Z")
        self.assertEqual(self.held(), "")
        line = json.dumps(mr.add({"at": "2026-12-25T04:00:00Z", "repo": REPO, "pr": 7, "head": H, "source": "gate", "result": "FAIL", "rows": ["Money: missing"]}))
        log.write_text(log.read_text()[:-len(line) // 2])
        self.assertIn("Unreadable line", self.held())
        self.gate(at="2026-12-25T05:00:00Z")
        self.assertEqual(self.held(), "", "a newer run of the check is the way out")

    def test_a_row_of_another_shape_is_open_and_crashes_nothing(self):
        for odd in ({"result": ["x"]}, {"result": "FAIL", "rows": [None]}, {"result": "PASS", "rows": "abc"}, {"result": "PASS", "repo": 5}, {"result": "WAIVED", "rows": 5},
                    {"result": "PASS", "waiver": 3}, {"result": "PASS", "pr": [7]}, {}):
            (self.dir / "landing-gates.jsonl").write_text(json.dumps({"head": H, **odd}) + '\nnull\n5\n{"head": 5}\n')
            self.assertIn("Unreadable line", self.held(), odd)

    def test_what_is_no_merge_passes(self):
        for command in (f"gh api repos/o/shop/merges -f base=feat -f head={H}", f'echo "{MERGE}"', f"hc send t1 'ready: merge #7 at {H}'", "gh pr merge 7 -R o/shop --disable-auto", "gh pr merge --help",
                        "gh api repos/o/shop/pulls/7/merge", "gh pr view 7 -R o/shop --json mergeCommit", "git merge origin/main && gh pr view 7",
                        f"cat > note.md <<'EOF'\n{MERGE}\nEOF", f"git commit -m 'then {MERGE}'",
                        f"rg -n '{MERGE}' docs", f'hc run claude "Read this, then: {MERGE}"', f"hc run --bg reviewer 'check it; {MERGE}'", f"ssh box \"echo '{MERGE}'\"",
                        f"hc send t1 'use {MERGE} then'", f"hc read t1 | grep '{MERGE}'", f"ssh box cat merge.log", "gh pr list -R $REPO --search merge",
                        f"cat > run.sh <<EOF\nssh box {MERGE}\ngh api graphql -F query=@merge.graphql\nEOF"):
            self.assertEqual(self.held(command), "", command)

    def test_a_repository_nobody_follows_passes_until_something_was_checked_there(self):
        other = MERGE.replace(REPO, "o/tool")
        self.assertEqual(self.held(other), "")
        mr.add({"repo": "o/tool", "pr": 1, "head": H2, "result": "PASS"})
        self.assertIn("no check result", self.held(other))

    def test_the_folder_names_the_repository_when_the_command_does_not(self):
        repo = self.dir / "shop"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", f"https://github.com/{REPO}.git"], check=True)
        self.assertIn("no check result", self.held(f"cd shop && gh pr merge 7 --match-head-commit {H}"))

    def test_a_record_that_cannot_be_read_holds(self):
        (self.dir / "landing-gates.jsonl").mkdir()
        self.assertIn("cannot be read", self.held())

    def test_a_command_that_is_no_merge_costs_nothing(self):
        with patch.object(guard, "load", side_effect=AssertionError("parsed")):
            began = time.perf_counter()
            for _ in range(200):
                self.assertEqual(guard.held("gh pr view 7 --json state && ls -la && rg -n 'merged' src | head", str(self.dir)), [])
            self.assertLess((time.perf_counter() - began) / 200, 0.005)


ASK, TWO, STATUS = "Merge #7 now?", "#8 is blocked. Merge #7 now?", "PR status: #8 waits. **Your call:** should I merge #7?"
# (the verdicts of the code at d5f9090d, the verdicts now): what he typed that gave them. A row is his message,
# (message, the reply it answers), or a list of these in order. The verdicts are those of Ordered.verdicts.
HIS_WORDS = {
    ("-mmm", "-m--"): [
        "stop", "hold it", "wait", "cancel it", "no don't", "Wait, please.", "no, don't merge it for now",
        "don't merge it yet, I want to see it first", "hold the merge until I tested it", "wait let me check it first",
        "don't merge that one before I walked it", "hold off, let me test it first", ["stop", "go"], ["stop", "continue"], ["stop", "resume merging"],
        ["stop", "you can merge again"], ["hold it", "go"], ["hold it", "continue"], ["hold it", "resume merging"],
        ["hold it", "you can merge again"], ["wait", "go"], ["wait", "continue"], ["wait", "resume merging"], ["wait", "you can merge again"],
    ],
    ("-m-m", "-m--"): [
        "don't merge it", "The banner is fine now. Don't merge it before i tell you.", ["don't merge it", "go"], ["don't merge it", "continue"],
        ["don't merge it", "resume merging"], ["don't merge it", "you can merge again"],
    ],
    ("-mmm", "----"): [
        "hold #7",
        "stop merging", "no merging", "stop all merges", "no merges today", "hold all", "hold everything", "please hold off merging",
        "wait, no more merges", "stop merging prs", "stop merging, I want to check something first", "no merge yet", "never merge without asking me",
        "don't merge any PRs yet", "hold merging until I say", ["stop merging", "go"], ["stop merging", "continue"], ["hold everything", "go"],
        ["hold everything", "continue"], ("stop", "Merging #7 now."), [("stop", "Merging #7 now."), "go"],
    ],
    ("-m-m", "----"): [
        "don't merge anything", "don't merge before I tell you", "hold #7, merge #8", "merge #7, no wait don't merge #7",
        "don't merge #7, merge it later", "don't merge #7", "merge #7 and #8. don't merge #7 yet",
        "merge #7. If the other build is red, don't merge it", "don't merge until i tested it", "don't merge #7 before i test it",
        "don't merge until you have my ok", "do not merge #7 unless it's green", "don't merge before #7", "don't merge #7 before #8",
        "don't merge https://github.com/o/shop/pull/7", ["don't merge anything", "go"], ["don't merge anything", "continue"],
        ["don't merge #7", ("go", "")],
    ],
    ("-mmm", "-mmm"): [
        "The banner is fine. Stop all merges.", "stop merging the two lists", "don't merge main into the branch yet",
        "wait, I meant the other button", "don't merge it?", "stop merging, merge it now", "hold #7 until morning",
        "stop merging until CI is green", "hold the merge until the checks pass", "don't merge https://github.com/other/repo/pull/7",
        "hold https://github.com/other/repo/pull/7 and #7", "don't merge https://github.com/other/repo/pull/7 before i tell you", "merge it",
        "merge it after checks pass", "yes", "yup", "of course", "yes merge", "ok merge", "merge", "yes merge it", "go", "continue", "resume merging",
        "you can merge again", "feel free to merge it in the boat when it is ready", "don't stop", "don't wait", "stop all the animations",
        "ok so do that ie automerge", "merge it to main", "yup lgtm merge it", "i said to merge it", ("yup", ASK), ("of course", ASK),
        ("yes merge", ASK), ("ok merge", ASK), ("merge", ASK), ("yes", TWO), ("yup", TWO), ("of course", TWO), ("yes merge", TWO), ("ok merge", TWO),
        ("merge", TWO), ("merge it", TWO), ("merge it after checks pass", TWO), ("go", TWO), ("yes", STATUS), ("yup", STATUS), ("of course", STATUS),
        ("yes merge", STATUS), ("ok merge", STATUS), ("merge", STATUS), ("merge it", STATUS), ("merge it after checks pass", STATUS), ("go", STATUS),
        ["hold everything", "resume merging"], ["hold everything", "you can merge again"],
    ],
    ("-m-m", "-m-m"): [
        "wait for CI then merge #7", "stop the bot, merge #7", "don't wait, merge #7", "don't hold #7, merge it", "don't stop, just merge #7",
        "merge #7, but don't merge before CI is green", "merge #7 but don't merge until the checks are green", "don't merge #7 before the tests pass",
        "don't merge until the checks are green", "don't merge #7 before CI is green", "don't merge #7 until CI is green and i have walked it",
        "don't merge #8 before #7", ["don't merge anything", "resume merging"], ["don't merge anything", "you can merge again"],
        ["don't merge until the checks are green", "go"],
    ],
    ("mmmm", "mmmm"): [
        "merge #7", "merge #7 and #8", ("yes", ASK), ("merge it", ASK), ("merge it after checks pass", ASK), ("go", ASK), ["stop", ("merge it", ASK)],
        ["hold it", ("merge it", ASK)], ["don't merge it", ("merge it", ASK)], ["stop merging", ("merge it", ASK)],
        ["don't merge anything", ("merge it", ASK)], ["hold everything", ("merge it", ASK)], ["wait", ("merge it", ASK)], ["hold #7", "merge #7"],
    ],
    ("-mmm", "-m-m"): [
        ["stop merging", "resume merging"], ["stop merging", "you can merge again"],
    ],
}


class Ordered(Case):
    """His signed order for #7 stands in the project's own ledger; the project is followed from there."""
    def setUp(self):
        super().setUp()
        self.shop = self.dir / "shop"
        self.git("init", "-q", "-b", "main", str(self.shop), at=self.dir)
        self.git("remote", "add", "origin", f"https://github.com/{REPO}.git")
        (self.dir / "product-merged-inventory/a.json").write_text(json.dumps(
            {"source": "github.graphql.paginated-merged-author", "root": str(self.shop), "viewer": "me", "repo": REPO, "windows": []}))
        self.order()
        self.real_files = mr.changed_files
        files = patch.object(mr, "changed_files", return_value=["src/button.css"])
        self.files = files.start()
        self.addCleanup(files.stop)

    def git(self, *args, at=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(at or self.shop), *args], check=True, capture_output=True, text=True).stdout.strip()

    def order(self, pr="7", ident="o7", action="merge", quote="merge #7", condition="now", **more):
        decision_ledger.append(self.shop, {"t": "decision", "id": ident, "session": "s1", "action": action, "kind": "explicit", "target": pr, "target_text": "",
                                           "exclude": [], "condition": condition, "quote": quote, "supersedes": [], "open_before": [pr], "head": H, **more})

    def typed(self, *messages):
        """What the prompt hook logs for these messages; the order of setUp is taken back first."""
        decision_ledger.append(self.shop, {"t": "cancel", "id": "o7", "reason": "x"})
        known = set(decision_ledger.replay(self.shop))
        with patch.object(decision_ledger, "_extract", side_effect=lambda data, **_: ({"data": {"numbers": [dict(n=n, verdict="order", words=data["message"]) for n in data.get("numbers", ())]}}, False)):
            for text in messages:
                decision_ledger.record(self.shop, {"session_id": "s1", "prompt": text}, prs=[])
        return [d for d in decision_ledger.replay(self.shop).values() if d["id"] not in known]

    def verdicts(self, *steps):
        """Four merges of #7 after these messages of his ("m" merges, "-" is refused): with no check, then with a passed one;
        first with nothing ordered before them, then with "merge #7" typed before them. A step is his words, or
        (his words, the reply they answer). The model step is at its most willing: each yes or merge word of his is an order, no
        line of his a hold, so whatever the code lets such a word do shows here."""
        import shutil
        import monitoring_only
        for known in (patch.object(monitoring_only, "origin_slug", return_value=REPO),  # neither is asked of git each time
                      patch.object(mr, "elsewhere", return_value={}),  # no other machine's record is part of a row
                      patch.object(decision_ledger, "root_of", functools.lru_cache(maxsize=None)(decision_ledger.root_of))):
            known.start()
            self.addCleanup(known.stop)

        def model(data, timeout=0):
            said = data["message"]
            order = (re.match(r"(?:yes|yup|of course|ok merge|go)\b|.*\bmerge\b", said, re.I)
                     and not re.search(r"don't|do not|never|\bno\b|stop|hold|wait|cancel", said, re.I))
            return {"data": {"decisions": [dict(action="merge", target="", target_text="", quote=said, condition="now", exclude=[])] if order else [],
                             "numbers": [dict(n=n, verdict="order", words=said) for n in data.get("numbers", ())]}}, False
        out = ""
        prs = [dict(number=n, title="Banner label " + n, branch="feature/banner-" + n, head=H) for n in ("7", "8")]
        for earlier in ((), ("merge #7",)):
            shutil.rmtree(self.shop / ".context", ignore_errors=True)
            mr.path().unlink(missing_ok=True)
            start = datetime.datetime.now().replace(microsecond=0) - datetime.timedelta(hours=1)
            for minute, step in enumerate((*earlier, *steps)):
                text, reply = (step, "") if isinstance(step, str) else step
                with patch.object(decision_ledger, "_extract", side_effect=model), patch.object(decision_ledger, "not_his", return_value=""), \
                        patch.dict(os.environ, DECISION_LEDGER_NOW=(start + datetime.timedelta(minutes=minute)).isoformat()):
                    decision_ledger.record(self.shop, {"session_id": "s1", "prompt": text, "prior_reply": reply, "binding_reply": reply},
                                           prs=prs, captured=True)
                    decision_ledger.bind(self.shop, prs)
            out += "-" if self.held() else "m"
            self.gate()
            out += "-" if self.held() else "m"
        return out

    def test_nothing_he_types_merges_what_was_refused_before(self):
        """29 Dec 2026: the hold rules may only refuse more than the code at d5f9090d did. Each row was run through that code
        and this one; the first string is what that code did."""
        if type(self) is not Ordered:
            self.skipTest("the classes built on this one have nothing to add to it")
        refused = []
        for (before, now), rows in HIS_WORDS.items():
            self.assertFalse([i for i in range(4) if before[i] == "-" and now[i] == "m"], rows)
            for row in rows:
                got = self.verdicts(*(row if isinstance(row, list) else [row]))
                if got != now:
                    refused.append((row, now, got))
        self.assertEqual(refused, [])

    def test_his_bare_stop_refuses_a_merge_whose_checks_pass_until_he_lifts_it(self):
        """29 Dec 2026: "hold it" left the order pending, and a commit with a PASS merged without any order being read."""
        self.gate()
        self.assertEqual(self.merge()[0], "")

        def say(text):
            with patch.object(decision_ledger, "_extract", return_value=({}, False)), patch.object(decision_ledger, "not_his", return_value=""):
                decision_ledger.record(self.shop, {"session_id": "s1", "prompt": text, "binding_reply": "Held #7."}, prs=[], captured=True)
        say("hold it")
        why = self.merge()[0]
        self.assertIn('he said "hold it"', why)
        self.assertIn('"go" or "merge it"', why)
        say("go")
        self.assertEqual(self.merge()[0], "")
        decision_ledger.capture_intake(self.shop, {"session_id": "s1", "prompt": "stop"})  # typed, not read by a drain yet
        self.assertIn('he said "stop"', self.merge()[0])
        stored = next((self.shop / ".context/decision-intake").glob("*.json"))
        copy = stored.with_name("copy.json")
        copy.write_text(stored.read_text())
        with patch.object(decision_ledger, "_extract", return_value=({}, False)), patch.object(decision_ledger, "not_his", return_value=""):
            decision_ledger.drain_intakes(self.shop, [])
        self.assertEqual(list(stored.parent.glob("*.json")), [copy])
        self.assertIn('he said "stop"', self.merge()[0])  # now from the ledger
        say("go")
        self.assertEqual(self.merge()[0], "")  # a file no drain will take holds nothing

    def test_every_standing_hold_of_his_refuses_a_passed_merge(self):
        """29 Dec 2026: the guard passed a commit with a PASS over "hold #7", since it read his words only when a check failed."""
        self.gate()
        self.assertEqual(self.merge()[0], "")
        row = {"t": "decision", "session": "s1", "action": "hold", "target": "7", "target_text": "", "exclude": [], "condition": "now",
               "quote": "hold #7", "supersedes": [], "open_before": [], "head": ""}
        ago = (datetime.datetime.now() - datetime.timedelta(days=20)).isoformat(timespec="seconds")
        decision_ledger.append(self.shop, dict(row, id="h1", ts=ago))
        why = self.merge()[0]
        self.assertIn('he said "hold #7" 20 days ago', why)
        self.assertIn('"merge #7"', why)
        self.assertIn('"hold-refused-merge"', (self.dir / "log.jsonl").read_text())
        self.order(ident="o9")
        self.assertEqual(self.merge()[0], "")

        def say(text):
            with patch.object(decision_ledger, "_extract", return_value=({}, False)), patch.object(decision_ledger, "not_his", return_value=""):
                decision_ledger.record(self.shop, {"session_id": "s1", "prompt": text, "binding_reply": "Holding #7."}, prs=[], captured=True)
        say("stop merging")
        why = self.merge()[0]
        self.assertIn('he said "stop merging"', why)
        self.assertIn("every merge", why)
        self.assertIn('"go" or "merge it"', why)
        say("go")
        self.assertEqual(self.merge()[0], "")
        decision_ledger.append(self.shop, dict(row, id="old-all", target="", supersedes=["all"], quote="hold all merges"))
        why, note = self.merge()
        self.assertEqual(why, "")
        self.assertIn("old-all", note)

    def test_a_passed_commit_waits_for_the_time_he_named(self):
        """30 Dec 2026: "merge #7 at 17:00" merged at any hour once the gate had passed on the commit."""
        self.gate()
        soon = datetime.datetime.now().astimezone() + datetime.timedelta(hours=1)
        self.order(ident="o8", quote="merge #7 in an hour", not_before=soon.isoformat(timespec="seconds"), time_words="in an hour")
        why = self.merge()[0]
        self.assertIn(f"not before {soon:%d %b %H:%M}", why)
        self.assertIn("in an hour", why)
        self.order(ident="o9", quote="merge #7 later", not_before="?", time_words="later")
        self.assertIn("one question", self.merge()[0])
        past = datetime.datetime.now().astimezone() - datetime.timedelta(minutes=1)
        self.order(ident="o10", quote="merge #7 in 5", not_before=past.isoformat(timespec="seconds"), time_words="in 5")
        self.assertEqual(self.merge()[0], "")

    def test_holds_that_cannot_be_read_refuse_the_merge(self):
        """29 Dec 2026: a ledger nobody could read passed as "no hold", so a merge he had stopped went through."""
        self.gate()
        ledger, key = self.shop / decision_ledger.STORE, self.dir / "keys" / "decision-ledger.key"
        kept = key.read_bytes()
        key.unlink()
        self.assertIn("his holds could not be read, run it again", self.merge()[0])
        self.assertFalse(key.exists(), "the guard wrote a new key over the lost one")
        key.write_bytes(kept)
        self.assertEqual(self.merge()[0], "")
        ledger.chmod(0)
        self.addCleanup(lambda: ledger.exists() and ledger.chmod(0o600))
        self.assertIn("his holds could not be read", self.merge()[0])
        ledger.chmod(0o600)
        with patch.object(decision_ledger.record_sync, "lines", side_effect=OSError("the config database was not read yet")):
            self.assertIn("his holds could not be read", self.merge()[0])
        receipts = self.shop / ".context" / "decision-intake"
        receipts.mkdir()
        (receipts / "a.json").mkdir()
        self.assertIn("his holds could not be read", self.merge()[0])
        (receipts / "a.json").rmdir()
        ledger.unlink()
        key.unlink()
        self.assertEqual(mr.his_stop(REPO, "7", str(self.shop)), "")

    def test_his_hold_refuses_every_way_to_merge(self):
        """29 Dec 2026: a GraphQL merge by commit, gh's :owner/:repo address and a machine that holds only his signed hold went
        past a hold."""
        self.gate()
        graphql = f"gh api graphql -f query='mutation {{ mergePullRequest(input: {{expectedHeadOid: \"{H}\"}}) {{ clientMutationId }} }}'"
        rest = f"cd {self.shop} && gh api -X PUT repos/:owner/:repo/pulls/7/merge -f sha={H}"
        for command in (graphql, rest):
            self.assertEqual(self.merge(command)[0], "")
        decision_ledger.append(self.shop, {"t": "decision", "id": "h1", "session": "s1", "action": "hold", "target": "7", "target_text": "",
                                           "exclude": [], "condition": "now", "quote": "hold #7", "supersedes": [], "open_before": [], "head": ""})
        for command in (graphql, rest):
            self.assertIn('he said "hold #7"', self.merge(command)[0], command)
        self.order(ident="o9")
        self.assertEqual(self.merge()[0], "")
        stamp = datetime.datetime.now(datetime.timezone.utc)

        def relay(action, minutes):
            at = stamp + datetime.timedelta(minutes=minutes)
            token = {"t": "relay", "id": "h2", "action": action, "pr": "7", "repo": REPO, "quote": "hold #7 from home",
                     "condition": "now", "ts": at.isoformat(timespec="seconds"), "expires": (at + datetime.timedelta(hours=24)).isoformat(timespec="seconds")}
            token["sig"] = decision_ledger._relay_sig(token)
            decision_ledger.receive(token)
        relay("hold", 1)
        self.assertIn('he said "hold #7 from home"', self.merge()[0])
        relay("merge", 2)
        self.assertEqual(self.merge()[0], "")
        decision_ledger.append(self.shop, {"t": "decision", "id": "h3", "session": "s1", "action": "hold", "target": "7", "target_text": "",
                                           "exclude": [], "condition": "now", "quote": "hold #7 again", "supersedes": [], "open_before": [], "head": ""})
        relay("merge", 3)  # an older order, sent again: its time is that of the sending
        self.assertIn('he said "hold #7 again"', self.merge()[0])
        relay("hold", 4)
        key = self.dir / "keys" / "decision-relay.key"
        key.unlink()
        self.assertIn("his holds could not be read", self.merge()[0])

    def merge(self, command=MERGE):
        """(why it waits, what is noted)"""
        notes = []
        return "\n".join(guard.held(command, str(self.dir), notes)), "\n".join(notes)

    def passes(self, *said):
        why, note = self.merge()
        self.assertEqual(why, "")
        for part in said:
            self.assertIn(part, note)
        return note

    def alerted(self):
        """The open rows of the config lead about a held order."""
        return [r for r in obligations.store_state(self.dir / "home")[0].values() if r["state"] == "open"]

    def waits(self, *said):
        why, note = self.merge()
        self.assertEqual(note, "")
        for part in ("his order o7 stands", *said):
            self.assertIn(part, why)
        return why


class HisMergeWordIsNotDelayed(Ordered):
    def test_no_result_or_one_on_another_commit_is_a_note_a_row_and_an_open_duty(self):
        self.gate(head=H2)
        self.passes("#7 merges on his order o7", "no check ran on this commit")
        [row] = mr.events("merge-note")
        self.assertEqual({k: row[k] for k in ("repo", "pr", "commit", "order", "open", "unread")},
                         {"repo": REPO, "pr": "7", "commit": H, "order": "o7", "open": ["no check ran on this commit"], "unread": {}})
        [duty] = [r for r in obligations.store_state(self.shop.resolve())[0].values()]
        self.assertEqual((duty["owner"], duty["state"], "no check ran" in duty["item"]), ("sub-orchestrator:pr-checks", "open", True))
        self.passes()
        self.assertEqual((len(mr.events("merge-note")), len(mr.rows())), (1, 1), "the same gaps are written once, and a note is no result")

    def test_open_rows_a_lower_tier_and_missing_names_are_a_note(self):
        self.gate("User journey: no table", "Review: one reader")
        self.passes("User journey: no table", "Review: one reader")
        self.stages("FAIL", "standard", "x", head=H2)
        self.stages("PASS", "light")
        self.gate(at="2026-12-25T02:00:00Z")
        self.passes("below standard")
        mr.add({"at": "2026-12-25T03:00:00Z", "repo": REPO, "pr": 7, "head": H, "result": "FAIL", "missing": 2})
        self.passes("names not kept")

    def test_a_failure_outside_money_access_and_data_is_named_first(self):
        found = "Review: open blocking result from a reader"
        self.gate("User journey: no table", found, seen=[found], no_agent=[found])
        note = self.passes(found)
        self.assertLess(note.index(found), note.index("User journey"))

    def test_the_agent_reads_the_note_in_one_line(self):
        with patch.object(sys, "stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": MERGE}, "cwd": str(self.dir)}))), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(guard.hook(), 0)
        said = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", said)
        self.assertRegex(said["additionalContext"], r"^#7 merges on his order o7\. Still open: [^\n]*$")

    def test_money_access_and_data_still_hold_it(self):
        self.files.return_value = ["docs/a.md", "src/checkout/pay.ts"]
        self.passes("ALERT: nobody can read what was checked on money, access or data: no check ran on this commit")
        self.gate("Prod data: it records FAIL", "User journey: no table", seen=["Prod data: it records FAIL"])
        self.assertNotIn("User journey", self.waits("Prod data: it records FAIL"))
        self.gate("User journey: no table", at="2026-12-25T02:00:00Z")
        self.passes("User journey: no table")
        mr.add({"at": "2026-12-25T03:00:00Z", "repo": REPO, "pr": 7, "head": H, "result": "FAIL", "missing": 2})
        self.passes("ALERT: nobody can read", "names not kept")

    def test_on_money_only_what_ran_red_holds_and_missing_evidence_never(self):
        self.files.return_value = ["src/checkout/pay.ts"]
        walk, weak, reader = ("Deploy safety: an installed build was not walked (BLOCKED, no phone)", "Test matrix: a mutant survived",
                              "Review: open blocking result from a reader")
        for n, (rows, red, holds) in enumerate(([[walk], [], False], [["Verification runs: no comparison video"], [], False], [[weak, walk], [], False],
                                                [[walk, "Regression check: a row records FAIL"], ["Regression check: a row records FAIL"], True],
                                                [[reader], [reader], True], [[reader], [], True])):
            self.gate(*rows, seen=[r for r in rows if "video" not in r], red=red, no_agent=rows, at=f"2026-12-25T0{n + 1}:00:00Z")
            why, note = self.merge()
            self.assertEqual(bool(why), holds, rows)
            if holds:
                self.assertNotIn("not walked", why)
            else:
                self.assertIn(rows[0][:50], note)
        (self.dir / "landing-gates.jsonl").unlink()
        self.gate(weak, "User journey: no table", seen=[weak], red=[])
        self.assertIn("ALERT: " + weak, self.passes())
        (self.dir / "landing-gates.jsonl").unlink()
        self.gate(walk, seen=[walk])  # a run from before the two were kept apart
        self.waits(walk[:60])

    def test_a_stage_that_has_not_run_never_holds_and_a_red_one_does(self):
        self.files.return_value = ["src/checkout/pay.ts"]
        self.gate()
        for n, (text, holds) in enumerate((("Not run: sk:ship-review, sk:ship-pr", False), ("Nothing failed. Not run: sk:ship-review, security-review", False), ("Nothing failed.", False),
                                           ("checkout returns 500, customers charged two times", True), ("Failed: the refund test", True), ("Unit tests: nothing failed. End to end: the refund scenario fails", True),
                                           ("Nothing failed. Refund charged twice", True), ("Nothing failed. Reader: 1 high finding open. Not run: sk:ship-review", True), ("Nothing failed. CI is not green", True), ("Nothing failed. Not run: " + ", ".join(["security-review"] * 70) + "; the refund test failed", True), ("It is not true: nothing failed. Refund is open", True), ("Nothing failed. FAILED refund test", True),
                                           ("Nothing failed except the refund", True), ("Nothing failed. " + "x " * 600, True), ("Mac walk PASS, the server runs the rest", True))):
            self.stages("FAIL", "standard", text, at=f"2026-12-25T10:{n:02}:01Z")
            why, note = self.merge()
            self.assertEqual(bool(why), holds, text)
            self.assertIn(text[:40], why or note)
            self.assertIn("ALERT", note or "ALERT")
            self.assertEqual("If nothing failed, write the stage record again" in why, holds and not text.startswith("Failed:"), text)

    def test_the_name_of_a_row_alone_never_holds_and_is_an_alert(self):
        long = ("Test matrix: " + "x" * 200)[:200]
        build = "Deploy safety: an installed build was not walked (BLOCKED (no device here))"
        for n, (files, row, more) in enumerate([(["src/checkout/pay.ts"], "Money: missing", {}), (["src/checkout/pay.ts"], long, {"no_agent": [long]}),
                                                (["src/button.css"], "User journey: the check failed", {"seen": ["User journey: the check failed"]}),
                                                (["src/button.css"], "Money: missing", {}), (["src/button.css"], build, {"seen": [build]}),
                                                (["src/button.css"], "Prod data: its only verdict is FAIL", {"seen": ["Prod data: its only verdict is FAIL"]})]):
            self.files.return_value = files
            self.gate(row, at=f"2026-12-25T0{n + 1}:00:00Z", **more)
            self.passes("ALERT: " + row[:60])
            self.assertTrue([r for r in mr.events("merge-note") if row[:60] in r["alert"]])
        self.gate("User journey: no table", at="2026-12-25T09:00:00Z")
        self.assertNotIn("ALERT", self.passes("User journey: no table"))
        self.assertEqual((mr.events("merge-order-held"), self.alerted()), ([], []))

    def test_a_recorded_fail_on_money_is_carried_and_looked_at_now(self):
        walk, table = "Test matrix: the Real-environment walk records a FAIL", "Regression check: a row records FAIL"
        duties = lambda: {r["pr"]: r["due"] for r in obligations.store_state(self.shop.resolve())[0].values()}
        self.order(pr="8", ident="o8", quote="merge #8")
        self.gate(walk, pr=8)
        self.assertNotIn("ALERT", self.merge(MERGE.replace("merge 7", "merge 8"))[1], "outside money, access and data it is a note")
        self.assertGreater(duties()["8"], time.time() + 3600)
        self.files.return_value = ["docs/a.md", "src/checkout/pay.ts"]
        for n, row in enumerate((walk, table)):
            self.gate(row, at=f"2026-12-25T0{n + 1}:00:00Z")
            self.passes("ALERT: " + row)
            self.assertEqual(mr.events("merge-note")[-1]["alert"], row)
        self.assertLessEqual(duties()["7"], time.time(), "due at once, as a Value safety row is")
        self.gate("Screenshots: missing", at="2026-12-25T03:00:00Z")
        self.assertNotIn("ALERT", self.passes("Screenshots: missing"), "a row that records no FAIL")
        self.files.return_value = None
        self.gate(walk, "User journey: no table", at="2026-12-25T04:00:00Z")
        self.passes("ALERT: " + walk)  # files nobody can read: somebody looks, and a recorded FAIL alone still holds nothing
        self.assertEqual(mr.events("merge-order-held"), [])

    def test_every_hold_on_his_order_is_a_row_and_an_alert_to_the_config_lead(self):
        self.files.return_value = ["docs/a.md", "src/checkout/pay.ts"]
        self.gate("Prod data: it records FAIL", seen=["Prod data: it records FAIL"])
        self.waits("src/checkout/pay.ts")
        self.waits("src/checkout/pay.ts")
        [first, again] = mr.events("merge-order-held")
        self.assertEqual({k: first[k] for k in ("repo", "pr", "commit", "order", "files")}, {"repo": REPO, "pr": "7", "commit": H, "order": "o7", "files": ["src/checkout/pay.ts"]})
        self.assertIn("Prod data: it records FAIL", first["reason"])
        self.assertTrue(0 <= again["seconds"] < 10)
        [row] = self.alerted()
        self.assertEqual((row["owner"], row["scope"], row["pr"], "src/checkout/pay.ts" in row["item"]), ("sub-orchestrator", "config", "7", True))
        self.assertLessEqual(row["due"], time.time())
        told = []
        with patch.object(obligations, "typed_daily", return_value=0), patch.object(obligations, "settle_reports", return_value=0), \
                patch("outcome_verification.daily_list", return_value=(0, set(), set())):
            obligations.alert_overdue(self.dir / "home", lambda root, text, to=None: told.append((to, text)) or True, time.time() + 5)
        self.assertIn("A merge he ordered is held", told[0][1])
        self.order(pr="8", ident="o8", quote="merge #8 when all checks pass", condition="when_ready")
        self.assertIn("His order o8 counts once a record shows", self.merge(MERGE.replace("merge 7", "merge 8"))[0])
        self.assertIn("its checks pass", mr.events("merge-order-held")[-1]["reason"])
        self.assertEqual(sorted(r["pr"] for r in self.alerted()), ["7", "8"])
        self.merge(MERGE.replace("merge 7", "merge 9"))
        self.assertEqual(len(mr.events("merge-order-held")), 3, "without his order there is no such row")
        with patch.object(machine_allocator, "agents_home", side_effect=OSError), patch.object(mr, "add", side_effect=OSError):
            self.waits("src/checkout/pay.ts")

    def test_on_files_of_money_every_failure_and_open_finding_holds_whatever_its_name(self):
        walk, asked, stage = "Test matrix: the walk records a FAIL", "Review: open blocking result from a reader", "Stages: a refund is paid twice"
        for files, held in (["src/checkout/pay.ts"], True), (["src/button.css"], False):
            self.files.return_value = files
            for n, (row, more) in enumerate([(walk, {"seen": [walk]}), (asked, {"no_agent": [asked]}), ("Verification runs: a posted scenario FAILED: x", {}),
                                             ("User journey: the check FAILED", {"seen": None}), ("Screenshots: missing", {}), ("Test matrix: no table", {})]):
                self.gate(row, at=f"2026-12-25T0{n + 1}:00:00Z", **more)
                (self.waits if held and n < 4 else self.passes)(row)
            self.gate(at="2026-12-25T08:00:00Z")
            self.stages("FAIL", "deep", stage.split(": ", 1)[1], at="2026-12-25T08:00:01Z")
            (self.waits if held else self.passes)(stage)
            (self.dir / "landing-gates.jsonl").unlink()

    def test_a_record_that_cannot_be_read_is_a_note_outside_money(self):
        (self.dir / "landing-gates.jsonl").mkdir()
        self.passes("cannot be read")
        self.assertEqual(len(obligations.store_state(self.shop.resolve())[0]), 1, "the open row stands though the note cannot be written")
        self.files.return_value = ["src/checkout/pay.ts"]
        self.passes("ALERT", "cannot be read")
        self.assertIn("cannot be read", self.merge(MERGE.replace("merge 7", "merge 8"))[0])

    def test_with_the_switch_off_his_order_is_never_held_and_the_area_is_alerted(self):
        self.files.return_value = ["src/checkout/pay.ts"]
        self.gate("Prod data: it records FAIL", seen=["Prod data: it records FAIL"])
        self.assertTrue(mr.HIS_ORDER_HOLDS)
        self.waits("Prod data: it records FAIL")
        with patch.object(mr, "HIS_ORDER_HOLDS", False):
            self.passes("ALERT: it would have been held", "Prod data: it records FAIL")
            self.assertIn("has no check result", self.merge(MERGE.replace("merge 7", "merge 8"))[0], "without his order nothing changes")
        [row] = mr.events("merge-note")
        self.assertIn("it touches money", row["alert"])
        self.assertEqual(len(mr.events("merge-order-held")), 1, "the hold before the switch, none after it")
        [duty] = obligations.store_state(self.shop.resolve())[0].values()
        self.assertLessEqual(duty["due"], time.time(), "due at once, so the five-minute pass tells it")
        told = []
        obligations.after_merge_tell(self.shop.resolve(), lambda root, text, to: told.append(text), time.time())
        self.assertIn("it would have been held", told[0])

    def test_a_busy_ledger_is_waited_for_a_moment_and_takes_the_row_in_later(self):
        store = self.shop.resolve()
        with obligations.store_lock(store):
            began = time.monotonic()
            self.passes("no check ran")
            self.assertLess(time.monotonic() - began, 3)
            self.assertEqual(obligations.store_state(store)[0], {})
        with patch.object(obligations, "settle_reports", side_effect=OSError), patch.object(obligations, "after_merge_tell", side_effect=OSError), \
                patch.object(obligations, "typed_daily", return_value=0):
            obligations.alert_overdue(store, lambda *a: True)
        self.assertEqual([r["pr"] for r in obligations.store_state(store)[0].values()], ["7"])

    def test_files_that_cannot_be_read_hold_it_with_one_command(self):
        self.files.return_value = None
        self.passes("ALERT: nobody can read", "no check ran on this commit")
        self.gate("Prod data: it records FAIL", seen=["Prod data: it records FAIL"])
        self.waits("changed files cannot be read", f"pr-landing-gate.py --repo {REPO} --pr 7`")
        self.gate("User journey: no table", at="2026-12-25T02:00:00Z")
        self.passes("User journey: no table")

    def test_without_his_order_for_this_pull_request_nothing_changes(self):
        why, note = self.merge(MERGE.replace("merge 7", "merge 8"))
        self.assertEqual(("has no check result" in why, note), (True, ""))
        self.gate("User journey: no table", pr=8)
        self.assertIn("open: User journey: no table", self.merge(MERGE.replace("merge 7", "merge 8"))[0])
        self.order(ident="o9", action="hold", quote="do not merge #7")
        self.assertIn('he said "do not merge #7"', self.merge(MERGE.replace(H, H2))[0])  # a hold names itself, whatever the checks say
        self.assertEqual(mr.events("merge-note"), [])

    def test_a_pass_with_his_order_asks_nothing_more(self):
        self.gate()
        with patch.object(mr, "with_his_order", side_effect=AssertionError("asked")):
            self.assertEqual(self.merge(), ("", ""))


class WhatHisWordsSay(Ordered):
    def test_a_condition_counts_once_a_record_shows_it_is_met(self):
        for words, waits in (("merge #8 when all checks pass", "its checks pass on this commit"), ("merge when ready #8 /pack:some-skill", "its checks pass on this commit"),
                             ("merge #8 after #6", "#6 is merged"), ("merge #8 once https://github.com/o/shop/pull/6 is merged", "#6 is merged")):
            with self.subTest(words):
                [d] = self.typed(words)
                order = MERGE.replace("merge 7", "merge 8")
                why, note = self.merge(order)
                self.assertEqual((f"counts once a record shows: {waits}" in why, "has no check result" in why, note), (True, True, ""), why)
                decision_ledger.append(self.shop, {"t": "cancel", "id": d["id"], "reason": "x"})
        for n, (condition, waits) in enumerate((("when_done", "its checks pass on this commit"), (decision_ledger.FINISH_LINE, "its checks pass on this commit"),
                                                (decision_ledger.ANSWER_FIRST, decision_ledger.ANSWER_FIRST), ("the numbers add up", "the numbers add up"),
                                                ("if Alex agrees", "if Alex agrees"))):
            self.order(pr="8", ident=f"o8{n}", quote="merge #8", condition=condition)
            self.assertIn(f"o8{n} counts once a record shows: {waits}", self.merge(order)[0])
            decision_ledger.append(self.shop, {"t": "cancel", "id": f"o8{n}", "reason": "x"})

    def test_whatever_else_reads_like_a_condition_waits_for_the_pass(self):
        order = MERGE.replace("merge 7", "merge 8")
        for words in ("merge it #8 after Anna approved", "merge #8 as soon as possible after Anna approved", "merge #8 once Alex approves", "merge #8 but ensure nothing regresses",
                      "merge #8 when readt", "merge #8 if that's the correct call", "merge #8 when you can confirm that Anna agreed",
                      "merge #8 if possible regressions are ruled out", "merge #8 if you have not already heard from Anna", "merge #8 when you get a chance to test it",
                      "merge #8 when you can, once Anna approved", "merge #8 as soon as possible but not until Anna agrees", "after that merge #8", "merge #8 after deploy",
                      "merge #8, after that is done", "merge #8 and after deploy finishes", "merge #8 after that start of the sale",
                      "merge #8 and after deploy smoke it if it is green", "merge #8 asap when all checks pass", "merge #8 as soon as possible, wait for the review",
                      "merge #8 if possible, the checks must be green", "merge #8 when you can, with the checks green", "merge #8 as soon as possible, Anna looks at it",
                      "merge #8 even if the checks fail on the phone only", "make sure it is live and merge #8", "merge #8 and make sure it is live for everybody first",
                      "merge #8 before #9 but review it", "merge #8 unless Anna objects", "merge #8 if it isn't merged yet and Anna agrees", "merge #8 and after deploy review it",
                      "merge #8 and after deploy smoke it once Anna is back", "please go ahead and make sure it is live, then merge #8"):
            for d in self.typed(words):
                if d["pr"] == "8":
                    self.assertEqual(d["condition"], "when_ready", words)
                    self.assertIn("counts once a record shows: its checks pass on this commit", self.merge(order)[0], words)
                decision_ledger.append(self.shop, {"t": "cancel", "id": d["id"], "reason": "x"})
        self.typed("merge #8 after Anna approved")
        self.gate("User journey: no table", pr=8)
        with patch.object(mr, "judge", return_value=(True, [])), patch.object(guard, "feature_gap", return_value="Feature criteria: one was added"):
            self.assertIn("merges on his order", self.merge(order)[1], "the PASS is what it waited for")

    def test_a_condition_in_his_words_is_named_until_the_pass_shows_it(self):
        order = MERGE.replace("merge 7", "merge 8")
        for words in ("#8 make sure this doesn't regress the page and if so then merge", "if this doesn't regress the happy path then merge #8",
                      "Make sure this doesn't regress. Then merge #8", "merge #8 asap. But only if it doesn't regress"):
            [d] = self.typed(words)
            why, note = self.merge(order)
            self.assertIn("counts once a record shows: its checks pass on this commit and show it: " + d["condition_text"], why, words)
            self.assertEqual(note, "", words)
            self.assertIn("conditional, prove first", str(self.refused(d["id"])))
            decision_ledger.append(self.shop, {"t": "cancel", "id": d["id"], "reason": "x"})

    def refused(self, ident):
        with self.assertRaises(SystemExit) as why:
            mr.order_for(self.shop, ident, REPO, 8, H)
        return why.exception

    def test_the_closed_list_holds_no_order(self):
        order = MERGE.replace("merge 7", "merge 8")
        plain = ("merge #8", "merge #8 for the design project", "merge #8, the last one of the onboarding project")
        idioms = ("merge #8 as soon as possible", "merge #8 ASAP", "merge #8 when you can", "merge #8 whenever you can, thanks", "merge #8 when you get a chance", "merge #8 if possible",
                  "merge #8 if you have not already", "merge #8 if you haven\u2019t already.", "merge #8 once and for all", "merge #8 and after deploy smoke it",
                  "merge #8, after that start #9", "merge #8 and afterwards tell Alex", "as soon as possible merge #8 and after the deploy open the page",
                  "merge #8 even if the checks fail", "merge #8 even if CI is red", "merge #8 before #9", "merge #8 before PR 9 is merged", "merge #8 and make sure it is live",
                  "merge #8 and make sure that it's deployed.", "merge #8 if it isn't merged yet", "merge #8 if you haven\u2019t merged it yet", "merge #8 unless you already did",
                  "merge #8 in the design project as soon as possible")
        for words in plain + idioms:
            for d in self.typed(words):
                if d["pr"] == "8":
                    self.assertEqual(self.merge(order)[0], "", words)
                    self.assertNotIn("ALERT", self.merge(order)[1], words)
                decision_ledger.append(self.shop, {"t": "cancel", "id": d["id"], "reason": "x"})
        for n, (words, counts) in enumerate((("merge #8 asap", True), ("merge #8 and afterwards tell Alex", True), ("merge #8", False))):
            self.order(pr="8", ident=f"w{n}", quote=words, condition="when_ready")
            self.assertEqual(self.merge(order)[0] == "", counts, "the row says when_ready: " + words)
            decision_ledger.append(self.shop, {"t": "cancel", "id": f"w{n}", "reason": "x"})
        (self.dir / "landing-gates.jsonl").unlink()
        for row in self.alerted():
            obligations.store_add(self.dir / "home", {"t": "close", "id": row["id"], "ts": time.time(), "evidence": "x"})
        self.order(pr="8", ident="n8", quote="merge #8", condition="when_done")
        self.order(pr="8", ident="o8", quote="merge #8 when all checks pass")
        self.assertIn('his words may name a condition: "when all checks pass"', self.merge(order)[1], "the row says now")
        self.assertEqual((mr.events("merge-order-held"), self.alerted()), ([], []))
        self.order(pr="8", ident="p8", quote="merge #8 once and for all")
        self.order(pr="8", ident="a8", quote="merge #8", condition="when_done", ts="2020-01-01T00:00:00")
        self.assertNotIn("ALERT", self.merge(order)[1], "his plain order for it leaves no doubt")
        self.files.return_value = ["src/checkout/pay.ts"]
        self.gate("Prod data: it records FAIL", pr=8, seen=["Prod data: it records FAIL"])
        self.assertIn("his order p8 stands, but it touches money", self.merge(order)[0])

    def test_the_other_pull_request_merged_is_read_from_the_records(self):
        self.typed("merge #8 after #6")
        order = MERGE.replace("merge 7", "merge 8")
        self.assertIn("#6 is merged", self.merge(order)[0])
        inventory = self.dir / "product-merged-inventory/a.json"
        inventory.write_text(json.dumps({**json.loads(inventory.read_text()), "windows": [{"prs": [{"number": 6}]}]}))
        self.assertEqual(self.merge(order)[0], "")

    def test_every_pull_request_he_names_first_is_waited_for(self):
        inventory = self.dir / "product-merged-inventory/a.json"
        kept, order = json.loads(inventory.read_text()), MERGE.replace("merge 7", "merge 8")
        merged = lambda *numbers: inventory.write_text(json.dumps({**kept, "windows": [{"prs": [{"number": n} for n in numbers]}]}))  # noqa: E731
        for words, several in (("merge #6, after that start #8", False), ("merge #8 after #6 and #5", True), ("merge #6 and #5, then #8", True), ("merge #6 first, then #8", False), ("merge #8 but first merge #6", False),
                               ("merge #8 after you merge #6", False), ("merge #8 as soon as you merged #6", False)):
            with self.subTest(words):
                merged()
                [d] = [d for d in self.typed(words) if d["pr"] == "8"]
                self.assertIn("shows: #5 and #6 are merged" if several else "shows: #6 is merged", self.merge(order)[0])
                merged(6)
                self.assertEqual("shows: #5 is merged" in self.merge(order)[0], several)
                merged(5, 6)
                decision_ledger.append(self.shop, {"t": "cancel", "id": d["id"], "reason": "x"})
                self.order(pr="8", ident="n" + d["id"], quote=words)
                self.assertEqual(self.merge(order)[0], "")
                decision_ledger.append(self.shop, {"t": "cancel", "id": "n" + d["id"], "reason": "x"})

    def test_numbers_in_an_order_nobody_can_read_wait_for_the_pass_with_an_alert(self):
        self.order(pr="8", ident="u8", quote="merge #8 and #6, the small one first")
        order = MERGE.replace("merge 7", "merge 8")
        self.assertIn("shows: its checks pass on this commit, since the order of the pull requests he names cannot be read", self.merge(order)[0])
        [row] = self.alerted()
        self.assertIn("cannot be read", row["item"])
        self.gate(pr=8)
        with patch.object(guard, "feature_gap", return_value="Feature criteria: one was added"):
            self.assertIn("the order of the pull requests in: merge #8 and #6, the small one first", self.merge(order)[1])

    def test_his_newest_order_decides(self):
        for n, (condition, counts) in enumerate((("when_done", False), ("now", True), ("when_ready", False))):
            self.order(ident=f"n{n}", condition=condition, ts=f"2026-12-2{n}T10:00:00")
            decision_ledger.append(self.shop, {"t": "cancel", "id": "o7", "reason": "x"})
            why, note = self.merge()
            self.assertEqual((f"n{n}" in (note if counts else why), bool(note)), (True, counts), condition)
        self.order(ident="old", ts="2026-12-01T10:00:00")
        self.assertIn("order n2 counts once", self.merge()[0], "an older plain order written later")
        relayed = {"t": "relay", "id": "n1", "action": "merge", "pr": "7", "repo": REPO, "quote": "merge #7", "condition": "now", "ts": "2026-12-29T10:00:00+00:00"}
        with patch.object(decision_ledger, "relayed_for", return_value=relayed):
            self.assertIn("order n2 counts once", self.merge()[0], "a relayed copy is as old as his order")
            relayed["id"] = "far"
            self.assertIn("merges on his order far", self.merge()[1], "an order only another machine has")

    def test_the_merge_closes_the_open_rows_about_its_hold(self):
        self.order(ident="w7", condition="when_ready")
        self.order(pr="8", ident="w8", condition="when_ready", quote="merge #8")
        self.merge()
        self.merge(MERGE.replace("merge 7", "merge 8"))
        home, inventory = self.dir / "home", self.dir / "product-merged-inventory/a.json"
        self.assertEqual((sorted(r["pr"] for r in self.alerted()), mr.close_held(home)), (["7", "8"], 0))
        self.gate()
        self.assertEqual(self.merge(), ("", ""))
        self.assertEqual(len(self.alerted()), 2, "a merge that was let through is no merge yet")
        inventory.write_text(json.dumps({**json.loads(inventory.read_text()), "windows": [{"prs": [{"number": 7, "mergedAt": "2026-12-25T10:00:00Z"}]}]}))
        with patch.object(obligations, "read_again_in_background"), patch.object(obligations, "live_terminals", return_value=[]):
            told = []
            obligations.alert_overdue(home, lambda root, text, *more: told.append(text) or True)
        self.assertEqual([r["pr"] for r in self.alerted()], ["8"])
        self.assertNotIn("shop#7", "".join(told))
        [shut] = [r for r in obligations.store_state(home)[0].values() if r["state"] != "open"]
        self.assertEqual((shut["evidence"], shut["shows"]), (f"{REPO}#7 merged 2026-12-25T10:00:00Z", "the merge he ordered is done"))

    def test_a_condition_on_the_checks_is_met_by_the_pass(self):
        self.typed("merge #8 when all checks pass")
        self.gate(pr=8)
        with patch.object(guard, "feature_gap", return_value="Feature criteria: one was added"):
            self.assertIn("merges on his order", self.merge(MERGE.replace("merge 7", "merge 8"))[1])

    def test_an_order_belongs_to_the_repository_it_names(self):
        self.follow("o/bill-ing", self.dir / "nowhere")
        rows = self.typed("merge https://github.com/o/other/pull/5", "merge o/other#4", "merge #3 in the billing repo", "merge #2", "merge #1 for the design project")
        self.assertEqual({d["pr"]: d["repo"] for d in rows}, {"5": "o/other", "4": "o/other", "3": "o/bill-ing", "2": REPO, "1": REPO})
        for pr, carried in (("5", False), ("4", False), ("3", False), ("2", True), ("1", True)):
            why, note = self.merge(MERGE.replace("merge 7", "merge " + pr))
            self.assertEqual((bool(note), "has no check result" in why), (carried, not carried), pr)
        [there] = decision_ledger.merge_orders(self.shop, "o/other", 5, H)
        self.assertEqual(there["repo"], "o/other")
        with self.assertRaises(SystemExit):
            decision_ledger.forward(self.shop, there["id"], REPO)

    def follow(self, repo, root):
        (self.dir / "product-merged-inventory" / (repo.split("/")[1] + ".json")).write_text(json.dumps(
            {"source": "github.graphql.paginated-merged-author", "root": str(root), "viewer": "me", "repo": repo, "windows": []}))

    def test_an_order_with_a_link_counts_from_whichever_folder_the_merge_runs_in(self):
        other = self.dir / "other"
        self.git("init", "-q", "-b", "main", str(other), at=self.dir)
        self.git("remote", "add", "origin", "https://github.com/o/other.git", at=other)
        self.follow("o/other", other)
        self.typed("merge https://github.com/o/other/pull/5", "merge #6")
        for folder in (self.shop, other, self.dir):
            for pr, carried in (("5", True), ("6", False)):
                notes = []
                why = guard.held(f"gh pr merge {pr} -R o/other --match-head-commit {H}", str(folder), notes)
                self.assertEqual((bool(why), bool(notes)), (not carried, carried), (folder.name, pr))

    def test_a_row_from_before_the_field_is_read_by_its_words(self):
        with patch.object(decision_ledger, "repo_of", return_value=None):
            self.order(pr="5", ident="x5", quote="merge https://github.com/o/other/pull/5")
            self.order(pr="6", ident="x6", quote="merge #6")
        log = self.shop / decision_ledger.STORE
        kept = [json.loads(line) for line in log.read_text().splitlines()]
        for row in kept:
            row.pop("repo", None)
            row["sig"] = decision_ledger._sig({k: v for k, v in row.items() if k != "sig"})
        log.write_text("".join(json.dumps(r) + "\n" for r in kept))
        self.assertEqual([len(decision_ledger.merge_orders(self.shop, REPO, pr, H)) for pr in (5, 6)], [0, 1])


class OneDeadline(Ordered):
    """Every read outside this program hangs: four merges in one command, through the program that runs all guards."""
    def setUp(self):
        super().setUp()
        for name in ("gh", "hc"):
            (self.dir / "bin" / name).write_text("#!/bin/sh\nexec sleep 30\n")
        (self.dir / "machines.json").write_text(json.dumps({"machines": [{"name": "here", "local": True, "boundary": "shared"}, {"name": "m1", "herdr": "box", "boundary": "shared"}]}))

    def test_what_is_not_read_in_time_ends_in_a_decision_with_a_row(self):
        self.order(pr="8", ident="o8", quote="merge #8")
        self.gate("User journey: no table", pr=8)
        self.gate("Money: it records FAIL", seen=["Money: it records FAIL"])
        command = " && ".join(MERGE.replace("merge 7", f"merge {n}") for n in (7, 8, 9, 10))
        began = time.monotonic()
        p = subprocess.run([sys.executable, str(ROOT / "hooks/bash-guards.py")], capture_output=True, text=True, timeout=60, input=json.dumps(
            {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.shop)}))
        self.assertLess(time.monotonic() - began, 13)
        said = p.stdout
        self.assertIn("deny", said)
        for part in ("#7 at 555555555555: his order o7 stands, but its changed files cannot be read", "#9 at 555555555555 has no check result", "#10 at 555555555555 has no check result"):
            self.assertIn(part, said)
        self.assertNotIn("#8 at", said, "his order with nothing of money open is no hold")
        self.assertEqual([r["pr"] for r in mr.events("merge-note")], ["8"])
        self.assertEqual(sorted(r["pr"] for r in mr.events("merge-record-late")), ["10", "7", "9"])
        self.assertEqual(mr.events("merge-record-crash"), [])

    def run_with(self, change, *numbers):
        code = (f"import sys, time, importlib.util as u; s = u.spec_from_file_location('g', {str(GUARD)!r}); g = u.module_from_spec(s); s.loader.exec_module(g); "
                f"{change}; sys.exit(g.hook())")
        began = time.monotonic()
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=40, input=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": " && ".join(MERGE.replace("merge 7", f"merge {n}") for n in numbers)}, "cwd": str(self.shop)}))
        return p.stdout, time.monotonic() - began

    def test_a_part_without_a_limit_that_hangs_is_cut_off_with_an_answer(self):
        (self.dir / "machines.json").write_text('{"machines": []}')
        for numbers in ((7,), (7, 8)):
            self.assertIn("could not be judged", self.run_with("g.LAST = 1; g.verdict = lambda *a: time.sleep(30)", *numbers)[0])
        self.assertEqual(len(mr.events("merge-record-late")), 2)

    def test_machines_and_files_share_the_one_end(self):
        self.gate("Prod data: it records FAIL", seen=["Prod data: it records FAIL"])
        said, took = self.run_with("g.LIMIT = 1", 7)
        self.assertIn("cannot be read in time", said)
        self.assertLess(took, 4)

    def test_the_files_of_several_pull_requests_are_read_at_once(self):
        (self.dir / "machines.json").write_text('{"machines": []}')
        (self.dir / "bin/gh").write_text("#!/bin/sh\nsleep 1.5\necho src/button.css\n")
        for n in (8, 9, 10):
            self.order(pr=str(n), ident=f"o{n}", quote=f"merge #{n}")
        said, _ = self.run_with("g.LIMIT = 3", 7, 8, 9, 10)
        self.assertNotIn("deny", said)
        self.assertEqual(sorted(r["pr"] for r in mr.events("merge-note")), ["10", "7", "8", "9"])


class WhatThePullRequestTouches(Ordered):
    def test_the_path_rules_of_the_landing_gate_decide(self):
        gate = mr.landing_gate()
        for name in ("src/checkout/pay.ts", "db/migrations/1.sql", "app/login.tsx", "ios/App/Paywall.swift", "server/permissions.ts", "jobs/backfill-users.ts",
                     "firestore.rules", "storage.rules", "src/roles.ts", "src/rls.ts", "src/admin/users.ts", "src/middleware.ts", "src/coupon.ts", "src/discount.ts",
                     "src/cart/items.ts", "src/total.ts", "src/tax.ts", "src/fees.ts", "src/balance.ts", "src/paymentintent.ts", "src/stripeclient.ts", "src/orders/list.ts",
                     "functions/bank-transfer.ts", "src/bank/transfer.ts", "src/transferBank.ts", "src/payment-transfer.ts", "src/payouttransfers.ts", "src/stripe/transfer.ts", "src/auth/session.ts", "src/authsession.ts", "src/account/delete.ts", "src/access-control.ts", "src/rowLevelSecurity.ts",
                     "src/userpermissions.ts", "src/adminpanel.ts", "src/crypto/keys.ts", "src/guards/owner.ts", "src/i18n/checkout.ts", "src/locales/priceFormat.ts",
                     "src/role.ts", "app/roles.tsx", "app/credit-refund.tsx", "src/iap/Store.swift", "src/signIn.ts", "src/webHook.ts", "server/HTTPAuth.swift", "db/seed.ts", "src/schema.ts", ".env.production", "src/bulk-import.ts"):
            self.assertEqual(gate.value_files([name]), [name])
        for name in ("ios/App/Button.swift", "src/author.ts", "tests/checkout_test.ts", "docs/billing.md", "src/button.css", "assets/checkout/intro.mp4", "public/pricing/hero.png",
                     "locales/en/billing.txt", "locales/en/billing.json", "newsletter/subscribe.css", "src/authors.ts", "src/payloads.ts", "src/session-replay.ts", "lib/dependency-injection.ts",
                     "src/capricorn.ts", "admin-site/pages/home.tsx", "app/privacy-policy/page.tsx", "data/schemas/x.json", ".env.example",
                     "src/aria-role.ts", "app/policy-page.tsx", "app/charge-battery-icon.tsx", "app/credit.tsx", "locales/en/checkout.po", "blog/pricing-tips.mdx", "functions/transfer.ts", "lib/transfer-ratios.ts",
                     "src/stripes.ts", "src/session.ts", "src/reorders.ts", "src/guards.md"):
            self.assertEqual(gate.value_files([name]), [])

    def test_the_commit_answers_here_and_github_is_read_once_before_a_hold(self):
        shop, git = self.shop, self.git
        def commit(name):
            (shop / name).write_text(name)
            git("add", "-A")
            git("commit", "-qm", name)
            return git("rev-parse", "HEAD")
        base = commit("a.css")
        git("update-ref", "refs/remotes/origin/main", base)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        plain, sold = commit("b.css"), commit("checkout.ts")
        gate, asked, until = mr.landing_gate(), [], mr.Until(60)
        read = lambda *args: self.real_files(*args, until)  # noqa: E731
        real = subprocess.run
        def run(argv, **kw):
            if argv[0] != "gh":
                return real(argv, **kw)
            asked.append(argv[2])
            return self.answer
        with patch.object(subprocess, "run", run):
            self.answer = types.SimpleNamespace(returncode=1, stdout="")
            self.assertEqual((read(gate, REPO, "7", plain, [str(shop)]), asked), (["b.css"], []))
            self.assertEqual(read(gate, REPO, "7", sold, [str(shop)]), ["b.css", "checkout.ts"])
            self.assertEqual(asked, [f"repos/{REPO}/pulls/7/files"])
            self.assertIsNone(read(gate, REPO, "7", H, [str(shop)]), "neither here nor there")
            self.answer = types.SimpleNamespace(returncode=0, stdout="b.css\n")
            self.assertEqual(read(gate, REPO, "7", sold, [str(shop)]), ["b.css"], "an old main here added the other one")
            self.assertEqual(read(gate, REPO, "7", H, []), ["b.css"])
            count = len(asked)
            self.assertIsNone(self.real_files(gate, REPO, "7", H, [], mr.Until(0)), "no time left asks nobody")
            self.assertEqual(len(asked), count)
            git("symbolic-ref", "-d", "refs/remotes/origin/HEAD")
            git("update-ref", "-d", "refs/remotes/origin/main")
            with patch("obligations.product_main", side_effect=subprocess.CalledProcessError(1, "git")):
                self.assertEqual(read(gate, REPO, "7", sold, [str(self.dir), str(shop)]), ["b.css"], "a checkout without main is no crash")


class TheOtherMachines(Case):
    def setUp(self):
        super().setUp()
        self.fleet("box", "far")
        self.there, self.read = {"box": "", "far": ""}, []
        def run(argv, **kw):
            name = argv[argv.index("--on") + 1]
            self.read.append((name, kw["timeout"]))
            if isinstance(self.there[name], Exception):
                raise self.there[name]
            return types.SimpleNamespace(returncode=0, stdout=self.there[name], stderr="")
        hc = patch.object(machine_allocator, "run_hc", side_effect=run)
        hc.start()
        self.addCleanup(hc.stop)

    def fleet(self, *names, **more):
        (self.dir / "machines.json").write_text(json.dumps({"machines": [{"name": "here", "local": True, "boundary": "shared"}] + [
            {"name": n + "-long", "herdr": n, "boundary": "shared", **more.get(n, {})} for n in names]}))

    def row(self, result, at, *rows, head=H):
        return json.dumps({"at": at, "head": head, "repo": REPO, "pr": 7, "result": result, "missing": len(rows), "rows": list(rows)}) + "\n"

    def test_the_newest_result_of_all_machines_counts_and_stays_here(self):
        self.gate("Money: missing")
        self.there["box"] = self.row("PASS", "2026-12-25T01:02:00Z") + self.row("PASS", "2026-12-25T09:00:00Z", head=H2)
        self.assertEqual(self.held(), "")
        self.assertEqual([(r["result"], r.get("from")) for r in mr.rows()], [("FAIL", None), ("PASS", "box")])
        self.assertEqual(sorted(self.read), [("box", 5), ("far", 5)])

    def test_a_newer_failure_wins_over_an_older_pass(self):
        self.there = {"box": self.row("PASS", "2026-12-25T01:00:00Z"), "far": self.row("FAIL", "2026-12-25T02:00:00Z", "User journey: no table")}
        self.assertIn("User journey: no table", self.held())
        self.gate(at="2026-12-25T03:00:00Z")
        self.assertEqual(self.held(), "")
        self.gate("Review: one reader", at="2026-12-25T04:00:00Z")
        self.assertIn("Review: one reader", self.held())

    def test_an_older_pass_from_elsewhere_changes_no_newer_failure(self):
        self.gate("Money: missing", at="2026-12-25T02:00:00Z")
        self.there["box"] = self.row("PASS", "2026-12-25T01:00:00Z")
        self.assertIn("Money: missing", self.held())

    def test_every_pass_costs_one_look_and_a_newer_failure_there_wins(self):
        ago = lambda seconds: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))  # noqa: E731
        for age, session in ((7000, "s9"), (7000, "s1"), (60, "s1")):
            self.read.clear()
            self.there["box"] = ""
            self.gate(at=ago(age), session=session)
            self.assertEqual((self.held(), len(self.read)), ("", 2))
            self.there["box"] = self.row("FAIL", ago(age - 30), "Money: missing")
            self.assertIn("Money: missing", self.held())
            (self.dir / "landing-gates.jsonl").unlink()

    def test_a_pass_stands_and_names_the_machine_that_gave_no_answer(self):
        self.gate()
        self.there["box"] = subprocess.TimeoutExpired("hc", 5)
        for asleep, said in (({}, ["#7 passes by the record of this machine; not read: box (no answer in 5 s)"]), ({"box": "quiet on his order"}, [])):
            notes = []
            with patch.object(machine_allocator, "left_alone", return_value=asleep):
                self.assertEqual((guard.held(MERGE, str(self.dir), notes), notes), ([], said), "one at rest was not asked")
        with patch.object(sys, "stdin", io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": MERGE}, "cwd": str(self.dir)}))), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            guard.hook()
        self.assertIn("not read: box", json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"])
        with patch.object(mr, "machines", side_effect=OSError):
            self.assertEqual(guard.held(MERGE, str(self.dir), notes := []), [])
        self.assertIn("their list cannot be read", notes[0])

    def test_a_machine_that_was_not_read_is_named_and_proves_nothing(self):
        self.gate("User journey: no table")
        self.there["far"] = subprocess.TimeoutExpired("hc", 5)
        self.assertIn("not read: far (no answer in 5 s)", self.held())
        [late] = mr.events("merge-record-late")
        self.assertEqual((late["pr"], late["commit"], late["unread"]), ("7", H, {"far": "no answer in 5 s"}))
        self.assertIn("User journey: no table", self.held())

    def test_a_machine_at_rest_or_of_another_boundary_is_not_contacted(self):
        self.fleet("box", "far", "off", off={"runs": ["none"]}, box={"boundary": "personal"})
        with patch.object(machine_allocator, "left_alone", return_value={"far": "quiet on his order"}), \
                patch("connector_registry.session_boundary", return_value="work"):
            self.assertIn("not read: far (quiet on his order)", self.held())
        self.assertEqual([name for name, _ in self.read], ["box"], "a personal machine also runs work")
        self.fleet("box", box={"boundary": "work"})
        with patch("connector_registry.session_boundary", return_value="personal"):
            self.held()
        self.assertEqual(len(self.read), 1)

    def test_all_are_read_at_once(self):
        def slow(name, limit):
            time.sleep(0.3)
            return "", ""
        with patch.object(mr, "fetched", side_effect=slow):
            began = time.perf_counter()
            mr.elsewhere({REPO: [("7", H)], "o/tool": [("3", H2)]})
            self.assertLess(time.perf_counter() - began, 0.55)


class WhoLeavesARowOpen(Case):
    def order(self, **change):
        return {"id": "o1", "action": "merge", "pr": "7", "status": "pending", "quote": "merge 7 now", "repo": REPO, **change}

    def waive(self, *args, order=None):
        with patch.object(decision_ledger, "waiver_order", return_value=self.order() if order is None else order) as read, \
                patch.object(decision_ledger, "root_of", return_value=self.dir):
            got = self.run_cli("waive", *args)
        self.asked = read.call_args
        return got

    def seat(self, *terminals, **env):
        return patch.dict(os.environ, {"AGENT_SEATS": json.dumps(list(terminals)), **env})

    def refused(self, *said, args=("--why", "I think it is fine"), **more):
        rows = len(mr.rows())
        rc, text = self.waive(*args, **more)
        self.assertEqual((rc, len(mr.rows())), (2, rows), text)
        for part in said:
            self.assertIn(part, text)

    def test_the_orchestrators_decision_is_written_as_its_own_and_lets_the_merge_through(self):
        self.gate("Review: one reader", "User journey: missing")
        self.assertEqual(self.waive("--why", "both rows are about text", "--order", "o1", "--rows", "review")[0], 0)
        self.assertIn("User journey: missing", self.held())
        self.assertNotIn("Review: one reader", self.held())
        self.assertEqual(self.waive("--why", "both rows are about text")[0], 0)
        self.assertEqual(self.held(), "")
        first = [r for r in mr.rows() if r["result"] == "WAIVED"][0]
        self.assertEqual((first["rows"], first["waiver"]["by"], first["waiver"]["terminal"], first["waiver"]["order"]),
                         (["Review: one reader"], "orchestrator", "t1", "o1"))

    def test_a_new_finding_is_open_again(self):
        self.gate("Review: one reader")
        self.waive("--why", "the second is on its way")
        self.gate("Review: a blocking result", at="2026-12-25T02:00:00Z")
        self.assertIn("a blocking result", self.held())

    def test_his_waiver_needs_his_order_for_this_pull_request_and_commit(self):
        self.gate("Screenshots: missing")
        self.assertIn("names his logged order", self.waive("--owner")[1])
        self.assertIn("no live merge order", str(self.waive("--owner", "--order", "o9", order={})[0]))
        self.assertIn("is for o/shop#8", str(self.waive("--owner", "--order", "o1", order=self.order(pr="8"))[0]))
        self.assertIn("is for o/tool#7", str(self.waive("--owner", "--order", "o1", order=self.order(repo="o/tool"))[0]))
        self.assertIn("does not hold at", str(self.waive("--owner", "--order", "o1", order=self.order(consolidation_head=H2))[0]))
        self.assertIn("Screenshots", self.held())
        self.assertEqual(self.waive("--owner", "--order", "o1")[0], 0)
        self.assertEqual(self.asked.args[1], "o1")
        self.assertEqual(self.merge_with(self.order()), "")
        self.assertEqual({k: v for k, v in mr.rows()[-1]["waiver"].items() if k != "terminal"},
                         {"by": "owner", "order": "o1", "root": str(self.dir), "why": "merge 7 now"})

    def test_his_merge_order_is_no_word_on_a_review_or_a_failed_scenario(self):
        for row in ("Review: one reader", "Verification runs: a posted scenario FAILED"):
            self.gate(row, at=f"2026-12-25T0{len(row) % 9}:00:00Z")
            rc, said = self.waive("--owner", "--order", "o1")
            self.assertEqual((rc, "does not cover" in said), (2, True), said)

    def test_only_the_live_orchestrator_decides_and_the_text_names_it(self):
        self.gate("Review: one reader", terminal="t9", session="")
        top = {"address": "t0", "labels": {"role": "orchestrator"}}
        who = "Who can: the live Orchestrator of the home profile, or his logged order for o/shop#7"
        for role in ("sub-orchestrator", "reviewer"):
            with self.seat(top, {"address": "t1", "labels": {"role": role}}):
                self.refused(f"this {role} may not", who)
        with self.seat(top, {"address": "t1"}):
            self.refused("this session may not", who)
        with self.seat(top, {"address": "t1", "parent": "t0"}):
            self.refused("this worker may not", who)
            self.refused("this worker may not", args=("--owner", "--order", "o1"))
        with patch.dict(os.environ, {"AGENT_DELEGATED_WORKER": "1"}):
            self.refused("this worker may not", who)

    def test_an_orchestrator_that_ended_or_is_of_another_profile_is_refused(self):
        self.gate("Review: one reader")
        mine = {"role": "orchestrator"}
        for seat in ({"address": "t1", "labels": mine, "state": "ended"}, {"address": "t1", "labels": {**mine, "profile": "client"}},
                     {"address": "t1", "labels": {**mine, "scope": "config"}}):
            with self.seat(seat):
                self.refused("of the home profile")
        with patch.object(boundaries, "profile_of", return_value="client"):
            self.refused("of the client profile")
        with self.seat({"address": "t1", "labels": {**mine, "profile": "home"}}):
            self.assertEqual(self.waive("--why", "the second is on its way")[0], 0)

    def test_roles_that_cannot_be_read_write_no_waiver(self):
        self.gate("Screenshots: missing")
        with patch.dict(os.environ, {"AGENT_SEATS": "not json"}):
            self.refused("roles of the live agents cannot be read, so no waiver is written")
            self.refused("roles of the live agents cannot be read", args=("--owner", "--order", "o1"))

    def test_who_recorded_the_fail_does_not_wave_it_through(self):
        self.gate("Screenshots: missing")
        self.assertEqual(mr.rows()[-1]["terminal"], "t1")
        lead = {"address": "t1", "labels": {"role": "sub-orchestrator"}}
        with self.seat(lead):
            self.refused("it recorded the FAIL itself")
            self.refused("it recorded the FAIL itself", args=("--owner", "--order", "o1"))
        with self.seat({**lead, "address": "t2"}, HC_TERMINAL_ID="t2"):
            self.refused("it recorded the FAIL itself")
        self.runs.return_value = "s2"
        with self.seat({**lead, "address": "t2"}, HC_TERMINAL_ID="t2", CLAUDE_CODE_SESSION_ID="s2"):
            self.assertEqual((self.waive("--owner", "--order", "o1")[0], mr.rows()[-1]["waiver"]["by"]), (0, "owner"))

    def test_the_orchestrator_may_decide_on_a_fail_it_recorded_itself(self):
        self.gate("Review: one reader")
        self.assertEqual(self.waive("--why", "the second is on its way")[0], 0)

    def test_no_agent_leaves_money_access_or_data_open(self):
        for n, row in enumerate(("Money: missing", "Price match: the table has no row", "Value safety: missing", "Prod data: no verdict", "Deploy safety: no rollback",
                                 "His word: it builds a suggestion", "Regression check: no 'No-regression:' block (Happy paths, Paid paths)",
                                 "Test matrix: names no browser walk for a deep PR touching a payment or entitlement path",
                                 "Stages: Not run: sk:ship-verify-with-prod-data", "Stages: Not run: security-review")):
            self.gate(f"Review: finding {n}", row, at=f"2026-12-25T02:{n:02d}:00Z")
            self.refused("a reader's open finding: " + row.split(":")[0])
            self.assertEqual(self.waive("--why", "the second is on its way", "--rows", "review")[0], 0)
            self.assertIn(row[:60], self.held())

    def test_a_reader_who_said_fix_reads_again_and_no_agent_waives_it(self):
        gate = mr.landing_gate()
        fix, missing = (gate.check_review(line, head=H)[0] for line in (f"Claude reader: r1 head {H}: FIX; output: r1.md", "no reader yet"))
        self.gate(fix)
        self.refused("a reader's open finding: Review")
        self.assertIn("open blocking result", self.held())
        self.gate(missing, at="2026-12-26T00:00:00Z")
        self.assertEqual(self.waive("--why", "the second is on its way")[0], 0, "a reader still to come is the Orchestrator's to decide")

    def test_a_check_that_never_looked_at_them_is_not_waived_either(self):
        mr.add({"repo": REPO, "pr": 7, "head": H, "result": "FAIL", "missing": 2})
        self.refused("names not kept")
        self.gate(at="2026-12-26T00:00:00Z")
        self.stages("N/A", "deep", "a small change")
        self.stages("PASS", "light", at="2026-12-26T00:00:01Z")
        self.refused("Tier")

    def test_a_long_list_of_stages_keeps_the_one_about_data(self):
        why = "Not run: " + ", ".join(f"sk:stage-number-{n}" for n in range(20)) + ", sk:ship-verify-with-prod-data"
        self.gate()
        mr.stages(argparse.Namespace(branch="feat", head=H, status="BLOCKED", tier="deep", reason=why, root=str(self.dir)))
        self.refused("a reader's open finding: Stages")

    def test_a_waiver_needs_a_reason_an_open_row_and_a_result(self):
        self.assertIn("no check ran", self.waive("--why", "it is a small one")[1])
        self.gate("Review: one reader")
        self.assertIn("say why", self.waive("--why", "fine")[1])
        self.assertIn("not open: parity", self.waive("--why", "it is a small one", "--rows", "Parity")[1])

    def record_stages(self, status, reason, tier="deep"):
        with contextlib.redirect_stderr(io.StringIO()) as said, patch.object(decision_ledger, "root_of", return_value=self.dir):
            mr.stages(argparse.Namespace(branch="feat", head=H, status=status, tier=tier, reason=reason, root=str(self.dir)))
        return said.getvalue()

    def merge_with(self, order):
        with patch.object(decision_ledger, "waiver_order", return_value=order):
            return self.held()

    def test_a_sentence_in_a_reason_is_no_waiver_of_his(self):
        self.gate("Money: missing")
        self.assertIn("without his signed order", self.record_stages("N/A", "waived by Simon: ship it all please"))
        self.assertIn("Money: missing", self.held())
        self.stages("N/A", "deep", "waived", at="2026-12-25T00:00:00Z", waiver={"by": "owner", "order": "", "why": "look at the page"})
        self.assertIn("Money: missing", self.held())

    def test_no_stage_result_hides_what_the_landing_gate_found(self):
        for at in ("2026-12-25T00:00:00Z", "2026-12-26T00:00:00Z"):
            (self.dir / "landing-gates.jsonl").unlink(missing_ok=True)
            self.gate("Money: missing")
            self.stages("PASS", "deep", at=at)
            self.stages("N/A", "deep", "x", at=at, waiver={"by": "owner", "order": "o1", "root": str(self.dir)})
            self.assertIn("Money: missing", self.merge_with(self.order()))

    def test_a_stage_pass_counts_only_beside_a_landing_gate_pass(self):
        self.stages("PASS", "deep")
        self.assertIn("has no check result", self.held())
        self.stages("N/A", "deep", "x", waiver={"by": "owner", "order": "o1", "root": str(self.dir)})
        self.assertIn("has no check result", self.merge_with(self.order()))
        self.gate()
        self.assertEqual(self.held(), "")

    def test_his_order_is_read_in_the_ledger_when_the_merge_comes(self):
        self.gate()
        self.record_stages("BLOCKED", "Not run: sk:ship-screenshot-changes")
        self.assertIn("Not run", self.held())
        self.record_stages("N/A", "waived by Simon: merge 7 now [order o1]")
        self.assertEqual(self.merge_with(self.order()), "")
        for no_longer in ({}, self.order(pr="8"), self.order(repo="o/tool"), self.order(consolidation_head=H2)):
            self.assertIn("Not run", self.merge_with(no_longer))

    def test_his_order_ends_no_failure_somebody_saw(self):
        self.gate()
        self.record_stages("BLOCKED", "Not run: sk:ship-review; the refund path double charges")
        self.record_stages("N/A", "waived by Simon: merge 7 now [order o1]")
        self.assertIn("double charges", self.merge_with(self.order()))

    def test_his_waived_row_opens_again_when_the_order_is_gone(self):
        self.gate("Screenshots: missing")
        self.assertEqual(self.waive("--owner", "--order", "o1")[0], 0)
        self.assertEqual(self.merge_with(self.order()), "")
        self.assertIn("Screenshots", self.merge_with({}))

    def test_a_landing_gate_pass_stands_beside_a_plain_not_applicable(self):
        self.gate()
        self.record_stages("N/A", "docs only change, harness does not apply", "")
        self.assertEqual(self.held(), "")
        self.record_stages("BLOCKED", "Not run: sk:ship-review")
        self.record_stages("N/A", "docs only change, harness does not apply", "")
        self.assertIn("Not run: sk:ship-review", self.held(), "it takes nothing away, and hides nothing")

    def test_what_was_seen_to_fail_is_never_left_open(self):
        landing = mr.landing_gate()
        for n, row in enumerate(("Test matrix: the Real-environment walk records a FAIL", "Parity: " + "a long state name " * 20 + "is a gap")):
            landing.record_result(REPO, 7, H, [landing.Seen(row), landing.Unproven("Deploy safety: not walked"), f"User journey: no table {n}"])
            self.assertEqual([(len(r["seen"]), len(r["red"])) for r in mr.rows()[-1:]], [(2, 1)])
            self.refused("what was seen to fail", row.split(":")[0])
            self.assertEqual(self.waive("--why", "the table comes later", "--rows", "user journey")[0], 0)
            self.assertIn(row[:60], self.held())

    def test_a_waiver_written_for_such_a_row_opens_nothing_at_the_merge(self):
        self.gate("Review: one reader", "Money: missing", "User journey: no table", seen=["Review: one reader"])
        mr.add({"repo": REPO, "pr": 7, "head": H, "source": "waiver", "result": "WAIVED", "rows": ["Review: one reader", "Money: missing", "User journey: no table"],
                "waiver": {"by": "orchestrator"}})
        held = self.held()
        self.assertEqual([part in held for part in ("Review: one reader", "Money: missing", "User journey: no table")], [True, True, False])

    def test_the_gate_marks_what_it_saw_fail_and_what_no_agent_leaves_open_on_the_whole_text(self):
        landing = mr.landing_gate()
        self.assertIsInstance(landing.failed_scenarios("| Scenario | Kind | Verdict |\n|---|---|---|\n| pay | CHANGED | FAIL |")[0], landing.Seen)
        self.assertIsInstance(landing.check_review(f"- Claude reader: a1 head {H}: FIX; output: /tmp/a.md", H)[0], landing.Seen)
        self.assertIsInstance(landing.check_regression("| File | Result |\n|---|---|\n| a.py | FAIL |", ["a.py"])[0], landing.Seen)
        self.assertNotIsInstance(landing.check_regression(None, ["a.py"])[0], landing.Seen)
        landing.record_result(REPO, 7, H, ["Review: " + "x" * 195 + " open blocking result", "User journey: none"])
        self.assertEqual([t[:9] for t in mr.rows()[-1]["no_agent"]], ["Review: x"])
        self.refused("no agent leaves open", args=("--why", "I think it is fine", "--rows", "review"))

    def test_a_row_without_its_marks_is_not_waived(self):
        mr.add({"repo": REPO, "pr": 7, "head": H, "source": "gate", "result": "FAIL", "missing": 1, "rows": ["User journey: no table"]})
        self.refused("no agent leaves open")

    def test_a_stage_row_is_missing_evidence_only_when_it_says_nothing_else(self):
        self.gate()
        for said, waivable in (("Not run: sk:ship-review, sk:ship-pr", True), ("Not run: ship-review; stood in for by the open PR: sk:ship-screenshot-changes", True),
                               ("Not run: sk:ship-review; the refund path double charges", False), ("entitlement check failed", False),
                               ("All stages ran; a reader said FIX", False), ("Not run: sk:ship-verify-with-prod-data", False)):
            self.record_stages("BLOCKED", said)
            self.assertEqual(self.waive("--why", "the second is on its way")[0], 0 if waivable else 2, said)

    def test_a_role_taken_from_another_terminal_is_refused(self):
        self.gate("User journey: no table")
        self.runs.return_value = "s-of-the-orchestrator"
        self.refused("terminal t1 runs another session than this one")
        self.assertEqual(self.runs.call_args.args, ("t1",))
        self.runs.return_value = ""
        self.refused("terminal t1 gives no session")
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.refused("gives no session")
        self.runs.return_value = "s1"
        self.assertEqual(self.waive("--why", "the table comes later")[0], 0)


class ACrashIsNamed(Case):
    def hook(self, command):
        return subprocess.run([sys.executable, str(GUARD)], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.dir)}),
                              capture_output=True, text=True, timeout=60)

    def test_a_crash_lets_the_merge_through_and_leaves_one_row(self):
        self.gate()
        for command in (MERGE, f"gh api -X PUT repos/{REPO}/pulls/7/merge -f sha={H}", f"gh pr merge https://github.com/{REPO}/pull/7 --match-head-commit {H}"):
            before = len(self.lines())
            said = io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.dir)}))
            with patch.object(guard, "verdict", side_effect=TypeError("x")), patch.object(sys, "stdin", said), self.assertRaises(TypeError):
                guard.hook()
            self.assertEqual(len(self.lines()), before + 1)
            row = self.lines()[-1]
            self.assertEqual((row["event"], row["repo"], row["pr"], row["error"]), ("merge-record-crash", REPO, "7", "TypeError"))
        self.assertEqual(len(mr.rows()), 1, "a crash is no result")
        self.assertEqual([len(mr.between("merge-record-crash", r, "2026", "2999")) for r in (REPO, "o/tool")], [3, 0])

    def test_a_part_that_exits_is_a_crash_with_its_row_too(self):
        said = io.StringIO(json.dumps({"tool_name": "Bash", "tool_input": {"command": MERGE}, "cwd": str(self.dir)}))
        with patch.object(guard, "verdict", side_effect=SystemExit("store broken")), patch.object(sys, "stdin", said), self.assertRaises(RuntimeError):
            guard.hook()
        self.assertEqual([r["error"] for r in self.lines()], ["SystemExit"])

    def test_a_merge_that_is_judged_leaves_none(self):
        self.hook(MERGE)
        self.assertFalse((self.dir / "landing-gates.jsonl").exists())

    def lines(self):
        return [json.loads(line) for line in (self.dir / "landing-gates.jsonl").read_text().splitlines()]


class WhoWritesTheRecord(Case):
    def test_the_landing_gate_leaves_rows_readers_and_what_his_order_waived(self):
        spec = importlib.util.spec_from_file_location("landing_gate", ROOT / "bin/pr-landing-gate.py")
        gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate)
        body = (f"## Review\n\n- **Claude reader: a1 head {H}: SHIP; output: /tmp/a.md**\n| OpenAI reader: b2 head {H2}: FIX; output: /tmp/b.md |\n"
                f"```\nClaude reader: pasted head {H}: SHIP; output: x\n```\n")
        gate.record_result(REPO, 7, H, ["Review: open  blocking\nresult"], "feat", body, ["Screenshots: missing"], "o1")
        row = mr.rows()[-1]
        self.assertEqual((row["result"], row["missing"], row["rows"], row["branch"]), ("FAIL", 1, ["Review: open blocking result"], "feat"))
        self.assertEqual(row["readers"], [{"who": "Claude a1", "verdict": "SHIP", "head": H, "where": "/tmp/a.md"},
                                          {"who": "OpenAI b2", "verdict": "FIX", "head": H2, "where": "/tmp/b.md"}])
        self.assertEqual(row["waiver"], {"by": "owner", "order": "o1", "rows": ["Screenshots: missing"]})

    def test_the_stage_gate_writes_the_same_record(self):
        repo = self.dir / "shop"
        subprocess.run(["git", "init", "-q", "-b", "feat", str(repo)], check=True)
        for args in (["remote", "add", "origin", f"https://github.com/{REPO}.git"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "x"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        (repo / ".gitignore").write_text(".context/\n")
        (self.dir / "home/.agents").mkdir(parents=True)
        (self.dir / "home/.agents/bin").symlink_to(ROOT / "bin")
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PROJECT_DIR", "AGENT_HOME", "AGENT_INTENT_LEDGER", "AGENT_ORCHESTRATOR_LOG")}
        for said in (["BLOCKED", "a reader said FIX"], ["N/A", "deep", "a small change"]):
            p = subprocess.run(["bash", str(ROOT / "hooks/intent-ledger.sh"), "gate", "feat", "HEAD", *said], cwd=repo, capture_output=True, text=True,
                               timeout=60, env={**env, "HOME": str(self.dir / "home"), "CLAUDE_CODE_SESSION_ID": "s1"})
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        rows = [json.loads(line) for line in (self.dir / "home/.agents/state/landing-gates.jsonl").read_text().splitlines()]
        self.assertEqual([(r["repo"], r["branch"], r["head"], r["tier"], r["result"]) for r in rows], [(REPO, "feat", head, "", "FAIL"), (REPO, "feat", head, "deep", "N/A")])
        self.assertEqual(rows[0]["rows"], ["Stages: a reader said FIX"])

    def test_his_waiver_in_a_gate_line_keeps_his_order(self):
        for reason, order in (('deep waived by Simon: merge it now [order d-12]; stood in for by the open PR: x', "d-12"), ('waived by Simon: just merge it', "")):
            mr.stages(argparse.Namespace(branch="feat", head=H, status="N/A", tier="deep", reason=reason, root=str(self.dir)))
            self.assertEqual((mr.rows()[-1]["waiver"]["by"], mr.rows()[-1]["waiver"]["order"]), ("owner", order))
        mr.stages(argparse.Namespace(branch="feat", head=H, status="N/A", tier="deep", reason="a small change", root=str(self.dir)))
        self.assertNotIn("waiver", mr.rows()[-1])

    def test_a_workers_result_is_taken_over_once_and_never_its_waiver(self):
        there = "\n".join(json.dumps(r) for r in (
            {"at": "2026-12-25T01:00:00Z", "repo": REPO, "pr": 7, "head": H, "result": "PASS"}, {"at": "2026-12-25T01:00:00Z", "repo": REPO, "pr": 8, "head": H2, "result": "PASS"},
            {"at": "2026-12-25T01:00:09Z", "repo": REPO, "pr": 7, "head": H, "source": "waiver", "result": "WAIVED", "rows": ["Money: missing"]}))
        got = types.SimpleNamespace(returncode=0, stdout=there + "\nnot json\n", stderr="")
        with patch.object(machine_allocator, "left_alone", return_value={}), patch.object(machine_allocator, "run_hc", return_value=got) as run:
            self.assertEqual(self.run_cli("take", "--on", "box")[0], 0)
            self.assertEqual(self.run_cli("take", "--on", "box")[0], 0)
        self.assertEqual(run.call_args.args[0], ["hc", "file", "read", "--on", "box", ".agents/state/landing-gates.jsonl"])
        self.assertEqual([(r["result"], r["from"]) for r in mr.rows()], [("PASS", "box")])
        self.assertEqual(self.held(), "")

    def test_a_machine_at_rest_is_not_contacted(self):
        with patch.object(machine_allocator, "left_alone", return_value={"box": "quiet on his order"}), patch.object(machine_allocator, "run_hc") as run:
            rc, said = self.run_cli("take", "--on", "box")
        self.assertEqual((rc, run.called), (3, False))
        self.assertIn("box was not contacted (quiet on his order)", said)


class WaitingForAnotherMerge(Case):
    def advice(self, tool, data, mode=(), **payload):
        p = subprocess.run([sys.executable, str(GUARD), *mode], input=json.dumps({"tool_name": tool, "tool_input": data, "cwd": str(self.dir), "session_id": "s1", **payload}),
                           text=True, capture_output=True, timeout=60, env={**os.environ, "AGENT_QUIET_CONTEXT_STATE": str(self.dir / "quiet")})
        self.assertEqual(p.returncode, 0, p.stderr)
        said = json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}
        self.assertNotIn("permissionDecision", said)
        return said.get("additionalContext", "")

    def test_a_brief_or_a_message_that_waits_gets_the_advice(self):
        wait = "Dependency #42 is queued. Wait for #42 to merge, then adapt #99."
        for tool, field in (("Agent", "prompt"), ("Task", "prompt"), ("spawn_agent", "message")):
            self.assertIn("adapt, test and push", self.advice(tool, {field: wait}))
        for tool, field in (("Bash", "command"), ("exec_command", "cmd")):
            self.assertIn("#42", self.advice(tool, {field: f'hc send --if idle t1 "{wait}"'}))
        for quiet in ("#42 is approved. Merge its head into #99, adapt, test and push.", "Never wait for #42 to merge. Integrate its head.",
                      "Wait for #42 CI to finish.", "Wait for #42's undecided design: choose the storage model."):
            self.assertEqual(self.advice("Agent", {"prompt": quiet}), "")
        self.assertEqual(self.advice("Bash", {"command": 'echo "wait for #42 to merge"'}), "")

    def test_the_next_prompt_gets_it_too(self):
        said = {"last_assistant_message": "#42 is approved. Wait for #42 to merge."}
        self.assertIn("Dependency wait advisory", self.advice("", {}, ("context",), hook_event_name="UserPromptSubmit", **said))
        self.assertEqual(self.advice("", {}, ("context",), hook_event_name="Stop", **said), "")


class MainStaysOutUntilHisWord(Case):
    """26 Dec 2026: main went into a finished pull request before his merge word, and no program noticed."""

    def setUp(self):
        super().setUp()
        self.shop = self.dir / "shop"
        run = lambda *a: subprocess.run(["git", "-C", str(self.shop), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self.shop)], check=True)
        run("remote", "add", "origin", f"https://github.com/{REPO}.git")
        (self.shop / ".github/workflows").mkdir(parents=True)
        (self.shop / ".github/workflows/test.yml").write_text("on: pull_request\n")
        run("add", ".")
        run("commit", "-q", "-m", "x")
        self.state = "OPEN"
        import refresh_merges
        self.rm, real, self.asked = refresh_merges, subprocess.run, []

        def gh(args, *a, **k):
            if args[0] != "gh":
                return real(args, *a, **k)
            self.asked.append(args[3])
            return subprocess.CompletedProcess(args, 0, json.dumps({"number": 7, "state": self.state, "headRefOid": H, "url": f"https://github.com/{REPO}/pull/7"}), "")
        for p in (patch.object(refresh_merges.subprocess, "run", side_effect=gh), patch.object(decision_ledger, "root_of", return_value=self.shop)):
            p.start()
            self.addCleanup(p.stop)

    def said(self, command):
        return "\n".join(guard.too_early(command, str(self.shop)))

    def test_each_way_to_bring_main_in_or_start_the_ci_is_told_once(self):
        for command in ("git merge origin/main", "git fetch && git merge --no-edit main", f"git -C {self.shop} pull --no-rebase origin main",
                        "gh pr update-branch 7", "gh pr ready 7", f"gh pr ready https://github.com/{REPO}/pull/7", f"gh api -X PUT repos/{REPO}/pulls/7/update-branch",
                        "gh workflow run test.yml --ref feat", "bash -c 'git merge origin/main'"):
            self.assertIn("on #7", self.said(command), command)
        rows = [json.loads(line) for line in (self.dir / "log.jsonl").read_text().splitlines()]
        self.assertEqual({r["what"] for r in rows if r["t"] == "early-refresh"}, {"main joined in", "CI started"})
        self.assertNotIn(REPO, json.dumps(rows))

    def test_what_is_no_early_refresh_says_nothing_and_asks_nobody(self):
        for command in ("git merge --abort", "git merge feat-parent", "git log origin/main", "gh pr ready 7 --undo", "gh workflow run deploy.yml",
                        "gh workflow run deploy.yml --ref feat", "gh workflow run test.yml --ref main", "echo git merge origin/main", "git pull", "gh pr view 7", "ssh box 'git merge origin/main'"):
            self.assertEqual(self.said(command), "", command)
        self.assertEqual(self.asked, [])

    def test_a_repository_without_ci_starts_none(self):
        subprocess.run(["git", "-C", str(self.shop), "rm", "-rqf", ".github"], check=True)
        self.assertEqual(self.said("gh pr ready 7"), "")
        self.assertIn("on #7", self.said("git merge origin/main"))

    def test_a_closed_pull_request_or_no_answer_says_nothing(self):
        self.state = "MERGED"
        self.assertEqual(self.said("git merge origin/main"), "")
        self.rm.subprocess.run.side_effect = lambda args, *a, **k: subprocess.CompletedProcess(args, 1, "", "no route")
        self.assertEqual(self.said("gh pr ready 7"), "")

    def test_his_logged_word_or_a_repair_he_asked_for_carries_it(self):
        with patch.object(decision_ledger, "merge_orders", return_value=[{"id": "a"}]):
            self.assertEqual(self.said("git merge origin/main"), "")
        ask = {"ask-1": {"id": "ask-1", "item": "fix the red checks on #7"}}
        with patch.object(obligations, "store_state", return_value=(ask, {})):
            self.assertEqual(self.said("gh pr ready 7"), "")
        for other in ("fix the red checks on #8", "what is #7 about"):
            with patch.object(obligations, "store_state", return_value=({"ask-1": {"id": "ask-1", "item": other}}, {})):
                self.assertIn("on #7", self.said("gh pr ready 7"), other)

    def test_the_guard_lets_it_through_with_the_line(self):
        out = io.StringIO()
        call = {"tool_name": "Bash", "tool_input": {"command": "git merge origin/main"}, "cwd": str(self.shop)}
        with patch.object(sys, "stdin", io.StringIO(json.dumps(call))), contextlib.redirect_stdout(out):
            self.assertEqual(guard.hook(), 0)
        said = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", said)
        self.assertIn("Too early: main joined in on #7", said["additionalContext"])

    def test_check_refuses_main_without_his_word(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.rm.main(["check", "--repo", str(self.shop), "origin/main"]), 1)
        self.assertIn("REFUSE: Too early", out.getvalue())


def locked_for_good(test, file, seconds=60):
    """A second program that holds the lock of this file, as one that compacts it does, and never lets go within any limit here."""
    file.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time\nf = open(sys.argv[1], 'a')\nfcntl.flock(f, fcntl.LOCK_EX)\n"
                               f"print('held', flush=True)\ntime.sleep({seconds})", str(file)], stdout=subprocess.PIPE, text=True)
    test.addCleanup(lambda: (holder.kill(), holder.wait(), holder.stdout.close()))
    test.assertEqual(holder.stdout.readline(), "held\n")
    return holder


HOST_S = next(h["timeout"] for h in json.loads((ROOT / "contracts/bash_guards.json").read_text())["handlers"] if "merge-record-guard" in h["command"])


class ALockNobodyLetsGo(Ordered):
    """29 Dec 2026: a hold wrote its row while another program held the record's lock. The write had no end, the host stopped the guard
    at its limit, and a guard that is stopped gives no answer: the merge passed (https://code.claude.com/docs/en/hooks)."""

    def program(self):
        """(what the hook says, its seconds) when it runs as the program it is and is stopped where the host stops it."""
        (self.dir / "bin/gh").write_text("#!/bin/sh\necho billing/charge.py\n")  # the changed files of the pull request
        call = json.dumps({"tool_name": "Bash", "tool_input": {"command": MERGE}, "cwd": str(self.shop)})
        began = time.monotonic()
        try:
            p = subprocess.run([sys.executable, str(GUARD)], input=call, capture_output=True, text=True, timeout=HOST_S)
        except subprocess.TimeoutExpired:
            self.fail(f"no answer within {HOST_S} s: the host stops the guard here and the merge passes")
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        return (json.loads(p.stdout)["hookSpecificOutput"] if p.stdout else {}), time.monotonic() - began

    def test_a_merge_that_must_be_held_is_held_and_says_what_was_not_written(self):
        self.gate("Money: missing", seen=["Money: missing"])
        locked_for_good(self, mr.path())
        said, took = self.program()
        self.assertEqual(said["permissionDecision"], "deny")
        for part in ("his order o7 stands", "money, access or data", "Not written: landing-gates.jsonl stayed locked"):
            self.assertIn(part, said["permissionDecisionReason"])
        self.assertLess(took, 8)
        self.assertEqual(len(self.alerted()), 1, "the open row has a lock of its own and is still set down")

    def test_a_merge_that_may_pass_passes_and_says_what_was_not_written(self):
        self.gate("Screenshots: missing")
        locked_for_good(self, mr.path())
        said, took = self.program()
        self.assertNotIn("permissionDecision", said)
        for part in ("merges on his order o7", "Not written: landing-gates.jsonl stayed locked"):
            self.assertIn(part, said["additionalContext"])
        self.assertLess(took, 8)

    def test_a_merge_with_nothing_to_write_passes_without_a_word(self):
        self.gate()
        locked_for_good(self, mr.path())
        said, took = self.program()
        self.assertEqual(said, {})
        self.assertLess(took, 8)

    def test_with_everything_hung_the_answer_comes_after_the_second_try(self):
        self.gate("Money: missing", seen=["Money: missing"])
        (self.dir / "machines.json").write_text(json.dumps({"machines": [{"name": "far", "boundary": "shared"}]}))
        locked_for_good(self, mr.path())
        for name in ("git", "gh", "hc"):
            (self.dir / "bin" / name).write_text("#!/bin/sh\nexec sleep 30\n")
            (self.dir / "bin" / name).chmod(0o755)
        for command in (MERGE, f"gh pr merge 7 --match-head-commit {H}"):
            began = time.monotonic()
            p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.shop)}),
                               capture_output=True, text=True, timeout=HOST_S)
            self.assertLess(time.monotonic() - began, 26.5, command)
            self.assertEqual(json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"], "deny", (command, p.stdout, p.stderr))

    def hook(self, **patched):
        """(what the whole hook answers, its seconds) in this program, the given names of the guard replaced."""
        out = io.StringIO()
        call = {"tool_name": "Bash", "cwd": str(self.shop), "tool_input": {"command": MERGE}}
        with patch.multiple(guard, done=lambda late: 0, **patched), patch.object(guard.sys, "stdin", io.StringIO(json.dumps(call))), \
                contextlib.redirect_stdout(out):
            began = time.monotonic()
            guard.hook()
            took = time.monotonic() - began
        return json.loads(out.getvalue())["hookSpecificOutput"] if out.getvalue() else {}, took

    def test_a_failure_from_another_machine_that_cannot_be_written_here_still_holds(self):
        self.gate(at="2026-12-25T01:00:00Z")
        (self.dir / "machines.json").write_text(json.dumps({"machines": [{"name": "far", "boundary": "shared"}]}))
        there = json.dumps({"at": "2026-12-25T02:00:00Z", "head": H, "repo": REPO, "pr": 7, "result": "FAIL", "missing": 1, "rows": ["Money: seen to fail"]})
        self.files.return_value = ["billing/charge.py"]
        locked_for_good(self, mr.path())
        with patch.object(machine_allocator, "run_hc", return_value=types.SimpleNamespace(returncode=0, stdout=there + "\n", stderr="")):
            said, took = self.hook()
        self.assertEqual(said.get("permissionDecision"), "deny", said)
        self.assertIn("Money: seen to fail", said["permissionDecisionReason"])
        self.assertIn("Not written", said["permissionDecisionReason"])
        self.assertLess(took, 8)

    def test_when_time_runs_out_the_row_about_it_waits_no_longer_either(self):
        self.gate()
        locked_for_good(self, mr.path())
        said, took = self.hook(LAST=1, verdict=lambda *_: time.sleep(30))
        self.assertEqual(said["permissionDecision"], "deny")
        self.assertIn("could not be judged", said["permissionDecisionReason"])
        self.assertLess(took, 8)

    def test_what_breaks_while_a_hold_is_written_down_does_not_lose_the_hold(self):
        self.gate("Money: missing", seen=["Money: missing"])
        self.files.return_value = ["billing/charge.py"]
        with patch.object(mr, "leave_held", side_effect=TypeError("x")):
            said, _ = self.hook()
        self.assertEqual(said.get("permissionDecision"), "deny")
        self.assertEqual([r["error"] for r in mr.events("merge-record-crash")], ["TypeError"])

    def test_every_other_writer_waits_for_the_lock_as_before(self):
        self.gate()
        self.program()
        self.hook()
        import orchestrator_log
        self.assertIsNone(orchestrator_log.LOCK_WAIT)
        file = mr.path()
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time\nf = open(sys.argv[1], 'a')\nfcntl.flock(f, fcntl.LOCK_EX)\n"
                                   "print('held', flush=True)\ntime.sleep(3)", str(file)], stdout=subprocess.PIPE, text=True)
        holder.stdout.readline()
        began = time.monotonic()
        self.gate(at="2026-12-25T05:00:00Z")
        self.assertGreater(time.monotonic() - began, guard.WAIT)
        holder.communicate()
        self.assertEqual(len(mr.rows()), 2)

    def test_the_last_moment_and_what_follows_stay_under_the_hosts_limit(self):
        settings = json.loads((ROOT / "settings.json").read_text())["hooks"]["PreToolUse"]
        limits = [HOST_S, *(h["timeout"] for one in settings for h in one["hooks"] if "merge-record-guard" in h["command"])]
        self.assertEqual(len(limits), 2)
        self.assertLessEqual(guard.LAST * guard.TRIES + guard.AFTER, min(limits) - 2, "2 s stay for the start of the program")
        self.assertLess(guard.WAIT, guard.LAST - guard.LIMIT + 1)


class AResultTheRecordCouldNotTake(Case):
    """29 Dec 2026: another machine's FAIL counted for the one merge that could not write it, and was gone for the next."""

    def merge(self, answer):
        out = io.StringIO()
        call = {"tool_name": "Bash", "cwd": str(self.dir), "tool_input": {"command": MERGE}}
        with patch.object(machine_allocator, "run_hc", return_value=answer), patch.object(guard, "done", lambda late: 0), \
                patch.object(guard.sys, "stdin", io.StringIO(json.dumps(call))), contextlib.redirect_stdout(out):
            guard.hook()
        return json.loads(out.getvalue())["hookSpecificOutput"] if out.getvalue() else {}

    def test_a_failure_from_there_still_holds_after_the_lock_is_gone_and_that_machine_is_silent(self):
        self.gate(at="2026-12-25T01:00:00Z")
        (self.dir / "machines.json").write_text(json.dumps({"machines": [{"name": "far", "boundary": "shared"}]}))
        there = json.dumps({"at": "2026-12-25T02:00:00Z", "head": H, "repo": REPO, "pr": 7, "result": "FAIL", "missing": 1, "rows": ["Money: seen to fail"]})
        holder = locked_for_good(self, mr.path(), seconds=4)
        said = self.merge(types.SimpleNamespace(returncode=0, stdout=there + "\n", stderr=""))
        self.assertEqual(said.get("permissionDecision"), "deny", said)
        holder.wait()
        silent = types.SimpleNamespace(returncode=1, stdout="", stderr="no route")
        said = self.merge(silent)
        self.assertEqual(said.get("permissionDecision"), "deny", said)
        self.assertIn("Money: seen to fail", said["permissionDecisionReason"])
        self.gate(head=H2)  # the next row written takes it in
        self.assertIn(("FAIL", "far"), [(r["result"], r.get("from")) for r in mr.parsed(mr.path().read_text())])
        self.assertEqual(mr.waiting(), [])
        self.assertIn("Money: seen to fail", self.merge(silent)["permissionDecisionReason"])

    def test_an_end_between_writing_it_in_and_removing_its_file_leaves_it_twice_and_never_loses_it(self):
        self.gate()
        mr.set_down({"at": "2026-12-25T02:00:00Z", "head": H, "repo": REPO, "pr": 7, "result": "FAIL", "rows": ["Money: seen to fail"], "from": "far"})
        with patch.object(Path, "unlink", side_effect=OSError("ended here")):
            self.gate(head=H2)
        self.assertEqual([r["head"] for r in mr.rows()].count(H), 3)
        self.assertIn("Money: seen to fail", self.held())
        self.gate(head=H2, at="2026-12-25T03:00:00Z")
        self.assertEqual(mr.waiting(), [])
        self.assertIn("Money: seen to fail", self.held())

    def test_one_that_gets_its_final_name_between_the_listing_and_the_reading_is_read(self):
        self.gate()
        mr.set_down({"at": "2026-12-25T02:00:00Z", "head": H, "repo": REPO, "pr": 7, "result": "FAIL", "rows": ["Money: seen to fail"], "from": "far"})
        (file, _, _), = mr.waiting()
        with patch.object(Path, "glob", return_value=[file.with_name(file.stem + ".x1_y2.half")]):  # the name it had when the folder was listed
            self.assertEqual([row["rows"] for _, row, _ in mr.waiting()], [["Money: seen to fail"]])

    def test_one_that_is_half_written_unreadable_or_too_large_holds_its_commit_until_a_newer_check(self):
        for name in (f"landing-gates.waiting-{H}-0.abc.half", f"landing-gates.waiting-{H}-0.json"):
            file = self.dir / name
            self.gate()
            file.write_text('{"at": "2026-12-25T02:00:00Z", "head": "55')
            self.assertIn(mr.UNREADABLE, self.held(), name)
            self.gate(head=H2)
            self.assertTrue(file.exists(), "what nobody could read is never removed")
            self.gate(at="2999-01-01T00:00:00Z")
            self.assertEqual(self.held(), "", name)
            file.unlink()
            (self.dir / "landing-gates.jsonl").unlink()
        self.gate()
        mr.set_down({"at": "2999-01-01T00:00:00Z", "head": H, "repo": REPO, "pr": 7, "result": "PASS", "rows": []})
        self.assertEqual(self.held(), "")
        with patch.object(mr, "MOST", 10):
            self.assertIn(mr.UNREADABLE, self.held())


class AnOriginNobodyCanRead(Case):
    """29 Dec 2026: `gh pr merge 7` with no -R passed when git took over 2 s: no origin read as a repository nobody follows."""
    BARE = f"gh pr merge 7 --match-head-commit {H} --squash"

    def git_says(self, script):
        (self.dir / "bin/git").write_text("#!/bin/sh\n" + script + "\n")
        (self.dir / "bin/git").chmod(0o755)

    def test_a_git_that_hangs_or_fails_holds_with_the_words_to_write_the_repository_out(self):
        for script in ("exec sleep 30", "echo 'fatal: detected dubious ownership' >&2; exit 128"):
            self.git_says(script)
            call = json.dumps({"tool_name": "Bash", "tool_input": {"command": self.BARE}, "cwd": str(self.dir)})
            p = subprocess.run([sys.executable, str(GUARD)], input=call, capture_output=True, text=True, timeout=HOST_S)
            said = json.loads(p.stdout)["hookSpecificOutput"] if p.stdout else {}
            self.assertEqual(said.get("permissionDecision"), "deny", (script, p.stdout, p.stderr))
            for part in ("git did not say which repository", "-R <owner/name>"):
                self.assertIn(part, said["permissionDecisionReason"])

    def test_a_folder_that_truly_has_no_origin_is_followed_by_nobody_as_before(self):
        self.assertEqual(self.held(self.BARE), "")  # no checkout at all
        subprocess.run(["git", "init", "-q", str(self.dir)], check=True)
        self.assertEqual(self.held(self.BARE), "")  # a checkout without a remote


if __name__ == "__main__":
    unittest.main(verbosity=1)
