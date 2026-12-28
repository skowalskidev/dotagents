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


class Acts(unittest.TestCase):
    """24 Dec 2026: a sign-in to a shop console and an id he had to send were asked once and fell off every later list."""
    SIGN_IN = "Done.\n\n**Your part:** open Chrome with the shop console signed in, then reply `chrome open`."

    def texts(self, text, **more):
        return aq.act_steps(dict(text=text, **more))

    def test_an_act_is_a_step_only_he_can_do(self):
        for text in (self.SIGN_IN, reply(["Paste me the project id from the billing page."])["text"],
                     "t4 BLOCKED: needs Simon, the shop's terms must be accepted by the owner",
                     "**Your call:** can you open the shop console signed in, so I can add the row? Reply `shop open`.",
                     "**Needs you**\n\n| Item | Reply |\n|---|---|\n| Open the shop console signed in | `shop open` |"):
            self.assertEqual(len(self.texts(text)), 1, text)
        for text in ("**Your part:** nothing.", "**Your part:** tap Continue, enter the code and look at the screen.",
                     "**Your part:** may I add a test account?", reply(['Sign in again: "do it now" or "leave the account".'])["text"],
                     "```\nBLOCKED: needs Simon to sign in\n```", "End with `BLOCKED: needs Simon …` when stuck.",
                     "Paste the key in the console yourself.", "**Your call:**\n\n| #41 | An expired session leads to sign in |",
                     "**Your call:** should I sign in to the console for you?",
                     "**Your call:** reply `go` if you want me to paste the key into the vault.", "**Your call:** is the shop account still yours?"):
            self.assertEqual(self.texts(text), [], text)
        self.assertEqual(self.texts(self.SIGN_IN, kind="report"), [], "an agent's Your part is not a step for him")
        self.assertEqual(aq.acts([dict(t=T0, sid="w", kind="brief", text="BLOCKED: needs Simon to sign in")]), [])

    def test_one_act_said_in_two_ways_is_one_and_another_act_is_another(self):
        asked = lambda text, t: dict(t=t, sid="chat", text=f"**Your part:** {text}")  # noqa: E731
        got = aq.acts([asked("paste me the billing project id from the console.", T0),
                       asked("send me the billing project id from the console when you can.", T0 + 5),
                       asked("create the voice key in your account.", T0 + 9)])
        self.assertEqual([(q["times"], q["first"], q["last"]) for q in got], [(2, T0, T0 + 5), (1, T0 + 9, T0 + 9)])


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
        for days, state in ((10, "closed"), (17, "open")):  # answered: the old text put again within a week asks nothing new
            self.replies = [reply(['"keep the bar" or "drop the bar"'], T0 + days * DAY)]
            aq.keep(self.root, now=T0 + days * DAY + 5)
            self.assertEqual(self.rows(), {name: state})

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

    def act(self):
        return next(r for r in ob.store_state(self.root)[0].values() if r.get("act"))

    def test_an_act_stays_on_every_list_until_it_is_done_or_withdrawn(self):
        self.replies = [dict(t=T0, sid="chat", text=Acts.SIGN_IN)]
        self.assertEqual(aq.keep(self.root, now=T0 + 10)[:2], (1, 0))
        row = self.act()
        self.assertEqual((row["owner"], row["state"], row["source"], row["reply_words"]), ("simon", "open", aq.SOURCE, ["chrome open"]))
        for day in (1, 2, 3):  # three later lists that do not name it
            self.replies = [reply(['"keep the bar" or "drop the bar"'], T0 + day * DAY)]
            self.list = f"list of day {day}: keep the bar / drop the bar"
            lines = [l for l in aq.daily(self.root, T0 + day * DAY + 60) if row["id"] in l]
            self.assertEqual((len(lines), "not done" in lines[0], "shop console" in lines[0]), (1, True, True), f"day {day}: {lines}")
        self.list = "1. " + row["item"].partition(": ")[2]
        self.assertFalse([l for l in aq.daily(self.root, T0 + 3 * DAY + 120) if row["id"] in l], "named on the newest list")
        ob.store_add(self.root, dict(t="close", id=row["id"], ts=T0 + 3 * DAY + 200, evidence="withdrawn: the page was published by API"))
        self.list, self.replies = "", [dict(t=T0, sid="chat", text=Acts.SIGN_IN)]
        aq.keep(self.root, now=T0 + 3 * DAY + 300)
        self.assertEqual(self.act()["state"], "withdrawn", "withdrawn, so it leaves")
        self.assertFalse([l for l in aq.daily(self.root, T0 + 5 * DAY) if row["id"] in l])

    def test_his_reply_words_end_an_act_and_a_workers_blocked_report_opens_one(self):
        self.replies = [dict(t=T0, sid="chat", text=Acts.SIGN_IN)]
        aq.keep(self.root, now=T0 + 10)
        self.said = [typed("chrome open", T0 + 20)]
        self.assertEqual(aq.keep(self.root, now=T0 + 30)[1], 1)
        self.assertEqual(self.act()["state"], "closed")
        ob.store_add(self.root, dict(t="open", ts=T0 + 40, id="h1", source="handoff", session="chat", owner="t4", item="report",
                                     report="BLOCKED: needs Simon to accept the new terms in the shop console"))
        self.replies, self.said = [], []
        self.assertEqual(aq.keep(self.root, now=T0 + 50)[0], 1)
        self.assertIn("accept the new terms", " ".join(r["item"] for r in ob.store_state(self.root)[0].values() if r.get("act") and r["state"] == "open"))

    def test_no_worker_is_started_on_a_question(self):
        import work_queue
        self.replies = [reply(['**#4100:** "turn it on" or "leave it off".'])]
        aq.keep(self.root, now=T0 + 10)
        items, _ = ob.collect(self.root, "", "")
        self.assertEqual([i["source"] for i in items], [aq.SOURCE])
        self.assertEqual(work_queue.open_work(str(self.root), prs=[], obligation_rows=items), [])


class Sent(unittest.TestCase):
    """28 Dec 2026: five questions without a pull request were put to him once and stood on no status he asked for."""
    REPLY = """The garden plan is done.

**Your part:** two choices.
1. **Which hedge do we plant?**
   - `beech` (my pick): green in summer, 40 plants.
   - `holly`: green all year, twice the price.
2. **When does the pond get its pump?**
   - `pump now`: the fish stay.
   - `pump in spring` (my pick): one trip less.

Should I order the bench? Reply `bench yes`, or `no bench` to keep the lawn free. Say `paint blue`, and `call mason`.
- `gravel` or `slabs`: the path to the shed.
- **#4100:** `merge 4100` or `hold 4100`.
"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        (self.root / ob.STORE).parent.mkdir(parents=True, exist_ok=True)
        (self.root / ob.STORE).write_text("")

    def note(self, text, t=T0, listed=("4100",)):
        return aq.note(self.root, "chat", text, t, listed)

    def rows(self):
        return {(r.get("replies") or r["reply_words"])[0]: r for r in ob.store_state(self.root)[0].values() if r.get("source") == aq.SOURCE}

    def open(self):
        return sorted(w for w, r in self.rows().items() if r["state"] == "open")

    def say(self, text, t=T0 + 60, said=()):
        return aq.settle(self.root, [typed(text, t)], lambda _: list(said))

    def test_every_ask_of_a_sent_reply_is_written_down_whole(self):
        self.note(self.REPLY)
        rows = self.rows()
        self.assertEqual({w: r["replies"] for w, r in rows.items()}, {
            "beech": ["beech", "holly"], "pump now": ["pump now", "pump in spring"], "bench yes": ["bench yes", "no bench"],
            "paint blue": ["paint blue"], "call mason": ["call mason"], "gravel": ["gravel", "slabs"]})
        self.assertEqual((rows["beech"]["question"], rows["beech"]["pick"], rows["beech"]["effects"]),
                         ("Which hedge do we plant?", "beech", {"beech": "green in summer, 40 plants", "holly": "green all year, twice the price"}))
        self.assertEqual((rows["bench yes"]["question"], rows["bench yes"]["effects"]), ("Should I order the bench?", {"no bench": "to keep the lawn free"}))
        self.assertEqual((rows["gravel"]["question"], rows["gravel"]["effects"]), ("the path to the shed", {}))
        self.assertEqual({(r["owner"], r["ts"], r["source"]) for r in rows.values()}, {("simon", T0, "his-question")}, "a pr-question row would hold queue work")

    def test_put_again_it_is_the_same_row_with_its_first_time_and_the_fuller_text(self):
        self.note("**Your part:** reply `bench yes` if you want it.")
        self.note(self.REPLY, T0 + 50)
        count = len(ob.store_rows(self.root))
        self.assertEqual((self.rows()["bench yes"]["ts"], self.rows()["bench yes"]["question"]), (T0, "Should I order the bench?"))
        self.note("**Still open:** `bench yes` or `no bench`.", T0 + 90)
        self.assertEqual(self.note(self.REPLY, T0 + 99), [])
        self.assertEqual(len(ob.store_rows(self.root)), count, "a repeat that says nothing new writes nothing")

    def test_a_word_that_holds_several_choices_is_one_ask(self):
        self.note("1. **Which hedge?**\n   - `beech` (my pick): green in summer.\n   - `holly`: green all year.\n2. **When?**\n   - `in march`: after the frost.\n   - `in may`: later.\n\nReply `plant it, beech, in march` to start.")
        row, = self.rows().values()
        self.assertEqual((row["replies"], row["question"], row["effects"]["holly"]), (["plant it, beech, in march"], "Which hedge? When?", "green all year"))

    def test_words_that_only_mention_a_choice_ask_nothing(self):
        for text in ("I noted `bench yes`.", "Run `git status` or reply later.", "```\nReply `bench yes` or `no bench`.\n```", "The `bench` is green.", "Still open: `wait`.",
                     "**1. Needs you: 1**\n\n| PR | Your words and the answers | What you reply |\n|---|---|---|\n| No PR, asked 28 Dec 10:00 | - | **Order the bench?**<br>‘bench yes’ |\n\n"
                     "**Still waiting for your answer:**\n1. Order the bench? Reply `bench yes` or `no bench`"):
            self.assertEqual(self.note(text), [], text)

    def test_his_words_close_it_and_an_unclear_message_leaves_it_open(self):
        copy = "Which hedge do we plant?\n- beech (my pick): green in summer, 40 plants.\n- holly: green all year, twice the price."
        paste = lambda text: f'<pasted_content id="a1">\n{copy} {text}\n</pasted_content id="a1">'  # noqa: E731
        for text in ("beech, and make it quick", "all your picks", "1 beech\n2 pump now", paste("The cheaper one is fine, plant that.")):
            with self.subTest(text):
                self.setUp()
                self.note(self.REPLY)
                self.say(text, said=[self.REPLY])
                self.assertNotIn("beech", self.open())
        for text in ("should it be beech?", "don't take beech", "the garden is nice", paste("I need more context, what does it cost?"), paste("why?"), copy,
                     "<hc from=\"t9\">beech</hc>", "READY: beech is planted", "1 what hedge? I don't know what that is\n2 pump now"):
            with self.subTest(text):
                self.setUp()
                self.note(self.REPLY)
                self.say(text, said=[self.REPLY])
                self.assertIn("beech", self.open())
        self.assertEqual(self.say("beech", T0 - 5), [], "typed before it was asked")

    def test_his_free_words_behind_its_number_answer_it(self):
        self.note("Your part:\n1. **The hedge:** `beech` or `holly`\n2. **The pond:** `pump now` or `pump in spring`")
        self.say("1 the evergreen one please\n2 what pump? I don't know what you mean", said=["1. **The hedge:** `beech` or `holly`\n2. **The pond:** `pump now` or `pump in spring`"])
        self.assertEqual(self.open(), ["pump now"])
        self.assertIn("the evergreen one please", next(r for r in ob.store_rows(self.root) if r.get("t") == "close")["evidence"])

    def test_an_answered_one_never_comes_back_and_one_with_another_choice_does(self):
        self.note(self.REPLY)
        self.say("beech")
        self.note(self.REPLY, T0 + 500)
        self.assertNotIn("beech", self.open())
        with patch.object(aq, "read", lambda *_: ([], [reply(['"beech" or "holly"', '"pump now" or "pump in spring"'], T0 + 600)])), patch.object(ob, "pr_states", lambda *_a, **_k: {}):
            aq.keep(self.root, now=T0 + 700)
        self.assertNotIn("beech", self.open(), "nor by the daily read")
        self.note("Which hedge then? Reply `beech` or `yew`.", T0 + 900)
        self.assertIn(["beech", "yew"], [r["replies"] for r in ob.store_state(self.root)[0].values() if r["state"] == "open"])

    def test_a_question_that_its_pull_requests_own_row_would_miss_is_kept(self):
        self.note("**#4100: the swing**\n- Now: it hangs too low.\n- Reply: `swing up` or `drop swing`\n\n- Reply `merge 4100` or `hold 4100`.")
        self.assertEqual([(r["replies"], r["prs"]) for r in self.rows().values()], [(["swing up", "drop swing"], ["4100"])])

    def test_a_withdrawn_one_keeps_its_reason_until_it_is_put_again(self):
        self.note(self.REPLY)
        ob.store_add(self.root, dict(t="close", id=self.rows()["bench yes"]["id"], ts=T0 + 70, evidence="withdrawn: he sold the garden"))
        self.note(self.REPLY, T0 + 60)
        self.assertNotIn("bench yes", self.open(), "an older reply read later opens nothing")
        self.note(self.REPLY, T0 + 80)
        self.assertIn("bench yes", self.open())

    def test_the_status_hides_one_that_he_answered_a_moment_ago_or_whose_pull_request_has_a_row(self):
        self.note(self.REPLY + "\nReply `review 4300` or `skip 4300`.", listed=())
        names = lambda *a: {r["replies"][0] for r in aq.open_rows(self.root, *a)}  # noqa: E731
        self.assertLessEqual({"beech", "merge 4100", "review 4300"}, names())
        self.assertEqual(names() - names([(T0 + 5, "beech please")], {"4100": ["merge 4100", "hold 4100"]}), {"beech", "merge 4100"})
        self.assertEqual(names((), {"4100": ["swing up"]}), names(), "its row asks something else")
        self.assertEqual(names([(T0 - 5, "beech please"), (T0 + 5, "is beech good?")]), names())

    def test_the_orchestrators_chat_is_read_in_order_and_a_second_read_adds_nothing(self):
        stamp = lambda n: f"2026-12-20T10:00:{n:02d}Z"  # noqa: E731
        said = lambda n, text: dict(type="assistant", timestamp=stamp(n), message=dict(role="assistant", stop_reason="end_turn", content=[dict(type="text", text=text)]))  # noqa: E731
        his = lambda n, text, **more: dict(type="user", timestamp=stamp(n), promptSource="typed", message=dict(role="user", content=text), **more)  # noqa: E731
        chat = self.root / "chat.jsonl"
        chat.write_text("".join(json.dumps(e) + "\n" for e in (
            said(1, self.REPLY), his(2, "holly it is, plant holly"), his(3, "pump now", isMeta=True), said(4, "Planted.\n\nStill open: `beech` or `holly`, and `bench yes` or `no bench`."))))
        for _ in range(2):
            aq.catch_up(self.root, "chat", str(chat), ["4100"])
            self.assertEqual(self.open(), ["bench yes", "call mason", "gravel", "paint blue", "pump now"])
            self.assertEqual(len(ob.store_rows(self.root)), 7)

    def test_only_the_top_orchestrators_reply_writes_a_question_down(self):
        payload = dict(hook_event_name="Stop", session_id="s", cwd=str(self.root), last_assistant_message="Should I order the bench? Reply `bench yes` or `no bench`.")
        for role, asked in (("worker", []), ("orchestrator", ["bench yes"])):
            with patch.dict(os.environ, {"AGENT_ROLE": role, "AGENT_DELEGATED_WORKER": "0"}), patch.object(ob, "_root", lambda *_a, **_k: self.root):
                ob.hook(payload)
            self.assertEqual(self.open(), asked, role)


if __name__ == "__main__":
    unittest.main()
