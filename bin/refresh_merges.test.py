#!/usr/bin/env python3
"""Replay the 10 Dec 2026 stack history: a child re-merged its parent at every parent move.

On that day each branch of a 9-PR stack gained 8-10 merge commits ("Merge the updated parent branch into
a child" at 03:03, 11:37, 11:47, 12:54, 15:06, 16:57, 17:42, 18:12) while CI was green; 5 per branch
merged with no conflict. The audit must fail that branch and pass a control branch with one clean
merge plus one conflict merge.

Then the default branch: on 31 Dec 2026 finished PRs nobody had ordered merged took main in all day, most of
those joins with no conflict. Before his merge word the check refuses one, conflict or not.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import refresh_merges  # noqa: E402
import config_home  # noqa: E402
import decision_ledger  # noqa: E402
import monitoring_only  # noqa: E402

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
        r.run("branch", "-m", "main", "parent")
        args = ["check", "--repo", str(r.root), "parent"]
        self.assertEqual(refresh_merges.main(args), 1)
        self.assertEqual(refresh_merges.main([*args, "--ci", "red"]), 0)
        r.commit("shared.txt", "pr side\n", "pr edits shared", f"{today}T00:21:00")
        r.run("checkout", "-q", "parent")
        r.commit("shared.txt", "parent side\n", "parent edits shared", f"{today}T00:22:00")
        r.run("checkout", "-q", "pr")
        self.assertEqual(refresh_merges.main(args), 0)

class DefaultBranchNeedsHisWord(unittest.TestCase):
    """A finished PR that conflicts with main: no join before his merge word, its one join with it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        (base / "repo").mkdir()
        self.repo = r = Repo(base / "repo")
        r.run("remote", "add", "origin", "https://github.com/o/r.git")
        r.commit("shared.txt", "one\n", "shared", "2026-12-20T09:00:00")
        r.run("checkout", "-q", "-b", "pr")
        r.commit("shared.txt", "pr side\n", "pr edit", "2026-12-20T10:00:00")
        r.run("checkout", "-q", "main")
        r.commit("shared.txt", "main side\n", "main edits shared", "2026-12-20T11:00:00")
        r.commit("helper.txt", "h\n", "main gets a helper", "2026-12-20T11:30:00")
        r.run("checkout", "-q", "pr")
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
        env["DECISION_LEDGER_HOME"] = str(base / "state")
        for patcher in (patch.dict(os.environ, env, clear=True),
                        patch.object(monitoring_only, "spec_for", return_value=(None, "")),
                        patch.object(config_home, "is_home", return_value=(True, "test"))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def check(self, *more: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = refresh_merges.main(["check", "--repo", str(self.repo.root), *more, "main"])
        return code, out.getvalue()

    def order(self, **more):
        decision_ledger.append(self.repo.root, {"t": "decision", "id": "a1", "action": "merge", "target": "7",
                                                "condition": "now", "quote": "merge #7", **more})

    def test_a_conflict_without_his_word_is_refused(self):
        for more in (("--pr", "7"), ()):
            code, said = self.check(*more)
            self.assertEqual(code, 1, said)
            self.assertIn("ready, joins on your word", said)

    def test_his_word_for_this_pr_allows_the_join(self):
        self.order()
        self.assertEqual(self.check("--pr", "7")[0], 0)
        self.assertEqual(self.check("--pr", "8")[0], 1, "a word for another PR")

    def test_a_conditional_word_is_said_with_its_condition(self):
        self.order(condition="when_done", condition_text="the sale is over", quote="merge #7 when the sale is over")
        code, said = self.check("--pr", "7")
        self.assertEqual(code, 0, said)
        self.assertIn("join only if that is true now", said)

    def test_a_word_that_puts_another_pr_first_waits_for_it(self):
        self.order(quote="merge #7 once #6 is merged", condition="when_done")
        self.assertEqual(self.check("--pr", "7")[0], 1)

    def test_a_record_that_cannot_be_read_holds_nothing_and_says_so(self):
        with patch.object(decision_ledger, "replay", side_effect=OSError("the config database was not read yet")):
            code, said = self.check("--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("cannot be read here", said)

    def test_a_machine_that_does_not_hold_his_words_holds_nothing_and_says_so(self):
        with patch.object(config_home, "is_home", return_value=(False, "a worker machine")):
            code, said = self.check("--pr", "7")
        self.assertEqual(code, 0)
        self.assertIn("does not hold his words", said)

    def test_a_worktree_folder_that_is_gone_still_refuses(self):
        gone = self.repo.root.parent / "gone"
        self.repo.run("worktree", "add", "-q", "--detach", str(gone))
        shutil.rmtree(gone)
        code, said = self.check("--pr", "7")
        self.assertEqual(code, 1, said)

    def test_a_failed_look_for_standing_leave_is_said_and_refuses(self):
        with patch.object(refresh_merges, "standing", side_effect=OSError("no answer")):
            code, said = self.check("--pr", "7")
        self.assertEqual(code, 1, said)
        self.assertIn("could not be read", said)

    def test_code_on_main_this_work_needs_may_come_in(self):
        self.assertEqual(self.check("--needs", "helper.txt")[0], 0)
        self.assertEqual(self.check("--needs", "pr.txt")[0], 1)


if __name__ == "__main__":
    unittest.main()
