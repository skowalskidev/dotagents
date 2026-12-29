#!/usr/bin/env python3
"""Replay the 10 Dec 2026 stack history: a child re-merged its parent at every parent move.

On that day each branch of a 9-PR stack gained 8-10 merge commits ("Merge the updated parent branch into
a child" at 03:03, 11:37, 11:47, 12:54, 15:06, 16:57, 17:42, 18:12) while CI was green; 5 per branch
merged with no conflict. The audit must fail that branch and pass a control branch with one clean
merge plus one conflict merge.
"""
from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import refresh_merges  # noqa: E402

TIMES = ["03:03", "11:37", "11:47", "12:54", "15:06", "16:57", "17:42", "18:12"]


class Repo:
    def __init__(self, root: Path):
        self.root = root
        self.run("init", "-q", "-b", "main")
        self.run("config", "user.email", "t@example.invalid")
        self.run("config", "user.name", "t")
        self.run("config", "commit.gpgsign", "false")
        self.commit("base.txt", "base\n", "base", "2026-12-09T10:00:00")

    def run(self, *args: str, when: str | None = None) -> str:
        env = dict(os.environ)
        if when:
            env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = when
        return subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True,
                              check=True, env=env).stdout.strip()

    def commit(self, name: str, text: str, msg: str, when: str) -> None:
        (self.root / name).write_text(text)
        self.run("add", name)
        self.run("commit", "-q", "-m", msg, when=when)

    def merge(self, source: str, msg: str, when: str, conflict_side: str | None = None) -> None:
        result = subprocess.run(["git", "-C", str(self.root), "merge", "-q", "--no-ff", "-m", msg, source],
                                capture_output=True, text=True,
                                env={**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when})
        if result.returncode:
            (self.root / "shared.txt").write_text(conflict_side or "resolved\n")
            self.run("add", "shared.txt")
            self.run("commit", "-q", "--no-edit", when=when)


def stack_churn(repo: Repo, day: str) -> None:
    repo.run("checkout", "-q", "-b", "parent")
    repo.commit("parent.txt", "p0\n", "parent work", f"{day}T02:00:00")
    repo.run("checkout", "-q", "-b", "child")
    repo.commit("child.txt", "c0\n", "child work", f"{day}T02:30:00")
    for i, t in enumerate(TIMES):
        repo.run("checkout", "-q", "parent")
        repo.commit("parent.txt", f"p{i + 1}\n", f"parent fix {i}", f"{day}T{t}:00")
        repo.run("checkout", "-q", "child")
        repo.merge("parent", "Merge the updated parent branch into child", f"{day}T{t}:30")


class ReplayTenDecember(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def audit(self, *branches: str, ci: str = "green") -> int:
        return refresh_merges.main(["audit", "--repo", str(self.repo.root), "--day", "2026-12-10",
                                    "--ci", ci, *branches])

    def test_eight_clean_parent_merges_fail(self):
        stack_churn(self.repo, "2026-12-10")
        rows = refresh_merges.refresh_merges(str(self.repo.root), "child", dt.date(2026, 12, 10))
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(clean for *_, clean in rows))
        self.assertEqual(self.audit("child"), 1)

    def test_red_ci_is_not_failed(self):
        stack_churn(self.repo, "2026-12-10")
        self.assertEqual(self.audit("child", ci="red"), 0)

    def test_control_one_clean_one_conflict_passes(self):
        r = self.repo
        r.commit("shared.txt", "one\n", "shared", "2026-12-09T11:00:00")
        r.run("checkout", "-q", "-b", "pr")
        r.commit("shared.txt", "pr side\n", "pr edit", "2026-12-10T09:00:00")
        r.run("checkout", "-q", "main")
        r.commit("other.txt", "x\n", "main moves", "2026-12-10T10:00:00")
        r.run("checkout", "-q", "pr")
        r.merge("main", "Merge main at merge prep", "2026-12-10T10:30:00")
        r.run("checkout", "-q", "main")
        r.commit("shared.txt", "main side\n", "main edits shared", "2026-12-10T12:00:00")
        r.run("checkout", "-q", "pr")
        r.merge("main", "Merge main: conflict in shared.txt", "2026-12-10T12:30:00")
        rows = refresh_merges.refresh_merges(str(r.root), "pr", dt.date(2026, 12, 10))
        self.assertEqual([clean for *_, clean in rows], [False, True])
        self.assertEqual(self.audit("pr"), 0)

    def test_check_refuses_third_clean_merge_today_and_allows_conflict(self):
        today = dt.date.today().isoformat()
        r = self.repo
        r.commit("shared.txt", "one\n", "shared", f"{today}T00:01:00")
        r.run("checkout", "-q", "-b", "pr")
        r.commit("pr.txt", "pr\n", "pr work", f"{today}T00:02:00")
        for i in range(2):
            r.run("checkout", "-q", "main")
            r.commit(f"m{i}.txt", "m\n", f"main {i}", f"{today}T00:1{i}:00")
            r.run("checkout", "-q", "pr")
            r.merge("main", f"Merge main {i}", f"{today}T00:1{i}:30")
        r.run("checkout", "-q", "main")
        r.commit("m9.txt", "m\n", "main again", f"{today}T00:20:00")
        r.run("checkout", "-q", "pr")
        args = ["check", "--repo", str(r.root), "main"]
        self.assertEqual(refresh_merges.main(args), 1)
        self.assertEqual(refresh_merges.main([*args, "--ci", "red"]), 0)
        r.commit("shared.txt", "pr side\n", "pr edits shared", f"{today}T00:21:00")
        r.run("checkout", "-q", "main")
        r.commit("shared.txt", "main side\n", "main edits shared", f"{today}T00:22:00")
        r.run("checkout", "-q", "pr")
        self.assertEqual(refresh_merges.main(args), 0)


class UnreadPolicyInventory(unittest.TestCase):
    def test_an_unpinned_refresh_is_advised_when_policy_inventory_is_unreadable(self):
        import decision_ledger
        import monitoring_only
        import obligations
        import orchestrator_log
        pr = dict(number='7', repo='o/r', head='a'*40)
        one = dict(what='main joined in', cwd=None, pr='7', branch='', repo='o/r')
        with mock.patch.object(refresh_merges, 'pull_request', return_value=pr), \
             mock.patch.object(decision_ledger, 'root_of', return_value=Path('/fixture')), \
             mock.patch.object(decision_ledger, 'merge_orders', return_value=[]) as orders, \
             mock.patch.object(monitoring_only, 'origin_slug', return_value='o/r'), \
             mock.patch.object(monitoring_only, 'spec_for', return_value=({}, None)), \
             mock.patch.object(decision_ledger, 'policy_states', side_effect=decision_ledger.PolicyStateUnavailable('unreadable')), \
             mock.patch.object(obligations, 'store_state', return_value=({}, {})), \
             mock.patch.object(orchestrator_log, 'signal') as signal:
            self.assertIn('Too early: main joined in', refresh_merges.early(one))
            signal.assert_called_once()
            orders.return_value = [{'id': 'finite-order'}]
            self.assertEqual(refresh_merges.early(one), '', 'an existing finite merge order still carries the command')
            signal.assert_called_once()


if __name__ == "__main__":
    unittest.main()
