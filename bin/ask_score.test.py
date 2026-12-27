#!/usr/bin/env python3
"""ask_score: a miss becomes a case nobody can remove, and a worse version of the check does not pass. The model is faked.

Run: python3 bin/ask_score.test.py
"""
import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
os.environ["AGENT_AUDITOR_STATE"] = _TMP.name
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ask_audit  # noqa: E402
import ask_score as sc  # noqa: E402

T = 1_800_000_000.0
ASK = {"key": "k1", "quote": "add the export button", "ask": "add the export button", "type": "do", "again": False, "config": False,
       "words": ["export", "button"], "prs": [], "t": T, "sid": "chat", "originals": []}
MERGED = {"id": "PR#1", "kind": "pr", "state": "merged", "t": T + 600, "made": T + 60, "text": "export button", "number": 1}


def judge(state, proof=("PR#1",)):
    return lambda system, text, tier: ({"verdicts": [{"id": "a1", "state": state, "proof": list(proof), "why": "because"}]}, {"tokens": 1})


class Scores(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        log = patch.dict(os.environ,AGENT_ORCHESTRATOR_LOG=str(self.state/"events.jsonl"))
        log.start();self.addCleanup(log.stop)
        p = patch.object(sc, "STATE", self.state)
        p.start()
        self.addCleanup(p.stop)

        q = patch.object(sc, "taken_back", return_value=0)
        self.reverts = q.start()
        self.addCleanup(q.stop)

    def judged(self, state, docs=(MERGED,), at=T + 3600, until=T + 3600, proof=("PR#1",)):
        row = {"at": at, "until": until, "docs": list(docs), "ask": {**ASK, "state": state, "proof": list(proof), "why": "x", "said": state}}
        sc.keep(self.state / "shown.jsonl", json.dumps(row) + "\n")

    def quiet(self, fn, *a, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = fn(*a, **kw)
        return code, out.getvalue()

    def mark(self, state):
        return self.quiet(sc.mark, argparse.Namespace(key="ask-k1", state=state, by="orchestrator", note=""))

    def cases(self, model):
        return self.quiet(sc.cases, None, model)

    def test_a_wrong_verdict_becomes_a_private_case_and_a_right_one_does_not(self):
        self.judged("done")
        self.assertIn("right", self.mark("done")[1])
        self.assertEqual(sc.saved(), {})
        for still_open in ("landed", "running", "waiting"):
            self.assertEqual(sc.result("done", still_open), "called done, was open")
        self.assertIn("called done, was open", self.mark("missing")[1])
        case, = sc.saved().values()
        self.assertEqual((case["should"], "state" in case["ask"], case["docs"][0]["id"]), ("missing", False, "PR#1"))
        path, = (self.state / "ask-cases").glob("*.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.mark("missing")
        self.assertEqual(len(sc.saved()), 1, "the same case once")
        self.assertEqual(self.quiet(sc.mark, argparse.Namespace(key="nope", state="done", by="", note=""))[0], 2)

    def test_a_version_that_calls_an_open_ask_done_does_not_pass(self):
        self.judged("done")
        self.mark("missing")
        code, out = self.cases(judge("done"))
        self.assertEqual(code, 1, out)
        self.assertIn("1 open asks called done", out)
        self.assertTrue(sc.problem(HERE.parent))
        self.assertEqual(self.cases(judge("missing", ()))[0], 0)
        self.assertEqual(sc.problem(HERE.parent), "")

    def test_a_wrong_verdict_is_forgotten_so_the_ask_is_judged_again(self):
        memory = ask_audit.Memory(self.state / "asks.json")
        memory.verdicts = {"k1": {"state": "done", "seen": "x"}, "k2": {"state": "done", "seen": "y"}}
        memory.filed = {"k1": "/shop"}
        memory.save()
        self.judged("done")
        self.mark("done")
        self.assertIn("k1", ask_audit.Memory(self.state / "asks.json").verdicts, "a right verdict stays")
        self.mark("missing")
        kept = ask_audit.Memory(self.state / "asks.json")
        self.assertEqual((sorted(kept.verdicts), kept.filed), (["k2"], {"k1": "/shop"}))

    def test_an_open_ask_called_done_in_any_try_fails_the_case(self):
        self.judged("missing")
        self.mark("done")
        self.judged("done")
        self.mark("missing")  # two cases on one ask: the last one is open
        for path in (self.state / "ask-cases").glob("*.json"):
            if json.loads(path.read_text())["should"] != "missing":
                path.unlink()
        answers = iter(["done", "missing", "missing"])
        code, out = self.cases(lambda *a: judge(next(answers), ("PR#1",))(*a))
        self.assertEqual((code, "1 open asks called done" in out), (1, True), out)

    def test_a_case_the_last_version_got_right_may_not_be_lost(self):
        self.judged("missing")
        self.mark("done")
        self.assertEqual(self.cases(judge("done"))[0], 0)
        code, out = self.cases(judge("missing", ()))
        self.assertEqual((code, "1 lost" in out), (1, True), out)

    def test_one_odd_answer_neither_passes_nor_fails_a_version(self):
        self.judged("missing")
        self.mark("done")
        answers = iter(["missing", "done", "done"])
        self.assertEqual(self.cases(lambda *a: judge(next(answers))(*a))[0], 0)

    def test_one_missing_answer_is_asked_again_and_a_full_limit_ends_the_run(self):
        self.judged("missing")
        self.mark("done")
        silent = iter([True])
        self.assertEqual(self.cases(lambda *a: (None, {"error": "TimeoutExpired"}) if next(silent, False) else judge("done")(*a))[0], 0)
        import quota_resume
        case = next((self.state / "ask-cases").glob("*.json"))
        for n in range(3 * sc.SIDE_BY_SIDE):
            sc.save_case({**json.loads(case.read_text()), "until": 2e9 + n})
        room, asked = iter([True, False]), []
        with mock.patch.object(quota_resume, "room_for_a_run", side_effect=lambda: next(room)), self.assertRaises(SystemExit) as why:
            self.cases(lambda *a: asked.append(1) or judge("done")(*a))
        self.assertIn(f"stopped after {2 * sc.SIDE_BY_SIDE} of", str(why.exception))
        self.assertEqual(len(asked), 2 * sc.SIDE_BY_SIDE)
        self.assertFalse(sc.problem(HERE.parent) == "" and len(sc.saved()) == len(asked), "half a run is no pass")
        with mock.patch.object(quota_resume, "room_for_a_run", return_value=True):
            code, out = self.cases(lambda *a: asked.append(1) or judge("done")(*a))
            self.assertEqual((code, len(asked)), (0, len(sc.saved())), "the next run goes on: no case is paid for twice")
            self.assertIn(f"{len(asked)} of {len(asked)} right", out)
            self.cases(lambda *a: asked.append(1) or judge("done")(*a))
            self.assertEqual(len(asked), 2 * len(sc.saved()), "a run that ended leaves nothing to go on from")

    def test_a_cause_written_after_a_run_settles_it_and_never_an_open_ask_called_done(self):
        self.judged("missing")
        self.mark("done")
        name = next((self.state / "ask-cases").glob("*.json")).stem
        code, out = self.cases(judge("missing", ()))
        self.assertEqual(code, 1)
        self.assertIn(f"  {name}: missing", out, "what the check said stands in the output")

        def settle():
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                return sc.main(["cases", "--settle"])
        self.assertEqual(settle(), 1, "no cause yet")
        with contextlib.redirect_stdout(io.StringIO()):
            sc.main(["open", name, "--why", "the saved texts hold no proof of it"])
        self.assertEqual(settle(), 0)
        self.assertEqual(sc.problem(HERE.parent), "")
        self.judged("done")
        self.mark("missing")
        for path in (self.state / "ask-cases").glob("*.json"):
            if json.loads(path.read_text())["should"] != "missing":
                path.unlink()
        self.assertEqual(self.cases(judge("done"))[0], 1)
        self.assertEqual(settle(), 1, "an open ask called done is no matter of a cause")

    def test_no_answer_is_no_pass(self):
        self.judged("missing")
        self.mark("done")
        with self.assertRaises(RuntimeError):
            self.cases(lambda *a: (None, {"error": "TimeoutExpired"}))
        self.assertTrue(sc.problem(HERE.parent))

    def test_an_ask_counts_as_listed_by_another_line_of_its_bullet_never_by_a_neighbour(self):
        case = {"text": "fix the export\n\n- 129 plan\n    - people travel for 2\n    - so gift another membership\n\n- hide all limits\n",
                "must_list": "129 plan"}
        ask = lambda quote, what: [{"quote": quote, "ask": what}]
        self.assertTrue(sc.lists(case, ask("129 plan - people travel for 2", "x")))
        self.assertTrue(sc.lists(case, ask("so gift another membership", "Give buyers of the 129 plan a second membership")))
        self.assertFalse(sc.lists(case, ask("so gift another membership", "Give every member a gift")), "another ask of the same bullet")
        self.assertFalse(sc.lists(case, ask("hide all limits", "Hide the limits of the 129 plan")), "another bullet")
        self.assertFalse(sc.lists(case, []))

    def test_an_ask_counts_as_listed_when_its_quote_holds_half_of_the_wanted_words_at_their_place(self):
        case = {"text": "- when they open the app the first time, read their orders and show them how much money they'd save if they buy it in one box."
                        " i think that can be done now, show it\n- show them how much money they'd pay\n", "must_list": "show them how much money they'd save if they buy it in one box"}
        ask = lambda quote: [{"quote": quote, "ask": "x"}]
        self.assertTrue(sc.lists(case, ask("when they open the app the first time, read their orders and show them how much money they'd save")))
        self.assertFalse(sc.lists(case, ask("read their orders and show them")), "two of the wanted words")
        self.assertFalse(sc.lists(case, ask("i think that can be done now, show it")), "the next ask of the same bullet")
        self.assertFalse(sc.lists(case, ask("show them how much money they'd pay")), "the same opening in another bullet")

    def test_cases_can_be_added_but_not_changed_or_removed(self):
        self.judged("missing")
        self.mark("done")
        self.cases(judge("done"))
        path, = (self.state / "ask-cases").glob("*.json")
        text = path.read_text()
        path.write_text(text.replace('"should": "done"', '"should": "missing"'))
        self.assertIn("changed or removed", self.cases(judge("done"))[1])
        self.assertIn("changed or removed", sc.problem(HERE.parent))
        path.unlink()
        self.assertIn("changed or removed", sc.problem(HERE.parent))
        path.write_text(text)
        self.assertEqual(sc.problem(HERE.parent), "")
        sc.save_case({"kind": "list", "text": "do x", "must_list": "do x"})
        self.assertIn("newer than", sc.problem(HERE.parent))

    def test_two_changes_taken_back_in_a_day_stop_the_third(self):
        self.judged("missing")
        self.mark("done")
        self.cases(judge("done"))
        self.reverts.return_value = 1
        self.assertEqual(sc.problem(HERE.parent), "")
        self.reverts.return_value = 2
        self.assertIn("until tomorrow", sc.problem(HERE.parent))

    def test_a_missed_ask_is_a_case_in_his_words_only(self):
        words = self.state / "words.txt"
        words.write_text("thanks. and add dark mode to the export page")
        self.assertEqual(self.quiet(sc.miss, argparse.Namespace(words=str(words), quote="buy more ads"))[0], 2)
        self.assertEqual(self.quiet(sc.miss, argparse.Namespace(words=str(words), quote="add dark mode"))[0], 0)
        listed = lambda quote: lambda system, text, tier: ({"asks": [{"from": "m1", "quote": quote, "ask": quote}] if quote else [], "nothing": [] if quote else ["m1"]}, {})  # noqa: E731
        code, out = self.cases(listed(""))
        self.assertEqual((code, "wrong without a cause" in out), (1, True), "three runs passed with the same 7 wrong: " + out)
        name = next(iter(sc.saved()))
        for bad in (["nope", "--why", "the list skips a thanked line"], [name, "--why", "hard"], [name, "--why", "a b c d", "--days", "15"]):
            self.assertEqual(self.quiet(sc.main, ["open", *bad])[0], 1, bad)
        self.assertEqual(self.cases(listed(""))[0], 1, "a refused mark opened the case")
        self.assertEqual(self.quiet(sc.main, ["open", name, "--why", "the list skips a line that opens with thanks"])[0], 0)
        code, out = self.cases(listed(""))
        self.assertEqual((code, "open, the list skips" in out, "0 of 1 right" in out), (0, True, True), out)
        self.assertEqual(sc.stands_open(time.time() + (sc.OPEN_D + 1) * 86400), {}, "a cause must run out")
        self.assertIn("0 of 1 right", self.cases(listed(""))[1])
        self.assertIn("1 of 1 right", self.cases(listed("add dark mode to the export page"))[1])

    def seed_command(self, argv):
        with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
            try:return sc.main(argv)
            except SystemExit as error:self.fail('known-answer CLI option is missing or refused: '+str(error.code))

    def test_mark_keep_saves_a_right_verdict_without_counting_it_wrong(self):
        self.judged('done')
        self.assertEqual(self.seed_command(['mark','ask-k1','done','--keep']),0)
        case,=sc.saved().values()
        self.assertEqual((case['kind'],case['should']),('verdict','done'))
        self.assertNotIn('state',case['ask'])
        mark,=sc.lines('ask-marks.jsonl')
        self.assertEqual(mark['result'],'right')

    def test_known_list_answer_is_saved_without_a_missed_mark_and_plain_miss_stays(self):
        words=self.state/'words.txt';words.write_text('please add dark mode to the export page')
        self.assertEqual(self.seed_command(['miss','--known','--words',str(words),'add dark mode']),0)
        case,=sc.saved().values()
        self.assertEqual((case['kind'],case['must_list']),('list','add dark mode'))
        self.assertEqual(sc.lines('ask-marks.jsonl'),[])
        self.assertEqual(self.seed_command(['miss','--words',str(words),'add dark mode']),0)
        mark,=sc.lines('ask-marks.jsonl')
        self.assertEqual(mark['result'],'missed')
        self.assertEqual(len(sc.saved()),1,'known and missed reuse the same immutable case')
        self.assertEqual(self.seed_command(['miss','--known','--words',str(words),'invented other request']),2)

    def test_empty_case_set_reports_seed_instructions_and_writes_no_run_line(self):
        old=json.dumps(dict(version='old-empty',right=[],wrong=[],passed=False))+'\n'
        sc.keep(self.state/'ask-case-runs.jsonl',old)
        model=lambda *a:self.fail('an empty set must make no model call')
        code,text=self.cases(model)
        self.assertEqual(code,1)
        self.assertIn('no saved cases yet: add known answers first (mark --keep, miss --known)',text)
        self.assertEqual((self.state/'ask-case-runs.jsonl').read_text(),old)
        self.assertFalse((self.state/'events.jsonl').exists(),'empty cases write no telemetry run line either')

    def test_problem_refuses_empty_set_even_with_a_planted_passing_receipt(self):
        sc.keep(self.state/'ask-case-runs.jsonl',json.dumps(dict(version=sc.version(HERE.parent),right=[],wrong=[],passed=True))+'\n')
        self.assertIn('no saved cases yet',sc.problem(HERE.parent))

    def test_the_score_counts_per_day_and_finds_false_alarms_itself(self):
        self.judged("missing", proof=())
        self.judged("done", at=T + 7200, until=T + 7200)
        self.assertEqual(sc.late_proof(), [(T + 3600, "k1")], "the merge was there before it was called missing")
        self.mark("done")
        out = self.quiet(sc.score, argparse.Namespace(days=14), T + 9000)[1]
        self.assertIn(": 1 of 1 asks called open were already settled; by hand: 100% right of 1 marked, 1 right", out)
        self.assertIn("1 settled called open", out)

    def test_errors_found_by_themselves_are_no_share_of_right_ones(self):
        self.judged("missing", proof=())
        self.judged("done", at=T + 7200, until=T + 7200)
        log = self.state / "seen.jsonl"
        with patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(log)}):
            self.quiet(sc.score, argparse.Namespace(days=14), T + 9000)
            self.assertFalse(log.exists(), "a day that isn't over writes no number")
            out = self.quiet(sc.score, argparse.Namespace(days=14), T + 9000 + 86400)[1]
        self.assertIn("1 of 1 asks called open were already settled; by hand: none marked", out)
        self.assertNotIn("% right", out)
        row = json.loads(log.read_text())
        self.assertEqual((row["t"], row["share"]), ("ask-score", 1.0))

    def test_the_two_kinds_of_error_are_counted_apart(self):
        for was, should, want in (("dropped", "waiting", "open called settled"), ("kept", "missing", "open called settled"), ("missing", "done", "settled called open"),
                                  ("running", "answered", "settled called open"), ("missing", "running", ""), ("answered", "done", ""), ("done", "done", ""),
                                  ("landed", "missing", "open called settled"), ("landed", "done", ""), ("done", "landed", "open called settled"), ("missing", "landed", "")):
            self.assertEqual(sc.error(was, should), want, (was, should))
        for was, should in (("dropped", "waiting"), ("missing", "done"), ("claimed", "done"), ("done", "done")):
            self.judged(was)
            self.mark(should)
        out = self.quiet(sc.score, argparse.Namespace(days=14), T + 9000)[1]
        self.assertIn("1 open called settled (must be 0), 2 settled called open", out)

    def test_a_run_whose_check_changed_meanwhile_leaves_no_pass(self):
        """27 Dec 2026: the version was read at the end, so an edit during the run would have counted as passed."""
        with patch.object(sc, "saved", return_value={"one": {"should": "done"}}), patch.object(sc, "tampered", return_value=[]), \
                patch.object(sc, "run_case", return_value=(True, "")), patch.object(sc, "version", side_effect=["old", "new"]):
            self.assertEqual(sc.cases(None), 1)
        self.assertFalse(Path(self.state, "ask-case-runs.jsonl").exists())

    def test_a_run_of_the_cases_prints_both_numbers(self):
        self.judged("missing")
        self.mark("done")
        self.assertIn("0 open called settled (must be 0), 1 settled called open", self.cases(judge("missing", ()))[1])
        self.assertIn("0 open called settled (must be 0), 0 settled called open", self.cases(judge("done"))[1])

    def test_a_repeated_open_verdict_counts_with_its_own_time(self):
        """The proof (T + 600) came after the first open verdict and before the one that repeated it: that repeat was the false alarm."""
        self.judged("missing", docs=(), at=T + 60, until=T + 60, proof=())
        sc.keep(self.state / "shown.jsonl", json.dumps({"at": T + 1200, "until": T + 1200, "again": "k1"}) + "\n")
        sc.keep(self.state / "shown.jsonl", json.dumps({"at": T + 1300, "until": T + 1300, "again": "unknown"}) + "\n")
        self.judged("done", at=T + 2400, until=T + 2400)
        self.assertEqual(sc.late_proof(), [(T + 1200, "k1")])
        self.assertEqual(self.mark("done")[0], 0)

    def test_work_finished_later_is_no_false_alarm(self):
        self.judged("missing", proof=())
        self.judged("done", docs=[{**MERGED, "t": T + 5000}], at=T + 7200, until=T + 7200)
        self.assertEqual(sc.late_proof(), [])


class RevertsOfToday(unittest.TestCase):
    def test_only_reverts_of_the_check_count_and_an_unreadable_history_is_no_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            git = lambda *a: subprocess.run(["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *a], check=True, capture_output=True)  # noqa: E731
            git("init", "-q")
            with self.assertRaises(RuntimeError):
                sc.taken_back(tmp)
            (Path(tmp) / "bin").mkdir()
            for name, subject in (("ask_audit.py", "feat: one"), ("ask_audit.py", "revert(config): auto-revert abc123, the post-merge suite failed"),
                                  ("ask_audit.py", 'Revert "revert(config): auto-revert abc123, the post-merge suite failed"'), ("other.py", "revert(config): auto-revert def456")):
                (Path(tmp) / "bin" / name).write_text(subject)
                git("add", "-A")
                git("commit", "-qm", subject)
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            self.assertEqual(sc.taken_back(tmp), 1)


class TheRunKeepsWhatItSaw(unittest.TestCase):
    def test_a_verdict_leaves_its_evidence_behind_and_practice_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in (Path(tmp) / "asks.json", None):
                ask_audit.judge([{**ASK, "id": "a1"}], ask_audit.Proof([MERGED]), T + 3600, judge("done"),
                                dict.fromkeys(("calls", "tokens", "failed", "not his words", "kept"), 0), ask_audit.Memory(path))
            row, = map(json.loads, (Path(tmp) / "shown.jsonl").read_text().splitlines())
            self.assertEqual((row["ask"]["state"], row["docs"][0]["id"], (Path(tmp) / "shown.jsonl").stat().st_mode & 0o777), ("done", "PR#1", 0o600))


if __name__ == "__main__":
    unittest.main()
