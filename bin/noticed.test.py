#!/usr/bin/env python3
"""Tests for bin/noticed.py: what reached Simon is counted, never that a script ran."""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
OWN = tempfile.TemporaryDirectory()  # no chat of this machine is read here, and no count of one is kept
os.environ.update(HOME=OWN.name, CLAUDE_PROJECTS_DIR=OWN.name + "/projects", AGENT_KPI_CACHE=OWN.name + "/kpi-sessions")
import noticed

NOW = 1_798_000_000


class Noticed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "log.jsonl"
        self.log.touch()
        env = mock.patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(self.log)})
        env.start()
        self.addCleanup(env.stop)

    def test_a_link_added_on_his_screen_is_no_missing_link(self):
        """The saved text of a reply never holds a link the display hook added (24 Dec 2026: fine replies counted as misses)."""
        import reply_shape
        said, at = "Nothing needed from you. #4100 and #4101 are live.", int(NOW) - 900
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
        shown = self.log.with_name("links-shown.jsonl")
        def missing(*rows):
            shown.write_text("".join(json.dumps(r) + "\n" if isinstance(r, dict) else r for r in rows))
            kept = []
            with mock.patch.object(reply_shape, "replay", return_value=("", {}, {"claude": [(stamp, said, "is it live?", "a")]})):
                noticed.replies(1, NOW, kept)
            return [r["unlinked"] for r in kept]
        both = dict(at=at - 5, chat="a", linked=["#4100", "#4101"])
        self.assertEqual(missing(both), [])
        self.assertEqual(missing(dict(both, linked=["#4100"])), [["#4101"]], "the one that stayed bare is named")
        self.assertEqual(missing(dict(both, linked=["#4100"]), dict(both, linked=["#4101"])), [], "two batches of one reply")
        for other in (dict(both, chat="b"), dict(both, at=at - 700), dict(both, at=at + 90)):
            self.assertEqual(missing(other), [["#4100", "#4101"]], f"another chat or time proves nothing: {other}")
        self.assertEqual(missing("broken\n", both), [], "a broken row hides no other")
        shown.unlink()
        self.assertEqual(noticed.shown_links(), {}, "no file is nothing shown")
        with mock.patch.dict(os.environ):  # the hook writes where the count reads, also on this machine's own log
            del os.environ["AGENT_ORCHESTRATOR_LOG"]
            import orchestrator_log
            spec = importlib.util.spec_from_file_location("_display", Path(__file__).resolve().parent.parent / "hooks/link-display.py")
            display = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(display)
            with mock.patch.object(orchestrator_log, "LOG", str(Path(__file__).resolve().parent.parent / "state/orchestrator-log.jsonl")):
                self.assertEqual(display.shown_path().resolve(), Path(orchestrator_log.log_path()).with_name("links-shown.jsonl").resolve())
        old = dict(both, at=int(NOW) - 15 * 86400)
        shown.write_text(json.dumps(old) + "\n" + json.dumps(both) + "\n")
        noticed.save_list([], NOW)
        self.assertEqual([json.loads(x) for x in shown.read_text().splitlines()], [both])

    def test_long_replies_and_missing_links_are_read_from_the_replies(self):
        import reply_shape
        good = "Nothing needed from you. [#4100](https://github.com/o/r/pull/4100) is live."
        rows = {"claude": [("t1", good, "is it live?", "a"), ("t2", "Nothing needed from you. #4100 is live.", "is it live?", "b")],
                "codex": [("t3", "Nothing needed from you.\n" + "many words follow here " * 90, "status", "c")]}
        kept = []
        with mock.patch.object(reply_shape, "replay", return_value=("", {}, rows)):
            self.assertEqual(noticed.replies(1, NOW, kept), (1, 1, 0, 3))
        buried = "The export button is on the page now. " * 9
        with mock.patch.object(reply_shape, "replay", return_value=("", {}, {"claude": [("t1", buried, "carry on", "a"), ("t2", good, "carry on", "a")]})):
            self.assertEqual(noticed.replies(1, NOW), (0, 0, 1, 2), "72 words and not one on his part")
        self.assertEqual([(r["at"], r["chat"], bool(r["long"]), r["unlinked"]) for r in kept], [("t2", "b", False, ["#4100"]), ("t3", "c", True, [])])
        noticed.save_list(kept, NOW)
        noticed.save_list(kept[:1], NOW + 15 * 86400)
        saved = noticed.list_path()
        self.assertEqual([json.loads(x)["chat"] for x in saved.read_text().splitlines()], ["b"], "two weeks are kept")
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("many words", saved.read_text())

    def test_answers_to_him_are_held_to_their_length_and_their_median(self):
        import reply_shape
        closing = lambda *words: (1, [("t", "answer", n) for n in words] + [("t", "agent or job", 900), ("t", "asked in full", 900)])  # noqa: E731
        with mock.patch.object(reply_shape, "recent_closings", return_value=closing(30, 40, 50, 60, 130)):
            self.assertEqual(noticed.long_answers(1, NOW), (1, 5, {"median": 50}), "only answers count; a long one he asked for does not")
        for words, holds in (((40,) * 9 + (130,), True), ((40,) * 8 + (130,) * 2, False), ((80,) * 10, False)):
            with mock.patch.object(reply_shape, "recent_closings", return_value=closing(*words)), \
                    mock.patch.object(noticed, "replies", return_value=(0, 0, 0, 1)), mock.patch.object(noticed, "asked_again", return_value=(0, 1)), \
                    mock.patch.object(noticed, "late_merges", return_value=(0, 1)), mock.patch.object(noticed, "wrong_machine", return_value=(0, 1)):
                row = {r["result"]: r for r in noticed.measure(1, NOW)}["long-answers"]
            self.assertEqual(row["holds"], holds, words)
        self.assertEqual(noticed.text(row), "answers to him over 120 words: 0 of 10, median 80 words")

    def test_orders_typed_twice_or_still_waiting_are_late(self):
        import decision_ledger
        import obligations
        at = lambda hours: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - hours * 3600))
        row = lambda **kw: dict(dict(action="merge", kind="named", pr="4100", status="pending", ts=at(5)), **kw)
        state = {"a": row(), "b": row(pr="4101", ts=at(1)), "c": row(pr="", ts=at(9)), "d": row(kind="standing"),
                 "e": row(pr="4102", action="hold"), "f": row(pr="4103", status="executed", ts=at(8), executed_at=at(7))}
        with mock.patch.object(obligations, "registered", return_value=["/r/.context/x"]), \
                mock.patch.object(decision_ledger, "root_of", side_effect=lambda r: str(r)), \
                mock.patch.object(decision_ledger, "replay", return_value=state):
            self.assertEqual(noticed.late_merges(1, NOW), (1, 2))
        with mock.patch.object(obligations, "registered", return_value=[]):
            self.assertRaises(LookupError, noticed.late_merges, 1, NOW)

    def test_an_order_no_hook_saw_is_counted_with_its_time_and_no_words(self):
        import ask_audit
        import decision_ledger
        folder = Path(self.tmp.name) / "chats" / "shop"
        folder.mkdir(parents=True)
        stamp = lambda at: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))  # noqa: E731
        handed = "Waiting on the walk: merge #4107 once it is green, then merge #4108 after that one."
        texts = ["merge #4100", "merge #4101 and #4103 please", "don't merge #4102", "why was 4104 merged",
                 'look at this <pasted_content id="1">merge #4105 now</pasted_content id="1">', handed]
        lines, said = [], []
        for i, text in enumerate(texts):
            at = int(NOW) - 3600 + i * 10
            if text == handed:
                lines.append({"type": "assistant", "timestamp": stamp(at - 5), "message": {"content": [{"type": "text", "text": handed}]}})
            lines.append({"type": "user", "timestamp": stamp(at), "origin": {"kind": "human"}, "message": {"role": "user", "content": text}})
            said.append(dict(id=f"m{i}", t=float(at), sid="chat-1", text=text))
        (folder / "chat-1.jsonl").write_text("".join(json.dumps(row) + "\n" for row in lines))
        rows = {"a": dict(action="merge", pr="4100", status="pending", ts="")}
        kept = []
        with mock.patch.object(noticed, "order_roots", return_value=["/r", "/s"]), \
                mock.patch.object(ask_audit, "PROJECTS", folder.parent), \
                mock.patch.object(ask_audit, "read_chats", return_value=(said, [])) as chats, \
                mock.patch.object(decision_ledger, "replay", return_value=rows):
            self.assertEqual(noticed.lost_orders(1, NOW, kept), (2, 2), "one message in two projects counts once")
        self.assertEqual(chats.call_args.args[2], NOW - noticed.ORDER_SETTLE_S, "a message just typed still waits for its row")
        self.assertEqual([(r["chat"], r["lost"]) for r in kept], [("chat-1", ["4101", "4103"])])
        noticed.save_list(kept, NOW)
        self.assertNotIn("please", noticed.list_path().read_text())
        self.assertTrue(kept[0]["at"].endswith("Z"))

    def test_a_start_is_wrong_where_another_machine_ends_the_work_clearly_sooner(self):
        start = lambda **kw: json.dumps(dict(dict(t="placement", phase="started", epoch=NOW - 60, os="linux", placement_needs="any",
                                                  platform_receipt_matches=True), **kw))
        self.log.write_text("\n".join([start(), start(os="macos", finish_s=100, soonest_s=100), start(finish_s=130, soonest_s=100),
                                       start(finish_s=120, soonest_s=100), start(platform_receipt_matches=False),
                                       start(finish_s=900, soonest_s=1, epoch=NOW - 90000),
                                       json.dumps(dict(t="placement", epoch=NOW, finish_s=900, soonest_s=1))]) + "\n")
        self.assertEqual(noticed.wrong_machine(1, NOW, self.log), (2, 5), "his Mac is no wrong machine by itself")

    def cap(self, ago, machine="box", **over):
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - ago))
        return json.dumps(dict(dict(t="cap", at=at, machine=machine, free=True, over=False, parked=9, waiting=2), **over))

    def test_only_work_that_waits_for_room_makes_a_calm_machine_a_loss(self):
        self.log.write_text("\n".join([self.cap(3600), self.cap(1800), self.cap(3600, "mac", waiting=0), self.cap(1800, "mac", waiting=0)]) + "\n")
        self.assertEqual(noticed.calm_beside_work(1, NOW), (30, 1440))

    def test_a_day_without_readings_is_not_measured_and_closes_nothing(self):
        for rows in ([], [self.cap(60)], [self.cap(60), self.cap(50, "mac"), self.cap(40, "third")]):  # one reading of each machine, as on 27 Dec 2026
            self.log.write_text("\n".join(rows) + "\n")
            row = next(r for r in noticed.measure(1, NOW) if r["result"] == "calm-beside-work")
            self.assertEqual((row.get("unread"), row["holds"]), ("NotMeasured", False))
        with mock.patch("obligations.store_add") as said, mock.patch("obligations.store_state", return_value=({"balancer-calm-beside-work": {"state": "open"}}, {})):
            noticed.balancer_faults([row], self.tmp.name, NOW)
        said.assert_not_called()
        noticed.record([dict(row, unread=None, holds=True, missed=1, total=9)], NOW - 3600)
        noticed.record([row], NOW)
        self.assertEqual([r for r, _, _ in noticed.breaches(NOW) if r == "calm-beside-work"], [], "a paused queue broke no limit")
        self.assertIn("not measured in the last 2 days", dict((r, what) for r, _, what in noticed.breaches(NOW + 3 * 86400))["calm-beside-work"])

    def test_misjudged_runs_come_from_each_machines_last_reading_and_few_say_nothing(self):
        self.log.write_text("\n".join([self.cap(3600, slow=[9, 9]), self.cap(60, slow=[2, 6]), self.cap(60, "mac", slow=[1, 4])]) + "\n")
        self.assertEqual(noticed.misjudged_runs(1, NOW), (3, 10))
        self.log.write_text(self.cap(60, slow=[5, 5]) + "\n")
        self.assertEqual(noticed.misjudged_runs(1, NOW), (0, 5))

    def test_a_miss_of_the_balancer_opens_one_item_and_a_clean_day_closes_it(self):
        import obligations
        root = Path(self.tmp.name) / "root"
        (root / ".context").mkdir(parents=True)
        row = lambda result, holds: dict(result=result, missed=30, total=1440, holds=holds)  # noqa: E731
        state = lambda: {k: v["state"] for k, v in obligations.store_state(str(root))[0].items()}  # noqa: E731
        missed = [row("calm-beside-work", False), row("long-replies", False), dict(row("misjudged-runs", False), unread="OSError")]
        self.assertEqual(noticed.balancer_faults(missed, root, NOW), ["balancer-calm-beside-work"])
        self.assertEqual(noticed.balancer_faults(missed, root, NOW + 60), [], "an open one is not opened twice")
        self.assertEqual(state(), {"balancer-calm-beside-work": "open"})
        noticed.balancer_faults([row("calm-beside-work", True)], root, NOW + 120)
        self.assertEqual(state(), {"balancer-calm-beside-work": "closed"})

    def measured(self, **over):
        reads = dict(replies=(1, 0, 0, 10), long_answers=(0, 20, {"median": 40}), asked_again=(0, 50), late_merges=(0, 3), lost_orders=(0, 3), open_records=(0, 9, {"parts": {"no owner": 0}}), wrong_machine=(0, 9), calm_beside_work=(3, 1440), misjudged_runs=(1, 40), **over)
        day = mock.patch("decision_owner.day", return_value=(0, 4, {"parts": {"held": 3}}))
        day.start()
        self.addCleanup(day.stop)
        patches = [mock.patch.object(noticed, k, side_effect=v if isinstance(v, Exception) else None, return_value=v)
                   for k, v in reads.items()]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return noticed.measure(1, NOW)

    def test_each_result_has_its_own_row_and_the_day_line_names_only_misses(self):
        rows = self.measured()
        self.assertEqual({r["result"]: r["holds"] for r in rows}, {"long-replies": False, "long-answers": True, "missing-links": True, "part-missing": True, "asked-again": True,
                                                                  "late-merges": True, "lost-orders": True, "open-records": True, "wrong-machine": True, "calm-beside-work": True, "misjudged-runs": True, "owner-bypassed": True})
        noticed.record(rows, NOW)
        kept = [json.loads(x) for x in self.log.read_text().splitlines()]
        self.assertEqual([r["t"] for r in kept], ["noticed"] * len(noticed.LIMITS))
        self.assertEqual(noticed.line(NOW + 60), "What he would notice, last day: replies over the length he set: 1 of 10.")
        self.assertIn("not measured", noticed.line(NOW + 3 * 86400))

    def test_orders_past_an_owner_are_one_line(self):
        import decision_owner
        for how, side in (("through", "arrival"), ("held", "send"), ("held", "send"), ("emergency", "send"), ("unclear", "send")):
            decision_owner.row(how, "pause", side=side)
        with mock.patch.object(noticed, "replies", side_effect=OSError("gone")):
            row = {r["result"]: r for r in noticed.measure(1, time.time())}["owner-bypassed"]
        self.assertEqual((row["missed"], row["total"], row["holds"]), (1, 5, False))
        self.assertIn("2 held", noticed.text(row))
        self.assertIn("1 emergency", noticed.text(row))

    def test_a_source_that_cannot_be_read_never_counts_as_good(self):
        with mock.patch.object(noticed, "replies", side_effect=OSError("gone")), \
                mock.patch.object(noticed, "asked_again", return_value=(0, 0)), mock.patch.object(noticed, "late_merges", return_value=(0, 0)), \
                mock.patch.object(noticed, "lost_orders", return_value=(0, 0)), \
                mock.patch.object(noticed, "wrong_machine", return_value=(0, 0)), mock.patch.object(noticed, "long_answers", side_effect=OSError("gone")):
            rows = {r["result"]: r for r in noticed.measure(1, NOW)}
        self.assertEqual((rows["long-replies"]["holds"], rows["long-replies"]["unread"]), (False, "OSError"))
        self.assertIn("not readable", noticed.text(rows["missing-links"]))

    def test_the_records_of_every_store_are_one_line(self):
        import obligations
        a, b = Path(self.tmp.name) / "a", Path(self.tmp.name) / "b"
        for root, row in ((a, dict(owner="")), (b, dict(owner="t1", due=NOW - 5))):
            (root / ".context").mkdir(parents=True)
            (root / obligations.STORE).write_text(json.dumps(dict(t="open", id="x", source="handoff", item="x", next="y", ts=NOW - 60, **row)) + "\n")
        with mock.patch.object(obligations, "store_roots", return_value=[a, b]):
            missed, total, more = noticed.open_records(1, NOW)
        self.assertEqual((missed, total, more["parts"]), (3, 2, {"no owner": 1, "no deadline": 1, "past deadline": 1, "dropped": 0, "closed without proof": 0}))
        line = noticed.text(dict(result="open-records", missed=missed, total=total, **more))
        self.assertTrue(line.endswith("3 of 2, 1 no owner, 1 no deadline, 1 past deadline, 0 dropped, 0 dated"), line)
        obligations.write_message(a, "s", NOW - 86400, "add the export button", "orchestrator")
        with mock.patch.object(obligations, "store_roots", return_value=[a, b]):
            self.assertEqual(noticed.open_records(1, NOW)[2]["parts"]["dropped"], 1, "a part of his message a day old that nobody moved")

    def test_dropped_and_dated_are_beside_each_other_in_json_text_and_signal(self):
        import obligations
        counts = dict(records=12, **{'no owner': 0, 'no deadline': 0, 'past deadline': 0,
                                    'dropped': 3, 'dated': 9, 'closed without proof': 0})
        with mock.patch.object(obligations, 'store_roots', return_value=['one']), \
             mock.patch.object(obligations, 'record_counts', return_value=counts):
            missed, total, more = noticed.open_records(1, NOW)
        row = dict(result='open-records', missed=missed, total=total, holds=False, **more)
        self.assertEqual((missed, more['parts']['dropped'], more['dated']), (3, 3, 9))
        self.assertIn('3 dropped, 9 dated', noticed.text(row))
        signal = noticed.record([row], NOW)[0]
        self.assertEqual((signal['parts']['dropped'], signal['dated']), (3, 9))
        self.assertIn('3 dropped, 9 dated', noticed.line(NOW))
        self.assertIn('unread dated', noticed.text({k: v for k, v in row.items() if k != 'dated'}))

    def test_no_words_of_his_are_stored(self):
        kept = noticed.record(self.measured(), NOW)
        self.assertTrue(all(set(r) <= {"t", "at", "epoch", "result", "missed", "total", "value", "limit", "holds", "unread", "median", "parts", "dated"} for r in kept))

    def test_a_miss_or_a_missing_count_is_a_breach_until_a_clean_day(self):
        rows = [dict(result=r, name=n, missed=0, total=9, value=0, limit=limit, holds=True) for r, (n, limit) in noticed.LIMITS.items()]
        kinds = lambda now: [(r, "not measured" in what) for r, _, what in noticed.breaches(now)]  # noqa: E731
        self.assertEqual(kinds(NOW), [(r, True) for r in noticed.LIMITS], "nobody measured: no rule is proven")
        noticed.record([dict(rows[0]), dict(rows[1], missed=3, value=.3, holds=False), *rows[2:]], NOW)
        self.assertEqual(kinds(NOW + 60), [(list(noticed.LIMITS)[1], False)])
        self.assertIn("3 of 9", noticed.breaches(NOW + 60)[0][2])
        self.assertEqual([r for r, *_ in noticed.holding(NOW + 60)], [r for r in noticed.LIMITS if r != list(noticed.LIMITS)[1]])
        self.assertEqual((noticed.holding(NOW - 60), noticed.holding(NOW + 4 * 86400)), ([], []), "not measured is not held")
        self.assertEqual(len(kinds(NOW - 60)), len(noticed.LIMITS), "a later count says nothing about an earlier minute")
        noticed.record(rows, NOW + 86400)
        self.assertEqual(kinds(NOW + 86460), [])
        self.assertEqual(kinds(NOW + 4 * 86400), [(r, True) for r in noticed.LIMITS])


if __name__ == "__main__":
    unittest.main()
