#!/usr/bin/env python3
"""bin/record_sync.py on a real empty Postgres: each machine's lines go in once, a lost file comes back whole, and nothing waits."""
import ast
import concurrent.futures
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("setup_test", HERE / "config_db_setup.test.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
import data_broker as broker  # noqa: E402
import decision_ledger as dl  # noqa: E402
import obligations as ob  # noqa: E402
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
            start.side_effect = None
            os.environ["AGENT_DELEGATED_WORKER"] = "1"  # a worker sends nothing and reads what all know
            self.assertEqual((rs.poke("/here"), rs.poke("/here", "load"), start.call_args.args[0][-3:]), (False, True, ["load", "/here", "--poked"]))


class Known(unittest.TestCase):
    """Faults that were known on 26 Dec 2026 and lost nothing yet."""
    def test_the_archive_of_a_folder_that_was_moved_is_still_found(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(keep, "ARCHIVE", Path(tmp) / "archive"), mock.patch.object(rs, "known", return_value=("personal", "me/mine")):
            old, new = Path(tmp) / "old", Path(tmp) / "new"
            (keep.ARCHIVE / keep.slug(old)).mkdir(parents=True)
            (keep.ARCHIVE / keep.slug(old) / "decisions-2026-12.gz").write_bytes(b"")
            self.assertEqual(len(rs.packs(old, "decisions")), 1)  # this reading leaves the project's name in the folder
            self.assertEqual([p.parent.name for p in rs.packs(new, "decisions")], [keep.slug(old)])

    def test_a_close_that_looks_like_a_key_goes_out_masked(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ob, "append_locked", side_effect=lambda root, row: row):
            (Path(tmp) / ".context").mkdir()
            row = ob.store_add(Path(tmp), {"t": "close", "id": "a", "evidence": "built, token sk-ant-api03-" + "Ab3" * 12})
        self.assertFalse(rs.private(json.dumps(row)))
        self.assertIn("built", row["evidence"])

    def test_lines_seconds_out_of_time_read_the_same_here_and_from_the_database(self):
        line = lambda n, at: json.dumps({"id": n, "ts": at})  # noqa: E731
        mine, theirs = [line("a", 100), line("b", 160)], [("two", 1, line("x", 150)), ("two", 2, line("y", 140))]
        with tempfile.TemporaryDirectory() as tmp:
            rs.path_of(tmp, "decisions").parent.mkdir()
            rs.path_of(tmp, "decisions").write_text("".join(x + "\n" for x in mine))
            here = [row["id"] for _, row in rs.load(tmp, "decisions", others=rs.in_order(theirs))]
        there = [json.loads(x)["id"] for _, _, x in rs.in_order([("", 3, mine[0]), ("", 4, mine[1]), *theirs])]
        self.assertEqual((here, there), (["a", "x", "y", "b"], ["a", "x", "y", "b"]))


class Readers(unittest.TestCase):
    # Every program that names a record file, how often, and why that is no reading of its own.
    KNOWN = {
        "bin/config_evidence.py": (1, "a search over logs that prints where a word stands"),
        "bin/decision_ledger.py": (16, "the path itself, its lock, whether the file is there and how long it is, and messages"),
        "bin/obligations.py": (7, "the path itself, its lock, and the folder of the messages that wait beside it"),
        "bin/pr_status.py": (1, "the length of this machine's file; the rows come from decision_ledger.signed_rows"),
        "bin/state_retention.py": (7, "the compaction, which rewrites this machine's file, and the sizes it reports"),
        "bin/supervisor.py": (1, "whether the file is there"),
        "bin/work_queue.py": (2, "which registered folders have one"),
        "bin/workflow-dashboard.py": (1, "a remark in the text it prints"),
    }

    @staticmethod
    def named(text, python):
        if not python:
            return len(re.findall(r"(?:decisions|obligations)\.jsonl", text))
        tree = ast.parse(text)
        docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body and isinstance(n.body[0], ast.Expr)}
        return sum(isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs and bool(re.search(r"(?:decisions|obligations)\.jsonl", n.value))
                   or isinstance(n, ast.Attribute) and n.attr == "STORE" and getattr(n.value, "id", "") in ("obligations", "decision_ledger", "ob", "dl")
                   or isinstance(n, ast.Name) and n.id == "STORE" and isinstance(n.ctx, ast.Load) and bool(re.search(r"^STORE = .*(?:decisions|obligations)\.jsonl", text, re.M))
                   for n in ast.walk(tree))

    def test_no_program_reads_or_writes_a_record_file_past_load_and_save(self):
        self.assertEqual((self.named('open(root / ".context/decisions.jsonl")', True), self.named("import obligations\n(root / obligations.STORE).read_text()", True),
                          self.named("cat .context/obligations.jsonl", False)), (1, 1, 1))
        top, found = HERE.parent, {}
        for path in [p for place in ("bin", "hooks", "skills") for p in sorted((top / place).rglob("*"))]:
            if path.is_file() and ".test." not in path.name and path.suffix in ("", ".py", ".sh", ".js", ".mjs") and "node_modules" not in path.parts:
                text = path.read_text(encoding="utf-8", errors="replace")
                if count := self.named(text, path.suffix == ".py"):
                    found[str(path.relative_to(top))] = count
        self.assertEqual(found, {k: n for k, (n, _) in self.KNOWN.items()},
                         "read a record file with record_sync.load() or lines(), and write it with save(); name here what is neither, with its reason")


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

    def reading(self, machine, *shared, wait=True):
        """This process as a program on that machine: the folder shared, its profile known, and nothing asked in the last 5 s."""
        stack = contextlib.ExitStack()
        (rs.db.files() / "shared").write_text("".join(f"{x}\n" for x in shared or [self.sides[machine]]))
        stack.enter_context(self.on(machine))
        os.environ.pop("AGENT_DELEGATED_WORKER", None)
        for patch in (mock.patch.object(rs.boundaries, "profile_of", return_value="personal"), mock.patch.object(rs, "WAIT", wait), mock.patch.object(rs, "_said", set()),
                      mock.patch.object(rs, "FRESH_S", -1), mock.patch.object(rs, "poke")):
            started = stack.enter_context(patch)
        rs.known.cache_clear()
        stack.callback(rs.known.cache_clear)
        stack.started = started
        return stack

    def state(self, machine):
        with self.reading(machine):
            return ob.store_state(self.sides[machine])[0]

    def filled(self, machine):
        with self.reading(machine):
            self.assertEqual(rs.fetch(self.sides[machine]), "")

    def opened(self, machine, ident, **more):
        self.write(machine, "obligations", json.dumps(dict(t="open", id=ident, ts=time.time(), item=ident, source="handoff", session="s", pr="", **more)))

    def test_every_machine_reads_the_rows_of_all_and_a_close_there_closes_here(self):
        self.opened("one", "p1", owner="t17")
        self.opened("one", "p2", owner="t4 export-page", **{"from": "t9 shop"})
        self.opened("one", "p3", owner="simon")
        self.run_on("one")
        self.opened("two", "p4", owner="t17")
        self.run_on("two")
        self.filled("two")
        rows = self.state("two")
        self.assertEqual({k: r["owner"] for k, r in rows.items()}, {"p1": "t17@one", "p2": "t4@one export-page", "p3": "simon", "p4": "t17"})
        self.assertEqual(rows["p2"]["from"], "t9@one shop")
        self.assertEqual([r["id"] for r in ob.ours(rows.values())], ["p4"])
        self.assertEqual(self.lines("two", "obligations"), [x for x in self.lines("two", "obligations") if '"p4"' in x])  # the file stays this machine's own
        with self.reading("two"):
            root = self.sides["two"]
            self.assertEqual([r["id"] for r in ob.held_rows(root, time.time())], ["p4"])
            self.assertEqual([r["id"] for r in ob.collect(root, facts={})[0]], ["p4"])  # what a hook hands to an agent
            told = {r["id"]: r["status"] for r in ob.collect(root, facts={}, now=time.time() + 90000, everywhere=True)[0]}
            self.assertEqual((told["p1"], told["p4"]), ("worker", "overdue"))
            ob.store_add(root, dict(t="close", id="p1", evidence="#1 merged"))
            ob.store_add(root, dict(t="block", id="p2", evidence="yours now", owner="t3@one"))
        self.run_on("two")
        self.filled("one")
        rows = self.state("one")
        self.assertEqual((rows["p1"]["state"], rows["p1"]["owner"], rows["p2"]["owner"], rows["p4"]["owner"]), ("closed", "t17", "t3", "t17@two"))
        self.assertEqual({r["id"] for r in ob.ours(rows.values())}, {"p1", "p2", "p3"})

    def test_a_terminal_here_is_never_taken_for_one_of_the_same_name_elsewhere(self):
        import agent_roles
        self.opened("one", "p1", owner="t17")
        self.run_on("one")
        self.filled("two")
        row = self.state("two")["p1"]
        terms = [dict(address="t17", name="", agent="claude-code", state="live")]
        self.assertEqual((agent_roles.terminal_of("t17"), agent_roles.terminal_of(row["owner"])), ("t17", ""))
        with mock.patch.dict(os.environ, HC_TERMINAL_ID="t17"):
            self.assertEqual((ob.owner_kind("t17"), ob.owner_kind(row["owner"])), ("self", "worker"))
        self.assertIsNone(ob.owner_alive(row["owner"], terms))

    def test_the_same_id_of_another_machine_takes_no_open_row_from_this_one(self):
        self.opened("two", "disk", owner="t17")
        self.run_on("two")
        self.opened("one", "disk", owner="t5")
        self.run_on("one")
        self.filled("two")
        self.assertEqual(self.state("two")["disk"]["owner"], "t17")

    def test_what_a_machine_notes_about_its_own_messages_holds_nothing_back_elsewhere(self):
        self.write("one", "obligations", *(json.dumps(dict(t=t, ts=time.time())) for t in ob.OWN_NOTES), json.dumps(dict(t="answer", id="x", session="s", ts=1, evidence={})))
        self.run_on("one")
        self.filled("two")
        with self.reading("two"):
            self.assertEqual([r["t"] for r in ob.store_rows(self.sides["two"])], ["answer"])

    def test_an_order_counts_only_where_it_was_heard_and_is_readable_everywhere(self):
        home = self.tmp / f"{self.id()}-key"
        home.mkdir()
        with mock.patch.dict(os.environ, DECISION_LEDGER_HOME=str(home)):  # even with the same key on both machines
            with self.reading("one"):
                dl.append(self.sides["one"], dict(t="decision", id="d1", action="hold", target="7", quote="hold #7", session="s"))
            self.run_on("one")
            self.filled("two")
            with self.reading("two"):
                self.assertEqual(dl.replay(self.sides["two"]), {})
                self.assertEqual([(m, r["quote"]) for m, r in dl.heard_elsewhere(self.sides["two"])], [("one", "hold #7")])
            with self.reading("one"):
                self.assertEqual((list(dl.replay(self.sides["one"])), dl.heard_elsewhere(self.sides["one"])), (["d1"], []))

    def test_a_reader_asks_once_waits_at_most_a_second_and_says_when_the_reading_is_old(self):
        root = self.sides["two"]
        self.opened("two", "p0", owner="t1")
        self.opened("one", "p1", owner="t17")
        self.run_on("one")
        said = io.StringIO()
        with self.reading("two") as here, contextlib.redirect_stderr(said):
            self.assertEqual(list(ob.store_state(root)[0]), ["p0"])  # the first load is long: it runs apart
            here.started.assert_called_once_with(root, "load")
            self.assertIn("are not here yet", said.getvalue())
        self.filled("two")
        self.opened("one", "p2", owner="t17")
        self.run_on("one")
        with self.reading("two", wait=False) as here, mock.patch.object(rs, "fetch") as asked:
            ob.store_state(root)  # a hook takes what is here and starts the call
            self.assertEqual((asked.call_count, here.started.call_count, rs.old(root)), (0, 1, ""))
            with mock.patch.object(rs, "FRESH_S", 5):
                ob.store_state(root)
                ob.store_state(root)
            self.assertEqual(here.started.call_count, 1)
        with self.reading("two"), mock.patch.object(rs.db, "query", wraps=rs.db.query) as asked:
            self.assertIn("p2", ob.store_state(root)[0])
            self.assertEqual([c.args[3] for c in asked.call_args_list], [rs.WAIT_S])
            with rs._cache_lock("personal", rs.project(root)) as seen:
                seen["ok"] -= rs.OLD_S + 1
        with self.reading("two", wait=False), mock.patch.object(rs, "fetch", return_value="") as asked:
            ob.store_state(root)  # over 5 minutes old: a hook waits for the one call too
            asked.assert_called_once_with(root, rs.WAIT_S)
        said = io.StringIO()
        with self.reading("two") as here, mock.patch.object(rs.db, "query", side_effect=rs.db.Away("no line")) as asked, contextlib.redirect_stderr(said):
            for _ in range(3):
                self.assertEqual(set(ob.store_state(root)[0]), {"p0", "p1", "p2"})
            self.assertEqual((asked.call_count, here.started.call_count), (1, 0))  # nobody waits for a database that is away
            with mock.patch.object(rs, "AWAY_S", -1):
                ob.store_state(root)  # a minute later it is asked again, in the background
            self.assertEqual((asked.call_count, here.started.call_count), (1, 1))
            self.assertEqual(said.getvalue().count("gave no answer (Away: no line)"), 1)
            self.assertIn("are as of ", rs.old(root))
        self.filled("two")
        with self.reading("two"):
            self.assertEqual(rs.old(root), "")

    def test_a_database_that_hangs_costs_a_reader_one_second(self):
        slow = self.tmp / "slow-psql"
        slow.write_text("#!/bin/sh\nexec sleep 30\n")
        slow.chmod(0o755)
        self.filled("two")
        with self.reading("two"), mock.patch.object(rs.db, "psql_path", return_value=str(slow)), contextlib.redirect_stderr(io.StringIO()):
            at = time.monotonic()
            ob.store_state(self.sides["two"])
            self.assertLess(time.monotonic() - at, 2)
            self.assertIn("no answer in 1.0 s", rs.old(self.sides["two"]))

    def test_many_lines_and_a_database_set_back_reach_the_cache_whole(self):
        self.filled("two")
        self.write("one", "obligations", *(json.dumps(dict(t="open", id=f"p{i}", ts=time.time(), item="x", owner="t1")) for i in range(1203)))
        self.run_on("one")
        with self.reading("two") as here:
            ob.store_state(self.sides["two"])  # one call brings one page, the rest comes apart
            self.assertEqual(here.started.call_count, 1)
            self.assertEqual(rs.fetch(self.sides["two"]), "")
            self.assertEqual(len(ob.store_state(self.sides["two"])[0]), 1203)
            self.assertEqual(self.owner("delete from config.record where store = 'obligations' and n > 2").returncode, 0)
            ob.store_state(self.sides["two"])
            self.assertEqual(rs.fetch(self.sides["two"]), "")
            self.assertEqual(len(ob.store_state(self.sides["two"])[0]), 2)

    def test_what_was_closed_here_long_ago_stays_closed_after_the_compaction_and_a_new_cache(self):
        old = time.time() - 20 * 86400
        self.write("one", "obligations", *(json.dumps(dict(t="open", id=i, ts=old, item=i, owner="t1", source="handoff", session="s", pr="")) for i in ("gone", "stays")))
        self.run_on("one")
        self.write("two", "obligations", json.dumps(dict(t="close", id="gone", ts=old + 60, evidence="#1 merged")))
        self.run_on("two")
        self.filled("two")
        with self.reading("two"), mock.patch.object(keep, "log", create=True):
            root = self.sides["two"]
            self.assertEqual({k: r["state"] for k, r in ob.store_state(root)[0].items()}, {"gone": "closed", "stays": "open"})
            with rs.others_held(root) as others:  # as it was before the row was old
                others.insert(0, ("one", 1, self.lines("one", "obligations")[0]))
            self.assertEqual(ob.store_state(root)[0]["gone"]["state"], "closed")
            keep.compact_obligations(root)
            self.assertEqual((self.lines("two", "obligations"), {k: r["state"] for k, r in ob.store_state(root)[0].items()}), ([], {"stays": "open"}))
            rs.others_file(*rs.known(str(root)), "obligations").unlink()
            with rs._cache_lock(*rs.known(str(root))) as seen:
                del seen["obligations"]
            self.assertEqual(rs.fetch(root), "")
            self.assertEqual({k: r["state"] for k, r in ob.store_state(root)[0].items()}, {"stays": "open"})

    def test_a_torn_line_takes_no_other_with_it_and_archives_nothing_open(self):
        old = time.time() - 20 * 86400
        self.write("two", "obligations", json.dumps(dict(t="open", id="mine", ts=old, item="mine", owner="t1", source="handoff", session="s", pr="")))
        self.opened("one", "theirs")
        path = rs.path_of(self.sides["one"], "obligations")
        path.write_text(path.read_text() + '{"t": "close", "id": "th')  # a writer that was cut off
        with self.on("one"), mock.patch.object(rs, "poke"):
            rs.save(self.sides["one"], "obligations", ['{"t": "note", "id": "next"}'])
        self.assertEqual(self.lines("one", "obligations")[1:], ['{"t": "close", "id": "th', '{"t": "note", "id": "next"}'])
        self.assertEqual((self.run_on("one")["obligations"], self.check("one")["obligations"]), ((2, 0), (2, 0, 0)), "never sent")
        with self.on("one"):
            self.assertEqual(rs.torn(self.sides["one"]), 1)
        self.assertEqual(set(self.state("one")), {"theirs"})
        # One that an older version sent does no harm either.
        rs.db.query("personal", "hook", f"select to_json(config.record_add({rs.db.literal(rs.project(self.sides['one']))}, 'obligations', 'one', "
                    f"{rs.db.literal(json.dumps([dict(id=rs.made('{torn'), line='{torn')]))}::jsonb));")
        self.run_on("two")
        self.filled("two")
        self.assertEqual({k: r["state"] for k, r in self.state("two").items()}, {"mine": "open", "theirs": "open"})
        with self.reading("two"), mock.patch.object(keep, "log", create=True):
            keep.compact_obligations(self.sides["two"])
            with mock.patch.object(ob, "store_state", return_value=({}, {})), mock.patch.object(keep, "_load", return_value=ob):
                self.assertEqual(keep.compact_obligations(self.sides["two"])["archived"], 0, "an empty reading archives nothing")
        self.assertIn("mine", self.lines("two", "obligations")[0])

    def test_a_line_archived_before_it_went_out_is_sent_and_missed_until_then(self):
        self.write("one", "obligations", '{"id": "a"}', '{"id": "b"}')
        keep.archive_append(self.sides["one"], "obligations", '{"id": "a"}\n')
        rs.path_of(self.sides["one"], "obligations").write_text('{"id": "b"}\n')
        self.assertEqual(self.check("one")["obligations"], (0, 2, 0))
        self.assertEqual((self.run_on("one")["obligations"], self.check("one")["obligations"]), ((2, 0), (1, 0, 0)))
        self.assertEqual(self.run_on("one")["obligations"], (0, 0))
        keep.archive_append(self.sides["one"], "obligations", '{"id": "c"}\n')
        self.assertEqual(self.run_on("one")["obligations"], (1, 0))
        # An archive with a line that is held back is looked at again: the rule may change.
        keep.archive_append(self.sides["one"], "obligations", '{"note": "password: hunter2"}\n')
        self.assertEqual(self.run_on("one")["obligations"], (0, 0))
        with mock.patch.object(rs, "private", return_value=False):
            self.assertEqual(self.run_on("one")["obligations"], (1, 0))

    def test_an_archived_row_goes_out_before_its_close_in_the_file(self):
        now = time.time()
        opened = json.dumps(dict(t="open", id="p", ts=now, item="p", owner="t1", source="handoff", session="s", pr=""))
        keep.archive_append(self.sides["one"], "obligations", opened + "\n")
        self.write("one", "obligations", json.dumps(dict(t="close", id="p", ts=now - 3, evidence="#1 merged")))
        self.run_on("one")
        self.filled("two")
        self.assertEqual({k: r["state"] for k, r in self.state("two").items()}, {"p": "closed"})

    def test_of_rows_with_one_id_each_close_ends_the_row_of_its_own_machine(self):
        def row(machine, t, ts, **more):
            made = dict(t=t, id="h", ts=ts, item="h", owner="t1", source="handoff", session="s", pr="", evidence="x", next="look", **more)
            return dict(made, on_machine=machine) if machine else made

        def state(*rows):
            return ob.state_of(list(rows))[0]["h"]
        self.assertEqual(state(row("", "open", 1), row("", "close", 2), row("one", "open", 3), row("one", "block", 4),
                               row("one", "close", 5))["state"], "closed", "ours was closed before, theirs is closed by them")
        self.assertEqual(state(row("one", "open", 1), row("two", "open", 2), row("one", "close", 3))["state"], "open", "two's row stands")
        self.assertEqual(state(row("one", "open", 1), row("two", "close", 2))["state"], "closed", "any machine closes a row it did not open twice")
        self.assertEqual(state(row("one", "open", 1), row("", "open", 2), row("", "close", 3))["state"], "closed")

    def test_a_row_that_was_handed_over_is_closed_by_the_machine_that_opened_it(self):
        now = time.time()
        self.opened("one", "p")
        self.write("one", "obligations", json.dumps(dict(t="block", id="p", ts=now + 1, owner="t3@two", next="look", reason="handed over")),
                   json.dumps(dict(t="close", id="p", ts=now + 2, evidence="#1 merged")))
        self.run_on("one")
        self.filled("two")
        self.assertEqual({k: r["state"] for k, r in self.state("two").items()}, {"p": "closed"})

    def test_a_letter_cut_in_half_spoils_only_its_line(self):
        self.opened("one", "p")
        with rs.path_of(self.sides["one"], "obligations").open("ab") as stream:
            stream.write('{"t": "note", "x": "ü'.encode()[:-1] + b"\n")
        self.assertEqual(set(self.state("one")), {"p"})

    def test_a_cut_or_lost_cache_is_noticed_and_loaded_whole(self):
        for ident in "abc":
            self.opened("one", ident)
        self.run_on("one")
        self.filled("two")
        with self.reading("two"):
            root = self.sides["two"]
            cache = rs.others_file(*rs.known(str(root)), "obligations")
            for harm in (lambda: cache.write_text(cache.read_text().splitlines(True)[0]), cache.unlink, lambda: cache.write_text("x\n")):
                harm()
                self.assertLess(len(rs.held(root, "obligations")), 3)
                self.assertIn("not here yet", rs.old(root))
                self.assertEqual((rs.fetch(root), len(rs.held(root, "obligations")), rs.old(root)), ("", 3, ""))

    def test_a_close_of_a_row_in_this_file_survives_a_new_cache(self):
        old = time.time() - 20 * 86400
        self.write("one", "obligations", json.dumps(dict(t="open", id="p1", ts=old, item="p1", owner="t1", source="handoff", session="s", pr="")))
        self.write("two", "obligations", json.dumps(dict(t="close", id="p1", ts=old + 60, evidence="#1 merged")))
        self.run_on("one")
        self.run_on("two")
        self.filled("one")
        self.assertEqual(self.state("one")["p1"]["state"], "closed")
        # A close that names the PR stays as well, and after a lost file the cache is made anew.
        self.write("one", "obligations", json.dumps(dict(t="open", id="p2", ts=old, item="p2", owner="t1", source="handoff", session="s", pr=7)))
        self.write("two", "obligations", json.dumps(dict(t="close", id="#7", ts=old + 60, evidence="#7 merged")))
        self.run_on("one")
        self.run_on("two")
        with self.reading("one"):
            with rs._cache_lock(*rs.known(str(self.sides["one"]))) as seen:
                del seen["obligations"]
        self.filled("one")
        self.assertEqual(self.state("one")["p2"]["state"], "closed")
        rs.path_of(self.sides["one"], "obligations").unlink()
        self.filled("one")
        self.assertEqual(self.run_on("one")["obligations"], (0, 2))
        self.filled("one")
        self.assertEqual({r["state"] for r in self.state("one").values()}, {"closed"})

    def test_a_refused_line_holds_back_no_other_and_is_told(self):
        self.write("one", "decisions", '{"id": "d"}')
        self.write("one", "obligations", '{"id": "a"}', '{"id": "bad"}', '{"id": "b"}')
        real = rs.db.query

        def query(profile, login, sql, *more):
            if "record_add" in sql and '"bad' in sql.replace("\\", ""):
                raise rs.db.Refused("not this one")
            return real(profile, login, sql, *more)
        with self.reading("one"), mock.patch.object(rs.db, "query", query):
            with self.assertRaisesRegex(ValueError, "1 lines of obligations were refused"):
                rs.run(self.sides["one"], "personal")
            self.assertIn("do not reach the config database", rs.old(self.sides["one"]))
        self.assertEqual((self.check("one")["decisions"], self.check("one")["obligations"]), ((1, 0, 0), (2, 1, 0)))
        self.run_on("one")
        self.filled("one")
        with self.reading("one"):
            self.assertEqual(rs.old(self.sides["one"]), "")

    def test_the_close_of_another_machines_own_row_of_the_same_id_closes_no_row_here(self):
        for first, second in (("one", "two"), ("two", "one")):
            ident = f"health-{first}"
            self.opened(first, ident)
            self.opened(second, ident)
            self.write("two", "obligations", json.dumps(dict(t="close", id=ident, ts=time.time() + 1, evidence="#1 merged")))
        self.run_on("one")
        self.run_on("two")
        self.filled("one")
        self.filled("two")
        self.assertEqual({r["state"] for r in self.state("one").values()}, {"open"})
        self.assertEqual({r["state"] for r in self.state("two").values()}, {"closed"})

    def test_a_row_written_seconds_out_of_time_keeps_its_place_and_an_old_one_sent_late_its_time(self):
        line = lambda ident, ts: json.dumps(dict(id=ident, ts=ts))  # noqa: E731
        rows = [("one", 1, line("open", 1000)), ("one", 2, line("shape", 997)), ("two", 3, line("two", 998)), ("one", 4, line("late", 100))]
        self.assertEqual([json.loads(row[2])["id"] for row in rs.in_order(rows)], ["late", "two", "open", "shape"])

    # G: the other folders of a profile
    def test_a_second_project_of_the_profile_comes_in_by_its_line_in_shared_alone(self):
        both = {}
        for machine in ("one", "two"):
            root = both[machine] = self.tmp / f"{self.id()}-shop-{machine}"
            (root / ".context").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "remote", "add", "origin", "https://example.com/me/shop"], check=True)
        self.opened("one", "here", owner="t1")
        first, second = self.sides["one"], both["one"]
        rs.path_of(second, "obligations").write_text(json.dumps(dict(t="open", id="shop", ts=time.time(), item="x", owner="t1")) + "\n")
        with self.reading("one", first):
            self.assertEqual(rs.nightly(), f"{first.name} the same as the database")
            self.assertEqual(ob.store_state(second)[0].keys(), {"shop"})  # as before: its own file, no network
        with self.reading("one", first, second):
            self.assertEqual(rs.nightly().count("the same as the database"), 2)
        with self.reading("two", self.sides["two"], both["two"]):
            for root, ident in ((self.sides["two"], "here"), (both["two"], "shop")):
                self.assertEqual(rs.fetch(root), "")
                self.assertEqual({k: r["owner"] for k, r in ob.store_state(root)[0].items()}, {ident: "t1@one"})
    # /G

    def test_one_command_switches_a_folder_on_and_one_takes_it_back(self):
        root = self.sides["two"]
        self.opened("one", "p1", owner="t17")
        self.run_on("one")
        self.opened("two", "p2", owner="t1")
        with self.reading("two", self.tmp / "other"), mock.patch.object(rs, "GATHER_S", 0):
            before = (rs.db.files() / "shared").read_text()
            with mock.patch.object(rs, "compare", return_value=({"handoff": [0, 1, 0, 0, 0]}, {"p2": "differs"})):
                self.assertEqual(rs.main(["on", str(root)]), 1)
            self.assertEqual((rs.db.files() / "shared").read_text(), before, "a difference leaves everything as it was")
            self.assertEqual(rs.main(["on", str(root)]), 0)
            self.assertEqual(ob.store_state(root)[0].keys(), {"p1", "p2"})
            self.assertEqual(rs.main(["off", str(root)]), 0)
            self.assertEqual(((rs.db.files() / "shared").read_text(), ob.store_state(root)[0].keys()), (before, {"p2"}))

    def test_compare_names_each_open_row_that_is_not_the_same_on_both_sides(self):
        root = self.sides["two"]
        self.opened("one", "p1", owner="t17")
        self.run_on("one")
        self.opened("two", "p2", owner="t1")
        self.opened("two", "p3", owner="t1", next="password: hunter2")
        self.run_on("two")
        self.filled("two")

        def said():
            out = io.StringIO()
            with self.reading("two"), mock.patch.object(rs, "GATHER_S", 0), contextlib.redirect_stdout(out):
                return rs.main(["compare", str(root)]), out.getvalue()
        code, text = said()
        self.assertEqual((code, "handoff: 2 the same, 0 differ, 0 only here, 0 only in the database, 1 kept here because of a key" in text), (0, True), text)
        self.assertTrue("  p1: same" in text and "  p3: differs" in text and "hunter2" not in text, text)
        self.opened("two", "p4", owner="t1")
        self.assertIn("2 the same, 0 differ, 1 only here, 0 only in the database", said()[1])
        self.run_on("two")
        whole = self.lines("two", "obligations")
        self.write("two", "obligations", json.dumps(dict(t="update", id="p2", ts=time.time(), changes=dict(next="x"))))
        self.assertIn("2 the same, 1 differ, 0 only here, 0 only in the database", said()[1])
        rs.path_of(root, "obligations").write_text(whole[1] + "\n" + whole[2] + "\n")
        self.assertIn("2 the same, 0 differ, 0 only here, 1 only in the database", said()[1])
        self.assertEqual(said()[0], 1)

    def test_a_check_names_the_lines_that_stay_and_fails_when_they_are_many(self):
        self.write("one", "obligations", '{"id": "a"}', '{"note": "password: hunter2"}')
        self.run_on("one")
        def said():
            out = io.StringIO()
            with self.on("one"), mock.patch.object(rs.boundaries, "profile_of", return_value="personal"), contextlib.redirect_stdout(out):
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
        with self.on("one"), mock.patch.object(rs.boundaries, "profile_of", return_value="personal"):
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
        with self.on("one"), mock.patch.object(rs.boundaries, "profile_of", return_value="personal"), mock.patch.object(rs, "GATHER_S", .4), \
                concurrent.futures.ThreadPoolExecutor(8) as pool, mock.patch.object(rs, "run", wraps=rs.run) as ran:
            self.write("one", "obligations", *(json.dumps(dict(id=i)) for i in range(8)))
            self.assertEqual(set(pool.map(lambda _: rs.main(["run", str(self.sides["one"]), "--poked"]), range(8))), {0})
        self.assertEqual(ran.call_count, 1)
        self.assertEqual(self.check("one")["obligations"], (8, 0, 0))

    def test_an_away_database_loses_nothing_and_says_so(self):
        self.write("one", "obligations", '{"id": "a"}')
        out = io.StringIO()
        with self.on("one"), mock.patch.object(rs.db, "query", side_effect=rs.db.Away("no line")), mock.patch.object(rs.boundaries, "profile_of", return_value="personal"), \
                contextlib.redirect_stderr(out):
            self.assertEqual(rs.main(["run", str(self.sides["one"])]), rs.db.AWAY)
        self.assertIn("no line", out.getvalue())
        self.assertEqual(self.run_on("one")["obligations"], (1, 0))


for inherited in [n for n in dir(base.Real) if n.startswith("test_")]:
    setattr(Sync, inherited, None)  # only the empty server is shared; those tests run in their own file
if __name__ == "__main__":
    unittest.main()
