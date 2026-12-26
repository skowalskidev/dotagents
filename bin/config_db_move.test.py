#!/usr/bin/env python3
"""bin/config_db_move.py on a real empty Postgres: every record arrives once with its exact words, and a difference is seen."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("setup_test", HERE / "config_db_setup.test.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
import config_db_move as mv  # noqa: E402

WORDS = "yes, merge it; it's \"done\"\nand 100% of the $$ stays"


class Move(base.Real):
    def setUp(self):
        super().setUp()
        base.call(*base.SETUP)
        self.root = self.tmp / "project"
        (self.root / ".context").mkdir(parents=True)
        self.lines = [dict(t="decision", id="d1", ts="2026-12-20T10:00:00Z", quote=WORDS, sig="s1", session="a", action="merge", target="#1", condition="checks pass"),
                      dict(t="decision", id="d2", ts="2026-12-21T10:00:00Z", quote="hold #2", sig="s2", session="a", action="hold", target="#2"),
                      dict(t="standing", id="d3", ts="2026-12-22T10:00:00Z", quote="always say it short", sig="s3", session="b", action="short"),
                      dict(t="queued", pr="1", sig="s1", ts="2026-12-20T10:01:00Z"), dict(t="cancel", id="d2", reason="asked again", sig="s2", ts="2026-12-23T10:00:00Z")]
        self.write()
        self.rows = {"a": dict(id="a", state="open", item="Build the list", next="start", owner="t9", source="request"),
                     "b": dict(id="b", state="blocked", item="Pick a colour", owner="Simon", source="request"),
                     "c": dict(id="c", state="closed", item="Old", owner="t9", reason="done")}
        state = mock.patch.object(mv.obligations, "store_state", side_effect=lambda root: (self.rows, {}))
        state.start()
        self.addCleanup(state.stop)
        here = mock.patch.object(mv.db, "profile_here", return_value="personal")
        here.start()
        self.addCleanup(here.stop)

    def write(self):
        (self.root / ".context/decisions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in self.lines))

    def say(self, command):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            code = mv.main([command, str(self.root)])
        return code, out.getvalue()

    def test_every_record_arrives_once_and_a_difference_is_seen(self):
        self.assertEqual(self.say("compare")[0], 1)
        code, said = self.say("run")
        self.assertEqual((code, said.splitlines()[0]), (0, "moved: 3 words, 4 decisions, 2 tasks, 0 finished"), said)
        self.assertNotIn("merge it", said)
        self.assertIn("moved: 0 words, 0 decisions, 0 tasks, 0 finished", self.say("run")[1])
        rows = mv.db.query("personal", "orchestrator", "select json_agg(words) from config.ask;")
        self.assertIn(WORDS, rows)
        seen = mv.db.query("personal", "orchestrator", "select json_agg(json_build_array(title, status, needs_level)) from config.task;")
        self.assertEqual(sorted(seen), [["Build the list", "open", None], ["Pick a colour", "waiting", "human"]])
        # Closed in the files since: finished here too, a settled question included.
        for name in ("a", "b"):
            self.rows[name].update(state="closed", reason="seen {working}")
        code, said = self.say("compare")
        self.assertIn("2 extra", said)
        self.assertEqual((code, self.say("run")), (1, (0, "moved: 0 words, 0 decisions, 0 tasks, 2 finished\nwords: 3 on both sides\ndecisions: 4 on both sides\n"
                                                       "tasks: 0 on both sides\n")))
        # An order that a program or an agent ended says so; only a quoted retraction counts as the human's.
        self.assertEqual(mv.db.query("personal", "orchestrator", "select json_agg(json_build_array(certainty, why)) from config.decision where choice = 'cancelled';"),
                         [["guess", "not the human's words: asked again"]])
        self.lines[-1]["reason"] = "retracted: no, leave it"
        self.write()
        self.assertEqual([(r["certainty"], r["why"]) for r in mv.orders(self.root)[1].values() if r["choice"] == "cancelled"], [("sure", "retracted: no, leave it")])
        self.lines[-1]["reason"] = "asked again"
        self.write()
        # The question ends as taken back, and no decision was written in the human's name.
        ends = mv.db.query("personal", "orchestrator", "select json_agg(json_build_array(title, status, outcome) order by title) from config.task;")
        self.assertEqual(ends, [["Build the list", "done", "closed: seen {working}"], ["Pick a colour", "dropped", "settled in the files: closed: seen {working}"]])
        self.assertEqual(mv.db.query("personal", "orchestrator", "select json_agg(n) from (select count(*) n from config.decision) x;"), [4])
        # One changed word in a file that must never change is a difference.
        self.lines[0]["quote"] = WORDS.replace("yes", "no")
        self.write()
        code, said = self.say("compare")
        self.assertEqual(code, 1)
        self.assertIn("1 different", said)
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": f"{folder}/log.jsonl"}):
            self.say("compare")
            row = json.loads(Path(folder, "log.jsonl").read_text())
        self.assertEqual((row["t"], row["profile"], row["off"]), ("config-db-compare", "personal", 1))

    def test_the_night_moves_each_named_project_and_says_what_differs(self):
        self.assertEqual(mv.nightly(), "no project is moving")
        (mv.db.files() / "moving").write_text(f"{self.root}\n\n")
        self.assertEqual(mv.nightly(), "project equal on both sides")
        self.assertEqual(self.say("compare")[0], 0)
        self.lines[0]["quote"] = "changed after the fact"
        self.write()
        said = mv.nightly()
        self.assertTrue(said.startswith("project DIFFERS: ") and "1 different" in said, said)
        self.assertNotIn("changed after", said)


for inherited in [n for n in dir(base.Real) if n.startswith("test_")]:
    setattr(Move, inherited, None)  # only the empty server is shared; those tests run in their own file
if __name__ == "__main__":
    unittest.main()
