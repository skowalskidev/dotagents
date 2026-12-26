#!/usr/bin/env python3
"""bin/online_eval.py: what one night counts, what it never counts as a pass, and when a repair row opens and closes.
No model call: a fake answerer stands for it, and every record lives in a temporary folder."""
import contextlib
import importlib.util
import io
import json
import os
import re
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_roles  # noqa: E402
import ask_audit  # noqa: E402
import obligations  # noqa: E402
import online_eval  # noqa: E402
import orchestrator_log  # noqa: E402
import quota_resume  # noqa: E402

DAY = 86400
NIGHT = online_eval.day_start("2026-03-11") + 3 * 3600  # reads 10 March
TOKEN = "sk-ant-" + "a1b2" * 8
ASKED = "please rename the blue button and tell me when it is done"
REPLY = "The quartz lantern is renamed. You can run the tests yourself now."


def stamp(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def user(t, text):
    return {"type": "user", "timestamp": stamp(t), "origin": {"kind": "human"}, "message": {"role": "user", "content": text}}


def agent(t, *blocks, end=True):
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    return {"type": "assistant", "timestamp": stamp(t), "message": {"role": "assistant", "content": content, "stop_reason": "end_turn" if end else "tool_use"}}


def answering(verdicts, quote="run the tests yourself", seen=None):
    """A fake model: `verdicts` {question id: verdict} for every excerpt of the call."""
    def model(system, text, tier=None):
        if seen is not None:
            seen.append(text)
        listed = set(re.findall(r"^- ([\w-]+) \|", text, re.M))
        excerpts = re.findall(r"^=== (e\d+) ===$", text, re.M)
        return {"answers": [{"excerpt": e, "question": q, "verdict": v, "quote": quote} for e in excerpts for q, v in verdicts.items() if q in listed]}, {"tokens": 1}
    return model


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.config, self.projects, self.state = self.tmp / "config", self.tmp / "projects", self.tmp / "state"
        self.log = self.tmp / "log.jsonl"
        self.chats = self.projects / re.sub(r"[^A-Za-z0-9]", "-", str(self.config))
        self.chats.mkdir(parents=True)
        self.config.mkdir()
        for patch in (mock.patch.object(online_eval, "STATE", self.state), mock.patch.object(ask_audit, "CONFIG", self.config),
                      mock.patch.object(ask_audit, "PROJECTS", self.projects), mock.patch.object(ask_audit, "RUNS", self.tmp / "runs.jsonl"),
                      mock.patch.object(quota_resume, "soft_stop", return_value=None), mock.patch.object(agent_roles, "reply_route", return_value=None),
                      mock.patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(self.log), "ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""})):
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
        t = online_eval.day_start("2026-03-10") + 15 * 3600
        os.utime(path, (t, t))

    def chat(self, name="one", asked=ASKED, reply=REPLY, later=False):
        t = online_eval.day_start("2026-03-10") + 12 * 3600
        self.write(self.chats / f"{name}.jsonl", user(t, asked),
                   agent(t + 5, {"type": "tool_use", "name": "Bash", "input": {"description": "Run the checks"}}, end=False),
                   agent(t + 60, reply), *([user(t + 120, "thanks, that is all"), agent(t + 130, "a later turn about something else")] if later else []))

    def worker(self, name="w1", report="Built the thing. The tests pass."):
        t = online_eval.day_start("2026-03-10") + 13 * 3600
        brief = {"type": "user", "isSidechain": True, "timestamp": stamp(t), "message": {"role": "user", "content": "Build the thing and prove it."}}
        end = agent(t + 90, {"type": "tool_use", "name": "SubagentHandback", "input": {"message": report}}, end=False)
        self.write(self.chats / "one" / "subagents" / f"agent-{name}.jsonl", brief, {**end, "isSidechain": True})

    def rows(self):
        return {i: o for i, o in obligations.store_state(self.config)[0].items() if i.startswith("rule-miss-")}

    def read(self, day, verdicts=None, **given):
        """One night's counts written as that day's reading, then the rows decided."""
        counts = {q: {"yes": yes, "no": no} for q, (yes, no) in (verdicts or {}).items()}
        online_eval.keep(dict(at=NIGHT, day=day, dry=False, ok=given.get("ok", True), read=1, counts=counts))
        return online_eval.decide(day, online_eval.day_start(day) + DAY, self.config)


class Reading(Case):
    def test_a_night_is_sampled_asked_and_counted(self):
        self.chat(later=True)
        self.worker()
        seen = []
        row = online_eval.run(model=answering({"first-lines-answer": "yes", "no-step-an-agent-could-do": "no", "report-covers-the-brief": "yes"}, seen=seen),
                              now=NIGHT)
        self.assertEqual((row["day"], row["ok"], row["excerpts"], row["unread"], row["yes"], row["no"], row["thrown"]),
                         ("2026-03-10", True, 3, 0, 3, 1, 1), row)  # the second reply holds no such quote: that no is thrown away
        both = "\n".join(seen)
        self.assertIn("did: Bash Run the checks", both)
        self.assertIn("Built the thing. The tests pass.", both)
        replies = next(t for t in seen if "[HIS MESSAGE]" in t)
        first = next(e for e in re.split(r"^=== e\d+ ===$", replies, flags=re.M) if "blue button" in e)
        self.assertNotIn("a later turn about something else", first)  # a reply ends at his next message
        self.assertNotIn("report-covers-the-brief |", replies)  # only the questions of its own sample
        signal = [json.loads(x) for x in self.log.read_text().splitlines()]
        self.assertEqual([(r["t"], r["asked"], r["yes"], r["no"], r["thrown"], r["unread"]) for r in signal],
                         [("rule-reading", row["asked"], 3, 1, 1, 0)])
        for path in [self.state / "readings.jsonl", self.state / "nights" / "2026-03-10.json"]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)

    def test_only_the_answer_to_his_own_words_is_read(self):
        """26 Dec 2026, first real run: a reply to another agent's message was judged as the answer to his question."""
        t = online_eval.day_start("2026-03-10") + 12 * 3600
        peer = {"type": "user", "timestamp": stamp(t + 90), "origin": {"kind": "peer"}, "message": {"role": "user", "content": "<hc from=\"t2\">ready</hc>"}}
        notice = user(t + 20, "<task-notification>the build ended</task-notification>")
        report = "#4170 at 23c139404 has red tests of its own, please pass them to its worker"
        self.write(self.chats / "one.jsonl", user(t, ASKED), agent(t + 10, "Building now."), {**notice, "origin": {"kind": "task-notification"}},
                   agent(t + 60, REPLY), peer, agent(t + 100, "Merge the other one."), user(t + 200, "/sk:some-skill \n [from session-rotate] restarted"),
                   agent(t + 210, "Restarted."), user(t + 300, report), agent(t + 310, "Passed it on."))
        got = online_eval.sample_day("2026-03-10", 8, [str(self.config)], NIGHT)
        self.assertEqual(len(got), 1)
        self.assertIn("[FIRST REPLY]\nBuilding now.", got[0]["shown"])
        self.assertIn("[FINAL REPLY]\n" + REPLY, got[0]["shown"])
        self.assertNotIn("Merge the other one", got[0]["shown"])

    def test_a_no_without_a_real_quote_is_thrown_away(self):
        self.chat()
        for quote in ("this was never said by anyone", "", "run"):
            row = online_eval.run(model=answering({"first-lines-answer": "no"}, quote=quote), now=NIGHT, dry=True)
            self.assertEqual((row["no"], row["yes"], row["counts"]), (0, 0, {}), quote)
            self.assertGreater(row["thrown"], 0)
        row = online_eval.run(model=answering({"first-lines-answer": "no"}, quote="The  QUARTZ lantern\nis renamed."), now=NIGHT, dry=True)
        self.assertEqual((row["thrown"], row["counts"]), (0, {"first-lines-answer": {"yes": 0, "no": 1}}))  # case and spacing aside

    def test_an_excerpt_is_cut_and_at_most_forty_are_read(self):
        for i in range(50):
            self.chat(f"c{i:02}", asked=f"job {i} " + "x" * 9000, reply="y" * 9000)
        got = online_eval.sample_day("2026-03-10", 40, [str(self.config)], NIGHT)
        self.assertEqual(len(got), 40)
        self.assertEqual(len({e["chat"] for e in got}), 40)  # spread over chats before any chat gives a second one
        self.assertLess(max(len(e["shown"]) for e in got), 10_000)
        self.assertEqual(online_eval.run(n=100, model=answering({}), now=NIGHT, dry=True)["excerpts"], 40)

    def test_secrets_are_removed_before_anything_is_kept_or_sent(self):
        self.chat(asked=f"use this key {TOKEN} and write to someone@example.com", reply=f"Stored {TOKEN}. You can run the tests yourself now.")
        seen = []
        online_eval.run(model=answering({"first-lines-answer": "yes"}, seen=seen), now=NIGHT)
        kept = "".join(p.read_text() for p in self.state.rglob("*") if p.is_file())
        for text in ("\n".join(seen), kept):
            self.assertNotIn(TOKEN, text)
            self.assertNotIn("someone@example.com", text)
        self.assertIn("[secret]", "\n".join(seen))

    def test_a_failed_reading_is_no_pass(self):
        self.chat()
        row = online_eval.run(model=lambda *a: (None, {"error": "unreadable"}), now=NIGHT)
        self.assertEqual((row["ok"], row["read"], row["yes"], row["unread"]), (False, 0, 0, row["excerpts"]))
        self.assertIn("gave no usable answer", row["error"])
        self.assertEqual(online_eval.by_day(), {})
        self.assertIn("NOT READ", online_eval.line(row))

    def test_a_night_without_a_reading_is_written_down_as_such(self):
        self.chat()
        model = mock.Mock(side_effect=AssertionError("no call"))
        with mock.patch.object(quota_resume, "soft_stop", return_value=("five_hour", 97, 0)):
            limit = online_eval.run(model=model, now=NIGHT)
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "set"}):
            billed = online_eval.run(model=model, now=NIGHT)
        empty = online_eval.run("2026-01-01", model=model, now=NIGHT)
        self.assertEqual([r["error"] for r in online_eval.readings()],
                         ["the subscription is near its limit", "an API key is set, so a model call would bill", "no work to read that day"])
        self.assertEqual([r["ok"] for r in (limit, billed, empty)], [False, False, False])
        self.assertEqual(online_eval.by_day(), {})

    def test_a_dry_run_opens_no_row_sends_no_signal_and_counts_for_no_rate(self):
        self.chat()
        row = online_eval.run(model=answering({"first-lines-answer": "no"}, quote="quartz lantern is renamed"), now=NIGHT, dry=True)
        self.assertEqual((row["no"], online_eval.by_day(), self.rows(), self.log.exists()), (1, {}, {}, False))

    def test_a_signal_that_cannot_be_written_never_stops_the_reading(self):
        self.chat()
        with mock.patch.object(orchestrator_log, "signal", side_effect=RuntimeError("full")):
            row = online_eval.run(model=answering({"first-lines-answer": "yes"}), now=NIGHT)
        self.assertTrue(row["ok"])
        self.assertEqual(len(online_eval.by_day()), 1)

    def test_a_second_start_of_one_night_reads_nothing_again(self):
        self.chat()
        self.assertIn("yes", online_eval.nightly(model=answering({"first-lines-answer": "yes"}), now=NIGHT))
        self.assertIn("already read", online_eval.nightly(model=mock.Mock(side_effect=AssertionError("no call")), now=NIGHT))

    def test_a_saved_case_is_asked_again(self):
        self.chat()
        online_eval.run(model=answering({"first-lines-answer": "yes"}), now=NIGHT)
        with contextlib.redirect_stdout(io.StringIO()):
            online_eval.miss("2026-03-10", "e1", "first-lines-answer", "no")
            self.assertEqual(online_eval.cases(model=answering({"first-lines-answer": "yes"})), 1)
            self.assertEqual(online_eval.cases(model=answering({"first-lines-answer": "no"}, quote="quartz lantern is renamed")), 0)
            self.assertEqual(online_eval.cases(model=lambda *a: (None, {})), 3)


class Rows(Case):
    BAD, GOOD = (3, 3), (40, 0)

    def test_two_nights_under_80_open_one_row_and_refresh_it(self):
        self.assertEqual(self.read("2026-03-01", {"first-lines-answer": self.BAD}), ([], []))
        self.assertEqual(self.read("2026-03-02", {}), (["rule-miss-first-lines-answer"], []))
        row = self.rows()["rule-miss-first-lines-answer"]
        self.assertEqual((row["owner"], row["scope"], row["source"]), ("sub-orchestrator", "config", "real-use"))
        self.assertIn("Kept 3 of 6", row["item"])
        self.assertIn("report --question first-lines-answer", row["next"])
        self.assertEqual(self.read("2026-03-03", {"first-lines-answer": (0, 2)}), ([], []))
        self.assertEqual(len(self.rows()), 1)
        self.assertIn("Kept 3 of 8", self.rows()["rule-miss-first-lines-answer"]["item"])

    def test_one_bad_night_or_under_five_answers_or_a_gap_opens_nothing(self):
        self.read("2026-03-01", {"first-lines-answer": (0, 4), "every-point-answered": (9, 1)})
        self.read("2026-03-02", {})
        self.read("2026-03-04", {"short-and-plain": self.BAD})  # no reading on the 3rd
        self.assertEqual(self.rows(), {})

    def test_two_nights_over_90_close_it_and_one_or_a_partial_one_does_not(self):
        self.read("2026-03-01", {"first-lines-answer": self.BAD})
        self.read("2026-03-02", {})
        self.assertEqual(self.read("2026-03-03", {"first-lines-answer": (60, 8)})[1], [])
        self.assertEqual(self.read("2026-03-04", {})[1], [])  # two nights between 80% and 90% keep it open
        self.assertEqual(self.read("2026-03-05", {"first-lines-answer": (200, 0)})[1], [])  # one night over 90%
        self.assertEqual(self.read("2026-03-06", {}, ok=False)[1], [])
        self.assertEqual(self.read("2026-03-07", {})[1], [])  # the night before it was partial
        self.assertEqual(self.read("2026-03-08", {})[1], ["rule-miss-first-lines-answer"])
        self.assertEqual(self.rows()["rule-miss-first-lines-answer"]["state"], "closed")

    def test_a_closed_row_opens_again_only_on_later_work(self):
        self.read("2026-03-01", {"first-lines-answer": self.BAD})
        self.read("2026-03-02", {})
        obligations.store_add(self.config, dict(t="close", id="rule-miss-first-lines-answer", ts=online_eval.day_start("2026-03-03"), evidence="repaired"))
        self.assertEqual(self.read("2026-03-03", {}), ([], []))
        self.assertEqual(self.read("2026-03-04", {"first-lines-answer": self.BAD}), ([], []))
        self.assertEqual(self.read("2026-03-05", {}), (["rule-miss-first-lines-answer"], []))

    def test_at_most_five_rows_the_worst_by_kpi_order_first(self):
        ids = ["pick-has-numbers", "newest-word-wins", "short-and-plain", "claim-was-looked-at", "first-lines-answer", "root-cause-named", "live-result-looked-at"]
        self.read("2026-03-01", {q: self.BAD for q in ids})
        opened, _ = self.read("2026-03-02", {})
        by_kpi = sorted(ids, key=lambda i: next(q["kpi"] for q in online_eval.questions() if q["id"] == i))
        self.assertEqual(opened, [f"rule-miss-{q}" for q in by_kpi[:5]])
        self.assertEqual(self.read("2026-03-03", {})[0], [])
        self.assertEqual(len(self.rows()), 5)


class Public(Case):
    BAD = (3, 3)

    def test_nothing_of_a_chat_leaves_the_private_folders(self):
        self.chat()
        online_eval.run(model=answering({"first-lines-answer": "no"}, quote="quartz lantern is renamed"), now=NIGHT)
        self.read("2026-03-09", {"first-lines-answer": self.BAD})
        self.read("2026-03-11", {"first-lines-answer": self.BAD})
        self.assertTrue(self.rows())
        outside = self.log.read_text() + (self.config / obligations.STORE).read_text()
        for word in ("quartz", "lantern", "blue button"):
            self.assertNotIn(word, outside)

    def test_every_question_names_its_rule_and_holds_no_name(self):
        asked = online_eval.questions()
        self.assertTrue(25 <= len(asked) <= 35, len(asked))
        self.assertEqual(len({q["id"] for q in asked}), len(asked))
        root = HERE.parent
        for q in asked:
            self.assertEqual(set(q), {"id", "rule", "question", "applies", "kpi", "sample"}, q["id"])
            self.assertIn(q["sample"], ("reply", "task"))
            self.assertIn(q["kpi"], range(1, 11))
            self.assertTrue(q["question"].endswith("?"), q["id"])
            path, _, section = q["rule"].partition(" § ")
            text = (root / path).read_text()
            self.assertTrue(re.search(r"^(?:#{2,4} |\d+\. \*\*)" + re.escape(section), text, re.M), f"{q['id']}: no section {q['rule']}")
            self.assertNotIn("Simon", q["question"] + q["applies"])


class Nightly(unittest.TestCase):
    def night(self, **reader):
        import deps_update
        import herdr_update
        import machine_allocator
        import machine_health
        import usage_history
        spec = importlib.util.spec_from_file_location("nightly_under_test", HERE / "nightly_learning.py")
        nightly = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(nightly)
        others = [n for n in dir(nightly) if n.endswith("_kpi") and n != "rules_kpi"] + ["database_backup", "refusals", "cleanup"]
        patches = [mock.patch.object(nightly, n, return_value="stub") for n in others]
        patches += [mock.patch.object(nightly, "learn", return_value=0), mock.patch.object(herdr_update, "scheduled", return_value={}),
                    mock.patch.object(deps_update, "nightly", return_value=""), mock.patch.object(usage_history, "nightly", return_value=""),
                    mock.patch.object(machine_health, "start_due"), mock.patch.object(machine_allocator, "quiet_active", return_value=False),
                    mock.patch.object(online_eval, "nightly", **reader)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            mocks = [p.start() for p in patches]
            try:
                code = nightly.run("launchd")
            finally:
                for p in reversed(patches):
                    p.stop()
        return code, out.getvalue(), mocks[-1]

    def test_the_nightly_job_calls_it(self):
        code, said, reader = self.night(return_value="2026-03-10: 3 excerpts")
        reader.assert_called_once_with()
        self.assertEqual(code, 0)
        self.assertIn("rules read in real work: 2026-03-10: 3 excerpts", said)

    def test_a_crash_in_it_does_not_stop_the_night(self):
        code, said, _ = self.night(side_effect=RuntimeError("boom"))
        self.assertEqual(code, 0)
        self.assertIn("rules read in real work: failed: RuntimeError", said)


if __name__ == "__main__":
    unittest.main()
