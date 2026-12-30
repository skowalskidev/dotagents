#!/usr/bin/env python3
"""Pins bin/backlog.py, the one pass over the old rows of the to-do list, on made-up messages in a folder of its own."""
import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import backlog  # noqa: E402

ob = backlog.obligations
T = 1_800_000_000.0
NOW = T + 30 * 86400
MERGED = {"101": (T + 3600, "#101 merged 1a2b3c4 calendar export")}


def setUpModule():
    folder = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(folder.cleanup)
    os.environ["AGENT_ORCHESTRATOR_LOG"] = folder.name + "/log.jsonl"
    backlog.auditor.STATE = Path(folder.name)  # no verdicts of this machine's audit


class OnePass(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / ".context").mkdir()
        self.chats = backlog.Chats()
        self.chats.workers = set()

    def say(self, text, parts=(), at=T, sid="chat", prompt=None):
        """A row for his message as the list writes it, its parts, and the chat file that holds the prompt."""
        stamp = dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()
        chat = self.root / f"{sid}.jsonl"
        line = {"type": "user", "timestamp": stamp, "message": {"role": "user", "content": text}, **(prompt or {"origin": {"kind": "human"}})}
        with chat.open("a") as stream:
            stream.write(json.dumps(line, separators=(",", ":")) + "\n")
        ident = ob.write_message(self.root, sid, at, text, "", str(chat))
        if parts:
            ob.write_parts(self.root, ident, [{"quote": p, "type": kind, "prs": []} for p, kind in parts], now=at + 1)
        return ident

    def items(self):
        return ob.store_state(self.root)[0]

    def open_items(self):
        return sorted(r["item"] for r in self.items().values() if r["state"] in ("open", "blocked"))

    def listed(self, judged=(), ends=MERGED):
        auto, look, stays = backlog.plan(self.root, NOW, self.chats, ends)
        out = self.root / "out"
        (self.root / "judged.jsonl").write_text("".join(json.dumps(j) + "\n" for j in judged))
        backlog.write_list(self.root, out, auto, look, stays, backlog.judged_lines(self.root / "judged.jsonl"))
        return out / "close-list.json", {e["id"]: e for e in json.loads((out / "close-list.json").read_text())["closes"]}, look

    def test_one_message_listed_twice_stands_once_and_the_same_words_later_are_a_new_ask(self):
        first = self.say("add the calendar export button")
        self.say("add the calendar export button", at=T + 1, sid="resumed")
        later = self.say("add the calendar export button", at=T + 3600, sid="next-day")
        _, closes, _ = self.listed()
        self.assertEqual([e["kind"] for e in closes.values()], ["double"])
        self.assertNotIn(first, closes)
        self.assertNotIn(later, closes)

    def test_another_chat_is_a_copy_only_at_the_same_moment(self):
        self.say("add the calendar export button")
        self.say("add the calendar export button", at=T + 30, sid="other")
        self.assertEqual(self.listed()[1], {})

    def test_words_a_program_quotes_are_not_the_prompt_he_typed(self):
        ident = self.say("check the export on production")
        chat = self.root / "chat.jsonl"
        hook = {"type": "user", "isMeta": True, "timestamp": dt.datetime.fromtimestamp(T + 5, dt.timezone.utc).isoformat(),
                "message": {"role": "user", "content": "Stop hook feedback: you asked: check the export on production"}}
        chat.write_text(json.dumps(hook, separators=(",", ":")) + "\n")
        self.assertNotIn(ident, self.listed()[1])

    def test_a_ledger_ask_with_words_in_no_standing_row_is_no_double(self):
        said = {"source_message": {"at": T, "session": "chat"}}
        msgs = backlog.messages({"work-ask-1": {"part": 0, "item": "add the menu and fix the login", "state": "superseded", **said},
                                 "work-ask-1-1": {"part": 1, "item": "add the menu", "state": "open", **said}})
        ask = lambda item: {"item": item, "at": T, "sid": "chat", "state": "open"}  # noqa: E731
        self.assertEqual(list(backlog.twins({"ask-held": ask("add the menu")}, msgs)), ["ask-held"])
        self.assertEqual(backlog.twins({"ask-more": ask("add the menu and fix the login")}, msgs), {})

    def test_words_that_stand_apart_in_several_rows_do_not_hold_an_ask(self):
        said = {"source_message": {"at": T, "session": "chat"}}
        whole = "send the report to the team. the login page is broken. fix it now"
        msgs = backlog.messages({"work-ask-1": {"part": 0, "item": f"{whole} and fix the report page", "state": "superseded", **said},
                                 "work-ask-1-1": {"part": 1, "item": "send the report to the team", "state": "open", **said},
                                 "work-ask-1-2": {"part": 2, "item": "the login page is broken. fix it now", "state": "open", **said}})
        ask = lambda item: {"item": item, "at": T, "sid": "chat", "state": "open"}  # noqa: E731
        self.assertEqual(backlog.twins({"ask-apart": ask("fix the report page")}, msgs), {})
        self.assertEqual(list(backlog.twins({"ask-across": ask("to the team. the login page is broken")}, msgs)), ["ask-across"])

    def test_a_long_ledger_ask_keeps_every_word(self):
        text = "add the export button " * 20 + "and then fix the login"
        rows = ob.ask_verdicts([(T, "chat", text)], "", NOW)
        self.assertEqual((rows[0]["ask"], rows[0]["id"]), (" ".join(text.split()), ob.ask_id(T, text)))

    def test_a_run_that_broke_is_finished_or_taken_back_by_one_file(self):
        asks = [self.say(f"merge #101 number {n}", at=T + 100 * n, sid=f"chat{n}") for n in range(4)]
        path, _, _ = self.listed([{"id": i, "why": "he asked only for the merge", "proof": ""} for i in asks])
        save = ob.record_sync.save

        def breaks(root, store, lines):
            save(root, store, lines[:2])  # half of the append, then the machine goes
            raise KeyboardInterrupt

        for finish in (True, False):
            with self.subTest(finish=finish):
                start = NOW if finish else NOW + 10  # a later run has its own time
                with patch.object(ob.record_sync, "save", breaks), self.assertRaises(KeyboardInterrupt):
                    backlog.apply(path, start)
                self.assertEqual(len(self.open_items()), 2)
                if finish:
                    self.assertEqual(len(backlog.apply(path, start + 1)[0]), 2)
                    self.assertEqual((self.open_items(), backlog.apply(path, start + 2)), ([], ([], [])))
                backlog.undo(backlog.journal_of(path), start + 3)
                self.assertEqual(len(self.open_items()), 4)

    def test_a_merged_pull_request_closes_nothing_until_a_reader_says_so_with_a_reason(self):
        ident = self.say("merge #101 and then check it on the live page")
        _, closes, look = self.listed()
        self.assertEqual((closes, look[ident]["kind"]), ({}, "merged"))
        _, closes, _ = self.listed([{"id": ident, "why": "", "proof": ""}])
        self.assertEqual(closes, {}, "no reason, no close")
        _, closes, _ = self.listed([{"id": ident, "why": "he asked only for the merge", "proof": ""}])
        self.assertIn("#101 merged", closes[ident]["proof"])

    def test_a_double_needs_an_open_twin_and_a_hold_is_never_one(self):
        first = self.say("add the menu\nfix the login", [("add the menu", "do"), ("fix the login", "do")])
        copy = self.say("add the menu\nfix the login", at=T + 1, sid="resumed")
        hold = self.say("no don't cut anything!", [("no don't cut anything!", "hold")], at=T + 100)
        again = self.say("no don't cut anything!", at=T + 101, sid="resumed")
        asked = lambda text, at: {"item": text, "at": at, "sid": "chat", "state": "open"}
        ledger = {"ask-both": asked("add the menu fix the login", T), "ask-hold": asked("no don't cut anything!", T + 100),
                  "ask-login": asked("fix the login", T)}
        with patch.object(backlog, "ledger_rows", return_value=ledger):
            _, closes, _ = self.listed()
            self.assertEqual(sorted(closes), sorted([copy, "ask-both", "ask-login"]), "open twins: doubles, and never the hold")
            self.assertEqual(closes["ask-login"]["twins"], [f"{first}-2"])
            ob.store_add(self.root, {"t": "close", "id": f"{first}-1", "ts": T + 50, "evidence": "commit 9323be3b", "shows": "the menu"})
            path, closes, look = self.listed()
        self.assertEqual(sorted(closes), ["ask-login"], "the part it repeats is still open")
        for ident in (copy, "ask-both"):
            self.assertEqual(look[ident]["kind"], "twin closed")
            self.assertIn(f"{first}-1 closed: commit 9323be3b", look[ident]["found"]["twin closed"])
        self.assertNotIn(again, {**closes, **look})
        self.assertIn(f"## Twin closed, for a reader to judge", (path.parent / "close-list.md").read_text())
        with patch.object(backlog, "ledger_rows", return_value=ledger):
            _, closes, _ = self.listed([{"id": copy, "why": "the commit added the menu and the login fix", "proof": ""}])
            self.assertEqual(closes[copy]["kind"], "twin closed")
            path, _, _ = self.listed()
            # as if closed between the reading and the list's time: only the twin's state at the apply tells
            path.write_text(json.dumps({**json.loads(path.read_text()), "made": T + 100}))
            ob.store_add(self.root, {"t": "close", "id": f"{first}-2", "ts": T + 60, "evidence": "commit 821f9389", "shows": "the login fix"})
            self.assertEqual(backlog.apply(path, NOW), ([], ["ask-login"]), "a twin closed since, by anybody, closes no double")

    def test_a_hold_is_never_offered_and_a_row_that_was_not_offered_never_closes(self):
        hold = self.say("do not merge #101 yet", [("do not merge #101 yet", "hold")])
        free = self.say("add the export button to the menu", at=T + 100)
        _, closes, look = self.listed([{"id": i, "why": "merged", "proof": "#101"} for i in (f"{hold}-1", free)])
        self.assertEqual((closes, look), ({}, {}))

    def test_a_program_prompt_is_not_his_and_his_own_stays(self):
        theirs = self.say("run the nightly clean up of the export folder", prompt={"isMeta": True})
        mine = self.say("add the calendar export button", at=T + 100, sid="other")
        _, closes, _ = self.listed()
        self.assertEqual({i: e["kind"] for i, e in closes.items()}, {theirs: "not his"})
        self.assertNotIn(mine, closes)

    def test_the_reader_can_hold_open_what_the_code_would_close(self):
        self.say("add the calendar export button")
        copy = self.say("add the calendar export button", at=T + 1, sid="resumed")
        _, closes, _ = self.listed([{"id": copy, "keep": "not sure it is the same ask"}])
        self.assertEqual(closes, {})
        self.assertIn("not sure it is the same ask", (self.root / "out/close-list.md").read_text())

    def reply(self, text, at, sid="chat"):
        stamp = dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()
        line = {"type": "assistant", "uuid": f"a{int(at)}", "timestamp": stamp, "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}}
        with (self.root / f"{sid}.jsonl").open("a") as stream:
            stream.write(json.dumps(line, separators=(",", ":")) + "\n")

    def test_his_one_word_report_of_a_step_is_offered_and_closes_on_a_readers_line(self):
        other = self.say("hold the export until friday please", at=T - 500, sid="third")
        ob.write_parts(self.root, other, [{"quote": "hold the export until friday", "type": "hold", "prs": [], "said": "done"}], now=T - 499)
        self.assertEqual([(r["item"], r.get("kind_of")) for r in self.items().values() if r.get("part")], [("done", "hold")], "the shape the old audit left")
        self.reply("Your part: tap Calendar, then Export. Step 2 of 9.", T)
        step = self.say("done", at=T + 100)
        self.reply("Seen. Step 3 of 9: open the file.", T + 200)
        untaken = self.say("done", at=T + 5000, sid="other")  # no step before it and no reply after it: nothing shows what it was
        _, closes, look = self.listed()
        self.assertNotIn(step, closes, "no word decides a close")
        self.assertIn(step, look, "a hold mark on the audit's own word is no mark on his")
        self.assertIn("Step 2 of 9", look[step]["found"]["one word"])
        _, closes, _ = self.listed([{"id": step, "why": "he reports the step taken", "proof": ""}, {"id": untaken, "why": "x", "proof": ""}])
        self.assertEqual({i: e["kind"] for i, e in closes.items() if i in (step, untaken)}, {step: "one word"})

    def test_the_same_word_typed_after_the_next_step_is_another_message(self):
        self.reply("Step 1 of 2: tap Export. Reply done.", T - 30)
        first = self.say("done", at=T)
        self.reply("Step 2 of 2: open the file. Reply done.", T + 20)
        second = self.say("done", at=T + 45)
        self.reply("Seen, both steps passed.", T + 70)
        _, closes, look = self.listed()
        self.assertEqual(closes, {}, "a word sent again after our turn is no double")
        self.assertIn("Step 1 of 2", look[first]["found"]["one word"])
        self.assertIn("Step 2 of 2", look[second]["found"]["one word"], "each cites the step it answered")

    def test_a_word_answered_together_with_his_next_message_is_offered_too(self):
        self.reply("Step 1 of 2: tap Export. Reply done.", T - 30)
        word = self.say("done", at=T)
        self.say("did the file open the right way for you", at=T + 75)
        self.reply("Yes. Step 2 of 2: open the file.", T + 140)
        _, closes, look = self.listed()
        self.assertNotIn(word, closes, "only a reader closes it")
        self.assertIn("he wrote again before it", look[word]["found"]["one word"])

    def test_a_word_sent_twice_before_any_answer_stands_once(self):
        self.reply("Step 1 of 2: tap Export. Reply done.", T - 30)
        first, again = self.say("done", at=T), self.say("done", at=T + 20)
        self.reply("Seen.", T + 70)
        _, closes, _ = self.listed()
        self.assertEqual({i: e["kind"] for i, e in closes.items()}, {again: "double"})

    def test_a_verdict_word_in_a_second_listing_is_no_twin_of_anything(self):
        said = "please add the calendar export button to the menu"
        kept, copy = self.say(said, sid="one"), self.say(said, at=T + 1, sid="two")
        for n, ident in enumerate((kept, copy)):
            ob.write_parts(self.root, ident, [{"quote": "add the calendar export button", "type": "do", "prs": [], "said": "done"}], now=T + 2 + n)
        ob.store_add(self.root, {"t": "close", "id": f"{kept}-1", "ts": T + 10, "evidence": "merged #101", "shows": "merged"})
        _, closes, look = self.listed()
        self.assertEqual({i: e["kind"] for i, e in closes.items()}, {f"{copy}-1": "verdict word"}, look)

    def test_a_fragment_goes_only_while_its_message_stands_in_another_row(self):
        two = self.say("fix the export on the phone. And.", [("fix the export on the phone.", "do"), ("And.", "do")])
        one = self.say("Um...", [("Um...", "do")], at=T + 100)
        _, closes, _ = self.listed([{"id": f"{m}-{n}", "why": "a fragment", "proof": ""} for m, n in ((two, 2), (one, 1))])
        self.assertEqual(list(closes), [f"{two}-2"])

    def test_a_row_that_holds_only_a_verdict_word_gets_his_message_back(self):
        ident = self.say("please add the calendar export button to the menu")
        ob.write_parts(self.root, ident, [{"quote": "add the calendar export button", "type": "do", "prs": [], "said": "done"}], now=T + 1)
        self.assertEqual(self.open_items(), ["done"], "the shape the old audit left")
        path, closes, _ = self.listed()
        self.assertEqual([e["kind"] for e in closes.values()], ["his words back"])
        self.assertEqual(backlog.apply(path, NOW)[0], [])
        self.assertEqual(self.open_items(), ["please add the calendar export button to the menu"])
        backlog.undo(backlog.journal_of(path), NOW + 1)
        self.assertEqual(self.open_items(), ["done"])
        backlog.apply(path, NOW + 2)
        [ident] = [i for i, r in self.items().items() if r["state"] == "open"]
        ob.store_add(self.root, {"t": "shape", "id": ident, "ts": NOW + 3, "parts": {"item": "please add only the export button"}})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            backlog.undo(backlog.journal_of(path), NOW + 4)
        self.assertEqual(self.open_items(), ["please add only the export button"], "words written after the apply are not overwritten")
        self.assertIn(ident, out.getvalue())
        ob.store_add(self.root, {"t": "shape", "id": ident, "ts": NOW + 5, "parts": {"item": "done"}})
        path, _, _ = self.listed()
        backlog.apply(path, NOW + 6)
        ob.store_add(self.root, {"t": "update", "id": ident, "ts": NOW + 7, "evidence": "", "changes": {"item": "the export button and a menu entry"}})
        with contextlib.redirect_stdout(io.StringIO()):
            backlog.undo(backlog.journal_of(path), NOW + 8)
        self.assertEqual(self.open_items(), ["the export button and a menu entry"], "nor words from a later update")

    def test_apply_copies_first_skips_what_changed_and_undo_opens_exactly_what_it_closed(self):
        first, second = self.say("merge #101"), self.say("merge #101 too please", at=T + 100)
        path, closes, _ = self.listed([{"id": i, "why": "he asked only for the merge", "proof": ""} for i in (first, second)])
        self.assertEqual(len(closes), 2)
        ob.store_add(self.root, {"t": "close", "id": second, "ts": NOW - 5, "evidence": "closed by somebody else meanwhile", "shows": "done"})
        closed, skipped = backlog.apply(path, NOW)
        self.assertEqual((closed, skipped), ([first], [second]))
        self.assertTrue(list(path.parent.glob("copy-*/every-row.jsonl")))
        row = self.items()[first]
        self.assertEqual((row["state"], row["item"]), ("closed", "merge #101"), "nothing is deleted")
        self.assertIn("he asked only for the merge", row["reason"])
        self.assertEqual([r["item"] for r in ob.closed_parts(self.root, NOW, 1)], ["merge #101 too please"], "the pass has its own list, the daily one is not flooded")
        with contextlib.redirect_stdout(io.StringIO()):
            backlog.main(["undo", str(backlog.journal_of(path))])
        self.assertEqual({i: self.items()[i]["state"] for i in (first, second)}, {first: "open", second: "closed"})


if __name__ == "__main__":
    unittest.main()
