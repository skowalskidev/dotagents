#!/usr/bin/env python3
"""ask_audit: an ask starts as missing and only proof of the right kind changes that. The model is faked; the code decides.

Run: python3 bin/ask_audit.test.py
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("ask_audit", HERE / "ask_audit.py")
aa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aa)



def setUpModule():
    """No run of these tests writes its made-up counts into the machine's own signals."""
    folder = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(folder.cleanup)
    os.environ["AGENT_ORCHESTRATOR_LOG"] = folder.name + "/log.jsonl"


T = 1_800_000_000.0     # when he typed; proof lies before or after it
NOW = T + 6 * 3600


def said(*texts):
    return [{"id": f"m{i}", "t": T + i, "sid": "chat", "text": x} for i, x in enumerate(texts, 1)]


def pr(n, state, text="calendar export button", t=T + 600):
    return {"id": f"PR#{n}", "kind": "pr", "state": state, "t": NOW if state == "open" else t, "made": T, "text": text, "number": n}


def doc(kind, text="calendar export button", t=T + 600, **more):
    return {"id": f"{kind.upper()} 1", "kind": kind, "state": "x", "t": t, "sid": "chat", "text": text, "closed": False, "evidence": False, **more}


def fake(asks, verdicts, nothing=()):
    """A model that lists `asks` and gives `verdicts` {ask number: (state, [proof ids])}."""
    def model(system, text, tier):
        if system is aa.LIST_RULES:
            return {"asks": asks, "nothing": list(nothing)}, {"tokens": 1}
        return {"verdicts": [{"id": f"a{n}", "state": s, "proof": p, "why": "because"} for n, (s, p) in verdicts.items()]}, {"tokens": 1}
    return model


def ask(quote="add the calendar export button", kind="do", prs=(), at="m1"):
    return {"from": at, "quote": quote, "ask": quote, "type": kind, "words": ["calendar", "export", "button"], "prs": list(prs)}


def verdict(state, docs, kind="do", prs=(), named=None):
    """The state the code ends on when the model claims `state` and names every document given."""
    asks, _ = aa.audit(said("please add the calendar export button"), docs, NOW,
                       fake([ask(kind=kind, prs=prs)], {1: (state, named if named is not None else [d["id"] for d in docs])}))
    assert len(asks) == 1, asks
    return asks[0]["state"]


class HisMessageIsWrittenDownWhenHeTypesIt(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / ".context").mkdir()
        self.addCleanup(__import__("shutil").rmtree, self.root)
        for p in (patch.object(aa.obligations, "_root", lambda *_a, **_k: self.root), patch.object(aa, "sub_brief", return_value="YOUR JOB"),
                  patch.object(aa, "worker_chats", return_value={"worker"}), patch.object(aa.quota_resume, "soft_stop", return_value=False),
                  patch.object(aa.agent_sends, "noted", return_value=False), patch.dict(os.environ, HC_TERMINAL_ID="t7")):
            p.start()
            self.addCleanup(p.stop)

    def type(self, text, model, sid="chat"):
        return aa.typed({"at": T, "session_id": sid, "transcript_path": "/x", "cwd": "/x", "prompt": text}, model)

    def open_rows(self):
        return [r["item"] for r in aa.obligations.store_state(self.root)[0].values() if r["state"] == "open"]

    def test_the_whole_message_is_a_row_before_the_model_is_asked_and_its_parts_replace_it(self):
        text, seen_first, calls = "add the calendar export button and is the page live?", [], []

        def model(system, given, tier):
            seen_first.append(self.open_rows())
            calls.append(tier)
            return {"asks": [ask(), ask("is the page live?", "question")]}, {}
        self.type(text, model)
        self.assertEqual((seen_first, calls), ([[text]], ["mechanic"]), "one call of the smallest tier, after the row")
        self.assertEqual(self.open_rows(), ["add the calendar export button and", "is the page live?"])

    def test_a_sign_in_code_makes_no_row_and_shows_in_none(self):
        code, silent = "Ab3_" * 12 + "#" + "Cd4-" * 11, mock.Mock(side_effect=AssertionError("a code is never sent to a model"))
        for message in (code, "123456", "code: 4421-90"):
            self.assertEqual((self.type(message, silent), self.open_rows()), ("", []))
        self.type(f"please sign in with {code} and open the page", lambda *_: (None, {}))
        self.assertEqual(self.open_rows(), [f"please sign in with {aa.obligations.SIGN_IN} and open the page"])

    def test_a_listing_that_fails_leaves_the_whole_message(self):
        text = "please add the calendar export button"
        for answer in (None, {"asks": [ask("words he never wrote")]}, {"asks": []}):
            with self.subTest(answer=answer):
                (self.root / ".context/obligations.jsonl").unlink(missing_ok=True)
                self.type(text, lambda *_: (answer, {}))
                self.assertEqual(self.open_rows(), [text])
        (self.root / ".context/obligations.jsonl").unlink()
        self.type(text, mock.Mock(side_effect=OSError("no model")))
        self.assertEqual(self.open_rows(), [text])
        silent = mock.Mock(side_effect=AssertionError("the code reads these itself"))
        for words, prs in (("this first", []), ("Do that one first please.", []), ("#12 first", [12]), ("make it top priority", []), ("put this at number 1", [])):
            self.assertEqual([(p["quote"], p["first"], p["prs"]) for p in aa.list_parts(words, silent, T)[0]], [(words, True, prs)])
        for words in ("fix the login page first", "the login page first", "first open the page", "is this first?", "this first, then the menu", "not this first", "ask me first", "wait for this first", "what goes first?"):
            self.assertIsNone(aa.MOVES_ALONE.fullmatch(words), words)
        for words, on_top in (("fix the menu first", True), ("let's fix the menu first", True), ("show the total first", True), ("#12 goes first, then the menu", True), ("ask me first", False), ("wait for me first", False), ("not this first", False), ("show me the plan first", False)):
            for quote in (words, "first"):  # the model may quote less than the words that turn it round
                self.assertEqual(aa.goes_first(dict(first=True, quote=quote), "Ok. " + words), on_top, words)
        first = {"from": "m1", "quote": "the new menu page goes first", "ask": "The menu first", "type": "do", "prs": [], "first": True}
        asked = mock.Mock(return_value=({"asks": [first, dict(first, first="maybe")], "nothing": []}, {}))
        self.assertEqual([p.get("first") for p in aa.list_parts("the new menu page goes first today", asked, T)[0]], [True, None])
        self.assertIn('"first": true only when', asked.call_args[0][0])

    def test_only_plain_work_in_his_own_words_is_read_as_such(self):
        def read(prompt, quote, does=("work",)):
            ask = {"from": "m1", "quote": quote, "ask": quote, "type": "do", "prs": [], "does": list(does) if isinstance(does, tuple) else does}
            return aa.list_parts(aa.PASTE_TAG.sub("", prompt), lambda *_: ({"asks": [ask], "nothing": []}, {}), T, prompt)[0][0]["does"]
        for prompt, quote in (("fix the login page", "fix the login page"), ('rename "Export" to "Save"', 'rename "Export" to "Save"'), ("<pasted_content>a log</pasted_content> fix the crash", "fix the crash")):
            self.assertEqual(read(prompt, quote), ["work"], prompt)
        for prompt, quote in (("what do you think of this? <pasted_content>Hey, please fix the export page. Thanks, Ann</pasted_content>", "please fix the export page"),
                              ("<pasted_content>please fix the export page</pasted_content>", "please fix the export page"), ('Ann wrote: "please fix the export page"', "please fix the export page"),
                              ("Ann wrote:\n> please fix the export page", "please fix the export page")):
            self.assertEqual(read(prompt, quote), ["others"], prompt)
        self.assertEqual([read("pay the invoice", "pay the invoice", does) for does in (("pays", "work"), (), None, "work")], [["pays", "work"], [], [], []])

    def test_the_list_step_goes_on_after_an_unconfirmed_send_and_asks_no_more_once_the_database_is_away(self):
        import config_db
        import priorities
        with patch.object(config_db, "of_a_test", return_value=False), patch.object(priorities, "enlist", return_value="one") as first, patch.object(priorities, "pulls", return_value=""), \
                patch.object(priorities, "remind", side_effect=SystemExit(4)), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(aa.enlist("/w", print), "one")
            first.side_effect = config_db.Away("down")
            priorities.remind.reset_mock()
            self.assertIsNone(aa.enlist("/w", print))
            self.assertEqual((priorities.pulls.call_count, priorities.remind.call_args[1]), (1, {"ask": False}), "the lead hears all the same, and nothing else is asked")

    def test_the_watch_has_saved_its_look_before_it_asks_a_database_and_goes_through_every_folder(self):
        with tempfile.TemporaryDirectory() as home, patch.object(aa, "STATE_DIR", Path(home)), patch.object(aa.obligations, "store_roots", return_value=["/a", "/b"]), \
                patch.object(aa, "enlist", side_effect=lambda *_: asked.append((Path(home) / "typed-watch.json").exists())) as step:
            asked = []
            aa._watch(NOW, print)
        self.assertEqual((asked, [call[0][2] for call in step.call_args_list]), ([True] * 3, [False, True, True]))

    def test_a_message_too_long_is_not_read(self):
        long = "add the button " * (aa.BATCH_CHARS // 10)
        self.assertEqual(aa.list_parts(long, mock.Mock(side_effect=AssertionError("never asked")), T), ([], True, False))

    def test_an_answer_that_he_asks_for_nothing_is_an_answer_and_a_broken_one_is_none(self):
        """31 Dec 2026: 206 messages stood as "the model gave no answer"; asked again, it said for 117 of 128 that they ask for nothing."""
        stands = lambda: next(iter(aa.obligations.store_state(self.root)[0].values()))  # noqa: E731
        store = self.root / ".context/obligations.jsonl"
        for answer, why in (({"asks": [], "nothing": ["m1"]}, ""), (None, aa.obligations.NO_ANSWER), ({"asks": [ask("words he never typed")]}, aa.obligations.NO_ANSWER),
                            ({"asks": 5}, aa.obligations.NO_ANSWER)):
            with self.subTest(answer=answer), mock.patch.object(aa.orchestrator_log, "signal") as told:
                store.unlink(missing_ok=True)
                self.type("thanks, that helps", lambda *_: (answer, {}))
                self.assertEqual((aa.obligations.unread(stands()), stands()["state"]), (why, "open"))
                self.assertEqual([c.kwargs for c in told.call_args_list if c.args == ("typed-unread",)], [dict(step="answer", error="TypeError")] if answer == {"asks": 5} else [])

    def test_a_reader_that_could_not_write_is_told_and_its_message_read_again_soon(self):
        """60 messages stood as never asked; 16 of the 21 that were read a day later held asks."""
        held = aa.obligations.StoreContention(11, "busy")
        with mock.patch.object(aa.obligations, "write_parts", side_effect=held), mock.patch.object(aa.orchestrator_log, "signal") as told:
            self.assertTrue(self.type("add the export button", lambda *_: ({"asks": [ask("add the export button")]}, {})))
        self.assertIn(mock.call("typed-unread", step="parts", error="StoreContention"), told.call_args_list)
        again = lambda after: [r["item"] for r in aa.obligations.to_read_again(self.root, T + after)]  # noqa: E731
        (self.root / ".context/obligations.jsonl").unlink()
        real, busy = aa.obligations.take_in, [True]
        with patch.object(aa.obligations, "take_in", side_effect=lambda *a: 0 if busy and busy.pop() else real(*a)):  # the store is busy when he types, free when the model answers
            self.type("add the export button", lambda *_: ({"asks": [ask("add the export button")]}, {}))
        rows = aa.obligations.store_state(self.root)[0].values()
        self.assertEqual([(r["item"], r.get("part")) for r in rows if r["state"] == "open"], [("add the export button", 1)], "the answer finds the row that waited")
        with mock.patch.object(aa.obligations, "write_parts", side_effect=held), mock.patch.object(aa.orchestrator_log, "signal"):
            (self.root / ".context/obligations.jsonl").unlink()
            self.type("add the export button", lambda *_: ({"asks": [ask("add the export button")]}, {}))
        self.assertEqual((again(1200), again(1900)), ([], ["add the export button"]), "after its first reader's time, not a day")

    def test_the_kept_message_goes_when_its_row_stands_and_a_second_start_writes_no_second_row(self):
        kept = self.root / "1798000000-7.json"
        given = {"at": T, "session_id": "chat", "transcript_path": "/x", "cwd": "/x", "prompt": "add the export button", "kept": str(kept)}
        with mock.patch.object(aa, "STATE_DIR", self.root / "state"):
            for prompt, rows in (("add the export button", 1), ("add the export button", 1), ("REPORT: done. the button is there, please read", 1)):
                kept.write_text("x")
                aa.typed({**given, "prompt": prompt}, lambda *_: ({"asks": []}, {}))
                self.assertEqual((kept.exists(), len(self.open_rows())), (True, rows), "the order ledger has not had it: " + prompt)
                aa.obligations.took(kept, "ledger")
                self.assertTrue(kept.exists(), "nor has the overview: " + prompt)
                aa.obligations.took(kept, "fact")
                self.assertEqual((kept.exists(), kept.with_suffix(".ask").exists()), (False, False), prompt)
            kept.write_text("x")
            with mock.patch.object(aa.obligations, "write_message", side_effect=OSError("disk full")), self.assertRaises(OSError):
                aa.typed(given, lambda *_: ({"asks": []}, {}))
            aa.obligations.took(kept, "ledger")
            self.assertTrue(kept.exists(), "no row, so the file stays for the next prompt")

    def test_no_list_of_words_decides_that_he_asked_for_nothing(self):
        nothing = lambda *_: ({"asks": []}, {})  # noqa: E731
        texts = ["change the label to Voice", "build the import page for the shop", "write the changelog for the release", "the export button should be blue",
                 "the coffee here is great today", "go"]
        for text in texts:
            self.type(text, nothing)
        self.assertEqual(self.open_rows(), texts)
        self.assertTrue(all(r["unlisted"] for r in aa.obligations.store_state(self.root)[0].values()), "an agent may close it as no ask")
        for text, sid in (("YOUR JOB add a button", "chat"), ("add a button", "worker"), ("REPORT: done. the button is there, please read", "chat")):
            self.assertEqual(self.type(text, nothing, sid), "", text)

    def test_every_sentence_the_model_left_out_is_a_part_of_its_own(self):
        first = "Fix the export on the Android phone"
        for left in ("change the second label to Voice everywhere", "Fix the export on the iPhone as well", "fix the import", "the export link doesn’t work", "Blue."):
            with self.subTest(left=left):
                (self.root / ".context/obligations.jsonl").unlink(missing_ok=True)
                self.type(f"{first}\n{left}", lambda *_: ({"asks": [ask(first)]}, {}))
                self.assertEqual([(r["item"], r.get("unlisted", False)) for r in aa.obligations.store_state(self.root)[0].values() if r["state"] == "open"],
                                 [(first, False), (left, True)])

    def test_a_judged_ask_brings_no_verdict_into_the_text_of_its_row(self):
        judged = dict(ask("add the menu"), state="done", said="done")  # the audit's verdict stands in `said`
        parts, _ = aa.every_sentence("add the menu", [dict(judged, quote="add the menu"), dict(judged, quote="words he never typed")])
        self.assertEqual([p.get("said") or p["quote"] for p in parts], ["add the menu", "words he never typed"])
        self.assertEqual(judged["said"], "done", "the audit's own verdict is left as it was")

    def test_neighbours_share_a_part_and_an_ask_or_a_fault_stands_alone(self):
        text = "add the menu\nwhat a week. It rains.\n---\nWe had tea. please paint the page blue. The sun is back. the link doesn't work"
        self.type(text, lambda *_: ({"asks": [ask("add the menu")]}, {}))
        self.assertEqual(self.open_rows(), ["add the menu", "what a week.\nIt rains.\nWe had tea.", "please paint the page blue.", "The sun is back.", "the link doesn't work"])
        parts, _ = aa.every_sentence("It rains. add the menu. We had tea.", [ask("add the menu")])
        self.assertEqual([p["quote"] for p in parts], ["add the menu", "It rains.", "We had tea."], "a listed sentence between them parts them")

    def test_what_he_types_into_a_workers_terminal_is_listed_by_the_run(self):
        stamp = lambda t: aa.dt.datetime.fromtimestamp(t, aa.dt.timezone.utc).isoformat()  # noqa: E731
        def line(t, text, **more):
            return json.dumps({"type": "user", "timestamp": stamp(t), "message": {"role": "user", "content": text}, **more}, separators=(",", ":"))
        queued = json.dumps({"type": "attachment", "timestamp": stamp(T + 180), "attachment": {"type": "queued_command", "prompt": "fix the import", "commandMode": "prompt",
                                                                                              "origin": {"kind": "human"}}}, separators=(",", ":"))
        plain, chats = "Build the export page. Work in your own folder.", self.root / "chats/-x-shop-worktree"
        chats.mkdir(parents=True)
        for brief, noted in ((plain, False), (f'<hc from="t1">{plain}</hc>', False), (plain, True)):
            with self.subTest(brief=brief, noted=noted):
                (self.root / ".context/obligations.jsonl").unlink(missing_ok=True)
                self.type("add the calendar export button", lambda *_: ({"asks": [ask()]}, {}))
                (chats / "worker.jsonl").write_text("\n".join([line(T + 1, "<local-command-stdout>ok</local-command-stdout>"), line(T + 61, brief),
                    line(T + 120, "change the label to Voice", origin={"kind": "human"}), queued, line(T + 240, '<hc from="t1">ready?</hc>')]) + "\n")
                os.utime(chats / "worker.jsonl", (NOW, NOW))
                with patch.object(aa, "PROJECTS", self.root / "chats"), patch.object(aa, "CONFIG", self.root / "agents"), \
                        patch.object(aa.agent_sends, "noted", lambda text, *_: noted and text == plain):
                    said, _ = aa.read_chats(self.root / "shop", T, NOW)
                said = [{**m, "origin_root": self.root} for m in said]
                self.assertEqual(aa.missed_when_typed(said, [], NOW), 2)
                self.assertEqual(self.open_rows()[1:], ["change the label to Voice", "fix the import"], "his words, never the brief")

    def test_a_resumed_copy_of_a_chat_gets_no_second_row(self):
        stamp = aa.dt.datetime.fromtimestamp(T + 120, aa.dt.timezone.utc).isoformat()
        words = ["change the label to Voice", "fix the import"]
        chats = self.root / "chats/-x-shop-worktree"
        chats.mkdir(parents=True)
        self.type("add the calendar export button", lambda *_: ({"asks": [ask()]}, {}))
        for name in ("first", "resumed"):  # the resumed chat starts with a copy of the first one's rows
            (chats / (name + ".jsonl")).write_text("".join(json.dumps({"type": "user", "timestamp": stamp, "origin": {"kind": "human"},
                "message": {"role": "user", "content": text}}, separators=(",", ":")) + "\n" for text in words))
            os.utime(chats / (name + ".jsonl"), (NOW, NOW))
        for sid, text in zip(("first", "resumed"), words):  # one listed under each id, so either file read first would list one again
            aa.obligations.write_message(self.root, sid, T + 120, text)
        with patch.object(aa, "PROJECTS", self.root / "chats"), patch.object(aa, "CONFIG", self.root / "agents"):
            said, _ = aa.read_chats(self.root / "shop", T, NOW)
        rows = len(self.open_rows())
        self.assertEqual(aa.missed_when_typed([{**m, "origin_root": self.root} for m in said], [], NOW), 0, "listed under one copy is listed")
        self.assertEqual(len(self.open_rows()), rows)
        self.assertEqual([(m["text"], sorted(m["sids"])) for m in sorted(said, key=lambda m: m["text"])], [(t, ["first", "resumed"]) for t in words])

    def test_the_words_around_a_quote_are_not_lost(self):
        def items(text, *quotes):
            self.assertEqual(aa.every_sentence(text, []), ([], True))
            parts, stays = aa.every_sentence(text, [ask(q) for q in quotes])
            self.assertFalse(stays)
            return [(p.get("said") or p["quote"], bool(p.get("unlisted"))) for p in parts]
        self.assertEqual(items("add the menu, not blue", "add the menu"), [("add the menu, not blue", False)])
        self.assertEqual(items("ok add the menu. And the footer", "add the menu. And the footer"), [("ok add the menu. And the footer", False)])
        self.assertEqual(items("add the menu and later paint the whole page blue", "add the menu"),
                         [("add the menu", False), ("add the menu and later paint the whole page blue", True)])
        self.assertEqual(items("add the menu, add the footer now", "add the menu", "add the footer"), [("add the menu", False), ("add the footer now", False)])
        self.assertEqual(items("don't merge #4100", "merge #4100"), [("don't merge #4100", False)])

    def test_a_message_with_many_sentences_left_over_keeps_its_whole_row(self):
        text = "add the menu\n" + "\n".join(f"line {n} of a long paste" for n in range(aa.LEFT_MAX + 1))
        self.type(text, lambda *_: ({"asks": [ask("add the menu")]}, {}))
        self.assertEqual(self.open_rows(), [text, "add the menu"])

    def test_the_next_read_brings_what_the_prompt_hook_missed(self):
        late = lambda n, text, t: {"id": f"m{n}", "t": t, "sid": "chat", "text": text, "origin_root": self.root}  # noqa: E731
        listed = {**ask("add the footer", at="m2"), "state": "missing"}
        early, missed, fresh = late(1, "add the header", T - 60), late(2, "add the footer", T + 60), late(3, "add the menu", NOW - 60)
        self.assertEqual(aa.missed_when_typed([early, missed], [listed], NOW), 0, "nothing before the list began")
        self.type("add the calendar export button", lambda *_: ({"asks": [ask()]}, {}))
        there = late(4, "add the calendar export button", T + 5)
        self.assertEqual(aa.missed_when_typed([early, missed, fresh, there], [listed], NOW), 1)
        self.assertEqual(self.open_rows(), ["add the calendar export button", "add the footer"])
        self.assertEqual(aa.missed_when_typed([early, missed, fresh, there], [listed], NOW), 0, "once")
        with patch.object(aa.obligations, "STORE_LOCK_BACKOFF_S", 0), aa.obligations.store_lock(self.root):
            aa.obligations.write_message(self.root, "chat", T + 90, "add the logo")
        self.assertEqual(aa.missed_when_typed([late(5, "add the logo", T + 95)], [], NOW), 0, "it waited beside the store and is taken in, not written again")
        self.assertEqual(self.open_rows()[2:], ["add the logo"])


class TheLastFullAudit(unittest.TestCase):
    """Simon, 27 Dec 2026: "this thing that we are doing now happens for the last time ever"."""
    def said(self, n, long=()):
        return [{"id": f"m{i}", "sid": "chat", "t": NOW - 1.9 * aa.DAY + i, "text": "add this thing " * (300 if i in long else 1)} for i in range(n)]

    def read(self, said, mine=(), bare=()):
        with patch.object(aa, "without_row", lambda m, *_: m["id"] in bare):
            return aa.to_read(said, list(mine), NOW)

    def test_only_messages_without_a_row_and_a_few_drawn_ones_are_read(self):
        got, note = self.read(self.said(200), bare=("m7", "m150"))
        self.assertLessEqual({"m7", "m150"}, {m["id"] for m in got})
        self.assertEqual((len(got), note["no row"], note["drawn"], note["of"]), (aa.DRAWN + 2, 2, aa.DRAWN, 198))

    def test_long_messages_are_drawn_more_often(self):
        got, _ = self.read(self.said(200, long=range(20)))
        self.assertGreaterEqual(sum(len(m["text"]) > 1000 for m in got), 3, "20 of 200 are long: chance alone gives 1")

    def test_each_message_has_one_chance_and_none_is_read_from_before_the_mark(self):
        first = {"ok": True, "at": NOW - 60, "read": "drawn", "new misses": 0, "read to": NOW - aa.DAY}
        self.assertEqual(self.read(self.said(50), [first])[0], [])

    def test_a_miss_never_widens_the_next_run(self):
        """Simon, 2 Jan 2027, about the full rereads: "we can stop this Band-Aid for now". They cost 19 and 21 million tokens."""
        miss = {"ok": True, "at": NOW - 90, "read": "drawn", "new misses": 29, "read to": NOW - 2 * aa.DAY}
        got, note = self.read(self.said(1000), [miss], bare=("m3",))
        self.assertEqual((len(got), note["no row"], note["drawn"]), (aa.DRAWN + 1, 1, aa.DRAWN))

    def test_a_copy_in_a_forked_chat_has_the_row_of_the_first(self):
        """30 Dec 2026: 433 copies in a forked chat had "no row", were read for 9.6 million tokens and written a second time."""
        with tempfile.TemporaryDirectory() as tmp:
            root = str(Path(tmp).resolve())
            (Path(root) / ".context").mkdir()
            aa.obligations.write_message(root, "first", T, "add the calendar export button")
            aa.obligations.write_message(root, "first", T + 60, "change the label to Voice")
            fork = lambda text, t: {"id": "m", "t": t, "sid": "fork", "text": text, "origin_root": root}  # noqa: E731
            self.assertFalse(aa.without_row(fork("change the label to Voice", T + 60), {}, NOW))
            self.assertTrue(aa.without_row(fork("change the label to Blue", T + 60), {}, NOW), "other words at that moment are another message")
            self.assertTrue(aa.without_row(fork("change the label to Voice", T + 600), {}, NOW), "typed again later, in another chat")
            self.assertEqual(aa.missed_when_typed([fork("change the label to Voice", T + 60)], [], NOW), 0, "no second row")

    def test_a_miss_is_one_row_without_his_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = str(Path(tmp).resolve())
            (Path(root) / ".context").mkdir()
            self.assertIsNone(aa.lost_row(root, [], NOW))
            lost = [{"key": k, "sid": "0123456789", "t": T, "quote": "paint the garden fence"} for k in "ab"]
            rid = aa.lost_row(root, lost, NOW)
            row = aa.obligations.store_state(root)[0][rid]
            self.assertEqual((row["state"], row["owner"], row["scope"]), ("open", "sub-orchestrator", "config"))
            self.assertIn("2 ask(s) of his that no row holds, in 1 message(s): chat 01234567", row["item"])
            self.assertNotIn("garden", json.dumps(row))

    def test_an_ask_closed_as_none_is_a_miss_and_an_open_one_is_not(self):
        """Each sentence the model lists as no ask has a row too: the row alone does not show that an agent saw the ask in it."""
        ask = {"key": "k", "from": "m1", "sid": "chat", "t": NOW, "quote": "make the export button blue", "state": "missing"}
        row = {"state": "open", "source": "request", "part": 2, "unlisted": True, "item": "make the export button blue", "source_message": {"session": "chat", "at": NOW}}
        for change, lost in (({}, []), ({"state": "closed", "shows": aa.obligations.NO_ASK}, ["k"]), ({"state": "closed", "shows": "the button is blue"}, []),
                             ({"state": "closed", "shows": aa.obligations.NO_ASK, "unlisted": False}, [])):
            self.assertEqual(aa.new_misses([ask], (), [], {"r": {**row, **change}}), lost, change)


class TwoWrongMarks(unittest.TestCase):
    def test_the_sender_inside_a_paste_is_read_and_his_own_paste_stays_his(self):
        def words(text):
            with patch.object(aa.agent_sends, "noted", return_value=False):
                return aa.his_words({"type": "user", "timestamp": "2026-12-24T10:00:00Z", "message": {"content": text}})
        paste = '<pasted_content id="1">\n%s\n</pasted_content id="1">'
        self.assertEqual(words(paste % "Orchestrator: the button is there, thank you."), "")
        self.assertEqual(words(paste % "REPORT: done. The button is there."), "")
        self.assertEqual(words(paste % "add the calendar export button"), "add the calendar export button")
        beside = words("fix this " + paste % "Orchestrator: the button is broken.")
        self.assertIn("fix this", beside, "his words beside a paste make it his")

    def test_a_note_of_a_program_and_a_brief_are_never_his_ask(self):
        def words(text):
            with patch.object(aa.agent_sends, "noted", return_value=False):
                return aa.his_words({"type": "user", "timestamp": "2026-12-24T10:00:00Z", "message": {"content": text}})
        for text in ("[from session-rotate] This is the same conversation in a fresh process. Read the note and go on.",
                     "/compact [from session-rotate] Keep every open obligation.", "[from quota-resume] Resumed after the usage limit reset."):
            self.assertEqual(words(text), "", text)
        brief = "Build the calendar export button on the page of the week. Read the ticket first, then the page. " * 7
        for form in ("Report to t1 when it is green.", "Report only to t17y.", "Never address Simon in a reply."):
            self.assertEqual(words(brief + form), "", form)
            self.assertEqual(words(f'<pasted_content id="1">\n{brief + form}\n</pasted_content id="1">'), "", form)
        self.assertIn("why does", words('why does the brief say "never address Simon"? take it out'), "a short message about a brief is his")
        self.assertIn("export", words(brief), "a long message of his own")
        self.assertIn("fix this", words("fix this " + f'<pasted_content id="1">\n{brief}Report to t1.\n</pasted_content id="1">'), "his words beside a brief")

    def test_the_merge_he_ordered_ends_the_hold_and_any_other_breaks_it(self):
        held = pr(7, "merged", "calendar export button #7")
        his = lambda text, t: doc("his", text, t)  # noqa: E731
        def state(*docs):
            asks, _ = aa.audit(said("hold the calendar export button"), [held, *docs], NOW, fake([ask("hold the calendar export button", "hold", [7])], {1: ("kept", ["PR#7"])}))
            return asks[0]["state"]
        self.assertEqual(state(), "missing", "a merge during a hold he had not ended")
        self.assertEqual(state(his("merge #7", T + 300)), "kept")
        self.assertEqual(state(his("merge #7", T + 900)), "missing", "ordered after the merge")
        self.assertEqual(state(his("merge #7", T - 300)), "missing", "ordered before the hold")
        self.assertEqual(state(his("merge #8", T + 300)), "missing", "another pull request")
        self.assertEqual(state(his("don't merge #7 yet", T + 300)), "missing", "no order")


class OnlyProofChangesAnAsk(unittest.TestCase):
    def test_done_needs_something_that_landed(self):
        for docs, want in (([pr(1, "merged")], "done"), ([doc("commit")], "done"), ([doc("row", closed=True, evidence=True)], "done"),
                           ([pr(1, "open")], "claimed"), ([pr(1, "closed, not merged")], "claimed"), ([doc("reply")], "claimed"),
                           ([doc("worker")], "claimed"), ([doc("row", closed=True)], "claimed"), ([pr(1, "merged", t=T - 6 * aa.DAY)], "claimed"), ([], "claimed")):
            self.assertEqual(verdict("done", docs), want, docs)

    def test_an_ask_he_repeats_counts_from_the_first_time_he_asked(self):
        """24 Dec 2026: a long paste repeated older asks; what built them had merged up to a day before, and all were called missing."""
        def state(quote, merged, older=None, claim="done"):
            messages = [{"id": "m0", "t": older, "sid": "chat", "text": quote}] if older else []
            shown = []
            def model(system, text, tier):
                if system is aa.LIST_RULES:
                    return {"asks": [ask(quote)], "nothing": ["m0"]}, {"tokens": 1}
                shown.append(text)
                return {"verdicts": [{"id": "a1", "state": claim, "proof": ["PR#7"], "why": "because"}]}, {"tokens": 1}
            asks, _ = aa.audit(messages + said(quote), [pr(7, "merged", t=merged)], NOW, model)
            return asks[0]["state"], "PR#7 | merged BEFORE this message | " + aa.local(merged) in shown[0]
        plain = "please add the calendar export button"
        self.assertEqual(state(plain, T - aa.DAY), ("done", True), "no older wording found: some days back count")
        self.assertEqual(state(plain, T - 6 * aa.DAY), ("claimed", False), "too long ago")
        self.assertEqual(state(plain, T - 6 * aa.DAY, older=T - 7 * aa.DAY), ("done", True), "merged after the first time he asked")
        self.assertEqual(state(plain, T - 3 * aa.DAY, older=T - 2 * aa.DAY), ("claimed", False), "merged before he ever asked")
        self.assertEqual(state(plain, T - aa.DAY, claim="missing"), ("missing", True), "the reader sees the date and decides")
        early, late = ({"id": "COMMIT ab12", "kind": "commit", "state": "on main", "t": t, "text": plain} for t in (T - aa.DAY, T - 9 * aa.DAY))
        for commit, want in ((early, "done"), (late, "claimed")):
            asks, _ = aa.audit(said(plain), [commit], NOW, fake([ask(plain)], {1: ("done", ["COMMIT ab12"])}))
            self.assertEqual(asks[0]["state"], want, "the config lands commits")
        for fault in ("the calendar export button is still not working", "the calendar export button is broken", "calendar export button is wrong, fix it"):
            self.assertEqual(state(fault, T - aa.DAY)[0], "claimed", "he asks because what merged is not good: " + fault)

    def test_many_newer_merges_never_hide_the_older_one(self):
        newer = [pr(n, "merged", "calendar export button calendar export button", t=T + n) for n in range(100, 250)]
        proof = aa.Proof([*newer, pr(7, "merged", "calendar export button and a long text about other parts of the same page", t=T - aa.DAY)])
        found = proof.candidates({**ask(), "id": "a1", "t": T, "sid": "chat", "first": None})
        self.assertIn("PR#7", [d["id"] for d in found])

    def test_an_entry_no_run_reads_falls_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "asks.json")
            entry = {"version": "", "asks": []}
            path.write_text(json.dumps({"lists": {"old": entry, "used": entry}, "verdicts": {"old1": {}, "used1": {}}}))
            for day, used, left in ((0, [], 4), (10, ["used", "used1"], 4), (15, [], 2), (24, [], 2), (25, [], 0)):
                memory = aa.Memory(path)
                with patch.object(aa.time, "time", return_value=T + day * aa.DAY):
                    memory.use(used)
                memory.save()
                kept = json.loads(path.read_text())
                self.assertEqual((len(kept["lists"]) + len(kept["verdicts"]), len(kept["read"])), (left, left), day)

    def test_an_ask_for_a_text_is_answered_by_the_reply_that_holds_it(self):
        for gives, want in (("text", "answered"), ("work", "claimed"), (None, "claimed")):
            one = {**ask("audit the calendar export button"), "gives": gives}
            for state in ("answered", "done"):
                asks, _ = aa.audit(said("audit the calendar export button"), [doc("reply")], NOW, fake([one], {1: (state, ["REPLY 1"])}))
                self.assertEqual(asks[0]["state"], want, (gives, state))
        asks, _ = aa.audit(said("audit the calendar export button"), [], NOW, fake([{**ask("audit the calendar export button"), "gives": "text"}], {1: ("answered", [])}))
        self.assertEqual(asks[0]["state"], "claimed", "no reply, no answer")

    def test_a_closed_pull_request_proves_only_an_ask_to_close_it(self):
        shut = pr(1, "closed, not merged")
        close = lambda docs, prs=(): aa.holds({**ask("ok close if they are on main", prs=prs), "t": T}, "done", docs, NOW)  # noqa: E731
        self.assertEqual(close([shut]), "")
        self.assertEqual(close([shut, pr(2, "closed, not merged")], (1, 2)), "")
        self.assertTrue(close([shut], (1, 2)), "the second one is not shown closed")
        self.assertTrue(close([shut, pr(2, "open")]))
        self.assertTrue(aa.holds({**ask(), "t": T}, "done", [shut], NOW), "he asked for a button")

    def test_a_rule_about_the_replies_is_kept_only_when_somebody_counts(self):
        rule = lambda quote, *docs: aa.holds({**ask(quote, "rule"), "t": T}, "kept", [doc("commit"), *docs], NOW)  # noqa: E731
        self.assertIn("nobody counts", rule("no action required for me goes first in every reply"))
        self.assertEqual(rule("no action required for me goes first in every reply", doc("count")), "")
        self.assertEqual(rule("name every new branch after its ticket"), "")
        with mock.patch.object(aa.noticed, "holding", return_value=[("missing-links", T, "0 of 9")]):
            self.assertEqual([(d["id"], d["kind"]) for d in aa.counts(NOW)], [("COUNT missing-links", "count")])

    def test_a_hold_for_one_occasion_is_done_when_that_occasion_is_over(self):
        self.assertEqual(verdict("done", [doc("his", "the calendar export button is back, go on")], kind="hold"), "done")
        self.assertNotEqual(verdict("done", [doc("reply")], kind="hold"), "done", "an agent's sentence ends no hold")

    def test_merged_is_not_done_while_its_check_on_production_is_open(self):
        waiting = {**pr(1, "merged"), "unseen": "product-1"}
        self.assertEqual(verdict("done", [waiting]), "landed")
        self.assertEqual(verdict("done", [pr(1, "merged")]), "done")
        self.assertEqual(verdict("done", [pr(2, "merged"), waiting]), "landed")
        self.assertEqual(verdict("running", [waiting, pr(3, "open")]), "running")
        self.assertNotIn("landed", aa.SETTLED + aa.OPEN_STATES)   # looked at again, and its own row is the production check
        rows = {"a": {"id": "a", "source": "product", "pr": "1", "state": "open"}, "b": {"id": "b", "source": "product", "pr": "2", "state": "not-observed"},
                "c": {"id": "c", "source": "product", "pr": "3", "state": "closed"}, "d": {"id": "d", "source": "request", "pr": "4", "state": "open"}}
        with patch.object(aa.obligations, "store_state", return_value=(rows, {})):
            got = aa.unseen("/r", [pr(1, "merged"), pr(2, "merged"), pr(3, "merged"), pr(4, "merged"), pr(5, "open")])
        self.assertEqual(([d["number"] for d in got if d.get("unseen")], [d["number"] for d in got if d.get("seen")]), ([1], [3]))

    def test_an_ask_names_the_last_step_that_has_a_receipt(self):
        for docs, want in (([], "asked"), ([doc("reply")], "asked"), ([doc("row")], "owned"), ([doc("row"), doc("worker")], "briefed"),
                           ([doc("worker"), pr(1, "open")], "in work"), ([{**pr(1, "merged"), "unseen": "x"}], "landed"), ([doc("commit")], "landed"),
                           ([pr(1, "merged"), pr(2, "open")], "landed"),
                           ([{**pr(1, "merged"), "seen": "x"}], "seen working"), ([{**pr(1, "merged"), "seen": "x"}, {**pr(2, "merged"), "unseen": "y"}], "landed")):
            self.assertEqual(aa.step(docs), want, docs)
            self.assertIn(want, aa.STEPS)

    def test_a_reply_never_proves_that_a_rule_or_hold_is_kept(self):
        for kind in ("rule", "hold"):
            self.assertEqual(verdict("done", [doc("reply", "kept: calendar export button")], kind), "claimed")
            self.assertEqual(verdict("done", [doc("row")], kind), "kept", "a rule goes on, it is never done")
            self.assertEqual(verdict("kept", [doc("row")], kind), "kept")
        self.assertEqual(verdict("kept", [doc("commit")], "rule"), "kept")
        self.assertEqual(verdict("kept", [doc("reply")], "rule"), "missing")
        self.assertEqual(verdict("done", [doc("commit")], "do"), "done")

    def test_a_written_rule_that_was_broken_again_is_open(self):
        """He said that links were still missing; the rule was on main, and 16 replies of the next day had an item without one."""
        for kind in ("rule", "hold"):
            for state in ("done", "kept"):
                self.assertIn(verdict(state, [doc("commit"), doc("breach", "replies with an item that has no link: 16 of 78")], kind), ("claimed", "missing"))
        old = {**doc("breach", "replies with an item that has no link: 16 of 78"), "t": T - 60}
        self.assertEqual(verdict("kept", [doc("commit"), old], "rule"), "kept", "a count from before his words says nothing about them")
        rule = {**ask("always give the link", "rule"), "id": "a1", "t": T, "sid": "chat"}
        shown = lambda a: [d["kind"] for d in aa.Proof([doc("breach", "replies with an item that has no link: 16 of 78")]).candidates(a)]  # noqa: E731
        self.assertEqual((shown(rule), shown({**rule, "type": "do"})), (["breach"], []))

    def test_every_pull_request_he_named_must_be_merged(self):
        docs = [pr(1, "merged"), pr(2, "open"), pr(3, "merged")]
        self.assertEqual(verdict("done", docs, prs=(1, 2, 3), named=["PR#1"]), "claimed")
        self.assertEqual(verdict("done", [docs[0], docs[2]], prs=(1, 3)), "done")

    def test_running_waiting_answered_dropped_each_need_their_own_proof(self):
        for state, docs, kind, want in (
                ("running", [pr(1, "open")], "do", "running"), ("running", [doc("worker", t=NOW - 60)], "do", "running"),
                ("running", [doc("worker", t=NOW - 25 * 3600)], "do", "missing"), ("running", [doc("reply")], "do", "missing"),
                ("waiting", [doc("reply", "calendar export button: reply yes to build it")], "do", "waiting"),
                ("waiting", [doc("reply", "calendar export button is not worth building.")], "do", "missing"),
                ("waiting", [doc("row", simon=True)], "do", "waiting"), ("waiting", [doc("row")], "do", "missing"),
                ("answered", [doc("reply")], "question", "answered"), ("answered", [doc("reply")], "do", "claimed"),
                ("answered", [doc("reply", "calendar export button: not possible, the owner offers no such access")], "do", "answered"),
                ("dropped", [doc("reply", "calendar export button dropped on our numbers")], "do", "missing"),
                ("dropped", [doc("his", "leave the calendar export button out")], "do", "dropped"), ("bogus", [pr(1, "merged")], "do", "missing")):
            self.assertEqual(verdict(state, docs, kind), want, (state, docs, kind))

    def test_a_pull_request_named_only_in_the_reason_or_by_title_counts(self):
        """"Hide all the limits" came out missing while #2738, found by no word of his, was building it."""
        def model(system, words, tier):
            if system is aa.LIST_RULES:
                return {"asks": [ask()]}, {}
            self.assertIn("PR#2738 | open | Terms and public pages", words)
            return {"verdicts": [{"id": "a1", "state": "running", "proof": [], "why": "being built in #2738"}]}, {}
        asks, _ = aa.audit(said("add the calendar export button"), [{**pr(2738, "open", "Terms and public pages"), "made": T + 60}], NOW, model)
        self.assertEqual((asks[0]["state"], asks[0]["proof"]), ("running", ["PR#2738"]))

    def test_the_question_to_him_may_stand_elsewhere_in_the_same_reply(self):
        parts = aa.reply_docs([{"t": T + 60, "sid": "chat", "text": "The calendar export button is worth little to members.\n\nYour call: reply `drop it` or `build it`."}])
        self.assertEqual(verdict("waiting", parts[:1]), "waiting")

    def test_a_hold_is_kept_until_something_breaks_it(self):
        self.assertEqual(verdict("kept", [], "hold"), "kept")
        self.assertEqual(verdict("kept", [pr(1, "merged")], "hold"), "missing")
        self.assertEqual(verdict("kept", [], "do"), "missing")

    def test_an_id_the_model_made_up_proves_nothing(self):
        self.assertEqual(verdict("done", [], named=["PR#77", "COMMIT abc"]), "claimed")


def reply(text, minutes, sid="chat", **more):
    return {"t": T + minutes * 60, "sid": sid, "text": text, **more}


class AHoldIsNoCancel(unittest.TestCase):
    """An open ask was called dropped because he had written "then wait": a settled state for an open ask loses it."""

    def test_only_words_that_he_no_longer_wants_it_drop_an_ask(self):
        for text, want in (
                ("leave the calendar export button out", "dropped"), ("never mind the export button", "dropped"), ("ok, we don\u2019t need the export button anymore", "dropped"),
                ("use the share sheet instead", "dropped"), ("drop it. And do not skip the footer", "dropped"),
                ("then wait and put up the share sheet for me to test", "waiting"), ("hold the export button", "waiting"), ("do the footer first", "waiting"),
                ("not yet, skip the export button for now", "waiting"), ("don't drop the export button", "missing"), ("why did you skip the export button?", "missing"),
                ("the footer looks good", "missing")):
            self.assertEqual(verdict("dropped", [doc("his", text)]), want, text)

    def test_undoing_a_thing_to_how_it_was_before_ends_the_ask(self):
        for text, want in (
                ("I don't like the button, just undo it, to what it was before", "dropped"), ("remove it, like before", "dropped"),
                ("5% is a lot so revert", "dropped"), ("put the old menu back", "dropped"), ("go back to how it looked", "dropped"),
                ("undo it before the release", "waiting"), ("don't revert it", "missing"), ("should we put it back?", "missing"),
                ("remove it later, as before", "missing")):
            self.assertEqual(verdict("dropped", [doc("his", text)]), want, text)

    def test_his_order_to_close_its_pull_request_ends_the_ask(self):
        shut, still_open = pr(4242, "closed, not merged"), pr(4242, "open")
        for text, docs, want in (
                ("close 4242", [shut], "dropped"), ("I think #4242 can be closed", [shut], "dropped"), ("close 4242", [still_open], "missing"),
                ("close 4141", [shut], "missing"), ("should we close 4242?", [shut], "missing"), ("don't close #4242", [shut], "missing"),
                ("why was #4242 closed", [shut], "missing"), ("close 4242 after the release", [shut], "waiting")):
            self.assertEqual(verdict("dropped", [doc("his", text), *docs]), want, text)

    def test_an_agent_closing_the_pull_request_drops_nothing(self):
        self.assertEqual(verdict("dropped", [pr(1, "closed, not merged"), doc("reply", "closed, not needed")]), "missing")

    def test_a_standing_hold_stays_kept(self):
        self.assertEqual(verdict("dropped", [doc("his", "do the footer first")], "hold"), "kept")
        self.assertEqual(verdict("dropped", [doc("his", "do the footer first"), pr(1, "merged")], "hold"), "waiting")

    def test_his_own_hold_carries_waiting(self):
        self.assertEqual(verdict("waiting", [doc("his", "wait with the export button")]), "waiting")
        self.assertEqual(verdict("waiting", [doc("his", "the footer looks good")]), "missing")

    def test_a_drop_kept_from_before_is_looked_at_again(self):
        memory, waits = aa.Memory(), doc("his", "then wait")
        with patch.object(aa.Proof, "context", lambda self, got, ask: [waits]):
            aa.audit(said("add the calendar export button"), [waits], NOW, fake([ask()], {1: ("missing", [])}), memory)
            key, = memory.verdicts
            memory.verdicts[key].update(state="dropped", proof=[waits["id"]], seen="an older version")
            asks, _ = aa.audit(said("add the calendar export button"), [waits], NOW, fake([ask()], {1: ("dropped", [waits["id"]])}), memory)
        self.assertEqual(asks[0]["state"], "waiting")


class AMessageIsProvenByItsLink(unittest.TestCase):
    def link(self, at):
        return f"https://example.slack.com/archives/C0EXAMPLE/p{int(at)}000100"

    def state(self, text, quote="tell Robin once the export button is live", kind="report"):
        d = {**doc(kind, text), "id": f"{kind.upper()} x"}
        asks, _ = aa.audit(said(quote), [d], NOW, fake([{**ask(quote), "words": ["Robin", "export"]}], {1: ("done", [d["id"]])}))
        return asks[0]["state"]

    def test_the_link_must_be_younger_than_the_ask_and_belong_to_it(self):
        for kind in ("report", "reply"):
            self.assertEqual(self.state(f"Sent to Robin: {self.link(T + 500)}", kind=kind), "done")
        self.assertEqual(self.state(f"Sent to Robin: {self.link(T - 500)}"), "claimed", "an older message")
        self.assertEqual(self.state(f"Sent to Kim: {self.link(T + 500)}"), "claimed", "a message about something else")
        self.assertEqual(self.state(f"Robin wrote {self.link(T + 500)}"), "claimed", "nobody says it was sent")
        self.assertEqual(self.state("Sent to Robin."), "claimed", "an agent's sentence")

    def test_a_link_proves_no_other_work(self):
        text = f"Sent to Robin: {self.link(T + 500)}"
        self.assertEqual(self.state(text, "add the export button"), "claimed")
        self.assertEqual(self.state(text, "fix the export button and tell Robin"), "claimed")

    def test_let_me_know_is_answered_by_a_reply_and_nothing_more(self):
        for quote, want in (("so let me know when the export is ready", "answered"), ("let me know when it is ready and merge it", "claimed"), ("add the export button", "claimed")):
            d = doc("reply", "The export is ready.")
            asks, _ = aa.audit(said(quote), [d], NOW, fake([ask(quote)], {1: ("answered", [d["id"]])}))
            self.assertEqual(asks[0]["state"], want, quote)


class SecondLook(unittest.TestCase):
    """The proof was there: a reply minutes later, a pull request named beside his words, a link in a worker's report."""

    def run_it(self, docs, marker, state="done", proof=(), texts=("add the calendar export button",), first="missing", memory=None, quote="add the calendar export button", kind="do"):
        shown = []

        def model(system, text, tier):
            if system is aa.LIST_RULES:
                return {"asks": [ask(quote, kind)], "nothing": [f"m{n}" for n in range(2, len(texts) + 1)]}, {"tokens": 1}
            shown.append(text)
            there = marker in text
            return {"verdicts": [{"id": "a1", "state": state if there else first, "proof": list(proof) if there else [], "why": "fixture"}]}, {"tokens": 1}
        asks, meter = aa.audit(said(*texts), docs, NOW, model, memory)
        return asks[0], meter, shown

    def test_his_words_that_may_end_an_ask_are_shown_though_they_share_no_word_with_it(self):
        def his(text, at, sid="chat"):
            return {"id": "HIS 9", "kind": "his", "state": "typed by him", "t": T + at, "sid": sid, "text": text}
        replies = aa.reply_docs([reply("Built on #4242, at the bottom of the card.", 2)])
        shut = {**pr(4242, "closed, not merged", "Seasonal card refresh"), "made": T - 90000}
        for one, seen in ((his("that is a lot so revert", 260), True), (his("that is a lot so revert", 260, "another chat"), False),
                          (his("that is a lot so revert", 3700), False), (his("that is a lot", 260), False),
                          (his("close 4242", 90000, "another chat"), True), (his("close 4141", 90000, "another chat"), False)):
            got = self.run_it([shut, *replies, one], "HIS 9 | typed by him", "dropped", ["HIS 9", "PR#4242"])[0]
            self.assertEqual(got["state"] == "dropped", seen, one)

    def test_an_older_pull_request_named_in_a_reply_is_shown_with_its_state(self):
        old = {**pr(4242, "merged", "Seasonal card refresh"), "made": T - 90000}
        docs = [old, *aa.reply_docs([reply("Working on it now.", 1), reply("Built on #4242, at the bottom of the card.", 9)])]
        got, meter, shown = self.run_it(docs, "PR#4242 | merged", proof=["PR#4242"])
        self.assertEqual((got["state"], got["proof"], len(shown), meter["second looks"]), ("done", ["PR#4242"], 3, 1))
        self.assertNotIn("PR#4242", shown[0])

    def test_a_pull_request_named_just_before_his_words_is_shown(self):
        old = {**pr(4242, "merged", "Seasonal card refresh"), "made": T - 90000}
        got, *_ = self.run_it([old, *aa.reply_docs([reply("The new card is on #4242, have a look.", -3)])], "PR#4242 | merged", proof=["PR#4242"])
        self.assertEqual(got["state"], "done")

    def test_a_reply_hours_later_without_his_search_words_is_read(self):
        chatter = [reply(f"Status note {n}: calendar export button is queued behind other work.", n) for n in range(1, 40)]
        answer = reply("The table you wanted:\n\nmonthly export figures are 12 and 14.", 300)
        docs = aa.reply_docs([*chatter, answer])
        got, meter, shown = self.run_it(docs, "figures are 12 and 14", state="answered", proof=[docs[-1]["id"]], kind="question")
        self.assertEqual((got["state"], len(shown)), ("answered", 3))
        self.assertNotIn("figures are 12", shown[0])

    def test_too_much_text_makes_replies_shorter_and_names_what_is_left_out(self):
        long = [reply(f"Note {n} on the calendar export button. " + "Detail. " * 400, n) for n in range(1, 60)]
        other = [reply(f"Unrelated line {n}.", 60 + n) for n in range(30)]
        a = {**ask(), "t": T, "sid": "chat"}
        got, left = aa.Proof(aa.reply_docs([*long, *other])).second_look(a)
        times = [d["t"] for d in got]
        self.assertEqual((len(got), times), (59, sorted(times)), "every reply on the subject, in time order")
        self.assertLessEqual(sum(len(d["text"]) for d in got), aa.LATER_CHARS)
        self.assertEqual(left, "30 of the 89 later replies in this chat share too few words with this ask and are not shown.")

    def test_his_next_message_on_the_subject_ends_it_but_never_within_a_day(self):
        docs = aa.reply_docs([reply("calendar export button: first note", 60), reply("calendar export button: same day", 20 * 60), reply("calendar export button: next day", 40 * 60)])
        a = {**ask(), "t": T, "sid": "chat"}
        texts = lambda more: [d["text"].split(": ")[1] for d in aa.Proof([*docs, *more]).second_look(a)[0]]  # noqa: E731
        self.assertEqual(texts([]), ["first note", "same day", "next day"])
        self.assertEqual(texts([doc("his", "the calendar export button again", t=T + 7200)]), ["first note", "same day"])
        self.assertEqual(texts([doc("his", "the footer", t=T + 7200)]), ["first note", "same day", "next day"])

    def test_a_report_with_a_link_is_shown(self):
        link = f"https://example.slack.com/archives/C0EXAMPLE/p{int(T + 500)}000100"
        docs = aa.reply_docs([reply(f"DONE worker.\n\nSent to Robin about the export button: {link}\n\nNo link in this part.", 9, "elsewhere", kind="report")])
        self.assertEqual([d["kind"] for d in docs], ["report"], "only the part with the link")
        got, _, shown = self.run_it(docs, link, proof=[docs[0]["id"]], quote="tell Robin the export button is live", texts=("tell Robin the export button is live",))
        self.assertEqual((got["state"], len(shown)), ("done", 3))

    def test_only_an_ask_without_proof_gets_it_and_only_when_there_is_more(self):
        docs = [pr(1, "merged"), *aa.reply_docs([reply("Built on #4242.", 5), reply("Nothing else.", 6), reply("Still nothing else.", 7)]), {**pr(4242, "merged", "Other"), "made": T - 9}]
        self.assertEqual(len(self.run_it(docs, "HIS WORDS", proof=["PR#1"])[2]), 1, "proven on the first look")
        self.assertEqual(len(self.run_it([], "no such text")[2]), 1, "nothing more to show")
        self.assertEqual(len(self.run_it(docs, "no such text")[2]), 2, "once, never a third")

    def test_a_second_run_asks_nothing_until_something_changes(self):
        memory = aa.Memory()
        replies = [reply("Working on it.", 1), reply("Built on #4242.", 5), reply("Nothing else today.", 6)]
        old = {**pr(4242, "open", "Seasonal card refresh"), "made": T - 90000}
        docs = lambda state, more=(): [{**old, "state": state}, *aa.reply_docs([*replies, *more])]  # noqa: E731
        self.assertEqual(len(self.run_it(docs("closed, not merged"), "no such text", memory=memory)[2]), 2)
        self.assertEqual(self.run_it(docs("closed, not merged"), "no such text", memory=memory)[2], [])
        self.assertEqual(len(self.run_it(docs("closed, not merged", [reply("One more line of the day.", 30)]), "no such text", memory=memory)[2]), 2)
        got, _, shown = self.run_it(docs("merged", [reply("One more line of the day.", 30)]), "PR#4242 | merged", proof=["PR#4242"], memory=memory)
        self.assertEqual((got["state"], len(shown)), ("done", 3))

    def test_the_first_look_holds_two_replies_and_not_two_parts_of_one(self):
        docs = aa.reply_docs([reply("Opening line, long enough to count.\n\nSecond part, long enough to count.", 1), reply("A later reply, long enough to count.", 5)])
        got = [d["t"] for d in aa.Proof(docs).candidates({**ask(), "t": T, "sid": "chat"})]
        self.assertEqual(got, [T + 60, T + 300])


class TheFullerTextTakesItsPlace(unittest.TestCase):
    def test_the_second_look_shows_the_rest_of_a_reply_the_first_look_cut(self):
        whole = "The bug you named is fixed.\n\nYour calendar export question is with the reviewer.\n\n- Yes: its last part went in on Monday."
        parts = [{"id": f"REPLY r.{k}", "kind": "reply", "state": "a reply", "t": T + 60, "sid": "chat", "text": p, "whole": whole} for k, p in enumerate(whole.split("\n\n"), 1)]
        shown = []

        def model(system, text, tier):
            if system is aa.LIST_RULES:
                return {"asks": [ask("is the calendar export finished?", "question")]}, {"tokens": 1}
            shown.append(text)
            state = ("answered", ["REPLY r.2"]) if "went in on Monday" in text else ("missing", [])
            return {"verdicts": [{"id": "a1", "state": state[0], "proof": state[1], "why": "because"}]}, {"tokens": 1}
        asks, _ = aa.audit(said("is the calendar export finished?"), parts, NOW, model)
        self.assertEqual((asks[0]["state"], len(shown)), ("answered", 3))


class BriefsAreNotHisWords(unittest.TestCase):
    BRIEF = "Read the plan and build the calendar export button. " * 5

    def read(self, *rows):
        import datetime
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "chats" / "shop"
            folder.mkdir(parents=True)
            stamp = lambda at: datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat()  # noqa: E731
            lines = [{"type": "mode"}] + [{"type": kind, "timestamp": stamp(T + at), **body} for at, kind, body in rows]
            (folder / "one.jsonl").write_text("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines))
            os.utime(folder / "one.jsonl", (T + 900, T + 900))
            with patch.object(aa, "PROJECTS", Path(td) / "chats"), patch.object(aa, "CONFIG", Path(td) / "agents"), patch.object(aa, "worker_chats", return_value=set()), \
                    patch.object(aa.agent_sends, "noted", return_value=False):
                return aa.read_chats(Path(td) / "shop", T - 1, T + 900)

    def typed(self, at, text):
        return at, "user", {"origin": {"kind": "human"}, "message": {"role": "user", "content": text}}

    START = (0, "attachment", {"attachment": {"type": "hook_additional_context"}})

    def test_a_launchers_first_message_is_left_out_and_counted(self):
        messages, replies = self.read(self.START, self.typed(4, self.BRIEF), self.typed(12, "stop, use the other file"))
        self.assertEqual([m["text"] for m in messages], ["stop, use the other file"], "all he types later counts")
        briefs = aa.reply_docs(replies)
        self.assertEqual([d["kind"] for d in briefs], ["brief"])
        self.assertEqual(aa.audit([], briefs, NOW, fake([], {}))[1]["briefs"], 1)

    def test_the_desktop_app_starts_a_chat_with_his_message(self):
        at, kind, row = self.typed(1, self.BRIEF)
        self.assertEqual(len(self.read(self.START, (at, kind, dict(row, entrypoint="claude-desktop")))[0]), 1)

    def test_what_a_headless_chat_was_given_is_a_programs_words(self):
        for entrypoint, count in (("sdk-cli", 0), ("cli", 1)):
            at, kind, row = self.typed(60, "yes, close that question")
            self.assertEqual(len(self.read(self.START, (at, kind, dict(row, entrypoint=entrypoint)))[0]), count, entrypoint)
        for source, count in (("typed", 1), ("sdk", 0)):  # a terminal chat a program's shell started inherits its entrypoint
            self.assertEqual(len(self.read(self.START, (at, kind, dict(row, entrypoint="sdk-cli", promptSource=source)))[0]), count, source)

    def test_a_chat_that_another_chat_started_begins_with_an_agents_message(self):
        mark = (0, "derived-from", {"sessions": [{"type": "claude_code_session", "id": "x", "via": "subprocess"}]})
        short = self.typed(10, "Go.")
        self.assertEqual(len(self.read(self.START, short)[0]), 1, "at typing speed it is his")
        self.assertEqual([len(part) for part in self.read(mark, self.START, short, self.typed(20, "stop"))], [1, 1])
        self.assertEqual([len(part) for part in self.read((10, *mark[1:]), short)], [0, 1], "no earlier time is needed beside the mark")
        self.assertEqual(len(self.read(mark, self.START, self.typed(60, "Go."))[0]), 1, "nobody launches a chat and waits a minute")

    def test_what_a_person_could_have_typed_stays_his(self):
        for rows, why in (([self.START, self.typed(60, self.BRIEF)], "after a minute"), ([self.START, self.typed(20, "add the export button")], "at typing speed"),
                          ([self.START, self.typed(4, f"<pasted_content id=\"1\">{self.BRIEF}</pasted_content>")], "a pasted block"), ([self.typed(4, self.BRIEF)], "nothing before it")):
            self.assertEqual(len(self.read(*rows)[0]), 1, why)

    def test_an_agents_report_is_read_only_with_a_link(self):
        report = self.typed(80, '<hc from="t9">Sent: https://example.slack.com/archives/C0EXAMPLE/p1800000070000100</hc>')
        plain = self.typed(90, '<hc from="t9">All done, see https://github.com/example/app/pull/7</hc>')
        messages, replies = self.read(self.START, self.typed(70, "add the export button"), report, plain)
        self.assertEqual((len(messages), [(r["kind"], r["t"]) for r in replies]), (1, [("report", T + 80)]))


class AnotherChatsSendIsNotHisWords(unittest.TestCase):
    """23 Dec 2026: an order one agent typed into a worker's terminal, with no label and no note, was counted as his ask."""
    ORDER = "Lead, for the two builds: take ten timings a side of the calendar export."

    def read(self, sender_at, typed_text, sender="other"):
        import datetime
        stamp = lambda at: datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat()  # noqa: E731
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "chats" / "shop"
            folder.mkdir(parents=True)
            call = {"type": "tool_use", "name": "Bash", "input": {"command": f'cd /x; timeout 14 hc send t8 "{self.ORDER}" | cut -c1-16'}}
            rows = {sender: [{"type": "assistant", "timestamp": stamp(T + sender_at), "message": {"content": [call], "stop_reason": "tool_use"}}],
                    "worker": []}
            rows["worker"] = [{"type": "attachment", "timestamp": stamp(T + 100), "attachment": {
                "type": "queued_command", "commandMode": "prompt", "origin": {"kind": "human"}, "prompt": typed_text}}]
            for name, lines in rows.items():
                (folder / f"{name}.jsonl").write_text("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines))
                os.utime(folder / f"{name}.jsonl", (T + 900, T + 900))
            with patch.object(aa, "PROJECTS", Path(td) / "chats"), patch.object(aa, "CONFIG", Path(td) / "agents"), \
                    patch.object(aa, "worker_chats", return_value=set()), patch.object(aa.agent_sends, "noted", return_value=False):
                return [m["text"] for m in aa.read_chats(Path(td) / "shop", T - 1, T + 900)[0]]

    def test_what_another_chat_typed_into_the_terminal_is_not_his(self):
        self.assertEqual(self.read(98, self.ORDER), [])
        self.assertEqual(self.read(98, f'<pasted_content id="1">\n{self.ORDER}\n</pasted_content id="1">'), [], "a long send arrives as a paste")

    def test_his_own_words_stay_his(self):
        self.assertEqual(len(self.read(98, "please add the calendar export button")), 1, "other words")
        self.assertEqual(len(self.read(98 - 2 * aa.agent_sends.WINDOW_S, self.ORDER)), 1, "long after the send he may say the same")
        self.assertEqual(len(self.read(500, self.ORDER)), 1, "typed before the send: the agent passed his words on")

    def test_a_send_is_found_without_reading_a_long_chat_whole(self):
        """31 Dec 2026: two chats of 900 MB were read whole for each new message; it took 30 s, and the prompt's background program was stopped there."""
        import datetime
        stamp = lambda at: datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat()  # noqa: E731
        def row(at, text):
            call = {"type": "tool_use", "name": "Bash", "input": {"command": f'hc send t8 "{text}"'}}
            return json.dumps({"type": "assistant", "timestamp": stamp(at), "message": {"content": [call]}}, separators=(",", ":")) + "\n"
        with tempfile.TemporaryDirectory() as td:
            chat = Path(td) / "chats" / "shop" / "long.jsonl"
            chat.parent.mkdir(parents=True)
            days = "".join(row(T - 86400 + n, "an old order " + "x" * 9000) for n in range(1200))
            chat.write_text(days + row(T - 5, "the order before") + row(T + 5, self.ORDER) + '{"type":"summary"}\n')
            os.utime(chat, (T + 9, T + 9))
            seen, whole = [], aa.transcript_index.reverse_lines
            def counted(path, **more):
                for line in whole(path, **more):
                    seen.append(len(line))
                    yield line
            with patch.object(aa, "PROJECTS", Path(td) / "chats"), patch.object(aa.transcript_index, "reverse_lines", counted):
                got = aa.sends_since(T)
            self.assertEqual(set(got), set(aa.agent_sends.digests(self.ORDER)), "this send, and none from before")
            self.assertTrue(seen, "it reads from the end")
            self.assertLess(sum(seen), chat.stat().st_size - 1_000_000)


class WorkUnderOtherWords(unittest.TestCase):
    """27 Dec 2026: in 20 drawn "missing" asks the work was often live, and its commit or rule named it in other words."""
    SAID = "please add the calendar export button, nothing should ever vanish without a word from the page"
    QUOTE = "add the calendar export button"
    PASSAGE = {"id": "LIVE bin/lost.py#1", "kind": "live", "state": "on main now", "t": T + 600,
               "text": "bin/lost.py (from COMMIT 0000000a): Why: nothing should ever vanish without a word, so each lost record is listed."}

    def judged(self, doc_, kind="do", config=True, claim="done", text=SAID):
        shown = []

        def model(system, prompt, tier):
            if system is aa.LIST_RULES:
                return {"asks": [{**ask(self.QUOTE, kind), "about": "config" if config else "project"}]}, {"tokens": 1}
            shown.append(prompt)
            seen = doc_["id"] in prompt
            return {"verdicts": [{"id": "a1", "state": claim if seen else "missing", "proof": [doc_["id"]] if seen else [], "why": "no refused record is shown"}]}, {"tokens": 1}
        asks, _ = aa.audit(said(text), [doc_], NOW, model)
        return asks[0]["state"], shown

    def test_a_passage_that_quotes_his_message_is_shown_on_the_second_look(self):
        state, shown = self.judged(self.PASSAGE)
        self.assertEqual((state, len(shown)), ("done", 3))
        self.assertNotIn("LIVE", shown[0], "the first look is as it was")

    def test_two_answers_settle_what_the_first_look_called_open(self):
        """28 Dec 2026: one of nine answers took a program that quotes his words for all he had asked."""
        for later, state in ((["done", "missing"], "missing"), (["done", "done"], "done"), (["done", None], "missing"), (["running"], "running")):
            answers, calls, prompts = iter(["missing", *later]), [], []

            def model(system, prompt, tier):
                if system is aa.LIST_RULES:
                    return {"asks": [{**ask(self.QUOTE), "about": "config"}]}, {"tokens": 1}
                calls.append(1)
                prompts.append(prompt)
                said_now = next(answers, None)
                return ({"verdicts": [{"id": "a1", "state": said_now, "proof": [self.PASSAGE["id"]], "why": "x"}]} if said_now else None), {"tokens": 1}
            work = {"id": "WORKER w1", "kind": "worker", "state": "working", "t": T + 100, "text": "calendar export button"}
            got = aa.audit(said(self.SAID), [self.PASSAGE, work], NOW, model)[0][0]
            self.assertEqual(got["state"] if state != "running" else got["said"], state, later)
            self.assertEqual([aa.PARTS_RULE in p for p in prompts[:3]], [False, False, True][:len(prompts)], "the last question is which thing has no proof")
            if state == "running":
                self.assertEqual(len(calls), 2, "only what would settle the ask is asked once more")

    def test_a_passage_of_the_config_settles_no_ask_about_a_project(self):
        proof = aa.Proof([self.PASSAGE, {"id": "HIS 1", "kind": "his", "state": "typed by him", "t": T, "sid": "chat", "text": self.SAID}])
        of = lambda config: [d["id"] for d in proof.live_look({**ask(self.QUOTE), "t": T, "sid": "chat", "config": config}, "")]  # noqa: E731
        self.assertIn(self.PASSAGE["id"], of(True))
        self.assertNotIn(self.PASSAGE["id"], of(False))

    def test_the_words_of_the_open_part_find_a_passage_that_quotes_nothing(self):
        other = {**self.PASSAGE, "text": "bin/lost.py (from COMMIT 0000000a): Each refused record is listed until somebody closes it."}
        self.assertEqual(self.judged(other, text="please add the calendar export button")[0], "done")

    def test_the_readers_other_words_find_work_that_shares_none_with_the_ask(self):
        other = {**self.PASSAGE, "text": "bin/lost.py (from COMMIT 0000000a): A dead letter queue holds every rejected message."}

        def model(system, prompt, tier):
            if system is aa.LIST_RULES:
                return {"asks": [{**ask(self.QUOTE), "about": "config"}]}, {"tokens": 1}
            seen = other["id"] in prompt
            return {"verdicts": [{"id": "a1", "state": "done" if seen else "missing", "proof": [other["id"]] if seen else [], "why": "none",
                                  "search": [] if seen else ["dead", "letter", "queue"]}]}, {"tokens": 1}
        self.assertEqual(aa.audit(said("please add the calendar export button"), [other], NOW, model)[0][0]["state"], "done")

    def test_the_newest_match_is_shown_beside_the_best(self):
        best = [{"id": f"COMMIT {i}", "kind": "commit", "state": "on main", "t": T + i, "text": "calendar export button calendar export button"} for i in range(9)]
        late = {"id": "COMMIT late", "kind": "commit", "state": "on main", "t": T + 900, "text": "the export of one page, among many other words that say something else entirely"}
        got = aa.Proof([*best, late]).live_look({**ask(), "t": T, "sid": "chat"}, "")
        self.assertIn("COMMIT late", [d["id"] for d in got])

    def test_a_passage_older_than_the_ask_keeps_a_rule_and_does_no_work(self):
        old = {**self.PASSAGE, "t": T - 9 * aa.DAY}
        self.assertEqual(self.judged(old)[0], "missing", "work asked for now is not proven by an old passage")
        self.assertEqual(self.judged(old, "rule", claim="kept")[0], "kept")

    def test_a_program_passage_proves_no_product_ask(self):
        other = {**self.PASSAGE, "text": "bin/lost.py (from COMMIT 0000000a): Each refused record is listed until somebody closes it."}
        self.assertEqual(self.judged(other, config=False, text="please add the calendar export button")[0], "missing")

    def test_a_breach_still_breaks_a_rule_the_config_holds(self):
        broken = {"id": "BREACH x", "kind": "breach", "state": "over his limit", "t": T + 900, "text": "records dropped"}
        asks, _ = aa.audit(said(self.SAID), [self.PASSAGE, broken], NOW,
                           fake([{**ask(self.QUOTE, "rule"), "about": "config"}], {1: ("kept", ["LIVE bin/lost.py#1", "BREACH x"])}))
        self.assertEqual(asks[0]["state"], "missing")

    def test_the_oldest_line_dates_a_passage_and_a_program_gives_its_words_only(self):
        rows = [("## Head", "a", 1), ("- DO list each lost record and close it with a reason.", "a", 5), ("  Sentence added to it much later.", "b", 9), ("", "a", 1)]
        self.assertEqual(aa.spoken("rules/x.md", rows)[-1][1:], ("a", 5))
        code = [("#!/usr/bin/env python3", "a", 1), ('"""What is lost stays listed until somebody', "a", 2), ('closes it with a reason."""', "a", 2),
                ("import os", "a", 1), ("x = 1  # a comment that says why this value stands here", "b", 3)]
        self.assertEqual([p[0] for p in aa.spoken("bin/x.py", code)],
                         ["What is lost stays listed until somebody closes it with a reason.", "a comment that says why this value stands here"])
        for path, want in (("bin/x.py", True), ("bin/tool", True), ("bin/x.test.py", False), ("rules/a.md", True), ("bin/x.json", False)):
            self.assertEqual(bool(aa.SPOKEN.match(path)), want, path)

    def test_the_passages_come_from_main_of_the_config(self):
        with tempfile.TemporaryDirectory() as td:
            git = lambda *a: subprocess.run(["git", "-C", td, "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True)  # noqa: E731
            git("init", "-q")
            (Path(td) / "rules").mkdir()
            (Path(td) / "rules" / "a.md").write_text("DO list each lost record and close it with a reason.\n")
            git("add", "."), git("commit", "-qm", "one")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            with patch.object(aa, "CONFIG", Path(td)):
                got = aa.live(time.time() + 60)
        self.assertEqual([(d["kind"], d["text"].split(" (")[0]) for d in got], [("live", "rules/a.md")])


class LiveWorkWaitingForItsProof(unittest.TestCase):
    """27 Dec 2026: work that was live and only waited for a reading days later was counted as missing."""

    def test_landed_needs_what_done_needs(self):
        for docs, want in (([doc("commit")], "landed"), ([pr(1, "merged")], "landed"), ([pr(1, "open")], "claimed"), ([doc("reply")], "claimed"), ([], "claimed")):
            self.assertEqual(verdict("landed", docs), want, docs)

    def test_a_breach_means_it_still_happens(self):
        broken = {"id": "BREACH x", "kind": "breach", "state": "over his limit", "t": T + 900, "text": "calendar export button"}
        self.assertNotIn(verdict("landed", [doc("commit"), broken], "rule"), ("landed", "done", "kept"))

    def test_it_is_neither_filed_nor_closed(self):
        self.assertNotIn("landed", aa.OPEN_STATES)
        self.assertNotIn("landed", aa.SETTLED)


class AHoldForANamedTime(unittest.TestCase):
    """27 Dec 2026: a permission given for one week was judged as a lasting rule and called missing on a daily count."""
    QUOTE = "it is a new week so use all the machines for the calendar export button"
    BREACH = {"id": "BREACH x", "kind": "breach", "state": "over his limit", "t": T + 900, "text": "a machine stood calm"}

    def state(self, claim, now, quote=QUOTE, kind="hold", docs=()):
        asks, _ = aa.audit(said(quote), [self.BREACH, *docs], now, fake([ask(quote, kind)], {1: (claim, [self.BREACH["id"], *(d["id"] for d in docs)])}))
        return asks[0]["state"]

    def test_it_is_kept_while_it_runs_and_done_after(self):
        self.assertEqual(self.state("kept", NOW), "kept", "a count of lasting rules does not bear on it")
        self.assertEqual(self.state("done", NOW), "claimed", "the week still runs")
        self.assertEqual(self.state("done", T + 8 * aa.DAY), "done")

    def test_only_a_hold_ends_with_its_time(self):
        work = "add the calendar export button this week"
        self.assertEqual(self.state("done", T + 8 * aa.DAY, work, "do"), "claimed", "work asked for is not done because the week passed")
        self.assertNotIn(self.state("kept", T + 8 * aa.DAY, "use all the machines this week for the export", "rule"), ("kept", "done"))
        self.assertEqual(self.state("kept", NOW, "hold the calendar export button"), "missing", "a hold with no time named")

    def test_a_hold_that_his_word_ends_has_no_named_time(self):
        for words in ("do not merge the today screen until I say", "never push the new month view until I approve", "no merges this week unless I say so"):
            self.assertIsNone(aa.span_end({"type": "hold", "quote": words, "t": T}), words)
            self.assertNotEqual(self.state("done", T + 40 * aa.DAY, words), "done", words)

    def test_a_merge_after_its_time_breaks_nothing(self):
        later = pr(7, "merged", t=T + 9 * aa.DAY)
        self.assertEqual(self.state("kept", T + 10 * aa.DAY, "no merges today for the export", docs=[later]), "kept")
        self.assertEqual(self.state("kept", T + 10 * aa.DAY, "no merges today for the export", docs=[pr(7, "merged")]), "missing")


class AMessageSentTwice(unittest.TestCase):
    def test_each_of_its_asks_counts_once_and_a_later_repeat_counts_again(self):
        text = "please add the calendar export button"
        def asks_at(gap):
            messages = [{"id": "m1", "t": T, "sid": "chat", "text": text}, {"id": "m2", "t": T + gap, "sid": "chat", "text": text}]
            def model(system, prompt, tier):
                if system is aa.LIST_RULES:
                    return {"asks": [ask(), {**ask(), "from": "m2"}]}, {"tokens": 1}
                return {"verdicts": []}, {"tokens": 1}
            return len(aa.audit(messages, [], NOW, model)[0])
        self.assertEqual((asks_at(30), asks_at(aa.DAY / 2)), (1, 2))


class EveryLoginsConfigChats(unittest.TestCase):
    def test_a_config_chat_of_another_login_is_read_and_its_project_chats_are_not(self):
        import datetime
        stamp = datetime.datetime.fromtimestamp(T, datetime.timezone.utc).isoformat()
        with tempfile.TemporaryDirectory() as td:
            projects, other, config = Path(td) / "chats", Path(td) / "second", Path(td) / "agents"
            projects.mkdir()
            key = lambda p: __import__("re").sub(r"[^A-Za-z0-9]", "-", str(p))  # noqa: E731
            for folder, text in ((other / key(config), "please add the config check"), (other / "shop", "please add the calendar export")):
                folder.mkdir(parents=True)
                row = {"type": "user", "timestamp": stamp, "origin": {"kind": "human"}, "message": {"content": text}}
                (folder / f"{folder.name[-6:]}.jsonl").write_text(json.dumps(row, separators=(",", ":")) + "\n")
                os.utime(next(folder.glob("*.jsonl")), (T + 900, T + 900))
            with patch.object(aa, "PROJECTS", projects), patch.object(aa, "CONFIG", config), patch.object(aa, "CODEX", Path(td) / "none"), \
                    patch.object(aa, "worker_chats", return_value=set()), patch.object(aa, "other_logins", return_value=[other]), \
                    patch.object(aa.agent_sends, "noted", return_value=False):
                got = aa.read_chats(Path(td) / "shop", T - 1, T + 900)[0]
        self.assertEqual([m["text"] for m in got], ["please add the config check"])
        self.assertEqual([m["login"] for m in got], [str(other.parent)], "each message names the login of its chat")


class EveryMessageIsAccountedFor(unittest.TestCase):
    def test_a_message_the_model_skips_is_listed_as_unread(self):
        asks, _ = aa.audit(said("add the calendar export button", "and the second thing"), [pr(1, "merged")], NOW, fake([ask()], {1: ("done", ["PR#1"])}))
        self.assertEqual([(a["from"], a["state"]) for a in asks], [("m1", "done"), ("m2", "unread")])

    def test_words_he_never_typed_are_refused(self):
        asks, meter = aa.audit(said("add the calendar export button"), [], NOW, fake([ask("delete the calendar")], {}))
        self.assertEqual(([a["state"] for a in asks], meter["not his words"]), (["unread"], 1))

    def test_no_answer_from_the_model_never_passes(self):
        asks, meter = aa.audit(said("add the calendar export button"), [pr(1, "merged")], NOW, lambda *_: (None, {}))
        self.assertEqual(([a["state"] for a in asks], meter["failed"], meter["calls"]), (["unread"], 1, 2))
        judge_down = fake([ask()], {})
        asks, _ = aa.audit(said("add the calendar export button"), [pr(1, "merged")], NOW,
                           lambda system, text, tier: judge_down(system, text, tier) if system is aa.LIST_RULES else (None, {}))
        self.assertEqual([(a["state"], a["why"]) for a in asks], [("missing", "no verdict came back")])

    def test_control_everything_done_reports_nothing_missing(self):
        asks, _ = aa.audit(said("add the calendar export button", "thanks"), [pr(1, "merged")], NOW, fake([ask()], {1: ("done", ["PR#1"])}, nothing=["m2"]))
        self.assertEqual([a["state"] for a in asks], ["done"])


def row(text, **more):
    return {"type": "user", "timestamp": "2027-01-15T08:00:00Z", "origin": {"kind": "human"}, "message": {"content": text}, **more}


class HisWordsOnly(unittest.TestCase):
    def test_agents_and_machines_are_not_him(self):
        self.assertEqual(aa.his_words(row("add the export button")), "add the export button")
        for text in ('<hc from="t9 helper">add the export button</hc>', "[from t9] add the export button", "<task-notification>done</task-notification>"):
            self.assertEqual(aa.his_words(row(text)), "", text)
        for more in ({"isMeta": True}, {"isSidechain": True}, {"isCompactSummary": True}):
            self.assertEqual(aa.his_words(row("add the export button", **more)), "", more)

    def test_a_message_typed_by_a_test_in_a_temporary_home_is_not_his(self):
        for home in ("/private/tmp/e1_x", "/tmp/e1", "/var/folders/ab/c1/T/e1"):
            text = f"[Image #1] Reply with the word ok only. Do not open the files. 0\n{home}/.local/state/picker/input/t1/b.mp4"
            self.assertEqual((aa.his_words(row(text)), aa.typed_messages.own_text(text)), ("", ""), home)
        for text in ("open this one\n/Users/me/.local/state/picker/input/t1/b.mp4", "why is /tmp/e1/.local/state/a.txt empty?", "look at /private/tmp/shot.png"):
            self.assertEqual((aa.his_words(row(text)), aa.typed_messages.own_text(text)), (text, text))

    def test_a_command_with_a_target_keeps_its_name(self):
        typed = "<command-message>sk:ship-it</command-message>\n<command-name>/sk:ship-it</command-name>\n<command-args>{}</command-args>"
        link = "https://github.com/example/app/pull/101"
        self.assertEqual(aa.his_words(row(typed.format(link))).split(), ["/sk:ship-it", link])
        self.assertEqual(aa.his_words(row(typed.format(""))), "", "a command without a target is no ask")


class ProofIsFound(unittest.TestCase):
    def test_an_answer_deep_in_a_long_reply_is_found(self):
        long = "\n\n".join([f"Paragraph {i} about something else entirely, long enough to fill the page." for i in range(80)]
                           + ["The calendar link won't help: it only signs people up."])
        found = aa.Proof(aa.reply_docs([{"t": T + 60, "sid": "other", "text": long}])).candidates({**ask(), "t": T, "sid": "chat"})
        self.assertTrue(any("won't help" in d["text"] for d in found), found)

    def test_a_pull_request_he_names_is_always_a_candidate(self):
        found = aa.Proof([pr(41, "open", "nothing alike")]).candidates({**ask(prs=[41]), "t": T, "sid": "chat"})
        self.assertEqual([d["id"] for d in found], ["PR#41"])

    def test_open_pr_brings_its_two_newest_question_paragraphs_without_shared_words(self):
        replies = [{"t": T + t, "sid": "other", "text":
                    "An unrelated status paragraph on something else.\n\n"
                    + f"#4242: Your call: reply `wording ok` for revision {t}."} for t in (60, 240, 120)]
        questions = aa.reply_docs(replies)
        distractors = [doc("reply", "#42420: reply yes for this other change.", t=T + 300, sid="other", id="REPLY other number"),
                       doc("reply", "#4242 has a green check and is still being prepared.", t=T + 360, sid="other", id="REPLY no question"),
                       doc("reply", "#4242: reply yes to an old copy.", t=T, sid="other", id="REPLY before ask")]
        found = aa.Proof([pr(4242, "open"), *questions, *distractors]).candidates({**ask(), "t": T, "sid": "chat"})
        got = [d for d in found if d["kind"] == "reply"]
        self.assertEqual([d["t"] for d in got], [T + 240, T + 120])
        self.assertTrue(all(d["text"].startswith("#4242:") and "unrelated status" not in d["text"] for d in got))

    def test_each_open_candidate_gets_questions_and_closed_candidates_do_not(self):
        docs = [pr(4242, "open"), pr(4343, "open"), pr(4444, "merged"), pr(4545, "closed, not merged")]
        replies = aa.reply_docs([{"t": T + 60, "sid": f"other-{n}", "text":
                                 f"https://example.test/o/app/pull/{n}: reply yes to this wording."} for n in (4242, 4343, 4444, 4545)])
        found = aa.Proof(docs + replies).candidates({**ask(prs=[4242, 4343, 4444, 4545]), "t": T, "sid": "chat"})
        self.assertEqual([d["text"] for d in found if d["kind"] == "reply"], [d["text"] for d in replies[:2]])


class WaitingAndHoldRegressions(unittest.TestCase):
    """Synthetic transport and prompt contracts; saved cases still judge the real model's decisions."""

    WAIT_RULE = ('When the next step is his answer to a question a reply put to him, use "waiting" even with an open pull request '
                 'or a live worker, and name the question; when our own work comes first, use "running".')
    HOLD_RULE = ('For "kept", name only proof that belongs to the hold, in both proof and reason; '
                 'a merged pull request named there counts as a breach.')

    def check(self, docs, state, proof, why, kind="do", required=None, shown=()):
        quote = "hold the calendar export button" if kind == "hold" else "add the calendar export button"

        def model(system, text, tier):
            if system is aa.LIST_RULES:
                return {"asks": [ask(quote, kind)]}, {}
            if required:
                self.assertIn(required, system)
            for item in shown:
                self.assertIn(item, text)
            return {"verdicts": [{"id": "a1", "state": state, "proof": proof, "why": why}]}, {}

        got, _ = aa.audit(said(quote), docs, NOW, model)
        return got[0]

    def test_unanswered_pr_question_wins_over_open_pr_and_live_worker(self):
        question, = aa.reply_docs([{"t": T + 60, "sid": "other", "text": "#4242: Your call: reply `wording ok` to approve this wording."}])
        docs = [pr(4242, "open"), doc("worker", t=NOW - 60), question]
        got = self.check(docs, "waiting", [d["id"] for d in docs], "Waiting for his wording approval.",
                         required=self.WAIT_RULE, shown=[question["text"]])
        self.assertEqual(got["state"], "waiting")
        self.assertIn(question["id"], got["proof"])

    def test_proof_named_without_its_kind_is_found_and_an_unclear_one_is_not(self):
        question, other = (doc("reply", text, t=T + 60, id=i) for i, text in (("REPLY 9f2c.6", "Keep it or drop it? Reply `keep` or `drop`."), ("REPLY 9f2c.7", "All quiet.")))
        got = self.check([question, other], "waiting", ["9f2c.6"], "He has not chosen yet.")
        self.assertEqual((got["state"], got["proof"]), ("waiting", ["REPLY 9f2c.6"]))
        for docs, named in (([question, other], "9f2c.7"), ([question, other], "9f2c.8"), ([question, other], ""),
                            ([question, doc("row", t=T + 60, id="ROW 9f2c.6")], "9f2c.6")):
            with self.subTest(named=named, docs=[d["id"] for d in docs]):
                self.assertEqual(self.check(docs, "waiting", [named], "He has not chosen yet.")["state"], "missing")

    def test_our_work_first_stays_running_with_a_future_question(self):
        question, = aa.reply_docs([{"t": T + 60, "sid": "other", "text":
                                  "#4242: I must fix the failing checks first; after that, reply `wording ok`."}])
        docs = [pr(4242, "open"), doc("worker", t=NOW - 60), question]
        got = self.check(docs, "running", [d["id"] for d in docs], "Fix the failing checks before asking for his approval.")
        self.assertEqual(got["state"], "running")

    def test_his_later_answer_ends_waiting(self):
        question, = aa.reply_docs([{"t": T + 60, "sid": "other", "text": "#4242: Your call: reply `wording ok` to approve this wording."}])
        answer = doc("his", "calendar export button: wording ok", t=T + 120)
        docs = [pr(4242, "open"), question, answer]
        got = self.check(docs, "running", [d["id"] for d in docs], "He approved the wording; the agent can finish.", shown=[answer["text"]])
        self.assertEqual(got["state"], "running")
        self.assertIn(answer["id"], got["proof"])

    def test_an_unrelated_merge_is_not_named_as_hold_proof_or_reason(self):
        held = pr(4242, "open")
        unrelated = {**pr(4343, "merged", "A separate account settings repair"), "made": T + 60}
        got = self.check([held, unrelated], "kept", [held["id"]], "The held pull request remains open.", kind="hold",
                         required=self.HOLD_RULE, shown=["PR#4343 | merged | A separate account settings repair"])
        self.assertEqual((got["state"], got["proof"]), ("kept", [held["id"]]))

    def test_a_held_merge_still_breaks_the_hold_in_proof_or_reason(self):
        held = pr(4242, "merged")
        for proof, why in (([held["id"]], "The held change merged."), ([], "PR#4242 merged."), ([], "The held #4242 merged.")):
            with self.subTest(proof=proof, why=why):
                got = self.check([held], "kept", proof, why, kind="hold")
                self.assertEqual(got["state"], "missing")
                self.assertIn("merged after it", got["why"])

    def test_waiting_still_needs_a_question_or_his_open_row(self):
        got = self.check([pr(4242, "open")], "waiting", ["PR#4242"], "The model assumes he must approve.")
        self.assertEqual(got["state"], "missing")
        self.assertIn("no question to him", got["why"])

    def test_added_pr_questions_keep_the_existing_judge_batch_size(self):
        docs = [pr(n, "open") for n in range(4242, 4248)]
        docs += aa.reply_docs([{"t": T + t, "sid": f"other-{n}", "text": f"#{n}: reply yes to this wording. " + "Details. " * 70}
                               for n in range(4242, 4248) for t in (60, 120)])
        messages = said(*(f"add the calendar export button for group {i}" for i in range(12)))
        listed = [ask(m["text"], prs=range(4242, 4248), at=m["id"]) for m in messages]
        shown = []

        def model(system, text, tier):
            if system is aa.LIST_RULES:
                return {"asks": listed}, {}
            shown.append(text)
            for n in range(4242, 4248):
                self.assertIn(f"#{n}: reply yes", text)
            return {"verdicts": []}, {}

        aa.audit(messages, docs, NOW, model)
        self.assertGreater(len(shown), 1)
        self.assertTrue(all(len(text) <= 45_000 for text in shown), [len(text) for text in shown])


class NamedPrQuestionContext(unittest.TestCase):
    """A title-only PR gets the same question context as a searched PR; all inputs are invented."""

    def docs(self, state="open", question=True):
        target = {**pr(4242, state, "Member wording update"), "made": T + 60}
        qs = aa.reply_docs([{"t": T + 90, "sid": "elsewhere", "text": "#4242: Your call: reply `wording ok` for this copy."}]) if question else []
        return [target, *qs]

    def run_it(self, docs=None, extra=(), count=1, second="waiting", memory=None, prs=()):
        docs = self.docs() if docs is None else docs
        messages = said(*(f"add the calendar export button group {i}" for i in range(count)))
        listed = [ask(m["text"], at=m["id"], prs=prs) for m in messages]
        shown = []
        question = next((d for d in docs if d["kind"] == "reply"), None)
        def model(system, text, tier):
            if system is aa.LIST_RULES:
                return {"asks": listed}, {"tokens": 1}
            shown.append(text)
            ids = aa.re.findall(r"^=== (a\d+) ", text, aa.re.M)
            has_question = bool(question and question["text"] in text)
            if has_question and second is None:
                return None, {"tokens": 1}
            answer_shown = any(d["kind"] == "his" and d["id"] in text and d["text"] in text for d in extra)
            state = "running" if not has_question or answer_shown else second
            proof = ["PR#4242"] if state != "waiting" else [question["id"]]
            return {"verdicts": [{"id": i, "state": state, "proof": proof, "why": "fixture verdict"} for i in ids]}, {"tokens": 1}
        asks, meter = aa.audit(messages, [*docs, *extra], NOW, model, memory)
        return asks, meter, shown

    def test_title_only_open_pr_is_rejudged_with_its_question(self):
        asks, meter, shown = self.run_it()
        self.assertEqual((asks[0]["state"], meter["calls"], len(shown)), ("waiting", 3, 2))
        self.assertNotIn("wording ok", shown[0]);self.assertIn("wording ok", shown[1])
        self.assertNotIn("PULL REQUESTS MADE SINCE", shown[1], "no repeated unrelated title catalog in the follow-up")

    def test_answered_question_stays_running_and_later_unmatched_words_are_shown(self):
        answer = doc("his", "wording ok", t=T + 120, sid="elsewhere")
        asks, _, shown = self.run_it(extra=[answer])
        self.assertEqual(asks[0]["state"], "running")
        for text in shown[1:]:self.assertIn("wording ok", text);self.assertIn(answer["id"], text)

    def test_only_answers_near_the_question_or_naming_the_pull_request_go_along(self):
        question = {**doc("reply", "#4242: wording ok? Reply `wording ok`.", t=T + 60, sid="asked"), "id": "REPLY q"}
        his = lambda n, sid, text: {**doc("his", text, t=T + 100 + n, sid=sid), "id": f"HIS {sid}{n}"}  # noqa: E731
        far = [his(n, "far", f"other matter {n}") for n in range(300)]
        near = [his(n, "asked", f"line {n}") for n in range(9)]
        names = his(400, "far", "4242 wording is fine")
        got = {d["id"] for d in aa.Proof([pr(4242, "open"), question, *far, *near, names]).context([pr(4242, "open")], {**ask(), "t": T, "sid": "chat"})}
        self.assertEqual(got, {"PR#4242", "REPLY q", *(d["id"] for d in near[:4]), names["id"]})

    def test_saved_words_without_a_chat_are_shown_only_when_they_name_the_pull_request(self):
        question = {**doc("reply", "#4242: wording ok? Reply `wording ok`.", t=T + 60, sid="asked"), "id": "REPLY q"}
        old = [{**doc("his", text, t=T + 100 + n), "id": f"HIS {n}"} for n, text in enumerate(("other matter", "4242 is fine"))]
        for d in old:
            d.pop("sid", None)
        got = {d["id"] for d in aa.Proof([pr(4242, "open"), question, *old]).context([pr(4242, "open")], {**ask(), "t": T, "sid": "chat"})}
        self.assertEqual(got, {"PR#4242", "REPLY q", "HIS 1"})

    def test_his_own_messages_carry_their_chat(self):
        seen = []

        def model(system, text, tier):
            if system is aa.LIST_RULES:
                return {"asks": [ask(prs=[4242])]}, {}
            seen.append(text)
            return {"verdicts": []}, {}

        question = {**doc("reply", "#4242: wording ok? Reply `wording ok`.", t=T + 1, sid="chat"), "id": "REPLY q"}
        aa.audit(said("please add the calendar export button", "fine by me"), [pr(4242, "open"), {**question, "t": T + 1.5}], NOW, model)
        self.assertIn("fine by me", seen[0])

    def test_no_question_merged_and_already_candidate_add_no_round(self):
        for docs, prs in ((self.docs(question=False), ()), (self.docs(state="merged"), ()), (self.docs(), (4242,))):
            with self.subTest(state=docs[0]["state"], prs=prs):
                _, meter, shown = self.run_it(docs=docs, prs=prs)
                self.assertEqual((len(shown), meter["calls"]), (1, 2))
        stale = self.docs();stale[1]["t"] = T
        self.assertEqual(self.run_it(docs=stale)[1]["calls"], 2)

    def test_failed_second_round_keeps_the_first_verdict(self):
        asks, meter, shown = self.run_it(second=None)
        self.assertEqual((asks[0]["state"], asks[0]["proof"]), ("running", ["PR#4242"]))
        self.assertIn(meter["failed"], (0, 1))  # old code has no follow-up; the control passes there too
        self.assertLessEqual(len(shown), 3)  # one follow-up round uses the existing two-attempt transport

    def test_all_affected_asks_share_one_round_with_existing_batch_limits(self):
        asks, meter, shown = self.run_it(count=12)
        self.assertTrue(all(a["state"] == "waiting" for a in asks))
        self.assertEqual((meter["calls"], len(shown)), (5, 4))
        self.assertTrue(all(len(aa.re.findall(r"^=== a\d+ ", text, aa.re.M)) <= aa.BATCH_ASKS and len(text) <= 45_000 for text in shown))

    def test_second_round_cannot_start_a_third_on_another_named_pr(self):
        docs = self.docs() + [{**pr(4343, "open", "Another wording update"), "made": T + 60}]
        docs += aa.reply_docs([{"t": T + 100, "sid": "elsewhere", "text": "#4343: reply yes to this other copy."}])
        shown = []
        def model(system, text, tier):
            if system is aa.LIST_RULES:return {"asks": [ask()]}, {}
            shown.append(text)
            return {"verdicts": [{"id": "a1", "state": "running", "proof": ["PR#4242" if len(shown) == 1 else "PR#4343"], "why": "fixture"}]}, {}
        memory = aa.Memory()
        asks, _ = aa.audit(said("add the calendar export button"), docs, NOW, model, memory)
        self.assertEqual((len(shown), asks[0]["state"], asks[0]["proof"]), (2, "running", ["PR#4343"]))
        next_calls = []
        question = docs[-1]
        def next_model(system, text, tier):
            next_calls.append(text);self.assertIn(question["id"], text)
            return {"verdicts": [{"id": "a1", "state": "waiting", "proof": [question["id"]], "why": "fixture"}]}, {}
        asks, _ = aa.audit(said("add the calendar export button"), docs, NOW, next_model, memory)
        self.assertEqual((len(next_calls), asks[0]["state"]), (1, "waiting"))

    def test_followup_context_is_cached_and_new_questions_reopen_only_open_verdicts(self):
        memory = aa.Memory();asks, _, _ = self.run_it(memory=memory)
        again, meter, shown = self.run_it(memory=memory)
        self.assertEqual((again[0]["state"], meter["calls"], meter["kept"], shown), ("waiting", 0, 1, []))
        docs = self.docs() + aa.reply_docs([{"t": T + 150, "sid": "elsewhere", "text": "#4242: reply yes to the revised copy."}])
        _, meter, shown = self.run_it(docs=docs, memory=memory)
        self.assertEqual((meter["calls"], len(shown)), (1, 1))
        self.assertTrue(all("root" in kept for kept in [*memory.lists.values(), *memory.verdicts.values()]), "each answer says whose folder it is from")
        key = asks[0]["key"];memory.verdicts[key]["state"] = "done"
        before = json.loads(json.dumps(memory.verdicts))
        _, meter, shown = self.run_it(docs=docs, memory=memory)
        self.assertEqual((meter["calls"], shown, memory.verdicts), (0, [], before))

    def test_searched_and_title_only_asks_about_one_pr_agree(self):
        docs = self.docs();question = docs[1];shown = []
        hidden = {**ask("also finish the spelling edit"), "t": T + 2, "sid": "chat"}
        self.assertNotIn("PR#4242", [d["id"] for d in aa.Proof(docs).candidates(hidden)], "fixture must exercise title-only discovery")
        def model(system, text, tier):
            if system is aa.LIST_RULES:
                return {"asks": [ask(at="m1", prs=[4242]), ask("also finish the spelling edit", at="m2")]}, {}
            shown.append(text)
            ids = aa.re.findall(r"^=== (a\d+) ", text, aa.re.M)
            return {"verdicts": [{"id": i, "state": "waiting" if i == "a1" or "PULL REQUESTS MADE SINCE" not in text else "running",
                                  "proof": [question["id"], "PR#4242"] if i == "a1" or "PULL REQUESTS MADE SINCE" not in text else ["PR#4242"],
                                  "why": "fixture"} for i in ids]}, {}
        asks, _ = aa.audit(said("add the calendar export button", "also finish the spelling edit"), docs, NOW, model)
        self.assertEqual([a["state"] for a in asks], ["waiting", "waiting"])
        self.assertEqual(len(shown), 2)

    def test_question_lookup_uses_the_same_bounded_exact_pr_match(self):
        self.assertIsNotNone(getattr(aa.Proof, "questions", None), "shared question lookup missing")
        docs = self.docs()
        docs += aa.reply_docs([{"t": T + t, "sid": "elsewhere", "text": f"#{n}: reply yes for revision {t}."}
                              for n,t in ((4242,120),(4242,150),(42420,180))])
        qs = aa.Proof(docs).questions(docs[0],T)
        self.assertEqual([q["t"] for q in qs], [T+150,T+120])


class OneListPerMessage(unittest.TestCase):
    """23 Dec 2026: three runs over one message found 24, 26 and 28 asks."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "private" / "asks.json"

    def run_it(self, model, *texts, docs=()):
        return aa.audit(said(*texts), list(docs), NOW, model, aa.Memory(self.path))

    def test_a_second_run_counts_the_same_asks_without_asking_the_model(self):
        first, _ = self.run_it(fake([ask()], {1: ("missing", [])}), "add the calendar export button")
        again, meter = self.run_it(lambda *_: self.fail("the model was asked again"), "add the calendar export button")
        self.assertEqual([(a["key"], a["state"]) for a in first], [(a["key"], a["state"]) for a in again])
        self.assertEqual((meter["calls"], meter["kept"], self.path.stat().st_mode & 0o777), (0, 1, 0o600))

    def test_new_proof_brings_an_open_ask_back_to_the_model(self):
        self.run_it(fake([ask()], {1: ("missing", [])}), "add the calendar export button")
        asks, _ = self.run_it(fake([], {1: ("done", ["PR#1"])}), "add the calendar export button", docs=[pr(1, "merged")])
        self.assertEqual([a["state"] for a in asks], ["done"])

    def test_no_verdict_is_asked_again(self):
        self.run_it(fake([ask()], {}), "add the calendar export button")
        asks, _ = self.run_it(fake([], {1: ("missing", [])}), "add the calendar export button")
        self.assertEqual(asks[0]["why"], "because")

    def test_a_long_message_is_read_a_second_time_for_what_was_left_out(self):
        text = "add the calendar export button. " + "Some background about it. " * 30 + "also fix the login page"
        shown = []

        def model(system, words, tier):
            if system is aa.MORE_RULES:
                shown.append(words)
                return {"asks": [ask("fix the login page"), ask("the calendar export button")], "nothing": []}, {}
            return fake([ask()], {1: ("missing", []), 2: ("missing", [])})(system, words, tier)
        asks, _ = self.run_it(model, text)
        self.assertEqual([a["quote"] for a in asks], ["add the calendar export button", "fix the login page"])
        self.assertIn("ALREADY LISTED:\n- add the calendar export button", shown[0])

    def test_newer_instructions_add_asks_and_never_remove_one(self):
        words = "add the calendar export button and fix the login page"
        self.run_it(fake([ask()], {1: ("missing", [])}), words)
        with patch.object(aa, "MORE_RULES", "a newer version"):
            asks, _ = self.run_it(lambda system, *_: ({"asks": [ask("fix the login page")], "verdicts": []}, {}), words)
        self.assertEqual([a["quote"] for a in asks], ["add the calendar export button", "fix the login page"])

    def test_an_unreadable_list_stops_the_run(self):
        self.path.parent.mkdir()
        self.path.write_text("{")
        with self.assertRaises(ValueError):
            self.run_it(fake([ask()], {}), "add the calendar export button")


class ComparedWithTheOriginal(unittest.TestCase):
    """23 Dec 2026, Simon: the end result is accurate with the mockups and materials he provided."""

    def one(self, text, docs, state="done", kind="do"):
        asks, meter = aa.audit(said(text), docs, NOW, fake([ask(kind=kind)], {1: (state, [d["id"] for d in docs])}))
        return asks[0]["not compared"], meter["not compared"]

    def test_done_without_naming_his_mockup_is_shown(self):
        words = "add the calendar export button like /Users/me/Desktop/Export-v2.png"
        self.assertEqual(self.one(words, [pr(1, "merged")]), (["export-v2.png"], 1))
        self.assertEqual(self.one(words, [pr(1, "merged", "calendar export button, laid over export-v2.png: match")]), ([], 0))
        self.assertEqual(self.one(words, [{**pr(1, "merged"), "names": ["export-v2.png"]}]), ([], 0))

    def test_an_agents_sentence_is_no_comparison_and_no_original_needs_none(self):
        words = "add the calendar export button like https://www.figma.com/design/abc123?node=4"
        self.assertEqual(self.one(words, [pr(1, "merged"), doc("reply", "calendar export button matches abc123")]), (["abc123"], 1))
        self.assertEqual(self.one("add the calendar export button, version 2.5", [pr(1, "merged")]), ([], 0))
        self.assertEqual(self.one(words, [], state="missing"), ([], 0))


class EveryOpenAskHasAnOwner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def one(self, state, about="project", docs=()):
        return aa.audit(said("add the calendar export button"), list(docs), NOW, fake([{**ask(), "about": about}], {1: (state, [d["id"] for d in docs])}))[0]

    def test_a_withdrawn_row_is_closed_and_no_open_work(self):
        ob = aa.obligations
        ob.store_add(self.root, dict(t="open", id="w", source="handoff", item="read the export", next="read it", ts=NOW - 9))
        ob.store_add(self.root, dict(t="close", id="w", ts=NOW - 5, evidence="withdrawn: the page is gone"))
        row, = aa.rows(self.root, NOW)
        self.assertEqual((ob.store_state(self.root)[0]["w"]["state"], row["closed"], row["state"].split(",")[0]), ("withdrawn", True, "closed"))

    def test_a_missing_ask_becomes_one_row_in_his_words_and_closes_on_proof(self):
        aa.put_down(self.root, self.one("missing"), NOW)
        self.assertEqual(aa.put_down(self.root, self.one("missing"), NOW + 1), ([], []))
        row, = aa.obligations.store_state(self.root)[0].values()
        self.assertEqual((row["state"], row["owner"]), ("open", "orchestrator"))
        self.assertIn("add the calendar export button", row["item"])
        self.assertEqual(aa.rows(self.root, NOW + 9), [], "its own open row is no proof")
        aa.put_down(self.root, self.one("done", docs=[pr(1, "merged")]), NOW + 2)
        row, = aa.obligations.store_state(self.root)[0].values()
        self.assertEqual((row["state"], row["reason"]), ("closed", "done: PR#1"))

    def test_source_pointer_is_not_proof_and_the_next_check_is_explicit(self):
        aa.put_down(self.root,self.one('missing'),NOW)
        row,=aa.obligations.store_state(self.root)[0].values()
        self.assertEqual(row.get('source_message'),{'session':'chat','at':T+1})
        self.assertEqual(row.get('evidence'),'')
        self.assertEqual(row.get('next_check_at'),NOW+aa.obligations.OVERDUE_MIN*60)
        self.assertEqual(row['state'],'open')
        self.assertNotIn('text',row['source_message'])

    def test_filed_ask_keeps_its_source_profile_route_separate_from_proof(self):
        import agent_roles
        self.assertIsNotNone(getattr(agent_roles,'reply_route',None),'source-profile route helper is missing')
        asks=self.one('missing',about='config')
        asks[0]['origin_root']='/fixture/origin-project'
        asks.append(dict(asks[0],key=asks[0]['key']+'-second'))
        with patch.object(agent_roles,'reply_route',return_value=dict(role='orchestrator',profile='fixture-work')) as route:
            aa.put_down(self.root,asks,NOW)
        route.assert_called_once_with('/fixture/origin-project')
        for row in aa.obligations.store_state(self.root)[0].values():
            self.assertEqual(row.get('reply_to'),dict(role='orchestrator',profile='fixture-work'))
            self.assertEqual((row['scope'],row['evidence'],row['state']),('config','','open'))

    def test_a_message_whose_own_row_is_open_gets_no_second_one(self):
        ask_=self.one("missing")
        first=ask_[0]
        aa.obligations.store_add(self.root,{"t":"open","id":"work-ask-1","ts":NOW,"source":"request","session":first["sid"],"owner":"t1","item":first["quote"],
                                            "source_message":{"session":first["sid"],"at":first["t"]},"next":"do it"})
        self.assertEqual(aa.put_down(self.root,ask_,NOW),([],[]))
        aa.obligations.store_add(self.root,{"t":"close","id":"work-ask-1","ts":NOW+1,"evidence":"an agent said so"})
        self.assertEqual(len(aa.put_down(self.root,ask_,NOW+2)[0]),1)

    def test_an_ask_that_got_lost_beside_the_rows_of_its_message_gets_its_own(self):
        """A message with two asks and one row: "no message without a row" reads 0 and hides the second."""
        lost = self.one("missing")[0]
        def row(ident, item, state="open", **more):
            aa.obligations.store_add(self.root, {"t": "open", "id": ident, "ts": NOW, "source": "request", "session": lost["sid"], "owner": "t1", "item": item,
                                                 "source_message": {"session": lost["sid"], "at": lost["t"]}, "next": "do it", **more})
        row("work-ask-1-1", "paint the header blue", part=1)
        have = aa.obligations.store_state(self.root)[0]
        self.assertEqual(aa.new_misses([lost], set(), [], have), [lost["key"]])
        self.assertEqual(aa.new_misses([lost], set(), [{"missed": [lost["key"]]}], have), [], "named once")
        self.assertEqual(aa.new_misses([lost], {lost["from"]}, [], have), [], "a message without any row is counted by the program")
        self.assertEqual(len(aa.put_down(self.root, [lost], NOW)[0]), 1)
        row("work-ask-1-2", lost["quote"] + ", please", part=2)
        self.assertEqual(aa.new_misses([lost], set(), [], aa.obligations.store_state(self.root)[0]), [])

    def test_a_closed_row_proves_an_ask_only_by_naming_its_proof(self):
        def closed(evidence, source="chat"):
            aa.obligations.store_add(self.root, {"t": "open", "id": "r1", "ts": T - 999, "source": source, "item": "calendar export button"})
            aa.obligations.store_add(self.root, {"t": "close", "id": "r1", "ts": T + 500, "evidence": evidence})
            return verdict("done", aa.rows(self.root, NOW))
        for good in ("#12 merged", "https://example.com/run/3", "landed as 3c41aa0f"):
            self.assertEqual(closed(good), "done", good)  # opened before he asked, closed after
        for bad in ("an agent says so", "all tests are defaced now"):
            self.assertIn(closed(bad), aa.OPEN_STATES, bad)
        self.assertIn(closed("done: PR#1", aa.SOURCE), aa.OPEN_STATES, "this check cannot prove itself")
        self.assertEqual(closed("#12 merged", aa.SOURCE), "done", "someone else closed it with proof")

    def test_a_row_closed_without_proof_opens_again(self):
        aa.put_down(self.root, self.one("missing"), NOW)
        rid, = aa.obligations.store_state(self.root)[0]
        aa.obligations.store_add(self.root, {"t": "close", "id": rid, "ts": NOW + 1, "evidence": "an agent says so"})
        opened, _ = aa.put_down(self.root, self.one("missing"), NOW + 2)
        self.assertEqual((len(opened), aa.obligations.store_state(self.root)[0][rid]["state"]), (1, "open"))

    def test_an_ask_about_the_agents_goes_to_the_config_orchestrator(self):
        aa.put_down(self.root, self.one("missing", about="config"), NOW)
        self.assertEqual([r["owner"] for r in aa.obligations.store_state(self.root)[0].values()], ["sub-orchestrator"])

    def test_two_projects_never_hold_the_same_ask(self):
        filed, other = {}, self.root / "other"
        aa.put_down(self.root, self.one("missing"), NOW, filed)
        self.assertEqual(aa.put_down(other, self.one("missing"), NOW, filed), ([], []))
        self.assertEqual(aa.obligations.store_state(other)[0], {})

    def test_waiting_and_running_asks_get_no_second_row(self):
        self.assertEqual(aa.put_down(self.root, self.one("running", docs=[pr(1, "open")]), NOW), ([], []))


class OpenAsksGoToTheirOwner(unittest.TestCase):
    """Naming a gap is not enough (23 Dec 2026): it goes to the agent that must do it, and again while it stays open."""

    def setUp(self):
        self.sent, self.told, self.filed, self.live = [], {}, {}, True

    def asks(self, n=1, state="missing", config=False, t=NOW - 900):
        return [{"key": f"k{i}", "state": state, "config": config, "t": t + i, "quote": f"add export {i}", "why": "no pull request"} for i in range(n)]

    def go(self, asks, now=NOW, root="/work/shop", send=None):
        for a in asks:
            self.filed.setdefault(a["key"], "/work/shop")
        return aa.hand_over(root, asks, self.told, self.filed, now, send or (lambda *a: self.sent.append(a) or self.live))

    def test_his_words_go_once_a_day_and_the_repeated_one_leads(self):
        self.assertEqual(self.go(self.asks()), (1, 0))
        self.assertIn('"add export 0"', self.sent[0][2])
        self.assertEqual(self.go(self.asks(), NOW + 7200), (0, 0), "told two hours ago")
        self.assertEqual(self.go(self.asks(3), NOW + aa.TELL_AGAIN_S), (3, 0))
        first = self.sent[1][2].split("\n")[1]
        self.assertTrue(first.startswith("- STILL OPEN, told 1 times") and "add export 0" in first, first)

    def test_settled_waiting_and_held_asks_are_left_alone(self):
        for state in ("done", "answered", "dropped", "kept", "waiting", "running"):
            self.assertEqual(self.go(self.asks(state=state)), (0, 0), state)
        self.assertEqual(self.sent, [])

    def test_config_asks_go_to_the_config_orchestrator_and_no_project_sends_anothers(self):
        self.go(self.asks(config=True))
        self.assertEqual([s[1] for s in self.sent], ["config"])
        self.told.clear()
        self.assertEqual(self.go(self.asks(), root="/work/other"), (0, 0))

    def test_nobody_there_or_a_failed_send_is_tried_again(self):
        self.live = False
        self.assertEqual(self.go(self.asks()), (0, 1))
        def broken(*_):
            raise SystemExit("unconfirmed")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.go(self.asks(), send=broken), (0, 1))
        self.live = True
        self.assertEqual(self.go(self.asks(), NOW + 60), (1, 0))

    def test_a_long_list_stays_short_and_counts_the_rest(self):
        self.assertEqual(self.go(self.asks(20)), (aa.TELL_MAX, 0))
        self.assertIn("12 more", self.sent[0][2])
        self.go(self.asks(20), NOW + 60)
        self.assertIn("add export 11", self.sent[1][2], "the next ones follow in the next run")

    def test_nothing_is_started_when_no_orchestrator_is_live(self):
        import agent_roles
        with patch.object(agent_roles, "find", return_value=None), patch.object(agent_roles, "profile_here", return_value=("p", True)), \
                patch.object(agent_roles, "send") as send:
            self.assertFalse(aa.role_send("/work/shop", "project", "x"))
        send.assert_not_called()


class ItRunsByItself(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("RUNS", Path(tmp.name) / "runs.jsonl"),):
            p = patch.object(aa, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.hold = Path(tmp.name) / "heavy-hold.json"
        quiet = patch.dict(os.environ, AGENT_HEAVY_HOLD_FILE=str(self.hold))
        quiet.start()
        self.addCleanup(quiet.stop)
        self.a = argparse.Namespace(root="/work/shop", every=2, file=False, days=7)
        self.full = None

    def call(self, fn, now, got=None):
        out = io.StringIO()
        answer = got if isinstance(got, Exception) else None
        with patch.object(aa, "one_run", side_effect=answer, return_value=got), patch.object(aa.quota_resume, "soft_stop", return_value=self.full), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = fn(self.a, now)
        return code, out.getvalue()

    def test_three_runs_a_day_and_a_failed_one_is_tried_again_after_two_hours(self):
        good = aa.audit(said("add the calendar export button"), [], NOW, fake([ask()], {1: ("missing", [])}))
        self.a.every = aa.EVERY_H
        self.assertIn("1 missing", self.call(aa.tick, NOW, good)[1])
        self.assertIn("last run 420 min ago", self.call(aa.tick, NOW + 7 * 3600, good)[1])
        self.assertEqual(self.call(aa.tick, NOW + 8 * 3600, RuntimeError("gh pr: down"))[0], 3)
        self.assertIn("last run 60 min ago", self.call(aa.tick, NOW + 9 * 3600, good)[1])
        self.assertIn("1 missing", self.call(aa.tick, NOW + 10 * 3600, good)[1])

    def test_the_same_answer_again_keeps_a_line_and_not_its_texts(self):
        with tempfile.TemporaryDirectory() as tmp:
            memory, kept = aa.Memory(Path(tmp) / "asks.json"), lambda: [json.loads(x) for x in Path(tmp, "shown.jsonl").read_text().splitlines()]
            one = {"key": "k", "state": "missing", "proof": []}
            memory.show(one, [doc("reply", "a long text")], NOW)
            memory.verdicts["k"] = {"state": "missing", "proof": []}
            memory.show(one, [doc("reply", "a long text")], NOW + 60)
            memory.show({**one, "state": "done", "proof": ["PR#1"]}, [doc("reply", "a long text")], NOW + 120)
            self.assertEqual([("docs" in r, r.get("again")) for r in kept()], [(True, None), (False, "k"), (True, None)])
            self.assertEqual(kept()[1]["until"], NOW + 60)

    def test_it_runs_once_per_interval_and_a_failed_run_shows(self):
        good = aa.audit(said("add the calendar export button"), [], NOW, fake([ask()], {1: ("missing", [])}))
        self.assertEqual(self.call(aa.report, NOW)[0], 1, "no run at all is a fault")
        self.assertIn("1 missing", self.call(aa.tick, NOW, good)[1])
        self.assertIn("last run 60 min ago", self.call(aa.tick, NOW + 3600, good)[1])
        self.assertEqual(self.call(aa.tick, NOW + 3 * 3600, RuntimeError("gh pr: down"))[0], 3)
        self.assertIn("last run 1 min ago", self.call(aa.tick, NOW + 3 * 3600 + 60, good)[1], "a failed run waits its turn too")
        self.assertIn("1 missing", self.call(aa.tick, NOW + 5 * 3600, good)[1])
        code, said_ = self.call(aa.report, NOW + 5 * 3600)
        self.assertEqual(code, 0)
        self.assertIn("3 runs in 7 days, 1 failed", said_)
        self.assertIn("gh pr: down", said_)

    def test_a_mac_told_to_be_quiet_runs_no_check(self):
        self.hold.write_text('{"quiet": true}')
        with patch.object(aa, "one_run") as run_, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(aa.tick(self.a, NOW), 0)
        run_.assert_not_called()
        self.assertEqual(aa.runs(), [], "a skipped run is no run: the first one after the quiet time is due")

    def test_the_report_names_what_the_check_does_not_read(self):
        said_ = self.call(aa.report, NOW)[1]
        for gap in ("Codex chats that an agent opened", "other machines", "older than 7 days"):
            self.assertIn(gap, said_, "an empty result would look complete")
        self.assertNotIn("every message he typed, from the chats themselves", aa.__doc__)

    def test_near_the_subscription_limit_it_waits_and_says_so(self):
        self.full = (96, "five_hour")
        with patch.object(aa, "audit") as model:
            self.assertEqual(self.call(aa.tick, NOW)[0], 3)
        model.assert_not_called()
        self.assertIn("near its limit", self.call(aa.report, NOW)[1])

    def test_a_run_with_failed_calls_is_no_good_run(self):
        asks, meter = aa.audit(said("add the calendar export button"), [], NOW, lambda *_: (None, {}))
        self.assertEqual(self.call(aa.tick, NOW, (asks, meter))[0], 3)


class EachAskOnTheLoginItWasTypedOn(unittest.TestCase):
    """30 Dec 2026: the check of the config folder had stood still for two days, because one of two logins was near its limit. And his words
    from the chats of one login went through the other one."""
    WORK, HOME = "", "/login/home"

    def setUp(self):
        import boundaries
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        people = {"shop": {"class": "work", "logins": {}, "emails": []}, "home": {"class": "personal", "logins": {"claude": self.HOME}, "emails": []}}
        self.full, self.calls, self.memory = {}, [], Path(tmp.name)
        self.said = [self.typed("w", self.WORK, "add the export button"), self.typed("h", self.HOME, "add the garden page")]
        self.docs = [self.reply("REPLY w.1", self.WORK, "the export button is there"), self.reply("REPLY h.1", self.HOME, "the garden page is there")]
        for one in (patch.object(boundaries, "profiles", lambda ident=None: people), patch.object(boundaries, "names_other", lambda text, name: "garden" in text and name == "shop"),
                    patch.object(aa.auditor, "STATE", self.memory), patch.object(aa, "RUNS", self.memory / "ask-runs.jsonl"), patch.object(aa, "quiet", return_value=False),
                    patch.object(aa.quota_resume, "soft_stop", lambda runtime, folder=None, **_: self.full.get(folder)), patch.object(aa.auditor, "model", self.model),
                    patch.object(aa, "gather", lambda *_: ([dict(m) for m in self.said], [dict(d) for d in self.docs])), patch.object(aa, "loops", return_value={}),
                    patch.object(aa, "without_row", lambda m, *_: True), patch.object(aa, "missed_when_typed", self.late), patch.object(aa.obligations, "store_state", return_value=({}, 0))):
            one.start()
            self.addCleanup(one.stop)
        self.a = argparse.Namespace(root="/work/shop", every=8, file=False, days=7)

    def typed(self, sid, login, text, t=T):
        return {"id": f"m-{sid}", "t": t, "sid": sid, "login": login, "text": text}

    def reply(self, ident, login, text):
        return {"id": ident, "kind": "reply", "state": "an agent's reply to him", "t": T + 60, "sid": ident[6], "login": login, "text": text}

    def late(self, said, asks, now):
        self.written = [m["sid"] for m in said]
        return 0

    def model(self, system, text, tier=None, login="unnamed"):
        self.calls.append((login, text))
        if system is aa.LIST_RULES:
            return {"asks": [{"from": m["id"], "quote": m["text"], "ask": m["text"], "type": "do", "words": m["text"].split()} for m in self.said if m["id"] in text]}, {"tokens": 1}
        return {"verdicts": [{"id": i, "state": "missing", "proof": [], "why": "x"} for i in ("a1", "a2")]}, {"tokens": 1}

    def tick(self, hours=0):
        out = io.StringIO()
        self.calls.clear()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = aa.tick(self.a, NOW + hours * 3600)
        return code, out.getvalue()

    def test_a_drawn_miss_is_told_as_one_row_on_a_side_that_only_reads(self):
        rows = []
        for m in (*self.said, *self.docs):
            m["t"] = NOW - 1.5 * aa.DAY + (60 if "kind" in m else 0)
        with patch.object(aa, "without_row", lambda *_: False), patch.object(aa.obligations, "set_down", lambda root, row: rows.append(row)):
            self.assertEqual(self.tick()[0], 0)
        self.assertEqual([r["id"].startswith("ask-lost-") for r in rows], [True])
        self.assertEqual(aa.runs()[-1]["lost row"], rows[0]["id"])

    def through(self, login):
        return "\n".join(text for by, text in self.calls if by == login)

    def test_no_word_of_one_login_goes_through_the_other(self):
        self.docs += [{"id": "ROW 1", "kind": "row", "state": "open", "t": T + 60, "text": "export button asked by him", "login": None},
                      {"id": "ROW 2", "kind": "row", "state": "open", "t": T + 60, "text": "export button beside the garden wall"}]
        self.assertEqual(self.tick()[0], 0)
        work, home = self.through(self.WORK), self.through(self.HOME)
        self.assertEqual({by for by, _ in self.calls}, {self.WORK, self.HOME}, "every call names its login")
        self.assertIn("the export button is there", work)
        self.assertIn("the garden page is there", home)
        self.assertNotIn("garden", work)
        self.assertNotIn("export", home.replace("export button beside", ""))
        self.assertNotIn("asked by him", work + home, "his words of a chat nobody can place")

    def test_a_login_at_its_limit_skips_only_its_own_and_they_stay_due(self):
        self.full = {self.HOME: ("seven_day", 99, NOW + 60 * 3600)}
        code, said_ = self.tick()
        self.assertEqual((code, {by for by, _ in self.calls}), (0, {self.WORK}))
        self.assertIn(f"shop: 1 read; home: 1 wait until {aa.local(NOW + 60 * 3600)}", said_)
        self.assertEqual(self.written, ["w"], "what waits is not written down as read")
        [run_] = aa.runs()
        self.assertEqual((run_["ok"], run_["by"]["home"]["waits"]), (True, 1))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            aa.report(self.a, NOW + 60)
        self.assertIn("home: 1 wait until", out.getvalue())
        self.assertIn("1 of his messages were not checked", aa.auditor.down_line("/work/shop", NOW + 60))
        self.assertEqual((self.tick(3)[0], self.calls, len(aa.runs())), (0, [], 1), "only the full login is due: no run, and no failed one")
        self.assertEqual({by for by, _ in (self.tick(9), self.calls)[1]} - {self.WORK}, set())
        self.full = {}
        self.tick(10)
        self.assertEqual({by for by, _ in self.calls}, {self.HOME}, "due at once when its limit is gone, and the other one is not read again")
        self.assertEqual(aa.auditor.down_line("/work/shop", NOW + 10 * 3600), "")

    def test_with_every_login_full_the_run_fails_as_before(self):
        self.full = {self.HOME: ("seven_day", 99, NOW + 9e5), self.WORK: ("five_hour", 96, NOW + 9e5)}
        self.assertEqual((self.tick()[0], self.calls), (3, []))
        self.assertIn("near its limit", aa.runs()[0]["error"])

    def test_a_message_of_unknown_origin_waits_and_is_counted(self):
        self.said += [self.typed("c", None, "add the third thing"), {**self.typed("d", None, "add the fourth thing"), "login": "/login/gone"}]
        said_ = self.tick()[1]
        self.assertIn("unknown origin: 2 wait", said_)
        self.assertNotIn("thing", "".join(text for _, text in self.calls))
        self.said = self.said[:2]
        self.assertNotIn("unknown", self.tick(9)[1])
        self.assertEqual(aa.auditor.down_line("/work/shop", NOW + 9 * 3600), "", "none waits any more")

    def test_a_failed_call_of_one_login_makes_only_its_own_due_early(self):
        whole = self.model
        with patch.object(aa.auditor, "model", lambda system, text, tier=None, login=None: (None, {}) if login == self.HOME else whole(system, text, tier, login)):
            self.assertEqual(self.tick()[0], 3)
        self.assertEqual(self.tick(2)[0], 0)
        self.assertEqual({by for by, _ in self.calls}, {self.HOME})

    def test_another_plan_of_the_same_profile_pays_at_the_limit(self):
        import supervisor
        self.full = {self.HOME: ("seven_day", 99, NOW + 9e5)}
        with patch.object(supervisor, "other_plan", lambda names, own: "/login/spare" if names == ["home"] else own):
            self.assertEqual(self.tick()[0], 0)
        self.assertEqual({by for by, _ in self.calls}, {self.WORK, "/login/spare"})
        self.assertNotIn("garden", self.through(self.WORK))

    def test_practice_on_one_message_shows_no_later_words_of_another_login(self):
        self.said = [self.typed("p", aa.own_login(), "add the export button"), self.typed("h", self.HOME, "the export button beside the garden", T + 60)]
        words = self.memory / "words.txt"
        words.write_text("add the export button")
        with patch.object(aa, "own_login", return_value=self.WORK):
            self.said[0]["login"] = self.WORK
            aa.one_run(argparse.Namespace(root="/work/shop", words=str(words), at="2027-01-15T08:00:00Z"), NOW)
        self.assertTrue(self.calls)
        self.assertNotIn("garden", "".join(text for _, text in self.calls))

    def test_runs_from_before_count_for_every_login(self):
        aa.keep_run({"at": NOW - 3600, "root": "/work/shop", "ok": True, "read": "drawn", "read to": NOW - aa.DAY})
        self.assertIn("last run 60 min ago", self.tick()[1])

    def test_where_a_chat_a_row_and_a_worker_belong(self):
        with tempfile.TemporaryDirectory() as td:
            first, second = Path(td) / "first/projects", Path(td) / "second/projects"
            for folder, sid in ((first, "w"), (second, "h")):
                (folder / "x").mkdir(parents=True)
                (folder / "x" / f"{sid}.jsonl").write_text("")
            with patch.object(aa, "PROJECTS", first), patch.object(aa, "other_logins", return_value=[second]), patch.object(aa, "CONFIG", Path("/work/shop")):
                docs = aa.placed("/work/shop", [
                    {"id": "1", "kind": "row", "text": "", "chat": "w", "his": True}, {"id": "2", "kind": "row", "text": "", "chat": "h", "his": True},
                    {"id": "3", "kind": "row", "text": "", "chat": "x", "his": True}, {"id": "4", "kind": "row", "text": "", "chat": "", "his": False},
                    {"id": "5", "kind": "worker", "text": "", "profile": "home"}, {"id": "6", "kind": "commit", "text": ""},
                    {"id": "7", "kind": "worker", "text": "", "profile": None}])
        self.assertEqual([d.get("login", "all") for d in docs], ["", str(Path(td) / "second"), None, "all", self.HOME, "all", None])

    def test_a_projects_own_work_stays_on_its_login(self):
        import boundaries
        with patch.object(boundaries, "folder_profile", return_value="shop"), patch.object(aa, "PROJECTS", Path("/none")), patch.object(aa, "other_logins", return_value=[]):
            docs = aa.placed("/work/other", [{"id": "PR#1", "kind": "pr", "text": ""}, {"id": "2", "kind": "row", "text": "", "chat": "", "his": False}, {"id": "3", "kind": "commit", "text": ""}])
        self.assertEqual([d.get("login", "all") for d in docs], [self.WORK, self.WORK, "all"])


class FilingWaitsForTheSwitch(unittest.TestCase):
    def test_file_changes_nothing_until_the_switch_is_on(self):
        a = argparse.Namespace(root="/work/shop", file=True, since="", words="", at="")
        out = io.StringIO()
        with patch.object(aa, "gather", return_value=([], [])), patch.object(aa, "audit", return_value=([], {})), patch.object(aa, "Memory"), \
             patch.object(aa, "put_down", return_value=([], [])) as put, patch.object(aa, "hand_over", return_value=(0, 0)) as hand, \
             patch.object(aa, "loops", return_value={}) as loops, contextlib.redirect_stdout(out):
            aa.one_run(a, NOW)
            put.assert_not_called()
            hand.assert_not_called()
            self.assertFalse(loops.call_args.args[2])
            self.assertEqual(out.getvalue().count("filing is off"), 1)
            with patch.object(aa, "FILES", ("project",)):
                aa.one_run(a, NOW)
            put.assert_called_once()
            hand.assert_called_once()
            self.assertTrue(loops.call_args.args[2])


class AskSourceProfiles(unittest.TestCase):
    def test_cached_and_fresh_asks_keep_native_source_root_outside_model_judgement(self):
        messages=said('add the calendar export button')
        messages[0]['origin_root']='/fixture/source'
        memory=aa.Memory()
        for run in range(2):
            asks,_=aa.audit(messages,[],NOW,fake([ask()],{1:('missing',[])}),memory)
            self.assertEqual(asks[0].get('origin_root'),'/fixture/source')

    def test_chat_reader_distinguishes_config_chat_from_project_chat(self):
        import re,datetime,os
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)/'shop';config=Path(td)/'agents';projects=Path(td)/'chats'
            project_dir=projects/'shop';config_dir=projects/re.sub(r'[^A-Za-z0-9]','-',str(config))
            home_dir=projects/re.sub(r'[^A-Za-z0-9]','-',str(Path(td)/'.claude'))
            project_dir.mkdir(parents=True);config_dir.mkdir();home_dir.mkdir()
            for folder,text in [(project_dir,'add the calendar export button'),(config_dir,'keep the source profile'),(home_dir,'make the sidebar shorter')]:
                row=dict(type='user',timestamp=datetime.datetime.fromtimestamp(T,datetime.timezone.utc).isoformat(),message=dict(role='user',content=text))
                target=folder/'fixture.jsonl'
                target.write_text(json.dumps(row,separators=(',',':'))+'\n')
                os.utime(target,(T+1,T+1))
            with patch.object(aa,'PROJECTS',projects),patch.object(aa,'CONFIG',config),patch.object(aa,'worker_chats',return_value=set()),patch.object(aa.agent_sends,'noted',return_value=False):
                messages,_=aa.read_chats(root,T-1,T+1)
            self.assertEqual({m['text']:m.get('origin_root') for m in messages},
                             {'add the calendar export button':str(root),'keep the source profile':str(config),'make the sidebar shorter':str(config)})

    def test_a_sub_orchestrators_opening_brief_is_never_his_words(self):
        import re,datetime,os
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)/'shop';config=Path(td)/'agents';projects=Path(td)/'chats'
            folder=projects/re.sub(r'[^A-Za-z0-9]','-',str(config));folder.mkdir(parents=True)
            row=lambda at,text:json.dumps(dict(type='user',timestamp=datetime.datetime.fromtimestamp(at,datetime.timezone.utc).isoformat(),
                                               message=dict(role='user',content=text)),separators=(',',':'))+'\n'
            brief=('<command-message>sk:work-sub-orchestrator</command-message>\n<command-name>/sk:work-sub-orchestrator</command-name>\n'
                   '<command-args>a config fault to repair</command-args>')
            (folder/'sub.jsonl').write_text(row(T,brief)+row(T+1,'keep the source profile'))
            (folder/'codex.jsonl').write_text(row(T+2,'/sk:work-sub-orchestrator another brief'))
            for path in folder.iterdir():os.utime(path,(T+9,T+9))
            with patch.object(aa,'PROJECTS',projects),patch.object(aa,'CONFIG',config),patch.object(aa,'worker_chats',return_value=set()),patch.object(aa.agent_sends,'noted',return_value=False):
                messages,_=aa.read_chats(root,T-1,T+9)
            self.assertEqual([m['text'] for m in messages],['keep the source profile'])

    def test_a_codex_chat_he_typed_in_counts_and_one_a_program_started_does_not(self):
        import datetime,os
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)/'shop';codex=Path(td)/'codex';codex.mkdir()
            at=lambda t:datetime.datetime.fromtimestamp(t,datetime.timezone.utc).isoformat()
            say=lambda t,role,text,**more:dict(timestamp=at(t),type='response_item',payload=dict(type='message',role=role,content=[dict(type='input_text' if role=='user' else 'output_text',text=text)],**more))
            for name,cwd,meta in (('his',root/'app',dict(originator='codex-tui',source='cli')),('run',root,dict(originator='codex_exec',source='exec')),
                                  ('reader',root,dict(originator='codex-tui',source=dict(subagent='review'))),('else',Path(td)/'other',dict(originator='codex-tui',source='cli')),('brief',root,dict(originator='codex-tui',source='cli'))):
                rows=[dict(timestamp=at(T),type='session_meta',payload=dict(cwd=str(cwd),**meta)),say(T+1 if name=='brief' else T+4,'user',f'add the {name} button'+' and all that belongs to it'*(9*(name=='brief'))),
                      say(T+5,'assistant','I look first.',phase='commentary'),say(T+6,'assistant','The button stands there.',phase='final_answer')]
                target=codex/f'rollout-{name}.jsonl';target.write_text(''.join(json.dumps(r)+'\n' for r in rows));os.utime(target,(T+9,T+9))
            with patch.object(aa,'PROJECTS',codex),patch.object(aa,'CODEX',codex),patch.object(aa,'CONFIG',Path(td)/'agents'):
                said,replies=aa.read_chats(root,T-1,T+9)
            self.assertEqual([(m['text'],m['origin_root']) for m in said],[('add the his button',str(root))])
            self.assertEqual([r['text'] for r in replies],['The button stands there.'])

    def test_config_message_wakes_service_but_missing_project_top_still_waits(self):
        import agent_roles
        with patch.object(agent_roles,'load',return_value={}),patch.object(agent_roles,'find',return_value=None), \
             patch.object(agent_roles,'profile_here',return_value=('fixture',True)),patch.object(agent_roles,'send',return_value=(0,'fixture-service')) as send:
            self.assertTrue(aa.role_send('/fixture/project','config','fault'))
            self.assertEqual(send.call_args.args[1],'sub-orchestrator')
            self.assertEqual(send.call_args.kwargs['scope'],'config')
            self.assertFalse(aa.role_send('/fixture/project','project','waiting'))
            self.assertEqual(send.call_count,1)


class LoopsAndJudgesReallyRan(unittest.TestCase):
    """ "ensure that the loops ie gauntlet etc and judges work as they're supposed to and are called everytime and not skipped": read from the gate's own line on the merged commit."""

    HEAD = "ab" * 20

    def merged(self, n=7, head=None, t=NOW - 60):
        return {"number": n, "url": f"https://github.com/o/shop/pull/{n}", "headRefOid": head or self.HEAD,
                "mergedAt": aa.dt.datetime.fromtimestamp(t, aa.dt.timezone.utc).isoformat()}

    def ledger(self, *lines, at="2027-01-15T10:00:00Z", kind="gate"):
        return f"## {at} · session s · {kind}\n\n" + "\n".join(lines) + "\n"

    def why(self, *texts):
        got = aa.unchecked([self.merged()], [r for t in texts for r in aa.gate_results(t)])
        return got[0][1] if got else ""

    def test_only_a_finished_result_on_the_merged_commit_counts(self):
        self.assertEqual(self.why(self.ledger(f"gate: feat {self.HEAD} PASS deep All stages ran")), "")
        self.assertEqual(self.why(self.ledger(f'gate: feat {self.HEAD} N/A deep "waived by Simon: merge it now"')), "")
        self.assertIn("no result", self.why())
        self.assertIn("no result", self.why(self.ledger(f"gate: feat {'cd' * 20} PASS deep All stages ran")), "an older version was checked")
        self.assertIn("Not run: sk:ship-review", self.why(self.ledger(f"gate: feat {self.HEAD} BLOCKED deep Not run: sk:ship-review")))
        self.assertIn("N/A", self.why(self.ledger(f"gate: feat {self.HEAD} N/A light a small change")), "an agent's sentence")

    def test_the_newest_result_wins_in_whichever_file_it_stands(self):
        passed = self.ledger(f"gate: feat {self.HEAD} PASS deep All stages ran", at="2027-01-15T10:00:00Z")
        blocked = self.ledger(f"gate: feat {self.HEAD} BLOCKED deep a judge said FIX", at="2027-01-15T11:00:00Z")
        self.assertIn("said FIX", self.why(blocked, passed))
        self.assertIn("said FIX", self.why(passed, blocked))

    def test_a_pasted_line_or_an_agents_note_is_no_result(self):
        line = f"gate: feat {self.HEAD} PASS deep All stages ran"
        self.assertIn("no result", self.why(self.ledger("````", self.ledger(line), "```", line, "````")))
        self.assertIn("no result", self.why(self.ledger(line, kind="note")))

    def run_it(self, folder, prs, now=NOW, start=T, file=True, reached=True):
        sent, home = [], Path(folder).resolve()
        with patch.object(aa.obligations, "product_root", return_value=home), patch.object(aa.obligations, "registered", return_value=[]), \
                patch.object(aa.obligations, "product_rollout_epoch", return_value=start), \
                patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": folder + "/log.jsonl"}), \
                patch.object(aa.obligations, "product_inventories", return_value=[{"root": str(home), "repo": "o/shop", "windows": [{"prs": prs}]}, {"root": "/other", "windows": [{"prs": [self.merged(99)]}]}]):
            got = aa.loops(home, now, file, lambda _root, scope, text: sent.append((scope, text)) or reached)
        rows = [r for r in aa.obligations.store_state(home)[0].values() if r.get("kind") == "loops"]
        return got, sent, rows

    def test_skipped_ones_become_one_row_and_one_message_and_settle_once(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / ".context").mkdir()
            got, sent, rows = self.run_it(folder, [self.merged(7), self.merged(8, "cd" * 20)])
            self.assertEqual((got["merged"], got["unchecked"], len(sent), len(rows)), (2, 2, 1, 1))
            self.assertEqual((sent[0][0], rows[0]["owner"], rows[0]["prs"]), ("project", "orchestrator", [7, 8]))
            self.assertIn("https://github.com/o/shop/pull/7", sent[0][1])
            self.assertEqual(self.run_it(folder, [self.merged(7), self.merged(8, "cd" * 20)])[1], [], "told once")
            _, sent, rows = self.run_it(folder, [self.merged(7), self.merged(8, "cd" * 20), self.merged(9, "ef" * 20)])
            self.assertEqual((len(sent), len(rows), rows[0]["prs"]), (1, 1, [7, 8, 9]))
            aa.obligations.store_add(Path(folder).resolve(), {"t": "close", "id": rows[0]["id"], "ts": NOW, "evidence": "both judges on the merged version: SHIP"})
            _, sent, rows = self.run_it(folder, [self.merged(7), self.merged(8, "cd" * 20), self.merged(9, "ef" * 20)])
            self.assertEqual((sent, [r["state"] for r in rows]), ([], ["closed"]), "settled with results, never asked again")
            _, sent, rows = self.run_it(folder, [self.merged(9, "ef" * 20), self.merged(10, "12" * 20)])
            self.assertEqual((len(sent), [r["prs"] for r in rows if r["state"] == "open"]), (1, [[10]]))

    def test_before_results_reach_this_machine_nothing_is_judged(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.run_it(folder, [self.merged()], start=NOW)[0], {"merged": 0, "unchecked": 0, "numbers": []})
            got, sent, rows = self.run_it(folder, [self.merged()], file=False)
            self.assertEqual((got["unchecked"], sent, rows), (1, [], []), "read-only without --file")

    def test_a_merge_since_then_counts_by_the_record_as_it_stood_when_it_merged(self):
        import machine_allocator
        import merge_record
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": folder + "/log.jsonl", "AGENT_MACHINE_REGISTRY": folder + "/machines.json"}):
            home, heads = Path(folder).resolve(), {n: f"{n:02d}" * 20 for n in range(10, 18)}
            (home / "machines.json").write_text(json.dumps({"machines": [{"name": "box", "boundary": "shared"}, {"name": "far", "boundary": "shared"}]}))
            (home / ".context").mkdir()
            line = "\n".join(self.ledger(f"gate: feat {heads[n]} PASS deep All stages ran") for n in (10, 11))
            (home / ".context" / "intent-ledger.md").write_text(line)
            at = lambda s: aa.dt.datetime.fromtimestamp(NOW + s, aa.dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
            row = lambda n, result, s=-90, **more: merge_record.add({"at": at(s), "repo": "o/shop", "pr": n, "head": heads[n], "result": result, **more})  # noqa: E731
            row(12, "PASS")
            row(13, "FAIL", rows=["Money: missing"])
            row(14, "FAIL", rows=["User journey: no table"], seen=[])
            row(14, "WAIVED", -80, source="waiver", rows=["User journey: no table"])
            row(15, "PASS", s=-10)  # written after the merge
            row(16, "FAIL", rows=["User journey: no table"])  # the last run was on another machine; for 17 it ran there after the merge
            there = "".join(json.dumps({"at": at(s), "repo": "o/shop", "pr": n, "head": heads[n], "result": "PASS"}) + "\n" for n, s in ((16, -70), (17, -20)))
            def hc(argv, **_):
                return argparse.Namespace(returncode=0, stdout=there, stderr="") if "box" in argv else argparse.Namespace(returncode=1, stdout="", stderr="no line")
            prs = [{**self.merged(n, head), "mergedAt": at(-60)} for n, head in heads.items()]
            prs[0]["mergedAt"] = at(-600)  # before a merge read the record: the gate line counts as it always did
            epochs = lambda marker, **_: NOW - 300 if marker == aa.RECORD["marker"] else T  # noqa: E731
            with patch.object(aa.obligations, "product_root", return_value=home), patch.object(aa.obligations, "registered", return_value=[]), \
                    patch.object(aa.obligations, "product_rollout_epoch", side_effect=epochs), patch.object(machine_allocator, "run_hc", side_effect=hc) as asked, \
                    patch.object(aa.obligations, "product_inventories", return_value=[{"root": str(home), "repo": "o/shop", "windows": [{"prs": prs}]}]):
                got = aa.loops(home, NOW)
                self.assertEqual(asked.call_count, 2, "each machine once for all of them")
                [why] = [why for p, why in aa.without_record("o/shop", prs) if p["number"] == 13]
        self.assertEqual(got, {"merged": 8, "unchecked": 4, "numbers": [11, 13, 15, 17]})
        self.assertIn("4 of 8 merged pull requests without a finished check on the merged commit, #11, #13, #15, #17", aa.loops_line(got))
        self.assertEqual(why, "open: Money: missing; not read: far (no line)")

    def test_a_part_that_cannot_count_says_so_and_the_asks_still_count(self):
        a = argparse.Namespace(root="/work/shop", file=False)
        with patch.object(aa, "gather", return_value=([], [])), patch.object(aa, "Memory"), patch.object(aa, "audit", return_value=([], {"messages": 0})), \
                patch.object(aa.obligations, "product_root", side_effect=ValueError("no primary checkout")):
            _, meter = aa.one_run(a, NOW)
        self.assertIn("NOT COUNTED: ValueError: no primary checkout", aa.loops_line(meter["loops"]))


AUDIT = """# An audit
| Id | Asked | His words | In live config | Practice since | Verdict | Next step |
|---|---|---|---|---|---|---|
| A1 | 1 Feb | "keep the blue export button" | bin/x.py abc1234def | a user used it | WORKS | none |
| A2 | 1 Feb | "stop the second worker from starting" | queue | it started one | FAILS | land it |
| A3 | 1 Feb | restart by itself | skill | none yet | NOT SEEN YET | the next restart |
| A4 | 1 Feb | a table of the open work | no | none | ON A BRANCH status | land |
| A5 | 1 Feb | pictures by themselves | no | none | NOT BUILT | build |
"""


class Works(unittest.TestCase):
    """KPIS.md 4: an ask is finished only on a real event after it went live, read by someone who did not build it."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        state = Path(self.dir.name)
        patcher = patch.object(aa.auditor, "STATE", state)
        patcher.start()
        self.addCleanup(patcher.stop)
        (state / "audit.md").write_text(AUDIT)
        self.table = str(state / "audit.md")

    def seed(self):
        return aa.seed(self.table, T, timed=lambda ref: T - 100)

    def got(self, now=T + 60, records=None):
        return aa.score(aa.clause_rows(), now, records)

    def test_the_seed_counts_only_what_was_read_as_working(self):
        self.assertEqual(self.seed(), 5)
        self.assertEqual(self.seed(), 0)  # a second seed replaces nothing
        got = self.got()
        self.assertEqual((got["works"], got["total"], got["failing"], got["late"]), (1, 5, ["A2"], []))
        row = aa.clause_rows()["A1"]
        self.assertEqual((row["live_at"], row["ref"], row["events"][0]["evidence"]), (T - 100, "abc1234def", "audit.md:4"))
        self.assertEqual(aa.works_line(got), "works in real use: 1 of 5")

    def test_the_builder_cannot_say_it_works(self):
        row = {"builder": "aaaa1111-2222", "live_at": T}
        place = "app.log:12"
        self.assertIn("built this", aa.refusal(row, "aaaa1111-2222", place, env={}))
        self.assertIn("built this", aa.refusal(row, "someone", place, env={"CLAUDE_CODE_SESSION_ID": "aaaa1111-2222"}))
        self.assertEqual(aa.refusal(row, "bbbb3333-4444", place, env={}), "")

    def test_a_script_that_ran_is_no_event_and_a_place_is_needed(self):
        for seen in ("events.jsonl@12 config_script_run", "queue.log:3 the script was called", "out.log:4 tests passed",
                     "land.log:9 registration done", "landed 12:00 in session abcd1234"):
            self.assertIn("only shows", aa.refusal({}, "reader", seen, env={}), seen)
        self.assertIn("needs a place", aa.refusal({}, "reader", "he got the file", env={}))
        self.assertIn("needs a place", aa.refusal({}, "reader", "he got the file at 12:00", env={}))
        self.assertEqual(aa.refusal({}, "reader", "he got the file at 12:00, session abcd1234", env={}), "")

    def test_the_command_refuses_and_records(self):
        live = time.time() - 100
        with contextlib.redirect_stdout(io.StringIO()), patch.object(aa, "live_time", lambda ref: live):
            aa.main(["works", "add", "Z1", "--ask", "a queue line", "--builder", "builder-one"])
            with self.assertRaises(SystemExit) as not_live:
                aa.main(["works", "mark", "Z1", "pass", "--by", "reader-two", "--evidence", "app.log:1"])
            aa.main(["works", "live", "Z1", "--ref", "#12"])
            with self.assertRaises(SystemExit) as own:
                aa.main(["works", "mark", "Z1", "pass", "--by", "builder-one", "--evidence", "app.log:1"])
            self.assertEqual(self.got(live + 25 * 3600)["late"], ["Z1"])
            aa.main(["works", "wait", "Z1", "the next queue start"])
            self.assertEqual(self.got(live + 25 * 3600)["late"], [])
            aa.main(["works", "mark", "Z1", "pass", "--by", "reader-two", "--evidence", "app.log:1"])
        self.assertIn("not live yet", str(not_live.exception))
        self.assertIn("built this", str(own.exception))
        self.assertEqual(self.got(time.time() + 1)["works"], 1)

    def test_only_a_real_signal_from_the_outcome_store_counts(self):
        self.seed()
        check = {"result": "pass", "at": T + 5, "evidence": "events.jsonl@7"}
        def records(ident, kind):
            return {"r": {"sha": "abc1234def99", "criteria": [{"id": ident, "check": {"where": {"kind": kind, "t": kind}}, "checks": [check]}]}}
        rows = {"A": {"ref": "abc1234def", "state": "live", "live_at": T, "events": []}}
        self.assertEqual(aa.score(rows, T + 9, records("ran", "config_script_run"))["works"], 0)
        self.assertEqual(aa.score(rows, T + 9, records("main-passes-its-suite", "post-merge-suite"))["works"], 0)
        self.assertEqual(aa.score(rows, T + 9, records("button-shown", "tap"))["works"], 1)

    def test_the_same_words_again_after_live_fail_the_row(self):
        self.seed()
        again = "as I said, stop the second worker from starting please"
        def message(t):
            return {"t": t, "sid": "cafe0123-chat", "text": again}
        self.assertEqual(aa.repeats([message(T - 500)]), 0)  # typed before it went live: the ask itself
        row = aa.clause_rows()["A2"]
        row_live = row["live_at"]
        self.assertEqual(aa.repeats([message(row_live + 10), {"t": row_live + 11, "sid": "x", "text": "stop the worker"}]), 1)
        self.assertEqual(aa.repeats([message(row_live + 10)]), 0)  # written once
        self.assertEqual(aa.repeats([{"t": T + 100, "sid": "cafe0123", "text": "keep the blue export button"}]), 1)
        self.assertIn("A1", self.got(T + 200)["failing"])

    def test_live_time_is_the_first_landing_that_holds_the_commit(self):
        history = [{"sha": f"{n}" * 40, "landed_at": n * 10.0, "result": "landed"} for n in range(1, 8)]
        with patch.object(aa, "land_history", lambda root=None: history):
            holds = lambda root, sha, landed: int(landed[0]) >= 5  # noqa: E731
            self.assertEqual(aa.live_time("abc1234d", inside=holds), 50.0)
            self.assertEqual(aa.live_time("abc1234d", inside=lambda *a: False), 0)

    def test_a_run_of_the_ask_lists_leaves_the_rows(self):
        self.seed()
        memory = aa.Memory(aa.auditor.STATE / "asks.json")
        memory.save()
        self.assertEqual(len(aa.clause_rows()), 5)


BEHAVIOUR = """# A behaviour test
| # | Behaviour | Verdict | What was seen | Repair |
|---|---|---|---|---|
| 1 | A queued job says why | FAILS | it said nothing | next unit |
| 4b | His "wake up now" works | NOT SEEN | nothing yet | next real use |
| 8 | A new part needs a looked-up name | not landed at test time | | later |
| 9 | The list is short | WORKS since 12:00 | two lines | none |
| 5 | His one word is enough | WORKS | merged | none |

## Later
| # | Behaviour | Verdict | What was seen | What shows it, by when |
|---|---|---|---|---|
| 1 | A queued job says why | NOT SEEN YET | dry run only | the next queued job, by 3 Feb |
| 5 | A leaning counts | NOT SEEN YET | dry run only | his next leaning |
"""
LANDING = {"clauses": {"31": "the next table", "43": "the next walk"}, "builder": "aaaa1111-build"}


class AfterALanding(unittest.TestCase):
    """A landing reopens the clauses it changed and two that worked; only a reader closes them."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for patcher in (patch.object(aa.auditor, "STATE", Path(self.dir.name)), patch.object(aa, "land_history", lambda root=None: [])):
            patcher.start()
            self.addCleanup(patcher.stop)
        def row(result, at, **kw):
            events = [{"result": result, "at": at, "evidence": f"app.log:{int(T - at)}", "reader": "audit"}] if result else []
            return dict({"ask": "a", "words": [], "builder": "", "ref": "", "state": "live", "live_at": T - 900,
                         "awaits": "", "events": events}, **kw)
        with aa.clauses() as rows:
            rows.update(A1=row("pass", T - 300), A2=row("fail", T - 500), A3=row("pass", T - 200), A4=row("pass", T - 100),
                        B9=row("", 0, numbers=["31", "37"]))

    def land(self, sha="f" * 40, at=T, plan=LANDING):
        return aa.landed(sha, at, plan, records={})

    def gaps(self, check, now, sha="f" * 40):
        import outcome_verification as ov
        got = ov.behaviour_gaps({"r": {"sha": sha, "real_use": check}}, aa.clause_rows(), now)
        return {g["id"]: (g["why"], g["overdue"]) for g in got}

    def mark(self, ident, result, *more, now=T + 100, by="reader-two"):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with patch.object(aa.time, "time", lambda: now), patch.dict(os.environ, CLAUDE_CODE_SESSION_ID="", CLAUDE_SESSION_ID="",
                                                                        AGENT_OUTCOME_STATE=str(Path(self.dir.name) / "o.json")):
                aa.main(["works", "mark", ident, result, "--by", by, "--evidence", "app.log:7", *more])
        return out.getvalue()

    def iso(self, t):
        return aa.dt.datetime.fromtimestamp(t).isoformat()

    def test_the_named_clauses_wait_and_the_two_longest_unread_are_picked(self):
        check = self.land()
        self.assertEqual(check["clauses"], {"B9": "the next table", "C43": "the next walk"})
        self.assertEqual(list(check["kept"]), ["A1", "A3"])  # A4 was read last, A2 did not work
        rows = aa.clause_rows()
        self.assertEqual((rows["C43"]["live_at"], rows["C43"]["awaits"], rows["B9"]["ref"]), (T, "the next walk", "f" * 40))
        self.assertEqual([rows[i].get("barred") for i in ("A1", "A3", "B9", "C43", "A4")], [["aaaa1111-build"]] * 4 + [None])
        self.land(at=T + 50)  # the same landing activated again
        self.assertEqual(aa.clause_rows()["C43"]["live_at"], T)

    def test_two_second_looks_are_open_at_a_time_and_a_reading_makes_room(self):
        self.assertEqual(list(self.land(plan={"clauses": {}})["kept"]), ["A1", "A3"])
        self.assertEqual(list(self.land(plan={"clauses": {}})["kept"]), ["A1", "A3"], "the same landing activated again")
        self.assertEqual(self.land(sha="e" * 40, at=T + 50, plan={"clauses": {}})["kept"], {}, "both still wait for a reader")
        self.mark("A1", "pass", "--at", self.iso(T + 60))
        self.assertEqual(list(self.land(sha="d" * 40, at=T + 200, plan={"clauses": {}})["kept"]), ["A4"])

    def test_an_older_landing_recovered_late_takes_nothing_back(self):
        self.land(at=T)
        self.land(sha="e" * 40, at=T - 50)
        self.assertEqual((aa.clause_rows()["C43"]["ref"], aa.clause_rows()["C43"]["check_at"]), ("f" * 40, T))

    def test_the_builder_of_the_landing_cannot_read_what_it_listed(self):
        self.land()
        for ident in ("C43", "A1"):
            with self.assertRaises(SystemExit) as refused:
                self.mark(ident, "pass", "--at", self.iso(T + 10), by="aaaa1111-build")
            self.assertIn("built this", str(refused.exception), ident)

    def test_works_needs_the_time_of_an_event_after_the_landing(self):
        check = self.land()
        for more, why in (((), "when the event happened"), (("--at", self.iso(T - 10)), "between the landing"),
                          (("--at", self.iso(T + 900)), "between the landing"), (("--at", "noonish"), "when the event happened")):
            with self.assertRaises(SystemExit) as refused:
                self.mark("A1", "pass", *more)
            self.assertIn(why, str(refused.exception), more)
        self.mark("A1", "pass", "--at", self.iso(T + 10))
        self.assertNotIn("A1", self.gaps(check, T + 100))

    def test_not_seen_yet_takes_a_date_and_opens_again_when_it_passes(self):
        check = self.land()
        for more in ((), ("--until", self.iso(T + 10)), ("--until", self.iso(T + 30 * 86400))):
            with self.assertRaises(SystemExit) as refused:
                self.mark("C43", "unseen", *more)
            self.assertIn("--until", str(refused.exception), more)
        self.mark("C43", "unseen", "--until", self.iso(T + 3600))
        self.assertNotIn("C43", self.gaps(check, T + 200))
        self.assertEqual(self.gaps(check, T + 7200)["C43"][1], True)
        got = aa.score(aa.clause_rows(), T + 200)
        self.assertNotIn("C43", got["failing"])  # neither works nor fails
        self.assertIn("C43", got["waiting"])
        self.assertIn("C43", aa.score(aa.clause_rows(), T + 3 * 86400)["waiting"])

    def test_open_until_a_reader_marks_each_and_overdue_after_a_day(self):
        check = self.land()
        self.assertEqual(self.gaps(check, T + 3600), {i: ("no result", False) for i in ("B9", "C43", "A1", "A3")})
        self.assertEqual(self.gaps(check, T + 25 * 3600), {i: ("no result", True) for i in ("B9", "C43", "A1", "A3")})
        with aa.clauses() as rows:  # his own repeated words and the outcome store are no reader
            rows["A1"]["events"].append({"result": "fail", "at": T + 9, "evidence": "typed again", "reader": "his message"})
        self.assertIn("A1", self.gaps(check, T + 200))
        for ident in ("B9", "C43", "A1", "A3"):
            self.mark(ident, "pass", "--at", self.iso(T + 10))
        self.assertEqual(self.gaps(check, T + 25 * 3600), {})

    def test_a_later_landing_takes_over_the_clause(self):
        first = self.land()
        self.land(sha="d" * 40, at=T + 500, plan={"clauses": {"43": "again"}, "builder": ""})
        self.assertNotIn("C43", self.gaps(first, T + 25 * 3600))
        self.assertIn("B9", self.gaps(first, T + 25 * 3600))

    def test_a_fail_on_a_row_that_worked_names_what_landed_between_newest_first(self):
        history = [{"sha": c * 40, "landed_at": t} for c, t in (("1", T - 400), ("2", T - 250), ("3", T + 20), ("4", T + 500))]
        with patch.object(aa, "land_history", lambda root=None: history):
            self.land()
            said = self.mark("A1", "fail", "--at", self.iso(T + 30))
            self.assertEqual(aa.clause_rows()["A1"]["events"][-1]["suspects"], ["33333333", "22222222"])
            self.assertIn("first suspect landed between: 33333333 (also 22222222)", said)
            self.mark("A2", "fail")  # it did not work before: nothing to suspect
            self.assertNotIn("suspects", aa.clause_rows()["A2"]["events"][-1])

    def test_due_lists_the_open_check(self):
        check = self.land()
        store = Path(self.dir.name) / "o.json"
        store.write_text(json.dumps({"r": {"sha": "f" * 40, "real_use": check}}))
        with patch.dict(os.environ, AGENT_OUTCOME_STATE=str(store)), contextlib.redirect_stdout(io.StringIO()) as out:
            aa.main(["works", "due"])
        self.assertIn("ffffffff landed", out.getvalue())
        self.assertIn("C43  no result; shows when: the next walk", out.getvalue())

    def test_a_behaviour_test_seeds_rows_and_the_later_reading_wins(self):
        table = Path(self.dir.name) / "smoke.md"
        table.write_text(BEHAVIOUR)
        self.assertEqual(aa.seed(table, T, timed=lambda ref: 0), 6)
        rows = aa.clause_rows()
        self.assertEqual((rows["S5"]["events"][0]["result"], rows["S5-2"]["awaits"]), ("pass", "his next leaning"))
        self.assertEqual([rows[i]["state"] for i in ("S1", "S4b", "S8", "S9")], ["live", "live", "branch", "live"])
        self.assertEqual((rows["S1"]["awaits"], rows["S1"]["events"]), ("the next queued job, by 3 Feb", []))
        self.assertEqual((rows["S4b"]["awaits"], rows["S4b"]["words"]), ("next real use", ["wake up now"]))
        self.assertEqual(rows["S9"]["events"][0]["result"], "pass")
        self.assertEqual(aa.seed(table, T, timed=lambda ref: 0), 0)

    def test_a_second_seed_adds_the_list_numbers_to_the_rows_it_has(self):
        table = Path(self.dir.name) / "audit.md"
        table.write_text("| A1 | 2 Feb; rows 31, 37, 38 | x | none | none | WORKS | none |\n"
                         "| A3 | row 25, 22 Dec 18:20 | y | none | none | WORKS | none |\n")
        aa.seed(table, T, timed=lambda ref: 0)
        self.assertEqual([aa.clause_rows()[i]["numbers"] for i in ("A1", "A3")], [["31", "37", "38"], ["25"]])
        self.assertEqual(aa.clause_rows()["A1"]["ask"], "a")  # only the numbers are added


class TheTable(unittest.TestCase):
    def test_open_asks_come_first_and_json_keeps_his_words(self):
        asks, meter = aa.audit(said("add the calendar export button", "fix the login page"), [pr(1, "merged")], NOW,
                               fake([ask(), ask("fix the login page", at="m2")], {1: ("done", ["PR#1"]), 2: ("missing", [])}))
        rows = [r for r in aa.table(asks, meter).splitlines() if r.startswith("| ")][1:]
        self.assertIn("fix the login page", rows[0])
        self.assertIn("add the calendar export button", json.dumps(asks))


if __name__ == "__main__":
    unittest.main()
