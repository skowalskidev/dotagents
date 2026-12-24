#!/usr/bin/env python3
"""Exercise ownership and expected-tip deletion on real throwaway Git repositories."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import task_refs as refs


class TaskRefsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "receipts"
        self.git("init", "-q")
        self.env = {**os.environ, "GIT_AUTHOR_NAME": "fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
                    "GIT_COMMITTER_NAME": "fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}
        tree = self.git("mktree", input="")
        self.one = self.git("commit-tree", tree, input="one\n")
        self.two = self.git("commit-tree", tree, input="two\n")

    def git(self, *args, input=None):
        return subprocess.run(["git", "-C", str(self.repo), *args], input=input, text=True,
                              capture_output=True, check=True, env=getattr(self, "env", None)).stdout.strip()

    def create(self, owner, name, oid=None):
        return refs.create(self.repo, owner, name, oid or self.one, self.state)

    def clean(self, owner):
        return refs.cleanup(self.repo, owner, self.state)

    def test_exact_owner_cleanup_preserves_fifteen_other_sessions(self):
        self.create("mine", "refs/tmp/mine")
        for number in range(15):
            self.create("other-" + str(number), "refs/tmp/other-" + str(number))
        self.git("update-ref", "refs/tmp/unrecorded", self.one)
        self.assertEqual(self.clean("mine")[0]["result"], "deleted")
        self.assertEqual(len(self.git("for-each-ref", "--format=%(refname)", "refs/tmp").splitlines()), 16)
        self.assertEqual(self.clean("mine"), [])

    def test_a_receipt_names_the_session_and_a_hold_keeps_the_ref(self):
        with patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-one"}):
            self.create("mine", "refs/tmp/mine")
        with refs.receipts(self.repo, self.state) as (data, _save):
            self.assertEqual(data["refs"]["refs/tmp/mine"]["session"], "session-one")
        kept = refs.cleanup(self.repo, "mine", self.state, hold=lambda oid: "still needed")
        self.assertEqual(kept[0]["result"], "retained: still needed")
        self.assertEqual(self.git("rev-parse", "refs/tmp/mine"), self.one)
        self.assertEqual(refs.cleanup(self.repo, "mine", self.state, hold=lambda oid: "")[0]["result"], "deleted")

    def test_existing_ref_never_becomes_owned(self):
        self.git("update-ref", "refs/tmp/already", self.one)
        with self.assertRaises(ValueError):
            self.create("mine", "refs/tmp/already")
        self.assertEqual(self.clean("mine"), [])
        self.assertEqual(self.git("rev-parse", "refs/tmp/already"), self.one)

    def test_a_temporary_ref_without_a_receipt_is_named_and_kept(self):
        self.create("one", "refs/tmp/mine")
        self.git("update-ref", "refs/qg/loose", self.two)
        self.git("update-ref", "refs/heads/kept", self.two)
        self.assertEqual(refs.unrecorded(self.repo, self.state), ["refs/qg/loose"])
        self.assertEqual(self.git("rev-parse", "refs/qg/loose"), self.two)

    def test_changed_tip_is_retained_with_receipt(self):
        self.create("mine", "refs/tmp/moved")
        self.git("update-ref", "refs/tmp/moved", self.two)
        self.assertIn("retained:", self.clean("mine")[0]["result"])
        self.assertEqual(self.git("rev-parse", "refs/tmp/moved"), self.two)
        self.assertIn("retained:", self.clean("mine")[0]["result"])

    def test_racing_writer_cannot_be_deleted(self):
        self.create("mine", "refs/tmp/race")
        original = refs.git
        def raced(repo, *args, **kwargs):
            if args[:3] == ("update-ref", "--no-deref", "-d"):
                self.git("update-ref", "refs/tmp/race", self.two)
            return original(repo, *args, **kwargs)
        with patch.object(refs, "git", side_effect=raced):
            self.assertIn("retained:", self.clean("mine")[0]["result"])
        self.assertEqual(self.git("rev-parse", "refs/tmp/race"), self.two)

    def test_symbolic_ref_preserves_target(self):
        self.create("mine", "refs/tmp/link")
        self.git("update-ref", "-d", "refs/tmp/link")
        self.git("update-ref", "refs/heads/protected", self.one)
        self.git("symbolic-ref", "refs/tmp/link", "refs/heads/protected")
        self.assertIn("symbolic", self.clean("mine")[0]["result"])
        self.assertEqual(self.git("rev-parse", "refs/heads/protected"), self.one)

    def test_pending_creation_is_not_deletion_authority(self):
        self.create("mine", "refs/tmp/pending")
        receipt = next(self.state.glob("*.json"))
        data = json.loads(receipt.read_text())
        data["refs"]["refs/tmp/pending"]["phase"] = "pending"
        receipt.write_text(json.dumps(data))
        self.assertIn("incomplete", self.clean("mine")[0]["result"])
        self.assertEqual(self.git("rev-parse", "refs/tmp/pending"), self.one)

    def test_absent_ref_closes_receipt(self):
        self.create("mine", "refs/tmp/gone")
        self.git("update-ref", "-d", "refs/tmp/gone")
        self.assertEqual(self.clean("mine")[0]["result"], "absent")
        self.assertEqual(self.clean("mine"), [])

    def test_worktrees_share_receipts_without_touching_workspace(self):
        self.git("update-ref", "refs/heads/main", self.one)
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        worktree = self.root / "worktree"
        self.git("worktree", "add", "--detach", str(worktree), self.one)
        (worktree / "untracked").write_text("preserve\n")
        before = subprocess.check_output(["git", "-C", str(worktree), "status", "--porcelain"])
        refs.create(worktree, "mine", "refs/tmp/worktree", self.one, self.state)
        self.assertEqual(self.clean("mine")[0]["result"], "deleted")
        self.assertEqual(subprocess.check_output(["git", "-C", str(worktree), "status", "--porcelain"]), before)
        self.assertEqual((worktree / "untracked").read_text(), "preserve\n")
        self.assertTrue((worktree / ".git").is_file())

    def test_protected_refs_and_wildcards_are_rejected(self):
        for ref in ("HEAD", "refs/heads/main", "refs/tags/tag", "refs/remotes/origin/main",
                    "refs/replace/object", "refs/tmp/*"):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                self.create("mine", ref)

    def test_per_worktree_ref_namespaces_are_rejected_before_receipts(self):
        for namespace in ("refs/worktree", "refs/bisect", "refs/rewritten"):
            for ref in (namespace, namespace + "/review"):
                with self.subTest(ref=ref), self.assertRaises(ValueError):
                    self.create("mine", ref)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)"), "")


if __name__ == "__main__":
    unittest.main()
