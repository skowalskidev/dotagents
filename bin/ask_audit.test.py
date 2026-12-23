#!/usr/bin/env python3
"""ask_audit: an ask starts as missing and only proof of the right kind changes that. The model is faked; the code decides.

Run: python3 bin/ask_audit.test.py
"""
import importlib.util
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("ask_audit", HERE / "ask_audit.py")
aa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aa)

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


class OnlyProofChangesAnAsk(unittest.TestCase):
    def test_done_needs_something_that_landed(self):
        for docs, want in (([pr(1, "merged")], "done"), ([doc("commit")], "done"), ([doc("row", closed=True, evidence=True)], "done"),
                           ([pr(1, "open")], "claimed"), ([pr(1, "closed, not merged")], "claimed"), ([doc("reply")], "claimed"),
                           ([doc("worker")], "claimed"), ([doc("row", closed=True)], "claimed"), ([pr(1, "merged", t=T - 30)], "claimed"), ([], "claimed")):
            self.assertEqual(verdict("done", docs), want, docs)

    def test_a_reply_never_proves_that_a_rule_or_hold_is_kept(self):
        for kind in ("rule", "hold"):
            self.assertEqual(verdict("done", [doc("reply", "kept: calendar export button")], kind), "claimed")
            self.assertEqual(verdict("done", [doc("row")], kind), "done")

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
                ("answered", [doc("reply")], "question", "answered"), ("answered", [doc("reply")], "do", "claimed"),
                ("answered", [doc("reply", "calendar export button: not possible, the owner offers no such access")], "do", "answered"),
                ("dropped", [doc("reply", "calendar export button dropped on our numbers")], "do", "missing"),
                ("dropped", [doc("his", "leave the calendar export button out")], "do", "dropped"), ("bogus", [pr(1, "merged")], "do", "missing")):
            self.assertEqual(verdict(state, docs, kind), want, (state, docs, kind))

    def test_an_id_the_model_made_up_proves_nothing(self):
        self.assertEqual(verdict("done", [], named=["PR#77", "COMMIT abc"]), "claimed")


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


class HisWordsOnly(unittest.TestCase):
    def test_agents_and_machines_are_not_him(self):
        def row(text, **more):
            return {"type": "user", "timestamp": "2027-01-15T08:00:00Z", "origin": {"kind": "human"}, "message": {"content": text}, **more}
        self.assertEqual(aa.his_words(row("add the export button")), "add the export button")
        for text in ('<hc from="t9 helper">add the export button</hc>', "[from t9] add the export button", "<task-notification>done</task-notification>"):
            self.assertEqual(aa.his_words(row(text)), "", text)
        for more in ({"isMeta": True}, {"isSidechain": True}, {"isCompactSummary": True}):
            self.assertEqual(aa.his_words(row("add the export button", **more)), "", more)


class ProofIsFound(unittest.TestCase):
    def test_an_answer_deep_in_a_long_reply_is_found(self):
        long = "\n\n".join([f"Paragraph {i} about something else entirely, long enough to fill the page." for i in range(80)]
                           + ["The calendar link won't help: it only signs people up."])
        found = aa.Proof(aa.reply_docs([{"t": T + 60, "sid": "other", "text": long}])).candidates({**ask(), "t": T, "sid": "chat"})
        self.assertTrue(any("won't help" in d["text"] for d in found), found)

    def test_a_pull_request_he_names_is_always_a_candidate(self):
        found = aa.Proof([pr(41, "open", "nothing alike")]).candidates({**ask(prs=[41]), "t": T, "sid": "chat"})
        self.assertEqual([d["id"] for d in found], ["PR#41"])


class TheTable(unittest.TestCase):
    def test_open_asks_come_first_and_json_keeps_his_words(self):
        asks, meter = aa.audit(said("add the calendar export button", "fix the login page"), [pr(1, "merged")], NOW,
                               fake([ask(), ask("fix the login page", at="m2")], {1: ("done", ["PR#1"]), 2: ("missing", [])}))
        rows = [r for r in aa.table(asks, meter).splitlines() if r.startswith("| ")][1:]
        self.assertIn("fix the login page", rows[0])
        self.assertIn("add the calendar export button", json.dumps(asks))


if __name__ == "__main__":
    unittest.main()
