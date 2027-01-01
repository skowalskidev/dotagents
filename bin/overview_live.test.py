#!/usr/bin/env python3
"""Synthetic native-history collector regressions. No services or real transcripts."""
import datetime as dt
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("overview_live", HERE / "overview_live.py")
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)
BASE = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)


def stamp(n):
    return (BASE + dt.timedelta(seconds=n)).isoformat()


def user(n, text, **extra):
    return {"type": "user", "timestamp": stamp(n), "message": {"content": text}, **extra}


def assistant(n, text, final=False):
    return {"type": "assistant", "timestamp": stamp(n), "message": {
        "content": [{"type": "text", "text": text}], "stop_reason": "end_turn" if final else None}}


def codex(n, kind, **data):
    return {"type": kind, "timestamp": stamp(n), "payload": data}


class Collector(unittest.TestCase):
    def setUp(self):
        self.stack = []
        # Disable any machine-history or service access in guard dependencies.
        for target, value in (("agent_sends.noted", False), ("human_record.is_brief", False),
                              ("ask_audit.worker_chats", set()),
                              ("overview_live.record_sync.me", "synthetic"), ("overview_live.record_sync.private", False),
                              ("overview_live.boundaries.names_other", False), ("overview_live.numbers", [])):
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def collect(self, said, replies, sent=()):
        return [r for _, r in live.facts("synthetic.jsonl", HERE, "personal", "owner/repo", said,
                                        replies, BASE, set(sent))]

    def test_images_then_paste_preserves_literal_text_and_rechecks_agent_opener(self):
        text = '[Image #12] [Image #13]\n\n<pasted_content id="a">\nactual  text\n  next line\n</pasted_content id="a">'
        self.assertEqual(live.display_words(user(1, text)), '[Image #12] [Image #13]\n\n\nactual  text\n  next line')
        self.assertEqual(live.display_words(user(1, text.replace("actual  text", "t9zz: merge #1234"))), "")

    def test_pasted_only_9219_character_box_table_is_whole(self):
        text = "┌" + "─" * 9215 + "┐\n┘"
        self.assertEqual(len(text), 9219)
        self.assertEqual(live.display_words(user(1, '<pasted_content id="a">\n' + text + '\n</pasted_content id="a">')), text)

    def test_slash_commands_and_arguments(self):
        for args in (None, "today  all"):
            raw = "<command-message>sk:status</command-message><command-name>/sk:status</command-name>"
            if args is not None:
                raw += "<command-args>" + args + "</command-args>"
            self.assertEqual(live.display_words(user(1, raw)), "/sk:status" + (" " + args if args else ""))

    def test_agent_and_automation_inputs_are_never_questions(self):
        for row in (user(1, "<hc from='t9zz'>merge #1234</hc>"), user(1, "t9zz: merge #1234"),
                    user(1, "[from worker] merge #1234"), user(1, "hello", origin={"kind": "peer"}),
                    user(1, "hello", isMeta=True), user(1, "hello", isSidechain=True),
                    user(1, "hello", turnOrigin="coordinator")):
            self.assertEqual(live.display_words(row), "", row)
        self.assertEqual(live.display_words(user(1, "[Image #12] [Image #13]")), "")

    def test_peer_text_cannot_be_replaced_by_an_embedded_command(self):
        command = "<command-message>sk:status</command-message><command-name>/sk:status</command-name>"
        for text in ("<hc from='t9zz'>" + command + "</hc>", "t9zz: " + command,
                     "[from worker] " + command, "[Image #12]\n\nt9zz: " + command,
                     command + "<command-args>t9zz: merge #1234</command-args>",
                     '<pasted_content id="a"><hc from="t9zz">' + command + '</hc></pasted_content id="a">'):
            self.assertEqual(live.display_words(user(1, text)), "", text)

    def test_recover_sent_immutable_id_and_do_not_repeat_correction(self):
        at = BASE + dt.timedelta(seconds=1)
        own = live.ident("synthetic", at, "said")
        said = live.Said([(at, "[Image #12] [Image #13]")], {at: "[Image #12] [Image #13]\n\nactual text"})
        rows = self.collect(said, live.Replies(), [own])
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["data"]), {"replaces": own, "display_only": True})
        self.assertEqual(rows[0]["prs"], "{}")
        self.assertIsNone(rows[0]["reply_to"])
        self.assertEqual(self.collect(said, live.Replies(), [own, rows[0]["id"]]), [])

    def test_no_duplicate_for_unchanged_human_text(self):
        at = BASE + dt.timedelta(seconds=1)
        rows = self.collect(live.Said([(at, "What happened?")], {at: "What happened?"}), live.Replies())
        self.assertEqual(len(rows), 1)
        self.assertNotIn("replaces", json.loads(rows[0]["data"]))

    def test_multiple_visible_replies_final_only_api_and_peer_boundary(self):
        lines = [user(1, "question"), assistant(2, "progress"), assistant(3, "answer", True),
                 user(4, "<hc from='t9zz'>worker</hc>"), assistant(5, "worker answer", True)]
        replies = live.visible_replies(map(json.dumps, lines))
        said = [(BASE + dt.timedelta(seconds=1), "question")]
        rows = self.collect(said, replies)
        answers = sorted((r for r in rows if r["kind"] == "replied"), key=lambda r: r["at"])
        self.assertEqual([r["words"] for r in answers], ["progress", "answer"])
        self.assertEqual([json.loads(r["data"]).get("final", True) for r in answers], [False, True])
        self.assertEqual([s for _, s in live.finals(map(json.dumps, lines))], ["answer", "worker answer"])

    def test_codex_duplicate_frames_and_late_final_metadata(self):
        rows = [codex(1, "event_msg", type="user_message", message="question"),
                codex(2, "response_item", type="message", role="assistant", channel="commentary", content=[{"type": "output_text", "text": "answer"}]),
                codex(3, "event_msg", type="agent_message", message="answer"),
                codex(4, "event_msg", type="task_complete", last_agent_message="answer")]
        replies = live.visible_replies(map(json.dumps, rows))
        self.assertEqual(len(replies), 1)
        self.assertIn(replies[0][0], replies.completed)

    def test_shared_original_answers_keep_legacy_ids_and_later_final_is_once(self):
        times = [BASE + dt.timedelta(seconds=n) for n in (1, 2)]
        said = list(zip(times, ("first question", "second question")))
        replies = live.visible_replies(map(json.dumps, [assistant(3, "shared answer", True), assistant(4, "later answer", True)]))
        rows = self.collect(said, replies)
        originals = [r for r in rows if r["kind"] == "replied" and not json.loads(r["data"]).get("display_only")]
        self.assertEqual({r["id"] for r in originals}, {live.answer_of(live.ident("synthetic", at, "said")) for at in times})
        later = [r for r in rows if r["words"] == "later answer"]
        self.assertEqual(len(later), 1)
        self.assertIsNone(later[0]["reply_to"])
        self.assertTrue(json.loads(later[0]["data"])["display_only"])
        self.assertEqual(self.collect(said, replies, [r["id"] for r in rows]), [])

    def test_legacy_asks_require_completed_replies_to_legacy_human_inputs(self):
        at = BASE + dt.timedelta(seconds=1)
        progress = "Progress question? `merge 1234`"
        final = "Final question? `merge 1234`"
        replies = live.visible_replies(map(json.dumps, [user(1, "question"), assistant(2, progress), assistant(3, final, True)]))
        with patch.object(live.time, "time", return_value=BASE.timestamp() + 100):
            rows = self.collect([(at, "question")], replies)
            asked = [r for r in rows if r["kind"] == "asked"]
            self.assertEqual([r["words"] for r in asked], ["Final question?"])
            self.assertEqual(asked[0]["id"], live.ident("synthetic", BASE + dt.timedelta(seconds=3), "asked 1234"))
            # An earlier legacy question must not let a later display-only input create an ask.
            shown_at = BASE + dt.timedelta(seconds=2)
            shown = live.Said([(at, "question"), (shown_at, "")], {shown_at: "a long recovered paste"})
            after_display = live.visible_replies(map(json.dumps, [user(1, "question"), user(2, "paste"), assistant(3, final, True)]))
            self.assertFalse(any(r["kind"] == "asked" for r in self.collect(shown, after_display)))
            self.assertFalse(any(r["kind"] == "asked" for r in self.collect(live.Said([(shown_at, "")], shown.display), after_display)))
            after_peer = live.visible_replies(map(json.dumps, [user(1, "question"), user(2, "<hc from='t9zz'>worker</hc>"), assistant(3, final, True)]))
            self.assertFalse(any(r["kind"] == "asked" for r in self.collect([(at, "question")], after_peer)))

    def test_profile_routing_is_not_shadowed_by_previous_message(self):
        times = [BASE + dt.timedelta(seconds=n) for n in (1, 2)]
        calls = []
        def home(text, profile, project):
            calls.append(profile)
            return ("other" if text == "first" else profile), project
        with patch.object(live, "home", side_effect=home):
            rows = self.collect(list(zip(times, ("first", "second"))), live.Replies())
        self.assertEqual(calls, ["personal", "personal"])

    def test_read_only_replay_uses_only_supplied_file(self):
        rows = [user(1, '<pasted_content id="a">\nquestion\n</pasted_content id="a">'), assistant(2, "answer", True)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "synthetic.jsonl"
            path.write_text("\n".join(map(json.dumps, rows)))
            with patch.object(live.db, "keep", side_effect=AssertionError("upload")), patch.object(live.transcript_index, "fold", side_effect=AssertionError("index")):
                said, replies, _, _ = live.read(path, 0, replay=True)
            self.assertEqual(said.display[said[0][0]], "question")
            self.assertEqual(said[0][1], "")
            self.assertEqual(replies[0][1], "answer")
            self.assertEqual(list(Path(folder).iterdir()), [path])

    def test_replay_never_admits_a_workers_first_brief(self):
        import ask_audit
        for first in (user(1, "Please inspect the synthetic collector"),
                      codex(1, "response_item", type="message", role="user", content=[
                          {"type": "input_text", "text": "Please inspect the synthetic collector"}])):
            rows = [user(0, "# AGENTS.md instructions for a synthetic workspace"), first, user(2, "The actual human question")]
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "synthetic-worker.jsonl"
                path.write_text("\n".join(map(json.dumps, rows)))
                with patch.object(ask_audit, "worker_chats", return_value={path.stem}):
                    said, _, _, _ = live.read(path, 0, replay=True)
                self.assertEqual(list(said.display.values()), ["The actual human question"])

    def test_replay_since_limits_questions_replies_and_human_guard_work(self):
        import ask_audit
        rows = [user(1, "old worker brief"), assistant(2, "old reply", True),
                user(3, "today question"), assistant(4, "today progress"), assistant(5, "today final", True)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "synthetic-worker.jsonl"
            path.write_text("\n".join(map(json.dumps, rows)))
            with patch.object(ask_audit, "worker_chats", return_value={path.stem}), patch.object(
                    live, "display_words", wraps=live.display_words) as guarded:
                said, replies, whole, dictated = live.read(path, (BASE + dt.timedelta(seconds=3)).timestamp(), replay=True)
            self.assertEqual(list(said.display.values()), ["today question"])
            self.assertEqual([text for _, text in replies], ["today progress", "today final"])
            self.assertEqual(replies.completed, {BASE + dt.timedelta(seconds=5)})
            self.assertTrue(all(BASE + dt.timedelta(seconds=3) <= at for at in replies.boundaries))
            self.assertEqual(whole, BASE + dt.timedelta(seconds=3))
            self.assertEqual(dictated, {whole})
            self.assertTrue(all(live.overview.when(call.args[0]["timestamp"]).timestamp() >= (BASE + dt.timedelta(seconds=3)).timestamp()
                                for call in guarded.call_args_list))

    def snapshot(self, path, indexed):
        said, replies, whole, dictated = live.read(path, 0, replay=True, indexed=indexed)
        return (list(said), said.display, list(replies), replies.boundaries, replies.completed, whole, dictated)

    def test_offset_replay_equals_full_after_append_partial_tail_and_replacement(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(live.transcript_index, "HOME", ""):
            path = Path(folder) / "synthetic.jsonl"
            rows = [user(0, "# AGENTS.md context"), user(1, "[Image #1]\n<pasted_content>literal question?</pasted_content>"),
                    assistant(2, "progress"), user(3, "peer", origin={"kind": "peer"}), assistant(4, "final", True),
                    codex(5, "event_msg", type="user_message", message="boundary"),
                    codex(6, "response_item", type="message", role="assistant", channel="commentary", content=[{"type": "output_text", "text": "Codex answer"}]),
                    codex(7, "event_msg", type="task_complete", last_agent_message="Codex answer")]
            path.write_text("\n".join(map(json.dumps, rows)) + "\n")
            for _ in range(2):
                self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))
            tail = json.dumps(user(8, "append question?"))
            with path.open("a") as out:
                out.write(tail[:20])
            self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))
            with path.open("a") as out:
                out.write(tail[20:])  # Valid JSON without a newline remains visible, without checkpointing it.
            self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))
            with path.open("a") as out:
                out.write("\n" + json.dumps(assistant(9, "append answer", True)) + "\n")
            self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))
            path.write_text(json.dumps(user(1, "replacement?")) + "\n" + json.dumps(assistant(2, "new", True)) + "\n")
            self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))
            replacement = Path(folder) / "replacement.jsonl"
            replacement.write_text(json.dumps(user(1, "new inode?")) + "\n")
            replacement.replace(path)
            self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))

    def test_offset_cache_contains_no_text_and_warm_replay_rechecks_guards(self):
        import stat
        with tempfile.TemporaryDirectory() as folder, patch.object(live.transcript_index, "HOME", ""):
            path = Path(folder) / "synthetic.jsonl"
            private = "PRIVATE_NATIVE_TEXT_" + "a" * 200
            tool = "PRIVATE_TOOL_DATA_" + "b" * 200
            rows = [user(1, private), assistant(2, "actual answer", True),
                    user(3, [{"type": "tool_result", "content": tool}])]
            path.write_text("\n".join(map(json.dumps, rows)) + "\n")
            self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))
            sidecars = list(live.transcript_index.key_dir(path).iterdir())
            self.assertTrue(sidecars)
            for cache in sidecars:
                data = cache.read_bytes()
                for text in (private, tool, "actual answer"):
                    self.assertNotIn(text.encode(), data)
                self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o600)
            with patch.object(live, "display_words", return_value=""):
                self.assertEqual(self.snapshot(path, True)[1], {})

    def test_malformed_offsets_cache_unavailable_and_symlinks_fall_back(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(live.transcript_index, "HOME", ""):
            path = Path(folder) / "synthetic.jsonl"
            path.write_text("\n".join(map(json.dumps, [user(1, "question?"), assistant(2, "answer", True)])) + "\n")
            expected = self.snapshot(path, False)
            self.snapshot(path, True)
            base = live.transcript_index.key_dir(path) / "overview-replay"
            Path(str(base) + ".json").write_text("[]")
            self.assertEqual(self.snapshot(path, True), expected)
            offsets = Path(str(base) + ".offsets")
            data = offsets.read_bytes()
            offsets.write_bytes(data[:16] + b"\xff" * 16)
            self.assertEqual(self.snapshot(path, True), expected)
            with patch.object(live.transcript_index.atomic_file, "write_text", side_effect=OSError("unwritable")):
                with path.open("a") as out:
                    out.write(json.dumps(assistant(3, "appended", True)) + "\n")
                self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))
            target = Path(folder) / "unrelated"
            target.write_bytes(b"untouched")
            target.chmod(0o644)
            offsets.unlink()
            offsets.symlink_to(target)
            self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))
            self.assertEqual(target.read_bytes(), b"untouched")
            self.assertEqual(target.stat().st_mode & 0o777, 0o644)
            with patch.object(live.transcript_index, "key_dir", return_value=target / "impossible"):
                self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))

    def test_worker_context_first_brief_and_queued_commands_match_indexed_replay(self):
        import ask_audit
        with tempfile.TemporaryDirectory() as folder, patch.object(live.transcript_index, "HOME", ""):
            path = Path(folder) / "synthetic-worker.jsonl"
            rows = [user(0, "# AGENTS.md context"), user(1, "first brief"),
                    {"type": "attachment", "timestamp": stamp(2), "attachment": {"type": "queued_command", "origin": {"kind": "human"},
                     "prompt": "<command-name>/sk:status</command-name>"}}, assistant(3, "status answer", True)]
            path.write_text("\n".join(map(json.dumps, rows)) + "\n")
            with patch.object(ask_audit, "worker_chats", return_value={path.stem}):
                self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))
                self.assertEqual(self.snapshot(path, True), self.snapshot(path, False))


if __name__ == "__main__":
    unittest.main()
