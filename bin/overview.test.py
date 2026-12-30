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
               before_after=[{"what": "w", "before": "b", "after": "a", "why": "The reason"}], pictures=[], checks={"state": "red" if red else state, "red": list(red)}), **data}}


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
        for row, why in ((pr(1, head="h2"), "our second look"), (pr(1, conflict=True), "conflict"), (pr(1, red=["unit", "e2e"]), "a fix for the check unit and 1 more")):
            key, one = self.one(row, picks=[pick(1)])
            self.assertEqual(key, "wait")
            self.assertIn(why, one["holds"])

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
        self.assertIn("The 1 you ordered stand first under wait.", text)
        self.assertLess(text.index("[#1]"), text.index("[#3]"))
        self.assertNotIn("you said merge", ov.line(self.one(pr(1), picks=[pick(1)], said=[*order, said("c", -2, f"don't merge {link}1", prs=[1])])[1], NOW), "he took it back")
        self.assertNotIn("you said merge", ov.line(self.one(pr(1), picks=[pick(1)], said=[said("a", -5, f"should we merge {link}1?", prs=[1])])[1], NOW), "a question is no order")

    def test_an_open_question_is_his_choice_until_he_answers(self):
        asked = [{"id": "q", "at": at(-30), "prs": [1], "reply": "r", "words": "A or B?", "data": {"options": [{"reply": "one a", "effect": "it stays"}], "pick": "one a"}}]
        key, one = self.one(pr(1), picks=[pick(1)], asked=asked)
        self.assertEqual(key, "his")
        self.assertIn("A or B? Say `one a` = it stays. We'd pick `one a`.", ov.line(one, NOW))
        self.assertEqual(self.one(pr(1), picks=[pick(1)], asked=asked, said=[said("a", -5, "one a", reply_to="r")], replied=[{"to": "a", "at": at(-4), "words": "ok"}])[0], "merge")
        self.assertEqual(self.one(pr(1), picks=[pick(1, minutes=-10)], asked=asked)[0], "merge", "the lead picked after the question")

    def test_without_a_pick_we_say_our_own_guess_and_its_reason(self):
        for row, words in ((pr(1), "a lead's look. Our guess: merge, because nothing conflicts and its checks are green"), (pr(1, state="none"), "no check is red"),
                           (pr(1, state="running"), "its checks, running now"), (pr(1, red=["unit"]), "a fix for the check unit"), (pr(1, conflict=True), "main to be brought in")):
            key, one = self.one(row)
            self.assertEqual((key, one["member"], one["why"]), ("wait", "Title 1.", "The reason."))
            self.assertIn(words, ov.line(one, NOW))

    def test_one_that_github_merges_by_itself_asks_nothing(self):
        key, one = self.one(pr(1, head="h2", landing="armed"), picks=[pick(1)])
        self.assertEqual((key, ov.line(one, NOW).rpartition("**Waits for** ")[2]), ("wait", "GitHub alone: it merges by itself when its checks are green."))

    def test_a_wait_says_its_time_and_when_it_is_late(self):
        line = lambda **data: ov.line(self.one(pr(1), picks=[pick(1, "wait", holds="the pictures", **data)])[1], NOW)  # noqa: E731
        self.assertIn("**Waits for** the pictures, no time yet.", line())
        self.assertIn(f"the pictures, ~{ov.clock(NOW + dt.timedelta(minutes=30), NOW)}.", line(until=at(30)))
        self.assertIn("and is late.", line(until=at(-30)))
        self.assertIn("(Said before its newest commit.)", line(head="h0"))

    def test_words_reach_a_pull_request_by_number_by_a_tie_and_by_the_question(self):
        facts = answer([pr(1), pr(2)], said=[said("a", -9, prs=[1]), said("b", -8, "menu back"), said("c", -7, "B", reply_to="r")],
                       about=[{"said": "b", "prs": [2]}], asked=[{"id": "q", "at": at(-30), "prs": [2], "reply": "r", "words": "A or B?", "data": {}}])
        self.assertEqual([[s["id"] for s, _ in ov.his_words(facts, n)] for n in (1, 2)], [["a"], ["b", "c"]])


class Reply(unittest.TestCase):
    def test_every_open_one_stands_once_and_the_paste_line_names_the_merges_alone(self):
        prs = [pr(n) for n in (1, 2, 3, 4, 5)]
        facts = answer(prs, picks=[pick(1, minutes=-60), pick(2, minutes=-59), pick(3, "wait", holds="x"), pick(4, "close"), pick(5, head="h0")])
        text = ov.reply([facts], NOW, "/a/page.html")
        self.assertEqual(sorted(re.findall(r"^- \[#(\d)\]", text, re.M)), list("12345"))
        self.assertIn("```\nmerge #1, #2\n```", text)
        self.assertIn("**5 open pull requests: 2 to merge, 2 wait, 0 your choice, 1 to close.**", text)
        self.assertNotIn("|", text, "a phone shows no table")
        self.assertNotIn("not read yet", text)
        self.assertNotIn("AB-", text, "no ticket beside the link")

    def test_nothing_to_merge_and_a_database_that_is_away_are_said(self):
        text = ov.reply([answer([pr(1, conflict=True)])], NOW, away="no answer in 2.5 s")
        self.assertIn("Nothing new is ready to merge right now.", text)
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

    def test_a_pick_says_all_it_needs_and_fits_on_a_phone(self):
        for bad in (dict(pick="wait"), dict(pick="his", ask="A or B?"), dict(pick="merge", member="x" * 201), dict(pick="his", ask="q", options=["no effect"]),
                    dict(pick="his", ask="q", options=["a = b"], ours="c")):
            with self.assertRaises(ValueError):
                ov.pick_data(**{**dict(member="m", why="w", head="h"), **bad})
        self.assertEqual(ov.pick_data("his", "m", "w", "h", ask="q", options=["a = b = c"], ours="a")["options"], [{"reply": "a", "effect": "b = c"}])

    def test_a_time_without_a_day_is_the_next_one(self):
        now = dt.datetime(2026, 12, 30, 23, 30, tzinfo=ov.ZONE)
        self.assertEqual(ov.when(ov.until("00:15", now)).astimezone(ov.ZONE).day, 31)
        self.assertEqual(ov.when(ov.until("23:10", now)).astimezone(ov.ZONE).day, 30, "it just passed: late, not tomorrow")
        self.assertEqual(ov.until("2026-12-31 14:00"), "2026-12-31T07:00:00+00:00", "his zone, on a server too")


class Reading(unittest.TestCase):
    def test_the_last_answer_stands_in_when_the_database_is_away(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, CONFIG_DB_HOME=home, CONFIG_DB_STATE=home):
            facts = [answer([pr(1)])]
            with mock.patch.object(ov.db, "login_for", return_value="x"), mock.patch.object(ov.db, "query", return_value=facts):
                self.assertEqual(ov.read("one"), (facts, ""))
            with mock.patch.object(ov.db, "login_for", return_value="x"), mock.patch.object(ov.db, "query", side_effect=ov.db.Away("no answer in 2.5 s")) as asked:
                self.assertEqual(ov.read("one"), (facts, "no answer in 2.5 s"))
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
                   before_after=[{"what": "acme"}], pictures=[], statusCheckRollup=[{"name": "unit", "status": "COMPLETED", "conclusion": "FAILURE", "startedAt": "2026-12-30T10:00:00Z"}])
        with mock.patch.object(ov.boundaries, "without_other", side_effect=lambda t, _: t.replace("acme", "[other work]")), \
             mock.patch("record_sync.private", return_value=False), mock.patch("record_sync.me", return_value="mac"), \
             mock.patch.object(ov.db, "profile_here", return_value="own"), mock.patch.object(ov.db, "login_for", return_value="x"), \
             mock.patch("guarded_rollback.github", return_value=lambda _: {"state": "closed", "merged": True, "html_url": "u", "head": {"sha": "h9"}}), \
             mock.patch.object(ov.db, "query", side_effect=[{"changed": 1, "left": [6]}, {"changed": 1, "left": []}]) as sent:
            self.assertEqual(ov.send_prs(".", {"ok": True, "repo": "O/r", "read_at": NOW.timestamp(), "prs": [row]}), {"open": 1, "changed": 1, "left": 1})
        first, second = (c[0][2] for c in sent.call_args_list)
        self.assertNotIn("acme", first)
        for part in ('"conflict": true', '"red": ["unit"]', "'o/r'", "true)"):
            self.assertIn(part, first)
        self.assertIn('"state": "MERGED"', second)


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


if __name__ == "__main__":
    unittest.main()
