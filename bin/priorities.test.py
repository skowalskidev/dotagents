#!/usr/bin/env python3
"""Tests for bin/priorities.py: how his words move rows, what he reads, and which rows lack a fact. No database is asked; the order itself is
tested where it is made, in bin/config_schema_faults.test.py Priorities."""
import argparse
import contextlib
import datetime as dt
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import priorities as pr  # noqa: E402

NOW = dt.datetime(2026, 12, 31, 2, 0, tzinfo=dt.timezone.utc)


def row(ref, **more):
    return dict(dict(id=ref, ref=ref, title=f"the {ref}", profile="own", project="o/r", area="", body="", url=None, member=f"A member gets {ref}.", people=100, usd_week=50, worth="guess",
                     worth_why="made up", hours_left=2, due=None, until=None, waits_for="", after=[], blocks=[], parent=None, place=None, placed_by=None, placed_at=None, spot=None,
                     pick=None, lane=2, usd_hour=25, usd_freed=0, by_when=None, facts_n=1, said_words=None, said_at=None, before=None, over=[], placed_words=None, asks=0), **more)


def some(*refs, **more):
    return pr.joined([[row(ref, facts_n=n, usd_hour=100 - n, **more) for n, ref in enumerate(refs, 1)]])


class Words(unittest.TestCase):
    def after(self, words, rows=None):
        rows, changed = pr.placed(rows or some("#12", "#34", "weekly report", "menu"), words)
        return [r["ref"] for r in rows], rows, changed

    def test_ok_agrees_to_all_of_the_list_as_shown(self):
        refs, rows, changed = self.after("ok")
        self.assertEqual((refs, [(r["place"], r["placed_by"]) for r in rows]), (["#12", "#34", "weekly report", "menu"], [(n, "ok") for n in (1, 2, 3, 4)]))
        self.assertEqual(len(changed), 4)

    def test_his_moves_in_his_words(self):
        for words, wanted in (("reports 2", ["#12", "weekly report", "#34", "menu"]), ("#34 before #12", ["#34", "#12", "weekly report", "menu"]),
                              ("menu 1; 12 after reports", ["menu", "#34", "weekly report", "#12"]), ("ok, menu 2", ["#12", "menu", "#34", "weekly report"]),
                              ("#12 99", ["#34", "weekly report", "menu", "#12"])):
            self.assertEqual(self.after(words)[0], wanted, words)

    def test_a_later_move_changes_its_one_row_and_two_in_one_gap_fit(self):
        rows = self.after("ok")[1]
        for words, wanted in (("menu 2", ["#12", "menu", "#34", "weekly report"]), ("reports 2", ["#12", "weekly report", "menu", "#34"])):
            refs, rows, changed = self.after(words, rows)
            self.assertEqual((refs, len(changed), changed[0]["placed_by"]), (wanted, 1, "move"))
        self.assertEqual(sorted(rows, key=lambda r: r["place"]), rows)

    def test_words_that_fit_none_or_several_change_nothing(self):
        for words, why in (("hotel 2", "no open row"), ("the 2", "several"), ("do the menu", "is no move"), ("menu before menu", "before itself"), ("menu 0", "is no move")):
            with self.assertRaisesRegex(ValueError, why):
                self.after(words)



class Doubles(unittest.TestCase):
    """Two rows that are the same work: what join writes, and what it refuses. The fake database keeps each write."""
    def setUp(self):
        self.rows, self.closed, self.wrote = [], [], []
        for rule in (mock.patch.object(pr, "read", side_effect=lambda *_: pr.joined([[dict(r) for r in self.rows]])), mock.patch.object(pr.db, "query", side_effect=lambda *_: list(self.closed)),
                     mock.patch.object(pr.db, "login_for", return_value="x"), mock.patch.object(pr, "call", side_effect=lambda _, what, said: self.wrote.append((what, said))),
                     mock.patch.object(pr, "safe", side_effect=lambda text, _: text)):
            rule.start()
            self.addCleanup(rule.stop)

    def his(self, ref, place, by="ok", **more):
        return row(ref, place=place, placed_by=by, placed_words=f"words {place}", spot=place, said=None, **more)

    def places(self):
        return [(*[(p["id"], p["place"], p["by"]) for p in pr.json.loads(said["rows"])], said["words"]) for what, said in self.wrote if what == "task_place"]

    def ends(self):
        return [said["ref"] for what, said in self.wrote if what == "task_set" and "status" in said["facts"]]

    def join(self, double="old offer", stays=("#12",)):
        return pr.join(".", double, list(stays), "one refusal")

    def test_the_better_place_goes_to_the_row_that_stays_with_his_mark_and_the_words_of_both(self):
        self.rows = [self.his("old offer", 3, "move"), self.his("#12", 9)]
        said = self.join()
        self.assertEqual(self.places(), [(("#12", 3, "move"), "words 3 [the place of its double old offer: one refusal] [its own place was 9: words 9]")])
        self.assertEqual(self.ends(), ["old offer"])
        self.assertIn("with his place of old offer", said)

    def test_a_row_that_stands_better_or_a_double_without_his_place_moves_nothing(self):
        for rows in ([self.his("old offer", 9), self.his("#12", 3)], [row("old offer", placed_by="lead", place=1, said=None), self.his("#12", 3)],
                     [self.his("old offer", 3), self.his("#12", 9, "move")]):
            self.rows, self.wrote = rows, []
            self.join()
            self.assertEqual((self.places(), self.ends()), ([], ["old offer"]))

    def test_a_row_without_his_place_that_stood_by_the_doubles_keeps_it(self):
        self.rows = [self.his("old offer", 3), row("#12", spot=3, said=None)]
        self.join()
        self.assertEqual([p[0] for p in self.places()], [("#12", 3, "ok")])

    def test_one_closed_before_counts_only_for_the_row_its_closing_names_and_not_over_a_newer_place(self):
        self.rows = [self.his("#12", 9), self.his("#123", 9)]
        self.closed = [dict(id="old offer", ref="old offer", title="old offer", project="o/r", place=3, placed_by="ok", placed_words="words 3", said=None, outcome="Same work as #123.", newer=[])]
        with self.assertRaisesRegex(ValueError, "not closed as a double of #12:"):
            self.join()
        self.closed[0]["newer"] = ["#123"]
        with self.assertRaisesRegex(ValueError, "newer place stands"):
            self.join(stays=["#123"])
        self.assertEqual(self.wrote, [])
        self.closed[0]["newer"] = []
        self.join(stays=["#123"])
        self.assertEqual(([p[0] for p in self.places()], self.ends()), ([("#123", 3, "ok")], []))

    def test_a_double_is_named_whole_and_is_another_row(self):
        self.rows = [self.his("old offer", 3), self.his("#12", 9)]
        for double, why in (("offer", "no open row and no closed double"), ("#12", "another row that stays")):
            with self.assertRaisesRegex(ValueError, why):
                self.join(double)
        with self.assertRaisesRegex(ValueError, "--why"):
            pr.join(".", "old offer", ["#12"], "")
        self.assertEqual(self.wrote, [])


class WhatHeTypes(unittest.TestCase):
    """The rows as bin/obligations.py writes them; the list and the database are this test's own."""
    def setUp(self):
        import obligations
        self.ob, folder = obligations, tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.at, self.list, self.top, self.told = Path(folder.name).resolve() / "shop", time.time() - 2000, [], None, []
        self.root.mkdir()
        for rule in (mock.patch.dict(os.environ, CONFIG_DB_STATE=folder.name + "/db", AGENT_MACHINE_REGISTRY=folder.name + "/machines.json"), mock.patch.object(pr, "has_it", return_value=False), mock.patch.object(pr, "READ_SINCE", 0, create=True),
                     mock.patch.object(pr.db, "profile_here", return_value="own"), mock.patch.object(pr.db, "login_for", return_value="x"), mock.patch.object(pr.db, "query", side_effect=lambda _, __, sql: {i: "said" for i in re.findall(r"\('([^']+)', 's'", sql)}),
                     mock.patch("record_sync.project", return_value="o/r"), mock.patch("overview_live.kept", side_effect=lambda text, *_: text), mock.patch.object(obligations, "store_roots", return_value=[self.root]), mock.patch.object(obligations, "config_repo", return_value=True),
                     mock.patch.object(pr, "read", side_effect=lambda *_: list(self.list)), mock.patch.object(pr, "call", side_effect=self.call)):
            rule.start()
            self.addCleanup(rule.stop)

    def call(self, _, what, said):
        facts = pr.json.loads(said.get("facts") or "{}")
        if what == "task_place":
            self.top = pr.json.loads(said["rows"])[0]["id"]
        elif "title" in facts:
            self.list.append(row(said["ref"], title=facts["title"], waits_for=facts.get("waits_for", ""), n=len(self.list) + 1))
        elif "status" in facts:
            self.list = [r for r in self.list if r["ref"] != said["ref"]]
        elif "waits_for" in facts:
            next(r for r in self.list if r["ref"] == said["ref"])["waits_for"] = facts["waits_for"]

    def types(self, after, text, *does, first=False, read=True, prs=(), kind="do"):
        ident = self.ob.write_message(self.root, "s", self.at + after, text)
        if read:
            self.ob.write_parts(self.root, ident, [dict(quote=text, ask=text, type=kind, prs=list(prs), does=list(does), first=first)])
        return ident + "-1"

    def lines(self, now=None):
        self.told.clear()
        pr.remind(self.root, lambda _, text: self.told.append(text), now)
        return [line[2:] for text in self.told for line in text.split("\n") if line.startswith("- ")]

    def test_only_plain_work_gets_a_command_and_the_rest_waits_for_its_lead(self):
        for n, (text, does) in enumerate((("pay the invoice", "pays"), ("send this to Ann", "writes"), ("delete the old accounts", "deletes"), ("give Ann access to the repo", "access"), ("rotate the api key", "access"),
                                          ("refund the last customer", "pays"), ("push it live", "live"), ("squash #12 into main", "merges"))):
            self.assertIsNone(self.ob.typed_words(self.types(n, text, does, "work")), text)
        login = self.types(20, "fix the login page", "work")
        pr.enlist(self.root)
        self.assertEqual(([(r["title"], r["waits_for"]) for r in self.list], self.ob.typed_words(login)), ([
            ("pay the invoice", "its lead: a payment needs your yes"), ("send this to Ann", "its lead: a message to people needs your yes"), ("delete the old accounts", "its lead: a deletion needs your yes"),
            ("give Ann access to the repo", "its lead: access needs your yes"), ("rotate the api key", "its lead: access needs your yes"), ("refund the last customer", "its lead: a payment needs your yes"),
            ("push it live", "its lead: a step in production needs your yes"), ("squash #12 into main", "its lead: a merge needs your yes"), ("fix the login page", pr.NOBODY)], "fix the login page"))
        lines = self.lines()
        self.assertEqual((len(lines), [line for line in lines if "park --state" in line]), (9, lines[8:]))
        self.assertIn(login, lines[8])

    def test_three_asks_in_one_message_give_three_rows_and_the_message_to_people_has_no_command(self):
        """31 Dec 2026: the third of three got no row, so to its lead it looked lost."""
        text = "set the new machine up once, make that the default, then update the message you sent to Ann"
        ident, parts = self.ob.write_message(self.root, "s", self.at, text), text.split(", ")
        self.ob.write_parts(self.root, ident, [dict(quote=q, ask=q, type="do", prs=[], does=does) for q, does in zip(parts, (["work"], ["work"], ["work", "writes", "others"]))])
        pr.enlist(self.root)
        self.assertEqual([r["waits_for"] for r in self.list], [pr.NOBODY, pr.NOBODY, "its lead: a message to people needs your yes"])
        self.assertEqual((["--typed" in line for line in self.lines()], self.ob.typed_words(ident + "-3")), ([True, True, False], None))
        self.assertEqual(pr.shortly(dict(self.list[2], usd_week=0, hours_left=None), NOW), "No sales effect. Waits for its lead: a message to people needs your yes.")

    def looks(self, small, sure=lambda ref: True, room=True, after=0, seen=None):
        """One look at the list: (what it says, the questions it asked, the queue afterwards)."""
        import machine_allocator
        import worker_launch
        asked = []
        def model(rules, text, tier):
            asked.append(tier)
            refs = pr.re.findall(r"^=== (.+)$", text, pr.re.M)
            if tier == "verifier":
                return {"rows": [dict(ref=ref, free=sure(ref), why="a chat has it") for ref in refs]}, {"tokens": 5}
            return small if small is None or "rows" in small else {"rows": [dict(ref=ref, **small[ref]) for ref in refs if ref in small]}, {"tokens": 7}
        with mock.patch.dict(os.environ, HOME=str(self.root.parent)), mock.patch.object(pr, "room", return_value=room), mock.patch.object(pr, "around", return_value=({"t7": "the blue menu"}, [])), \
                mock.patch.object(pr, "a_builder", return_value=False), mock.patch.object(self.ob, "config_repo", return_value=False), mock.patch.object(worker_launch, "choose", return_value=(["anthropic"], "", "")), \
                mock.patch.object(worker_launch, "repo_boundary", return_value="work"), mock.patch("record_sync.private", side_effect=lambda text, _: "secret" in text), contextlib.redirect_stdout(None):
            said = pr.judge(self.root, time.time() + after, model)
            return said, asked, machine_allocator.read_parked()

    def test_a_look_starts_only_what_is_free_and_only_once(self):
        """31 Dec 2026: 174 open rows, 4 of them free to start, and a machine 82 % idle, because the queue took in pull requests and promises alone."""
        ids = [self.types(n, text, "work") for n, text in enumerate(("add the export button", "add an export button", "show the prices of Ann", "make the menu blue", "write the page about fees"))]
        pay = self.types(9, "pay the invoice", "pays")
        self.types(1500, "just typed", "work")
        pr.enlist(self.root)
        self.list.append(row("weekly report", waits_for="after 5 January"))
        done, twin, word, held, free = refs = ["ob " + i for i in ids]
        brief = "Write the page about the fees and its test; stop before the merge."
        says = {done: dict(verdict="done", why="merged in #7"), twin: dict(verdict="double", why=done), word: dict(verdict="word", why="which prices?"), held: dict(verdict="start", why="free", brief=brief),
                free: dict(verdict="start", why="nobody has it", brief=brief)}
        self.assertEqual(self.looks(says, room=False), ("", [], []), "no room, no question")
        self.assertEqual(self.looks(None, after=1000)[1:], (["mechanic"], []), "no usable answer starts nothing")
        self.assertEqual({r["waits_for"] for r in self.list if r["ref"] in refs}, {pr.NOBODY})
        said, asked, queue = self.looks(says, lambda ref: ref == free, after=2000)
        self.assertEqual((said, asked, [(q["typed"], q["state"], q["priority"]) for q in queue]), ("5 judged, 1 handed out", ["mechanic", "verifier"], [(ids[4], "queued", "normal")]))
        text = Path(pr.re.search(r"Read (\S+) whole", queue[0]["brief"])[1]).read_text()
        self.assertTrue(brief in text and "write the page about fees" in text and text.startswith(pr.FIRST), text)
        waits = {r["ref"]: r["waits_for"] for r in self.list}
        self.assertEqual([waits[ref] for ref in (done, twin, word, held)], ["looks done: merged in #7", f"the same work as another: {done}", "needs a word: which prices?", "needs a word: its lead: a chat has it"])
        self.assertEqual((waits[free][:10], waits["ob " + pay], waits["weekly report"]), ("handed out", "its lead: a payment needs your yes", "after 5 January"))
        self.assertEqual(self.looks(says, after=2100)[1], [], "too soon")
        self.assertEqual(self.looks(says, after=19000)[1:], ([], queue), "a verdict stands until its row changes, and one it said nothing of is its lead's")
        self.list[0]["title"] = "add the export button, and one for all"
        self.assertEqual(self.looks(says, after=29000)[1:], (["mechanic"], queue))

    def test_a_full_queue_and_an_old_ask_start_nothing(self):
        import machine_allocator
        old = self.types(-8 * 86400, "write the page about fees", "work")
        pr.enlist(self.root)
        says = {"ob " + old: dict(verdict="start", why="free", brief="Write the page about the fees and its test; stop there.")}
        machine_allocator._write_rows(machine_allocator.parked_path(), [dict(label=f"job {n}", state="queued") for n in range(pr.QUEUED_MAX)])
        self.assertEqual(self.looks(says)[1], [])
        machine_allocator._write_rows(machine_allocator.parked_path(), [])
        self.assertEqual(self.looks(says, after=1000)[1:], (["mechanic"], []))
        self.assertIn("asked over a week ago", self.list[0]["waits_for"])

    def test_the_lead_of_a_project_hears_the_verdict_and_the_command_only_when_no_look_came(self):
        ident = self.types(0, "add the export button", "work")
        pr.enlist(self.root)
        with mock.patch.object(self.ob, "config_repo", return_value=False):
            self.assertEqual(self.lines(), [], "the look has it")
            self.assertIn("--typed " + ident, self.lines(time.time() + 7200)[0])
            pr.note(self.root, "told").unlink()
            self.list[0]["waits_for"] = "looks done: merged in #7"
            self.assertEqual([line.split(") ", 1)[1] for line in self.lines()], ["The look at the list says: looks done: merged in #7."])
            self.assertEqual(self.lines(), [], "once")

    def test_what_its_lead_judges_goes_on_top_when_he_says_so_and_is_what_this_means(self):
        ann = self.types(0, "text Ann first", "writes", first=True)
        pr.enlist(self.root)
        self.assertEqual(self.top, "ob " + ann)
        self.types(5, "fix the login page", "work")
        bob = self.types(10, "text Bob the news", "writes")
        self.types(20, "this first", first=True)
        pr.enlist(self.root)
        self.assertEqual(self.top, "ob " + bob)

    def test_a_send_nobody_confirmed_counts_as_told(self):
        self.types(0, "fix the login page", "work")
        send = mock.Mock(side_effect=SystemExit(4))
        for _ in range(3):
            pr.remind(self.root, send)
        self.assertEqual(send.call_count, 1)

    def test_this_first_waits_until_the_message_before_it_is_read(self):
        self.types(1900, "add a dark theme", "work")
        login = self.types(1980, "fix the login page", read=False)
        this = self.types(1985, "this first", first=True)
        pr.enlist(self.root)
        self.assertEqual((self.top, [line.split(". ")[0] for line in self.lines(time.time() + 1000)]), (None, ["1 of the list: add a dark theme", "fix the login page", "this first"]))
        self.ob.write_parts(self.root, login[:-2], [dict(quote="fix the login page", ask="fix the login page", type="do", prs=[], does=["work"])])
        pr.enlist(self.root)
        self.assertEqual(self.top, "ob " + login)
        self.assertNotIn(this, "".join(self.lines(time.time() + 2 * pr.AGAIN_S)))

    def test_an_old_message_nobody_read_holds_up_no_first(self):
        self.types(0, "mend the page", read=False)
        theme = self.types(100, "add a dark theme", "work")
        self.types(110, "this first", first=True)
        pr.enlist(self.root)
        self.assertEqual(self.top, "ob " + theme)
        self.list.append(row("#12"))
        self.types(1980, "mend the footer", read=False)
        self.types(1985, "#12 first", first=True, prs=[12])
        pr.enlist(self.root)
        self.assertEqual(self.top, "#12", "he names it, so nothing is unclear")
        self.types(1200, "mend the header", read=False)
        self.types(1210, "this first", first=True)
        pr.enlist(self.root)
        self.assertEqual(self.top, "#12", "what he typed just before was never read: its lead says what goes first")

    def test_only_what_he_typed_since_this_runs_is_told_as_unread(self):
        for at, told in ((self.at + 5, 1), (self.at + 15, 0)):
            with mock.patch.object(pr, "READ_SINCE", at):
                pr.note(self.root, "told").unlink(missing_ok=True)
                self.types(10, "mend the page", read=False)
                self.assertEqual(len(self.lines()), told)

    def test_work_that_looks_like_a_question_or_stands_beside_a_move_reaches_the_lead(self):
        self.list = [row("#12")]
        slow = self.types(0, "check why the signup is slow", "work", kind="question")
        self.types(1, "is the page live?", "unclear", kind="question")
        menu = self.types(2, "#12 needs a nicer menu somehow, top priority", "work", "unclear", first=True, prs=[12])
        self.types(3, "#12 first", first=True, prs=[12])
        pr.enlist(self.root)
        lines = self.lines()
        self.assertEqual((self.top, [any(ident in line and "Is it work" in line for line in lines) for ident in (slow, menu)], len(self.lines(time.time() + 2 * pr.AGAIN_S))), ("#12", [True, True], 2))
        self.assertEqual([r["ref"] for r in self.list], ["#12", "ob " + menu], "a question has no row")

    def test_the_lead_hears_without_the_database(self):
        login = self.types(0, "fix the login page", "work")
        with mock.patch.object(pr, "read", side_effect=pr.db.Away("down")):
            self.assertEqual(pr.remind(self.root, lambda _, text: self.told.append(text), ask=False), "1 not handed out")
        self.assertIn("--typed " + login, self.told[0])

    def test_what_fits_nothing_or_two_and_what_nobody_read_goes_to_the_lead(self):
        self.list = [row("red menu"), row("blue menu")]
        wanted = {self.types(0, "the menu first", "unclear", "work", first=True): "What goes first?", self.types(1, "the footer first", "unclear", first=True): "What goes first?",
                  self.types(2, "mend the page", read=False)[:-2]: "Nobody read it yet"}
        pr.enlist(self.root)
        lines = self.lines()
        self.assertEqual((self.top, len(lines), [any(ident in line and why in line for line in lines) for ident, why in wanted.items()]), (None, 3, [True] * 3))

    def test_his_messages_are_asked_for_in_one_question_and_not_at_every_pass(self):
        """31 Dec 2026: one question for each waiting row at each pass was most of a day of database traffic."""
        rows, there, asked = [self.types(n * 5, f"make the page {n}", "work") for n in range(3)], {}, []
        state = lambda: sorted(v for k, v in pr.json.loads(pr.note(self.root, "json").read_text()).items() if k)  # noqa: E731
        passes = lambda: [pr.enlist(self.root) for _ in range(3)]  # noqa: E731
        with mock.patch.object(pr.db, "query", side_effect=lambda _, __, sql: asked.append(sql) or {i: there[i] for i in there if i in sql}):
            passes()
            self.assertEqual((len(asked), len(self.list), state()), (1, 3, ["no words yet"] * 3))
            there.update({row: "fact" for row in rows})
            (pr.db.waiting_room("_all").parent / "facts").mkdir(parents=True, exist_ok=True)  # a chat wrote facts
            passes()
            self.assertEqual(len(asked), 1, "not before they can have arrived")
            os.utime(pr.note(self.root, "said"), (time.time() - pr.SENT_S,) * 2)
            passes()
        self.assertEqual((len(asked), state()), (2, ["listed"] * 3))

    def test_the_pass_that_reads_his_asks_leaves_their_number_by_pull_request(self):
        pages = [self.types(n * 90, f"make the page {n}", "work") for n in range(2)]
        for ident, prs in zip(pages, ("#12", "#12 #34")):
            self.ob.append_locked(str(self.root), dict(t="block", id=ident, ts=self.at + 200, evidence="", reason=f"Built. Carried by PR {prs}, row p1."))
        pr.enlist(self.root)
        self.assertEqual(pr.asked(), {("o/r", "#12"): 2, ("o/r", "#34"): 1})
        with mock.patch.object(self.ob, "store_state", side_effect=AssertionError("read again")):
            self.assertEqual((pr.enlist(self.root), pr.asked()[("o/r", "#12")]), ("", 2))
        # What he sees of a row: its lead wrote a step, or its pull request has ended, so somebody has it.
        mine = self.types(300, "make page 3 about #77", "work")
        built = {"project": "o/r", "ref": f"ob {pages[0]}", "parent": None, "waits_for": pr.NOBODY}
        other, merged = {**built, "ref": f"ob {mine}"}, {**built, "ref": f"ob {mine}", "parent": "#77"}
        has, none, ended, opened = (pr.in_work([one, *more])[0] for one, more in ((built, []), (other, []), (merged, []), (merged, [{**built, "ref": "#77", "waits_for": "x"}])))
        self.assertEqual((has["step"], has["waits_for"]), ("in work: Built. Carried by PR #12, row p1.", ""))
        self.assertEqual((none, opened), (other, merged), "nobody has it")
        self.assertIn("#77 is merged or closed", ended["step"])

    def test_the_same_words_twice_give_one_command_and_name_their_twin(self):
        one, two = self.types(0, "fix the login page", "work"), self.types(90, "Fix the login page", "work")
        first, second = self.lines()
        self.assertEqual(("--typed " + one in first, "park" in second, f"({two}) The same words as {one}" in second), (True, False, True))

    def test_a_task_that_ended_elsewhere_leaves_and_one_pass_runs_at_a_time(self):
        login = self.types(0, "fix the login page", "work")
        done = pr.note(self.root, "json")
        with pr.db.one_sender(done.parent, done.stem):
            self.assertEqual((pr.enlist(self.root), self.list), ("", []))
        pr.enlist(self.root)
        store = self.root / self.ob.STORE
        was = store.stat()
        self.ob.append_locked(str(self.root), dict(t="close", id=login, ts=time.time(), evidence="merged", shows="there"))
        os.utime(store, ns=(was.st_atime_ns, was.st_mtime_ns))  # as when the line came from another machine
        pr.enlist(self.root)
        self.assertEqual(self.list, [])

    def test_a_queued_row_without_a_project_holds_up_no_other(self):
        folders = [self.root / name for name in ("lost", "good")]
        for folder in folders:
            folder.mkdir()
        with mock.patch("record_sync.project", side_effect=[ValueError("no origin"), "o/r"]):
            by, lost = pr.homes([dict(label=f.name, cwd=str(f)) for f in folders])
        self.assertEqual((list(by), lost), ([("own", "o/r")], ["lost"]))


class Reads(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name) / "db"
        own = mock.patch.dict(os.environ, CONFIG_DB_STATE=str(self.state))
        own.start()
        self.addCleanup(own.stop)

    def test_reading_the_list_makes_no_folder_and_without_one_nothing_waits(self):
        """31 Dec 2026: a look at the list made the folder of the asks in the machine's live state, from a test too."""
        with mock.patch.object(pr.overview, "profiles_for", return_value=["own"]), mock.patch.object(pr.db, "login_for"), mock.patch.object(pr.db, "if_changed", return_value=[[1], row("#12")]):
            self.assertEqual(([r["asks"] for r in pr.read(".")], self.state.exists()), ([0], False))

    def test_he_never_sees_our_id_of_his_words(self):
        """31 Dec 2026: a row the lead had named with --title still showed "ob work-ask-..." on his phone."""
        long = "Fix the setup, so that the next machine is done in one go; then nobody has to do anything by hand again."
        lists = [[row("ob w-1", title=long, member="", blocks=["ob w-2"]), row("ob w-2", title="Add a dark theme.", member="Dark pages at night.", after=["ob w-1", "ob w-9"], parent="ob w-1", place=2, placed_by="ok"), row("#12", blocks=["ob w-1"])]]
        with mock.patch.object(pr.overview, "profiles_for", return_value=["own"]), mock.patch.object(pr.db, "login_for"), mock.patch.object(pr.db, "if_changed", return_value=[[1, 2, 3], *lists[0]]), mock.patch.object(pr, "call", return_value=[]), \
             mock.patch.object(pr.db, "profile_here", return_value="own"), mock.patch("record_sync.private", return_value=False):
            rows = pr.read(".")
            said = [pr.reply(rows, NOW), pr.page(rows, NOW), pr.set_facts(".", "ob w-1", {"title": "x"}), pr.set_facts(".", "ob w-1", {"status": "done"}), pr.order(".", "ok")]
            for words in ("dark 1; dark 1", "nothing 2"):
                with contextlib.suppress(ValueError):
                    pr.order(".", words)
            with self.assertRaises(ValueError) as several:
                pr.find(rows, "ob")
            with mock.patch.object(pr, "call") as wrote:
                pr.set_facts(".", pr.name(rows[0]), {"parent": pr.name(rows[1]), "blocked_by": ["#12", pr.name(rows[1])]})
            self.assertEqual((wrote.call_args[0][2]["ref"], pr.json.loads(wrote.call_args[0][2]["facts"])), (rows[0]["ref"], {"parent": rows[1]["ref"], "blocked_by": ["#12", rows[1]["ref"]]}), "the printed name is enough")
        for text in (*said, str(several.exception)):
            self.assertNotIn("ob w-", text)
        one = {r["ref"]: r for r in rows}["ob w-1"]
        self.assertEqual((pr.name(one), pr.line(one, NOW).split("\n")[0]), ("Fix the setup so that the next machine is done in one go\u2026", f"{one['n']}. `Fix the setup so that the next machine is done in one go\u2026`"))
        self.assertIn("then nobody has to do anything by hand again", said[1])
        self.assertEqual([r["ref"] for r, *_ in pr.moves(rows, f"{pr.name(one)} 2")], ["ob w-1"], "the name we show is one he can type back")
        for title in ("Look at #12 (the menu): is it live?", "Read the numbers before the launch", "Check `the page` and then the menu, please"):
            rows = pr.joined([[row("ob w-3", title=title), row("ob w-4", title="Look at the menu before the launch, then the page"), row("#12", member="A menu.")]])
            self.assertEqual([(r["ref"], how, to) for r, how, to in pr.moves(rows, f"`{pr.name(next(r for r in rows if r['ref'] == 'ob w-3'))}` 2")], [("ob w-3", "to", 2)], title)
        self.assertIn("`Add a dark theme` Dark pages at night.", said[0])

    def test_a_pasted_message_moves_no_place(self):
        import obligations
        with mock.patch.object(pr, "read", return_value=some("#12", "menu")), mock.patch.object(pr, "call") as wrote, mock.patch.object(pr, "placed", return_value=([], [])):
            with self.assertRaisesRegex(ValueError, "moves no place"):
                pr.order(".", obligations.DICTATED + "menu 1")
            wrote.assert_not_called()
        with mock.patch.object(pr.db, "query", return_value=[{"id": "u"}]) as asked, mock.patch.object(pr.db, "login_for", return_value="x"):
            pr.message("own", "menu 1")
        self.assertIn(f"not starts_with(words, '{obligations.DICTATED}')", asked.call_args[0][2], "nor does it stand behind a lead's --said")

    def test_two_databases_make_one_list_and_each_keeps_its_order(self):
        rows = pr.joined([[row("a", usd_hour=9, facts_n=1), row("b", usd_hour=2, facts_n=2)], [row("c", usd_hour=5, facts_n=1), row("d", lane=2, usd_hour=1, facts_n=2)]])
        self.assertEqual([(r["n"], r["ref"]) for r in rows], [(1, "a"), (2, "c"), (3, "b"), (4, "d")])
        ours = [row(f"f{n}", area=pr.FAULTS, usd_hour=0, usd_week=None, facts_n=n) for n in (1, 2)]
        rows = pr.joined([ours, [row("seen", usd_hour=0, usd_week=0, facts_n=1), row("empty", usd_hour=0, usd_week=None, facts_n=2)]])
        self.assertEqual([r["ref"] for r in rows], ["seen", "empty", "f1", "f2"], "faults of our own never stand between his work")

    def test_the_small_call_names_every_place_and_stands_while_the_database_is_away(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, CONFIG_DB_STATE=home), mock.patch.object(pr.overview, "profiles_for", return_value=["own"]):
            with mock.patch.object(pr, "read", return_value=some("#12", "menu")):
                self.assertEqual(pr.ranks(), {"o/r": {"#12": 1, "menu": 2}})
            with mock.patch.object(pr, "read", return_value=[dict(row("ob w-1", title="Add a dark theme"), n=1)]):
                self.assertEqual(pr.ranks(fresh_s=0), {"o/r": {"ob w-1": 1}}, "the queue finds its place by the id")
            with mock.patch.object(pr, "read", return_value=some("#12", "menu")):
                pr.ranks(fresh_s=0)
            with mock.patch.object(pr, "read", side_effect=pr.db.Away("gone")) as asked:
                self.assertEqual(pr.ranks()["o/r"]["menu"], 2)
                asked.assert_not_called()
                self.assertEqual(pr.ranks(fresh_s=0)["o/r"]["menu"], 2)
                self.assertEqual((pr.ranks()["o/r"]["menu"], asked.call_count), (2, 1), "a database that is away is asked once a minute, not at each start")
            with mock.patch.object(pr.db, "query", return_value=[]), mock.patch.object(pr.db, "login_for", return_value="ann"):
                pr.call("own", "task_place", {"rows": "[]", "words": "ok"})
            with mock.patch.object(pr, "read", return_value=some("menu", "#12")):
                self.assertEqual(pr.ranks()["o/r"], {"menu": 1, "#12": 2}, "a new order is read at once")

    def test_each_line_has_its_place_its_reason_and_an_honest_number(self):
        text = pr.reply(some("#12", "menu"), NOW, page="/p.html")
        self.assertIn("1. `#12` A member gets #12.\n   $50 a week, $0.50 per user (guess). 2 h left.", text)
        self.assertIn("(/p.html)", text)
        self.assertNotIn("lack a fact", text)
        self.assertIn("**No sales effect** (measured: read there)", pr.reason(row("x", n=1, usd_week=0, worth="measured", worth_why="read there."), NOW))
        full = pr.reason(row("x", n=1, usd_freed=300, blocks=["#9"], after=["#8"], due="2026-12-31T05:00:00+00:00", waits_for="his answer", placed_by="move"), NOW)
        for part in ("$300 a week waits for it", "Holds up #9.", "Comes after #8.", "must be out by 12:00.", "Waits for your answer. You put it here."):
            self.assertIn(part, full)
        self.assertIn("Your choice: Which one? ", pr.reason(row("x", waits_for="Which one?", pick="his", after=["#8"], placed_by="move"), NOW))

    def test_on_the_phone_a_row_is_two_short_lines(self):
        long = row("x", n=3, member="One clear table of the plans. " * 9, due="2026-12-31T01:00:00+00:00", placed_by="lead", placed_words="he asked for it tonight, when we get to it", waits_for="his merge word")
        what, why = pr.line(long, NOW).split("\n   ")
        self.assertLessEqual((len(what) <= 3 + 4 + pr.REASON, len(why) <= pr.REASON), (True, True), (what, why))
        self.assertTrue(what.endswith("\u2026") and what.count("\n") == 0)
        self.assertIn("Overdue since 08:00. The lead put it here: he asked", why)
        self.assertNotIn("You put it here", why)
        self.assertEqual(pr.shortly(row("x", waits_for="his merge word", placed_by="move", hours_left=1.5, usd_week=0), NOW), "No sales effect. You put it here. Waits for your merge word. 1.5 h left.")
        self.assertEqual(pr.shortly(row("x", usd_week=None, hours_left=None), NOW), "Its number is missing.")

    def test_a_pull_request_says_how_many_of_his_messages_hang_on_it(self):
        long = dict(usd_week=0, member="One clear table.", due="2026-12-31T01:00:00+00:00", placed_by="lead", placed_words="he asked for it tonight, when we get to it, before the other two")
        self.assertEqual(pr.shortly(row("#12", asks=3, waits_for="his merge word", usd_week=0), NOW), "No sales effect. Waits for your merge word. 2 h left. 3 of your messages still open.")
        self.assertEqual(pr.shortly(row("#12", asks=20, **long), NOW), pr.shortly(row("#12", **long), NOW) + " 20 of your messages still open.")
        self.assertIn("1 of your messages still open.", pr.reason(row("#12", asks=1), NOW))
        self.assertNotIn("still open", pr.shortly(row("#12"), NOW) + pr.reason(row("#12"), NOW))

    def test_what_nobody_has_says_so(self):
        free = row("ob w-1", usd_week=None, hours_left=None, waits_for=pr.NOBODY)
        self.assertEqual(pr.shortly(free, NOW), "Its number is missing. Not handed out yet.")
        self.assertIn("Not handed out yet.", pr.reason(free, NOW))

    def test_who_has_what_he_typed(self):
        import agent_roles
        import obligations
        ask = dict(id="w-1", source="request", next=obligations.TYPED_NEXT, owner="t9")
        for role, alive, has in (("orchestrator", True, False), ("sub-orchestrator", True, False), ("", True, True), ("worker", True, True), ("", False, False), ("", None, True)):
            with mock.patch.object(agent_roles, "role_of", return_value=role), mock.patch.object(obligations, "owner_alive", return_value=alive), mock.patch.object(obligations, "live_terminals", return_value=[]):
                self.assertEqual(pr.has_it(ask, [], {}), has, (role, alive))
        lead = dict(ask, owner="orchestrator")
        self.assertEqual([pr.has_it(lead, [], {}), pr.has_it(lead, [{"typed": "w-1"}], {}), pr.has_it(dict(lead, next="t4 builds it"), [], {})], [False, True, True])

    def test_a_wait_for_something_that_ended_is_gone(self):
        for said, left in (("#7 and red browser checks", "red browser checks"), ("#7", ""), ("#7, #8 and the review.", "#8 and the review"), ("last buttons, then the walk", "last buttons, then the walk"),
                           ("#7 after #8", "#7 after #8")):
            self.assertEqual(pr.waits(row("x", waits_for=said, over=["#7"])), left, said)

    def test_a_leads_place_names_its_reason_and_goes_above_no_move_of_his(self):
        rows = some("a", "b", "menu", "c")
        moved = pr.joined([[row("top", placed_by="move", place=1, spot=1), *[dict(r) for r in rows]]])
        with mock.patch.object(pr, "read", return_value=moved), mock.patch.object(pr, "call") as sent, mock.patch.object(pr, "safe", side_effect=lambda t, _: t):
            for target, goal in (("b", "b"), ("1", "a"), ("2", "a"), ("4", "c"), ("top", "a")):
                pr.put(".", "menu", target, "asked for tonight")
                self.assertEqual(pr.json.loads(sent.call_args[0][2]["rows"]), [{"id": "menu", "place": 1, "by": "lead", "before": goal}], target)
            for ref, why, said in (("menu", "", "--why"), ("top", "x", "has his place")):
                with self.assertRaisesRegex(ValueError, said):
                    pr.put(".", ref, "b", why)

    def test_a_leads_row_goes_with_its_neighbour_through_two_databases(self):
        own = [row("a", usd_hour=9, facts_n=1), row("led", usd_hour=0, facts_n=3, before="b", placed_by="lead", place=1), row("b", usd_hour=2, facts_n=2)]
        self.assertEqual([r["ref"] for r in pr.joined([own, [row("x", usd_hour=5), row("y", usd_hour=1)]])], ["a", "x", "led", "b", "y"])

    def test_a_pull_request_nobody_here_reads_ends_with_github(self):
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, CONFIG_DB_STATE=home), mock.patch.object(pr.db, "profile_here", return_value="own"), \
             mock.patch("record_sync.project", return_value="o/r"), mock.patch.object(pr, "read", return_value=some("#7", "#8", "#9", "menu") + [row("#5", url="u")]), \
             mock.patch.object(pr, "call") as sent, mock.patch("obligations.pr_states", return_value={"7": "MERGED", "8": "OPEN", "9": "CLOSED"}) as asked:
            self.assertEqual(pr.pulls("/w"), "#7 merged, #9 closed")
            self.assertEqual(asked.call_args[0][1], ["7", "8", "9"])
            self.assertEqual([(c[0][2]["ref"], pr.json.loads(c[0][2]["facts"])["status"]) for c in sent.call_args_list], [("#7", "done"), ("#9", "dropped")])
            self.assertEqual((pr.pulls("/w"), asked.call_count), ("", 1), "once in ten minutes")

    def test_a_row_without_a_fact_is_named_for_the_lead_and_a_fault_of_ours_is_none(self):
        text = pr.reply([row("menu", n=1, usd_week=None, hours_left=None), row("", n=2, title="failed-1a", area=pr.FAULTS, body="the check stopped", member="", usd_week=None)], NOW)
        self.assertIn("1 rows lack a fact.\n- 1. menu: --usd --hours", text)
        self.assertIn("2. the check stopped.\n   No fault of a member", text)

    def test_the_page_holds_every_row_and_his_words_whole(self):
        page = pr.page([row(str(n), n=n, said_words="do <this> & all of it", said_at="2026-12-30T10:00:00+00:00") for n in range(1, 15)], NOW)
        self.assertEqual((page.count("<tr>"), page.count("do &lt;this&gt; &amp; all of it")), (15, 14))


class Writes(unittest.TestCase):
    def facts(self, **more):
        names = ("title", "parent", "member", "measured", "guess", "due", "waits", "done", "drop", "usd", "people", "hours", "after")
        return pr.facts(argparse.Namespace(**dict(dict.fromkeys(names), **more)))

    def test_a_number_brings_its_source_and_a_long_line_is_refused(self):
        self.assertEqual(self.facts(usd=5, guess="g"), dict(usd_week=5, worth="guess", worth_why="g"))
        self.assertEqual(self.facts(after=["12", "menu"], done="live"), dict(blocked_by=["#12", "menu"], status="done", outcome="live"))
        for more in (dict(usd=5), dict(guess="g")):
            with self.assertRaisesRegex(ValueError, "--usd goes with"):
                self.facts(**more)
        with self.assertRaisesRegex(ValueError, "worth_why: one line"):
            self.facts(usd=5, guess="g" * 121)

    def test_a_new_wish_says_its_place_and_whom_it_pushes_out(self):
        old = [row(f"r{n}", place=n, placed_by="ok", n=n) for n in range(1, 12)]
        new = [*old[:2], row("menu"), *old[2:]]
        new = [dict(r, n=n) for n, r in enumerate(new, 1)]
        with mock.patch.object(pr, "read", side_effect=[old, new, new, new]), mock.patch.object(pr, "call") as sent, mock.patch.object(pr, "safe", side_effect=lambda t, _: t), \
             mock.patch.object(pr.db, "profile_here", return_value="own"), mock.patch("record_sync.project", return_value="o/r"):
            self.assertEqual(pr.set_facts(".", "menu", {"title": "a menu"}), "menu goes in as number 3, r3 moves behind. That pushes r10, which he agreed to, out of the first ten: ask him.")
            self.assertEqual(pr.set_facts(".", "menu", {"people": 4}), "menu stands at 3 of 12.")
        self.assertEqual(sent.call_args[0][2]["facts"], '{"people": 4}')

    def test_a_lead_sets_a_row_by_the_start_of_its_name(self):
        """31 Dec 2026: six rows were named by the start of their names, and each time the answer was that there is no such task."""
        names = {"Sales of the year in short": "Sales of the year in short (like the music apps)", "All offers from all data": "All offers from all data free rooms",
                 "ABC-12 data on the server": "ABC-12 data on the server, audit", "Search over Live": "Search over Live: each result named once (ABC-9 follow-up)",
                 "Old words out, group W": "Old words out, group W: first steps and web (ABC-10)", "Colours nobody chose": "Colours nobody chose: rows 1 and 2 side by side"}
        rows = [row(f"ob w-{n}", title=title, member="", n=n) for n, title in enumerate(names.values(), 1)] + [row("#7", n=7), row("menu", title="the menu", n=8), row("ob w-9", title="Colours", member="", n=9)]
        with mock.patch.object(pr, "read", return_value=rows), mock.patch.object(pr, "call") as sent, mock.patch.object(pr, "safe", side_effect=lambda t, _: t), \
             mock.patch.object(pr.db, "profile_here", return_value="own"), mock.patch("record_sync.project", return_value="o/r"):
            def sets(words, **said):
                pr.set_facts(".", words, said)
                return sent.call_args[0][2]["ref"], pr.json.loads(sent.call_args[0][2]["facts"])
            self.assertEqual([sets(start, people=4)[0] for start in names], [f"ob w-{n}" for n in range(1, 7)])
            self.assertEqual(sets("7", parent="Search over Live", blocked_by=["#7", "Old words out"]), ("#7", {"parent": "ob w-4", "blocked_by": ["#7", "ob w-5"]}))
            self.assertEqual((sets("Colours", people=4)[0], sets("Colours", title="Colours of ours")[0]), ("ob w-9", "ob w-9"), "the whole name goes before one that only begins so")
            sent.reset_mock()
            for words, why in (("data", "several"), ("a plan nobody wrote", "no open row")):
                with self.assertRaisesRegex(ValueError, why):
                    pr.set_facts(".", words, {"people": 4})
            self.assertFalse(sent.called, "a guess was written")
        with mock.patch.object(pr, "read", side_effect=[rows, [*rows, row("Search", title="a search", n=10)]]), mock.patch.object(pr, "call") as sent, mock.patch.object(pr, "safe", side_effect=lambda t, _: t), \
             mock.patch.object(pr.db, "profile_here", return_value="own"), mock.patch("record_sync.project", return_value="o/r"):
            self.assertIn("goes in as number 10", pr.set_facts(".", "Search", {"title": "a search"}), "a new row was taken for one whose name begins so")

    def test_a_queued_job_about_a_pull_request_is_no_second_row(self):
        parked = [dict(label="#12 again", brief=""), dict(label="ob p1", brief="Open obligation p1: Walk the sign-up once. Next: by t1"), dict(label="menu", brief="Read x"), dict(label="resume t1 menu", brief="")]
        self.assertEqual(pr.jobs(parked, {}, lambda r, _: r["label"].startswith("#")), {"ob p1": "Walk the sign-up once.", "menu": "menu"})

    def test_a_job_on_another_machine_finds_its_project_by_the_folders_name(self):
        here = Path(__file__).resolve().parents[1]
        parked = [dict(label="a", project_root=str(here)), dict(label="b", cwd=f"/far/away/{here.name}/.trees/b"), dict(label="c", cwd="/far/away/other"), dict(label="d")]
        with mock.patch.object(pr.db, "profile_here", return_value="own"), mock.patch("record_sync.project", return_value="o/r"):
            by, lost = pr.homes(parked)
        self.assertEqual(([r["label"] for r in by["own", "o/r"]], lost), (["a", "b"], ["c", "d"]))


if __name__ == "__main__":
    unittest.main()
