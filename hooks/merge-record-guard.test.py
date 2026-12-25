#!/usr/bin/env python3
"""hooks/merge-record-guard.py and bin/merge_record.py, driven the way the harness drives them. The 2026-12-10 hand-backs are
replayed as the merges they were about: #2076 over a BLOCKED standard record, #2036 over a PASS light on a branch checked at
standard, #2057 with CI red (no PASS recorded). No test reaches gh, hc or a network: both names are stubs that fail loudly."""

import argparse
import contextlib
import importlib.util
import io
import json
import os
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
               "AGENT_SEATS": json.dumps([{"address": "t1", "labels": {"role": "orchestrator"}}]), "AGENT_DELEGATED_WORKER": "0"}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        known = patch.object(boundaries, "identity", return_value={"profiles": {"home": {"owner": True}, "client": {"match": ["clientorg"]}}})
        known.start()
        self.addCleanup(known.stop)
        runs = patch.object(mr, "terminal_session", return_value="")  # no test asks a live terminal
        self.runs = runs.start()
        self.addCleanup(runs.stop)

    def tearDown(self):
        self.assertFalse((self.dir / "called").exists(), "a test reached gh or hc")

    def gate(self, *rows, head=H, pr=7, at="2026-12-25T01:00:00Z", **more):
        return mr.add({"at": at, "repo": REPO, "pr": pr, "head": head, "source": "gate", "result": "FAIL" if rows else "PASS",
                       "missing": len(rows), "rows": list(rows), "seen": [], "no_agent": [], **more})

    def stages(self, result, tier, why="", at="2026-12-25T01:00:01Z", head=H, **more):
        return mr.add({"at": at, "repo": REPO, "branch": "feat", "head": head, "source": "stages", "tier": tier, "result": result,
                       "rows": [f"Stages: {why}"] if why else [], **more})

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
            self.assertIn("Screenshots", self.held(f"cd shop && {MERGE}"))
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
        for command in (f'echo "{MERGE}"', f"hc send t1 'ready: merge #7 at {H}'", "gh pr merge 7 -R o/shop --disable-auto", "gh pr merge --help",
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
        self.gate("Review: one reader", "Reuse: missing")
        self.assertEqual(self.waive("--why", "both rows are about text", "--order", "o1", "--rows", "review")[0], 0)
        self.assertIn("Reuse: missing", self.held())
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
            landing.record_result(REPO, 7, H, [landing.Seen(row), f"Reuse: no table {n}"])
            self.refused("what was seen to fail", row.split(":")[0])
            self.assertEqual(self.waive("--why", "the table comes later", "--rows", "reuse")[0], 0)
            self.assertIn(row[:60], self.held())

    def test_a_waiver_written_for_such_a_row_opens_nothing_at_the_merge(self):
        self.gate("Review: one reader", "Money: missing", "Reuse: no table", seen=["Review: one reader"])
        mr.add({"repo": REPO, "pr": 7, "head": H, "source": "waiver", "result": "WAIVED", "rows": ["Review: one reader", "Money: missing", "Reuse: no table"],
                "waiver": {"by": "orchestrator"}})
        held = self.held()
        self.assertEqual([part in held for part in ("Review: one reader", "Money: missing", "Reuse: no table")], [True, True, False])

    def test_the_gate_marks_what_it_saw_fail_and_what_no_agent_leaves_open_on_the_whole_text(self):
        landing = mr.landing_gate()
        self.assertIsInstance(landing.failed_scenarios("| Scenario | Kind | Verdict |\n|---|---|---|\n| pay | CHANGED | FAIL |")[0], landing.Seen)
        self.assertIsInstance(landing.check_review(f"- Claude reader: a1 head {H}: FIX; output: /tmp/a.md", H)[0], landing.Seen)
        self.assertIsInstance(landing.check_regression("| File | Result |\n|---|---|\n| a.py | FAIL |", ["a.py"])[0], landing.Seen)
        self.assertNotIsInstance(landing.check_regression(None, ["a.py"])[0], landing.Seen)
        landing.record_result(REPO, 7, H, ["Review: " + "x" * 195 + " open blocking result", "Reuse: none"])
        self.assertEqual([t[:9] for t in mr.rows()[-1]["no_agent"]], ["Review: x"])
        self.refused("no agent leaves open", args=("--why", "I think it is fine", "--rows", "review"))

    def test_a_row_without_its_marks_is_not_waived(self):
        mr.add({"repo": REPO, "pr": 7, "head": H, "source": "gate", "result": "FAIL", "missing": 1, "rows": ["Reuse: no table"]})
        self.refused("no agent leaves open")

    def test_a_stage_row_is_missing_evidence_only_when_it_says_nothing_else(self):
        self.gate()
        for said, waivable in (("Not run: sk:ship-review, sk:ship-pr", True), ("Not run: ship-review; stood in for by the open PR: sk:ship-screenshot-changes", True),
                               ("Not run: sk:ship-review; the refund path double charges", False), ("entitlement check failed", False),
                               ("All stages ran; a reader said FIX", False), ("Not run: sk:ship-verify-with-prod-data", False)):
            self.record_stages("BLOCKED", said)
            self.assertEqual(self.waive("--why", "the second is on its way")[0], 0 if waivable else 2, said)

    def test_a_role_taken_from_another_terminal_is_refused(self):
        self.gate("Reuse: no table")
        self.runs.return_value = "s-of-the-orchestrator"
        self.refused("terminal t1 runs another session than this one")
        self.assertEqual(self.runs.call_args.args, ("t1",))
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
            with patch.object(guard, "problem", side_effect=TypeError("x")), patch.object(sys, "stdin", said), self.assertRaises(TypeError):
                guard.hook()
            self.assertEqual(len(self.lines()), before + 1)
            row = self.lines()[-1]
            self.assertEqual((row["event"], row["repo"], row["pr"], row["error"]), ("merge-record-crash", REPO, "7", "TypeError"))
        self.assertEqual(len(mr.rows()), 1, "a crash is no result")
        self.assertEqual([len(mr.crashes(r, "2026", "2999")) for r in (REPO, "o/tool")], [3, 0])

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


if __name__ == "__main__":
    unittest.main(verbosity=1)
