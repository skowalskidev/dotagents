#!/usr/bin/env python3
"""The overview is worked out from raw facts alone: every open pull request once, one line each, and only what is safe to paste."""
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ov = load("overview")
NOW = dt.datetime(2026, 12, 30, 15, 0, tzinfo=dt.timezone.utc)


def at(minutes):
    return (NOW + dt.timedelta(minutes=minutes)).isoformat()


def pr(number, head="h1", state="green", red=(), **data):
    return {"number": number, "head": head, "seen_at": at(-3), "data": {
        **dict(url=f"https://github.com/o/r/pull/{number}", title=f"[AB-{number}] Title {number}", draft=True, conflict=False, landing=None, effect=None,
               before_after=[{"what": "w", "before": "b", "after": "a", "why": "The reason"}], pictures=[], reviewCurrent=[], checks={"state": "red" if red else state, "red": list(red)}), **data}}


def pick(number, kind="merge", head="h1", minutes=-60, **data):
    return {"pr": number, "at": at(minutes), "by": "lead", "machine": "mac", "data": dict(dict(pick=kind, member=f"Gets {number}", why="it helps", head=head), **data)}


def said(ident, minutes, words="is it safe", prs=(), reply_to=None):
    return {"id": ident, "at": at(minutes), "prs": list(prs), "session": "s", "reply_to": reply_to, "words": words}


def answer(prs, **facts):
    return {"project": "o/r", "at": at(0), "prs": prs, **{k: facts.get(k) for k in ("said", "replied", "asked", "about", "picks", "work")}}


class Groups(unittest.TestCase):
    def one(self, row, **facts):
        got = [(key, i) for key, some in ov.groups(answer([row], **facts), NOW).items() for i in some]
        self.assertEqual(len(got), 1, "in exactly one group")
        return got[0]

    def test_a_merge_pick_holds_only_while_nothing_changed(self):
        self.assertEqual(self.one(pr(1), picks=[pick(1)])[0], "merge")
        for row, why in ((pr(1, head="h2"), "our second look"), (pr(1, red=["unit", "e2e"]), "a fix for the check unit and 1 more")):
            key, one = self.one(row, picks=[pick(1)])
            self.assertEqual(key, "wait")
            self.assertIn(why, one["holds"])

    def test_a_conflict_before_his_word_stays_to_merge_and_says_it_joins_on_it(self):
        key, one = self.one(pr(1, conflict=True), picks=[pick(1)])
        self.assertEqual((key, one["holds"]), ("merge", ""))
        self.assertIn("It takes in main on your word.", ov.line(one, NOW))
        self.assertIn("```\nmerge 1\n```", ov.reply([answer([pr(1, conflict=True)], picks=[pick(1)])], NOW))

    def test_his_newer_words_without_an_answer_take_it_out_of_the_line_to_paste(self):
        key, one = self.one(pr(1), picks=[pick(1)], said=[said("a", -5, prs=[1])])
        self.assertEqual((key, "what you wrote at" in one["holds"]), ("wait", True))
        self.assertEqual(self.one(pr(1), picks=[pick(1)], said=[said("a", -5, prs=[1])], replied=[{"to": "a", "at": at(-4), "words": "yes"}])[0], "merge")
        self.assertEqual(self.one(pr(1), picks=[pick(1)], said=[said("a", -90, prs=[1])])[0], "merge", "words the lead already knew")

    def test_a_merge_he_ordered_says_so_and_is_not_asked_again(self):
        link = "https://github.com/o/r/pull/"
        order = [said("a", -90, "please look at 1", prs=[1]), said("b", -5, f"merge {link}2, {link}1", prs=[1, 2])]
        for picks, row, words in (([pick(1)], pr(1), ""), ([pick(1, "wait", holds="the pictures")], pr(1), ". Left: the pictures"), ([], pr(1, red=["unit"]), ". Left: a fix for the check unit"),
                                  ([pick(1, "his", ask="q", options=[{"reply": "a", "effect": "b"}])], pr(1, head="h2"), "")):
            key, one = self.one(row, picks=picks, said=order)
            self.assertEqual((key, ov.line(one, NOW).rpartition("**Waits for** ")[2]), ("wait", f"us, you said merge at {ov.clock(NOW - dt.timedelta(minutes=5), NOW)}{words}."))
        text = ov.reply([answer([pr(1), pr(3, conflict=True)], picks=[pick(1), pick(3, "wait", holds="x", until=at(5))], said=order)], NOW)
        self.assertIn("**You answered, nothing needed:** [#1]", text)
        self.assertNotIn("```", text)
        self.assertLess(text.index("[#1]"), text.index("[#3]"))
        self.assertNotIn("you said merge", ov.line(self.one(pr(1), picks=[pick(1)], said=[*order, said("c", -2, f"don't merge {link}1", prs=[1])])[1], NOW), "he took it back")
        self.assertNotIn("you said merge", ov.line(self.one(pr(1), picks=[pick(1)], said=[said("a", -5, f"should we merge {link}1?", prs=[1])])[1], NOW), "a question is no order")

    def test_a_pasted_message_orders_no_merge_and_answers_no_question_and_can_still_hold(self):
        import obligations
        order, paste = "please merge https://github.com/o/r/pull/1", obligations.DICTATED
        for words, ordered in ((order, True), (paste + order, False)):
            self.assertEqual("you said merge" in ov.line(self.one(pr(1), picks=[pick(1)], said=[said("a", -5, words, prs=[1])])[1], NOW), ordered, words)
        held = [said("a", -9, order, prs=[1]), said("b", -5, paste + "don't merge https://github.com/o/r/pull/1", prs=[1])]
        self.assertNotIn("you said merge", ov.line(self.one(pr(1), picks=[pick(1)], said=held)[1], NOW))
        question = [{"id": "q", "at": at(-10), "prs": [1], "reply": None, "words": "which?", "data": {}}]
        for words in ("the first", paste + "the first"):  # no reply words of ours: we owe an answer, then the question stands again
            facts = dict(picks=[pick(1, "wait", holds="x")], asked=question, said=[said("a", -5, words, prs=[1])])
            key, one = self.one(pr(1), **facts)
            self.assertEqual((key, "our answer to what you wrote" in one["holds"]), ("wait", True), words)
            self.assertEqual(self.one(pr(1), **facts, replied=[{"to": "a", "at": at(-4), "words": "ok"}])[0], "his")

    def test_our_line_for_all_picks_sent_back_answers_every_question_in_it_and_nothing_else_does(self):
        import obligations
        two = {n: [{"reply": f"close {n}", "effect": ""}, {"reply": f"merge {n}", "effect": ""}] for n in (1200, 1300)}
        picks = [pick(1100), *(pick(n, "his", ask="which?", ours=f"close {n}", options=some) for n, some in two.items()), pick(1400, "his", ask="which?", ours="1400 b", options=[
            {"reply": "1400 b", "effect": ""}, {"reply": "1400 again", "effect": ""}])]
        prs, names = [pr(n) for n in (1100, 1200, 1300, 1400)], [1100, 1200, 1300, 1400]
        text = ov.reply([answer(prs, picks=picks)], NOW)
        paste = text.split("```\n")[1].strip()
        self.assertEqual(paste, "merge 1100; close 1200, 1300; 1400 b")
        import typed_messages
        self.assertEqual(typed_messages.strip_echoes(paste, [text]), paste, "our own line counts as his when he says it")
        state = lambda words: {i["number"]: (key, i["ordered"]) for key, some in ov.groups(answer(prs, picks=picks, said=[said("a", -5, words, prs=names)]), NOW).items() for i in some}  # noqa: E731
        for words in (paste, obligations.DICTATED + paste, "merge 1100. close 1200 1300. 1400 b"):
            self.assertEqual(state(words), {n: ("wait", True) for n in names}, words)
        for words in ("don't close 1200, and why 1300 or 1400?", obligations.DICTATED + "They wrote to me: we would like to close 1200 and 1300 soon, and merge 1100 after that", "1200: close 1200 or merge 1200?"):
            self.assertEqual({n for n, (_, ordered) in state(words).items() if ordered}, set(), words)

    def test_a_question_of_the_chat_beats_an_older_pick(self):
        asked = [{"id": "q", "at": at(-30), "prs": [1], "reply": "r", "words": "Warn them?", "data": {"options": [{"reply": "close 1", "effect": ""}, {"reply": "merge 1", "effect": ""}], "pick": "close 1", "why": "one member"}}]
        for kind, more in (("merge", {}), ("wait", {"holds": "last tests"})):
            key, one = self.one(pr(1, head="h2"), picks=[pick(1, kind, **more)], asked=asked)
            self.assertEqual((key, one["ours"], one["why"]), ("his", "close 1", "one member."))
            self.assertTrue(ov.line(one, NOW).endswith("**Warn them?** Gets 1.\n  Our pick: `close 1`. Or `merge 1`.\n  Why: one member."), ov.line(one, NOW))
        both = [{**asked[0], "prs": [n], "id": str(n)} for n in (1, 2)]
        self.assertEqual(self.one(pr(1), picks=[pick(1)], asked=both, said=[said("a", -5, "fix the list first", reply_to="r")])[0], "his", "his next words are about no one of the two")

    def test_a_question_about_a_look_stands_there_only_with_its_picture(self):
        with tempfile.TemporaryDirectory() as home:
            sheet, empty = Path(home) / "sheet.png", Path(home) / "empty.png"
            sheet.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 9)
            empty.write_bytes(b"")
            ways = ["1 b = we build it", "1 again = another design"]
            ask = lambda **more: ov.pick_data("his", "Gets 1", "it helps", "h1", ask="Is design B right?", options=ways, ours="1 b", **more)  # noqa: E731
            for look, why in (((), "needs --look"), ((str(empty),), "no picture opens there"), ((home + "/gone.png",), "no picture opens there"), (("sheet.png",), "no picture opens there"),
                              (("https://github.com/user-attachments/assets/9",), "no picture opens there")):
                with self.assertRaisesRegex(ValueError, why):
                    ask(look=look)
            self.assertEqual(ask(look=["https://x/1"], pictures=["https://x/1"])["look"][0]["url"], "https://x/1", "it stands in the text of the pull request")
            data = ask(look=[str(sheet)])
            row = lambda **more: {**pick(1, "his"), "data": {**data, **more}}  # noqa: E731
            key, one = self.one(pr(1), picks=[row()])
            self.assertEqual(key, "his")
            self.assertIn(f"See it: [today and every option]({sheet}).", ov.line(one, NOW))
            self.assertIn(f"<img src='{sheet}'", ov.page([answer([pr(1)], picks=[row()])], NOW))
            for gone in (row(look=[{"name": "x", "url": str(empty)}]), row(look=[])):
                key, one = self.one(pr(1), picks=[gone])
                self.assertEqual((key, one["holds"]), ("wait", ov.NO_PICTURE))

    def test_what_changes_a_screen_shows_its_pictures_and_without_any_it_is_no_question(self):
        half = {"found": 1, "commits": {"a": 0}}
        screens = {"files": ["web/a.tsx"], "count": 1, "newest": None, "pictures": half, "video": half}
        shots = [{"url": f"https://github.com/user-attachments/assets/{n}", "name": name} for n, name in enumerate(("Dark", "The same at 320 by 568, before and after", "The whole, before and after"))]
        his = pick(1, "his", ask="Shall it go in behind #2?", ours="1 yes", options=[{"reply": "1 yes", "effect": ""}, {"reply": "close 1", "effect": ""}])
        key, one = self.one(pr(1, screens=screens, pictures=shots), picks=[his])
        self.assertEqual((key, ov.line(one, NOW).split("See it: ")[1]), ("his", "[The whole, before and after](https://github.com/user-attachments/assets/2), [The same at 320 by 568, before and after](https://github.com/user-attachments/assets/1)."))
        self.assertEqual([self.one(pr(1, **more), picks=[his])[0] for more in ({"screens": screens}, {})], ["wait", "his"])
        self.assertEqual(self.one(pr(1, screens=screens), picks=[pick(1, "close")])[0], "close", "nothing goes in, so nothing is missing")
        old = {**screens, "newest": {"file": "web/a.tsx", "at": at(-60), "behind": 0}, "pictures": {"found": 1, "commits": {"b": 3}}}
        self.assertEqual([self.one(pr(1, screens=old, pictures=shots), picks=[p])[1]["holds"] for p in (his, pick(1, "close"))], ["pictures of the newest version", ""])

    def test_a_merge_can_be_asked_while_the_last_tests_run(self):
        for row in (pr(1, head="h2"), pr(1, state="running"), pr(1, red=["unit"])):
            key, one = self.one(row, picks=[pick(1, holds="the last tests", until=at(20))])
            self.assertEqual(key, "merge")
            self.assertIn(f"Before it goes in: the last tests, ~{ov.clock(NOW + dt.timedelta(minutes=20), NOW)}, a guess.", ov.line(one, NOW))
        key, one = self.one(pr(1), picks=[pick(1, holds="his change of 22:04, then new pictures", until=at(20))])
        self.assertEqual((key, bool(one["until"])), ("wait", True), "he would answer about another version")

    def test_old_pictures_or_video_keep_it_out_of_merge_unless_he_ordered_it(self):
        half = lambda found=0, **commits: {"found": found, "commits": commits}  # noqa: E731
        newest = {"commit": "c", "behind": 3, "at": at(-30), "file": "web/a.tsx"}
        old = f"(a page changed after, {ov.clock(NOW - dt.timedelta(minutes=30), NOW)})"
        for pictures, video, last, left, words in (
                (half(2, a=0), half(1, a=0), None, "", "Pictures and video of the newest version."),
                (half(2, a=3), half(1, a=3), newest, "", "Pictures and video of the newest version."),
                (half(2, a=3), half(), newest, "video", "Pictures of the newest version, no video."),
                (half(2, a=5), half(1, b=4), newest, "pictures and video", f"Old pictures and video {old}."),
                ({**half(2, a=0), "moved": 2}, {**half(1, a=0), "moved": 1}, None, "", "Pictures and video older than today's app (2 screens changed on main)."),
                ({**half(2, a=0), "moved": 0}, {**half(1, a=3), "moved": 1}, newest, "", "Pictures of the newest version, video older than today's app (1 screen changed on main)."),
                ({**half(2, a=5), "moved": 2}, {**half(1, a=0), "moved": None}, newest, "pictures", f"Video of the newest version, old pictures {old}."),
                (half(2, a=5), half(), None, "video", "Pictures of the newest version, no video."),
                (half(2, a=9, b=4), half(1, b=0), newest, "pictures", f"Video of the newest version, old pictures {old}."),
                (half(2), half(), None, "pictures and video", "Pictures that name no version, no video."), (half(), half(), None, "pictures and video", "No pictures or video.")):
            row = pr(1, screens={"files": ["web/a.tsx"], "count": 1, "newest": last, "pictures": pictures, "video": video})
            got, one = self.one(row, picks=[pick(1)])
            self.assertEqual((got, one["shown"], one["holds"]), ("wait" if left else "merge", words, left and f"{left} of the newest version"))
            self.assertEqual(f" {words}" in ov.line(one, NOW), words != "Pictures and video of the newest version.", "beside a question only what is wrong")
            ordered = self.one(row, picks=[pick(1)], said=[said("b", -5, "merge https://github.com/o/r/pull/1", prs=[1])])[1]
            self.assertTrue(ordered["ordered"])
            self.assertNotRegex(ordered["holds"], "pictures|video", "his order stands")
        self.assertEqual(self.one(pr(1, screens={"unread": True}), picks=[pick(1)])[1]["shown"], "Its pictures could not be read this time.")
        self.assertEqual(self.one(pr(1, screens=None), picks=[pick(1)])[1]["shown"], "", "no screen, no word about it")

    def test_an_open_question_is_his_choice_until_he_answers(self):
        asked = [{"id": "q", "at": at(-30), "prs": [1], "reply": "r", "words": "A or B?", "data": {"options": [{"reply": "one a", "effect": "it stays"}], "pick": "one a"}}]
        key, one = self.one(pr(1), picks=[pick(1)], asked=asked)
        self.assertEqual(key, "his")
        self.assertIn("**A or B?** Gets 1.\n  Our pick: `one a` = it stays.", ov.line(one, NOW))
        key, one = self.one(pr(1), picks=[pick(1)], asked=asked, said=[said("a", -5, "one a", reply_to="r")], replied=[{"to": "a", "at": at(-4), "words": "ok"}])
        self.assertEqual((key, one["holds"]), ("wait", f"us, you said `one a` at {ov.clock(NOW - dt.timedelta(minutes=5), NOW)}"))
        waits = pick(1, "wait", minutes=-10, holds="x")
        self.assertEqual(self.one(pr(1), picks=[waits], asked=asked)[0], "wait", "its lead took it off")

    def test_a_newer_his_pick_replaces_the_whole_older_chat_choice(self):
        seen = lambda name: [{"name": name, "url": "https://x/" + name}]  # noqa: E731
        asked = [{"id": "q", "at": at(-30), "prs": [1], "reply": "r", "words": "Close the old field?", "data": {
            "options": [{"reply": "close 1", "effect": "Remove the field"}, {"reply": "keep 1", "effect": "Keep the field"}],
            "pick": "close 1", "why": "old reason", "look": seen("chat")}}]
        lead = pick(1, "his", minutes=-10, ask="Later?", options=[{"reply": "1 later", "effect": "Schedule it"}, {"reply": "close 1", "effect": "Drop it"}],
                    ours="1 later", why="new reason", look=seen("lead"))
        for ours in ("1 later", "close 1"):
            again = {**lead, "data": {**lead["data"], "ours": ours}}
            key, one = self.one(pr(1), picks=[again], asked=asked)
            self.assertEqual((key, one["ask"], one["ours"], one["options"], one["why"], one["look"]),
                             ("his", "Later?", ours, lead["data"]["options"], "new reason.", seen("lead")))
            text = ov.reply([answer([pr(1)], picks=[again], asked=asked)], NOW)
            for expected in ("**Later?**", "`1 later` = Schedule it", "`close 1` = Drop it", "Why: new reason.", "[lead](https://x/lead)", f"```\n{ours}\n```"):
                self.assertIn(expected, text)
            for stale in ("Close the old field?", "keep 1", "old reason", "https://x/chat"):
                self.assertNotIn(stale, text)
        key, newer_chat = self.one(pr(1), picks=[{**lead, "at": at(-40)}], asked=asked)
        self.assertEqual((key, newer_chat["ask"], newer_chat["options"], newer_chat["ours"], newer_chat["why"], newer_chat["look"]),
                         ("his", asked[0]["words"], asked[0]["data"]["options"], "close 1", "old reason.", seen("chat")))
        wrote = dict(said=[said("a", -20, "not that one, later", prs=[1])], replied=[{"to": "a", "at": at(-19), "words": "ok"}])
        self.assertEqual(self.one(pr(1), picks=[lead], asked=asked, **wrote)[1]["ask"], "Later?")

    def test_a_design_he_picks_in_his_own_order_takes_the_question_off(self):
        ways = [{"reply": r, "effect": ""} for r in ("1400 a", "1400 b", "1400 silent")]
        self.assertEqual({w: bool(self.one(pr(1400), picks=[pick(1400, "his", ask="which?", ours="1400 b", options=ways)], said=[said("a", -5, w, prs=[1400])])[1]["ordered"]) for w in (
            "1400 b", "B for #1400 please", "#1400: option a", "for 1400 I want B, and 77 a", "b", "silent for 1400", "give 1400 a better look", "1400: a or b?", "not silent for 1400", "1400 looks wrong")}, {
            "1400 b": True, "B for #1400 please": True, "#1400: option a": True, "for 1400 I want B, and 77 a": True, "b": True, "silent for 1400": True, "give 1400 a better look": False,
            "1400: a or b?": False, "not silent for 1400": False, "1400 looks wrong": False})

    def test_a_later_wait_pick_alone_does_not_acknowledge_a_pasted_answer(self):
        import obligations
        key, one = self.one(pr(1), picks=[pick(1, "wait", minutes=-2, holds="two repairs")], said=[said("a", -5, obligations.DICTATED + "merge if ready https://github.com/o/r/pull/1", prs=[1])])
        red = self.one(pr(1, red=["unit"]), picks=[pick(1, minutes=-2)], said=[said("a", -5, obligations.DICTATED + "merge if ready https://github.com/o/r/pull/1", prs=[1])])
        self.assertEqual((red[0], red[1]["ordered"], red[1]["holds"]), ("wait", False, "a fix for the check unit"))
        self.assertEqual((key, one["ordered"], one["holds"]), ("wait", False, "two repairs"))

    def test_without_a_pick_we_say_our_own_guess_and_its_reason(self):
        for row, words in ((pr(1), "a lead's look. Our guess: merge, because nothing conflicts and its checks are green"), (pr(1, state="none"), "no check is red"),
                           (pr(1, state="running"), "its checks, running now"), (pr(1, red=["unit"]), "a fix for the check unit"), (pr(1, conflict=True), "merge, it joins on your word")):
            key, one = self.one(row)
            self.assertEqual((key, one["member"], one["why"]), ("wait", "Title 1.", "The reason."))
            self.assertIn(words, ov.line(one, NOW))

    def test_one_github_merges_by_itself_waits_for_github_until_a_red_check_or_a_conflict_makes_it_ours(self):
        alone, ours, typed = "GitHub alone{}: it merges by itself when its checks are green.", "us, {}. Left: {}", f"you said merge at {ov.clock(NOW - dt.timedelta(minutes=5), NOW)}"
        queued, red, conflict = "GitHub alone{}: it is in the merge queue and goes in by itself.", "a fix for the check unit", "main to be joined: they conflict"
        for facts, github, left in ((dict(landing="armed"), alone, ""), (dict(landing="queued"), queued, ""), (dict(landing="queued", red=["unit"]), queued, ""),
                                    (dict(landing="armed", red=["unit"]), "", red), (dict(landing="armed", conflict=True), "", conflict), (dict(landing="queued", conflict=True), "", conflict)):
            for picks in ([pick(1)], [], [pick(1, "wait", holds="the pictures")]):
                for order in ([], [said("b", -5, "merge https://github.com/o/r/pull/1", prs=[1])]):
                    with self.subTest(facts=facts, picks=len(picks), ordered=bool(order)):
                        key, one = self.one(pr(1, head="h1", **facts), picks=picks, said=order)
                        words = github.format(f", {typed}" if order else "") if github else ours.format(typed if order else "GitHub can't merge it yet", left) + ("." if order else ", no time yet.")
                        self.assertEqual((key, ov.line(one, NOW).rpartition("**Waits for** ")[2]), ("wait", words))

    def test_a_wait_says_its_time_and_when_it_is_late(self):
        line = lambda **data: ov.line(self.one(pr(1), picks=[pick(1, "wait", holds="the pictures", **data)])[1], NOW)  # noqa: E731
        self.assertIn("**Waits for** the pictures, no time yet.", line())
        self.assertIn(f"the pictures, ~{ov.clock(NOW + dt.timedelta(minutes=30), NOW)}, a guess.", line(until=at(30)))
        self.assertIn("and is late.", line(until=at(-30)))
        self.assertIn("(Said before its newest commit.)", line(head="h0"))

    def test_buyers_money_comes_first_and_our_own_tools_last(self):
        prs = [pr(1), pr(2), pr(3), pr(4, effect=5), pr(5)]
        for kind in ("merge", "wait"):
            got = ov.groups(answer(prs, picks=[pick(1, kind, holds="x", rank="inside", until=at(5)), pick(2, kind, holds="x"), pick(3, kind, holds="x", rank="money", until=at(9)),
                                               pick(4, kind, holds="x", until=at(7)), pick(5, kind, holds="x", rank="member", until=at(6))]), NOW)[kind]
            self.assertEqual([i["number"] for i in got], [4, 3, 5, 2, 1] if kind == "wait" else [4, 3, 2, 5, 1])

    def test_words_reach_a_pull_request_by_number_by_a_tie_and_by_the_question(self):
        facts = answer([pr(1), pr(2)], said=[said("a", -9, prs=[1]), said("b", -8, "menu back"), said("c", -7, "B", reply_to="r")],
                       about=[{"said": "b", "prs": [2]}], asked=[{"id": "q", "at": at(-30), "prs": [2], "reply": "r", "words": "A or B?", "data": {}}])
        self.assertEqual([[s["id"] for s, _ in ov.his_words(facts, n)] for n in (1, 2)], [["a"], ["b", "c"]])


class ReviewedWaits(unittest.TestCase):
    """Synthetic display facts. None of these fixtures provides execution authority."""

    def fixture(self, **more):
        import obligations
        return answer([pr(17)], picks=[pick(17, "wait", minutes=-2, holds="last checks", answered_at=at(-10))],
                      said=[said("paste", -10, obligations.DICTATED + "Merge PR #17 if the checks and your review pass.", prs=[17])],
                      replied=[{"to": "paste", "at": at(-9), "words": "I read the condition and will recheck it."}], **more)

    def test_explicit_review_shows_source_time_without_order_question_or_combined_word(self):
        row = self.fixture()
        before = json.dumps(row, sort_keys=True)
        one = ov.item(row, row["prs"][0], NOW)
        text = ov.reply([row], NOW)
        self.assertTrue(one["display_answered"])
        self.assertFalse(one["ordered"])
        self.assertIsNone(ov.ordered(ov.his_words(row, 17), 17))
        self.assertIn(f"**You answered, nothing needed:** [#17](https://github.com/o/r/pull/17) (source {ov.clock(ov.when(at(-10)), NOW)})", text)
        self.assertEqual(one["answered_at"], at(-10), "the full source timestamp remains evidence")
        self.assertIn("last checks", ov.line(one, NOW))
        self.assertNotIn("Merge it?", text)
        self.assertNotIn("For all our picks at once", text)
        self.assertNotIn("```", text)
        self.assertEqual(json.dumps(row, sort_keys=True), before, "the source facts never change")

    def test_acknowledgement_requires_real_prior_paste_for_this_pr_and_linked_reply(self):
        import copy
        good = self.fixture()
        self.assertEqual(ov.acknowledged(good, 17, at(-10), ov.when(at(-2)))["id"], "paste")
        for mutate in (lambda r: r.update(said=[]), lambda r: r.update(replied=[]),
                       lambda r: r["said"][0].update(prs=[18]),
                       lambda r: r["said"][0].update(words="The lead says you answered"),
                       lambda r: r["replied"][0].update(to="other"),
                       lambda r: r["replied"][0].update(at=at(-1)),
                       lambda r: r["said"].append({**r["said"][0], "id": "ambiguous", "words": r["said"][0]["words"] + " another input"})):
            row = copy.deepcopy(good)
            mutate(row)
            with self.assertRaises(ValueError):
                ov.acknowledged(row, 17, at(-10), ov.when(at(-2)))
            self.assertFalse(ov.item(row, row["prs"][0], NOW).get("display_answered"))
        for stamp in (at(-11), "14:50", "2026-12-30T14:50:00", "2026-12-30", "invalid"):
            with self.assertRaises(ValueError):
                ov.acknowledged(good, 17, stamp, ov.when(at(-2)))

    def test_newer_doubt_hold_or_choice_resets_only_display_acknowledgement(self):
        import copy
        for words in ("Is #17 still right?", "Hold #17", "Choose the other option for #17"):
            row = self.fixture()
            row["said"].append(said("new", -1, words, prs=[17]))
            self.assertFalse(ov.item(row, row["prs"][0], NOW).get("display_answered"))
        for time in (-5, -1):
            row = self.fixture()
            row["asked"] = [{"id": "choice", "at": at(time), "prs": [17], "reply": "r", "words": "Keep or close?",
                             "data": {"options": [{"reply": "keep 17", "effect": "keep"}], "pick": "keep 17"}}]
            self.assertFalse(ov.item(row, row["prs"][0], NOW).get("display_answered"))
        row = copy.deepcopy(self.fixture())
        row["picks"] = [pick(17, "his", minutes=-1, ask="Keep or close?", ours="keep 17", options=[{"reply": "keep 17", "effect": "keep"}])]
        self.assertFalse(ov.item(row, row["prs"][0], NOW).get("display_answered"))

    def test_lead_flag_is_wait_only_and_retains_normal_holds(self):
        body = ov.pick_data("wait", "Gets 17", "it helps", "h1", holds="last checks", answered_at=at(-10))
        self.assertEqual((body["answered_at"], body["holds"]), (at(-10), "last checks"))
        for kind in ("merge", "close", "his"):
            with self.assertRaises(ValueError):
                ov.pick_data(kind, "Gets 17", "it helps", "h1", holds="last checks", answered_at=at(-10))
        with self.assertRaises(ValueError):
            ov.pick_data("wait", "Gets 17", "it helps", "h1", answered_at=at(-10))

    def test_cli_validates_the_source_before_writing_even_with_an_explicit_head(self):
        row = self.fixture()
        argv = ["pick", "17", "wait", "--member", "Gets 17", "--why", "it helps", "--holds", "last checks", "--head", "h1", "--answered-at", at(-10)]
        with mock.patch.object(ov.db, "profile_here", return_value="own"), mock.patch.object(ov.db, "login_for", return_value="example"), \
             mock.patch("record_sync.project", return_value="o/r"), mock.patch.object(ov.db, "query", return_value=row) as query, \
             mock.patch.object(ov, "newest_head") as newest, mock.patch.object(ov, "add", return_value=(0, {"ok": True})) as add, mock.patch("sys.stdout"):
            self.assertEqual(ov.main(argv), 0)
            self.assertEqual(query.call_count, 1)
            self.assertIn("config.overview('o/r')", query.call_args.args[2])
            self.assertEqual(add.call_args.args[3]["answered_at"], at(-10))
            newest.assert_not_called()
            add.reset_mock()
            row["said"] = []
            self.assertEqual(ov.main(argv), ov.db.WRONG)
            add.assert_not_called()
            row["said"] = self.fixture()["said"]
            row["picks"] = []
            self.assertEqual(ov.main(argv), ov.db.WRONG)
            add.assert_not_called()

    def test_verified_merged_only_dependency_falls_away_to_the_same_lead(self):
        for phrase in ("#42", "#42 goes in first", "#42 goes first", "#42, which goes first"):
            row = answer([pr(17)], picks=[pick(17, "wait", holds=phrase, until=at(-30))])
            row["picks"][0]["by"] = "private-session"
            row["merged_numbers"] = [42]
            one = ov.item(row, row["prs"][0], NOW)
            self.assertEqual((one["group"], one["ordered"], one["until"], one["late"]), ("wait", False, None, False))
            self.assertEqual(one["holds"], "our lead to recheck after #42 merged")
            text = ov.reply([row], NOW)
            self.assertIn("lead to recheck", text)
            self.assertNotIn("For all our picks", text)
            self.assertNotIn("no time yet", text)
            self.assertNotIn(row["picks"][0]["by"] + " to recheck", text)

    def test_unknown_closed_missing_or_other_project_never_clears_dependency(self):
        for extra in ({}, {"merged_numbers": []}, {"merged_numbers": [43]}, {"closed_numbers": [42]}):
            row = {**answer([pr(17)], picks=[pick(17, "wait", holds="#42 goes in first")]), **extra}
            self.assertEqual(ov.item(row, row["prs"][0], NOW)["holds"], "#42 goes in first")
        own = answer([pr(17)], picks=[pick(17, "wait", holds="#42")])
        other = {"project": "other/repo", "prs": [], "merged_numbers": [42]}
        self.assertIn("#42", ov.reply([own, other], NOW))
        self.assertEqual(ov.item(own, own["prs"][0], NOW)["holds"], "#42")

    def test_independent_holds_and_checks_survive_a_merged_dependency(self):
        for phrase in ("#42 and last checks", "#42 goes in first; keep the hold", "https://github.com/other/repo/pull/42", "#42, which goes first, then review"):
            row = {**answer([pr(17)], picks=[pick(17, "wait", holds=phrase)]), "merged_numbers": [42]}
            self.assertEqual(ov.item(row, row["prs"][0], NOW)["holds"], phrase)
        row = {**answer([pr(17, red=["unit"])], picks=[pick(17, "wait", holds="#42")]), "merged_numbers": [42]}
        self.assertIn("a fix for the check unit", ov.item(row, row["prs"][0], NOW)["holds"])
        row["said"] = [said("order", -5, "merge 17", prs=[17]), said("hold", -1, "don't merge 17", prs=[17])]
        one = ov.item(row, row["prs"][0], NOW)
        self.assertFalse(one["ordered"])
        self.assertEqual(one["group"], "wait")

    def test_existing_query_adds_only_project_scoped_verified_merged_numbers(self):
        self.assertIn("m.project = p.project and m.state = 'MERGED'", ov.READ)
        self.assertIn("'merged_numbers'", ov.READ)
        self.assertNotIn("state = 'CLOSED'", ov.READ)


class Reply(unittest.TestCase):
    def test_every_open_one_stands_once_and_the_paste_line_names_the_merges_alone(self):
        prs = [pr(n) for n in (1, 2, 3, 4, 5)]
        facts = answer(prs, picks=[pick(1, minutes=-60), pick(2, minutes=-59), pick(3, "wait", holds="x"), pick(4, "close"), pick(5, head="h0")])
        text = ov.reply([facts], NOW, "/a/page.html")
        self.assertEqual(sorted(re.findall(r"^- \[#(\d)\]", text, re.M)), list("12345"))
        self.assertIn("```\nmerge 1, 2; close 4\n```", text)
        self.assertIn("**3 pull requests for you to answer.** 0 you answered already, 2 wait for us.", text)
        self.assertLess(text.index("[#4]"), text.index("[#3]"), "what he can answer stands first")
        self.assertNotIn("|", text, "a phone shows no table")
        self.assertNotIn("not read yet", text)
        self.assertNotIn("AB-", text, "no ticket beside the link")

    def test_nothing_to_merge_and_a_database_that_is_away_are_said(self):
        text = ov.reply([answer([pr(1, conflict=True)])], NOW, away="no answer in 2.5 s")
        self.assertIn("**No pull requests for you to answer.** 0 you answered already, 1 wait for us.", text)
        self.assertNotIn("```", text)
        self.assertIn("The database did not answer in time, so this is how it stood at", text)

    def test_the_page_holds_everything_whole_and_shows_no_markup_of_others(self):
        long = "<script>x</script> " + "word " * 400
        facts = answer([pr(1, pictures=[{"url": "https://github.com/user-attachments/assets/1", "name": "After"}])], picks=[pick(1)],
                       said=[said("a", -90, "line one\nline two", [1])], replied=[{"to": "a", "at": at(-80), "words": long}])
        page = ov.page([facts], NOW)
        self.assertNotIn("<script", page)
        self.assertEqual(page.count("word "), 400 + ov.plain(long)[:300].count("word "))
        for part in ("line one\nline two", ">After</a>", "<td data-k=Why>The reason</td>", "<details"):
            self.assertIn(part, page)


class Texts(unittest.TestCase):
    def test_the_table_and_the_pictures_of_a_text(self):
        got = ov.of_body("## TLDR\r\n\r\n| Change (first) | Before | After | Why |\r\n| --- | --- | --- | --- |\r\n| **1. A** `x` | a \\| b | [c](https://e.org) | d |\r\n\r\n"
                         "| Other | Before | After |\n|---|---|---|\n| no | no | no |\n![After, dark](https://github.com/user-attachments/assets/1)\n"
                         '<img width=1 src="https://github.com/o/r/blob/x/a.png?raw=true">\n![badge](https://ci.example/badge.svg)')
        self.assertEqual(got["before_after"], [{"what": "1. A x", "before": "a | b", "after": "c", "why": "d"}])
        self.assertEqual([p["name"] for p in got["pictures"]], ["After, dark", ""])
        self.assertEqual(ov.of_body(None), {"before_after": [], "pictures": []})

    def test_a_text_says_what_it_shows_and_the_commits_beside_it(self):
        film = "https://github.com/user-attachments/assets/aaaaaaaa-1111-2222-3333-444444444444"
        got = ov.shots_of(f"at 1234567\n## Verification runs (head abcdef1234)\r\n\r\n{film}\r\n## Screenshots\nBEFORE is main `1111111`, AFTER is `2222222`.\n"
                          f'<img src="{film}"> ![badge](https://ci.example/badge.png)\n## Notes\n3333333')
        self.assertEqual(got, {"pictures": {"found": 1, "names": [["2222222"], ["abcdef1234"]]}, "video": {"found": 1, "names": [["abcdef1234"], ["2222222"]]}})
        self.assertEqual(ov.shots_of(None)["pictures"], {"found": 0, "names": [[], []]})

    def test_a_pick_says_all_it_needs_and_fits_on_a_phone(self):
        for bad in (dict(pick="wait"), dict(pick="his", ask="A or B?"), dict(pick="merge", member="x" * 201), dict(pick="his", ask="q", options=["no effect"]),
                    dict(pick="his", ask="q", options=["a = b"], ours="c")):
            with self.assertRaises(ValueError):
                ov.pick_data(**{**dict(member="m", why="w", head="h"), **bad})
        for bad, why in ((dict(why="Simon liked it"), "write 'you'"), (dict(member="Good. He gets one"), "write 'you'"), (dict(holds="new pictures"), "pick wait"), (dict(look=["/a.png", "/b.png"]), "opens|name")):
            with self.assertRaisesRegex(ValueError, "(?i)" + why):
                ov.pick_data(**{**dict(pick="merge", member="m", why="w", head="h"), **bad})
        self.assertEqual(ov.pick_data("his", "m", "w", "h", ask="q", options=["a = b = c"], ours="a")["options"], [{"reply": "a", "effect": "b = c"}])

    def test_a_time_without_a_day_is_the_next_one(self):
        now = dt.datetime(2026, 12, 30, 23, 30, tzinfo=ov.ZONE)
        self.assertEqual(ov.when(ov.until("00:15", now)).astimezone(ov.ZONE).day, 31)
        self.assertEqual(ov.when(ov.until("23:10", now)).astimezone(ov.ZONE).day, 30, "it just passed: late, not tomorrow")
        self.assertEqual(ov.until("2026-12-31 14:00"), "2026-12-31T07:00:00+00:00", "his zone, on a server too")


class Screens(unittest.TestCase):
    OWN = [f"{n}" * 40 for n in "abcde"]  # oldest first

    def read(self, shots, history=None, files=("web/a.tsx", "web/a.test.tsx", "server/a.ts"), project=None):
        asked = []

        def graphql(query, timeout):
            asked.append(query)
            if "history" in query:
                return {"data": {"repository": {"p1": history}}}
            path, more = (files[-1:], False) if '"next"' in query else (files[:-1], True)
            return {"data": {"repository": {"p1": {"files": {"nodes": [{"path": p} for p in path], "pageInfo": {"hasNextPage": more, "endCursor": "next"}},
                                                   "commits": {"nodes": [{"commit": {"oid": o}} for o in self.OWN]}}}}}
        with mock.patch("monitoring_only.project_manifest", return_value=(project, "")):
            return ov.screens_of(mock.Mock(graphql=graphql), "o/r", [{"number": 1, "shots": {k: {"found": 1, "names": n} for k, n in shots.items()}}]), asked

    def test_the_newest_change_of_a_screen_is_ours_and_no_merge(self):
        change = lambda oid, parents=1: {"oid": oid, "committedDate": at(0), "parents": {"totalCount": parents}}  # noqa: E731
        got, asked = self.read({"pictures": [["bbbbbbb", "9999999"], ["eeeeeee"]], "video": [["9999999"], ["ccccccc"]]},
                               {"f0": {"nodes": [change("f" * 40), change(self.OWN[4], 2), change(self.OWN[2]), change(self.OWN[0])]}})
        self.assertEqual(got[1], {"files": ["web/a.tsx"], "count": 1, "newest": {"commit": self.OWN[2], "behind": 2, "at": at(0), "file": "web/a.tsx"},
                                  "pictures": {"found": 1, "commits": {"bbbbbbb": 3}}, "video": {"found": 1, "commits": {"ccccccc": 2}}})
        self.assertEqual(len(asked), 3, "two pages of files, one question for the changes")

    def test_screens_that_main_changed_since_the_picture_are_counted(self):
        with tempfile.TemporaryDirectory() as home:
            git = lambda *args: subprocess.run(["git", "-C", home, "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args], capture_output=True, text=True, check=True).stdout.strip()  # noqa: E731
            def change(*names):
                for name in names:
                    Path(home, name).write_text(str(os.urandom(4)))
                git("add", ".")
                git("commit", "-qm", "x")
                return git("rev-parse", "HEAD")
            git("init", "-qb", "main")
            change("a.tsx", "b.tsx")
            git("checkout", "-qb", "ours")
            shown = change("a.tsx")
            git("checkout", "-q", "main")
            git("update-ref", "refs/remotes/origin/HEAD", change("c.tsx"))
            self.assertEqual(ov.moved_on_main(home, shown[:9], ["a.tsx", "b.tsx"]), 0, "main changed another screen")
            git("update-ref", "refs/remotes/origin/HEAD", change("b.tsx", "é.tsx"))
            self.assertEqual(ov.moved_on_main(home, shown[:9], ["a.tsx", "b.tsx", "é.tsx"]), 2)
            git("checkout", "-q", "ours")
            git("merge", "-qm", "m", "main")
            self.assertEqual(ov.moved_on_main(home, shown, ["b.tsx"]), 1, "a merge of main makes no new picture")
            self.assertIsNone(ov.moved_on_main(home, "f" * 40, ["b.tsx"]), "a commit that is not here")

    def test_nothing_more_is_asked_for_the_head_or_without_a_screen(self):
        named = {"pictures": [["eeeeeee"], []], "video": [["eeeeeee"], []]}
        got, asked = self.read(named)
        self.assertEqual((got[1]["pictures"]["commits"], len(asked)), ({"eeeeeee": 0}, 2))
        self.assertEqual(self.read(named, files=("server/a.ts", "docs/a.html"))[0], {})
        self.assertEqual(self.read(named, project={"screens": "^server/"})[0][1]["files"], ["server/a.ts"], "the project's own rule")
        self.assertEqual(self.read({"pictures": [["aaaaaaa"], []], "video": [[], []]}, history=None)[0], {1: {"unread": True}}, "a failed read is said, and the rest goes out")


class Reading(unittest.TestCase):
    def test_the_last_answer_stands_in_when_the_database_is_away(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, CONFIG_DB_HOME=home, CONFIG_DB_STATE=home):
            facts = [answer([pr(1)])]
            with mock.patch.object(ov.db, "login_for", return_value="x"), mock.patch.object(ov.db, "query", return_value={"overview": facts, "facts": []}):
                first, why = ov.read("one")
                self.assertEqual((first[0]["prs"], why), (facts[0]["prs"], ""))
            with mock.patch.object(ov.db, "login_for", return_value="x"), mock.patch.object(ov.db, "query", side_effect=ov.db.Away("no answer in 2.5 s")) as asked:
                self.assertEqual(ov.read("one"), (first, "no answer in 2.5 s"))
                self.assertEqual(asked.call_args[0][3], ov.LIMIT_S)
                self.assertEqual(ov.read("two")[0], None)
            self.assertEqual(oct(ov.buffer("one").stat().st_mode)[-3:], "600")

    def test_a_work_folder_shows_its_own_side_alone(self):
        profiles = {"own": {"class": "personal"}, "acme": {"class": "work"}, "beta": {"class": "work"}}
        with mock.patch.object(ov.boundaries, "profiles", return_value=profiles), mock.patch.object(ov.db, "services", return_value=mock.Mock(sections=lambda: ["own", "acme"])):
            for here, wanted in (("acme", ["acme"]), ("own", ["own", "acme"])):
                with mock.patch.object(ov.db, "profile_here", return_value=here):
                    self.assertEqual(ov.profiles_for("."), wanted)

    def test_a_reading_names_no_other_side_and_the_list_that_lacks_one_asks_for_it(self):
        row = dict(number=7, url="https://github.com/o/r/pull/7", headRefOid="h", title="for acme", state="OPEN", mergeStateStatus="DIRTY", isDraft=False,
                   before_after=[{"what": "acme"}], pictures=[], shots=ov.shots_of("![a](https://github.com/user-attachments/assets/1)\n## Screenshots\n" + "a" * 40), statusCheckRollup=[{"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE", "startedAt": "2026-12-30T10:00:00Z"}])
        files = {"p7": {"files": {"nodes": [{"path": "acme/a.tsx"}], "pageInfo": {"hasNextPage": False, "endCursor": None}}, "commits": {"nodes": [{"commit": {"oid": "a" * 40}}]}}}
        lacks = {f"p{n}": {"number": n, "url": "u", "headRefOid": f"h{n}", "title": "by a bot", "state": state, "mergeStateStatus": "CLEAN", "isDraft": False, "body": ""} for n, state in ((6, "MERGED"), (8, "OPEN"))}
        files["p8"] = {"files": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}, "commits": {"nodes": []}}
        route = mock.Mock(graphql=lambda query, **__: {"data": {"repository": lacks if "mergeStateStatus" in query else files}})
        with mock.patch.object(ov.boundaries, "without_other", side_effect=lambda t, _: t.replace("acme", "[other work]")), \
             mock.patch("record_sync.private", return_value=False), mock.patch("record_sync.me", return_value="mac"), \
             mock.patch.object(ov.db, "profile_here", return_value="own"), mock.patch.object(ov.db, "login_for", return_value="x"), \
             mock.patch("guarded_rollback.github", return_value=route), mock.patch("monitoring_only.project_manifest", return_value=(None, "")), \
             mock.patch.object(ov.db, "query", side_effect=[{"changed": 1, "left": [6, 8]}, {"changed": 1, "left": []}]) as sent:
            self.assertEqual(ov.send_prs(".", {"ok": True, "repo": "O/r", "read_at": NOW.timestamp(), "prs": [row]}), {"open": 1, "changed": 1, "left": 1})
        first, second = (c[0][2] for c in sent.call_args_list)
        self.assertNotIn("acme", first)
        for part in ('"conflict": true', '"red": ["unit"]', '"files": ["[other work]/a.tsx"]', '"commits": {"' + "a" * 40 + '": 0}', "'o/r'", "true)"):
            self.assertIn(part, first)
        self.assertIn('"state": "MERGED"', second)
        self.assertIn('"title": "by a bot"', second, "a bot opened it, so the list by author never holds it")


class Taken(unittest.TestCase):
    def test_a_pull_request_the_list_lacks_comes_onto_it_with_its_first_pick(self):
        pull = {"number": 8, "url": "u", "headRefOid": "h8", "title": "by a bot", "state": "OPEN", "body": '<img src="https://github.com/user-attachments/assets/1" width="9" alt="Before &amp; after">'}
        route = mock.Mock(graphql=lambda query, **__: {"data": {"repository": {"p8": dict(pull)} if "mergeStateStatus" in query else {
            "p8": {"files": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}, "commits": {"nodes": []}}}}})
        with mock.patch.object(ov.db, "profile_here", return_value="own"), mock.patch.object(ov.db, "login_for", return_value="x"), mock.patch("record_sync.project", return_value="o/r"), \
             mock.patch("record_sync.me", return_value="mac"), mock.patch("record_sync.private", return_value=False), mock.patch("guarded_rollback.github", return_value=route), \
             mock.patch("monitoring_only.origin_slug", return_value="O/r"), mock.patch("monitoring_only.project_manifest", return_value=(None, "")), \
             mock.patch.object(ov.boundaries, "without_other", side_effect=lambda t, _: t), mock.patch.object(ov.db, "query", side_effect=[[], {"changed": 1, "left": []}]) as sent:
            self.assertEqual(ov.newest_head(".", 8), "h8")
        self.assertIn('"name": "Before & after"', sent.call_args[0][2])
        self.assertIn("'o/r'", sent.call_args[0][2])


class Asked(unittest.TestCase):
    TABLE = ("Three for you:\n\n| PR | Question | Your answers (**my pick**) | Why |\n|---|---|---|---|\n| [#311](https://github.com/o/r/pull/311) | Merge it: account first? | **`merge 311`** or `photo back` (her photo again) | Tests run. |\n"
             "| [#312](https://github.com/o/r/pull/312) | Close the old one? | **`close 312`** or `312 recap` | It is live. |\n\n**Already ordered:** #313.\n\nWarn them in #314? Say `merge 314` = they are told; `close 314` = as today. We'd pick `close 314`.\n\n"
             "Paste:\n```\nmerge 311. close 312\n```\n\nI ran `git log 315` and you typed `merge 316` at noon. Fine? `yes`\n\nShould both go? `merge 317` or `merge 318`")

    def test_a_reply_that_asks_about_a_pull_request_with_reply_words_is_a_question_on_the_status(self):
        import overview_live as live
        got = live.asks(self.TABLE)
        self.assertEqual({n: (q, d["pick"], d["options"], d.get("why")) for n, (q, d) in got.items()}, {
            311: ("Merge it: account first?", "merge 311", [{"reply": "merge 311", "effect": ""}, {"reply": "photo back", "effect": "her photo again"}], "Tests run."),
            312: ("Close the old one?", "close 312", [{"reply": "close 312", "effect": ""}, {"reply": "312 recap", "effect": ""}], "It is live."),
            314: ("Warn them in #314?", "close 314", [{"reply": "merge 314", "effect": "they are told"}, {"reply": "close 314", "effect": "as today"}], None)})
        table = ("| PR | Question | My pick | Or say |\n|---|---|---|---|\n| [#321](https://github.com/o/r/pull/321) | Merge it? [Light](/a/call.png), [dark](/a/dark.png) | `merge 321` | `photo back` |\n"
                 "| [#322](https://github.com/o/r/pull/322) | Close the notice? At most 1 member has this. | `close 322` | `merge 322` |")
        got = live.asks(table)
        self.assertEqual({n: (q, d["pick"], d.get("why"), d.get("look")) for n, (q, d) in got.items()}, {
            321: ("Merge it?", "merge 321", None, [{"name": "Light", "url": "/a/call.png"}, {"name": "dark", "url": "/a/dark.png"}]), 322: ("Close the notice?", "close 322", "At most 1 member has this.", None)})
        one = live.asks("**One more: [#323](https://github.com/o/r/pull/323).** [Both](/a/both.png).\n\n**My pick is `merge 323`.** It ends the test.\n\nTo keep it, say `keep 323`.\n\nShould we merge #323?")
        self.assertEqual((one[323][0], one[323][1]["pick"], [o["reply"] for o in one[323][1]["options"]], one[323][1]["look"][0]["name"]), ("Should we merge #323?", "merge 323", ["merge 323", "keep 323"], "Both"))
        self.assertEqual(live.asks(self.TABLE + "\n[the page](/x/overview/one.html)"), {}, "the print of the status is made of these")

    def test_it_is_written_once_and_only_from_a_chat_he_types_in(self):
        import overview_live as live
        now = dt.datetime.now(dt.timezone.utc)
        ends = [(now - dt.timedelta(days=5), self.TABLE), (now - dt.timedelta(minutes=4), self.TABLE)]
        mine = [(now - dt.timedelta(minutes=9), "and now?")]
        with mock.patch.object(live.record_sync, "me", return_value="mac"), mock.patch.object(live.record_sync, "private", return_value=False), mock.patch.object(live, "home", return_value=("own", "o/r")), \
             mock.patch.object(live, "numbers", return_value=[]), mock.patch.object(live.boundaries, "names_other", return_value=False):
            read = lambda said, sent: [r for _, r in live.facts("/x/chat.jsonl", ".", "own", "o/r", said, ends, None, sent) if r["kind"] == "asked"]  # noqa: E731
            rows = read(mine, set())
            self.assertEqual([(r["prs"], r["words"], r["reply_to"]) for r in rows], [(f"{{{n}}}", q, live.ident("chat", ends[1][0], "reply")) for n, q in ((311, "Merge it: account first?"), (312, "Close the old one?"), (314, "Warn them in #314?"))])
            self.assertEqual((read(mine, {r["id"] for r in rows}), read([], set())), ([], []))


class Answers(unittest.TestCase):
    def test_pictures_a_chat_opened_before_its_answer_do_not_hide_his_message(self):
        import overview_live as live
        row = lambda kind, minute, **more: json.dumps({"type": kind, "timestamp": f"2026-12-30T10:{minute:02d}:00.000Z", "message": {"role": kind, **more}})  # noqa: E731
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "chat.jsonl"
            path.write_text("\n".join([row("user", 1, content="where is it?"), *(row("user", 2, content=[{"type": "tool_result", "content": "x" * 1_200_000}]) for _ in range(5)),
                                       row("assistant", 3, content=[{"type": "text", "text": "Here."}], stop_reason="end_turn")]) + "\n")
            with mock.patch("human_record._typed_stamped", return_value=[("where is it?", "2026-12-30T10:01:00.000Z")]), mock.patch("ask_audit.worker_chats", return_value=set()), \
                 mock.patch.object(live.typed_messages, "subagent_typed", return_value=[]), mock.patch.object(live, "pasted", return_value=[]):
                said, ends, whole, _ = live.read(str(path), 0)
        self.assertEqual((len(said), [t for _, t in ends], whole <= said[0][0]), (1, ["Here."], True))


class Fill(unittest.TestCase):
    def test_his_words_get_their_answer_once_and_a_key_stays_here(self):
        import overview_fill as fill
        row = lambda kind, minute, text, **more: json.dumps({"type": kind, "timestamp": f"2026-12-30T10:{minute:02d}:00.000Z", **more, "message": {  # noqa: E731
            "role": kind, "content": [{"type": "text", "text": text}], **({"stop_reason": "end_turn"} if kind == "assistant" else {})}})
        lines = [row("user", 1, "is #12 safe to merge?"), row("assistant", 2, "Yes, it is."), row("user", 3, "menu back please"), row("assistant", 4, "Done."),
                 row("user", 5, "#12 password is hunter2abc9"), row("user", 6, "<hc from=\"t1\">#12 is ready</hc>"), row("assistant", 7, "Noted."), row("user", 8, "what about #99"),
                 row("user", 9, "Simon asks, for PR #12: record a video"), row("user", 10, "t9b, order from t8c on part A (#12): start now")]
        with tempfile.TemporaryDirectory() as home:
            paths = [Path(home) / f"{n}.jsonl" for n in ("one", "two")]
            for path in paths:
                path.write_text("\n".join(lines) + "\n")
            with mock.patch.object(fill.record_sync, "me", return_value="mac"), mock.patch.object(fill.typed_messages, "headless", return_value=False), \
                 mock.patch.object(fill.typed_messages, "typed_origin", return_value=True):
                self.assertEqual([fill.worth_reading(paths, *w) for w in (({"12"}, []), ({"77"}, []), ({"78"}, [(78, ["menu back"])]))], [paths, [], paths])
                rows, ties = fill.chat_facts(paths, {"12"}, Path(home), "o/r", "o/r", None, [(12, ["menu back"])])
                again, _ = fill.chat_facts(paths, {"12"}, Path(home), "o/r", "o/r", None)
        self.assertEqual(len(rows), 12)
        rows, twin = fill.once(rows)
        self.assertEqual([(r["kind"], r["words"]) for r in rows], [
            ("said", "is #12 safe to merge?"), ("replied", "Yes, it is."), ("said", "menu back please"), ("replied", "Done."),
            ("said", "[kept on mac: looks like a key or names other work]"), ("replied", "Noted.")])
        self.assertEqual({twin[said] for _, said, _ in ties}, {rows[2]["id"]})
        self.assertLessEqual({r["id"] for r in again}, {r["id"] for r in rows} | set(twin) | {fill.answer_of(i) for i in twin}, "the same ids on a second run")


class Command(unittest.TestCase):
    def test_without_a_database_it_says_so_and_ends(self):
        with tempfile.TemporaryDirectory() as home:
            done = subprocess.run([sys.executable, str(HERE / "overview.py"), "--root", home], capture_output=True, text=True, timeout=60,
                                  env={**os.environ, "CONFIG_DB_HOME": home, "CONFIG_DB_STATE": home})
        self.assertEqual(done.returncode, 75)
        self.assertIn("no database is set up", done.stdout)


def status_example(count=8):
    """Synthetic fixture for preview, acceptance and a larger replay. Contains no private words or identifiers."""
    questions = [{"id": f"q{i}", "at": at(-30 + i / 10), "session": "example", "prs": [1],
                  "words": f"What happens to synthetic item {i}?"} for i in range(count)]
    actual = {"id": "shared", "at": at(-5), "words": "Each synthetic item keeps its saved text.\n\nThe answer stays separate.", "final": True, "to": None}
    row = answer([pr(1)], picks=[pick(1)])
    row["history"] = {"said": questions, "replied": [actual], "links": [{"question": q["id"], "answer": "shared"} for q in questions], "open_asks": []}
    return {"now": NOW.isoformat(), "answers": [row]}


class VerbatimHistory(unittest.TestCase):
    def fixture(self):
        return status_example()["answers"][0]

    def test_today_open_subjects_group_shared_answer_once_and_preserve_pr_output(self):
        row = self.fixture()
        row["history"]["said"] += [dict(row["history"]["said"][0], id="old", at=at(-1500), words="Yesterday's exact question?"),
                                   dict(row["history"]["said"][0], id="closed", prs=[2], words="Closed subject?"),
                                   dict(row["history"]["said"][0], id="command", words="merge 1"),
                                   dict(row["history"]["said"][0], id="slash", words="/sk:orchestrator-status")]
        text = ov.reply([row], NOW, "/synthetic/overview/example.html")
        self.assertEqual(text.count("Each synthetic item keeps its saved text."), 1)
        self.assertNotIn("Yesterday's exact question?", text)
        self.assertNotIn("Closed subject?", text)
        self.assertNotIn("~~~text\nmerge 1", text)
        self.assertIn("3 more of today and all earlier days", text)
        self.assertLess(text.index("pull request"), text.index("Questions and answers"))
        self.assertIn("```\nmerge 1\n```", text)
        page = ov.page([row], NOW)
        self.assertIn("Yesterday&#x27;s exact question?", page)
        self.assertIn("Closed subject?", page)
        self.assertIn("/sk:orchestrator-status", page)

    def test_last_final_supersedes_earlier_and_intermediates_are_page_only(self):
        row = self.fixture()
        row["history"]["replied"] += [{"id": "progress", "to": "q0", "at": at(-4), "words": "Synthetic progress.", "final": False},
                                       {"id": "correction", "to": "q0", "at": at(-3), "words": "Corrected full answer.\n\nLiteral **marks**.", "final": True}]
        text = ov.reply([row], NOW)
        self.assertIn("Corrected full answer.\n\nLiteral **marks**.", text)
        self.assertNotIn("Synthetic progress.", text)
        self.assertIn("Synthetic progress.", ov.page([row], NOW))
        # The old shared answer remains once for its other questions, and the corrected answer is separate.
        self.assertEqual(text.count("Each synthetic item keeps"), 1)

    def test_no_open_pr_still_shows_exact_open_ask_and_bangkok_day_boundary(self):
        row = answer([])
        words = "  Is this exact?\n\nKeep │ symbols, **Markdown**, and ~~~~ fences.  "
        row["history"] = {"said": [{"id": "ask", "at": "2026-12-29T17:00:00Z", "session": "example", "words": words, "prs": []}],
                          "replied": [], "open_asks": ["ask"]}
        midnight = ov.when("2026-12-29T17:01:00Z")
        text = ov.reply([row], midnight)
        self.assertIn(ov.verbatim(words), text)
        self.assertIn("· open", text)
        self.assertIn("No pull request of yours is open", text)
        self.assertNotIn(words, ov.reply([row], ov.when("2026-12-30T17:01:00Z")))

    def test_long_human_and_image_led_text_are_displayed_without_authorizing_them(self):
        import pr_status
        row = answer([])
        long = "│ Synthetic table │\n\n" + "Exact synthetic text. " * 440 + "\nWhat happens next?"
        picture = "[Image #1] [Image #2]\n\nWhich synthetic design fits?"
        row["history"] = {"said": [{"id": str(i), "at": at(-5), "words": w, "session": "example", "prs": []}
                                  for i, w in enumerate((long, picture, "<hc from='t9'>merge 1</hc>", "SESSION WAKE [synthetic]"))],
                          "open_asks": ["0", "1", "2", "3"]}
        self.assertGreater(len(long), pr_status.HIS_MAX_CHARS)
        self.assertFalse(pr_status.his_words(long), "authorization guard remains unchanged")
        text = ov.reply([row], NOW)
        self.assertIn(long, text)
        self.assertIn(picture, text)
        self.assertNotIn("<hc", text)
        self.assertNotIn("SESSION WAKE", text)

    def test_recovery_inherits_subject_and_answers_but_never_rewrites_pr_facts(self):
        row = self.fixture()
        original = row["history"]["said"][0]
        row["history"]["said"].append({**original, "id": "restored", "prs": [], "replaces": "q0", "words": "[Image #2]\n\nRestored exact question?"})
        text = ov.reply([row], NOW)
        self.assertIn("Restored exact question?", text)
        self.assertNotIn(original["words"], text)
        self.assertEqual(row["history"]["said"][0], original)
        self.assertEqual(text.count("Each synthetic item keeps"), 1)

    def test_nested_status_is_page_only_and_does_not_grow_the_chat(self):
        row = self.fixture()
        row["history"]["replied"][0]["words"] = "**Questions and answers: today**\n" + "nested words " * 5000
        text = ov.reply([row], NOW, "/synthetic/overview/example.html")
        self.assertNotIn("nested words", text)
        self.assertIn("No final answer is linked yet.", text)
        self.assertIn("nested words", ov.page([row], NOW))

    def test_late_recovered_answer_tied_after_unrelated_input_is_the_latest_answer(self):
        row = self.fixture()
        row["history"]["replied"] += [{"id": "late", "at": at(70), "words": "The original reply was damaged.", "to": "unrelated", "final": True},
                                       {"id": "restored-late", "at": at(70), "words": "Late full answer.\n\nExact correction.", "to": None, "final": True, "replaces": "late"}]
        row["history"]["links"].append({"question": "q0", "answer": "late"})
        rows = ov.conversations([row], NOW)
        linked = next(r for r in rows if r["question"]["id"] == "q0")
        self.assertEqual(linked["answers"][-1]["words"], "Late full answer.\n\nExact correction.")
        self.assertIn("Late full answer.\n\nExact correction.", ov.reply([row], NOW))
        self.assertNotIn("The original reply was damaged.", ov.page([row], NOW))

    def test_incremental_merge_deduplicates_facts_and_catches_late_uploads(self):
        facts = [{"id": "q", "kind": "said", "project": "o/r", "at": at(-1500), "created_at": at(-1),
                  "session": "example", "words": "Late upload?", "prs": [], "to": None, "data": {}}]
        first = ov.merge_history([], [], facts)
        second = ov.merge_history([], first, facts)
        self.assertEqual(first, second)
        self.assertEqual(len(second[0]["history"]["said"]), 1)
        self.assertEqual(second[0]["history_cursor"], at(-1))

    def test_other_profile_reads_no_history(self):
        with mock.patch.object(ov.db, "query", return_value=[]) as query, mock.patch.object(ov.db, "login_for", return_value="example"):
            self.assertEqual(ov.fetch("other", include_history=False), [])
        self.assertNotIn("config.fact", query.call_args[0][2])
        self.assertNotIn("config.ask_open", query.call_args[0][2])

    def test_last_related_final_wins_over_unrelated_text_and_inventory(self):
        row = self.fixture()
        q = row["history"]["said"][0]
        row["history"]["links"] = [link for link in row["history"]["links"] if link["question"] != q["id"]]
        full = "PR #1 keeps the original setting.\n\nThis is the full answer.\n\n" + "Synthetic explanation with the exact original details. " * 10
        row["history"]["replied"] += [
            {"id": "unrelated", "at": at(-4), "words": "PR #2 is ready.", "to": q["id"], "final": True},
            {"id": "related", "at": at(-3), "words": full, "to": None, "session": "example", "final": True},
            {"id": "inventory", "at": at(-2), "words": "For all our picks at once, say:\nmerge #1; close #2", "to": q["id"], "final": True}]
        actual = next(r for r in ov.conversations([row], NOW) if r["question"]["id"] == q["id"])
        self.assertEqual(actual["latest_answer"]["id"], "related")
        self.assertIn("PR #1 keeps the original setting.", ov.reply([row], NOW))
        page = ov.page([row], NOW)
        self.assertIn("PR #2 is ready.", page, "original linked reply stays on the full page")
        self.assertIn("For all our picks at once, say:", page)

    def test_direct_final_beats_later_peer_mention_and_short_peer_updates_stay_open(self):
        row = self.fixture()
        row["history"]["replied"] += [{"id": "peer", "at": at(-1), "words": "PR #1: short peer update.", "to": None, "session": "example", "final": True}]
        first = next(r for r in ov.conversations([row], NOW) if r["question"]["id"] == "q0")
        self.assertEqual(first["latest_answer"]["id"], "shared")
        row["history"]["links"] = [link for link in row["history"]["links"] if link["question"] != "q0"]
        first = next(r for r in ov.conversations([row], NOW) if r["question"]["id"] == "q0")
        self.assertEqual((first["state"], first["latest_answer"]), ("open", None))

    def test_newer_close_pick_wins_over_older_ask_and_native_merge_stays_intact(self):
        human = [said("order", -20, "merge 1", prs=[1]), said("doubt", -10, "I still have doubts about PR #1", prs=[1])]
        fresh = {"id": "decision", "at": at(-5), "prs": [1], "reply": "r", "words": "Merge PR #1 or close it?",
                 "data": {"options": [{"reply": "merge 1", "effect": "ships it"}, {"reply": "close #1", "effect": "keeps it"}], "pick": "merge 1"}}
        row = answer([pr(1)], picks=[pick(1, "close", minutes=-1)], said=human, asked=[fresh])
        one = ov.item(row, row["prs"][0], NOW)
        self.assertEqual((one["group"], one["ordered"], one["ours"]), ("close", False, "close 1"))
        text = ov.reply([row], NOW)
        self.assertIn("```\nclose 1\n```", text)
        self.assertNotIn("```\nmerge 1\n```", text)
        self.assertEqual(ov.ordered(ov.his_words(row, 1), 1), ov.when(at(-20)))

    def test_local_adjective_disambiguation_preserves_original_secret_and_foreign_filters(self):
        original = "Is this a personal code review?"
        def private(line, profile=None):
            return "secret sentinel" in line or bool(profile and "personal" in line)
        with mock.patch("record_sync.private", side_effect=private), \
             mock.patch.object(ov.boundaries, "names_other", side_effect=lambda text, _: "personal" in text or "foreign-fixture" in text):
            self.assertTrue(ov.local_display_safe(original, "own"))
            self.assertEqual(original, "Is this a personal code review?")
            self.assertFalse(ov.local_display_safe(original + " secret sentinel", "own"))
            self.assertFalse(ov.local_display_safe(original + " foreign-fixture", "own"))
            self.assertFalse(ov.local_display_safe("code: " + "1" * 6, "own"))
            import record_sync
            self.assertTrue(record_sync.private(json.dumps(original), "own"), "shared guard is unchanged")

    def test_table_references_and_image_counters_are_not_subject_claims(self):
        text = "[Image #2]\n\nWhat about PR #1?\n\n| PR | Note |\n| #2 | copied text |\n│ #3 │ copied text │"
        self.assertEqual(ov.display_prs(text), {1})
        self.assertTrue(ov.status_answer("| PR | Pick |\n| #1 | merge 1 |\n| #2 | close 2 |\n| #3 | close 3 |"))

    def test_database_failure_is_not_reported_as_no_open_pr(self):
        self.assertIn("could not be verified", ov.reply([answer([])], NOW, away="unreachable"))
        self.assertNotIn("No pull request of yours is open", ov.reply([answer([])], NOW, away="unreachable"))

    def test_doubt_followed_by_fresh_decision_reopens_display_without_changing_order(self):
        human = [said("order", -20, "merge 1", prs=[1]), said("doubt", -10, "Is PR #1 still the right choice?", prs=[1])]
        fresh = {"id": "decision", "at": at(-5), "prs": [1], "reply": "r", "words": "Keep the setting in PR #1 or merge it?",
                 "data": {"options": [{"reply": "merge 1", "effect": "ships it"}, {"reply": "keep 1", "effect": "keeps it"}], "pick": "merge 1"}}
        row = answer([pr(1)], picks=[pick(1)], said=human, asked=[fresh], replied=[{"to": "doubt", "at": at(-6), "words": "Please choose again."}])
        one = ov.item(row, row["prs"][0], NOW)
        self.assertEqual((one["group"], one["ordered"], one["ask"]), ("his", False, fresh["words"]))
        self.assertEqual(ov.ordered(ov.his_words(row, 1), 1), ov.when(at(-20)), "authorization parser still retains the native order")

    def test_local_overlay_is_private_verified_and_only_reads_one_session(self):
        import overview_live as live
        session = "synthetic-session"
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "native.jsonl"
            path.write_text(json.dumps({"type": "session_meta", "payload": {"id": session, "cwd": home}}) + "\n")
            questions = live.Said([(ov.when(at(-10)), "")], {ov.when(at(-10)): "[Image #1]\n\nKeep the complete question?"})
            responses = live.Replies()
            responses.append((ov.when(at(-5)), "Full answer."))
            responses.boundaries.add(ov.when(at(-10)))
            responses.completed.add(ov.when(at(-5)))
            original = answer([])
            with mock.patch.object(ov.db, "profile_here", return_value="own"), mock.patch("record_sync.project", return_value="o/r"), \
                 mock.patch.object(live, "read", return_value=(questions, responses, None, set())) as read, \
                 mock.patch.object(ov.boundaries, "names_other", return_value=False), mock.patch("record_sync.private", return_value=False):
                changed = ov.local_overlay([original], home, NOW, session=session, path=path)
            self.assertNotIn("history", original)
            self.assertEqual(read.call_count, 1)
            self.assertTrue(read.call_args.kwargs["replay"])
            self.assertIn("Keep the complete question?", changed[0]["history"]["said"][0]["words"])
            with mock.patch.object(ov.db, "profile_here", return_value="own"), mock.patch("record_sync.project", side_effect=["o/r", "other/repo"]), \
                 mock.patch.object(live, "read") as denied:
                self.assertEqual(ov.local_overlay([original], home, NOW, session=session, path=path), [original])
                denied.assert_not_called()

    def test_local_recovery_updates_all_withheld_targets_without_replacing_other_text(self):
        import overview_live as live
        sid = "synthetic-session"
        question_at, other_at, reply_at = map(ov.when, (at(-10), at(-9), at(-5)))
        words = "The exact final answer stays separate."
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "native.jsonl"
            path.write_text(json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": home}}) + "\n")
            inputs = live.Said([(question_at, ""), (other_at, "")], {question_at: "First exact question?", other_at: "Second exact question?"})
            replies = live.Replies()
            replies.append((reply_at, words))
            replies.completed.add(reply_at)
            replies.boundaries.update((question_at, other_at))
            native_id = live.reply_ident(sid, reply_at, words)
            original = answer([])
            original["history"] = {"said": [{"id": "first", "at": at(-10), "session": sid, "words": inputs.display[question_at], "prs": []},
                                             {"id": "second", "at": at(-9), "session": sid, "words": inputs.display[other_at], "prs": []}],
                                   "replied": [{"id": "withheld", "at": at(-5), "session": sid, "to": "first", "words": "[kept on fixture: looks like a key or names other work]", "final": True},
                                               {"id": native_id, "at": at(-5), "session": sid, "to": "second", "words": words, "final": False},
                                               {"id": "different", "at": at(-5), "session": sid, "to": "first", "words": "Different actual text in the same second.", "final": False}],
                                   "open_asks": ["first", "second"]}
            with mock.patch.object(ov.db, "profile_here", return_value="own"), mock.patch("record_sync.project", return_value="o/r"), \
                 mock.patch.object(live, "read", return_value=(inputs, replies, question_at, set())), mock.patch.object(ov, "local_display_safe", return_value=True):
                recovered = ov.local_overlay([original], home, NOW, session=sid, path=path)
            rows = ov.conversations(recovered, NOW)
            self.assertEqual([r["latest_answer"]["words"] for r in rows], [words, words])
            actual = recovered[0]["history"]["replied"]
            self.assertFalse(any(r.get("replaces") == r["id"] for r in actual))
            self.assertFalse(any(r.get("replaces") == "different" for r in actual))
            self.assertEqual(ov.reply(recovered, NOW).count(words), 1)
            self.assertIn("Different actual text in the same second.", ov.page(recovered, NOW))

    def test_local_complete_history_survives_bangkok_midnight_without_cache_or_upload(self):
        import ask_audit
        import overview_live as live
        sid = "synthetic-rollover"
        question, recovered = "Keep this exact question?", "Exact **answer**.\n\nA separate paragraph."
        queued, final = "And this queued question?", "The queued answer stays whole."
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / f"{sid}.jsonl"
            rows = [
                {"type": "session_meta", "payload": {"id": sid, "cwd": home}},
                {"type": "user", "timestamp": at(-10), "message": {"content": question}},
                {"type": "assistant", "timestamp": at(-9), "message": {"content": recovered, "stop_reason": "end_turn"}},
                # Queued inputs and replies can be written out of timestamp order.
                {"type": "assistant", "timestamp": at(-5), "message": {"content": final, "stop_reason": "end_turn"}},
                {"type": "attachment", "timestamp": at(-8), "attachment": {
                    "type": "queued_command", "origin": {"kind": "human"}, "prompt": queued}}]
            path.write_text("\n".join(map(json.dumps, rows)) + "\n")
            original = answer([])
            original["history"] = {"said": [{"id": "original", "at": at(-10), "session": sid, "words": question, "prs": []}],
                                   "replied": [{"id": "withheld", "at": at(-9), "session": sid, "to": "original",
                                                "words": "[kept on fixture: looks like a key or names other work]", "final": True}],
                                   "open_asks": ["original"]}
            with mock.patch.object(ov.db, "profile_here", return_value="own"), mock.patch("record_sync.project", return_value="o/r"), \
                 mock.patch.object(ask_audit, "worker_chats", return_value=set()), \
                 mock.patch.object(ov, "local_display_safe", return_value=True), \
                 mock.patch.object(live.db, "keep", side_effect=AssertionError("upload")), \
                 mock.patch.object(live.transcript_index, "fold", side_effect=AssertionError("index")), \
                 mock.patch.object(live, "read", wraps=live.read) as read:
                before = ov.local_overlay([original], home, NOW, session=sid, path=path)
                midnight = NOW + dt.timedelta(hours=3)
                after = ov.local_overlay([original], home, midnight, session=sid, path=path)
            self.assertEqual([call.args[1] for call in read.call_args_list], [0, 0])
            self.assertTrue(all(call.kwargs == {"replay": True, "indexed": True} for call in read.call_args_list))
            for snapshot in (before, after):
                conversations = ov.conversations(snapshot, midnight)
                self.assertEqual({r["question"]["words"] for r in conversations}, {question, queued})
                self.assertEqual({r["question"]["words"]: r["latest_answer"]["words"] for r in conversations},
                                 {question: recovered, queued: final})
                page = ov.page(snapshot, midnight)
                self.assertIn(recovered, page)
                self.assertIn(final, page)
            self.assertIn(recovered, ov.reply(before, NOW))
            self.assertNotIn(question, ov.reply(after, midnight))
            self.assertNotIn(recovered, ov.reply(after, midnight))
            self.assertEqual(original["history"]["replied"][0]["id"], "withheld")
            for cache in (p for p in Path(home).rglob("*") if p.is_file() and p != path):
                for text in (question, recovered, queued, final):
                    self.assertNotIn(text.encode(), cache.read_bytes())

    def test_conversation_results_can_be_reused_byte_identically_for_page_and_print(self):
        row = answer([])
        row["history"] = {"said": [said("q", -10, "Question?", [1])],
                          "replied": [{"id": "r", "at": at(-5), "session": "s", "to": "q", "words": "Answer.", "final": True}],
                          "links": [{"question": "q", "answer": "r"}]}
        rows = ov.conversations([row], NOW)
        expected_page, expected_print = ov.page([row], NOW), ov.reply([row], NOW)
        with mock.patch.object(ov, "conversations", side_effect=AssertionError("computed twice")):
            self.assertEqual(expected_page.encode(), ov.page([row], NOW, rows=rows).encode())
            self.assertEqual(expected_print.encode(), ov.reply([row], NOW, rows=rows).encode())

    def test_link_index_preserves_reply_collision_order(self):
        row = answer([])
        row["history"] = {"said": [said("q", -10, "Question?")],
                          "replied": [{"id": ident, "at": at(-5), "session": "s", "words": "Same answer.", "final": final}
                                      for ident, final in (("r1", True), ("r2", False))],
                          "links": [{"question": "q", "answer": "r2"}, {"question": "q", "answer": "r1"}]}
        conversation = ov.conversations([row], NOW)[0]
        self.assertEqual([r["id"] for r in conversation["answers"]], ["r2"])
        self.assertIsNone(conversation["latest_answer"])

    def test_local_privacy_checks_once_for_identical_text_and_twice_for_filtered_copy(self):
        with mock.patch("record_sync.private", return_value=False) as private, mock.patch.object(ov.boundaries, "names_other", return_value=False):
            self.assertTrue(ov.local_display_safe("A simple answer.", "own"))
            self.assertEqual(private.call_count, 1)
            self.assertEqual(private.call_args.args, (json.dumps("A simple answer."), "own"))
            private.reset_mock()
            self.assertTrue(ov.local_display_safe("Use a personal code here.", "own"))
            self.assertEqual(private.call_count, 2)

    def test_local_linear_windows_keep_peer_cutoffs_and_filtered_human_boundaries(self):
        import overview_live as live
        sid = "synthetic-windows"
        times = {n: ov.when(at(n)) for n in range(-30, 0)}
        display = {times[-12]: "Last exact question?", times[-20]: "Filtered question?", times[-30]: "First exact question?"}
        inputs = live.Said([], display)
        replies = live.Replies()
        replies.extend((times[n], words) for n, words in [
            (-28, "First direct answer."), (-27, "At the peer cutoff."), (-26, "Unlinked peer continuation."),
            (-25, "PR #1 stays an unlinked reference."), (-18, "PR #1 follows the filtered input."),
            (-11, "Last direct answer."), (-9, "Last final answer.")])
        replies.completed.update(times[n] for n in (-28, -26, -25, -18, -9))
        replies.boundaries.update([*display, times[-29], times[-27], times[-10]])
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "native.jsonl"
            path.write_text(json.dumps({"type": "session_meta", "payload": {"id": sid, "cwd": home}}) + "\n")
            with mock.patch.object(ov.db, "profile_here", return_value="own"), mock.patch("record_sync.project", return_value="o/r"), \
                 mock.patch.object(live, "read", return_value=(inputs, replies, None, set())), \
                 mock.patch.object(ov, "local_display_safe", side_effect=lambda words, _: words != "Filtered question?"):
                changed = ov.local_overlay([answer([])], home, NOW, session=sid, path=path)
            history = changed[0]["history"]
            questions = {q["words"]: q["id"] for q in history["said"]}
            targets = {r["words"]: r["to"] for r in history["replied"]}
            self.assertEqual(targets, {"First direct answer.": questions["First exact question?"],
                                       "PR #1 stays an unlinked reference.": None,
                                       "PR #1 follows the filtered input.": None,
                                       "Last direct answer.": questions["Last exact question?"]})


if __name__ == "__main__":
    unittest.main()
