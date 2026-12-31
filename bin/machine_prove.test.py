#!/usr/bin/env python3
"""Offline tests for machine_prove.py: a small repo, stand-ins for each program, no container, simulator or model call."""
from functools import partial
from http.server import SimpleHTTPRequestHandler
import json
import os
from pathlib import Path
from socketserver import ThreadingTCPServer
import subprocess
import sys
import tempfile
import threading
import unittest

PROVE = Path(__file__).with_name("machine_prove.py")


class Prove(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.repo, self.bin, self.out = self.root / "repo", self.root / "bin", self.root / "out"
        for file, text in (("site/package.json", "{}"), ("site/node_modules/x", ""), ("site/a.test.ts", "1"), ("site/longer.test.ts", "123"),
                           ("db/a_test.ts", "1")):
            (self.repo / file).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / file).write_text(text)
        subprocess.run("git init -q && git add -A", shell=True, cwd=self.repo, check=True)
        self.bin.mkdir()

    def program(self, name, text):
        (self.bin / name).write_text(f"#!/bin/bash\n{text}\n")
        (self.bin / name).chmod(0o755)

    def run_it(self, *more):
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}"}
        return subprocess.run([sys.executable, str(PROVE), str(self.repo), "--out", str(self.out), *more], env=env, capture_output=True, text=True, timeout=60)

    def test_each_kind_is_a_row_that_the_readiness_gate_reads(self):
        self.program("npx", 'echo "$@"')
        self.program("deno", "exit 1")
        done = self.run_it("--only", "web,database,functions,browser")
        table = (self.out / "pass-table.md").read_text()
        self.assertEqual(done.returncode, 1)
        self.assertIn("| 8 web unit test | PASS |", table)
        self.assertEqual((self.out / "web.log").read_text().strip(), "vitest run a.test.ts", "the smallest real test")
        self.assertIn("Not in this repo or not on this machine: functions test (deno), browser: a page opens", done.stdout)
        sys.path.insert(0, str(PROVE.parent))
        import machine_allocator
        self.assertEqual([row.split("|")[1].strip() for row in machine_allocator.failing_rows(table)], ["8 database test (deno)"])

    def test_a_reader_passes_only_when_it_read_the_new_word(self):
        self.program("claude", 'echo "I cannot read that file"')
        self.program("codex", 'while [ "$1" != -o ]; do shift; done; cat "$OUT/word" > "$2"')
        done = self.run_it("--only", "claude,codex")
        self.assertIn("| 8 reader: Claude | FAIL |", done.stdout)
        self.assertIn("| 8 reader: Codex | PASS |", done.stdout)

    def stack(self, answers):
        """A repo with a local stack whose API and web app answer, or do not; the browser is a stand-in that only counts its calls."""
        served = self.root / "served"
        (served / "auth/v1").mkdir(parents=True)
        (served / "app").write_text("page")
        if answers:
            (served / "auth/v1/health").write_text("ok")
        server = ThreadingTCPServer(("127.0.0.1", 0), partial(Quiet, directory=str(served)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"local:up": "x", "local:web": "x"}}))
        (self.repo / ".context").mkdir()
        (self.repo / ".context/local-stack.json").write_text(json.dumps({"webUrl": url, "apiUrl": url}))
        self.program("npm", "[ \"$1\" = run ] && exec sleep 30")
        self.program("node", f'printf "%s\\n" "${{@: -1}}" >> {self.root}/browser; ls {self.repo}/answers >> {self.root}/browser 2>&1')

    def test_a_row_on_the_stack_fails_when_the_stack_is_down_although_the_page_opens(self):
        self.stack(answers=False)
        done = self.run_it("--only", "browser", "--walks", str(self.root / "none"))
        self.assertIn("| 8 browser: a page opens | FAIL |", done.stdout)
        self.assertIn("the local stack does not answer", (self.out / "browser.log").read_text())
        self.assertFalse((self.root / "browser").exists(), "no browser is started for it")

    def test_a_stack_that_never_came_up_or_a_failed_preparation_is_a_failed_row_and_no_crash(self):
        self.stack(answers=True)
        walks = self.root / "walks"
        walks.mkdir()
        (walks / "prepare").touch(0o755)
        for reason, script in (("exit status 3", "exit 3"), ("local-stack.json", "exit 0")):
            (walks / "prepare").write_text(f"#!/bin/bash\n{script}\n")
            done = self.run_it("--only", "browser", "--walks", str(walks))
            self.assertIn("| 8 browser: a page opens | FAIL |", done.stdout, done.stderr)
            self.assertIn(reason, (self.out / "browser.log").read_text())
            (self.repo / ".context/local-stack.json").unlink(missing_ok=True)

    def test_the_repos_own_walk_is_used_named_and_leaves_the_checkout_as_it_was(self):
        self.stack(answers=True)
        walks = self.root / "walks"
        walks.mkdir()
        (walks / "web.mjs").write_text("export default async () => {}")
        (walks / "prepare").write_text('#!/bin/bash\necho 1 > "$1/answers"; echo answers\n')
        (walks / "prepare").chmod(0o755)
        done = self.run_it("--only", "browser", "--walks", str(walks))
        self.assertIn("| 8 browser: signed-in walk on the stack | PASS |", done.stdout, (self.out / "browser.log").read_text())
        self.assertEqual((self.root / "browser").read_text().split(), [str(walks / "web.mjs"), str(self.repo / "answers")], "it got the walk, prepared")
        self.assertFalse((self.repo / "answers").exists())


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


if __name__ == "__main__":
    unittest.main()
