#!/usr/bin/env python3
"""Repository-wide PR answers retain every authored PR, beyond the session and first page."""
from datetime import datetime, timezone, timedelta
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("pr_status", Path(__file__).with_name("pr_status.py"))
ps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ps)
NOW = datetime(2026, 12, 14, 21, 16, tzinfo=timezone(timedelta(hours=7)))


def pr(n, **kw):
    return dict(number=n, title=f"Change {n}", url=f"https://github.com/org/repo/pull/{n}",
                state="OPEN", isDraft=False, updatedAt="2026-12-14T10:00:00Z", mergedAt=None,
                author={"login": "owner"}, headRefOid="abc", mergeable="MERGEABLE",
                mergeStateStatus="CLEAN", reviewDecision="APPROVED", autoMergeRequest=None,
                commits={"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}, **kw)


def snapshot():
    return dict(repo="org/repo", viewer="owner", at=NOW.isoformat(),
                authored_open=list(range(1, 25)), review_requested=[24, 25], session_prs=[26],
                prs=[pr(n) for n in range(1, 27)])


class Coverage(unittest.TestCase):
    def test_all_24_authored_prs_and_review_and_session_rows_once(self):
        data = snapshot()
        answer = ps.render(data)
        ps.verify_answer(data, answer)
        self.assertEqual(sum(line.startswith("| [#") for line in answer.splitlines()), 26)
        for n in range(1, 27):
            self.assertEqual(answer.count(f"/pull/{n})"), 1)

    def test_reported_13_row_session_subset_is_rejected(self):
        data = snapshot()
        answer = ps.render(data)
        subset = "\n".join(line for line in answer.splitlines()
                           if not any(line.startswith(f"| [#{n} ") for n in range(14, 27)))
        with self.assertRaisesRegex(ValueError, "13 missing"):
            ps.verify_answer(data, subset)
        with self.assertRaisesRegex(ValueError, "duplicated"):
            ps.verify_answer(data, answer + "\n" + answer.splitlines()[4])

    def test_dropped_inventory_pr_is_rejected_too(self):
        data = snapshot()
        data["prs"].pop(0)
        with self.assertRaisesRegex(ValueError, "dropped required"):
            ps.render(data)

    def test_search_paginates_and_checks_server_total(self):
        pages = [{"data": {"search": {"issueCount": 124, "nodes": [pr(n) for n in ns]}}}
                 for ns in (range(1, 101), range(101, 125))]
        with patch.object(ps, "gh_json", return_value=pages) as read:
            self.assertEqual(len(ps.search("resolved-gh", Path("."), "query")), 124)
            args = read.call_args.args
            self.assertIn("--paginate", args)
            self.assertIn("--slurp", args)
        with patch.object(ps, "gh_json", return_value=pages[:1]):
            with self.assertRaisesRegex(RuntimeError, "100 of 124"):
                ps.search("gh", Path("."), "query")
        with patch.object(ps, "gh_json", return_value=[{"errors": [{"message": "unavailable"}]}]):
            with self.assertRaisesRegex(RuntimeError, "GraphQL errors"):
                ps.search("gh", Path("."), "query")

    def test_collect_unions_scopes_and_deduplicates(self):
        today = {**pr(27), "state": "MERGED", "mergedAt": "2026-12-13T18:00:00Z"}
        yesterday = {**pr(28), "state": "MERGED", "mergedAt": "2026-12-13T10:00:00Z"}
        def read(cli, root, *args):
            if args[0] == "repo":
                return {"nameWithOwner": "org/repo"}
            if args[1] == "user":
                return {"login": "owner"}
            return {"data": {"repository": {"pullRequest": pr(26)}}}
        with patch.object(ps, "gh_json", side_effect=read), patch.object(ps, "search", side_effect=[
                [pr(n) for n in range(1, 25)], [pr(24), pr(25)], [today, yesterday]]):
            data = ps.collect("gh", Path("."), None, [24, 26], NOW)
        self.assertEqual(data["authored_open"], list(range(1, 25)))
        self.assertEqual([r["number"] for r in data["prs"]], list(range(1, 28)))


class States(unittest.TestCase):
    def test_green_ci_alone_never_means_ready(self):
        p = pr(1)
        self.assertIn("verify landing gate", ps.status(p, {}, NOW)[0])
        proof = dict(head="abc", ready=True, gate="PASS")
        self.assertEqual(ps.status(p, proof, NOW)[0], "ready for your word: `merge #1`")
        self.assertIn("verify landing gate", ps.status(p, {**proof, "head": "old"}, NOW)[0])
        self.assertTrue(ps.status({**p, "mergeStateStatus": "BLOCKED"}, proof, NOW)[0].startswith('ready'))

    def test_blocked_draft_stale_and_merging_states(self):
        p = pr(1)
        self.assertEqual(ps.status({**p, "mergeable": "CONFLICTING"}, {}, NOW)[:3],
                         ("being built: verify landing gate / reviews (main merge runs before merge)", "pass", "yes"))
        self.assertEqual(ps.status({**p, "isDraft": True}, {}, NOW)[0], "draft parked")
        self.assertEqual(ps.status({**p, "autoMergeRequest": {"enabledAt": "now"}}, {}, NOW)[0], "merging")
        self.assertIn("stale >7 days", ps.status({**p, "updatedAt": "2026-12-01T00:00:00Z"}, {}, NOW)[0])
        state, ci, conflict, owner = ps.status(p, dict(head="abc", blocked_reason="owner review", owner="reviewer"), NOW)
        self.assertEqual((state, owner), ("blocked: owner review", "reviewer"))
        self.assertEqual(ps.status({**p, "commits": {"nodes": []}}, {}, NOW)[1], "unknown / no checks")
        self.assertEqual(ps.status({**p, "mergeable": "UNKNOWN"}, {}, NOW)[2], "unknown")

    def test_dirty_but_gated_is_ready_with_only_an_ending_fyi(self):
        p = {**pr(1), 'mergeStateStatus': 'DIRTY', 'mergeable': 'CONFLICTING'}
        proof = dict(head='abc', ready=True, gate='PASS')
        self.assertEqual(ps.status(p, proof, NOW)[0], 'ready for your word: `merge #1` (main merge runs before merge)')
        self.assertEqual(ps.status(p, {**proof, 'blocked_reason': 'needs main brought in'}, NOW)[0],
                         'ready for your word: `merge #1` (main merge runs before merge)')
        self.assertTrue(ps.status(p, {**proof, 'decision': 'choose the pricing rule'}, NOW)[0].startswith('needs your decision'))
        self.assertTrue(ps.status(p, {**proof, 'blocked_reason': 'provider login required'}, NOW)[0].startswith('blocked: provider login'))
        snapshot = dict(repo='org/repo', viewer='owner', at=NOW.isoformat(), authored_open=[1],
                        review_requested=[], session_prs=[], prs=[p])
        answer = ps.render(snapshot, {'1': proof})
        self.assertIn('ready for your word', answer)
        self.assertNotIn('DIRTY', answer)
        self.assertNotIn('Conflicts', answer)


if __name__ == "__main__":
    unittest.main()
