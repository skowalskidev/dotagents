#!/usr/bin/env python3
"""Tests for bin/asked_questions.py: a question put to him leaves the list only by his answer, its own end or a reason."""
import contextlib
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
import asked_questions as aq  # noqa: E402
import obligations as ob  # noqa: E402

DAY = 86400
T0 = 1_797_000_000


def reply(steps, t=T0, sid="chat", **more):
    return dict(t=t, sid=sid, text="Done.\n\n**Your call:**\n" + "\n".join(f"{n}. {s}" for n, s in enumerate(steps, 1)), **more)


def typed(text, t=T0 + 60, sid="chat"):
    return dict(t=t, sid=sid, text=text)


class Reading(unittest.TestCase):
    def words(self, text):
        return [[w for w, _, _ in some] for some in aq.offered(text)]

    def test_one_choice_in_one_step_is_a_question_and_several_are_bundled(self):
        alone, bundled = self.words(reply(['**#4100:** "ship it now" (recommended) or "leave it off".', "Reply `keep the bar` or `drop the bar`; and \"big font\" or \"small font\".",
                                           'Theme:\n   - "dark first": I start tonight.\n   - "light first".', "Open the page on your phone."])["text"])
        self.assertEqual(alone, [["ship it now", "leave it off"], ["dark first", "light first"]])
        self.assertEqual(bundled, [["keep the bar", "drop the bar"], ["big font", "small font"]])

    def test_a_table_row_or_a_paragraph_is_a_question_and_an_example_is_none(self):
        table = "**Your call:**\n\n| Reply | What |\n|---|---|\n| **merge 4100** / **wait for me** | [#4100](https://x/pull/4100) the bar |\n"
        self.assertEqual(self.words(table)[0], [["merge 4100", "wait for me"]])
        self.assertEqual(self.words('**Questions**\n\nThe bar: "keep the bar" or "drop the bar"?')[0], [["keep the bar", "drop the bar"]])
        self.assertEqual(self.words('He wrote "keep the bar" or "drop the bar".'), [[], []], "no closing block")
        self.assertEqual(self.words('**Your call:**\n```\n"keep the bar" or "drop the bar"\n```\n> "big font" or "small font"\n'), [[], []])

    def test_a_question_asked_ten_times_is_one_and_two_pull_requests_are_two(self):
        ask = lambda n, t: reply([f'**#{n}:** "merge {n}" or "wait for me".'], t)
        alone, _ = aq.questions([ask(4100, T0 + i) for i in range(10)] + [ask(4200, T0 + 20)])
        self.assertEqual([(q["prs"], q["times"], q["first"], q["last"]) for q in alone], [(["4100"], 10, T0, T0 + 9), (["4200"], 1, T0 + 20, T0 + 20)])
        self.assertEqual(aq.questions([reply(['"keep the bar" or "drop the bar"'], kind="report")]), ([], []), "a report never reached him")

    def test_only_his_own_clear_words_answer(self):
        q = aq.questions([reply(['"keep the bar" or "drop the bar"'])])[0][0]
        for text in ("drop the bar", "ok, drop the bar please.\nand then the font"):
            self.assertTrue(aq.answer(q, [typed(text)]), text)
        for text in ("should we drop the bar?", "drop the bar?", "don't drop the bar yet", '"keep the bar" or "drop the bar"', "ok", "the bar is ugly"):
            self.assertIsNone(aq.answer(q, [typed(text)]), text)
        self.assertIsNone(aq.answer(q, [typed("drop the bar", T0 - 5)]), "typed before the question")

    def test_a_single_word_counts_alone_and_only_for_one_open_question(self):
        one, two = aq.questions([reply(['The bar: "wait" or "drop the bar"', 'The font: "wait" or "big font"'])])[0]
        self.assertTrue(aq.answer(one, [typed("wait")], [one]))
        self.assertIsNone(aq.answer(one, [typed("wait for the font")], [one]))
        self.assertIsNone(aq.answer(one, [typed("wait")], [one, two]))

    def test_the_end_of_a_pull_request_settles_only_the_question_about_that_end(self):
        """24 Dec 2026: a merged pull request had brought a check; whether to turn it on was still his to say."""
        after, merge = aq.questions([reply(['**#4100:** "turn it on" or "leave it off".', '**#4200:** "merge 4200" or "hold".'])])[0]
        self.assertEqual([aq.ended(q, {"4100": "MERGED", "4200": "CLOSED"}) for q in (after, merge)], ["", "#4200 closed"])
        self.assertEqual(aq.ended(merge, {"4200": "OPEN"}), "")
        self.assertEqual(aq.ended(merge, {}), "", "a state that cannot be read ends nothing")


class Chats(unittest.TestCase):
    def test_only_the_chats_of_this_project_that_he_typed_in_put_questions_to_him(self):
        import ask_audit
        said = [dict(typed("hello", sid="here"), origin_root="/p/shop"), dict(typed("hello", sid="config"), origin_root="/p/config")]
        replies = [reply(['"a b" or "c d"'], sid=s) for s in ("here", "config", "worker")]
        with patch.object(ask_audit, "read_chats", return_value=(said, replies)):
            got = aq.read(Path("/p/shop"), 3, T0)
        self.assertEqual((len(got[0]), [r["sid"] for r in got[1]]), (2, ["here"]), "his answer may come from either chat")


class Keeping(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        (self.root / ob.STORE).parent.mkdir(parents=True, exist_ok=True)
        (self.root / ob.STORE).write_text("")
        self.said, self.replies, self.states, self.list = [], [], {}, ""
        for p in (patch.object(aq, "read", lambda *_: (self.said, self.replies)), patch.object(ob, "pr_states", lambda *_a, **_k: self.states),
                  patch.object(aq, "newest_list", lambda: self.list)):
            p.start()
            self.addCleanup(p.stop)

    def rows(self):
        return {r["item"].partition(":")[0]: r["state"] for r in ob.store_state(self.root)[0].values() if r.get("source") == aq.SOURCE}

    def test_a_question_stays_until_he_answers_and_comes_back_when_it_is_put_again(self):
        self.replies = [reply(['"keep the bar" or "drop the bar"'])]
        name = "keep the bar / drop the bar"
        self.assertEqual(aq.keep(self.root, now=T0 + 10)[:2], (1, 0))
        self.assertEqual(aq.keep(self.root, now=T0 + 20)[:2], (0, 0), "written down once")
        self.replies = []
        aq.keep(self.root, now=T0 + 9 * DAY)
        self.assertEqual(self.rows(), {name: "open"}, "nine silent days change nothing")
        self.said = [typed("drop the bar", T0 + 9 * DAY + 5)]
        self.assertEqual(aq.keep(self.root, now=T0 + 9 * DAY + 10)[:2], (0, 1))
        self.assertEqual(self.rows(), {name: "closed"})
        self.replies = [reply(['"keep the bar" or "drop the bar"'], T0 + 10 * DAY)]
        aq.keep(self.root, now=T0 + 10 * DAY + 5)
        self.assertEqual(self.rows(), {name: "open"})

    def test_the_daily_lines_name_what_is_missing_from_the_newest_list(self):
        self.replies = [reply(['**#4100:** "turn it on" or "leave it off".', '"keep the bar" or "drop the bar"', '"big font" or "small font", and "red" or "dark blue"'])]
        self.list = "| **keep the bar** / **drop the bar** | the bar |"
        self.states = {"4100": "MERGED"}
        lines = aq.daily(self.root, T0 + 60)
        self.assertEqual(len(lines), 3, lines)
        self.assertIn("turn it on / leave it off", lines[0])
        self.assertTrue(all("put it alone" in l for l in lines[1:]))
        ident = lines[0].split(" ")[1]
        ob.store_add(self.root, dict(t="close", id=ident, ts=T0 + 70, evidence="withdrawn: the check is gone"))
        self.replies = []
        self.assertEqual(aq.daily(self.root, T0 + 2 * DAY), [])

    def shown(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            aq.main(["show", "--root", str(self.root)])
        return out.getvalue()

    def test_a_question_closed_with_a_reason_is_on_no_list_until_it_is_put_again(self):
        ask = '"keep the bar" or "drop the bar"'
        self.replies = [reply([ask])]
        aq.keep(self.root, now=T0 + 10)
        self.assertIn("keep the bar", self.shown())
        ident = next(i for i, r in ob.store_state(self.root)[0].items() if r.get("source") == aq.SOURCE)
        ob.store_add(self.root, dict(t="close", id=ident, ts=T0 + 20, evidence="withdrawn: the bar is gone"))
        self.assertNotIn("keep the bar", self.shown(), "24 Dec: two closed questions still stood in the list as open")
        self.replies = [reply([ask + ', and "red" or "dark blue"'])]
        self.assertEqual(aq.keep(self.root, now=T0 + 30)[2], ["red / dark blue"], "closed, so not asked for alone")
        self.replies = [reply([ask], T0 + DAY)]
        self.assertIn("keep the bar", self.shown(), "put to him again after it was closed")

    def test_the_first_read_leaves_the_judged_past_alone_and_a_missed_day_is_read_later(self):
        old, new = reply(['"keep the bar" or "drop the bar"'], T0), reply(['"big font" or "small font"'], T0 + 3 * DAY)
        self.replies = [old]
        self.assertEqual(aq.daily(self.root, T0 + 2 * DAY), [])
        self.replies = [old, new]
        self.assertEqual(len(aq.daily(self.root, T0 + 7 * DAY)), 1)
        with patch.object(aq, "read", side_effect=AssertionError("the chats are read once a day")):
            self.assertEqual(len(aq.daily(self.root, T0 + 7 * DAY + 3600)), 1)

    def test_a_read_that_fails_is_tried_again_and_costs_no_list(self):
        with patch.object(aq, "read", side_effect=OSError("busy")):
            self.assertEqual(aq.daily(self.root, T0), [])
        self.replies = [reply(['"big font" or "small font"'], T0)]
        self.assertEqual(len(aq.daily(self.root, T0 + 60)), 1)

    def test_no_worker_is_started_on_a_question(self):
        import work_queue
        self.replies = [reply(['**#4100:** "turn it on" or "leave it off".'])]
        aq.keep(self.root, now=T0 + 10)
        items, _ = ob.collect(self.root, "", "")
        self.assertEqual([i["source"] for i in items], [aq.SOURCE])
        self.assertEqual(work_queue.open_work(str(self.root), prs=[], obligation_rows=items), [])


if __name__ == "__main__":
    unittest.main()
