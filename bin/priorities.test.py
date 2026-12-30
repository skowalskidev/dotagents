#!/usr/bin/env python3
"""Tests for bin/priorities.py: how his words move rows, what he reads, and which rows lack a fact. No database is asked; the order itself is
tested where it is made, in bin/config_schema_faults.test.py Priorities."""
import argparse
import datetime as dt
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import priorities as pr  # noqa: E402

NOW = dt.datetime(2026, 12, 31, 2, 0, tzinfo=dt.timezone.utc)


def row(ref, **more):
    return dict(dict(id=ref, ref=ref, title=f"the {ref}", profile="own", project="o/r", area="", body="", url=None, member=f"A member gets {ref}.", people=100, usd_week=50, worth="guess",
                     worth_why="made up", hours_left=2, due=None, until=None, waits_for="", after=[], blocks=[], parent=None, place=None, placed_by=None, placed_at=None, spot=None,
                     pick=None, lane=2, usd_hour=25, usd_freed=0, by_when=None, facts_n=1, said_words=None, said_at=None), **more)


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


class Reads(unittest.TestCase):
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
        self.assertIn("1. `#12` A member gets #12.\n   **$50 a week, $0.50 per user** (guess: made up). 2 h left, no time yet.", text)
        self.assertIn("(/p.html)", text)
        self.assertNotIn("lack a fact", text)
        self.assertIn("**No sales effect** (measured: read there)", pr.line(row("x", n=1, usd_week=0, worth="measured", worth_why="read there."), NOW))
        full = pr.line(row("x", n=1, usd_freed=300, blocks=["#9"], after=["#8"], due="2026-12-31T05:00:00+00:00", waits_for="his answer", placed_by="move"), NOW)
        for part in ("$300 a week waits for it", "Holds up #9.", "Comes after #8.", "must be out by 12:00.", "Waits for his answer. You put it here."):
            self.assertIn(part, full)
        self.assertIn("Your choice: Which one? ", pr.reason(row("x", waits_for="Which one?", pick="his", after=["#8"], placed_by="move"), NOW))

    def test_a_row_without_a_fact_is_named_for_the_lead_and_a_fault_of_ours_is_none(self):
        text = pr.reply([row("menu", n=1, usd_week=None, hours_left=None), row("", n=2, title="failed-1a", area=pr.FAULTS, body="the check stopped", member="", usd_week=None)], NOW)
        self.assertIn("1 rows lack a fact.\n- 1. menu: --usd --hours", text)
        self.assertIn("2. the check stopped.\n   **no fault of a member", text)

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
