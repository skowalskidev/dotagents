#!/usr/bin/env python3
"""Offline: the other machine is a second home folder on this one, reached through the same bash line that ssh would carry.
mainstream: unittest, Python standard library, https://docs.python.org/3/library/unittest.html"""
import contextlib
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_there as there  # noqa: E402

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]


def git(folder, *words):
    return subprocess.run([*GIT, "-C", str(folder), *words], capture_output=True, text=True, check=True).stdout.strip()


class RunThere(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = Path(tmp.name).resolve()
        self.home, self.other, source = t / "home", t / "other", t / "origin/acme/shop"
        source.mkdir(parents=True)
        git(source, "init", "-q", "-b", "main")
        (source / ".gitignore").write_text(".env\nnode_modules\n"), (source / "a.txt").write_text("one\n"), (source / "package-lock.json").write_text("{}\n")
        git(source, "add", "-A"), git(source, "commit", "-qm", "first")
        for home in (self.home, self.other):
            (home / "dev").mkdir(parents=True)
            subprocess.run([*GIT, "clone", "-q", str(source), str(home / "dev/shop")], check=True)
        self.repo = self.home / "dev/shop"
        (self.other / "dev/shop/node_modules/pkg").mkdir(parents=True)
        (self.other / ".agents/bin").mkdir(parents=True), (self.other / ".local/bin").mkdir(parents=True)
        (self.other / ".agents/bin/local-capacity.py").write_text("import os, sys\ni = sys.argv.index('--')\nprint('line:', *sys.argv[1:i], flush=True)\nos.execvp(sys.argv[i + 1], sys.argv[i + 1:])\n")
        npm = self.other / ".local/bin/npm"
        npm.write_text('#!/bin/bash\necho "$PWD $*" >> "$HOME/npm"; mkdir -p node_modules; echo "$PWD" > "$(git rev-parse --git-path hooks)/pre-commit"\n'), npm.chmod(0o755)
        self.enter(mock.patch.dict(os.environ, {"HOME": str(self.home), "CLAUDE_CODE_SESSION_ID": "chat-1", "AGENT_TASK_PRIORITY": "low", "AGENT_HEAVY_HOLD_FILE": str(t / "none")}))
        self.enter(mock.patch.object(there.machine_allocator, "ssh_argv", return_value=["env", f"HOME={self.other}", "bash", "-c"]))

    def enter(self, patch):
        patch.start()
        self.addCleanup(patch.stop)

    def go(self, *words):
        with tempfile.TemporaryFile("w+") as out:
            keep = os.dup(1)
            os.dup2(out.fileno(), 1)
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    code = there.main(["--on", "mini", "--dir", str(self.repo), "--name", "Try 1", *words])
            finally:
                os.dup2(keep, 1), os.close(keep)
            out.seek(0)
            return code, out.read(), err.getvalue()

    def folder(self):
        return self.other / ".herdr/worktrees/shop/run-there-try-1"

    def test_the_folder_as_it_stands_runs_there_and_leaves_nothing(self):
        (self.repo / "a.txt").write_text("staged\n")
        git(self.repo, "add", "a.txt")
        (self.repo / "a.txt").write_text("not staged\n"), (self.repo / "new.txt").write_text("new\n"), (self.repo / ".env").write_text("KEY=secret\n")
        before = git(self.repo, "status", "--porcelain")
        code, out, _ = self.go("--", "cat a.txt new.txt; ls -A; ls node_modules; exit 7")
        self.assertEqual(code, 7, "the command's own exit code")
        self.assertTrue(out.startswith("line: run --owner chat-1 --priority low --wait-min 60\nnot staged\nnew\n"), out)
        self.assertIn("\npkg\n", out)
        self.assertNotIn(".env\n", out, "an ignored file stays home")
        self.assertEqual(git(self.repo, "status", "--porcelain"), before)
        self.assertEqual(git(self.repo, "show", ":a.txt"), "staged")
        self.assertFalse(self.folder().exists())
        for home in (self.home, self.other):
            self.assertEqual(git(home / "dev/shop", "for-each-ref", "refs/run-there"), "")
        self.assertFalse((self.other / "npm").exists(), "the same lock file: the packages are copied")

    def test_a_kept_folder_takes_the_next_state_and_done_removes_it(self):
        self.assertEqual(self.go("--keep", "--", "true")[0], 0)
        (self.repo / "package-lock.json").write_text('{"b": 1}\n')
        self.assertIn('{"b": 1}', self.go("--keep", "--", "cat", "package-lock.json")[1])
        self.assertEqual((self.other / "npm").read_text().splitlines(), [f"{self.folder()} ci --no-audit --no-fund"], "another lock file: installed")
        # 31 Dec 2026: an install there ran `lefthook install`, and the clone's hooks named a program in the folder that was then deleted.
        self.assertEqual([str(h) for h in self.other.rglob("hooks/pre-commit")], [], "the clone's own Git hooks stay as they were")
        self.assertEqual(self.go("--done")[0], 0)
        self.assertFalse(self.folder().exists())
        self.assertEqual(self.go("--done")[0], 0, "a second time finds nothing")

    def test_a_machine_without_a_clone_of_this_very_repo_gets_nothing(self):
        git(self.other / "dev/shop", "remote", "set-url", "origin", "https://github.com/other/shop.git")
        code, out, said = self.go("--", "true")
        self.assertEqual((code, out), (there.NOT_STARTED, ""))
        self.assertIn("mini has no clone of acme/shop at ~/dev/shop", said)
        self.assertFalse((self.other / ".herdr").exists())

    def test_a_job_there_ends_with_the_run_here(self):
        """31 Dec 2026: ssh without a terminal left the job there running after its caller was gone."""
        for sign, left in ((signal.SIGKILL, True), (signal.SIGTERM, False)):  # only a killed one can't take its folder away
            start = ("import sys, unittest.mock as m; sys.path.insert(0, %r); import run_there as t; m.patch.object(t.machine_allocator, 'ssh_argv', "
                     "return_value=['env', 'HOME=%s', 'bash', '-c']).start(); sys.exit(t.main(sys.argv[1:]))" % (str(Path(there.__file__).parent), self.other))
            run = subprocess.Popen([sys.executable, "-c", start, "--on", "mini", "--dir", str(self.repo), "--name", "Try 1", "--", "echo $$ > pid; exec sleep 300"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            pid = self.wait_for(lambda: (self.folder() / "pid").exists() and (self.folder() / "pid").read_text().strip())
            run.send_signal(sign)
            run.wait(30)
            self.wait_for(lambda: subprocess.run(["ps", "-p", pid], capture_output=True).returncode)
            self.assertEqual(self.folder().exists(), left)
            (self.folder() / "pid").unlink(missing_ok=True)

    def wait_for(self, seen):
        end = time.time() + 30
        while time.time() < end:
            got = seen()
            if got:
                return got
            time.sleep(0.1)
        self.fail("not within 30 s")

    def test_one_repo_in_every_spelling(self):
        self.assertEqual({there.slug(u) for u in ("https://github.com/Acme/shop.git", "git@github.com:acme/shop", "ssh://git@github.com/Acme/Shop.git/")}, {"acme/shop"})


if __name__ == "__main__":
    unittest.main()
