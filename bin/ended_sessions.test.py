#!/usr/bin/env python3
"""bin/ended_sessions.py on real processes and real git clones in a throwaway temp root. Every case names what a wrong
sweep would cost: a live session's server, unpushed work, another owner's folder, or a machine that stays full."""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import ended_sessions as e  # noqa: E402

spec = importlib.util.spec_from_file_location("_session_reaper", BIN / "session-reaper.py")
reaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reaper)


# 25 Dec 2026: a wake pass in a test found a real terminal, sent its Orchestrator a message and changed its label. No call of a
# test reaches the real `hc`; one that needs an answer gives it itself.
REAL_HC = []
reaper.hc = lambda *args, **_: REAL_HC.append(args) or (-1, None)


def tearDownModule():
    if REAL_HC:
        raise AssertionError("a test asked the real hc: %s" % REAL_HC[:5])

ENDED, LIVE = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
HOUR = 3600


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)


class Sweep(unittest.TestCase):
    def setUp(self):
        self.base = Path(os.path.realpath(tempfile.mkdtemp(prefix="ended-sessions-test-")))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.tmp, self.scratch, self.home = self.base / "tmp", self.base / "tmp" / "claude-1", self.base / "home"
        self.projects, self.sessions = self.home / "projects", self.home / "sessions"
        for d in (self.scratch / "s", self.projects / "p", self.sessions):
            d.mkdir(parents=True)
        for sid in (ENDED, LIVE):
            (self.projects / "p" / f"{sid}.jsonl").write_text(json.dumps({"cwd": str(self.base)}) + "\n")
        (self.sessions / "1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": LIVE}))
        (self.home / "id.json").write_text(json.dumps({"workOrgMatch": "our-org"}))
        self.repo = self.home / "repo"
        (self.repo / ".context").mkdir(parents=True)
        env = {"AGENT_TEMP_ROOTS": str(self.tmp), "AGENT_SCRATCH_ROOTS": str(self.scratch),
               "AGENT_IDENTITY_FILE": str(self.home / "id.json"), "AGENT_SESSION_REAPER_REPOS": str(self.repo),
               "AGENT_RESUME_NOTES": str(self.home / "parked"), "LOCAL_CAPACITY_ROOT": str(self.home / "capacity")}
        for p in (patch.dict(os.environ, env), patch.object(e, "PROJECTS", self.projects),
                  patch.object(e, "SESSIONS", self.sessions), patch.object(e, "CODEX", self.home / "codex"),
                  patch.object(e, "KEEP", self.home / "kept"), patch.object(e, "HOLD", self.home / "hold"), patch.object(e, "DELETES", True),
                  patch.object(e, "in_memory", return_value=False), patch.object(e, "NOTES", self.home / "notes"),
                  patch.object(e, "MENTIONS", self.home / "mentions.json"), patch.object(e, "home_names", return_value=set()),
                  patch.object(e, "held", return_value=""),
                  patch.object(e, "paused_sessions", return_value=set()), patch.object(e, "phone_ports", return_value=set()),
                  patch.object(e, "over_line", return_value={})):
            p.start()
            self.addCleanup(p.stop)

    def clone(self, name, owner="our-org", pushed=True, where=None):
        """A clone whose origin reads github.com/<owner>/app, served by a local bare repo."""
        bare = self.base / "remotes" / owner / "app"
        if not bare.exists():
            bare.mkdir(parents=True)
            git(bare, "init", "-q", "--bare", "-b", "main")
        path = (where or self.tmp) / name
        path.mkdir(parents=True)
        git(path, "init", "-q", "-b", "main")
        git(path, "config", f"url.{bare}.insteadOf", f"https://github.com/{owner}/app")
        git(path, "remote", "add", "origin", f"https://github.com/{owner}/app")
        (path / "a.txt").write_text(name)
        git(path, "add", ".")
        git(path, "commit", "-qm", name)
        if pushed:
            git(path, "push", "-q", "-f", "origin", f"main:{name}")
        return path

    def orphan(self, cwd, code="import http.server as h; h.test(h.SimpleHTTPRequestHandler, port=0, bind='127.0.0.1')"):
        """A program its starter left behind: its own process group, adopted by init."""
        out = subprocess.run([sys.executable, "-c", "import subprocess,sys;print(subprocess.Popen([sys.executable,'-c',"
                              "sys.argv[1]],start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).pid)",
                              code], cwd=str(cwd), capture_output=True, text=True, check=True)
        pid = int(out.stdout)
        self.addCleanup(self.end, pid)
        for _ in range(100):
            if pid in (e.listening() or {}) or "sleep" in code:
                break
            time.sleep(0.05)
        return pid

    @staticmethod
    def end(pid):
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass

    @staticmethod
    def alive(pid):
        return subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()[:1] not in ("", "Z")

    def sweep(self, hours, dry=False):
        """The sweep as it would run HOURS from now, programs that much older too."""
        real = e.etimes
        with patch.object(e, "etimes", lambda: {p: s + hours * HOUR for p, s in real().items()}):
            return e.sweep(reaper, dry, time.time() + hours * HOUR)

    def test_the_old_preview_in_a_temp_clone_is_closed_and_its_folder_goes(self):
        # 17 Dec 2026: a preview served from a temp clone ran 5 days with 1.4 GB behind it; no worktree listed it.
        folder = self.clone("poi-safari")
        pid = self.orphan(folder)
        import supervisor
        self.assertEqual(reaper.orphan_server_groups("/", supervisor.ps_table(), reaper.pid_cwds(), [], set(), set(),
                                                     lambda w: 0, time.time())[0], [], "the worktree rule never saw it")
        kept = self.sweep(47)
        self.assertTrue(self.alive(pid), "a preview he may still look at stays 48 h")
        self.assertIn("preview", str(kept["programs"]["kept"]))
        out = self.sweep(49)
        self.assertFalse(self.alive(pid), out)
        self.assertFalse(folder.exists(), out)

    def test_a_program_that_serves_nothing_goes_sooner(self):
        pid = self.orphan(self.clone("watcher"), "import time; time.sleep(600)")
        self.sweep(11)
        self.assertTrue(self.alive(pid))
        self.sweep(13)
        self.assertFalse(self.alive(pid))

    def test_a_live_sessions_server_a_phone_preview_and_an_unknown_program_are_never_stopped(self):
        named = self.clone("live-preview")
        with (self.projects / "p" / f"{LIVE}.jsonl").open("a") as fh:
            fh.write(json.dumps({"cmd": f"cd {named}"}) + "\n")
        phone, unknown = self.clone("for-phone"), self.tmp / "someone-elses"
        unknown.mkdir()
        pids = [self.orphan(d) for d in (named, phone, unknown)]
        port = next(iter(e.listening()[pids[1]]))
        with patch.object(e, "phone_ports", return_value={port}):
            out = self.sweep(400)
        self.assertTrue(all(map(self.alive, pids)), out)
        self.assertTrue(named.exists() and phone.exists() and unknown.exists())
        self.assertIn("someone-elses", str(out["programs"]["unknown_owner"]), "an unknown owner is reported")
        self.assertIn("phone preview", str(out["programs"]["kept"]))

    def test_an_unknown_program_named_by_an_ended_session_of_our_repo_is_stopped_and_its_files_stay(self):
        folder, home = self.tmp / "plain-copy", self.clone("checkout", where=self.home)
        folder.mkdir()
        (folder / "notes.txt").write_text("not in git")
        (self.projects / "p" / f"{ENDED}.jsonl").write_text(json.dumps({"cwd": str(home), "cmd": f"cd {folder}"},
                                                                            separators=(",", ":")) + "\n")
        pid = self.orphan(folder)
        out = self.sweep(49)
        self.assertFalse(self.alive(pid), out)
        self.assertTrue((folder / "notes.txt").exists(), "files nobody can prove saved stay")

    def test_unpushed_and_uncommitted_work_moves_to_the_disk_and_is_listed(self):
        ahead, dirty, ours = self.clone("ahead", pushed=False), self.clone("dirty"), self.clone("clean")
        (dirty / "new.txt").write_text("unsaved")
        noted = self.clone("noted")
        (noted / ".git" / "info" / "exclude").write_text(".context\n")
        (noted / ".context").mkdir()
        (noted / ".context" / "plan.md").write_text("the only copy")
        out = self.sweep(49)
        self.assertEqual({Path(p).name: w.split(": ")[1] for p, w in out["moved"].items()},
                         {"ahead": "unpushed commits", "dirty": "uncommitted changes", "noted": "notes in .context"})
        self.assertFalse(ours.exists())
        copies = {p.name.split("-", 2)[2]: p for p in e.KEEP.iterdir()}
        self.assertEqual((copies["dirty"] / "new.txt").read_text(), "unsaved")
        self.assertEqual((copies["noted"] / ".context" / "plan.md").read_text(), "the only copy")
        self.assertEqual(e.unsaved(copies["ahead"]), "unpushed commits")

    def test_a_readable_copy_with_different_unsaved_bytes_never_releases_the_original(self):
        folder = self.clone("copy-proof")
        (folder / "new.txt").write_text("original unsaved bytes")
        copy = e.shutil.copytree
        def corrupt(*args, **kw):
            result = copy(*args, **kw)
            (Path(args[1]) / "new.txt").write_text("different unsaved data")
            return result
        with patch.object(e.shutil, "copytree", side_effect=corrupt):
            what, why = e.drop(folder, False)
        self.assertEqual(what, "kept", why)
        self.assertEqual((folder / "new.txt").read_text(), "original unsaved bytes")


    def test_saved_copy_proof_covers_symlinks_and_unreadable_data(self):
        folder = self.clone("copy-proof-links")
        (folder / "new.txt").write_text("unsaved")
        (folder / "link").symlink_to("new.txt")
        dest = self.home / "copy"
        e.shutil.copytree(folder, dest, symlinks=True)
        self.assertTrue(e.saved_copy_matches(folder, dest))
        (dest / "link").unlink()
        (dest / "link").symlink_to("a.txt")
        self.assertFalse(e.saved_copy_matches(folder, dest))
        with patch.object(e, "saved_files", side_effect=OSError("unreadable")):
            self.assertFalse(e.saved_copy_matches(folder, dest))


    def test_a_held_batch_finishes_only_after_its_saved_copy_is_readable(self):
        batch = e.HOLD / "20260101000000"
        batch.mkdir(parents=True)
        dirty = self.clone("held-dirty", where=batch)
        (dirty / "new.txt").write_text("held unsaved work")
        now = time.time() + 49 * HOUR
        with patch.object(e, "saved_copy_matches", return_value=False):
            what, why = e.finish_held(batch, [], now)
        self.assertEqual(what, "kept", why)
        self.assertTrue((dirty / "new.txt").exists())
        # Remove only the known failed copy created by this test, so the second proof has a fresh destination.
        copies = list(e.KEEP.iterdir())
        self.assertEqual(len(copies), 1)
        e.shutil.rmtree(copies[0])
        what, why = e.finish_held(batch, [], now)
        self.assertEqual(what, "moved", why)
        self.assertFalse(batch.exists())
        saved = next(e.KEEP.iterdir())
        self.assertEqual((saved / "new.txt").read_text(), "held unsaved work")
        self.assertEqual(e.git(saved, "rev-parse", "HEAD")[0], 0)


    def test_holding_cleanup_keeps_open_recent_or_foreign_folders(self):
        batch = e.HOLD / "20260101000000"
        batch.mkdir(parents=True)
        (batch / "note.txt").write_text("retained")
        now = time.time() + 49 * HOUR
        with patch.object(e, "in_use", return_value=True):
            self.assertEqual(e.finish_held(batch, [], now)[0], "kept")
        self.assertEqual(e.finish_held(batch, [], time.time())[0], "kept")
        self.assertEqual(e.finish_held(self.tmp, [], now)[0], "kept")
        self.assertTrue((batch / "note.txt").exists())
        with patch.object(e, "DELETES", False):
            self.assertEqual(e.finish_held(batch, [], now)[0], "kept")
        self.assertTrue((batch / "note.txt").exists(), "the helper bypassed quarantine review")


    def test_retained_owner_report_names_only_proven_sessions(self):
        known = str(self.scratch / "s" / e.scratch_number(ENDED))
        other = str(self.tmp / "unowned")
        rows = e.retained_owners({known: "named", other: "unsafe"}, {known: ENDED})
        self.assertEqual(rows[known]["session"], ENDED)
        self.assertEqual(rows[other]["session"], "unknown")
        self.assertEqual(rows[other]["responsible"], "Config Orchestrator")
        self.assertIn("identify the owner", rows[other]["next"])


    def test_a_clone_whose_copy_fails_stays_where_it_is(self):
        ahead = self.clone("ahead", pushed=False)
        with patch.object(e.shutil, "copytree", side_effect=OSError("disk full")):
            out = e.sweep(reaper, False, time.time() + 49 * HOUR)
        self.assertTrue((ahead / "a.txt").exists(), out)

    def test_a_folder_written_to_during_the_sweep_stays(self):
        folder = self.clone("clean")
        real = e.open_paths
        def late():
            os.utime(folder / "a.txt", (time.time() + 48 * HOUR,) * 2)
            return real()
        with patch.object(e, "open_paths", side_effect=late):
            out = self.sweep(49)
        self.assertTrue(folder.exists(), out)

    def test_another_owners_repo_is_left_alone_alone_or_inside_our_scratch(self):
        theirs = self.clone("theirs", owner="someone")
        scratch = self.scratch / "s" / e.scratch_number(ENDED)
        inner, beside = self.clone("lib", owner="someone", where=scratch), self.scratch / "p" / ENDED
        beside.mkdir(parents=True)
        out = self.sweep(400)
        self.assertTrue(theirs.exists() and inner.exists() and beside.exists(), out)
        self.assertIn("another owner's repo", str(out["kept"]))

    def test_a_folder_something_still_names_stays(self):
        by_number, by_path = self.scratch / "s" / e.scratch_number(ENDED), self.scratch / "p" / ENDED
        temp = self.clone("evidence-1")
        for d in (by_number, by_path):
            d.mkdir(parents=True)
            (d / "script.py").write_text("x")
        notes = [self.repo / ".context" / "x-plan.md", self.home / "notes" / "briefs" / "b.md",
                 self.home / "notes" / "worker-reports" / "deep" / "r.md", self.repo / ".context" / "evidence" / "x" / "n.txt",
                 self.home / "parked" / "t1.md", self.home / "notes" / "resume-notes" / "t2.md", self.projects / "p" / f"{LIVE}.jsonl"]
        paused = self.projects / "p" / "33333333-3333-4333-8333-333333333333.jsonl"
        for note in [*notes, paused]:
            note.parent.mkdir(parents=True, exist_ok=True)
            before = note.read_text() if note.exists() else ""
            note.write_text(before + f"see folder {by_number.name}, {by_path}/a.png and {temp}.\n")
            with patch.object(e, "paused_sessions", return_value={paused.stem}):
                out = self.sweep(400)
            self.assertEqual((by_number.exists(), by_path.exists(), temp.exists()), (True,) * 3, f"{note}: {out}")
            self.assertLessEqual(set(out["kept"].values()), {e.NAMED, "another folder of this session stays"})
            note.write_text(before)
        with patch.object(e, "home_names", return_value=e.mentions([]) | {by_number.name}):
            self.sweep(400)
        self.assertEqual((by_number.exists(), by_path.exists(), temp.exists()), (True, True, False),
                         "the home machine's notes count on a server too, and an unnamed folder goes")
        with patch.object(e, "home_names", side_effect=OSError):
            self.assertIn("skipped", self.sweep(400))
        self.assertTrue(by_number.exists(), "with an unreadable list nothing goes")

    def test_pictures_and_notes_wait_twelve_hours_on_a_full_machine_too(self):
        other = "44444444-4444-4444-8444-444444444444"
        (self.projects / "p" / f"{other}.jsonl").write_text("{}\n")
        plain, shots, pushed = self.scratch / "p" / other, self.scratch / "s" / e.scratch_number(ENDED), self.clone("pushed")
        ignored = self.clone("ignored")
        (ignored / ".git" / "info" / "exclude").write_text("*.mp4\n")
        (ignored / "walk.mp4").write_text("v")
        (pushed / "readme.md").write_text("in git")
        git(pushed, "add", ".")
        git(pushed, "commit", "-qm", "readme")
        git(pushed, "push", "-q", "-f", "origin", "main:pushed")
        for d, name in ((plain, "build.o"), (shots, "home.PNG")):
            d.mkdir(parents=True)
            (d / name).write_text("x")
        with patch.object(e, "over_line", return_value={"swap": 0.91}):
            self.sweep(3)
            self.assertEqual([d.exists() for d in (plain, pushed, shots, ignored)], [True] * 4, "deleting disk files frees no memory")
            with patch.object(e, "in_memory", return_value=True):
                self.sweep(3)
            self.assertEqual([d.exists() for d in (plain, pushed, shots, ignored)], [False, False, True, True])
            self.sweep(13)
        self.assertEqual([d.exists() for d in (shots, ignored)], [False, False])

    def test_the_first_real_pass_moves_and_a_later_one_deletes_and_empties_the_holding_folder(self):
        first, tool, bare = self.clone("one"), self.tmp / "tmpaaaaaaaa", self.tmp / "tmpbbbbbbbb"
        for d in (tool, bare):
            d.mkdir()
        (tool / "f.json").write_text("data")
        self.assertEqual(self.sweep(49, dry=True)["held_in"], "")
        self.assertFalse(e.HOLD.exists(), "a dry run holds nothing and is not the first pass")
        out = self.sweep(49)
        batch = Path(out["held_in"])
        self.assertEqual((first.exists(), tool.exists(), bare.exists()), (False, False, False))
        self.assertEqual(((batch / str(first).strip("/") / "a.txt").read_text(), (batch / str(tool).strip("/") / "f.json").read_text()),
                         ("one", "data"), "everything with a file in it can still be taken back")
        self.assertEqual((out["removed"], out["tool_temp"]["with_files"]), ([str(first)], [str(tool)]), "the log names each one")
        second = self.clone("two")
        out = self.sweep(49 + 24 * 6)
        self.assertEqual((second.exists(), out["held_in"], batch.exists()), (False, "", True))
        self.sweep(49 + 24 * 8)
        self.assertFalse(batch.exists(), "seven days later the holding folder is emptied")

    def test_unsaved_git_work_goes_to_the_kept_folder_and_is_never_emptied_with_the_holding_one(self):
        scratch = self.scratch / "s" / e.scratch_number(ENDED)
        scratch.mkdir(parents=True)
        (scratch / "log.txt").write_text("plain")
        ahead, dirty = self.clone("ahead", pushed=False, where=scratch), self.clone("dirty", where=scratch)
        (dirty / "new.txt").write_text("unsaved")
        out = self.sweep(49)
        batch, kept = Path(out["held_in"]), {d.name.split("-", 2)[2]: d for d in e.KEEP.iterdir()}
        self.assertEqual(set(kept), {"ahead", "dirty"})
        self.assertEqual((kept["dirty"] / "new.txt").read_text(), "unsaved")
        self.assertEqual(e.checkouts(batch), [], "no unsaved checkout is in the folder that is emptied after 7 days")
        self.assertEqual((batch / str(scratch).strip("/") / "log.txt").read_text(), "plain")
        clean = self.clone("later", where=batch)
        (clean / "edit.txt").write_text("made while it was held")
        out = self.sweep(49 + 24 * 8)
        recovered = next(d for d in e.KEEP.iterdir() if d.name.endswith("-later"))
        self.assertEqual((recovered / "edit.txt").read_text(), "made while it was held")
        self.assertFalse(batch.exists())
        self.assertIn(str(batch), out["moved"])

    def test_a_folder_that_cannot_be_moved_stays(self):
        folder = self.clone("one")
        with patch.object(e.shutil, "move", side_effect=OSError("disk full")):
            out = self.sweep(49)
        self.assertTrue(folder.exists())
        self.assertIn("could not be removed", out["kept"][str(folder)])

    def test_the_name_scan_reads_an_unchanged_file_once_and_a_changed_one_again(self):
        note = self.home / "n.md"
        note.write_text("folder 111111111111")
        self.assertEqual(e.mentions([note]), {"111111111111"})
        with patch.object(e.mmap, "mmap", side_effect=AssertionError("read again")):
            self.assertEqual(e.mentions([note]), {"111111111111"})
        note.write_text("folder 111111111111 and 222222222222")
        self.assertEqual(e.mentions([note]), {"111111111111", "222222222222"})

    def test_a_grown_transcript_is_read_from_where_the_last_pass_stopped(self):
        chat, read = self.home / "chat.jsonl", []
        found = e.found
        def counted(text, start=0):
            read.append(len(text) - start)
            return found(text, start)
        def names():
            read.clear()
            with patch.object(e, "found", side_effect=counted):
                return e.mentions([chat]), sum(read)
        chat.write_text('{"cwd": "111111111111"}\n' + "x" * 200_000 + "\n/tmp/half-a-")
        self.assertEqual(names()[1], chat.stat().st_size)
        with chat.open("a") as f:
            f.write("name and 222222222222\n")
        seen, size = names()
        self.assertLessEqual({"111111111111", "/tmp/half-a-name", "222222222222"}, seen, "one name spans the old end")
        self.assertLess(size, 2 * e.OVERLAP, "only the new part is read, and the longest name before it")
        self.assertEqual(names(), (seen, 0))
        chat.write_text("333333333333")
        self.assertEqual(names(), ({"333333333333"}, 12), "a shortened file is read from the start")
        other = self.home / "other.jsonl"
        other.write_text("444444444444 " + "y" * 5000)
        os.replace(other, chat)
        self.assertEqual(names(), ({"444444444444"}, 5013), "and so is another file under the same name")
        chat.write_text("555555555555 " + "y" * 9000)
        self.assertEqual(names(), ({"555555555555"}, 9013), "and one that was written anew and is longer")
        note = self.home / "note.md"
        note.write_text("a" * 5000 + " 666666666666")
        e.mentions([note])
        with note.open("a") as f:
            f.write(" 777777777777")
        with patch.object(e, "found", side_effect=counted):
            read.clear()
            self.assertEqual(e.mentions([note]), {"666666666666", "777777777777"})
        self.assertEqual(sum(read), note.stat().st_size, "a note is edited in place, so it is read whole")

    def test_scratch_goes_by_session_and_never_a_live_paused_unknown_or_open_one(self):
        def folder(sid, where="s"):
            d = self.scratch / where / (e.scratch_number(sid) if where == "s" else sid)
            (d / "scratchpad").mkdir(parents=True)
            (d / "scratchpad" / "big").write_text("x" * 1000)
            return d
        gone, tasks, live, unknown = folder(ENDED), folder(ENDED, "p"), folder(LIVE), self.scratch / "s" / "123456789012"
        unknown.mkdir()
        self.sweep(11)
        self.assertTrue(gone.exists(), "an ended session's files stay 12 h")
        with patch.object(e, "paused_sessions", return_value={ENDED}):
            self.sweep(400)
        self.assertTrue(gone.exists(), "a session waiting for its quota reset has not ended")
        tail = subprocess.Popen(["tail", "-f", str(gone / "scratchpad" / "big")], stdout=subprocess.PIPE)
        tail.stdout.read(1)  # it holds the file now
        self.sweep(13)
        self.assertEqual((gone.exists(), tasks.exists()), (True, True), "an open file keeps every folder of its session")
        tail.kill()
        tail.wait()
        tail.stdout.close()
        out = self.sweep(13)
        self.assertEqual((gone.exists(), tasks.exists(), live.exists(), unknown.exists()), (False, False, True, True), out)
        self.assertEqual(out["bytes"], 2000)

    def test_a_session_counts_as_one_and_a_held_folder_can_be_put_back(self):
        """23 Dec 2026: the list for one server removed a folder of five sessions whose other folder had to stay."""
        old, other = self.scratch / "p" / ENDED, self.scratch / "s" / e.scratch_number(ENDED)
        for d in (old, other):
            (d / "scratchpad").mkdir(parents=True)
            (d / "scratchpad" / "note.md").write_text(d.name)
        (old / "scratchpad" / "link").symlink_to("note.md")
        with patch.object(e, "named_here", return_value={e.mention_of(other)}):
            out = self.sweep(400, dry=True)
            self.assertEqual((out["removed"], sorted(out["kept"])), ([], sorted([str(old), str(other)])), "one named folder keeps the other")
        os.utime(other / "scratchpad" / "note.md", (time.time() + 395 * HOUR,) * 2)
        self.assertEqual(self.sweep(400)["removed"], [], "one young folder keeps the other")
        self.assertTrue(old.exists())
        os.utime(other / "scratchpad" / "note.md", (time.time(),) * 2)
        e.MENTIONS.with_name("ended-sessions-first-pass").unlink()  # the pass above moved nothing
        self.assertEqual(sorted(self.sweep(400)["removed"]), sorted([str(old), str(other)]))
        self.assertFalse(old.exists() or other.exists())
        with patch("builtins.print"):
            self.assertEqual(e.main(["put-back", str(old)]), 0)
        self.assertEqual(((old / "scratchpad" / "note.md").read_text(), os.readlink(old / "scratchpad" / "link")), (ENDED, "note.md"))
        self.assertFalse(other.exists(), "only the named folder comes back")
        put = [json.loads(line) for line in e.beside(e.PUT_BACKS).read_text().splitlines()]
        self.assertEqual([row["path"] for row in put], [str(old)], "a folder put back counts as wrongly removed")
        with self.assertRaises(SystemExit):
            e.put_back(old)  # something stands there now
        self.assertEqual((old / "scratchpad" / "note.md").read_text(), ENDED)

    def test_nothing_is_deleted_for_good_before_the_held_folders_are_reviewed(self):
        old = e.HOLD / "20200101000000" / "x"
        old.mkdir(parents=True)
        d = self.scratch / "s" / e.scratch_number(ENDED)
        e.HOLD.chmod(0o755)
        with patch.object(e, "DELETES", False):
            self.sweep(400)  # the first pass
            d.mkdir()
            (d / "build.o").write_text("x")
            out = self.sweep(400)
            self.assertIn(str(d), out["removed"])
        self.assertFalse(d.exists())
        self.assertEqual([p.stat().st_mode & 0o777 for p in (e.HOLD, Path(out["held_in"]))], [0o700, 0o700],
                         "only this account can open the holding folder and each pass's own")
        self.assertTrue(old.exists(), "the holding folder is not emptied")
        self.assertEqual([p.read_text() for p in e.HOLD.rglob("build.o")], ["x"], "a later pass moves too")
        self.sweep(400)
        self.assertFalse(old.exists(), "with deletion on, the old batch goes")

    def test_a_folder_with_files_of_its_own_never_moves_before_it_was_read(self):
        note, plain, tool = self.scratch / "s" / e.scratch_number(ENDED), self.clone("plain"), self.tmp / "tmpaaaaaaaa"
        ahead = self.clone("ahead", pushed=False)
        for d in (note, tool):
            d.mkdir()
            (d / "note.md").write_text("mine")
        old = time.time() - 900 * HOUR  # older than any list anyone made: age alone never lets it go
        for f in (note / "note.md", note, tool / "note.md", tool, self.projects / "p" / f"{ENDED}.jsonl"):
            os.utime(f, (old, old))
        with patch.object(e, "DELETES", False):
            look = self.sweep(400, dry=True)
            self.assertNotIn(str(note), look["removed"])
            self.assertIn("waits to be read", look["kept"][str(note)])
            listing = self.home / e.LISTING
            self.assertFalse(listing.exists(), "a dry run writes no list")
            out = self.sweep(400)
            self.assertEqual((out["removed"], out["tool_temp"]["with_files"]), ([str(plain)], []))
            self.assertEqual([d.exists() for d in (note, tool, ahead, plain)], [True, True, True, False])
            self.assertFalse(e.KEEP.exists(), "unsaved Git work waits too")
            rows = json.loads(listing.read_text())
            self.assertEqual([r["path"] for r in rows["goes"]], [str(plain)])
            self.assertEqual({r["path"] for r in rows["waits"]}, {str(note), str(tool), str(ahead)})
            self.assertIn("note.md", next(r["holds"] for r in rows["waits"] if r["path"] == str(note)))
            self.assertEqual(e.main(["read", str(note), str(tool)]), 0)
            (tool / "later.md").write_text("written after it was read")
            out = self.sweep(400)
            self.assertEqual((out["removed"], note.exists(), tool.exists()), ([str(note)], False, True),
                             "a read folder goes, one that changed since waits again")
            with self.assertRaises(SystemExit):
                e.main(["read", str(self.tmp / "nowhere")])

    def test_a_pass_moves_only_what_its_own_list_named_first(self):
        folder, seen = self.clone("plain"), []
        real = e.discard

        def looked(path, hold):
            seen.append([r["path"] for r in json.loads((self.home / e.LISTING).read_text())["goes"]])
            real(path, hold)
        with patch.object(e, "DELETES", False):
            with patch.object(e, "write_list", side_effect=OSError):
                self.assertIn("nothing moved", self.sweep(400)["skipped"])
                self.assertTrue(folder.exists(), "no list, no move")
            with patch.object(e, "discard", looked):
                self.sweep(400)
        self.assertEqual((seen, folder.exists()), ([[str(folder)]], False), "the list was there before the first move")

    def test_a_full_machine_shortens_the_wait(self):
        d = self.scratch / "s" / e.scratch_number(ENDED)
        d.mkdir()
        self.sweep(3)
        self.assertTrue(d.exists())
        with patch.object(e, "over_line", return_value={"/tmp": 0.9}), patch.object(e, "in_memory", return_value=True):
            self.sweep(3)
        self.assertFalse(d.exists())

    def test_unreadable_lists_and_a_machine_that_is_not_switched_on_change_nothing(self):
        folder = self.clone("clean")
        (self.sessions / "2.json").write_text("{half")
        self.assertIn("unreadable", self.sweep(400)["skipped"])
        (self.sessions / "2.json").unlink()
        with patch.object(e, "open_paths", return_value=None):
            self.assertIn("skipped", self.sweep(400))
        with patch.object(e, "held", return_value="ruled out"):
            self.assertEqual(self.sweep(400), {"held": "ruled out"})
            self.assertEqual(self.sweep(400, dry=True)["removed"], [str(folder)], "a dry run still lists")
        self.assertTrue(folder.exists())

    def test_default_named_temp_folders_go_by_content(self):
        empty, files, repo = (self.tmp / n for n in ("tmpaaaaaaaa", "tmpbbbbbbbb", "tmpcccccccc"))
        for d in (empty, files, repo):
            d.mkdir()
        (files / "state.json").write_text("{}")
        (repo / ".git").mkdir()
        self.sweep(3)
        self.assertEqual((empty.exists(), files.exists()), (False, True))
        self.sweep(49)
        self.assertEqual((files.exists(), repo.exists()), (False, True))

    def test_the_folder_number_is_claude_codes_own(self):
        self.assertEqual(e.scratch_number("d09fd4f3-6d82-4d17-8f94-5ee3740dc15a"), "027699948789")


class Trigger(unittest.TestCase):
    def test_only_a_temp_folder_that_is_a_memory_file_system_counts_as_memory(self):
        import agent_runtime
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AGENT_TEMP_ROOTS": tmp}):
            root = os.path.realpath(tmp)
            for tmpfs, want in ((root, True), ("/elsewhere", False)):
                with patch.object(agent_runtime, "memory_backed", lambda p: p == tmpfs):
                    self.assertEqual(e.in_memory(root + "/claude-1/s/1"), want)

    def test_a_full_machine_starts_one_sweep_from_any_command_and_a_calm_one_none(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(reaper, "STATE", Path(tmp)), \
                patch.object(reaper, "detach") as detach, patch.object(e, "held", return_value="") as held:
            def command():
                (Path(tmp) / "pressure-look.stamp").unlink(missing_ok=True)
                payload = json.dumps({"hook_event_name": "PostToolUse", "tool_input": {"command": "ls"}})
                with patch.object(reaper.sys, "stdin", __import__("io").StringIO(payload)):
                    reaper.hook()
                return detach.call_count
            with patch.object(e, "usage", return_value={"/tmp": 0.79, "swap": 0.8}):
                self.assertEqual(command(), 0)
            with patch.object(e, "usage", return_value={"swap": 0.81}):
                self.assertEqual(command(), 1)
                self.assertIn("ended", detach.call_args.args[0])
                (Path(tmp) / "ended-sessions.stamp").touch()
                self.assertEqual(command(), 1, "a sweep under 10 min ago is not repeated")
                (Path(tmp) / "ended-sessions.stamp").unlink()
                held.return_value = "ruled out"
                self.assertEqual(command(), 1, "a ruled-out machine starts nothing")

    def test_one_registry_switch_rules_a_machine_out_everywhere(self):
        import config_home
        import machine_allocator as ma
        def registry(runs):
            return {"machines": [{"name": "home", "local": True, "runs": None},
                                 {"name": "box-1", "herdr": "box", "local": False, "runs": runs}]}
        self.assertEqual((ma.ruled_out(registry(["none"])), ma.ruled_out(registry(None))), ({"box", "box-1"}, set()))
        with tempfile.TemporaryDirectory() as tmp, patch.object(reaper, "STATE", Path(tmp)), patch.object(reaper, "log"), \
                patch.multiple(reaper, relay_handoffs=lambda *_: [], relay_ended=lambda *_: [], relay_lost=lambda *_: []), \
                patch.object(e, "named_here", return_value={"x"}):
            for runs, reached in ((["none"], False), (None, True)):
                started = []
                with patch.object(ma, "read_registry", return_value=registry(runs)):
                    reaper.fleet(now=time.time() + 1e6 * (1 + reached), popen=lambda argv, **_: started.append(argv))
                remote = [a for a in started if a[:2] == ["hc", "exec"]]
                self.assertEqual(bool(remote), reached)
            self.assertIn("ended-sessions-sweep.pass", remote[0][-1], "a machine in use gets its pass with the wake")
            own = {"machines": [{"name": "home", "local": True, "runs": ["none"]}]}
            for home in (True, False):
                with patch.object(e, "RELEASED", False), patch.object(config_home, "is_home", return_value=(home, "test")):
                    self.assertIn("dry run", e.held(), "no machine sweeps before its list is reviewed")
            with patch.object(e, "RELEASED", True), patch.object(e, "HOME_RELEASED", False), \
                    patch.object(config_home, "is_home", return_value=(True, "test")), \
                    patch.object(ma, "read_registry", return_value=registry(None)):
                self.assertIn("dry run", e.held(), "the home machine has a yes of its own")
            for switch in ("RELEASED", "HOME_RELEASED"):
                on = patch.object(e, switch, True)
                on.start()
                self.addCleanup(on.stop)
            with patch.object(config_home, "is_home", return_value=(True, "test")):
                for reg, want in ((registry(None), ""), (own, "ruled out in the registry")):
                    with patch.object(ma, "read_registry", return_value=reg):
                        self.assertEqual(e.held(), want)
            with patch.object(config_home, "is_home", return_value=(False, "test")), patch.object(e, "PASS", Path(tmp) / "pass"):
                self.assertIn("no pass", e.held(), "a machine that never got a pass sweeps nothing")
                def give(ago=0):
                    script = "true" + reaper.SWEEP_PASS % {"now": time.time() - ago}
                    subprocess.run(["sh", "-c", script], input="none\n", text=True, check=True, env=dict(os.environ, HOME=tmp))
                    return Path(tmp) / ".config/agents/ended-sessions-sweep.pass"
                e.PASS.write_text("none\n")
                self.assertIn("no yes", e.held(), "a fresh file without the home machine's yes allows nothing")
                with patch.object(e, "PASS", give()):
                    self.assertEqual(e.held(), "")
                    e.PASS.write_text(re.sub(r" \S+\n", " another-machine\n", e.PASS.read_text(), count=1))
                    self.assertIn("no yes", e.held(), "a pass copied from another machine allows nothing")
                    give(ago=e.PASS_S + 1)
                    self.assertIn("expired", e.held(), "an old yes in a file written just now allows nothing")
                    give(ago=-3600)
                    self.assertIn("expired", e.held(), "a yes dated in the future allows nothing")

    def test_workers_keep_big_temp_files_off_a_memory_tmp(self):
        import agent_runtime
        for memory, env, want in ((True, {}, "/var/tmp"), (False, {}, None), (True, {"TMPDIR": "/x"}, "/x")):
            with patch.object(agent_runtime, "memory_backed", return_value=memory):
                self.assertEqual(agent_runtime.worker_environment([], dict(env)).get("TMPDIR"), want)


if __name__ == "__main__":
    unittest.main()
