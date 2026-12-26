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
import data_broker as broker  # noqa: E402
import record_sync as rs  # noqa: E402
import state_retention as keep  # noqa: E402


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
        for line in (json.dumps(dict(report_key=commit)), json.dumps(dict(text=f"READY {commit}, head {commit}")), json.dumps({"source_message": {"key": signature}, "versions": {"h1": signature}, "waiting": {"p1": [signature]}}),
                     f"the video, sha256 {signature}", f"reviewed SHA={commit}; build with BUILD_ID={commit} npm run x", "3 tests PASS: https://example.com/a1", "42 pass: 12 files",
                     "the password is wrong", "at 18:49:12, see a.py:189 and b.py:10-12", "https://example.com/a?b=c"):
            self.assertFalse(rs.private(line), line)
        for line in (commit.join(("Bearer ", "")), f"API_VALUE={signature}", signature, f"it is {signature}", json.dumps(dict(text=f'said "{signature}"')), "sbp_" + commit, "sb_secret_" + "aB3" * 6,
                     "whsec_" + "aB3" * 6, "postgres://ann:pw12@db.example.com/x", "db.example.com:5432:postgres:ann.x:pw12345", "the password is hunter22x", f"the token was {commit}",
                     json.dumps({"key": signature}), json.dumps({"source_message": {"seen": signature}}), f"TOKEN={commit}", "npm_" + "aB3" * 8, "glpat-" + "aB3" * 7, "ghu_" + "aB3" * 8,
                     "https://hooks.slack.com/" + "services/T0/B0/xyz", "curl -s -u " + "ann:pw12 https://example.com", "Authorization: Basic " + "aB3d" * 5, "DB_PASS=hunter22x", "pwd: hunter22x",
                     "postgres://ann:p/w12@db.example.com/x"):
            self.assertTrue(rs.private(line), line)
        self.assertIn("a=1&b=ann@example", broker.redact("http://localhost:3000?a=1&b=ann@example"))
        self.assertNotIn("pw12", broker.redact("postgres://ann:pw12@db.example.com/x"))
        for line in (f"token: {commit}", json.dumps(dict(api_key=signature)), "ghp_" + "Ab1" * 12, "sk-" + "a1B2" * 8, "sk_live_" + "9z" * 12, "Ab1/" * 10):
            self.assertTrue(rs.private(line), line)


class Sync(base.Real):
    def setUp(self):
        super().setUp()
        base.call(*base.SETUP)
        self.sides = {}
        archive = mock.patch.object(keep, "ARCHIVE", self.tmp / f"{self.id()}-archive")
        archive.start()
        self.addCleanup(archive.stop)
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
        return rs.whole_lines(rs.path_of(self.sides[machine], store))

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
        # The compaction moves old lines to its archive and writes the file anew: nothing comes back, and a new line still goes out.
        keep.archive_append(self.sides["one"], "obligations", mine[0] + "\n" + mine[2] + "\n")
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
        with mock.patch.object(rs, "private", side_effect=lambda line: '"a"' in line):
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
        self.assertEqual(rs.whole_lines(self.tmp / f"{self.id()}-new/.context/obligations.jsonl"), before)
        rs.path_of(self.sides["one"], "obligations").unlink()
        self.assertEqual(self.run_on("one")["obligations"], (0, 1203))
        self.assertEqual(self.lines("one", "obligations"), before)

    def test_lines_cut_out_or_lost_come_back_to_their_place(self):
        path, first = rs.path_of(self.sides["one"], "obligations"), [json.dumps(dict(id=i)) for i in range(6)]
        self.write("one", "obligations", *first)
        self.run_on("one")
        # Every writer adds its line first and calls the run after it, so a lost file already holds the newest line.
        path.unlink()
        late = '{"id": 3, "state": "closed"}'
        self.write("one", "obligations", late)
        with self.on("one"):
            self.assertEqual(rs.run(self.sides["one"], "personal")["obligations"], (1, 6))
        self.assertEqual(self.lines("one", "obligations"), [*first, late])
        self.assertEqual(self.run_on("one")["obligations"], (0, 0))
        # Cut in the middle, in the same file, behind an unchanged first line; a line that is new here stays last.
        with path.open("r+") as stream:
            stream.write("".join(x + "\n" for x in (first[0], first[4], late, '{"id": "new", "text": "' + "x" * 200 + '"}')))
            stream.truncate()
        self.assertEqual(self.check("one")["obligations"], (3, 1, 4))
        new = self.lines("one", "obligations")[-1]
        self.assertEqual(self.run_on("one")["obligations"][1], 4)
        self.assertEqual(self.lines("one", "obligations"), [*first, late, new])
        self.run_on("one")
        self.assertEqual(self.check("one")["obligations"], (8, 0, 0))
        # The list of what the database holds is lost with the disk: it is made again from there.
        with self.on("one"):
            rs.ids_file("personal", rs.project(self.sides["one"]), "obligations").unlink()
        path.unlink()
        self.assertEqual(self.run_on("one")["obligations"], (0, 8))
        self.assertEqual(self.lines("one", "obligations"), [*first, late, new])

    def test_lost_lines_come_back_in_the_order_they_were_written_not_sent(self):
        row = lambda ident, ts, **more: json.dumps(dict(id=ident, ts=ts, **more))  # noqa: E731
        old, closed, other = row("a", 100.0, state="open"), row("a", 200.0, state="closed"), row("b", "2026-12-01T10:00:00+00:00")
        path = rs.path_of(self.sides["one"], "obligations")
        self.write("one", "obligations", closed)
        self.run_on("one")
        path.write_text("".join(x + "\n" for x in (old, closed, other)))  # an older line that goes out last, as after a rule change
        self.assertEqual(self.run_on("one")["obligations"], (2, 0))
        with self.on("one"):
            rs.restore(self.sides["one"], self.tmp / f"{self.id()}-new", "personal")
        self.assertEqual(rs.whole_lines(self.tmp / f"{self.id()}-new/.context/obligations.jsonl"), [old, closed, other])
        path.unlink()
        self.run_on("one")
        self.assertEqual(self.lines("one", "obligations"), [old, closed, other])
        path.write_text(closed + "\n")  # and beside a line that still stands
        self.assertEqual(self.run_on("one")["obligations"], (0, 2))
        self.assertEqual(self.lines("one", "obligations"), [old, closed, other])

    def test_a_damaged_archive_stops_only_the_return_of_its_own_file_and_is_named(self):
        self.write("one", "obligations", '{"id": "a"}', '{"id": "b"}')
        self.write("one", "decisions", '{"id": "d"}')
        self.run_on("one")
        keep.archive_append(self.sides["one"], "obligations", '{"id": "a"}\n')
        pack = next((keep.ARCHIVE / keep.slug(self.sides["one"])).glob("obligations-*.gz"))
        pack.write_bytes(pack.read_bytes()[:-9])
        rs.path_of(self.sides["one"], "obligations").write_text('{"id": "b"}\n{"id": "c"}\n')
        rs.path_of(self.sides["one"], "decisions").unlink()
        with self.assertRaisesRegex(ValueError, pack.name):
            self.run_on("one")
        self.assertEqual((self.lines("one", "obligations"), self.lines("one", "decisions")), (['{"id": "b"}', '{"id": "c"}'], ['{"id": "d"}']))
        pack.unlink()
        keep.archive_append(self.sides["one"], "obligations", '{"id": "a"}\n')
        self.assertEqual(self.run_on("one")["obligations"], (0, 0))  # c went out in the run that named the archive
        self.assertEqual(self.check("one")["obligations"], (2, 0, 0))

    def test_a_damaged_list_or_a_database_set_back_to_a_backup_heals(self):
        lines = [f'{{"id": {i}}}' for i in range(5)]
        self.write("one", "obligations", *lines)
        self.run_on("one")
        with self.on("one"):
            listed = rs.ids_file("personal", rs.project(self.sides["one"]), "obligations")
        listed.write_text("".join(listed.read_text().splitlines(keepends=True)[:3]))
        rs.path_of(self.sides["one"], "obligations").write_text(lines[0] + "\n")
        self.assertEqual(self.run_on("one")["obligations"], (0, 4))  # the two lines the list had lost are among them
        self.assertEqual(self.lines("one", "obligations"), lines)
        for refill in ((), ('{"id": "of another machine"}', '{"id": "and one more"}', '{"id": "and a third"}')):
            self.assertEqual(self.owner("delete from config.record where store = 'obligations' and n > 2; "
                                        "delete from config.record where store = 'obligations' and machine = 'two'").returncode, 0)
            self.write("two", "obligations", *refill)
            self.run_on("two")
            self.run_on("one")
            self.assertEqual(self.check("one")["obligations"], (5, 0, 0), refill)
            self.assertEqual(self.lines("one", "obligations"), lines)

    def test_a_new_host_name_keeps_the_machine_and_a_second_folder_is_refused(self):
        self.write("one", "obligations", '{"id": "a"}')
        state = mock.patch.dict(os.environ, CONFIG_DB_STATE=str(self.tmp / "state" / self.id()))
        with state:
            os.environ.pop("CONFIG_DB_MACHINE", None)
            rs.run(self.sides["one"], "personal")
            rs.ids_file("personal", rs.project(self.sides["one"]), "obligations").unlink()
            rs.path_of(self.sides["one"], "obligations").unlink()
            with mock.patch.object(rs.os, "uname", return_value=mock.Mock(nodename="another-name.local")):
                self.assertEqual(rs.run(self.sides["one"], "personal")["obligations"], (0, 1))
            with self.assertRaisesRegex(ValueError, "second one"):
                rs.run(self.sides["two"], "personal")
            moved = self.sides["one"].with_name(self.sides["one"].name + "-moved")
            self.sides["one"].rename(moved)
            self.assertEqual(rs.run(moved, "personal")["obligations"], (0, 0))

    def test_a_line_taken_out_because_it_holds_a_key_stays_out(self):
        bad = '{"id": "k", "note": "password: hunter2x"}'
        self.write("one", "obligations", '{"id": "a"}', bad)
        with mock.patch.object(rs, "private", return_value=False):  # an older rule let it through
            self.assertEqual(self.run_on("one")["obligations"], (2, 0))
        rs.path_of(self.sides["one"], "obligations").write_text('{"id": "a"}\n')
        self.assertEqual(self.run_on("one")["obligations"], (0, 0))
        self.assertEqual((self.lines("one", "obligations"), self.check("one")["obligations"][2]), (['{"id": "a"}'], 0))

    def test_nothing_is_put_back_behind_half_a_line(self):
        path = rs.path_of(self.sides["one"], "obligations")
        self.write("one", "obligations", '{"id": "a"}', '{"id": "b"}')
        self.run_on("one")
        path.write_text('{"id": "b"}\n{"id": "c"')
        with self.assertRaisesRegex(ValueError, "half a line"):
            self.run_on("one")
        self.assertEqual(path.read_text(), '{"id": "b"}\n{"id": "c"')
        self.write("one", "obligations", "}")
        self.assertEqual(self.run_on("one")["obligations"], (1, 1))

    def test_a_line_that_the_compaction_moves_meanwhile_is_not_put_back(self):
        self.write("one", "obligations", '{"id": "a"}', '{"id": "b"}')
        self.run_on("one")
        rs.path_of(self.sides["one"], "obligations").write_text('{"id": "b"}\n')
        looked = []

        def look(root, store, places, true=rs.missing):
            got = true(root, store, places)
            if store == "obligations" and not looked:  # between the first look and the second
                looked.append(got)
                keep.archive_append(self.sides["one"], "obligations", '{"id": "a"}\n')
            return got
        with mock.patch.object(rs, "missing", side_effect=look):
            self.assertEqual(self.run_on("one")["obligations"], (0, 0))
        self.assertEqual((len(looked[0]), self.lines("one", "obligations")), (1, ['{"id": "b"}']))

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
