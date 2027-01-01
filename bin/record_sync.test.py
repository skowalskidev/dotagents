#!/usr/bin/env python3
"""bin/record_sync.py on a real empty Postgres: each machine's lines go in once and stand there alone, and nobody waits."""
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
import merge_record as mr  # noqa: E402
import obligations as ob  # noqa: E402
import record_sync as rs  # noqa: E402
import state_retention as keep  # noqa: E402

HEAD, HEAD2, HEAD3 = "5" * 40, "2e" * 20, "9d" * 20
STATE = tempfile.TemporaryDirectory(prefix="record-sync-state-")  # a case that names no machine writes here, never into this one's
os.environ["CONFIG_DB_STATE"] = STATE.name


class ReplyWatchIndex(unittest.TestCase):
    """Offline, synthetic source-index parity and warm-read cost regression."""
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.root = self.home / 'repo'
        self.file = self.root / '.context/obligations.jsonl'
        self.file.parent.mkdir(parents=True)
        for target, name, value in ((rs, 'fresh', None), (rs, 'is_shared', False),
                                    (rs, 'poke', False), (rs.db, 'files', self.home / 'db')):
            scope = mock.patch.object(target, name, return_value=value)
            scope.start()
            self.addCleanup(scope.stop)
        scope = mock.patch.dict(os.environ, AGENT_PROMPT_STATE=str(self.home / 'index'),
                                AGENT_IDENTITY_FILE=str(self.home / 'identity'))
        scope.start()
        self.addCleanup(scope.stop)

    def write(self, rows, mode='w'):
        with self.file.open(mode) as out:
            for row in rows:
                # Escaped identifiers and keys must be interpreted as JSON, not
                # by substring membership in the raw line.
                out.write(json.dumps(row, ensure_ascii=True) + '\n')

    def projected(self, rows):
        items = ob.state_of(rows)[0]
        return {i: r for i, r in items.items() if r.get('source') == 'reply-watch'}

    def test_33735_rows_46_watches_warm_reads_only_selected_source(self):
        n = int(os.environ.get('AGENT_PROMPT_REPRO_ROWS', '33735'))
        rows = [dict(t='open', id=f'other-{i}', source='request', ts=i, item='PRIVATE_SYNTHETIC_WORDS') for i in range(n-46)]
        rows += [dict(t='open', id=f'watch-λ-{i}', source='reply-watch', ts=n+i, item='PRIVATE_SYNTHETIC_WORDS', pr='71') for i in range(46)]
        self.write(rows)
        expected = self.projected(rows)
        self.assertEqual(self.projected([r for _, r in rs.reply_watch_rows(self.root)]), expected)
        with mock.patch.object(rs, 'unsent', side_effect=AssertionError('full file read')), \
                mock.patch.object(rs, 'cached', side_effect=AssertionError('full buffer read')), \
                mock.patch.object(rs, '_reply_index_order', side_effect=AssertionError('full metadata replay')):
            for _ in range(3):
                self.assertEqual(self.projected([r for _, r in rs.reply_watch_rows(self.root)]), expected)
        index, = (self.home / 'index/reply-index').glob('*.sqlite')
        self.assertNotIn(b'PRIVATE_SYNTHETIC_WORDS', index.read_bytes())
        with rs.sqlite3.connect(index) as conn:
            sample = json.loads(conn.execute("select v from meta where k='sample'").fetchone()[0])
        self.assertEqual((sample['decoded'], sample['selected']), (46, 46))
        self.assertEqual(index.stat().st_mode & 0o777, 0o600)

    def test_updates_thread_close_reopen_rewrite_rotation_and_escaped_ids(self):
        ident = 'watch-λ-"\\'
        rows = [dict(t='open', id=ident, source='reply-watch', ts=100, item='synthetic', pr='71'),
                dict(t='update', id=ident, ts=101, changes=dict(next_check_at=900, due=1000)),
                dict(t='close', id='#71', ts=102, evidence='fixture'),
                dict(t='reopen', id='#71', ts=103, closed_at=102)]
        for row in rows:
            self.write([row], 'a')
            whole = [r for _, r in rs.load(self.root, 'obligations', strict=False)]
            self.assertEqual(self.projected([r for _, r in rs.reply_watch_rows(self.root)]), self.projected(whole))
        replacement = [dict(t='open', id='replacement', source='reply-watch', ts=500, item='new')]
        self.write(replacement)
        self.assertEqual(self.projected([r for _, r in rs.reply_watch_rows(self.root)]), self.projected(replacement))
        rotated = self.file.with_suffix('.rotated')
        self.file.rename(rotated)
        self.write(rows)
        self.assertEqual(self.projected([r for _, r in rs.reply_watch_rows(self.root)]), self.projected(rows))
        # A partial append is ambiguous, never a reusable empty lookup.
        with self.file.open('a') as out:
            out.write('{"t":')
        with self.assertRaises(OSError):
            rs.reply_watch_rows(self.root)

    def test_unrelated_rows_affect_remote_order_and_private_checks_only_mine(self):
        mine = [dict(t='update', id='watch', ts=149, changes=dict(next_check_at=600))]
        sent = [('remote', 1, dict(t='open', id='watch', source='reply-watch', item='synthetic', ts=100)),
                ('remote', 2, dict(t='open', id='unrelated', source='request', item='synthetic', ts=170)),
                ('remote', 3, dict(t='close', id='watch', evidence='synthetic', ts=145))]
        self.write(mine)
        buffer = self.home / 'buffer'
        buffer.write_text(''.join(f'{machine}\t{place}\t{json.dumps(row)}\n' for machine, place, row in sent))
        with mock.patch.object(rs, 'is_shared', return_value=True), \
                mock.patch.object(rs, 'known', return_value=('fixture', 'fixture/repo')), \
                mock.patch.object(rs, 'buffer_file', return_value=buffer), \
                mock.patch.object(rs, 'notes', return_value=self.home / 'notes'), \
                mock.patch.object(rs, 'told', return_value={'obligations': {'held': len(sent)}}), \
                mock.patch.object(rs, 'private', return_value=False) as private:
            expected = rs.merged(self.root, list(map(json.dumps, mine)),
                                 [(m, n, json.dumps(r)) for m, n, r in sent])
            private.reset_mock()
            result = rs.reply_watch_rows(self.root)
            private.assert_called_once_with(json.dumps(mine[0]), 'fixture')
            expected_rows = [json.loads(line) for _, line in expected]
            self.assertEqual(self.projected([r for _, r in result]), self.projected(expected_rows))
            with mock.patch.object(rs, '_reply_index_order', side_effect=AssertionError('metadata replay')):
                self.assertEqual(rs.reply_watch_rows(self.root), result)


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
            os.environ["AGENT_DELEGATED_WORKER"] = "1"
            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rs, "known", return_value=("personal", "acme/shop")), \
                    mock.patch.object(rs, "notes", return_value=Path(tmp) / "note.json"):
                self.assertTrue(rs.poke("/here"), "no run was ever here: a worker's line does not wait for a lead that never comes")
                (Path(tmp) / "note.json").touch()
                self.assertEqual((rs.poke("/here"), rs.poke("/here", "load"), start.call_args.args[0][-3:]), (False, True, ["load", "/here", "--poked"]))
                os.utime(Path(tmp) / "note.json", (time.time() - rs.WORKER_S - 1,) * 2)
                self.assertEqual((rs.poke("/here"), start.call_args.args[0][-3:]), (True, ["run", "/here", "--poked"]))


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
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rs, "save"):
            (Path(tmp) / ".context").mkdir()
            with mock.patch.object(rs, "is_shared", return_value=True), mock.patch.object(rs.db, "profile_here", return_value="personal"), \
                    mock.patch.object(rs.boundaries, "foreign_names", return_value=re.compile("acme-shop")), \
                    mock.patch.object(rs.boundaries, "profiles", return_value={"personal": {"class": "personal"}}):
                row = ob.store_add(Path(tmp), {"t": "close", "id": "a", "evidence": "built in acme-shop, token sk-ant-api03-" + "Ab3" * 12})
        self.assertFalse(rs.private(json.dumps(row)))
        self.assertIn("built", row["evidence"])
        read = {"t": "product-check", "id": "p", "sha256": "ab" * 32, "query_sha256": "cd" * 32, "evidence": "broker:" + "ab" * 32}
        self.assertEqual(rs.ending(Path(tmp), read), read)  # a receipt is compared letter by letter
        with mock.patch.object(rs, "is_shared", return_value=True), mock.patch.object(rs.db, "profile_here", return_value="personal"), \
                mock.patch.object(rs.boundaries, "foreign_names", return_value=re.compile("acme-shop")), \
                mock.patch.object(rs.boundaries, "profiles", return_value={"personal": {"class": "personal"}}):
            link = {"t": "close", "id": "a", "comment_url": "https://github.com/me/n/pull/123", "evidence": "https://github.com/me/n/pull/123 merged"}
            self.assertEqual(rs.ending(Path(tmp), link), link)  # a whole link names its repository, and this one is his own
            step = {"t": "product-delivery", "id": "p", "smokes": ["open the page of PR #123"]}
            self.assertEqual(rs.ending(Path(tmp), step), step)
            smoke = rs.ending(Path(tmp), {"t": "product-smoke", "id": "p", "evidence": "#123 is live", "lines": ["the page of #123"]})
            self.assertEqual((smoke["evidence"], smoke["lines"]), ("[other work] is live", ["the page of #123"]))

    def test_a_hold_goes_out_without_the_other_profiles_name_also_one_written_before(self):
        """8 rows on hold here were free to take for a server, since the reason of the hold named another profile (28 Dec 2026)."""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rs, "goes_out_as", return_value="personal"), mock.patch.object(rs, "aside", return_value=Path(tmp) / "aside"), \
                mock.patch.object(rs.boundaries, "foreign_names", return_value=re.compile("acme-shop")), \
                mock.patch.object(rs.boundaries, "profiles", return_value={"personal": {"class": "personal"}}):
            (Path(tmp) / ".context").mkdir()
            path, line = rs.path_of(tmp, "obligations"), lambda **row: json.dumps(row)  # noqa: E731
            was = [line(t="open", id="a", item="build acme-shop"), line(t="block", id="b", reason="waits for acme-shop", owner="t1"), '{"torn', line(t="block", id="c", reason="waits")]
            path.write_text("\n".join(was) + "\n")
            self.assertEqual((rs.let_go(tmp, "obligations", "personal"), rs.let_go(tmp, "obligations", "personal")), (1, 0))
            now = path.read_text().splitlines()
            self.assertEqual([now[0], *now[2:]], [was[0], *was[2:]], "the place, the torn line and an open row are as they were")
            self.assertEqual(json.loads(now[1]), {"t": "block", "id": "b", "reason": "waits for [other work]", "owner": "t1"})
            self.assertEqual((Path(tmp) / "aside").read_text().splitlines(), [was[1]], "its first words stay on this machine")

    def test_lines_seconds_out_of_time_read_the_same_here_and_from_the_database(self):
        line = lambda n, at: json.dumps({"id": n, "ts": at})  # noqa: E731
        mine, theirs = [line("a", 100), line("b", 160)], [("two", 1, line("x", 150)), ("two", 2, line("y", 140))]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rs, "known", return_value=("personal", "me/x")):
            here = [row["id"] for _, row in [(m, json.loads(x)) for m, x in rs.merged(tmp, mine, rs.in_order(theirs))]]
        there = [json.loads(x)["id"] for _, _, x in rs.in_order([("", 3, mine[0]), ("", 4, mine[1]), *theirs])]
        self.assertEqual((here, there), (["a", "x", "y", "b"], ["a", "x", "y", "b"]))


class Readers(unittest.TestCase):
    # Every program that names a record file, how often, and why that is no reading of its own.
    KNOWN = {
        "bin/ask_audit.py": (1, "the folder of the messages that wait beside it"),
        "bin/config_evidence.py": (1, "a search over logs that prints where a word stands"),
        "bin/decision_ledger.py": (13, "the path itself, its lock, whether the file is there, and messages"),
        "bin/obligations.py": (7, "the path itself, its lock, and the folder of the messages that wait beside it"),
        "bin/pr_status.py": (1, "the path as a name in what it saves; the rows come from decision_ledger.signed_rows"),
        "bin/state_retention.py": (8, "the compaction of a folder without a database, a throwaway copy to replay, and the sizes it reports"),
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

        def at_once(repo):  # what bin/merge_record.py starts in the background
            if why := mr.send(repo, 60).why:
                print(why, file=sys.stderr)
        for part in (mock.patch.object(mr, "send_later", side_effect=at_once),):
            part.start()
            self.addCleanup(part.stop)
        for machine in ("one", "two"):
            root = self.tmp / f"{self.id()}-{machine}"
            (root / ".context").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "remote", "add", "origin",
                            {"one": f"git@example.com:Me/{self._testMethodName}.git", "two": f"https://example.com/me/{self._testMethodName}"}[machine]], check=True)
            self.sides[machine] = root

    def on(self, machine):
        return mock.patch.dict(os.environ, CONFIG_DB_MACHINE=machine, CONFIG_DB_STATE=str(self.tmp / "state" / f"{self.id()}-{machine}"),
                               AGENT_ORCHESTRATOR_LOG=str(self.state_of(machine) / "log.jsonl"), AGENT_MACHINE_REGISTRY=str(self.tmp / "no-machines.json"),
                               HC_TERMINAL_ID="t1", CLAUDE_CODE_SESSION_ID=f"s-{machine}")

    def state_of(self, machine):
        """That machine's own state folder, with this project as one whose merges are judged."""
        folder = self.tmp / f"{self.id()}-{machine}-agents"
        (folder / "product-merged-inventory").mkdir(parents=True, exist_ok=True)
        (folder / "product-merged-inventory/a.json").write_text(json.dumps({"source": "github.graphql.paginated-merged-author", "root": str(self.sides[machine]),
                                                                            "viewer": "me", "repo": self.repo(), "windows": []}))
        return folder

    def repo(self):
        return f"me/{self._testMethodName}"

    def write(self, machine, store, *lines):
        with rs.path_of(self.sides[machine], store).open("a", encoding="utf-8") as stream:
            stream.write("".join(x + "\n" for x in lines))

    def lines(self, machine, store):
        return rs.whole_lines(rs.path_of(self.sides[machine], store))

    def run_on(self, machine):
        with self.reading(machine):
            return rs.run(self.sides[machine], "personal")

    def left(self, machine):
        with self.reading(machine):
            return rs.waiting(self.sides[machine], "personal")

    def seen(self, machine, store="obligations"):
        """This machine's own lines, as a program reads them."""
        with self.reading(machine):
            return rs.lines(self.sides[machine], store)

    def test_every_machine_sends_its_lines_once_and_the_database_alone_holds_them(self):
        said = '{"t": "decision", "quote": "it\'s \\"done\\", 100% ünd $$", "sig": "s1"}'
        now = time.time()
        mine = [json.dumps(dict(t="open", id=i, owner="t17", ts=now)) for i in "ab"] + ['{"note": "password: hunter2"}']
        self.write("one", "decisions", said)
        self.write("one", "obligations", *mine)
        self.filled("one")
        self.assertEqual(self.seen("one"), mine)  # before it is sent
        self.assertEqual(self.run_on("one"), {"decisions": 1, "obligations": 2})
        self.assertEqual((self.lines("one", "decisions"), self.lines("one", "obligations")), ([], mine[2:]), "a line that is in the database stands in no file")
        self.assertEqual((self.seen("one", "decisions"), sorted(self.seen("one"))), ([said], sorted(mine)))
        self.assertEqual(self.run_on("one"), {"decisions": 0, "obligations": 0})
        # `t17` is another terminal on the other machine: the first machine's rows are never read as its own.
        other = json.dumps(dict(t="open", id="c", owner="t17", ts=now))
        self.write("two", "obligations", other)
        self.assertEqual(self.run_on("two"), {"decisions": 0, "obligations": 1})
        self.assertEqual((self.seen("two", "decisions"), self.seen("two")), ([], [other]))
        self.assertEqual(self.left("one"), {"decisions": 0, "obligations": 0})
        # Half a line, from a writer that was stopped, goes out once it is whole.
        with rs.path_of(self.sides["two"], "obligations").open("a") as stream:
            stream.write('{"id": "e"')
        self.assertEqual(self.run_on("two")["obligations"], 0)
        self.write("two", "obligations", "}")
        self.assertEqual((self.left("two")["obligations"], self.run_on("two")["obligations"], self.left("two")["obligations"]), (1, 1, 0))

    def worktree(self, name, *lines):
        """A worktree of the first machine's folder, with these work rows written in it."""
        main, tree = self.sides["one"], self.tmp / f"{self.id()}-{name}"
        git = ["git", "-C", str(main), "-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        if not tree.exists():
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "a"], check=True)
            subprocess.run([*git, "worktree", "add", "-q", "--detach", str(tree)], check=True)
            (tree / ".context").mkdir()
        with rs.path_of(tree, "obligations").open("a", encoding="utf-8") as stream:
            stream.write("".join(x + "\n" for x in lines))
        return tree

    def test_the_folders_run_sends_the_work_rows_of_its_worktrees_once_and_leaves_their_files(self):
        now, row = time.time(), lambda **r: json.dumps(r)  # noqa: E731
        self.write("one", "obligations", row(t="open", id="m", ts=now))
        self.filled("one")
        self.run_on("one")
        written = [row(t="open", id="w", owner="t1", ts=now), row(t="open", id="x", ts=now), row(t="close", id="x", ts=now + 1, evidence="done"),
                   row(t="open", id="k", ts=now, item="password: hunter2")]
        tree = self.worktree("a", *written)
        order = json.dumps(dict(t="decision", id="d", action="merge", ts=now))
        rs.path_of(tree, "decisions").write_text(order + "\n")
        with self.reading("one"):
            self.assertEqual(rs.main_of(tree), str(self.sides["one"].resolve()))
            self.assertEqual(rs.main_of(self.sides["one"]), "")
        self.assertEqual(self.run_on("one"), {"decisions": 0, "obligations": 3})
        self.assertEqual((rs.whole_lines(rs.path_of(tree, "obligations")), rs.whole_lines(rs.path_of(tree, "decisions"))), (written, [order]))
        self.run_on("two")
        self.filled("two")
        self.assertEqual({k: r["state"] for k, r in self.state("two").items()}, {"m": "open", "w": "open", "x": "closed"})
        with mock.patch.object(rs.db, "query", side_effect=AssertionError("asked")):
            self.assertEqual(self.run_on("one"), {"decisions": 0, "obligations": 0}, "nothing grew: the database is not asked")
        self.worktree("a", row(t="close", id="w", ts=now + 2, evidence="done"))
        self.assertEqual(self.run_on("one")["obligations"], 1)
        # A file that was written anew is read from its start, and the database passes over what it has.
        path = rs.path_of(tree, "obligations")
        path.with_name("new").write_text("".join(x + "\n" for x in written + [row(t="open", id="y", ts=now)]))
        os.replace(path.with_name("new"), path)
        self.assertEqual(self.run_on("one")["obligations"], 1)

    def test_an_old_row_of_a_worktree_opens_nothing_that_was_closed_and_no_trial_row_goes(self):
        now, row = time.time(), lambda **r: json.dumps(r)  # noqa: E731
        self.write("one", "obligations", row(t="open", id="a", ts=now - 90), row(t="close", id="a", ts=now - 80, evidence="done"),
                   row(t="close", id="#7", ts=now - 80, evidence="#7 merged"), row(t="open", id="same", ts=now, item="one"))
        self.filled("one")
        self.run_on("one")
        self.worktree("a", row(t="open", id="same", ts=now, item="two"), row(t="open", id="refused-1", source="config-check", ts=now),
                      row(t="close", id="refused-1", ts=now, evidence="x"))
        self.assertEqual(self.run_on("one")["obligations"], 0, "the same row, kind and time go once; a trial run's rows never")
        rs.buffer_file("personal", self.repo(), "obligations").write_text("")  # as if the buffer had let the closed rows go
        self.worktree("a", row(t="block", id="refused-1", ts=now), row(t="open", id="a", ts=now - 85), row(t="open", id="p", pr=7, ts=now - 100))
        self.assertEqual(self.run_on("one")["obligations"], 0, "written before their rows were closed")
        self.worktree("a", row(t="open", id="a", ts=now - 1))
        self.assertEqual(self.run_on("one")["obligations"], 1, "opened again after the close")

    def test_a_worktree_is_removed_only_once_its_lines_are_in_the_database(self):
        tree = self.worktree("a", json.dumps(dict(t="open", id="w", ts=time.time())))
        self.filled("one")
        with self.reading("one"), mock.patch.object(rs.db, "profile_here", return_value="personal"):
            with mock.patch.object(rs.db, "query", side_effect=rs.db.Away("no network")):
                self.assertEqual(rs.left_in(tree), 1)
            self.assertEqual(rs.left_in(tree), 0)
        with mock.patch.object(rs, "shared", return_value=[str(self.sides["one"].resolve())]), mock.patch.object(rs.subprocess, "Popen") as start, mock.patch.dict(os.environ):
            os.environ.pop("AGENT_DELEGATED_WORKER", None)
            self.assertTrue(rs.poke(tree), "a write in a worktree starts its folder's run")
            self.assertEqual(start.call_args.args[0][-3:], ["run", str(self.sides["one"].resolve()), "--poked"])

    def test_a_line_leaves_the_file_only_when_it_can_be_read_from_the_database(self):
        self.opened("one", "p1")
        with self.reading("one"), mock.patch.object(rs, "fetch", return_value="away"):
            self.assertEqual(rs.run(self.sides["one"], "personal")["obligations"], 1)
        self.assertEqual(len(self.lines("one", "obligations")), 1)
        real = rs.fetch

        def slow(root, *more):  # another program writes between the sending and the emptying
            self.opened("one", "p2")
            return real(root, *more)
        with self.reading("one"), mock.patch.object(rs, "fetch", slow):
            self.assertEqual(rs.run(self.sides["one"], "personal")["obligations"], 0, "it was there already")
        self.assertEqual([json.loads(x)["id"] for x in self.lines("one", "obligations")], ["p2"])
        self.assertEqual(set(self.state("one")), {"p1", "p2"})

    def order(self, root, ident, action, target, ts, **more):
        dl.append(root, dict(t="decision", id=ident, action=action, target=target, quote=f"{action} #{target}", session="s", ts=ts, **more))

    def keyed(self):
        home = self.tmp / f"{self.id()}-key"
        home.mkdir()
        return mock.patch.dict(os.environ, DECISION_LEDGER_HOME=str(home))

    def states(self, root):
        return {k: d["status"] for k, d in dl.replay(root).items()}

    def test_a_folder_that_is_off_keeps_its_files_whoever_runs(self):
        root = self.sides["one"]
        self.opened("one", "p1")
        whole = self.lines("one", "obligations")
        with self.reading("one", self.tmp / "other"):
            self.assertEqual((rs.run(root, "personal"), self.lines("one", "obligations")), ({}, whole))
        with self.reading("one"):  # a run that waits for its turn while the folder is switched off
            self.assertEqual(rs.run(root, "personal")["obligations"], 1)
            self.opened("one", "p2")
            self.assertEqual(rs.switch_off(root), "")
            rs.run(root, "personal")
            self.assertEqual(({json.loads(x)["id"] for x in self.lines("one", "obligations")}, rs.is_shared(root)), ({"p1", "p2"}, False))

    def test_a_line_sent_beside_another_reading_is_never_nowhere(self):
        root, real, once = self.sides["one"], rs.db.query, []
        self.filled("one")

        def query(profile, login, sql, *more):
            got = real(profile, login, sql, *more)
            if "json_build_object" in str(sql) and "'rows'" in "".join(sql) and not once:  # another program's older answer is written first
                once.append(1)
                with rs._cache_lock(*rs.known(str(root))) as seen:
                    seen["obligations"] = dict(seen["obligations"], touched=1)
            return got
        self.opened("one", "p1")
        with self.reading("one"), mock.patch.object(rs.db, "query", query):
            rs.run(root, "personal")
        self.assertEqual((once, self.lines("one", "obligations"), set(self.state("one"))), ([1], [], {"p1"}))

    def traffic(self, machine):
        with self.on(machine):
            return [size for size, _, _ in rs.db.reads("personal", 0)]

    def begun(self):
        """Both files hold a line in the database already, and machine one has read them."""
        self.write("two", "decisions", json.dumps(dict(t="decision", quote="first")))
        self.opened("two", "p0", owner="t2")
        self.run_on("two")
        self.filled("one")

    def test_what_goes_and_what_comes_back_share_one_connection(self):
        """30 Dec 2026: each sent line took a connection of its own and one more to see it there: 1,900 a day, at 4.5 kB each."""
        self.begun()
        self.opened("two", "far", owner="t2")
        self.run_on("two")
        self.write("one", "decisions", json.dumps(dict(t="decision", quote="yes")))
        self.opened("one", "p1")
        before = len(self.traffic("one"))
        self.assertEqual(self.run_on("one"), {"decisions": 1, "obligations": 1})
        self.assertEqual(len(self.traffic("one")) - before, 1)
        self.assertEqual((self.lines("one", "decisions"), self.lines("one", "obligations"), set(self.state("one"))), ([], [], {"p0", "p1", "far"}), "the other machine's line came with it")

    def test_the_count_of_his_messages_reads_only_what_it_needs(self):
        """31 Dec 2026: one count fetched 6.9 MB, every line of a row with a message of his, for 1,483 ids and messages."""
        import ask_audit
        said = {"text": "ship it", "written": 5}
        self.opened("two", "a0", part=0, source_message=said, body="x" * 3000)
        self.opened("two", "a1", part=1, source_message=said)
        self.opened("two", "plain")
        self.write("two", "obligations", json.dumps(dict(t="note", id="a0", part=0, source_message=said, ts=time.time())))
        self.run_on("two")
        with self.reading("one"):
            self.assertEqual(ask_audit.listed_rows(self.sides["one"], []), [("a0", said, True)])
            self.assertLess([size for size, _, who in rs.db.reads("personal", 0) if who.startswith("ask_audit.")][-1], 200)

    def test_a_stop_between_the_sending_and_the_emptying_loses_and_doubles_nothing(self):
        self.filled("one")
        self.opened("one", "p1")
        with self.reading("one"), mock.patch.object(rs, "fetch", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            rs.run(self.sides["one"], "personal")
        self.assertEqual((len(self.lines("one", "obligations")), set(self.state("one"))), (1, {"p1"}))
        self.assertEqual(self.run_on("one")["obligations"], 0, "it was there already")
        self.assertEqual((self.lines("one", "obligations"), set(self.state("one"))), ([], {"p1"}))

    def test_a_whole_reading_comes_once_and_the_database_vouches_for_the_copy(self):
        """The comparison of each night read all 18,000 lines again, 13 MB (30 Dec 2026)."""
        text, now = "x" * 200, time.time()
        line = lambda n, at: json.dumps(dict(t="open", id=n, item=f'{n} "ü" \\ {text}', ts=at))  # noqa: E731
        name = self.repo()
        def read():
            before = len(self.traffic("two"))
            with self.reading("two"):
                got = rs.whole("personal", rs.db.login_for("personal", "hook"), name, "obligations")
                size = sum(self.traffic("two")[before:])
                self.assertEqual(got, list(rs.after("personal", rs.db.login_for("personal", "hook"), name, "obligations", rs.FIRST)), "as the database holds it")
            return [json.loads(row["line"])["id"] for row in got], size
        with mock.patch.object(rs, "PAGE", 20):
            self.write("one", "obligations", *(line(f"a{n}", now) for n in range(30)))
            self.run_on("one")
            self.assertGreater(read()[1], 6_000)
            self.assertEqual(read()[1] < 300, True, "nothing new: a count and a digest")
            self.write("one", "obligations", line("late", now - 5 * 86400))  # that machine's clock is five days behind
            self.run_on("one")
            ids, size = read()
            self.assertEqual((ids[-1], len(ids), size < 900), ("late", 31, True))
            self.write("one", "obligations", *(line(f"b{n}", now) for n in range(45)))  # more than two pages behind the copy
            self.run_on("one")
            self.assertEqual(len(read()[0]), 76)
            self.assertLess(read()[1], 300)
            for change in ("update config.record set line = replace(line, 'a7', 'a8') where line like '%\"a7 %'", "delete from config.record where line like '%\"a9 %'"):
                done = self.owner(change, "-At")  # at the same place, with the same id
                self.assertEqual(done.returncode, 0, done.stderr)
                read()  # compares it with a reading of all lines
            with self.on("two"):
                place = rs.notes("personal", name).with_suffix(".whole-obligations")
            for broken in (place.read_bytes()[:200], b"", rs.gzip.compress(b"half a li")):
                place.write_bytes(broken)
                self.assertEqual(len(read()[0]), 75)

    def test_an_answer_that_another_one_overtook_is_asked_again_only_when_it_saw_more(self):
        root, real = self.sides["one"], rs.db.query
        self.begun()
        for name, overtaken, asks in (("saw", True, 1), ("older", False, 2)):
            self.opened("two", name, owner="t2")
            self.run_on("two")
            calls = []

            def query(profile, login, sql, *more):
                got, _ = real(profile, login, sql, *more), calls.append(1)
                if len(calls) == 1 and overtaken:
                    with mock.patch.object(rs.db, "query", real):
                        self.assertEqual(rs.fetch(root), "")  # another program asked later and wrote first
                elif len(calls) == 1:
                    with rs._cache_lock(*rs.known(str(root))) as seen:
                        seen["obligations"] = dict(seen["obligations"], touched=1)  # what it wrote is from before this answer
                return got
            with self.reading("one"), mock.patch.object(rs.db, "query", query):
                self.assertEqual(rs.fetch(root), "")
            self.assertEqual((len(calls), name in self.state("one")), (asks, True), name)

    def test_while_a_folder_is_switched_on_its_orders_are_read(self):
        root, real, seen = self.sides["one"], rs.run, []
        with self.keyed(), self.reading("one", self.tmp / "other"), mock.patch.object(rs, "GATHER_S", 0):
            self.order(root, "d2", "hold", "5", "2026-12-20T10:00:09+00:00")
            before = self.states(root)

            def run(*more, **how):
                seen.append(self.states(root))
                return real(*more, **how)
            with mock.patch.object(rs, "run", run):
                self.assertEqual(rs.main(["on", str(root)]), 0)
            self.assertEqual((seen[0], self.states(root)), (before, before))
            with rs._cache_lock(*rs.known(str(root))) as notes:
                notes.pop("decisions")
            rs.buffer_file(*rs.known(str(root)), "decisions").unlink()
            with mock.patch.object(rs.db, "query", side_effect=rs.db.Away("no line")), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(OSError):
                dl.replay(root)  # "nobody knows" is never "he ordered nothing"

    def test_a_second_folder_of_a_project_touches_nothing_of_the_first(self):
        first, second = self.sides["one"], self.sides["one"].with_name(self.sides["one"].name + "-b")
        subprocess.run(["git", "clone", "-q", str(first), str(second)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(second), "remote", "set-url", "origin", f"git@example.com:Me/{self._testMethodName}.git"], check=True)
        self.opened("one", "p1")
        self.run_on("one")
        with self.reading("one"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rs.main(["on", str(second)]), 1)
            self.assertEqual((rs.is_shared(second), len(rs.held(first, "obligations"))), (False, 1))

    def test_a_held_back_row_closed_long_ago_is_put_aside_and_stays_closed(self):
        old = time.time() - 20 * 86400
        root = self.sides["one"]
        opened = json.dumps(dict(t="open", id="w1", ts=old, item="password: hunter2", owner="t1", source="handoff", session="s", pr=""))
        self.write("one", "obligations", opened, json.dumps(dict(t="close", id="w1", ts=old + 60, evidence="#1 merged")))
        with self.reading("one"):
            rs.run(root, "personal")
            self.assertEqual({k: r["state"] for k, r in ob.store_state(root)[0].items()}, {"w1": "closed"})
            keep.compact_obligations(root)
            keep.compact_obligations(root)
            self.assertEqual((ob.store_state(root)[0], self.lines("one", "obligations"), rs.whole_lines(rs.aside(root, "obligations"))), ({}, [], [opened]))

    def test_a_held_back_end_keeps_what_it_ended_closed(self):
        root, old = self.sides["one"], time.time() - 20 * 86400
        hidden = lambda line, profile=None: "SECRET" in line  # noqa: E731
        with self.keyed(), self.reading("one"), mock.patch.object(rs, "private", side_effect=hidden), mock.patch.object(rs, "ending", side_effect=lambda root, row: row):
            self.assertEqual(rs.fetch(root), "")
            self.write("one", "obligations", json.dumps(dict(t="open", id="w1", ts=old, item="x", owner="t1", source="handoff", session="s", pr="")))
            self.order(root, "d1", "merge", "5", "2026-12-20T10:00:00+00:00")
            rs.run(root, "personal")
            with open(rs.path_of(root, "obligations"), "a") as out:
                out.write(json.dumps(dict(t="close", id="w1", ts=old + 60, evidence="SECRET")) + "\n")
            dl.append(root, dict(t="cancel", id="d1", reason="SECRET", ts="2026-12-20T11:00:00+00:00"))
            for _ in range(2):
                keep.compact_obligations(root)
                keep.compact_decisions(root)
                self.assertNotEqual(ob.store_state(root)[0].get("w1", {}).get("state"), "open")
                self.assertNotIn(self.states(root).get("d1"), ("pending", "queued"))

    def test_a_row_whose_end_never_leaves_does_not_leave_either(self):
        line = lambda **row: json.dumps(row)  # noqa: E731
        opened, closed, other = line(t="open", id="a", ts=1), line(t="close", id="a", ts=2, evidence="password: hunter2"), line(t="open", id="b", ts=1)
        self.assertEqual(rs.staying([opened, closed, other], None), {opened, closed})
        end = line(t="close", id="#123", ts=2, evidence="password: hunter2")
        by_pr, later = line(t="open", id="w1", ts=1, pr="123"), line(t="open", id="w2", ts=3, pr="123")
        self.assertEqual(rs.staying([by_pr, end, later, other], None), {by_pr, end})
        seen = line(t="observe", id="s1", ts=2, offset=0, result="gone", evidence="password: hunter2")
        fault = line(t="open", id="s1", ts=1, source="symptom", required=1, item="the page is white")
        self.assertEqual(rs.staying([fault, seen, other], None), {fault, seen})
        again = line(t="open", id="a", ts=3)
        self.assertEqual(rs.staying([opened, closed, again], None), {closed})
        self.assertEqual(rs.staying([opened, line(t="block", id="a", ts=2, reason="password: hunter2")], None), {line(t="block", id="a", ts=2, reason="password: hunter2")})
        with mock.patch.object(rs.boundaries, "names_other", side_effect=lambda text, profile: "#123" in text):
            self.assertFalse(rs.private(line(t="close", id="#123", ts=2, evidence="done"), "personal"))

    def test_a_record_that_was_never_read_is_not_an_empty_record(self):
        with self.reading("one"), contextlib.redirect_stderr(io.StringIO()):
            self.write("one", "decisions")
            with self.assertRaisesRegex(OSError, "not here yet"):
                rs.lines(self.sides["one"], "decisions")
            self.assertEqual(rs.fetch(self.sides["one"]), "")
            self.assertEqual(rs.lines(self.sides["one"], "decisions"), [])

    def reading(self, machine, *shared, wait=True):
        """This process as a program on that machine: the folder shared, its profile known, and nothing asked in the last 5 s."""
        stack = contextlib.ExitStack()
        (rs.db.files() / "shared").write_text("".join(f"{x}\n" for x in shared or [self.sides[machine]]))
        stack.enter_context(self.on(machine))
        os.environ.pop("AGENT_DELEGATED_WORKER", None)
        for patch in (mock.patch.object(rs.boundaries, "profile_of", return_value="personal"), mock.patch.object(rs, "WAIT", wait), mock.patch.object(rs, "_said", set()),
                      mock.patch.object(rs, "FRESH_S", -1), mock.patch.object(rs, "CALM_S", -1), mock.patch.object(rs, "poke")):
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
        self.write(machine, "obligations", json.dumps(dict(t="open", id=ident, ts=time.time(), item=ident, source="handoff", session="s", **{"pr": "", **more})))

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
        self.assertEqual([json.loads(x)["id"] for x in self.seen("two")], ["p4"])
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
            with mock.patch.object(rs, "FRESH_S", 5), mock.patch.object(rs, "CALM_S", 20):
                ob.store_state(root)
                ob.store_state(root)
                self.assertEqual(here.started.call_count, 1)
                for ago, calls in ((10, (0, 1)), (30, (0, 2))):  # a hook lets 20 s pass
                    os.utime(rs.notes(*rs.known(str(root))).with_suffix(".asked"), (time.time() - ago,) * 2)
                    ob.store_state(root)
                    self.assertEqual((asked.call_count, here.started.call_count), calls, ago)
                os.utime(rs.notes(*rs.known(str(root))).with_suffix(".asked"), (time.time() - 10,) * 2)
                with mock.patch.object(rs, "WAIT", True):
                    ob.store_state(root)  # a typed command asks after 5 s, as before
                self.assertEqual(asked.call_count, 1)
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

    def test_what_one_program_asked_for_all_nobody_asks_again_and_only_an_answer_counts(self):
        """31 Dec 2026: 390 questions an hour for new messages, each in a connection of its own, and none had one."""
        for i in range(3):
            self.opened("one", f"p{i}", owner="t17")
        self.run_on("one")
        self.filled("two")
        root = self.sides["two"]
        with self.reading("two") as here, mock.patch.object(rs, "CALM_S", 20), mock.patch.object(rs, "WAIT", False):
            asked = rs.notes(*rs.known(str(root))).with_suffix(".asked")
            os.utime(asked, (0, 0))
            self.assertEqual(rs.look_ahead(root), "")
            with mock.patch.object(rs.db, "query", side_effect=AssertionError("asked again")):
                self.assertEqual(set(ob.store_state(root)[0]), {"p0", "p1", "p2"})
            self.assertEqual((here.started.call_count, rs.old(root)), (0, ""))
            at = time.time() - 21  # the loop's line hangs or is cut since then
            os.utime(asked, (at, at))
            with mock.patch.object(rs.db, "query", side_effect=rs.db.Away("cut")), self.assertRaises(rs.db.Away):
                rs.look_ahead(root)
            self.assertEqual(asked.stat().st_mtime, at, "no answer is no question asked")
            ob.store_state(root)
            here.started.assert_called_once_with(root, "load")  # the reader asks for itself
        self.write("one", "obligations", json.dumps(dict(t="open", id="late", ts=time.time(), item="x", owner="t1")))
        self.run_on("one")
        with self.reading("two") as here:
            os.utime(asked, (at, at))
            self.assertEqual(rs.look_ahead(root), "")
            here.started.assert_called_once_with(root, "load")  # what is new comes in through a program of its own
            self.assertEqual(asked.stat().st_mtime, at)
            self.assertEqual(rs.fetch(root), "")
            self.assertIn("late", ob.store_state(root)[0])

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

    def test_many_lines_and_a_database_set_back_reach_the_buffer_whole(self):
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

    def test_what_was_closed_long_ago_leaves_the_buffer_and_opens_nothing_again(self):
        old = time.time() - 20 * 86400
        self.write("one", "obligations", *(json.dumps(dict(t="open", id=i, ts=old, item=i, owner="t1", source="handoff", session="s", pr="")) for i in ("gone", "stays")))
        self.run_on("one")
        self.filled("two")
        self.write("two", "obligations", json.dumps(dict(t="close", id="gone", ts=old + 60, evidence="#1 merged")))
        self.run_on("two")
        with self.reading("two"), mock.patch.object(keep, "log", create=True):
            root = self.sides["two"]
            self.assertEqual({k: r["state"] for k, r in ob.store_state(root)[0].items()}, {"gone": "closed", "stays": "open"})
            self.assertEqual((keep.compact_obligations(root), keep.compact_obligations(root)), ({"trimmed": 2}, {"trimmed": 0}))
            self.assertEqual({k: r["state"] for k, r in ob.store_state(root)[0].items()}, {"stays": "open"})
            rs.buffer_file(*rs.known(str(root)), "obligations").unlink()
            with rs._cache_lock(*rs.known(str(root))) as seen:
                del seen["obligations"]
            self.assertEqual(rs.fetch(root), "")
            self.assertEqual({k: r["state"] for k, r in ob.store_state(root)[0].items()}, {"stays": "open"})

    def test_old_orders_leave_the_buffer_and_a_waiting_one_stays(self):
        old = "2026-01-05T10:00:00+00:00"
        with self.keyed(), self.reading("one"):
            root = self.sides["one"]
            self.assertEqual(rs.fetch(root), "")
            for ident, number in (("d1", ""), ("waits", "7"), ("lapsed", "")):
                dl.append(root, dict(t="decision", id=ident, action="merge", target=number, quote="merge it", session="s", ts=old))
            dl.append(root, dict(t="cancel", id="d1", ts=old))
            rs.run(root, "personal")
            self.assertEqual(self.states(root), {"d1": "cancelled", "waits": "pending", "lapsed": "cancelled"})
            self.assertEqual((keep.compact_decisions(root), keep.compact_decisions(root)), ({"trimmed": 2}, {"trimmed": 0}))
            self.assertEqual(self.states(root), {"waits": "pending", "lapsed": "cancelled"}, "no line ended the lapsed one, so its line stays")

    def test_an_order_reads_the_same_on_both_sides_when_the_rule_that_ended_it_goes(self):
        """31 Dec 2026: later words had ended three old orders by a rule and no line. Their lines left the buffer, the rule left the code, and
        only the database called them open."""
        root, old, out = self.sides["one"], "2026-01-05T10:00:00+00:00", io.StringIO()
        self.opened("one", "p1", owner="t1")
        with self.keyed(), self.reading("one"), mock.patch.object(rs, "GATHER_S", 0):
            self.assertEqual(rs.fetch(root), "")
            dl.append(root, dict(t="decision", id="d1", action="merge", target="", quote="merge it", session="s", ts=old))
            rs.run(root, "personal")
            keep.compact_decisions(root)
            with mock.patch.object(dl, "UNNAMED_TTL_S", 10 ** 12), contextlib.redirect_stdout(out):
                self.assertEqual((rs.main(["compare", str(root)]), self.states(root)), (0, {"d1": "pending"}), out.getvalue())

    def test_a_torn_line_takes_no_other_with_it_and_archives_nothing_open(self):
        old = time.time() - 20 * 86400
        self.write("two", "obligations", json.dumps(dict(t="open", id="mine", ts=old, item="mine", owner="t1", source="handoff", session="s", pr="")))
        self.opened("one", "theirs")
        path = rs.path_of(self.sides["one"], "obligations")
        path.write_text(path.read_text() + '{"t": "close", "id": "th')  # a writer that was cut off
        with self.on("one"), mock.patch.object(rs, "poke"):
            rs.save(self.sides["one"], "obligations", ['{"t": "note", "id": "next"}'])
        self.assertEqual(self.lines("one", "obligations")[1:], ['{"t": "close", "id": "th', '{"t": "note", "id": "next"}'])
        self.assertEqual((self.run_on("one")["obligations"], self.lines("one", "obligations")), (2, ['{"t": "close", "id": "th']), "never sent")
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
        self.assertEqual(set(self.state("two")), {"mine", "theirs"})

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

    def test_a_cut_or_lost_buffer_is_noticed_and_loaded_whole(self):
        for ident in "abc":
            self.opened("one", ident)
        self.run_on("one")
        self.filled("two")
        with self.reading("two"):
            root = self.sides["two"]
            cache = rs.buffer_file(*rs.known(str(root)), "obligations")
            for harm in (lambda: cache.write_text(cache.read_text().splitlines(True)[0]), cache.unlink, lambda: cache.write_text("x\n")):
                harm()
                self.assertLess(len(rs.held(root, "obligations")), 3)
                self.assertIn("not here yet", rs.old(root))
                self.assertEqual((rs.fetch(root), len(rs.held(root, "obligations")), rs.old(root)), ("", 3, ""))

    def test_a_close_of_a_row_in_this_file_survives_a_new_buffer(self):
        old = time.time() - 20 * 86400
        self.write("one", "obligations", json.dumps(dict(t="open", id="p1", ts=old, item="p1", owner="t1", source="handoff", session="s", pr="")))
        self.write("two", "obligations", json.dumps(dict(t="close", id="p1", ts=old + 60, evidence="#1 merged")))
        self.run_on("one")
        self.run_on("two")
        self.filled("one")
        self.assertEqual(self.state("one")["p1"]["state"], "closed")
        # A close that names the PR stays as well.
        self.write("one", "obligations", json.dumps(dict(t="open", id="p2", ts=old, item="p2", owner="t1", source="handoff", session="s", pr=7)))
        self.write("two", "obligations", json.dumps(dict(t="close", id="#7", ts=old + 60, evidence="#7 merged")))
        self.run_on("one")
        self.run_on("two")
        with self.reading("one"):
            with rs._cache_lock(*rs.known(str(self.sides["one"]))) as seen:
                del seen["obligations"]
        self.filled("one")
        self.assertLessEqual({r["state"] for r in self.state("one").values()}, {"closed"}, "a closed row opened again")

    def test_a_refused_line_holds_back_no_other_and_is_told(self):
        self.write("one", "decisions", '{"id": "d"}')
        self.write("one", "obligations", '{"id": "a"}', '{"id": "bad"}', '{"id": "b"}')
        real = rs.db.query

        def query(profile, login, sql, *more):
            if "record_add" in str(sql) and '"bad' in str(sql).replace("\\", ""):
                raise rs.db.Refused("not this one")
            return real(profile, login, sql, *more)
        with self.reading("one"), mock.patch.object(rs.db, "query", query):
            with self.assertRaisesRegex(ValueError, "1 lines of obligations were refused"):
                rs.run(self.sides["one"], "personal")
            self.assertIn("do not reach the config database", rs.old(self.sides["one"]))
        self.assertEqual((self.left("one"), self.lines("one", "obligations")), ({"decisions": 0, "obligations": 1}, ['{"id": "bad"}']))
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
            self.assertEqual(rs.nightly(), f"{first.name} nothing waits here, the same on both sides")
            self.assertEqual(ob.store_state(second)[0].keys(), {"shop"})  # as before: its own file, no network
        with self.reading("one", first, second):
            self.assertEqual(rs.nightly().count("nothing waits here"), 2)
        with self.reading("two", self.sides["two"], both["two"]):
            for root, ident in ((self.sides["two"], "here"), (both["two"], "shop")):
                self.assertEqual(rs.fetch(root), "")
                self.assertEqual({k: r["owner"] for k, r in ob.store_state(root)[0].items()}, {ident: "t1@one"})
    # /G

    def test_one_command_switches_a_folder_on_and_one_takes_it_back(self):
        root = self.sides["two"]
        self.opened("one", "p1", owner="t17")
        self.run_on("one")
        now = time.time()
        # The archive holds an older row whose close stands in the file: the row has to go first.
        old = json.dumps(dict(t="open", id="p0", ts=now, item="p0", owner="t1", source="handoff", session="s", pr=""))
        keep.archive_append(root, "obligations", old + "\n" + '{"note": "password: hunter2"}' + "\n")
        self.write("two", "obligations", json.dumps(dict(t="close", id="p0", ts=now - 3, evidence="#1 merged")))
        self.opened("two", "p2", owner="t1")
        file = self.lines("two", "obligations")
        with self.reading("two", self.tmp / "other"), mock.patch.object(rs, "GATHER_S", 0), contextlib.redirect_stderr(io.StringIO()):
            shared = (rs.db.files() / "shared").read_text()
            with mock.patch.object(rs, "compare", return_value=({"handoff": [0, 1, 0, 0, 0]}, {"p2": "differs"})):
                self.assertEqual(rs.main(["on", str(root)]), 1)
            self.assertEqual(((rs.db.files() / "shared").read_text(), self.lines("two", "obligations")), (shared, file), "a difference leaves everything as it was")
            self.assertEqual(rs.main(["clear", str(root)]), 1, "a folder that is off keeps its files")
            self.assertEqual(rs.main(["on", str(root)]), 0)
            self.assertEqual((self.lines("two", "obligations"), {k: r["state"] for k, r in ob.store_state(root)[0].items()}), ([], {"p0": "closed", "p1": "open", "p2": "open"}))
            # The old file and the archive go when each of their lines was found in the database, and not before.
            olds = lambda: [*(rs.notes(*rs.known(str(root))).parent / "before-the-database").glob("*.jsonl"), *rs.packs(root, "obligations")]  # noqa: E731
            self.assertEqual(len(olds()), 2)
            swap = lambda a, b: self.assertEqual(self.owner(f"update config.record set id = '{b}' where id = '{a}'").returncode, 0)  # noqa: E731
            swap(rs.made(old), rs.made("lost"))
            self.assertEqual((rs.main(["clear", str(root)]), len(olds())), (1, 2), "one line is missing there: nothing goes")
            swap(rs.made("lost"), rs.made(old))
            self.assertEqual((rs.main(["clear", str(root)]), olds()), (0, []))
            self.assertEqual((self.lines("two", "obligations"), rs.whole_lines(rs.aside(root, "obligations"))), ([], ['{"note": "password: hunter2"}']), "what never leaves this machine is put aside")
            self.assertEqual((rs.main(["on", str(root)]), len(ob.store_state(root)[0])), (0, 3), "`on` for a folder that is on changes nothing")
            self.assertEqual(rs.main(["off", str(root)]), 0)
            self.assertEqual(((rs.db.files() / "shared").read_text(), {k: r["state"] for k, r in ob.store_state(root)[0].items()}), (shared, {"p0": "closed", "p2": "open"}))

    def test_clear_loses_no_line_that_stays_on_this_machine(self):
        """27 Dec 2026: 51 lines of one folder stay there: they name the work of another profile, look like a key, or were cut off."""
        root, now = self.sides["two"], time.time()
        row = lambda ident, **more: json.dumps(dict(t="open", id=ident, ts=now, item=ident, owner="t1", source="handoff", session="s", pr="", **more))  # noqa: E731
        packed = [row("k1", note="password: hunter2"), row("n1", note="built in acme-shop"), '{"t": "open", "id": "cut", "it', row("p1")]
        live = [row("k2", note="password: hunter3"), row("n2", note="seen in acme-shop"), '{"t": "open", "id": "torn', row("p2")]
        keep.archive_append(root, "obligations", "".join(x + "\n" for x in packed))
        self.write("two", "obligations", *live, packed[1])  # one of them stands in both
        stays = sorted(packed[:3] + live[:3])
        held = lambda: sorted(rs.whole_lines(rs.path_of(root, "obligations")) + rs.whole_lines(rs.aside(root, "obligations")))  # noqa: E731
        with self.reading("two", self.tmp / "other"), mock.patch.object(rs, "GATHER_S", 0), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(rs.boundaries, "names_other", side_effect=lambda text, profile: "acme-shop" in text):
            self.assertEqual(rs.main(["on", str(root)]), 0)
            before = {k: r["state"] for k, r in ob.store_state(root)[0].items()}
            self.assertEqual(rs.main(["clear", str(root)]), 0)
            self.assertEqual(held(), stays, "each once, in the file or aside")
            self.assertEqual({k: r["state"] for k, r in ob.store_state(root)[0].items()}, before)
            self.assertEqual((rs.packs(root, "obligations"), list((rs.notes(*rs.known(str(root))).parent / "before-the-database").glob("*.jsonl"))), ([], []))
            self.assertEqual((rs.main(["clear", str(root)]), held()), (0, stays), "a second run keeps them too")
            # Broken off after the first file: its end that stays is aside, and the row it closes, in the file left, still stays with it.
            self.write("two", "obligations")
            opened, end = row("h1"), json.dumps(dict(t="close", id="h1", ts=now + 1, evidence="built in acme-shop"))
            rs.put_aside(root, "obligations", [end])
            keep.archive_append(root, "obligations", opened + "\n")
            self.assertEqual((rs.main(["clear", str(root)]), rs.packs(root, "obligations")), (0, []))
            self.assertEqual(held(), sorted([*stays, opened, end]))

    def test_a_folder_switched_on_keeps_the_order_of_its_file_whatever_a_trial_had_sent(self):
        """27 Dec 2026: 4 of 798 open rows differed, as an older trial had sent some lines in another order, and one was stamped before the line above it."""
        root, now = self.sides["two"], time.time()
        row = lambda ident, ts, **more: json.dumps(dict(t="open", id=ident, ts=ts, item=ident, owner="t1", source="handoff", session="s", pr="", **more))  # noqa: E731
        file = [row("h1", now - 50, head="abc"), row("h1", now - 4000, area="checks"), row("h2", now - 900), row("h1", now - 30, next="look"), row("h4", now - 20),
                json.dumps(dict(t="close", id="h4", ts=now - 5000, evidence="#1 merged"))]
        self.opened("one", "p1", owner="t17")
        self.run_on("one")
        self.assertEqual(len(self.seen("one")), 1)
        with self.reading("one"):
            rs.fetch(self.sides["one"])
        self.write("two", "obligations", file[3], file[1])  # the trial
        self.run_on("two")
        rs.path_of(root, "obligations").write_text("".join(x + "\n" for x in file))
        before = json.dumps({k: r for k, r in ob.state_of([json.loads(x) for x in file])[0].items()}, sort_keys=True, default=str)
        with self.reading("two", self.tmp / "other"), mock.patch.object(rs, "GATHER_S", 0), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rs.main(["on", str(root)]), 0)
            self.assertEqual([line for m, line in rs.merged(root, *rs._both(root, "obligations")) if not m and '"h1"' in line], [file[0], file[1], file[3]])
            after = {k: r for k, r in ob.store_state(root)[0].items() if k != "p1"}
            self.assertEqual({k: r.get("head") for k, r in after.items()}, {k: r.get("head") for k, r in json.loads(before).items()})
        self.opened("two", "h3", owner="t1")
        self.run_on("two")
        self.assertEqual(self.owner("select min(n) from config.record where store = 'obligations' and project like '%whatever_a_trial_had_sent'", "-At").stdout.strip(), "-6")
        with self.reading("one"):
            self.assertEqual(rs.fetch(self.sides["one"]), "")
            self.assertEqual({k: r["state"] for k, r in ob.store_state(self.sides["one"])[0].items()}, {**dict.fromkeys(("p1", "h1", "h2", "h3"), "open"), "h4": "closed"}, "a machine that had read before sees the lines that moved in front")

    def test_only_the_hook_lays_out_a_record(self):
        with self.assertRaises(rs.db.Refused):
            rs.db.query("personal", rs.db.login_for("personal", "orchestrator"), "select to_json(config.record_lay('me/x', 'obligations', 'one', '[]'::jsonb));")

    def test_compare_counts_the_archive_here_and_a_row_that_moves_meanwhile(self):
        """27 Dec 2026: `on` took itself back twice. Archived lines of this machine named the pull requests of two rows of another machine, and a
        row that is written again and again was compared at two different moments."""
        root, now = self.sides["two"], time.time()
        line = lambda **row: json.dumps(row)  # noqa: E731
        self.write("one", "obligations",
                   *(line(t="open", id=i, ts=now - 900, item=i, owner="t17", source="handoff", session="s", pr=pr) for i, pr in (("p1", "11"), ("p2", "12"))),
                   line(t="block", id="p1", ts=now - 800, owner="t17", reason="waits for a look"), line(t="block", id="p2", ts=now - 700, reason="again"))
        self.run_on("one")
        keep.archive_append(root, "obligations", line(t="block", id="#11", ts=now - 750, owner="t1", reason="handed over") + "\n"
                            + line(t="close", id="#12", ts=now - 800, evidence="#12 merged") + "\n")
        self.opened("two", "same", owner="t1")
        real, moves = rs.fetch, []

        def fetch(*a, **k):  # the row is written again each time the comparison has read the database
            if rs.trying(root).exists() and len(moves) < 20:
                moves.append(1)
                self.write("two", "obligations", line(t="open", id="same", ts=time.time(), item=f"look {len(moves)}", owner="t1", source="handoff", session="s", pr=""))
            return real(*a, **k)
        with self.reading("two", self.tmp / "other"), mock.patch.object(rs, "GATHER_S", 0), mock.patch.object(rs, "fetch", fetch), \
                contextlib.redirect_stdout(io.StringIO()) as said, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rs.main(["on", str(root)]), 0, said.getvalue())
            rows = ob.store_state(root)[0]
        self.assertGreater(len(moves), 1)
        self.assertEqual((rows["p1"]["owner"], rows["p2"]["state"], rows["same"]["item"]), ("t1", "blocked", f"look {len(moves)}"))

    def test_a_line_of_this_machine_that_only_the_database_has_stops_the_switch(self):
        root, now = self.sides["two"], time.time()
        self.opened("two", "k", owner="t1")
        file = self.lines("two", "obligations")
        self.write("two", "obligations", json.dumps(dict(t="close", id="k", ts=now + 1, evidence="#1 merged")))
        self.run_on("two")
        rs.path_of(root, "obligations").write_text("".join(x + "\n" for x in file))
        with self.reading("two", self.tmp / "other"), mock.patch.object(rs, "GATHER_S", 0), \
                contextlib.redirect_stdout(io.StringIO()) as said, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rs.main(["on", str(root)]), 1, said.getvalue())
            self.assertTrue(said.getvalue().startswith("not the same: k\n"), said.getvalue())
            self.assertEqual((self.lines("two", "obligations"), ob.store_state(root)[0]["k"]["state"]), (file, "open"))

    def test_a_row_that_stays_here_takes_no_place_of_one_in_the_database(self):
        root = self.sides["two"]
        self.opened("two", "sent", owner="t1", pr="29")
        self.run_on("two")
        self.opened("two", "held", owner="t1", pr="29", next="password: hunter2")
        self.run_on("two")
        self.filled("two")
        out = io.StringIO()
        with self.reading("two"), mock.patch.object(rs, "GATHER_S", 0), contextlib.redirect_stdout(out):
            code = rs.main(["compare", str(root)])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(self.state("two")["sent"]["state"], "open")
        self.opened("two", "newer", owner="t1", pr="29")
        self.assertEqual({k: r["state"] for k, r in self.state("two").items()}, {"sent": "superseded", "held": "superseded", "newer": "open"},
                         "a report that goes out replaces both")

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
        self.assertEqual((code, "handoff: 2 the same, 0 differ, 0 only here, 0 only in the database, 1 not the same because a line of theirs stays here" in text), (0, True), text)
        self.assertIn("held back: 1 open rows look different on other machines", text)
        self.assertTrue("  p1: same" in text and "  p3: kept here" in text and "hunter2" not in text, text)
        self.opened("two", "p4", owner="t1")
        self.assertIn("2 the same, 0 differ, 1 only here, 0 only in the database", said()[1])
        self.run_on("two")
        self.write("two", "obligations", json.dumps(dict(t="update", id="p2", ts=time.time(), changes=dict(next="x"))))
        text = said()[1]
        self.assertIn("2 the same, 1 differ, 0 only here, 0 only in the database", text)
        self.assertTrue(text.startswith("not the same: p2\n"), text)
        self.assertTrue(text.index("  p2: differs") < text.index("  p1: same"), "what differs stands first")
        self.assertEqual(said()[0], 1)

    def test_a_check_names_the_lines_that_stay_and_fails_when_they_are_many(self):
        self.write("one", "obligations", '{"id": "a"}', '{"note": "password: hunter2"}')
        self.run_on("one")
        def said():
            out = io.StringIO()
            with self.reading("one"), contextlib.redirect_stdout(out):
                return rs.main(["check", str(self.sides["one"])]), out.getvalue()
        code, text = said()
        self.assertEqual((code, "kept here, they look like a password or key: 1 obligations" in text), (0, True), text)
        self.write("one", "obligations", *(f'{{"id": {i}, "note": "password: x{i}"}}' for i in range(30)))
        self.assertEqual(said()[0], 1)

    def test_lines_an_older_rule_held_back_go_out_once_the_rule_changes(self):
        self.write("one", "obligations", '{"id": "a"}', '{"id": "b"}')
        with mock.patch.object(rs, "private", side_effect=lambda line, profile=None: '"a"' in line):
            self.assertEqual(self.run_on("one")["obligations"], 1)
        self.assertEqual((self.run_on("one")["obligations"], self.left("one")["obligations"]), (1, 0))

    def test_a_new_host_name_keeps_the_machine_and_a_second_folder_is_refused(self):
        self.opened("one", "a")
        with self.reading("one", *self.sides.values()):
            os.environ.pop("CONFIG_DB_MACHINE", None)
            root = self.sides["one"]
            rs.run(root, "personal")
            with mock.patch.object(rs.os, "uname", return_value=mock.Mock(nodename="another-name.local")):
                self.assertEqual([m for m, _ in rs.load(root, "obligations")], [""])
            with self.assertRaisesRegex(ValueError, "second one"):
                rs.run(self.sides["two"], "personal")
            moved = root.with_name(root.name + "-moved")
            root.rename(moved)
            (rs.db.files() / "shared").write_text(f"{moved}\n")
            self.assertEqual((rs.run(moved, "personal")["obligations"], len(rs.lines(moved, "obligations"))), (0, 1))

    def test_the_night_checks_each_shared_folder_and_names_a_difference(self):
        self.assertEqual(rs.nightly(), "no folder is shared")
        (rs.db.files() / "shared").write_text(f"{self.sides['one']}\n")
        self.write("one", "obligations", '{"id": "a"}')
        with self.reading("one"):
            self.assertTrue(rs.nightly().endswith("nothing waits here, the same on both sides"))
            with mock.patch.object(rs, "run", return_value={}):
                self.write("one", "obligations", '{"id": "b"}')
                self.assertIn("NOT SENT: ", rs.nightly())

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
        with self.reading("one"), mock.patch.object(rs, "GATHER_S", .4), \
                concurrent.futures.ThreadPoolExecutor(8) as pool, mock.patch.object(rs, "run", wraps=rs.run) as ran:
            self.write("one", "obligations", *(json.dumps(dict(id=i)) for i in range(8)))
            self.assertEqual(set(pool.map(lambda _: rs.main(["run", str(self.sides["one"]), "--poked"]), range(8))), {0})
        self.assertEqual(ran.call_count, 1)
        self.assertEqual(self.left("one")["obligations"], 0)

    def test_an_away_database_loses_nothing_and_says_so(self):
        self.write("one", "obligations", '{"id": "a"}')
        out = io.StringIO()
        with self.reading("one"), mock.patch.object(rs.db, "query", side_effect=rs.db.Away("no line")), contextlib.redirect_stderr(out):
            self.assertEqual(rs.main(["run", str(self.sides["one"])]), rs.db.AWAY)
        self.assertIn("no line", out.getvalue())
        self.assertEqual(self.run_on("one")["obligations"], 1)

    # ---------------------------------------------------------------- the receipts of a merge (bin/merge_record.py)
    def result(self, machine, *rows, at="01:00:00", head=HEAD, **more):
        """A run of the landing gate on that machine: a FAIL with these rows, or a PASS."""
        with self.reading(machine), contextlib.redirect_stderr(io.StringIO()) as said:
            mr.add({"at": f"2026-12-25T{at}Z", "repo": self.repo(), "pr": 7, "head": head, "source": "gate", "result": "FAIL" if rows else "PASS",
                    "missing": len(rows), "rows": list(rows), "seen": [], "no_agent": [], **more})
        return said.getvalue()

    def moved(self, *machines):
        for machine in machines or ("one", "two"):
            with self.reading(machine), contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(rs.main(["on", str(self.sides[machine])]), 0)
        return said.getvalue()

    def away(self):
        return mock.patch.object(rs.db, "query", side_effect=rs.db.Away("no line"))

    def file(self, machine):
        path = self.state_of(machine) / "landing-gates.jsonl"
        return path.read_text() if path.exists() else ""

    def receipts(self):
        """[(machine, row)] as the database holds them."""
        rows = rs.after("personal", rs.db.login_for("personal", "hook"), self.repo().lower(), "receipts", rs.FIRST)
        return [(r["machine"], json.loads(r["line"])) for r in rows if '"event"' not in r["line"]]

    def test_state_11_a_machine_on_older_code_finds_every_result_in_the_file(self):
        self.moved("one")
        self.result("one", "Money: missing")
        self.assertEqual(mr.judge(mr.parsed(self.file("one")), self.repo(), "7", HEAD), (False, ["Money: missing"]))

    def test_state_12_an_address_and_a_folder_of_two_profiles_hide_nothing(self):
        self.result("two")
        self.moved("one")
        self.result("one", "Money: missing", at="02:00:00")
        before = len(self.receipts())
        with mock.patch.object(mr, "database", return_value=("acme", self.repo().lower(), "hook")):
            self.assertIn("its folder belongs to personal and its address to acme", self.result("one", at="03:00:00"))
        self.assertEqual(len(self.receipts()), before, "one place picks the profile, and where the two differ nothing goes out")

    def test_a_cut_off_line_without_a_repository_goes_nowhere(self):
        (self.state_of("one") / "landing-gates.jsonl").write_text('{"at": "2026-12-25T01:00:00Z", "head": "' + HEAD2 + '", "re\n')
        self.moved("one")
        self.assertEqual(self.receipts(), [])

    def test_a_check_that_ends_while_the_folder_is_switched_off_is_not_lost(self):
        self.moved("one")
        turn, late = rs._turn, []

        def turned(*args, **more):
            late.append(f"Money: {len(late)}")
            with mock.patch.object(mr, "moved", create=True, return_value=True):  # the first form asked this before the folder went off, and wrote after
                self.result("one", late[-1])
            return turn(*args, **more)
        with self.reading("one"), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), self.away(), mock.patch.object(rs, "_turn", side_effect=turned):
            rs.main(["off", str(self.sides["one"])])
        self.assertEqual([row for row in late if row not in self.file("one")], [])
        self.assertTrue(late)

    def shown(self, machine):
        """(exit code, words) of `merge_record.py show` there."""
        with self.reading(machine), contextlib.redirect_stdout(io.StringIO()) as said:
            return mr.main(["show", "--repo", self.repo(), "--pr", "7", "--head", HEAD]), said.getvalue()

    def test_a_fail_of_another_machine_shows_without_its_answer(self):
        self.moved()
        self.result("two")
        self.result("one", "Money: missing", at="02:00:00")
        code, said = self.shown("two")
        self.assertEqual(code, 1)
        self.assertIn("Money: missing", said)

    def test_a_folder_is_on_also_when_the_database_takes_no_receipts_yet(self):
        real = rs.db.query
        for how in ("switched on", "on already"):
            self.result("one", at="02:00:00")
            with self.reading("one"), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as said, \
                    mock.patch.object(rs.db, "query", side_effect=lambda profile, login, sql, *more: {"takes": False, "there": []} if "'takes'" in sql else real(profile, login, sql, *more)):
                rs.share(self.sides["one"], how == "on already")
                self.assertEqual(rs.main(["on", str(self.sides["one"])]), 0)
                self.assertTrue(rs.is_shared(self.sides["one"]))
            self.assertIn("does not take them yet: config_db_setup.py update", said.getvalue())

    def test_a_waiver_counts_only_on_the_machine_that_wrote_it(self):
        self.moved()
        self.result("one", "Screenshots: missing")
        with self.reading("one"):
            mr.add({"at": "2026-12-25T01:30:00Z", "repo": self.repo(), "pr": 7, "head": HEAD, "source": "waiver", "result": "WAIVED", "rows": ["Screenshots: missing"],
                    "waiver": {"by": "orchestrator", "terminal": "t1", "order": "", "root": "", "why": "no surface changed here"}})
        self.assertEqual(self.shown("one")[0], 0)
        self.assertEqual({r["result"] for _, r in self.receipts()}, {"FAIL", "WAIVED"})
        self.result("two", at="00:30:00", head=HEAD)
        self.assertIn("Screenshots: missing", self.shown("two")[1])

    def test_older_lines_sent_twice_stand_there_once_and_stay_in_the_file(self):
        token = "ghp_" + "Ab1" * 12
        row = lambda n, **more: json.dumps({"at": f"2026-12-2{n}T01:00:00Z", "head": HEAD, "repo": self.repo(), "pr": 7, "source": "gate", "result": "PASS", "rows": [], "seen": [], "no_agent": [], **more})  # noqa: E731
        lines = [row(1), row(2, repo="me/else"), row(3, result="FAIL", rows=[f"token: {token}"], head=HEAD3), row(4, repo=None), row(5, head=HEAD2)[:-6],
                 row(6, result="WAIVED", source="waiver", rows=["Money: missing"]), row(7, result="FAIL", rows=["Money: missing"])]
        (self.state_of("one") / "landing-gates.jsonl").write_text("\n".join(lines) + "\n")
        with self.reading("one"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mr.main(["send", "--dry-run", str(self.sides["one"])]), 1)
        self.assertEqual(self.receipts(), [], "a dry run only counts")
        self.assertIn("3 lines for the database, 0 were there before, 3 are there now; 2 stay in the file alone: cut off, or they look like a key or name other work; "
                      "1 name no repository", self.moved("one"))
        there = self.receipts()
        self.assertIn("3 lines for the database, 3 were there before, 3 are there now", self.moved("one"))
        with self.on("one"):
            self.assertLess([size for size, _, who in rs.db.reads("personal", 0) if who == "merge_record.send:receipts"][-1], 60, "with nothing missing no id comes back")
        self.assertEqual((self.receipts(), [r["at"][:10] for _, r in there]), (there, ["2026-12-21", "2026-12-26", "2026-12-27"]))
        self.assertEqual(self.file("one").splitlines(), lines, "nothing leaves the file")
        for head, said in ((HEAD, "Money: missing"), (HEAD2, mr.UNREADABLE), (HEAD3, "token: ")):
            self.assertIn(said, " ".join(mr.judge(mr.parsed(self.file("one")), self.repo(), "7", head)[1]), "what stays in the file is read there all the same")

    def test_a_result_that_missed_the_database_goes_there_in_the_night(self):
        self.write("one", "obligations")
        self.moved("one")
        with self.away():
            self.result("one", "Money: missing")
        with self.reading("one"):
            with mock.patch.object(rs, "_send", return_value=(0, set(), "refused")):
                self.assertIn("receipts: not all there: refused", rs.nightly())
            self.assertEqual(rs.nightly(), f"{self.sides['one'].name} nothing waits here, the same on both sides")
        self.assertEqual([r["rows"] for _, r in self.receipts()], [["Money: missing"]])

    def test_a_database_that_does_not_take_them_yet_is_said_at_once(self):
        with self.reading("one"), mock.patch.object(rs.db, "query", return_value={"takes": False, "there": []}) as asked, contextlib.redirect_stderr(io.StringIO()) as said:
            mr.add({"repo": self.repo(), "pr": 7, "head": HEAD, "source": "gate", "result": "PASS", "rows": []})
        self.assertEqual(asked.call_count, 1)
        self.assertIn("does not take them yet: config_db_setup.py update", said.getvalue())

    def test_only_the_hook_adds_a_receipt(self):
        with self.assertRaises(rs.db.Refused):
            rs.db.query("personal", rs.db.login_for("personal", "worker"), "select to_json(config.record_add('me/x', 'receipts', 'm', '[]'));")


for inherited in [n for n in dir(base.Real) if n.startswith("test_")]:
    setattr(Sync, inherited, None)  # only the empty server is shared; those tests run in their own file


def side_by_side(parts):
    """Each case brings its own database and folders, so on a GitHub runner, a whole machine for this one run, the cases run
    in `parts` processes, each with a database place of its own. The cases that ran must add up to the cases there are."""
    def names(suite):
        for item in suite:
            yield from names(item) if isinstance(item, unittest.TestSuite) else [item.id().removeprefix(__name__ + ".")]
    every = list(names(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])))
    with tempfile.TemporaryDirectory() as places, concurrent.futures.ThreadPoolExecutor(parts) as pool:
        done = list(pool.map(lambda n: subprocess.run([sys.executable, __file__, *every[n::parts]], capture_output=True, text=True,
                                                      env={**os.environ, "CONFIG_SCHEMA_PLACES": f"{places}/{n}"}), range(parts)))
    for part in sorted(done, key=lambda d: d.returncode != 0):  # a failure last: the criterion prints the end
        sys.stderr.write(part.stderr)
    ran = sum(int(n) for part in done for n in re.findall(r"^Ran (\d+) tests? in ", part.stderr, re.M))
    print(f"{ran} of {len(every)} cases ran in {parts} parts", file=sys.stderr)
    return int(ran != len(every) or any(part.returncode for part in done))


if __name__ == "__main__":
    # On our own machines the places for test databases are shared by all sessions (bin/config_schema.py place), so one by one.
    if len(sys.argv) == 1 and os.environ.get("GITHUB_ACTIONS"):
        sys.exit(side_by_side(os.cpu_count() or 1))
    unittest.main()
