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

STATE = tempfile.TemporaryDirectory(prefix="asked-questions-state-")  # the prompt hooks' folder, never this machine's
os.environ["AGENT_PROMPT_STATE"] = STATE.name

DAY = 86400
T0 = 1_797_000_000
KEY_IS_OPEN = aq.key_is_open  # the real one: the tests of the rows ask no key of this machine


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
        alone = lambda _: ("The bar: reply `wait` or `drop the bar`.",)  # noqa: E731
        self.assertTrue(aq.answer(one, [typed("wait")], [one], alone))
        self.assertIsNone(aq.answer(one, [typed("wait for the font")], [one], alone))
        self.assertIsNone(aq.answer(one, [typed("wait")], [one]), "our newest reply is not known")
        self.assertIsNone(aq.answer(one, [typed("wait")], [one, two], lambda _: ("The bar: reply `wait` or `drop the bar`.\nThe font: reply `wait` or `big font`.",)))

    def test_the_end_of_a_pull_request_settles_only_the_question_about_that_end(self):
        """24 Dec 2026: a merged pull request had brought a check; whether to turn it on was still his to say."""
        after, merge = aq.questions([reply(['**#4100:** "turn it on" or "leave it off".', '**#4200:** "merge 4200" or "hold".'])])[0]
        self.assertEqual([aq.ended(q, {"4100": "MERGED", "4200": "CLOSED"}) for q in (after, merge)], ["", "#4200 closed"])
        self.assertEqual(aq.ended(merge, {"4200": "OPEN"}), "")
        self.assertEqual(aq.ended(merge, {}), "", "a state that cannot be read ends nothing")
        line = aq.questions([reply(['**#4100 and #4200:** "merge 4100 4200" or "hold".'])])[0][0]
        self.assertEqual([aq.ended(line, states) for states in ({"4100": "MERGED"}, {"4100": "MERGED", "4200": "OPEN"}, {"4100": "MERGED", "4200": "MERGED"})],
                         ["", "", "#4100 merged"], "one merge of a longer line leaves the others to his word")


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


class Tried(unittest.TestCase):
    """31 Dec 2026: a key was locked after a restart. Four agents passed on "only Simon can unlock it" and he was asked for an hour, while his
    keychain opened it all along. The sentences are the real ones; the machine is called "the box" here."""
    FIRST = ("BLOCKED, the phone part: the box can't be reached from the Mac: hc says 'needs a login typed by a person'. Cause, read just now: the ssh key for the box (~/.ssh/id_rsa) has a "
             "passphrase, and since the Mac's restart this morning it is no longer unlocked; the box itself answers on the network. Only Simon can unlock it, in a Terminal on the Mac: "
             "ssh-add --apple-use-keychain ~/.ssh/id_rsa . I asked for nothing else and tried nothing around it.")
    SECOND = ("the box can't be reached since the Mac's restart: its line uses ~/.ssh/id_rsa, which has a passphrase, and nothing unlocked it (the others use another key and came back). "
              "Simon unlocks it once with ssh-add --apple-use-keychain ~/.ssh/id_rsa. For 'every restart is seamless': prepare that it comes back like the other two.")
    TO_HIM = ("The box isn't reachable: its access key has been locked since this morning's restart, and only you know its passphrase.\n\n"
              "Your part: run this once in a Terminal on your Mac and type the passphrase:\n`ssh-add --apple-use-keychain ~/.ssh/id_rsa`\n\n- **What waits:** all work there.")
    ASKED = ("**Your part:** unlock the connection from this Mac to the box. Paste this into a Terminal on the Mac, then type the passphrase of your SSH key once:\n\n"
             "```\nssh-add --apple-use-keychain ~/.ssh/id_rsa\n```")
    OTHER = "**Your part:** paste this in a Terminal window and type your Mac password:\n\n```\nsudo killall fseventsd\n```\n\n- **Why:** this macOS service holds 18 GB."
    AGAIN = "Nothing new needed from you; the one step for the box still stands."

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        (self.root / ob.STORE).parent.mkdir(parents=True, exist_ok=True)
        (self.root / ob.STORE).write_text("")
        key = patch.object(aq, "key_is_open", return_value=False)
        self.key = key.start()
        self.addCleanup(key.stop)

    def rows(self):
        return [r for r in ob.store_state(self.root)[0].values() if r.get("act")]

    def lines(self, sid):
        return [line for _, line in aq.untried(self.root, sid, ob.store_rows(self.root))]

    def run_tried(self, ident, words):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                return aq.main(["tried", ident, words, "--root", str(self.root)]), ""
            except SystemExit as stop:
                return stop.code, err.getvalue()

    def test_the_step_is_one_row_from_the_first_who_says_it_to_the_reply_that_asks_him(self):
        self.assertEqual(len(aq.note_acts(self.root, "lead", self.FIRST, T0, "message")), 1)
        for n, (text, kind) in enumerate(((self.SECOND, "message"), (self.TO_HIM, ""), (self.ASKED, "")), 1):
            self.assertTrue(aq.act_steps(dict(text=text, kind=kind)), text)
            self.assertEqual(aq.note_acts(self.root, "chat", text, T0 + n, kind), [], "the row of the first one stands for it")
        self.assertEqual([(r["ts"], r["item"][:31], r["next"]) for r in self.rows()], [(T0, "only he can, not tried yet: Onl", aq.TRY_NEXT)])
        self.assertIn("ssh-add --apple-use-keychain", self.rows()[0]["item"], "the row says what he would paste")

    def test_a_reminder_without_the_step_is_not_read_and_needs_no_row_of_its_own(self):
        """No list of phrases finds this one. It was said twenty times that hour; the row of the first message carries it."""
        self.assertEqual(aq.act_steps(dict(text=self.AGAIN)), [])
        self.assertEqual(aq.act_steps(dict(text="Only you can approve merges, money, access and messages to people.")), [], "how we work, no step")

    def test_two_steps_that_share_only_the_words_of_every_paste_are_two(self):
        ids = aq.note_acts(self.root, "chat", self.OTHER, T0) + aq.note_acts(self.root, "chat", self.ASKED, T0 + 50)
        self.assertEqual((len(set(ids)), [r["ts"] for r in self.rows()]), (2, [T0, T0 + 50]))
        self.assertIn("sudo killall fseventsd", self.rows()[0]["item"])

    def test_who_holds_an_untried_step_is_told_to_try_and_a_look_that_failed_is_no_try(self):
        ident, = aq.note_acts(self.root, "lead", self.FIRST, T0, "message")
        self.assertEqual((len(self.lines("lead")), self.lines("another chat")), (1, []))
        for words in ('Tried: ssh-add: "User interaction is not allowed"', 'Tried: the key behind a locked screen: "no output"', 'Tried: the box over ssh: "Operation timed out"',
                      "Not ours to try: only Simon knows its passphrase", "Tried: everything", ""):
            self.assertEqual(self.run_tried(ident, words)[0], 2, words)
            self.assertIn("not tried yet", self.rows()[0]["item"])
        self.assertEqual(self.run_tried(ident, 'Tried: ssh-add without a terminal: "incorrect passphrase supplied"')[0], 0)
        row, = self.rows()
        self.assertEqual((row["tried"], row["next"], row["ts"], row["session"]), ('Tried: ssh-add without a terminal: "incorrect passphrase supplied"', aq.ACT_NEXT, T0, "lead"))
        self.assertTrue(row["item"].startswith("only he can: "))
        self.assertEqual(self.lines("lead"), [])

    def test_a_step_that_is_his_by_nature_says_so_and_is_not_sent_round(self):
        for why in ("the sign-in to his own account", "a yes for money", "his phone in his hand"):
            text = f"**Your part:** sign in to the shop console {why[:9]}, then reply `shop open`.\nNot ours to try: {why}."
            self.assertEqual([q["tried"] for q in aq.acts([dict(t=T0, sid="chat", text=text)])], ["Not ours to try: " + why])

    def test_each_step_of_a_reply_has_its_own_try_and_a_later_one_reaches_the_row(self):
        both = reply(['Paste me the project id from the billing console. Tried: the console by its API: "403 Forbidden".', "Create the voice key in your account."])
        self.assertEqual([bool(q["tried"]) for q in aq.acts([both])], [True, False])
        ident, = aq.note_acts(self.root, "chat", Acts.SIGN_IN, T0)
        again = dict(t=T0 + 90, sid="chat", text=Acts.SIGN_IN + ' Tried: the saved session: "401 signed out".')
        with patch.object(aq, "read", lambda *_: ([], [again])), patch.object(ob, "pr_states", lambda *_a, **_k: {}):
            aq.keep(self.root, now=T0 + 100)
        self.assertEqual([(r["id"], r["ts"], r["tried"]) for r in self.rows()], [(ident, T0, 'Tried: the saved session: "401 signed out"')])

    def test_the_way_it_was_opened_stands_with_it_the_next_time_and_an_open_key_closes_it(self):
        ident, = aq.note_acts(self.root, "lead", self.FIRST, T0, "message")
        ob.store_add(self.root, dict(t="close", id=ident, ts=T0 + 60, evidence="done: opened with the passphrase saved in his keychain"))
        self.assertEqual(aq.note_acts(self.root, "lead", self.FIRST, T0 + 9000, "message"), [ident])
        self.assertIn("Last time: done: opened with the passphrase saved in his keychain", self.lines("lead")[0])
        self.key.return_value = True
        self.assertEqual((self.lines("lead"), self.rows()[0]["state"]), ([], "closed"))

    def test_only_a_key_that_the_step_names_closes_it(self):
        import tab_resume
        with patch.object(tab_resume, "his_mac", return_value=True), patch.object(tab_resume, "keys", return_value={"box-a": ["/k/id_rsa"], "box-b": ["/k/other"]}), \
                patch.object(tab_resume, "in_agent", side_effect=lambda f: f == "/k/id_rsa"):
            for item, want in (("unlock the connection to box-a", True), ("ssh-add ~/.ssh/id_rsa", True), ("unlock the connection to box-b", False), ("sign in on box-a", False),
                               ("unlock the phone", False)):
                self.assertEqual(KEY_IS_OPEN(dict(item=item)), want, item)

    def test_the_hooks_write_it_and_the_chat_that_hears_it_is_told_in_the_same_prompt(self):
        prompt = dict(hook_event_name="UserPromptSubmit", session_id="lead", cwd=str(self.root), transcript_path="", prompt=f'<hc from="t2">{self.FIRST}</hc>')
        with patch.dict(os.environ, HOME=str(self.root), AGENT_DELEGATED_WORKER="0"), patch.object(ob, "_root", lambda _=None, **_k: self.root), patch.object(ob, "pr_states", return_value={}):
            ob.capture_prompt(prompt)
            told = str(ob.prompt_context(dict(prompt, prompt="go on")))  # two prompts at once: only the first one's text comes here
            self.assertIn("named as a step only Simon can do, and no try stands with it", told)
            self.assertIn("Only Simon can unlock it", told)
            ob.hook(dict(hook_event_name="Stop", session_id="chat", cwd=str(self.root), transcript_path="", stop_hook_active=False, last_assistant_message=self.OTHER))
            self.assertEqual(sorted((r["session"], "killall" in r["item"]) for r in self.rows()), [("chat", True), ("lead", False)])
            with patch.dict(os.environ, AGENT_DELEGATED_WORKER="1"):
                ob.hook(dict(hook_event_name="Stop", session_id="helper", cwd=str(self.root), transcript_path="", stop_hook_active=False, last_assistant_message=Acts.SIGN_IN))
            self.assertEqual(len(self.rows()), 2, "a helper's own reply reaches its lead, not him")

    def test_the_status_says_it_on_the_line(self):
        import datetime
        import pr_status
        now = datetime.datetime.now(datetime.timezone.utc)
        aq.note_acts(self.root, "chat", self.ASKED, T0)
        said = lambda: pr_status.glance_ask(dict(self.rows()[0]), now, {})  # noqa: E731
        self.assertIn("**Not tried yet: Unlock the connection", said()[1])
        self.assertTrue(said()[2].startswith("Not tried yet: "))
        self.run_tried(self.rows()[0]["id"], 'Tried: ssh-add: "incorrect passphrase supplied"')
        self.assertNotIn("Not tried yet", said()[1])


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

    def note(self, text, t=T0, listed=("4100",), **more):
        return aq.note(self.root, "chat", text, t, listed, **more)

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
        for text in ("beech, and make it quick", "all your picks", "1 beech\n2 pump now", "1. ok, beech please", copy + "\nbeech"):
            with self.subTest(text):
                self.setUp()
                self.note(self.REPLY)
                self.say(text, said=[self.REPLY])
                self.assertNotIn("beech", self.open())
        for text in ("should it be beech?", "don't take beech", "the garden is nice", paste("The cheaper one is fine, plant that."), "beech if it is cheap", "beech\nno, wait",
                     "beech or holly", "the beech next door is dead", "all your picks but not the hedge", paste("I need more context, what does it cost?"), paste("why?"), copy,
                     "<hc from=\"t9\">beech</hc>", "READY: beech is planted", "1 what hedge? I don't know what that is\n2 pump now"):
            with self.subTest(text):
                self.setUp()
                self.note(self.REPLY)
                self.say(text, said=[self.REPLY])
                self.assertIn("beech", self.open())
        self.assertEqual(self.say("beech", T0 - 5), [], "typed before it was asked")

    def heard(self, word):
        return self.rows()[word].get("perhaps", "")

    def test_his_words_behind_a_number_answer_that_question_of_our_newest_list(self):
        ask = "Your part:\n1. **The hedge:** `beech` or `holly`\n2. **The pond:** `yes` or `no`\n3. **The path:** `gravel` or `slabs`"
        self.note(ask)
        self.say("1. holly\n2 yes\n3 the grey ones, they last", said=[ask])
        self.assertEqual(self.open(), ["gravel"])
        self.assertEqual(self.heard("gravel"), "the grey ones, they last", "his free words stand in the row, and close nothing")
        self.assertIn('"holly"', next(r for r in ob.store_rows(self.root) if r.get("t") == "close")["evidence"])
        self.setUp()
        self.note(ask)
        self.say("3 slabs", said=[ask])
        self.say("2 yes", T0 + 70, said=[ask, "Noted.\n\n1. The shed is painted.\n2. The gate is next."])
        self.assertEqual(self.open(), ["beech", "yes"], "a newer list of ours took the numbers")

    def test_a_list_of_his_own_orders_closes_nothing(self):
        """The outside reader, 28 Dec 2026: "1. fix the login page" closed our question 1."""
        ask = "Your part:\n1. **Should I buy the bench?** Reply `bench yes` or `bench no`.\n2. Build the fence? Reply `build` or `skip`.\n3. **Which hedge?** Reply `beech` or `holly`."
        self.note(ask)
        self.say("1. fix the login page\n2. build a chart into the report\n3. send me the numbers", said=[ask])
        self.assertEqual(self.open(), ["beech", "bench yes", "build"])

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

    def test_the_status_hides_one_whose_pull_request_asks_it_in_its_own_row(self):
        self.note(self.REPLY + "\nReply `review 4300` or `skip 4300`.", listed=())
        names = lambda *a: {r["replies"][0] for r in aq.open_rows(self.root, *a)}  # noqa: E731
        self.assertLessEqual({"beech", "merge 4100", "review 4300"}, names())
        self.assertEqual(names() - names({"4100": ["merge 4100", "hold 4100"]}), {"merge 4100"})
        self.assertEqual(names({"4100": ["swing up"]}), names(), "its row asks something else")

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

    def talk(self, *turns):
        """One chat read in order: ("r", our reply) or ("h", his message). Returns what stands open as (reply words, question)."""
        self.setUp()
        chat, out, counts = self.root / "chat.jsonl", [], []
        for n, (who, text) in enumerate(turns):
            stamp = f"2026-12-20T10:{n:02d}:00Z"
            out.append(dict(type="assistant", timestamp=stamp, message=dict(role="assistant", stop_reason="end_turn", content=[dict(type="text", text=text)])) if who == "r" else
                       dict(type="user", timestamp=stamp, promptSource="typed", message=dict(role="user", content=text)))
        chat.write_text("".join(json.dumps(e) + "\n" for e in out))
        for _ in range(2):
            aq.catch_up(self.root, "chat", str(chat), [])
            counts.append(len(ob.store_rows(self.root)))
        self.assertEqual(*counts, "a second read adds nothing")
        return sorted((" / ".join(r["reply_words"]), r["question"]) for r in ob.store_state(self.root)[0].values() if r["state"] == "open")

    BENCH, WALL = "Should I buy the bench? Reply `yes` or `no`.", "Should I paint the wall? Reply `yes` or `no`."

    def test_two_questions_with_the_same_reply_words_are_two(self):
        """The outside reader, 28 Dec 2026: the second yes/no question took the place of the first."""
        both = [("yes / no", "Should I buy the bench?"), ("yes / no", "Should I paint the wall?")]
        self.assertEqual(self.talk(("r", self.BENCH), ("r", self.WALL)), both)
        self.assertEqual(self.talk(("r", f"1. {self.BENCH}\n2. {self.WALL}")), both)
        self.assertEqual(self.talk(("r", self.BENCH), ("r", self.BENCH)), both[:1], "the same question is one")

    def test_a_common_reply_word_never_makes_two_subjects_one(self):
        bars = "1. The bar? Reply `drop bar` or `keep it`.\n2. The logo? Reply `drop logo` or `keep it`."
        self.assertEqual([w for w, _ in self.talk(("r", bars))], ["drop bar / keep it", "drop logo / keep it"])
        self.assertEqual([w for w, _ in self.talk(("r", bars), ("h", "drop bar"))], ["drop logo / keep it"])
        page = lambda name, words="`build` or `skip`": ("r", f"Should I build the {name} page? Reply {words}.")  # noqa: E731
        for turns, left in (((page("export"), page("login")), 2), ((page("export"), ("h", "build"), page("login")), 1),
                            ((page("export", "`build page` or `skip`"), page("login", "`build page` or `skip`")), 2),
                            ((page("export", "`blue frame` or `red frame`"), page("login", "`blue frame` or `red frame`")), 2)):
            self.assertEqual(len(self.talk(*turns)), left, turns)

    def test_the_daily_read_keeps_two_questions_with_the_same_reply_words_apart(self):
        replies = [dict(t=T0 + n, sid="chat", text=f"**Your call:**\n{text}") for n, text in enumerate((self.BENCH, self.WALL))]
        with patch.object(aq, "read", lambda *_: ([], replies)), patch.object(ob, "pr_states", lambda *_a, **_k: {}):
            self.assertEqual(aq.keep(self.root, now=T0 + 60)[0], 2)

    LIST = ("Your part:\n1. **Should I buy the bench?** Reply `bench yes` or `bench no`.\n2. **Should I paint the wall?** Reply `wall yes` or `wall no`.\n"
            "3. **Which hedge do we plant?** Reply `beech` or `holly`.")

    def test_a_remark_beside_a_copy_of_several_questions_closes_none_and_stands_in_each_row(self):
        copy = '<pasted_content id="a1">\n' + self.LIST.replace("`", "").replace("**", "") + '\n</pasted_content id="a1">\n'
        for words in ("Take the evergreen hedge. The rest I will answer tonight.", "This list is too long, make it shorter."):
            self.assertEqual(len(self.talk(("r", self.LIST), ("h", copy + words))), 3, words)
            self.assertEqual({r["perhaps"] for r in self.rows().values()}, {words})
        self.assertEqual([w for w, _ in self.talk(("r", self.LIST), ("h", copy + "holly"))], ["bench yes / bench no", "wall yes / wall no"])

    def test_all_your_picks_counts_without_an_exception_and_for_our_newest_questions_only(self):
        picks = ("r", "1. Which hedge? Reply `beech` (my pick) or `holly`.\n2. When the pump? Reply `pump now` (my pick) or `pump later`.")
        for words, left in (("all your picks", 0), ("ok, all your picks please", 0), ("all your picks except the pump, I need to think about that one", 2),
                            ("I don't agree with all your picks", 2), ("all your picks. The pump I decide tonight", 1), ("all your picks\nexcept the pump", 2)):
            self.assertEqual(len(self.talk(picks, ("h", words))), left, words)
        newer = ("r", "Which paint? Reply `blue paint` (my pick) or `red paint`.")
        self.assertEqual(len(self.talk(picks, ("h", "look at the page first"), newer, ("h", "all your picks"))), 2, "the older ones were not in that reply")

    def test_a_common_word_answers_only_the_one_question_of_our_newest_reply(self):
        later = ("r", "The tests are green. Shall I go on with the report?")
        for turns, left in (((("r", self.BENCH), ("h", "yes")), 0), ((("r", self.BENCH), ("h", "ok yes please")), 0), ((("r", self.BENCH), later, ("h", "yes")), 1),
                            ((("r", self.BENCH + "\n\nShall I go on with the report?"), ("h", "yes")), 1), ((("r", self.BENCH + "\n" + self.WALL), ("h", "yes")), 2),
                            ((("r", self.BENCH), ("r", "The status is ready."), ("h", "no, the table is wrong. Show it again")), 1),
                            ((("r", self.BENCH), ("h", "no, the table is wrong. Show it again")), 1), ((("r", self.BENCH), ("h", "yes\nno")), 1)):
            self.assertEqual(len(self.talk(*turns)), left, turns)

    def test_a_longer_reply_word_counts_only_where_a_sentence_opens_with_it(self):
        pump = ("r", "Should I start the pump? Reply `pump now` or `pump later`.")
        self.assertEqual(len(self.talk(pump, ("h", "The neighbour runs a pump now and it is loud. Look up the noise rules."))), 1)
        self.assertEqual(len(self.talk(pump, ("h", "yes, pump now"))), 0)

    def test_a_close_is_repaired_when_the_question_is_put_again(self):
        again = ("r", "Which hedge? Reply `beech` (my pick) or `holly`.")
        self.assertEqual(len(self.talk(again, ("h", "all your picks"), again)), 0, "the pick stands in the proof")
        self.assertEqual(len(self.talk(again, ("h", "beech"), again)), 0)
        plan = ("r", "Should I cancel the old plan? Reply `do it` or `not now`.")
        self.assertEqual(len(self.talk(("r", "Should I buy the bench? Reply `do it` or `not now`."), ("h", "do it"), plan)), 1)
        self.setUp()
        self.note("Which hedge? Reply `beech` or `holly`.")
        row = self.rows()["beech"]
        for at, (words, state) in enumerate((("the green one", "open"), ("beech", "closed"))):  # closed by hand with his words
            ob.store_add(self.root, dict(t="close", id=row["id"], ts=T0 + 70 + 40 * at, evidence=f"he typed: {words}"))
            self.note("Which hedge? Reply `beech` or `holly`.", T0 + 90 + 40 * at)
            self.assertEqual(self.rows()["beech"]["state"], state, words)

    def test_a_question_that_differs_in_one_detail_is_another_one(self):
        """The second reading, 28 Dec 2026: the question on order 4412 was taken for the answered one on 4411."""
        order = lambda n: ("r", f"Should I refund the customer for order {n} from Monday? Reply `refund it` or `no refund`.")  # noqa: E731
        self.assertEqual(self.talk(order(4411), ("h", "no refund"), order(4412)), [("refund it / no refund", "Should I refund the customer for order 4412 from Monday?")])
        text = lambda which: ("r", f"**#4100:** which {which} text? Reply `short text` or `short text, blue`.")  # noqa: E731
        self.assertEqual(len(self.talk(text("header"), ("r", "**#4100:** which footer text? Reply `short text` or `long text`."))), 2, "one pull request, two questions")
        ask = lambda what, words: ("r", f"{what} Reply {words}.")  # noqa: E731
        for old, new, words, said in (("Should I send it?", "Should I send the invoice to the customer?", "`send mail` or `no mail`", "send mail"),
                                      ("Should I refund the customer?", "Should I refund the customer for order 4412?", "`refund it` or `no refund`", "no refund"),
                                      ("**#4100:** the title: which text?", "**#4100:** the button: which text?", "`short text` or `long text`", "long text")):
            self.assertEqual(len(self.talk(ask(old, words), ("h", said), ask(new, words))), 1, new)
            self.assertEqual(len(self.talk(ask(old, words), ask(new, words))), 2, new)
            self.assertEqual(len(self.talk(ask(new, words), ("h", said), ask(new, words))), 0, new)

    def test_the_daily_read_finds_the_row_of_the_sent_reply(self):
        step = "Should I buy the bench? Reply `{}` (my pick): it comes on Friday, or `{}`: the lawn stays free."
        for words in (("yes", "no"), ("bench yes", "no bench")):
            self.setUp()
            text = "**Your call:**\n1. " + step.format(*words)
            self.note(text)
            replies = [dict(t=T0 + n, sid="chat", text=text) for n in (0, 500)]
            with patch.object(aq, "read", lambda *_: ([], replies)), patch.object(ob, "pr_states", lambda *_a, **_k: {}):
                self.assertEqual(aq.keep(self.root, now=T0 + 600)[0], 0, words)
                ob.store_add(self.root, dict(t="close", id=next(iter(aq.rows(self.root)[0])), ts=T0 + 100, evidence=f"he typed: {words[0]}"))
                self.assertEqual(aq.keep(self.root, now=T0 + 600)[0], 0, "answered, so a repeat opens nothing")

    def test_of_two_open_questions_with_one_reply_word_the_newest_is_answered(self):
        turns = (("r", "Should I buy the bench? Reply `bench yes` or `no bench`."), ("r", "Shall I order it for the garden? Reply `bench yes` or `no bench`."), ("h", "bench yes"))
        self.assertEqual(self.talk(*turns), [("bench yes / no bench", "Should I buy the bench?")])
        self.assertEqual([r["perhaps"] for r in aq.open_rows(self.root)], ["bench yes"])
        order = lambda n: ("r", f"Should I refund the customer for order {n}? Reply `refund it` or `no refund`.")  # noqa: E731
        for words, left in (("refund it", ["4411"]), ("refund it, please", ["4411"]), ("refund it, order 4411 only", ["4411", "4412"])):
            self.assertEqual([q.split()[-1].strip("?") for _, q in self.talk(order(4411), order(4412), ("h", words))], left, words)

    def test_a_remark_that_opens_with_a_reply_word_is_no_answer(self):
        ask = ("r", "Should I make the list? Reply `list 24` or `wait for agent`.")
        for words, left in (("list 24 has the wrong names in it", 1), ("list 24, and tell me when it is out", 0), ("list 24 please", 0)):
            self.assertEqual(len(self.talk(ask, ("h", words))), left, words)
            self.assertEqual([r.get("perhaps") for r in aq.open_rows(self.root)], [words] * left)

    def test_a_question_in_an_ordinary_sentence_is_written_down(self):
        for text in ("The path is your call: `gravel` or `slabs`.", "Tell me `gravel` or `slabs`.", "The path: `gravel` (my pick) or `slabs`.", "Choose `gravel` or `slabs`.",
                     "The path waits for you: `gravel` or `slabs`."):
            self.setUp()
            self.assertEqual(len(self.note(text)), 1, text)

    def test_the_lines_behind_an_ask_say_what_each_reply_does_and_take_no_second_question(self):
        for a, b in (("wall yes", "wall no"), ("yes", "no")):
            self.setUp()
            self.note(f"Should we paint the wall? Reply `{a}` (my pick) or `{b}`.\n\n- `{a}`: it looks new.\n- `{b}`: nothing changes.")
            row, = self.rows().values()
            self.assertEqual((row["question"], row["effects"]), ("Should we paint the wall?", {a: "it looks new", b: "nothing changes"}))
        self.setUp()
        self.note("Should we paint the wall? Reply `yes` or `no`.\nShould we buy the bench?\n- `yes`: it comes on Friday.\n- `no`: the lawn stays free.")
        self.assertEqual({r["question"]: r["effects"] for r in ob.store_state(self.root)[0].values()},
                         {"Should we paint the wall?": {}, "Should we buy the bench?": {"yes": "it comes on Friday", "no": "the lawn stays free"}})

    def test_common_reply_words_in_a_list_are_one_question(self):
        for head in ("Should we buy the bench?", "**Your call**\n\nThe bench in the garden:"):
            self.setUp()
            self.note(f"{head}\n- `yes`: it comes on Friday.\n- `no`: the lawn stays free.")
            self.assertEqual([r["reply_words"] for r in self.rows().values()], [["yes", "no"]], head)
        self.assertEqual(self.note("**Your call**\n\nThe bench:\n- `wait`"), [], "one common word alone asks nothing")

    def test_a_choice_on_a_pull_request_outlives_its_merge_question(self):
        self.note("**#4100:** which text for the bar? Reply `short text` or `long text`.")
        self.note("**#4100:** reply `merge 4100` or `hold 4100`.", T0 + 60)
        self.assertEqual(self.open(), ["short text"], "a bare merge word stands in the row of its pull request")
        self.assertEqual(aq.open_rows(self.root, {"4100": ["short text", "long text"]}), [])
        self.assertEqual(len(aq.open_rows(self.root, {"4100": ["merge 4100", "hold 4100"]})), 1)

    def test_a_line_that_names_its_pull_request_stands_in_the_row_and_closes_nothing(self):
        ask = ("r", "**#4100:** which text for the bar? Reply `short text` or `long text`.")
        for words, stands in (("#4100 the second one, it reads better\nand the lawn is dry", "#4100 the second one, it reads better"),
                              ("take the longer one and merge 4100", "take the longer one and merge 4100"), ("the pump is loud", "")):
            self.assertEqual(len(self.talk(ask, ("h", words))), 1, words)
            self.assertEqual(aq.open_rows(self.root)[0].get("perhaps", ""), stands)
        self.talk(ask, *(("h", f"4100 is on my mind, part {n}") for n in range(5)))
        self.assertEqual(aq.open_rows(self.root)[0]["perhaps"], " / ".join(f"4100 is on my mind, part {n}" for n in (2, 3, 4)), "his newest three")

    def test_one_reply_that_cannot_be_read_stops_no_other(self):
        table = self.status(("No PR", "Which gate?", ["old gate", "new gate"]))[1].partition("Questions just read.")[0]
        double = ("r", f"{table}\n{table}\n{self.BENCH}")
        self.assertEqual(self.talk(double, ("h", "yes"), ("r", "Which hedge? Reply `beech` or `holly`."), ("h", "beech")), [("yes / no", "Should I buy the bench?")])
        note, log = aq.note, self.root / "log.jsonl"
        with patch.object(aq, "note", side_effect=lambda root, sid, text, *rest: note(root, sid, text, *rest) if "odd" not in text else {}["odd"]), \
                patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(log)}):
            self.assertEqual(self.talk(("r", "an odd reply"), ("r", self.WALL)), [("yes / no", "Should I paint the wall?")])
            line, = map(json.loads, log.read_text().splitlines())  # talk() reads the chat twice
            self.assertEqual((line["t"], line["chat"], line["unread"]), ("asks-unread", "chat", 1))
            self.assertNotIn("odd", log.read_text())
            self.talk(("r", "an odd reply"), ("r", "one more odd reply"))
            self.assertEqual([json.loads(r)["unread"] for r in log.read_text().splitlines()], [1, 2])

    def test_one_act_on_one_pull_request_is_one_question_in_any_words(self):
        ask = lambda what, words: ("r", f"{what} Reply {words}.")  # noqa: E731
        twice = (ask("**#4100:** should I close it and plan the short bar?", "`close 4100` or `keep 4100`"), ask("Still open: #4100, the bar with the long text.", "`close 4100` or `keep 4100`"))
        self.assertEqual(len(self.talk(*twice)), 1)
        self.assertEqual(self.talk(*twice, ("h", "close 4100")), [])
        yes = [ask("**#4100:** should I plan the short bar?", "`yes 4100` or `leave 4100`"), ask("**#4100:** may the tests run at night?", "`yes 4100` or `leave 4100`")]
        self.assertEqual([q for _, q in self.talk(*yes, ("h", "yes 4100"))], ["#4100: should I plan the short bar?"], "right behind the second one it answers that")
        self.assertEqual(len(self.talk(*yes, ("r", "Which hedge? Reply `beech` or `holly`."), ("h", "yes 4100"))), 3, "yes to which one? That is no guess to make")
        line, = [r for r in aq.gathered(aq.open_rows(self.root)) if r["prs"]]
        self.assertIn("plan the short bar", " ".join([line["question"], *line["also"]]))
        self.assertIn("tests run at night", " ".join([line["question"], *line["also"]]))

    def test_wordings_of_one_question_share_a_line_and_two_numbers_do_not(self):
        ask = lambda what, words: ("r", f"{what} Reply {words}.")  # noqa: E731
        for asks, words, lines in ((("Should the bot read the bills of the pub now, or after the trip?", "The bills of the pub for Kim?"), "`bills now` or `bills later`", 1),
                                   (("Should I refund the customer for order 4411?", "Should I refund the customer for order 4412?"), "`refund it` or `no refund`", 2),
                                   (("Which text for the title of the page?", "Which text for the button?"), "`short text` or `long text`", 2),
                                   (("Should I end the 5 old loops and the 9 waiting jobs?", "Should I end the 5 old loops and the 9 waiting record jobs now?",
                                     "Should I end the 4 waiting record jobs left?"), "`end them` or `leave them`", 1)):
            self.talk(*(ask(a, words) for a in asks))
            rows, out = aq.open_rows(self.root), aq.gathered(aq.open_rows(self.root))
            self.assertEqual((len(rows), len(out)), (len(asks), lines), asks)
            self.assertEqual(sorted(q for r in out for q in [r["question"], *r.get("also", [])]), sorted(r["question"] for r in rows), "each wording is seen")
        self.talk(("r", "Do these ten notes read right to you? Reply `notes ok`."), ("r", "**#4100:** are the ten reset notes right? Reply `notes ok`."))
        self.assertEqual([r["prs"] for r in aq.gathered(aq.open_rows(self.root))], [["4100"]], "asked once with its pull request and once without")
        self.note("Your part: reply `end them` so I can end the 9 waiting jobs.")
        self.assertIn("so I can end the 9 waiting jobs", " ".join(str(r.get("about")) for r in aq.open_rows(self.root)))

    @staticmethod
    def status(*rows):
        """A sent status: (its first cell, the question, its reply words, our pick)."""
        import pr_status as ps
        line = lambda head, question, words, pick="": f"| {head} | - | **{question}**" + "".join(f"<br>‘{w}’" + (" (my pick)" if w == pick else "") for w in words) + " |"  # noqa: E731
        return ("r", f"**1. Needs you: {len(rows)}**\n\n{ps.GLANCE_HEADERS['needs']}\n|---|---|---|\n" + "\n".join(line(*r) for r in rows) + f"\n\nQuestions just read.\n\n{ps.AGAIN}\n"
                + "\n".join(f"{n}. {r[1]} " + " or ".join(f"‘{w}’" for w in r[2]) for n, r in enumerate(rows, 1)))

    def test_his_answers_to_a_status_count_as_to_any_reply(self):
        bench, wall = (("No PR, asked 20 Dec 10:00", f"Should I {what}?", ["yes", "no"]) for what in ("buy the bench", "paint the wall"))
        asked = (("r", self.BENCH), ("r", "Noted."))
        self.assertEqual(self.talk(*asked, self.status(bench), ("h", "yes")), [])
        self.assertEqual(self.talk(*asked, ("r", self.status(bench)[1].partition("Questions just read.")[2]), ("h", "yes")), [], "the short list alone")
        self.assertEqual(len(self.talk(*asked, ("r", self.WALL), self.status(bench, wall), ("h", "yes"))), 2, "two rows, one word")
        merge = ("[PR #4100 the swing](https://x/pull/4100)", "Merge it now?", ["merge 4100", "hold 4100"])
        self.assertEqual(len(self.talk(*asked, self.status(bench, merge), ("h", "yes"))), 1, "it can mean the merge")
        self.assertEqual(self.talk(*asked, ("r", self.WALL), self.status(bench, wall), ("h", "1 yes\n2 no")), [])

    def test_all_your_picks_after_a_status_answers_every_question_in_it_and_stays(self):
        hedge, pump = "Which hedge? Reply `beech` (my pick) or `holly`.", "When the pump? Reply `pump now` (my pick) or `pump later`."
        shown = self.status(("No PR", "Which hedge?", ["beech", "holly"], "beech"), ("No PR", "When the pump?", ["pump now", "pump later"], "pump now"))
        self.assertEqual(self.talk(("r", hedge), ("r", pump), shown, ("h", "all your picks"), ("r", hedge + "\n" + pump)), [])
        self.assertEqual(sorted(r["evidence"].rpartition(", ")[2] for r in ob.store_rows(self.root) if r.get("t") == "close"), ["our pick: beech", "our pick: pump now"])

    def test_two_answers_on_one_line_answer_both_and_a_doubt_beside_them_answers_none(self):
        for words, left in (("bench yes, wall no", 1), ("bench yes and wall yes", 1), ("bench yes, wall yes, holly", 0), ("holly\nbench no", 1), ("if it is cheap, bench yes, wall yes", 3),
                            ("I am not sure about bench yes, wall yes", 3), ("bench yes, wall no if it rains", 3), ("holly\nlet me think about it first", 3), ("holly\nnever mind, I ask Kim", 3),
                            ("bench yes\nand why is the export page still not working?", 2), ("holly\nWhat is the status of the report?", 2), ("beech, holly and ash are trees", 3)):
            self.assertEqual(len(self.talk(("r", self.LIST), ("h", words))), left, words)

    def test_an_answer_with_more_behind_it_is_marked_and_the_mark_stays(self):
        for words in ("yes, and paint it green", "Yes, buy it", "yes do it"):
            self.assertEqual(len(self.talk(("r", self.BENCH), ("h", words))), 1, words)
            self.assertEqual([r.get("perhaps") for r in aq.open_rows(self.root)], [words])
        self.setUp()
        self.note("Reply `beech` or `holly`.")
        self.say("beech if it is cheap")
        self.note("Which hedge do we plant? Reply `beech` or `holly`.", T0 + 90)
        self.assertEqual([(r["question"], r["perhaps"]) for r in aq.open_rows(self.root)], [("Which hedge do we plant?", "beech if it is cheap")])

    def test_an_older_read_never_opens_what_he_answered_since(self):
        self.note("Reply `beech` or `holly`.")
        stale = aq.Store(self.root)
        self.say("beech")
        self.note("Which hedge do we plant? Reply `beech` or `holly`.", store=stale)
        self.assertEqual(self.open(), [])

    def test_text_that_offers_nothing_is_no_question(self):
        for text in ("I changed the reply words `Save` / `Cancel` in the dialog.", "I pick `Primary Blue` for the header.", "The button now says `Save` or `Close`."):
            self.assertEqual(self.note(text), [], text)
        for text in ("Should it say `Save` or `Close`?", "Reply `Save` or `Close`.", "**Your call:**\n- the button: `Save` or `Close`", "Which text?\n- `Save`: short.\n- `Close`: clear."):
            self.setUp()
            self.assertEqual(len(self.note(text)), 1, text)

    def test_a_question_of_another_machine_is_written_down_here_when_it_is_put_here(self):
        self.note(self.BENCH)
        there = [dict(r, on_machine="box") for r in ob.store_rows(self.root)]
        self.setUp()
        rows = ob.store_rows
        with patch.object(ob, "store_rows", lambda root: there + rows(root)):
            self.assertEqual((aq.open_rows(self.root), aq.elsewhere(self.root)), ([], {"box": 1}))
            self.note(self.BENCH, T0 + 60)
            self.assertEqual(([r["question"] for r in aq.open_rows(self.root)], aq.elsewhere(self.root)), (["Should I buy the bench?"], {}))

    def test_a_row_without_reply_words_is_shown_and_never_raises(self):
        import pr_status
        ob.store_add(self.root, dict(t="open", ts=T0, id="p1", source=aq.SOURCE, owner="simon", session="s", pr="", item="Send the shed key", next="x"))
        self.note(self.REPLY)
        self.say("beech")
        row = next(r for r in aq.gathered(aq.open_rows(self.root)) if r["id"] == "p1")
        self.assertIn("Send the shed key", pr_status.glance_ask(row, pr_status.datetime.now().astimezone(), {})[1])

    def test_a_question_read_error_leaves_the_reply_silent_and_pr_facts_recorded(self):
        import pr_status
        payload = dict(hook_event_name="Stop", session_id="s", cwd=str(self.root), last_assistant_message="| #11 | a |\n| #12 | b |\n| #13 | c |\n")
        with patch.dict(os.environ, {"AGENT_ROLE": "orchestrator", "AGENT_DELEGATED_WORKER": "0"}), patch.object(ob, "_root", lambda *_a, **_k: self.root), \
                patch.object(ob, "needs_driver", return_value=True), patch.object(pr_status, 'record_sent') as facts, \
                patch.object(aq, "note", side_effect=KeyError("reply_words")) as note:
            self.assertEqual(ob.hook(payload), '')
            note.assert_called_once()
            facts.assert_called_once()

    def test_one_question_in_other_words_takes_one_line_and_keeps_each_row(self):
        for n, text in enumerate(("Should I have the 5 old hedges and the 20 dry shrubs pulled out?", "Should I have the 5 forgotten hedges and the 18 dry shrubs pulled out?",
                                  "Should I end the lease of the shed?")):
            self.note(f"{text} Reply `end them` or `leave them`.", T0 + n)
        rows = aq.open_rows(self.root)
        lines = aq.gathered(rows)
        self.assertEqual((len(rows), len(lines)), (3, 2))
        self.assertEqual((lines[1]["question"], lines[1]["also"]), ("Should I have the 5 forgotten hedges and the 18 dry shrubs pulled out?",
                                                                    ["Should I have the 5 old hedges and the 20 dry shrubs pulled out?"]))

    def test_only_the_top_orchestrators_reply_writes_a_question_down(self):
        payload = dict(hook_event_name="Stop", session_id="s", cwd=str(self.root), last_assistant_message="Should I order the bench? Reply `bench yes` or `no bench`.")
        for role, asked in (("worker", []), ("orchestrator", ["bench yes"])):
            with patch.dict(os.environ, {"AGENT_ROLE": role, "AGENT_DELEGATED_WORKER": "0"}), patch.object(ob, "_root", lambda *_a, **_k: self.root):
                ob.hook(payload)
            self.assertEqual(self.open(), asked, role)


if __name__ == "__main__":
    unittest.main()
