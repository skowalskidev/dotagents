#!/usr/bin/env python3
"""bin/blocked_work.py: the planted cases of refused work (26 Dec 2026)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import herdr_fake  # noqa: E402
herdr_fake.quiet()  # its prompt events start no background reader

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

    def test_a_chat_is_read_once_and_then_only_what_came_after(self):
        """30 Dec 2026: the hourly look read three days of chats each time, gigabytes, and ran out of its time."""
        path = Path(self.chat(("Bash", {"command": "make x"}, True), ("Bash", {"command": "make y"}, True), ("Bash", {"command": "make y"}, True),
                              ("Write", {"file_path": "/t/a"}, True), ("Bash", {"command": "cat > /t/a"}, False)))
        whole = [json.loads(line) for line in path.read_text().splitlines()]
        for n, row in enumerate(whole):
            row["uuid"] = f"u{n}"
        kept, raw = path.parent / "kept.json", [json.dumps(r) + "\n" for r in whole]
        look = lambda first=0, budget=60: b.still_open({"chat.jsonl": first}, kept, budget)  # noqa: E731
        with mock.patch.object(b, "roots", return_value={path.parent}), mock.patch.object(b, "TAIL", 0):
            path.write_text("".join(raw[:5]) + raw[5][:20])
            self.assertEqual(look(), ({"chat.jsonl": {"u1", "u3"}}, 0), "a line still being written waits")
            self.assertNotIn("make", kept.read_text(), "no command of a chat is kept")
            path.write_text("".join(raw))
            with mock.patch.object(b.json, "loads", side_effect=json.loads) as read:
                self.assertEqual(look(), ({"chat.jsonl": {"u1", "u3", "u7"}}, 0), "another tool wrote the file: open")
            self.assertEqual(read.call_count, 1 + 5, "the record of the last look and the five new lines")
            self.assertEqual(look(len("".join(raw[:4])))[0], {"chat.jsonl": {"u5", "u7"}}, "asked from a later refusal on, that one stands for its call")
            again = {"message": {"content": [{"type": "tool_use", "id": "z", "name": "Bash", "input": {"command": "make x"}}]}}
            done = {"message": {"content": [{"type": "tool_result", "tool_use_id": "z", "content": "ok"}]}}
            with path.open("a") as chat:
                chat.write(json.dumps(again) + "\n" + json.dumps(done) + "\n")
            self.assertEqual(look()[0], {"chat.jsonl": {"u3", "u7"}}, "it ran later")
            self.assertEqual(b.still_open({"gone.jsonl": 0}, kept, 60), ({"gone.jsonl": None}, 0))
            kept.unlink()
            self.assertEqual(look(budget=-1), ({}, 1), "no time left: the next look goes on")
            for _ in range(20):
                got = look(budget=-1)
            self.assertEqual(got, ({"chat.jsonl": {"u3", "u7"}}, 0), "each look gets further, so it ends")

    def test_a_chat_that_was_rewritten_in_place_is_read_again(self):
        path = Path(self.chat(("Bash", {"command": "make x"}, True), ("Bash", {"command": "make q"}, False)))
        text, kept = path.read_text(), path.parent / "kept.json"
        with mock.patch.object(b, "roots", return_value={path.parent}):
            look = lambda: b.still_open({"chat.jsonl": 0}, kept, 60)[0]["chat.jsonl"]  # noqa: E731
            for more in ("", json.dumps({"message": {}}) + "\n"):
                path.write_text(text)
                self.assertEqual(len(look()), 1)
                path.write_text(text.replace("make q", "make x") + more)  # the same file, as long or longer
                self.assertEqual(look(), set(), "it ran later")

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
        shown = [c.args[0] for c in said.call_args_list]
        self.assertEqual(len(shown), 2)
        self.assertTrue(all('2026-12-27T00:00:00Z Bash call' in line for line in shown))
        self.assertTrue(all('make ' not in line for line in shown), 'commands stay private')

    def test_a_missing_refused_step_is_named_once_at_the_next_prompt_only(self):
        path = self.chat(("Bash", {"command": "make x"}, True))
        payload = dict(transcript_path=path, cwd=str(Path(path).parent), session_id='refused-fixture', hook_event_name='Stop')
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, AGENT_QUIET_CONTEXT_STATE=state):
            self.assertEqual(b.prompt_note(payload), '')
            payload['hook_event_name'] = 'UserPromptSubmit'
            note = b.prompt_note(payload)
            self.assertIn('Refused 2026-12-27T00:00:00Z Bash call', note)
            self.assertNotIn('make x', note)
            self.assertEqual(b.prompt_note(payload), '')
        self.assertEqual(self.counts(("Bash", {"command": "make x"}, True)), (1, 0, 0))

    def test_prompt_and_show_share_a_locator_without_secret_values(self):
        secret = 'gh'+'p_'+'a1B2'*9
        path = self.chat(('Write', {'file_path':'/tmp/result.md'}, True),
                         ('Bash', {'command':'send --token '+secret}, True))
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, AGENT_QUIET_CONTEXT_STATE=state):
            note = b.prompt_note(dict(transcript_path=path, cwd=str(Path(path).parent), session_id='locators', hook_event_name='UserPromptSubmit'))
            with mock.patch('builtins.print') as printed:
                b.main(['show', path])
        for call in printed.call_args_list:
            self.assertIn(call.args[0].removeprefix('open: '), note)
        self.assertIn('file:/tmp/result.md', note)
        self.assertNotIn(secret, note)
        self.assertNotIn('--token', note)


if __name__ == "__main__":
    unittest.main()
