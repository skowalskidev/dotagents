#!/usr/bin/env python3
"""Tests for bin/tab_resume.py: what the terminal is told, and that nothing of it reaches the chat."""
import atexit
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_own = tempfile.mkdtemp(prefix="test-state-")  # never this machine's own log
atexit.register(shutil.rmtree, _own, True)
os.environ["AGENT_ORCHESTRATOR_LOG"] = _own + "/log.jsonl"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_rotate as sr  # noqa: E402
import tab_resume as tr  # noqa: E402


class Report(unittest.TestCase):
    def test_the_frame_holds_command_folder_and_a_digest_over_the_token(self):
        argv = ["env", "CLAUDE_CONFIG_DIR=/home/a/.claude-own", "/home/a/claude-launch.py", "--resume", "id 1"]
        made = tr.frame(argv, "/home/a/shop é", 42, "secret", 1000.9).decode()
        body, mac = made[len("\x1b]7577;"):-1].rsplit(":mac=", 1)
        self.assertEqual((made[:7], made[-1]), ("\x1b]7577;", "\x07"))
        self.assertEqual(mac, hashlib.sha256((body + ":secret").encode()).hexdigest())
        parts = dict(p.split("=", 1) for p in body.split(":"))
        self.assertEqual((parts["pid"], parts["time"]), ("42", "1000"))
        self.assertEqual([base64.b64decode(a).decode() for a in parts["argv"].split(",")], argv)
        self.assertEqual(base64.b64decode(parts["cwd"]).decode(), "/home/a/shop é")
        self.assertNotIn("secret", made)

    def test_what_herdr_would_drop_is_not_sent(self):
        for argv in ([], ["a"] * 65, ["a\nb"], ["x" * 9000]):
            self.assertIsNone(tr.frame(argv, "/", 1, "t", 1))
        self.assertIsNone(tr.frame(["a"], "/x\x1b", 1, "t", 1))

    def test_the_command_is_this_chat_on_its_own_login_without_its_first_prompt(self):
        info = {"address": "t1", "argv": ["env", "CLAUDE_CONFIG_DIR=/old", "/x/claude-launch.py", "--settings", "/s.json", "do the work"], "labels": {}}
        with mock.patch.object(sr, "detail", return_value=info), mock.patch.object(sr, "latest", return_value={}), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/home/a/.claude-own"}):
            got = tr.command({"session_id": "abc"}, "t1")
        self.assertEqual(got[-2:], ["--resume", "abc"])
        self.assertEqual([a for a in got if a.startswith("CLAUDE_CONFIG_DIR=")], ["CLAUDE_CONFIG_DIR=/home/a/.claude-own"])
        self.assertNotIn("do the work", got)

    def test_only_the_tabs_own_chat_reports(self):
        tree = {9: ["8", "s1", "zsh"], 8: ["7", "s1", "claude"], 7: ["1", "s1", "zsh"]}
        self.assertEqual(tr.agent_of(9, lambda p: tree.get(p, [])), (8, "/dev/s1"))
        inner = {**tree, 7: ["6", "s1", "python3"], 6: ["1", "s1", "claude"]}
        self.assertIsNone(tr.agent_of(9, lambda p: inner.get(p, [])), "a chat started by the tab's chat")
        self.assertIsNone(tr.agent_of(9, lambda p: {**tree, 8: ["7", "??", "claude"]}.get(p, [])), "a chat without a terminal")

    def test_outside_a_tab_nothing_is_written_and_no_error_reaches_the_chat(self):
        with mock.patch.dict(os.environ, {"OSC7577_TOKEN": "", "HC_TERMINAL_ID": ""}):
            self.assertEqual(tr.report({"session_id": "a"}), "")
        with mock.patch.dict(os.environ, {"OSC7577_TOKEN": "x", "HC_TERMINAL_ID": "t1", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}), \
                mock.patch.object(tr, "agent_of", side_effect=AssertionError):
            self.assertEqual(tr.report({"session_id": "a"}), "", "a chat without a screen")
        for text in ("no json", json.dumps({"session_id": "a"})):
            with mock.patch.object(sys, "stdin", io.StringIO(text)), mock.patch.object(tr, "report", side_effect=OSError), \
                    mock.patch.object(sys, "stdout", io.StringIO()) as out:
                self.assertEqual((tr.main(), out.getvalue()), (0, ""))


if __name__ == "__main__":
    unittest.main()
