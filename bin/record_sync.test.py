#!/usr/bin/env python3
"""bin/record_sync.py on a real empty Postgres: each machine's lines go in once, a lost file comes back whole, and nothing waits."""
import concurrent.futures
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("setup_test", HERE / "config_db_setup.test.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
import record_sync as rs  # noqa: E402


class Off(unittest.TestCase):
    def test_a_folder_that_is_not_shared_starts_nothing(self):
        with mock.patch.object(rs, "shared", return_value=["/elsewhere"]), mock.patch.object(rs.subprocess, "Popen") as start:
            self.assertFalse(rs.poke("/here"))
        start.assert_not_called()
        with mock.patch.object(rs, "shared", return_value=[str(Path("/here").resolve())]), mock.patch.object(rs.subprocess, "Popen", side_effect=OSError) as start, \
                mock.patch.dict(os.environ):
            os.environ.pop("AGENT_DELEGATED_WORKER", None)
            self.assertFalse(rs.poke("/here"))  # a failed start costs the caller nothing
        start.assert_called_once()


class Keys(unittest.TestCase):
    def test_a_commit_or_signature_is_no_key_and_a_key_still_is(self):
        commit, signature = "a1" * 20, "b2" * 32
        for line in (json.dumps(dict(t="decision", head=commit, sig=signature)), f"merged as {commit}", "skowalskidev/project", "pkg-config-files"):
            self.assertFalse(rs.private(line), line)
        for line in (f"token: {commit}", json.dumps(dict(api_key=signature)), "ghp_" + "Ab1" * 12, "sk-" + "a1B2" * 8, "sk_live_" + "9z" * 12, "Ab1/" * 10):
            self.assertTrue(rs.private(line), line)


class Sync(base.Real):
    def setUp(self):
        super().setUp()
        base.call(*base.SETUP)
        self.sides = {}
        for machine in ("one", "two"):
            root = self.tmp / f"{self.id()}-{machine}"
            (root / ".context").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "remote", "add", "origin",
                            {"one": f"git@example.com:Me/{self._testMethodName}.git", "two": f"https://example.com/me/{self._testMethodName}"}[machine]], check=True)
            self.sides[machine] = root

    def on(self, machine):
        return mock.patch.dict(os.environ, CONFIG_DB_MACHINE=machine, CONFIG_DB_STATE=str(self.tmp / "state" / f"{self.id()}-{machine}"))

    def write(self, machine, store, *lines):
        with rs.path_of(self.sides[machine], store).open("a", encoding="utf-8") as stream:
            stream.write("".join(x + "\n" for x in lines))

    def lines(self, machine, store):
        return rs.whole_lines(rs.path_of(self.sides[machine], store))[0]

    def run_on(self, machine):
        with self.on(machine):
            return rs.run(self.sides[machine], "personal")

    def check(self, machine):
        with self.on(machine):
            return rs.check(self.sides[machine], "personal")

    def test_every_machine_sends_its_lines_once_and_none_gets_anothers(self):
        said = '{"t": "decision", "quote": "it\'s \\"done\\", 100% ünd $$", "sig": "s1"}'
        mine = ['{"id": "a", "owner": "t17"}', '{"id": "b", "owner": "t17"}', '{"note": "password: hunter2"}']
        self.write("one", "decisions", said)
        self.write("one", "obligations", *mine)
        self.assertEqual(self.run_on("one"), {"decisions": (1, 0), "obligations": (2, 0)})
        self.assertEqual(self.run_on("one"), {"decisions": (0, 0), "obligations": (0, 0)})
        # `t17` is another terminal on the other machine: the first machine's rows never stand in its files.
        self.write("two", "obligations", '{"id": "c", "owner": "t17"}')
        self.assertEqual(self.run_on("two"), {"decisions": (0, 0), "obligations": (1, 0)})
        self.assertEqual((self.lines("two", "decisions"), self.lines("two", "obligations")), ([], ['{"id": "c", "owner": "t17"}']))
        self.run_on("one")
        self.assertEqual((self.lines("one", "decisions"), self.lines("one", "obligations")), ([said], mine))
        self.assertEqual((self.check("one"), self.check("two")["obligations"]), ({"decisions": (1, 0, 0), "obligations": (2, 0, 0)}, (1, 0, 0)))
        # The compaction writes the file anew without old lines: nothing comes back, and a new line still goes out.
        rs.path_of(self.sides["one"], "obligations").write_text('{"id": "b", "owner": "t17"}\n{"id": "d"}\n')
        self.assertEqual(self.run_on("one")["obligations"], (1, 0))
        self.assertEqual(self.check("one")["obligations"], (2, 0, 0))
        # Half a line, from a writer that was stopped, goes out once it is whole.
        with rs.path_of(self.sides["two"], "obligations").open("a") as stream:
            stream.write('{"id": "e"')
        self.assertEqual(self.run_on("two")["obligations"], (0, 0))
        self.write("two", "obligations", "}")
        self.assertEqual(self.check("two")["obligations"], (1, 1, 0))
        self.assertEqual(self.run_on("two")["obligations"], (1, 0))
        self.assertEqual(self.check("two")["obligations"], (2, 0, 0))

    def test_a_check_names_the_lines_that_stay_and_fails_when_they_are_many(self):
        self.write("one", "obligations", '{"id": "a"}', '{"note": "password: hunter2"}')
        self.run_on("one")
        def said():
            out = io.StringIO()
            with self.on("one"), mock.patch.object(rs.db, "profile_here", return_value="personal"), contextlib.redirect_stdout(out):
                return rs.main(["check", str(self.sides["one"])]), out.getvalue()
        code, text = said()
        self.assertEqual((code, "kept here, they look like a password or key: 1 obligations" in text), (0, True), text)
        self.write("one", "obligations", *(f'{{"id": {i}, "note": "password: x{i}"}}' for i in range(30)))
        self.assertEqual(said()[0], 1)

    def test_lines_an_older_rule_held_back_go_out_once_the_rule_changes(self):
        self.write("one", "obligations", '{"id": "a"}', '{"id": "b"}')
        with mock.patch.object(rs, "private", side_effect=lambda line: '"a"' in line), mock.patch.object(rs, "RULES", 1):
            self.assertEqual(self.run_on("one")["obligations"], (1, 0))
        self.assertEqual(self.run_on("one")["obligations"], (1, 0))
        self.assertEqual(self.check("one")["obligations"], (2, 0, 0))

    def test_a_lost_file_comes_back_whole_and_into_another_folder(self):
        self.write("two", "obligations", '{"id": "of the other machine"}')
        self.run_on("two")
        self.write("one", "obligations", *(json.dumps(dict(id=i)) for i in range(1203)))
        self.assertEqual(self.run_on("one")["obligations"], (1203, 0))
        before = self.lines("one", "obligations")
        with self.on("one"):
            self.assertEqual(rs.restore(self.sides["one"], self.tmp / f"{self.id()}-new", "personal")["obligations"], 1203)
            with self.assertRaises(ValueError):
                rs.restore(self.sides["one"], self.sides["one"], "personal")
        self.assertEqual(rs.whole_lines(self.tmp / f"{self.id()}-new/.context/obligations.jsonl")[0], before)
        rs.path_of(self.sides["one"], "obligations").unlink()
        self.assertEqual(self.run_on("one")["obligations"], (0, 1203))
        self.assertEqual(self.lines("one", "obligations"), before)

    def test_the_night_checks_each_shared_folder_and_names_a_difference(self):
        self.assertEqual(rs.nightly(), "no folder is shared")
        (rs.db.files() / "shared").write_text(f"{self.sides['one']}\n")
        self.write("one", "obligations", '{"id": "a"}')
        with self.on("one"), mock.patch.object(rs.db, "profile_here", return_value="personal"):
            self.assertTrue(rs.nightly().endswith("the same as the database"))
            with mock.patch.object(rs, "run", return_value={}):
                self.write("one", "obligations", '{"id": "b"}')
                self.assertIn("DIFFERS: ", rs.nightly())

    def test_writers_at_once_leave_no_gap_and_only_the_hook_adds_decisions(self):
        def add(k):
            rows = json.dumps([dict(id=rs.made(f"{k}-{i}"), line=f"{k}-{i}") for i in range(5)])
            return rs.db.query("personal", rs.db.login_for("personal", "orchestrator"), f"select to_json(config.record_add('me/x', 'obligations', 'm{k}', '{rows}'));")
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            self.assertEqual(list(pool.map(add, range(6))), [5] * 6)
        rows = list(rs.after("personal", rs.db.login_for("personal", "hook"), "me/x", "obligations", 0))
        self.assertEqual([r["n"] for r in rows], list(range(1, 31)))
        with self.assertRaises(rs.db.Refused):
            rs.db.query("personal", rs.db.login_for("personal", "orchestrator"), "select to_json(config.record_add('me/x', 'decisions', 'm', '[]'));")

    def test_of_many_calls_one_waits_and_it_carries_every_line(self):
        with self.on("one"), mock.patch.object(rs.db, "profile_here", return_value="personal"), mock.patch.object(rs, "GATHER_S", .4), \
                concurrent.futures.ThreadPoolExecutor(8) as pool, mock.patch.object(rs, "run", wraps=rs.run) as ran:
            self.write("one", "obligations", *(json.dumps(dict(id=i)) for i in range(8)))
            self.assertEqual(set(pool.map(lambda _: rs.main(["run", str(self.sides["one"]), "--poked"]), range(8))), {0})
        self.assertEqual(ran.call_count, 1)
        self.assertEqual(self.check("one")["obligations"], (8, 0, 0))

    def test_an_away_database_loses_nothing_and_says_so(self):
        self.write("one", "obligations", '{"id": "a"}')
        out = io.StringIO()
        with self.on("one"), mock.patch.object(rs.db, "query", side_effect=rs.db.Away("no line")), mock.patch.object(rs.db, "profile_here", return_value="personal"), \
                contextlib.redirect_stderr(out):
            self.assertEqual(rs.main(["run", str(self.sides["one"])]), rs.db.AWAY)
        self.assertIn("no line", out.getvalue())
        self.assertEqual(self.run_on("one")["obligations"], (1, 0))


for inherited in [n for n in dir(base.Real) if n.startswith("test_")]:
    setattr(Sync, inherited, None)  # only the empty server is shared; those tests run in their own file
if __name__ == "__main__":
    unittest.main()
