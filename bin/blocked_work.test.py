#!/usr/bin/env python3
"""bin/blocked_work.py: the planted cases of refused work (26 Dec 2026)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blocked_work as b  # noqa: E402
import config_events  # noqa: E402

NO = config_events.DENIALS[0][0]


class Refused(unittest.TestCase):
    def chat(self, *some):
        """A transcript of (tool, input, refused?) calls."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path, rows = Path(tmp.name) / "chat.jsonl", []
        for n, (tool, args, refused) in enumerate(some):
            at = f"2026-12-27T00:00:{n:02d}Z"
            rows.append({"timestamp": at, "message": {"content": [{"type": "tool_use", "id": str(n), "name": tool, "input": args}]}})
            rows.append({"timestamp": at, "message": {"content": [{"type": "tool_result", "tool_use_id": str(n), "is_error": refused, "content": NO if refused else "ok"}]}})
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return str(path)

    def counts(self, *some):
        left, done, other = b.ends(b.calls(self.chat(*some)))
        return len(left), done, len(other)

    def test_the_same_call_that_ran_later_is_done(self):
        self.assertEqual(self.counts(("Bash", {"command": "make x"}, True), ("Bash", {"command": "make  x"}, False)), (0, 1, 0))

    def test_v1_v4_the_same_file_by_another_tool_is_another_way(self):
        self.assertEqual(self.counts(("Bash", {"command": "cat > /t/a.md <<E"}, True), ("Write", {"file_path": "/t/a.md"}, False)), (0, 0, 1))

    def test_v2_work_that_never_ran_stays_open_and_counts_once(self):
        self.assertEqual(self.counts(("Write", {"file_path": "/t/a.md"}, True), ("Write", {"file_path": "/t/a.md"}, True)), (1, 0, 0))

    def test_a_call_paused_for_a_lookup_was_not_refused(self):
        path = Path(self.chat(("Bash", {"command": "make x"}, True)))
        path.write_text(path.read_text().replace(NO, NO + ". Reason: Auto mode paused this call because it needs a fact to judge it. This is not a denial"))
        self.assertEqual(b.ends(b.calls(path))[0], [])

    def test_a_long_transcript_is_read_from_the_refusal_on_and_its_helpers_are_shown(self):
        path = Path(self.chat(("Bash", {"command": "make x"}, True)))
        filler = json.dumps({"type": "tool_use", "text": "y" * 200}) + "\n"
        path.write_text(path.read_text() + filler * 50)
        (path.with_suffix("") / "subagents").mkdir(parents=True)
        (path.with_suffix("") / "subagents/agent-1.jsonl").write_text(path.read_text().replace("make x", "make y"))
        with mock.patch.object(b, "TAIL", 600):
            self.assertEqual(len(b.ends(b.calls(path))[0]), 0, "the last bytes alone miss it")
            self.assertEqual(len(b.ends(b.calls(path, 0))[0]), 1)
            with mock.patch("builtins.print") as said:
                b.main(["show", str(path)])
        self.assertEqual([line.split()[-1] for line in (c.args[0] for c in said.call_args_list)], ["x", "y"])

    def test_a_worker_that_says_nothing_is_asked_once_and_one_that_names_it_is_not(self):
        payload = dict(transcript_path=self.chat(("Bash", {"command": "make x"}, True)))
        with mock.patch.dict(os.environ, AGENT_DELEGATED_WORKER="1"):
            text, hold = b.stop_note(payload, "Done: all is built.")
            self.assertTrue(hold and "1 refused call(s)" in text)
            self.assertEqual(b.stop_note(payload, "The build was refused; open."), ("", False))
            self.assertEqual(b.stop_note(dict(payload, stop_hook_active=True), "Done."), ("", False))
        with mock.patch.dict(os.environ, AGENT_DELEGATED_WORKER=""):
            self.assertFalse(b.stop_note(payload, "Done.")[1])

    def test_a_job_that_nothing_tracks_is_named(self):
        loose = dict(transcript_path=self.chat(("Bash", {"command": "nohup long.sh > /t/log &"}, False)))
        self.assertIn("nothing tracks", b.stop_note(loose, "Built.")[0])
        self.assertEqual(b.stop_note(loose, "The copy is still running.")[0], "")
        for fine in ({"command": "a && b 2>&1"}, {"command": "long.sh &", "run_in_background": True}):
            self.assertEqual(b.stop_note(dict(transcript_path=self.chat(("Bash", fine, False))), "Built.")[0], "")

    def test_only_four_ends_close_refused_work(self):
        self.assertIn("refused-ab", b.wrong_end("refused-ab", "did a smaller version"))
        for word in b.ENDS:
            self.assertEqual(b.wrong_end("refused-ab", f"{word}: because"), "")
        self.assertEqual(b.wrong_end("p1234", "commit abc"), "")


if __name__ == "__main__":
    unittest.main()
