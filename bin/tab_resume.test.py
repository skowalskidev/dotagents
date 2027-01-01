#!/usr/bin/env python3
"""Tests for bin/tab_resume.py: what the terminal is told, and that nothing of it reaches the chat."""
import atexit
import base64
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

_own = tempfile.mkdtemp(prefix="test-state-")  # never this machine's own log
atexit.register(shutil.rmtree, _own, True)
os.environ["AGENT_ORCHESTRATOR_LOG"] = _own + "/log.jsonl"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import session_rotate as sr  # noqa: E402
import tab_resume as tr  # noqa: E402


class CodexPage(unittest.TestCase):
    """Native files, shared database and terminal discovery are isolated from the real machine."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="codex-page-", dir=_own)).resolve()
        self.sid = "11111111-2222-3333-4444-555555555555"
        self.native = self.tmp / "native/sessions/2027/01/01" / f"rollout-now-{self.sid}.jsonl"
        self.native.parent.mkdir(parents=True)
        self.meta = dict(type="session_meta", payload=dict(id=self.sid, cwd=str(self.tmp), originator="codex-tui", source="cli"))
        self.save_meta()
        self.note = self.tmp / ".context/resume-rotate-t1.md"
        self.note.parent.mkdir()
        self.note.write_text("Current handover: verify the product queue.\n")
        self.info = dict(address="t1", state="live", agent="codex", cwd=str(self.tmp),
                         labels=dict(role="orchestrator", profile="fixture"),
                         argv=["codex", "--dangerous-flag", "private original prompt"])
        patch = mock.patch.dict(os.environ, CODEX_HOME=str(self.tmp / "native"), CODEX_THREAD_ID=self.sid,
                                HC_TERMINAL_ID="t1", AGENT_RESUME_NOTES=str(self.tmp / "pages"), AGENT_DELEGATED_WORKER="")
        patch.start()
        self.addCleanup(patch.stop)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(Path, "cwd", return_value=self.tmp))
        self.stack.enter_context(mock.patch.object(sr, "detail", side_effect=lambda a: dict(self.info, address=a)))
        self.stack.enter_context(mock.patch.object(tr, "chat_of", side_effect=AssertionError("no Claude fallback")))
        self.stack.enter_context(mock.patch.object(sr, "transcript", side_effect=AssertionError("no Claude transcript")))
        self.stack.enter_context(mock.patch("record_sync.me", return_value="source-machine"))
        self.stack.enter_context(mock.patch("scheduled_tasks.load", side_effect=AssertionError("no live timers")))
        self.stack.enter_context(mock.patch.object(sr, "hc", side_effect=AssertionError("no native fleet changes")))

    def save_meta(self):
        self.native.write_text(json.dumps(self.meta) + "\n" + json.dumps(dict(private="never read the conversation")))

    def page(self, address="t1"):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            tr.main(["page", address])
        return out.getvalue().strip()

    def test_current_private_page_uses_only_native_identity_canonical_command_and_exact_note(self):
        self.assertEqual(self.page(), "written")
        page = tr.page_path(self.info)
        text, head = page.read_text(), tr.head_of(page.read_text())
        self.assertEqual((head["chat"], head["folder"], head["machine"], head["address"]),
                         (self.sid, str(self.tmp), "source-machine", "t1"))
        self.assertEqual(json.loads(head["command"]), [str(Path.home() / ".agents/bin/codex-launch.py"), "resume", self.sid])
        self.assertEqual(head["note"], str(self.note))
        self.assertIn("Current handover", text)
        self.assertNotRegex(text, "private original|dangerous|never read")
        self.assertEqual(page.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.page(), "no change")
        self.note.write_text("The next current step.\n")
        self.assertEqual(self.page(), "written")
        self.assertNotIn("Current handover", page.read_text())

    def test_sibling_foreign_finished_missing_or_mismatched_identity_never_changes_a_stale_page(self):
        self.page()
        page = tr.page_path(self.info)
        before = page.read_bytes()
        for address in ("t2", "other/t1"):
            with self.assertRaises(SystemExit):
                self.page(address)
        for env in (dict(CODEX_THREAD_ID=""), dict(CODEX_THREAD_ID="bad/../id"), dict(HC_TERMINAL_ID="t2")):
            with mock.patch.dict(os.environ, env), self.assertRaises(SystemExit):
                self.page()
        self.info["state"] = "finished"
        with self.assertRaises(SystemExit):
            self.page()
        self.info["state"] = "live"
        for key, value in (("id", "another-thread"), ("cwd", "/other/folder"), ("originator", "codex_exec"),
                           ("source", "exec"), ("source", {"subagent": "review"})):
            original = self.meta["payload"][key]
            self.meta["payload"][key] = value
            self.save_meta()
            with self.assertRaises(SystemExit):
                self.page()
            self.meta["payload"][key] = original
        self.native.unlink()
        with self.assertRaises(SystemExit):
            self.page()
        self.assertEqual(page.read_bytes(), before)

    def test_missing_note_and_symlinks_are_refused_without_writing_a_page(self):
        self.note.unlink()
        with self.assertRaises(SystemExit):
            self.page()
        old = self.tmp / "old.md"
        old.write_text("stale sibling data")
        self.note.symlink_to(old)
        with self.assertRaises(SystemExit):
            self.page()
        self.note.unlink()
        self.note.write_text("current")
        self.native.unlink()
        self.native.symlink_to(old)
        with self.assertRaises(SystemExit):
            self.page()
        self.assertFalse(tr.page_path(self.info).exists())

    def test_page_links_duplicate_metadata_and_unknown_native_app_are_refused(self):
        self.page()
        page = tr.page_path(self.info)
        original = page.read_text()
        outside = self.tmp / "outside.md"
        outside.write_text("untouched")
        page.unlink()
        page.symlink_to(outside)
        with self.assertRaises(SystemExit):
            self.page()
        self.assertEqual(outside.read_text(), "untouched")
        page.unlink()
        page.write_text(original)
        duplicate = self.native.with_name(f"rollout-duplicate-{self.sid}.jsonl")
        duplicate.write_text(self.native.read_text())
        with self.assertRaises(SystemExit):
            self.page()
        duplicate.unlink()
        self.info["agent"] = "shell"
        with self.assertRaises(SystemExit):
            self.page()
        self.assertEqual(page.read_text(), original)

    def test_shared_page_is_briefing_data_for_existing_from_page_start_on_a_different_machine(self):
        import agent_roles as ar
        self.page()
        text = tr.page_path(self.info).read_text()
        saved = dict(id="fixture-note", home="source-machine", body=dict(text=text))
        explicit = ["/destination/.agents/bin/codex-launch.py"]
        with mock.patch("record_sync.me", return_value="destination-machine"), \
                mock.patch("record_sync.ask", return_value=[saved]) as ask, \
                mock.patch("config_db.login_for", return_value="fake-boundary-login"), \
                mock.patch.object(ar, "load", return_value={"orchestrator": {}}), \
                mock.patch.object(ar, "profile_here", return_value=("fixture", "fake-owner")), \
                mock.patch.object(ar, "start", return_value="t9") as start, \
                mock.patch.object(tr, "moved") as moved, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(ar.main(["start", "orchestrator", "--from-page", "--cwd", str(self.tmp),
                                      "--argv", json.dumps(explicit)]), 0)
        self.assertIn("home <> 'destination-machine'", ask.call_args.args[2])
        self.assertEqual(start.call_args.args[4], explicit)
        self.assertIn(text.rstrip(), start.call_args.args[3])
        self.assertIn("source-machine", start.call_args.args[3])
        moved.assert_called_once_with("fixture", saved, "t9")


class Report(unittest.TestCase):
    def test_the_frame_holds_command_folder_and_a_digest_over_the_token(self):
        argv = ["env", "CLAUDE_CONFIG_DIR=/home/a/.claude-own", "/home/a/claude-launch.py", "--resume", "id 1"]
        made = tr.frame(argv, "/home/a/shop é", 42, "secret", 1000.9).decode()
        body, mac = made[len("\x1b]7577;"):-1].rsplit(":mac=", 1)
        self.assertEqual((made[:7], made[-1]), ("\x1b]7577;", "\x07"))
        self.assertEqual(mac, hashlib.sha256((body + ":secret").encode()).hexdigest())
        parts = dict(p.split("=", 1) for p in body.split(":"))
        self.assertEqual((parts["pid"], parts["time"]), ("42", "1000"))
        self.assertEqual([base64.b64decode(a).decode() for a in parts["argv"].split(",")], argv)
        self.assertEqual(base64.b64decode(parts["cwd"]).decode(), "/home/a/shop é")
        self.assertNotIn("secret", made)

    def test_what_herdr_would_drop_is_not_sent(self):
        for argv in ([], ["a"] * 65, ["a\nb"], ["x" * 9000]):
            self.assertIsNone(tr.frame(argv, "/", 1, "t", 1))
        self.assertIsNone(tr.frame(["a"], "/x\x1b", 1, "t", 1))

    def test_the_command_is_this_chat_on_its_own_login_without_its_first_prompt(self):
        info = {"address": "t1", "argv": ["env", "CLAUDE_CONFIG_DIR=/old", "/x/claude-launch.py", "--settings", "/s.json", "do the work"], "labels": {}}
        with mock.patch.object(sr, "latest", return_value={}), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/home/a/.claude-own"}):
            got = tr.chat_of(info, dict(session_id="abc", cwd="/shop"))
        self.assertEqual(got[:2], ("abc", "/shop"))
        got = got[2]
        self.assertEqual(got[-2:], ["--resume", "abc"])
        self.assertEqual([a for a in got if a.startswith("CLAUDE_CONFIG_DIR=")], ["CLAUDE_CONFIG_DIR=/home/a/.claude-own"])
        self.assertNotIn("do the work", got)

    def test_only_the_tabs_own_chat_reports(self):
        tree = {9: ["8", "s1", "zsh"], 8: ["7", "s1", "claude"], 7: ["1", "s1", "zsh"]}
        self.assertEqual(tr.agent_of(9, lambda p: tree.get(p, [])), (8, "/dev/s1"))
        self.assertEqual(tr.agent_of(9, lambda p: {**tree, 8: ["7", "s1", "2.1.358"]}.get(p, [])), (8, "/dev/s1"), "Linux names it after its file, the version")
        inner = {**tree, 7: ["6", "s1", "python3"], 6: ["1", "s1", "claude"]}
        self.assertIsNone(tr.agent_of(9, lambda p: inner.get(p, [])), "a chat started by the tab's chat")
        self.assertIsNone(tr.agent_of(9, lambda p: {**tree, 8: ["7", "??", "claude"]}.get(p, [])), "a chat without a terminal")

    def test_outside_a_tab_nothing_is_written_and_no_error_reaches_the_chat(self):
        with mock.patch.dict(os.environ, {"OSC7577_TOKEN": "", "HC_TERMINAL_ID": ""}):
            self.assertEqual(tr.report({"session_id": "a"}), "")
        with mock.patch.dict(os.environ, {"OSC7577_TOKEN": "x", "HC_TERMINAL_ID": "t1", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}), \
                mock.patch.object(tr, "agent_of", side_effect=AssertionError):
            self.assertEqual(tr.report({"session_id": "a"}), "", "a chat without a screen")
        for text in ("no json", json.dumps({"session_id": "a"})):
            with mock.patch.object(sys, "stdin", io.StringIO(text)), mock.patch.object(tr, "report", side_effect=OSError), \
                    mock.patch.object(sys, "stdout", io.StringIO()) as out, mock.patch.dict(os.environ, HC_TERMINAL_ID="t1"), \
                    mock.patch("orchestrator_log.signal") as row:
                self.assertEqual((tr.main(), out.getvalue()), (0, ""))
            self.assertEqual((row.call_args[1]["terminal"], row.call_args[1]["reported"]), ("t1", False), "whose way back is missing")


class Terminal(unittest.TestCase):
    """Claude Code asks once at its start whether it may show its status. 31 Dec 2026: Herdr was still busy, and three leads were in no list."""
    OK, ANY = b"\x1b]7501;?:states=idle,working:kinds=question\x1b\\", b"\x1b[?62;c"

    def wait(self, answer, limit=6):
        """Seconds the start waited, and what is left to read for the program behind it. answer(n) = (seconds until the n-th answer, its bytes)."""
        top, tty = pty.openpty()
        end = threading.Event()

        def terminal():
            n = 0
            while not end.is_set():
                if select.select([top], [], [], 0.05)[0] and tr.ASK in os.read(top, 999):
                    after, said = answer(n)
                    time.sleep(after)
                    os.write(top, said)
                    n += 1
        at = threading.Thread(target=terminal)
        at.start()
        try:
            with mock.patch.dict(os.environ, HC_TERMINAL_ID="t1"), mock.patch.object(os, "tcgetpgrp", return_value=os.getpgrp()):
                waited = tr.wait_for_terminal(limit, os.ttyname(tty))
            time.sleep(0.1)
            return waited, select.select([tty], [], [], 0)[0]
        finally:
            end.set()
            at.join()
            os.close(top)
            os.close(tty)

    def test_a_ready_terminal_costs_nothing(self):
        waited, left = self.wait(lambda n: (0, self.OK + self.ANY))
        self.assertLess(waited, 0.5)
        self.assertFalse(left, "an answer was left for the chat to read as typed")

    def test_it_waits_until_an_answer_comes_at_once(self):
        waited, left = self.wait(lambda n: (1.5 if n == 0 else 0, self.OK + self.ANY))
        self.assertTrue(1.5 <= waited < 4, waited)
        self.assertFalse(left)

    def test_it_starts_in_the_end_and_where_the_report_is_unknown(self):
        self.assertTrue(2 <= self.wait(lambda n: (9 if n else 1.2, self.OK + self.ANY), limit=2)[0] < 3)
        with mock.patch.object(tr, "UNKNOWN_S", 0.5):
            self.assertLess(self.wait(lambda n: (0, self.ANY))[0], 2)
        with mock.patch.dict(os.environ, HC_TERMINAL_ID=""):
            self.assertIsNone(tr.wait_for_terminal(1), "not in Herdr")


def row(kind, content, at="2026-12-31T05:00:00Z", **more):
    return json.dumps(dict(type=kind, timestamp=at, message=dict(content=content, **more)))


class Return(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tab-", dir=_own))
        self.chat = self.tmp / "c1.jsonl"
        for name, value in dict(AGENT_ORCHESTRATOR_LOG=str(self.tmp / "log.jsonl"), AGENT_RESUME_NOTES=str(self.tmp / "notes"), CONFIG_DB_MACHINE="box").items():
            patch = mock.patch.dict(os.environ, {name: value})
            patch.start()
            self.addCleanup(patch.stop)

    def lines(self, *rows):
        self.chat.write_text("\n".join(rows) + "\n")
        return self.chat

    def run_in_background(self, n, what, at="2026-12-31T05:00:00Z"):
        return (row("assistant", [dict(type="tool_use", id=f"u{n}", name="Bash", input=dict(command="x", description=what))], at, stop_reason="tool_use"),
                row("user", [dict(type="tool_result", tool_use_id=f"u{n}", content=f"Command running in background with ID: b{n}. Output")], at))

    def test_a_turn_is_cut_unless_it_ended_or_he_stopped_it(self):
        done = row("assistant", [dict(type="text", text="Done.")], stop_reason="end_turn")
        for rows, want in (((done,), False), ((done, row("user", "go on")), True), ((done, *self.run_in_background(1, "a")), True),
                           ((done, row("user", [dict(type="text", text="[Request interrupted by user]")])), False),
                           ((done, row("user", "<command-name>/exit</command-name>")), False)):
            self.assertEqual(tr.cut(self.lines(*rows), 0)["cut"], want, rows[-1][:120])

    def test_only_background_work_that_still_ran_is_named(self):
        old = self.run_in_background(1, "of an older process", "2026-12-30T05:00:00Z")
        note = json.dumps(dict(type="attachment", attachment=dict(prompt="<task-notification>\\n<task-id>b2</task-id>")))
        path = self.lines(*old, *self.run_in_background(2, "ended"), note, *self.run_in_background(3, "the slow\nsuite"))
        since = dt.datetime(2026, 12, 31, tzinfo=dt.timezone.utc).timestamp()
        self.assertEqual(tr.cut(path, since)["shells"], ["the slow suite"])

    def said(self, labels, listed=(), rows=(), argv=()):
        self.lines(*rows or [row("assistant", [dict(type="text", text="Done.")], stop_reason="end_turn")])
        info = dict(address="t1", labels=labels, cwd=str(self.tmp), argv=list(argv))
        with mock.patch.object(sr, "detail", return_value=info), mock.patch.object(sr, "transcript", return_value=self.chat), \
                mock.patch.object(sr, "left_alone", return_value=self.away), \
                mock.patch.object(sr, "hc", return_value=mock.Mock(stdout=json.dumps(dict(terminals=list(listed))))):
            return tr.on_return("t1", "c1", 0)
    away = ""

    def test_a_chat_goes_on_by_itself_only_when_something_was_open(self):
        lead, stopped = dict(role="sub-orchestrator"), dict(address="t5", name="build", parent="t1", state="finished", reason="stopped_by_restart")
        self.assertEqual(self.said(lead), "", "it rested before, so it rests again")
        self.assertIn("t5 build", self.said(lead, [stopped, dict(stopped, address="t6", parent="t2"), dict(stopped, address="t7", reason="killed")]))
        (self.tmp / "notes").mkdir()
        (self.tmp / "notes/p.md").write_text("role: reviewer\nmachine: box\naddress: t5\nchat: c5\n")
        self.assertEqual(self.said(lead, [stopped]), "", "a lead that ended with it starts by itself")
        self.assertNotRegex(self.said(lead, [dict(stopped, address="t9"), dict(stopped, address="t6", parent="t2"), dict(stopped, address="t7", reason="killed")]), "t6|t7")
        cut = [row("user", "go on")]
        self.assertIn("in the middle of a turn", self.said(lead, rows=cut))
        self.assertNotIn("\n", self.said(lead, rows=cut))
        self.assertTrue(self.said({}, rows=cut, argv=["env", "AGENT_DELEGATED_WORKER=1"]), "a worker goes on too")
        self.assertEqual(self.said({}, rows=cut), "", "his own chat waits for him")
        self.away = "asleep by his order"
        self.assertEqual(self.said(lead, rows=cut), "")

    def test_nothing_that_fails_keeps_the_chat_from_starting(self):
        with mock.patch.object(tr, "turn", side_effect=OSError), mock.patch.object(os, "execvp") as start:
            tr.back("1", ["claude-launch.py", "--resume", "c1"])
        start.assert_called_once_with("claude-launch.py", ["claude-launch.py", "--resume", "c1"])
        with mock.patch.object(tr, "turn"), mock.patch.object(tr, "on_return", return_value="go on"), mock.patch.object(os, "execvp") as start:
            tr.back("1", ["claude-launch.py", "--resume", "c1"])
        self.assertEqual(start.call_args[0][1][-2:], ["c1", "go on"])

    def test_a_second_stop_while_it_waits_for_its_turn_brings_it_back_too(self):
        """Herdr uses a command once. 31 Dec 2026, a second stop 10 s after the first: every chat that still waited stood at a bare shell."""
        top, tty = pty.openpty()
        got = []
        with mock.patch.dict(os.environ, OSC7577_TOKEN="k"), mock.patch.object(tr, "TTY", os.ttyname(tty)), mock.patch.object(os, "execvp"), \
                mock.patch.object(tr, "on_return", return_value=""), \
                mock.patch.object(tr, "turn", side_effect=lambda: got.append(os.read(top, 9999) if select.select([top], [], [], 0)[0] else b"")):
            tr.back("17", ["claude-launch.py", "--resume", "c1"])
        os.close(top), os.close(tty)
        self.assertTrue(got[0].startswith(b"\x1b]7577;pid=%d:" % os.getpid()), got)
        words = [base64.b64decode(w).decode() for w in re.search(rb"argv=([^:]*)", got[0])[1].split(b",")]
        self.assertEqual(words[1:], ["back", "17", "claude-launch.py", "--resume", "c1"], "with the time of the first stop: what that one cut is still told")

    def test_chats_start_one_after_the_other(self):
        with mock.patch.object(tr, "SPACING_S", 0.4):
            began, ends = time.time(), []
            all_ = [threading.Thread(target=lambda: (tr.turn(), ends.append(time.time()))) for _ in range(3)]
            [t.start() for t in all_], [t.join() for t in all_]
        ends.sort()
        self.assertGreaterEqual(ends[2] - began, 0.7)
        self.assertGreaterEqual(ends[1] - ends[0], 0.3)

    def test_the_page_names_the_lead_and_no_word_of_the_chat(self):
        note = self.note()
        note.write_text("first line of the note\n" + "x" * 90 + "\n" + "the next step\n" * 600)
        self.lines(row("user", "his secret wish"), row("assistant", [dict(type="tool_use", id="u", name="Write", input=dict(file_path=str(note)))]))
        info = dict(address="t1", labels=dict(role="sub-orchestrator", area="shop", profile="acme"))
        with mock.patch.object(sr, "transcript", return_value=self.chat):
            self.assertTrue(tr.write_page(info, "c1", str(self.tmp), ["claude-launch.py", "--resume", "c1"]))
            page = tr.page_path(info)
            text, head = page.read_text(), tr.head_of(page.read_text())
            self.assertEqual((page.name, head["machine"], head["address"], head["chat"], head["note"]), ("acme-sub-orchestrator-shop.md", "box", "t1", "c1", str(note)))
            self.assertEqual(json.loads(head["command"])[-1], "c1")
            self.assertNotIn("wish", text)
            self.assertTrue("the next step" in text and "first line" not in text and len(text) < tr.NOTE_END + 1000)
            self.assertFalse(tr.write_page(info, "c1", str(self.tmp), ["claude-launch.py", "--resume", "c1"]), "nothing new, so nothing is sent")

    def note(self):
        """Where a lead keeps its return note: the .context of its folder."""
        (self.tmp / ".context").mkdir(exist_ok=True)
        return self.tmp / ".context/resume-rotate-t1.md"

    def test_the_note_is_the_one_in_use_not_the_older_part_put_away(self):
        """31 Dec 2026: a lead moved 148 kB of its note aside, and its page then held the end of that older part."""
        note, old = self.note(), self.tmp / "handoffs/resume-rotate-t1-until-31dec.md"
        old.parent.mkdir()
        note.write_text("the next step"), old.write_text("long ago")

        def used(command):
            return row("assistant", [dict(type="tool_use", id="u", name="Bash", input=dict(command=command))])
        for rows in ((used("cat >> .context/resume-rotate-t1.md"), used(f"mv x {old}")), (used(f"cp .context/resume-rotate-t1.md {old}"),),
                     (used(f"cat {note}"), used("cat .context/resume-rotate-t9.md"))):
            self.assertEqual(tr.return_note(self.lines(*rows), str(self.tmp)), str(note), rows)

    def page(self, labels, *args, chat="c1", rows=(), **more):
        """`page` as a lead types it: Herdr knows its terminal, and Claude Code keeps a record of the chat that runs there."""
        sessions = self.tmp / "sessions"
        sessions.mkdir(exist_ok=True)
        if chat:
            (sessions / f"{os.getpid()}.json").write_text(json.dumps(dict(sessionId=chat, cwd=str(self.tmp))))
        info = dict(address="t1", pid=os.getpid(), labels=labels, agent="claude-code", argv=["/x/claude-launch.py", "--resume", "c1", "do the work"], **more)
        self.lines(row("user", "his secret wish"), *rows)
        with mock.patch.dict(os.environ, AGENT_CLAUDE_SESSIONS=str(sessions), HC_TERMINAL_ID="t1"), mock.patch.object(sr, "latest", return_value={}), \
                mock.patch.object(sr, "transcript", return_value=self.chat), mock.patch.object(sr, "detail", side_effect=lambda a: info if a == "t1" else {}), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            tr.main(["page", *args])
        return out.getvalue().strip(), tr.page_path(info)

    def test_a_lead_that_ran_before_there_were_pages_writes_its_first_one(self):
        """31 Dec 2026: `page` read chat, folder and command from the page it was to write, so no running lead could write one."""
        lead = dict(role="sub-orchestrator", area="shop", profile="acme")
        said, page = self.page(lead)
        first = page.read_text()
        head = tr.head_of(first)
        self.assertEqual((said, head["chat"], head["folder"]), ("written", "c1", str(self.tmp)))
        self.assertEqual(json.loads(head["command"])[-2:], ["--resume", "c1"])
        self.assertNotRegex(first, "secret|do the work")
        self.assertEqual((self.page(lead)[0], page.read_text()), ("no change", first), "one that has a page keeps what stands there")
        page.write_text("moved: t9 on two\n" + first)
        self.page(lead)
        self.assertEqual(tr.head_of(page.read_text())["moved"], "t9 on two")
        page.unlink()
        self.assertEqual((self.page(lead, "t1")[0], page.read_text()), ("written", first), "from outside, without a key in its chat")

    def test_a_long_return_note_gets_one_line_of_advice_and_its_page(self):
        note = self.note()
        wrote = row("assistant", [dict(type="tool_use", id="u", name="Write", input=dict(file_path=str(note)))])
        for size, want in ((tr.NOTE_MAX, r"^written$"), (tr.NOTE_MAX + 1000, r"^(written|no change)\n[^\n]*21 kB[^\n]*$")):
            note.write_text("x" * size)
            said, page = self.page(dict(role="reviewer", profile="acme"), rows=[wrote])
            self.assertRegex(said, want)
            self.assertEqual(tr.head_of(page.read_text())["note"], str(note))

    def test_who_has_no_page_hears_why_in_one_sentence(self):
        lead = dict(role="reviewer", profile="acme")
        for labels, args, chat, want in ((dict(launch_id="x"), (), "c1", "leads nothing"), (lead, ("t2",), "c1", "no terminal t2"),
                                         (lead, ("two/t1",), "c1", "on that machine"), (lead, (), "", "no running chat")):
            with self.assertRaises(SystemExit) as why:
                self.page(labels, *args, chat=chat)
            self.assertRegex(str(why.exception), f"^tab_resume: .*{want}[^\n]*$")
            shutil.rmtree(self.tmp / "sessions")
        with mock.patch("session_park.descendants", side_effect=tr.subprocess.TimeoutExpired("ps", 10)), self.assertRaises(SystemExit) as why:
            self.page(lead)
        self.assertIn("too busy", str(why.exception))
        self.assertFalse((self.tmp / "notes").exists())

    def test_the_page_lies_where_the_pages_are_shared_from(self):
        """31 Dec 2026: it lay in the folder of the parked chats, which no other machine reads."""
        import item_sync
        with mock.patch.dict(os.environ):
            del os.environ["AGENT_RESUME_NOTES"]
            self.assertEqual(tr.page_path(dict(labels=dict(role="reviewer"))).parent, item_sync.Note.pages("resume-notes"))

    def test_a_word_it_does_not_know_is_no_start_of_a_chat(self):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch.object(tr, "report") as report:
            tr.main(["--help"])
        self.assertIn("tab_resume.py page", out.getvalue())
        report.assert_not_called()

    def test_only_a_lead_the_restart_ended_is_missing(self):
        notes = self.tmp / "notes"
        notes.mkdir()
        for n, more in enumerate(("", "", "", "moved: t9 on two\n", "")):
            (notes / f"{n}.md").write_text(f"{more}role: reviewer\nmachine: {'other' if n == 4 else 'box'}\naddress: t{n}\nchat: c{n}\n\nend: of the note")
        ended = dict(state="finished", reason="stopped_by_restart")
        listed = [dict(ended, address="t0"), dict(ended, address="t1", reason="killed"), dict(address="t2", state="live"), dict(ended, address="t3"), dict(ended, address="t4")]
        self.assertEqual([h["chat"] for h, _ in tr.missing(sorted(notes.glob("*.md")), listed, "box")], ["c0"])

    def test_two_passes_at_once_start_a_missing_lead_once(self):
        """Several chats return in the same second. The page still names the old terminal until the new chat has written its own."""
        started = []

        def hc(*args, **_):
            if args[0] == "run":
                time.sleep(0.3)
                started.append(args)
                return mock.Mock(stdout=json.dumps(dict(address="t8")))
            return mock.Mock(stdout="{}")
        head = dict(role="reviewer", chat="c1", folder="/", command='["claude-launch.py", "--resume", "c1"]')
        with mock.patch.object(tr, "missing", return_value=[(head, dict(address="t1", name="lead"))]), mock.patch.object(tr, "tell_moved"), \
                mock.patch.object(tr, "links", return_value=[]), mock.patch.object(tr, "open_chat", return_value=False), \
                mock.patch.object(sr, "left_alone", return_value=""), mock.patch.object(sr, "detail", return_value={}), mock.patch.object(sr, "hc", side_effect=hc), \
                mock.patch("agent_roles.find", side_effect=lambda *a, **k: dict(address="t8") if started else None), mock.patch("agent_roles.repoint"), \
                mock.patch("item_sync.on_for", return_value=["acme"]), \
                mock.patch.object(tr.subprocess, "run", side_effect=tr.subprocess.TimeoutExpired("item_sync.py", 120)):  # a busy machine: its leads start all the same
            both = [threading.Thread(target=lambda: tr.after_start((0, 0), 0)) for _ in range(2)]
            [t.start() for t in both], [t.join() for t in both]
        self.assertEqual([a[-3:] for a in started], [("claude-launch.py", "--resume", "c1")])

    def test_a_chat_that_is_open_is_never_started_again(self):
        old, head = dict(address="t1", parent="t0", name="lead"), dict(role="reviewer", chat="c1", folder="/", command="[]")
        for live, open_ in (({"address": "t2"}, False), (None, True)):
            with mock.patch("agent_roles.find", return_value=live), mock.patch.object(tr, "open_chat", return_value=open_), \
                    mock.patch.object(sr, "detail", return_value={}), mock.patch.object(sr, "hc", side_effect=AssertionError):
                self.assertEqual(tr.start_lead(head, old), "")

    def test_one_pass_for_each_start_of_herdr(self):
        said = dict(core=dict(id="k"), pid=5, uptime_ms=1000)
        with mock.patch.object(sr, "hc", side_effect=lambda *a, **k: mock.Mock(stdout=json.dumps(said))), mock.patch.object(tr.subprocess, "Popen") as run:
            self.assertEqual([tr.first_after_start(), tr.first_after_start()], [True, False])
            said["pid"] = 6
            self.assertTrue(tr.first_after_start())
        self.assertEqual(run.call_count, 2)

    def test_a_lost_login_is_asked_again_in_a_terminal_of_its_own(self):
        calls = []

        def hc(*args, **_):
            calls.append(args)
            return mock.Mock(stdout=json.dumps(dict(machines=[dict(name="up", state="connected"), dict(name="lost", state="needs_login"), dict(name="asleep", state="needs_login")])))
        with mock.patch.object(sr, "hc", side_effect=hc), mock.patch.object(sr, "left_alone", side_effect=lambda m=None: "asleep" if m == "asleep" else ""):
            self.assertEqual(tr.links(skip=["lost"]), [], "a login without its key would only fail")
            calls.clear()
            self.assertEqual(tr.links(), ["lost"])
        self.assertEqual([c[-4:] for c in calls[1:]], [("hc", "machine", "login", "lost")])


class Keys(unittest.TestCase):
    """His Mac with its ssh agent, his keychain, a screen that locks, and Herdr's lines. The registry, the rest order and every decision are the real ones."""

    def setUp(self):
        import agent_roles
        import machine_allocator as alloc
        self.tmp = Path(tempfile.mkdtemp(prefix="keys-", dir=_own))
        self.agent, self.keychain, self.dark, self.logins, self.lines, self.named = set(), set(), False, [], {}, {}
        for one in (mock.patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(self.tmp / "machines.json"), AGENT_ORCHESTRATOR_LOG=str(self.tmp / "log.jsonl")),
                    mock.patch.object(tr, "his_mac", return_value=True), mock.patch.object(tr.subprocess, "run", side_effect=self.ssh_add),
                    mock.patch.object(alloc, "ssh_keys", side_effect=lambda m: self.named.get(m["name"], [Path(f"/keys/{m['name']}")])), mock.patch.object(sr, "hc", side_effect=self.hc)):
            one.start()
            self.addCleanup(one.stop)
        sent = mock.patch.object(agent_roles, "send", return_value=(0, "t1"))
        self.send = sent.start()
        self.addCleanup(sent.stop)

    def ssh_add(self, argv, **how):
        """What Apple's ssh-add does and says (its source, and 31 Dec 2026 on his Mac)."""
        key = Path(argv[-1]).name.removesuffix(".pub")
        if "-T" in argv:
            return mock.Mock(returncode=0 if key in self.agent else 1)
        self.assertEqual((how["stdin"], how["start_new_session"], how["env"]["SSH_ASKPASS_REQUIRE"]), (subprocess.DEVNULL, True, "never"), "it could ask somebody")
        if key in self.keychain and not self.dark:
            if argv[0] != "/usr/bin/ssh-agent":
                self.agent.add(key)
            return mock.Mock(returncode=0, stderr="")
        return mock.Mock(returncode=1, stderr="debug2: Unexpected keychain error while searching for an item: User interaction is not allowed.\n" if self.dark
                         else "debug2: Passphrase not found in the keychain.\n")

    def hc(self, *args, **_):
        if args[:2] == ("machine", "ls"):
            return mock.Mock(stdout=json.dumps(dict(machines=[dict(name=n, state=state) for n, state in self.lines.items()])))
        self.assertEqual(args[-4:-1], ("hc", "machine", "login"))
        self.logins.append(args[-1])
        if args[-1] in self.agent:
            self.lines[args[-1]] = "connected"
        return mock.Mock(stdout="")

    def drop(self, *names, rests=None):
        """These machines are away. `rests`: (name, until when) of his rest order."""
        self.lines.update({n: "needs_login" for n in names})
        (self.tmp / "machines.json").write_text(json.dumps(dict(machines=[dict(name="here", local=True)] + [dict(name=n, ssh=f"u@{n}.invalid") for n in self.lines])))
        self.rest(*rests or ("none", 0))

    def rest(self, name, until):
        (self.tmp / "sleep-order.json").write_text(json.dumps(dict(quiet=True, until=until, machine=name, ordered_at=1)))

    def test_a_machine_that_rested_is_back_after_its_time_with_nobody_there(self):
        """31 Dec 2026: away from 05:13, at rest until 14:00, the screen locked from 06:57 to 14:56. He was asked for a passphrase that was there."""
        self.keychain = {"box"}
        self.drop("box", rests=("box", time.time() + 3600))
        tr.main(["look"])  # just after the start: the key is taken while the screen is open, and the machine is asked nothing
        self.assertEqual((self.agent, self.logins, self.lines["box"]), ({"box"}, [], "needs_login"))
        self.dark = True
        tr.main(["look"])
        self.assertEqual(self.logins, [])
        self.rest("box", time.time() - 1)
        tr.main(["look"])
        self.assertEqual((self.logins, self.lines["box"]), (["box"], "connected"))
        self.send.assert_not_called()

    def test_a_locked_screen_is_no_reason_to_ask_him(self):
        self.keychain, self.dark = {"box"}, True
        self.drop("box", rests=("box", time.time() + 3600))
        tr.main(["look"])
        self.rest("box", time.time() - 1)
        for _ in range(3):
            tr.main(["look"])
        self.assertEqual((self.logins, self.lines["box"], tr.asked()), ([], "needs_login", {}), "nobody could look, so nothing is known and nothing is tried")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(tr.main(["ready"]), 2)
        self.assertRegex(said.getvalue(), "box: not checked yet.*Nothing is missing by that")
        self.dark = False
        tr.main(["look"])
        self.assertEqual(self.lines["box"], "connected")
        self.send.assert_not_called()

    def test_a_key_he_never_stored_is_one_question_until_it_opens(self):
        import agent_roles
        self.drop("box", "fine")
        self.keychain = {"fine"}
        self.send.return_value = (2, "WAITING: nobody holds the role")
        tr.main(["look"])
        self.send.return_value = (0, "t1")
        self.assertEqual(self.lines, dict(box="needs_login", fine="connected"), "the one that needs nobody does not wait for the other")
        for self.dark in (False, False, True, False):
            tr.main(["look"])
        self.assertEqual(self.send.call_count, 2, "one that reached nobody, and one that did")
        (_, role, _, line), how = self.send.call_args
        self.assertEqual((role, how["scope"], how["wake"]), (agent_roles.SUB, "config", False))
        self.assertRegex(line, r"box: his keychain was read at \d\d:\d\d and holds no passphrase that opens its key /keys/box\..*`/usr/bin/ssh-add --apple-use-keychain /keys/box`")
        self.assertEqual((self.logins, list(tr.asked())), (["fine"], ["box"]))
        self.keychain.add("box")  # he typed it
        tr.main(["look"])
        self.assertEqual((self.lines["box"], tr.asked(), self.send.call_count), ("connected", {}, 2))
        self.keychain.clear(), self.agent.clear()
        self.drop("box")
        tr.main(["look"])
        self.assertEqual(self.send.call_count, 3, "gone from the keychain later: that is a new question")

    def test_before_a_restart_each_machine_that_would_stay_away_is_named(self):
        self.lines = dict(good="connected", typed="connected", unnamed="connected", gone="connected")
        self.drop(rests=("typed", time.time() + 3600))
        rows = json.loads((self.tmp / "machines.json").read_text())
        rows["machines"][-1]["runs"] = ["none"]
        (self.tmp / "machines.json").write_text(json.dumps(rows))
        self.keychain, self.agent, self.named = {"good"}, {"good", "typed"}, dict(unnamed=[])
        self.assertEqual(tr.shut(), ({}, []), "all of them work now")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(tr.main(["ready"]), 1)
        self.assertEqual(sorted(line.split(":")[0] for line in said.getvalue().splitlines()), ["typed", "unnamed"], said.getvalue())
        self.assertIn("typed: it works until the next restart only", said.getvalue())
        self.keychain.add("typed")
        self.named.clear()
        self.keychain.add("unnamed")
        with contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(tr.main(["ready"]), 0)
        self.assertEqual(said.getvalue(), "every machine comes back by itself\n")
        with mock.patch.object(tr, "his_mac", return_value=False):
            self.assertEqual(tr.shut(), ({}, []), "a server and a Mac for agents")

    def test_the_pass_after_a_start_takes_the_keys_first_and_looks_again_at_its_end(self):
        self.keychain, did = {"box"}, []
        self.drop("box")
        with mock.patch.object(tr, "pages", return_value=self.tmp), mock.patch.object(tr, "look", side_effect=lambda: did.append(dict(self.lines))), mock.patch("item_sync.on_for", return_value=[]):
            tr.after_start((0,), 1000)
            self.assertEqual((self.logins, self.lines["box"], did), (["box"], "connected", []))
            self.keychain.clear(), self.agent.clear()
            self.drop("box")
            tr.after_start((0,), 1000)
        self.assertEqual((self.logins, did), (["box"], [dict(box="needs_login")]))

    def test_the_five_minute_look_starts_a_program_only_while_a_machine_is_away_and_never_two(self):
        self.lines = dict(box="connected")
        with mock.patch.object(tr.subprocess, "Popen") as started:
            tr.start_look()
            started.assert_not_called()
            self.drop("box")
            tr.start_look()
            self.assertEqual(started.call_args.args[0][-1], "look")
        with tr.alone("tab-look"), mock.patch.object(tr, "shut", side_effect=AssertionError):
            tr.look()

    def test_a_question_is_over_also_when_herdr_brought_the_machine_back_itself(self):
        self.drop("box")
        tr.main(["look"])
        self.lines["box"] = "connected"
        self.keychain = {"box"}
        with mock.patch.object(tr.subprocess, "Popen", side_effect=lambda argv, **_: tr.main(argv[-1:])) as started:
            tr.start_look()
            tr.start_look()
        self.assertEqual((tr.asked(), started.call_count, self.send.call_count), ({}, 1, 1))

    def test_the_first_check_of_a_new_machine_asks_him_only_when_the_keychain_was_read(self):
        """bin/remote-box-preflight.sh asked for the passphrase whenever the key was not in the agent."""
        mock.patch.stopall()
        (self.tmp / "k.pub").write_text("")
        for name, text in (("ssh-keygen", "echo 256 SHA256:x"), ("ssh-add", "exit 1"), ("ssh", "exit 255"), ("python3", 'echo "$SAYS"; [ "$2" = key ]')):
            (self.tmp / name).write_text(f"#!/bin/sh\n{text}\n")
            (self.tmp / name).chmod(0o755)
        for says, first in (("opens", "ok: his keychain opens the key"), ("unseen", "LATER: the keychain can't be read now"), ("shut", "FIX (Simon): load the key once"), ("", "FIX (Simon): load the key once")):
            done = subprocess.run(["bash", str(Path(tr.__file__).with_name("remote-box-preflight.sh")), "u@box", str(self.tmp / "k")], capture_output=True, text=True,
                                  env=dict(os.environ, PATH=f"{self.tmp}:{os.environ['PATH']}", SAYS=says))
            self.assertTrue(done.stdout.startswith(first), done.stdout + done.stderr)
            self.assertEqual(done.returncode, 1, "ssh does not answer here")

    @unittest.skipUnless(sys.platform == "darwin", "the keychain option is Apple's")
    def test_the_real_ssh_add_never_asks_and_says_what_it_found(self):
        """Made-up keys in a folder of this test and an agent of its own: the keychain is asked for the second one, holds nothing, and gets nothing."""
        mock.patch.stopall()
        for name, phrase in (("open", ""), ("locked", "made up")):
            subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", phrase, "-C", "test", "-f", str(self.tmp / name)], check=True)
        self.assertEqual(tr.opens_after_a_restart(self.tmp / "open"), tr.OPENS)
        self.assertIn(tr.opens_after_a_restart(self.tmp / "locked"), (tr.SHUT, tr.UNSEEN), "UNSEEN behind a locked screen or over ssh")


if __name__ == "__main__":
    unittest.main()
