#!/usr/bin/env python3
"""bin/guard_precision.py: which stop was right, wrong or unknown, and which guard a night takes out."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import guard_precision as gp  # noqa: E402

NOW = 1_800_000_000
DAY = 86400
iso = lambda at: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))  # noqa: E731


class Night(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state, self.chats = self.root / "state", self.root / "chats"
        for name in ("contracts", "hooks", "state/config-events", "chats/p"):
            (self.root / name).mkdir(parents=True)
        (self.root / "contracts/bash_guards.json").write_text(json.dumps({"handlers": [
            {"command": "$HOME/.agents/hooks/soft.py"}, {"command": "$HOME/.agents/hooks/hard.py", "hard_stop": "lost data"}]}))
        self.commit(200)
        self.rows, self.lines = [], []
        self.log = self.root / "log.jsonl"
        for patch in (mock.patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(self.log)), mock.patch.object(gp.config_events, "STATE", self.state / "config-events"),
                      mock.patch("blocked_work.roots", return_value={self.chats}), mock.patch.object(gp.config_events, "PROJECTS", str(self.chats))):
            patch.start()
            self.addCleanup(patch.stop)

    def commit(self, days_ago):
        for name in ("soft.py", "hard.py"):
            (self.root / "hooks" / name).write_text(f"# {days_ago}\n")
        when = f"{NOW - days_ago * DAY} +0000"
        env = {**os.environ, "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when, "GIT_CONFIG_GLOBAL": "/dev/null"}
        for args in (["init", "-q"], ["add", "hooks"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "guards"]):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, env=env)

    def stop(self, guard, days_ago, command, ran_later=False, verdict=None, by=("nightly",)):
        n = len(self.rows)
        chat = self.chats / f"p/{n}.jsonl"
        call = lambda i: {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"c{i}", "name": "Bash", "input": {"command": command}}]}}  # noqa: E731
        said = lambda i, text, bad: {"type": "user", "uuid": f"u{n}-{i}", "message": {"content": [  # noqa: E731
            {"type": "tool_result", "tool_use_id": f"c{i}", "is_error": bad, "content": text}]}}
        lines = [call(0), said(0, "PreToolUse:Bash hook error: [x]: no", True)] + ([call(1), said(1, "done", False)] if ran_later else [])
        chat.write_text("".join(json.dumps(x) + "\n" for x in lines))
        self.rows.append(dict(id=f"id{n}", ts=iso(NOW - days_ago * DAY), kind="hook_block", component=guard, outcome="denied", hook_event="PreToolUse",
                              reason="no", source_ref=dict(file=f"p/{n}.jsonl", uuid=f"u{n}-0", offset=0)))
        if verdict:
            marks = gp._json(self.state / "guard-verdicts.json")
            gp._save(self.state / "guard-verdicts.json", {**marks, f"id{n}": {"verdict": verdict, "why": "read", "by": {who: "read" for who in by}}})
        by = {}
        for r in self.rows:
            by.setdefault(r["ts"][:7], []).append(r)
        for month, rows in by.items():
            (self.state / f"config-events/events-{month}.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))

    def leaving(self):
        return gp.leaving(self.state, self.root, NOW)

    def test_a_stop_is_wrong_when_the_same_command_ran_later_and_unknown_is_never_right(self):
        with mock.patch("config_events.deny_reason", side_effect=lambda text: "no" if "hook error" in text else None):
            self.stop("hooks/soft.py", 1, "ls a", ran_later=True)
            self.stop("hooks/soft.py", 1, "ls b")
            self.stop("hooks/hard.py", 1, "rm c", ran_later=True)
            self.stop("hooks/hard.py", 1, "rm d", verdict="right")
            self.stop("hooks/soft.py", 30, "ls e", ran_later=True)
            got = gp.report(7, self.state, self.root, NOW)
        self.assertEqual({k: got[k] for k in ("wrong", "right", "unknown", "later")}, {"wrong": 1, "right": 1, "unknown": 1, "later": 1})
        self.assertIn("1 known (goal 0), 1 right stops, 2 unjudged", gp.line(got))

    def chat(self, name, *lines, add=False):
        path = self.chats / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a" if add else "w") as out:
            out.write("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines))

    def said(self, uuid, text, at=NOW - 60, bad=True, tool="t"):
        """A call and its answer, as a chat holds them."""
        stamp = iso(at)[:-1] + ".500Z"
        return ({"type": "assistant", "timestamp": stamp, "message": {"content": [{"type": "tool_use", "id": tool + uuid, "name": "Bash", "input": {"command": "ls " + tool}}]}},
                {"type": "user", "uuid": uuid, "timestamp": stamp, "message": {"content": [{"type": "tool_result", "tool_use_id": tool + uuid, "is_error": bad, "content": text}]}})

    def ask(self, *words):
        out = io.StringIO()
        with mock.patch.dict(os.environ, AGENT_GUARD_STATE=str(self.state)), mock.patch.object(gp.time, "time", return_value=NOW), \
                mock.patch.object(gp, "guards", return_value={gp.config_events.UNATTRIBUTED: ""}), contextlib.redirect_stdout(out):
            gp.main(list(words))
        return out.getvalue().splitlines()

    def test_a_stop_counts_once_however_many_chats_carry_it(self):
        """30 Dec 2026: one stop stood four times in the list, once per copy of its chat."""
        no = "PreToolUse:Bash hook error: Blocked: no "
        first, twin, helper = self.said("u1", no + "one"), self.said("u2", no + "one"), self.said("u3", no + "helper", NOW - 30)
        self.chat("p/a.jsonl", *first, *twin)
        self.chat("p/b.jsonl", *first, *twin, *self.said("u9", "done", NOW - 50, bad=False))
        self.chat("p/a/subagents/agent-x.jsonl", *helper)
        self.assertIn("2 known (goal 0), 0 right stops, 1 unjudged", self.ask("report")[0], "both ran later in one of the copies")
        newest = self.ask("read", "--newest")
        self.assertEqual([("helper" in x, "agent-x" in x) for x in newest], [(True, True), (False, False), (False, False)], "read at once, a helper's own chat too")
        copy = [r["id"] for r in gp.config_events.query("hook_block", 0, self.state / "config-events") if r["source_ref"]["uuid"] == "u1"][-1]
        with mock.patch("nightly_landing.origin", return_value="nightly"):
            self.ask("mark", copy, "right", "read")
        self.assertEqual(len(self.ask("read", "--newest")), 2, "a mark on one copy is a mark on the stop")
        marks = gp._json(self.state / "guard-verdicts.json")
        gp._save(self.state / "guard-verdicts.json", {copy: mark for mark in marks.values()})
        with mock.patch("nightly_landing.origin", return_value="attended"), mock.patch.dict(os.environ, CLAUDE_CODE_SESSION_ID="two"):
            self.assertEqual(len(self.ask("read", "--newest")), 2, "the log was built anew and holds another copy first")
            self.assertIn("1 known (goal 0), 1 right stops", self.ask("report")[0])
            self.ask("mark", copy, "right", "read too")
        self.assertEqual([sorted(m["by"]) for i, m in gp._json(self.state / "guard-verdicts.json").items() if i != copy], [["nightly", "two"]])

    def test_the_number_says_what_it_leaves_out(self):
        other = self.root / "other"
        no = "PreToolUse:Bash hook error: Blocked: no"
        with mock.patch("blocked_work.roots", return_value={self.chats, other}):
            self.assertNotIn("left out", self.ask("report")[0])
            self.chat("../other/p/a.jsonl", *self.said("u1", no), *self.said("u2", no, NOW - 9 * DAY), *self.said("u3", "says PreToolUse: too"))
            os.utime(other / "p/a.jsonl", (NOW, NOW))
            self.assertIn("records of stops there: 1", self.ask("report")[0])

    def test_two_runs_that_save_at_once_use_two_files(self):
        used = []
        with mock.patch.object(gp.os, "replace", side_effect=lambda part, path: used.append(part)):
            for pid in (1, 2):
                with mock.patch.object(gp.os, "getpid", return_value=pid):
                    gp._save(self.state / "x.json", {})
        self.assertEqual(len(set(used)), 2)

    def test_what_was_read_of_a_chat_is_not_read_again(self):
        import blocked_work
        self.chat("p/a.jsonl", *self.said("u1", "PreToolUse:Bash hook error: Blocked: no"))
        count = lambda days: gp.report(days, self.state, self.root, NOW)["later"]  # noqa: E731
        with mock.patch.object(blocked_work, "calls", side_effect=blocked_work.calls) as read, mock.patch.object(blocked_work, "TAIL", 200):
            gp.config_events.update(state=self.state / "config-events")
            self.assertEqual((count(7), count(7), read.call_count), (0, 0, 1))
            was = (self.chats / "p/a.jsonl").stat().st_size
            self.chat("p/a.jsonl", *self.said("u5", "done", bad=False, tool="other"), *self.said("u6", "done", bad=False), add=True)
            self.assertEqual((count(7), read.call_args.args[1]), (1, was), "from where the last look ended")
            self.chat("p/a.jsonl", *self.said("u7", "done", bad=False), add=True)
            self.assertEqual((count(7), read.call_count), (1, 2), "it ran: nothing more to look for")

    def test_wrong_too_often_leaves_and_one_in_ten_stays(self):
        for i in range(10):
            self.stop("hooks/soft.py", 5, f"ls {i}", verdict="wrong" if i < 1 else "right")
        self.assertEqual(self.leaving(), {}, "1 of 10 is not more than 1 in 10")
        self.stop("hooks/soft.py", 5, "ls x", verdict="wrong")
        self.assertEqual(self.leaving(), {"hooks/soft.py": "wrong in 2 of 11 judged stops"})

    def test_few_stops_leave_only_when_more_were_wrong_and_a_repair_starts_anew(self):
        self.stop("hooks/soft.py", 5, "ls 1", verdict="right")
        self.stop("hooks/soft.py", 5, "ls 2", verdict="wrong")
        self.assertEqual(self.leaving(), {})
        self.stop("hooks/soft.py", 5, "ls 3", verdict="wrong")
        self.assertEqual(list(self.leaving()), ["hooks/soft.py"])
        self.commit(2)
        self.assertEqual(self.leaving(), {}, "the wrong stops came before its last change")

    def test_never_right_needs_90_days_of_records_and_a_reader(self):
        self.stop("hooks/hard.py", 60, "rm x")
        self.stop("hooks/soft.py", 60, "ls 1")
        self.assertEqual(self.leaving(), {}, "60 days of records say nothing")
        self.stop("hooks/hard.py", 100, "rm y")
        self.assertEqual(self.leaving(), {}, "a stop nobody read is a gap, not a verdict")
        gp._save(self.state / "guard-verdicts.json", {"id1": {"verdict": "wrong", "why": "read", "by": {"nightly": "read"}}})
        self.commit(20)
        self.assertEqual(self.leaving(), {"hooks/soft.py": "no right stop in 90 days, 1 stops"})

    def test_one_agent_takes_no_guard_out(self):
        for n in range(12):
            self.stop("hooks/soft.py", 1, f"ls {n}", verdict="wrong", by=("one",))
        self.assertEqual(self.leaving(), {}, "however often it says so")
        marks = gp._json(self.state / "guard-verdicts.json")
        gp._save(self.state / "guard-verdicts.json", {**marks, "id0": dict(marks["id0"], by={"one": "read", "two": "read too"})})
        self.assertIn("hooks/soft.py", self.leaving(), "a second session agrees")
        gp._save(self.state / "guard-verdicts.json", {**marks, "id0": dict(marks["id0"], by={"nightly": "read"})})
        self.assertIn("hooks/soft.py", self.leaving(), "the nightly reading says so")

    def test_commands_that_ran_again_take_no_guard_out_and_a_reader_sees_them(self):
        for n in range(12):
            self.stop("hooks/soft.py", 1, f"ls {n}", ran_later=True)
        self.assertEqual(self.leaving(), {}, "nobody read one")
        self.assertEqual(gp.report(7, self.state, self.root, NOW)["wrong"], 12, "the number still counts them")
        out = io.StringIO()
        with mock.patch.dict(os.environ, AGENT_GUARD_STATE=str(self.state)), mock.patch.object(gp.time, "time", return_value=NOW), \
                mock.patch.object(gp, "guards", return_value={"hooks/soft.py": ""}), contextlib.redirect_stdout(out):
            gp.main(["read"])
        self.assertEqual(len(out.getvalue().splitlines()), 12, "the reader gets them")

    def test_a_guard_somebody_took_back_stays_until_new_stops_speak_against_it(self):
        for n in range(12):
            self.stop("hooks/soft.py", 3, f"ls {n}", verdict="wrong")
        self.assertIn("taken out: hooks/soft.py", gp.night(self.state, self.root, NOW - DAY))
        gp._save(self.state / "guards-out.json", {})
        for later in (NOW, NOW + 200 * DAY):
            self.assertNotIn("taken out", gp.night(self.state, self.root, later), "nothing new speaks against it")
        self.stop("hooks/soft.py", 0, "ls new", verdict="wrong")
        self.assertIn("taken out: hooks/soft.py", gp.night(self.state, self.root, NOW + DAY), "a new one does")

    def test_a_hard_stop_never_leaves_and_the_night_says_what_it_took_out(self):
        for i in range(12):
            self.stop("hooks/hard.py", 5, f"rm {i}", verdict="wrong")
        self.assertEqual(self.leaving(), {})
        self.stop("hooks/soft.py", 5, "ls 1", verdict="wrong")
        said = gp.night(self.state, self.root, NOW)
        self.assertIn("taken out: hooks/soft.py (wrong in 1 of 1 judged stops)", said)
        self.assertEqual(list(gp._json(self.state / "guards-out.json")), ["hooks/soft.py"])
        self.assertIn("Guard taken out: hooks/soft.py", gp.morning(self.state, NOW + 3600))
        self.assertEqual(gp.morning(self.state, NOW + 2 * DAY), "")
        row = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((row["t"], row["wrong"], list(row["out"])), ("guard-refusals", 13, ["hooks/soft.py"]))
        self.assertNotIn("taken out", gp.night(self.state, self.root, NOW + DAY), "once")

    def test_a_reader_marks_one_stop(self):
        self.stop("hooks/soft.py", 1, "ls 1")
        with mock.patch.dict(os.environ, AGENT_GUARD_STATE=str(self.state)), mock.patch.object(gp.time, "time", return_value=NOW), \
                contextlib.redirect_stderr(io.StringIO()):
            for who, started, why in (("one", "attended", "it would have deleted a branch"), ("two", "attended", "the branch had work"), ("three", "attended", " "),
                                      ("", "attended", "nobody knows who"), ("four", "nightly", "read in its chat")):
                with mock.patch.dict(os.environ, AGENT_NIGHTLY_LEARNING="1", CLAUDE_CODE_SESSION_ID=who, CODEX_THREAD_ID=""), \
                        mock.patch("nightly_landing.origin", return_value=started):
                    gp.main(["mark", "id0", "right", why])
            with self.assertRaises(SystemExit):
                gp.main(["mark", "nothing", "right", "x"])
        self.assertEqual(gp._json(self.state / "guard-verdicts.json")["id0"]["verdict"], "right")
        self.assertEqual(gp._json(self.state / "guard-verdicts.json")["id0"]["by"],
                         {"one": "it would have deleted a branch", "two": "the branch had work", "nightly": "read in its chat"},
                         "the variable makes no night, and who gave no reason or no name does not count")

    def test_every_live_guard_names_its_harm_or_can_leave(self):
        words = {"hooks/work-resource-guard.sh": "access", "hooks/secret-echo-guard.py": "secrets", "hooks/process-kill-guard.py": "lost data",
                 "hooks/view-focus-guard.py": "access", "hooks/merge-record-guard.py": "merge word", "hooks/outbound-message-guard.py": "messages to people",
                 "bin/quota_resume.py": "limit he set"}
        got = gp.guards()
        for guard, harm in words.items():
            self.assertIn(harm, got.get(guard, "the guard is gone"), guard)


if __name__ == "__main__":
    unittest.main()
