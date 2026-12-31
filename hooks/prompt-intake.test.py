#!/usr/bin/env python3
"""No message of his gets lost (hooks/prompt-intake.sh, bin/obligations.py left_prompts and took, bin/decision_ledger.py take_left,
bin/ask_audit.py watch and count): real processes in an installation and a project of their own, about three minutes on a loaded Mac.
It stands apart from bin/prompt_hook.test.py, which has 30 seconds."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TypedNeverLost(unittest.TestCase):
    """Simon, 30 Dec 2026: "you should not be missing anything". The real hook in an installation
    and a project of its own with a temporary store. Only the model, GitHub and Herdr are absent: PATH holds none of them."""
    LINK = "https://github.com/acme/shop/pull/"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(self.settle)  # runs first: nothing of this test outlives its folders
        self.t = Path(temporary.name).resolve()
        self.there, self.project, self.chats = self.t / ".agents", self.t / "shop", self.t / "chats"
        for folder in ("bin", "hooks", "contracts"):
            shutil.copytree(ROOT / folder, self.there / folder, ignore=shutil.ignore_patterns("*.test.*", "__pycache__"))
        hook = self.there / "bin" / "prompt_hook.py"
        hook.write_text(hook.read_text().replace("patience=12", "patience=1"))  # no test waits for the refresh to come first
        for folder in (self.chats, self.t / "tmp"):
            folder.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.t), "AGENT_HOME": str(self.there), "TMPDIR": str(self.t / "tmp"),
                    "DECISION_LEDGER_HOME": str(self.there / "state"), "AGENT_SUPERVISOR": "off", "PYTHONDONTWRITEBYTECODE": "1"}
        self.saved = self.there / "state" / "prompts"

    def settle(self, seconds=180):
        """Waits for every process that names this test's folder."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if subprocess.run(["/usr/bin/pgrep", "-f", str(self.t)], capture_output=True).returncode:
                return
            time.sleep(0.2)

    def chat(self, sid):
        return self.chats / (sid + ".jsonl")

    def says(self, words, sid="s1", at=None, queued=False, **row):
        """The row Claude Code writes for a message of his, whatever becomes of the hook."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at or time.time()))
        entry = dict(uuid=f"u{time.time_ns()}", sessionId=sid, timestamp=stamp, cwd=str(self.project), entrypoint="cli")
        if queued:
            entry.update(type="attachment", attachment=dict(type="queued_command", prompt=words, commandMode="prompt", origin=dict(kind="human")))
        else:
            entry.update(type="user", promptSource="typed", origin=dict(kind="human"), message=dict(role="user", content=words))
        with self.chat(sid).open("a") as out:
            out.write(json.dumps(dict(entry, **row), separators=(",", ":")) + "\n")  # compact, as Claude Code writes it

    def payload(self, words, sid="s1", **more):
        return dict(hook_event_name="UserPromptSubmit", session_id=sid, cwd=str(self.project),
                    transcript_path=str(self.chat(sid)), prompt=words, **more)

    def hook(self, words, sid="s1", ended=False, after="payload = json.loads(sys.stdin.buffer.read())\n", does="__import__('os')._exit(9)", **env):
        """One prompt through hooks/prompt-intake.sh; returns what the chat got. `ended`: its program `does` this right `after` that line: it
        dies (the Mac went to sleep), so a later pass has to do."""
        script = self.there / "bin" / "prompt_hook.py"
        real = script.read_text()
        if ended:
            assert real.count(after) == 1
            room = real[:real.index(after)].rpartition("\n")[2]
            script.write_text(real.replace(after, f"{after}{room}{does} if 'dispatch' in __import__('sys').argv else None\n"))
        try:
            return subprocess.run(["bash", str(self.there / "hooks" / "prompt-intake.sh")], input=json.dumps(self.payload(words, sid)),
                                  text=True, capture_output=True, timeout=120, check=True,
                                  env={**self.env, "CLAUDE_PROJECT_DIR": str(self.project), **env}).stdout
        finally:
            if ended:
                self.settle()  # it has read the changed file and gone before the real one is back
            script.write_text(real)

    def lost(self, words, sid="s1", at=None):
        """He types; the hook is ended before anything reads. The file is made old enough for the next pass."""
        before = set(self.saved.glob("*.json"))
        self.says(words, sid, at)
        self.hook(words, sid, ended=True)
        kept, = set(self.saved.glob("*.json")) - before
        if at:
            os.utime(kept, (at, at))
        return self.old(kept)

    def old(self, path, seconds=90):
        """The next pass takes it. Its name keeps the time he typed, as bin/prompt_hook.py saved_file gives it."""
        if path.name.startswith("new-"):
            path = path.rename(self.saved / f"{int(path.stat().st_mtime)}-{path.name[4:]}")
        os.utime(path, (time.time() - seconds,) * 2)
        return path

    def py(self, code, **env):
        done = subprocess.run(["/usr/bin/python3", "-c", "import sys\nsys.path.insert(0, sys.argv[1])\n" + code, str(self.there / "bin")],
                              capture_output=True, text=True, timeout=300, cwd=self.project, env={**self.env, **env})
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def next_pass(self):
        """What the next prompt's background worker does with left files, without its other producers."""
        for path in self.saved.glob("*.json"):
            self.old(path)
        self.py("import obligations\nobligations.left_prompts()")
        self.settle()

    def until(self, done, seconds=240):
        """Passes until `done`: on a loaded Mac a reader can take longer than one pass waits."""
        end = time.monotonic() + seconds
        self.settle()
        while not done() and time.monotonic() < end:
            self.next_pass()

    def rows(self, store):
        path = self.project / ".context" / (store + ".jsonl")
        return [json.loads(line) for line in path.read_text().splitlines(keepends=True) if line.endswith("\n")] if path.exists() else []

    def orders(self, action="merge"):
        return [r["target"] for r in self.rows("decisions") if r.get("t") == "decision" and r.get("action") == action]

    def asks(self):
        return [r["item"] for r in self.rows("obligations") if r.get("t") == "open" and r.get("part") == 0]

    def left(self):
        """What still waits for a reader; a `.late` file is read by both and waits only to be told."""
        return sorted(p.name for p in self.saved.iterdir() if p.suffix != ".late") if self.saved.exists() else []

    def test_a_killed_hook_then_the_next_prompt_gives_exactly_one_order(self):
        self.lost("merge 101")
        self.assertEqual((self.orders(), len(self.left())), ([], 1))
        self.says("add the export button", "s2")
        self.hook("add the export button", "s2")  # the next prompt, in another chat: its background worker takes the left file
        self.until(lambda: self.orders() == ["101"] and not self.left())
        self.assertEqual((self.orders(), self.left()), (["101"], []))
        self.assertIn("merge 101", self.asks())
        self.says("and the other button", "s2")
        self.hook("and the other button", "s2")  # a second pass
        self.next_pass()
        self.assertEqual(self.orders(), ["101"])

    def test_a_slow_hook_holds_nobody_up_and_loses_nothing(self):
        """31 Dec 2026: under load the hook ran 5 to 12 s, the host threw its answer away, and 71 of 73 messages of his got none."""
        self.says("merge 101")
        waits = Path(self.py("import prompt_hook\nchat = dict(cwd=%r, session_id='s1')\nprompt_hook.stage_ready('advisory-bundle', chat, 'the queue stands still')\n"
                             "print(prompt_hook._directory('late', chat))" % str(self.project)).strip()) / "context"
        began = time.monotonic()
        said = self.hook("merge 101", ended=True, does="__import__('time').sleep(6)")
        self.assertEqual(said, "", "nothing half of it")
        self.assertGreater(time.monotonic() - began, 6)  # settle() waited for the program behind the hook
        self.assertEqual((self.orders(), self.asks(), self.left()), (["101"], ["merge 101"], []))
        self.assertIn("the queue stands still", waits.read_text())
        self.assertNotIn("REPLY SHAPE", waits.read_text(), "each prompt gets its own")
        for n in range(9):  # the next one whose answer is in time, on a busy machine not always the first
            self.says(f"and the next {n}")
            said = self.hook(f"and the next {n}")
            self.settle()
            if said:
                break
        self.assertEqual(json.loads(said)["hookSpecificOutput"]["additionalContext"].count("the queue stands still"), 1, "the next prompt has it")
        self.assertFalse(waits.exists(), "once")

    def test_a_message_whose_program_never_started_keeps_its_time(self):
        self.says("merge 101")
        self.hook("merge 101", ended=True, after="from __future__ import annotations\n")
        kept, = self.saved.iterdir()
        typed = int(kept.stat().st_mtime)
        self.assertEqual((kept.name[:4], self.saved.stat().st_mode & 0o777), ("new-", 0o700), "saved before any program ran, where nobody else can look")
        self.py("import obligations,time\nobligations.left_prompts(now=time.time() + 50)")
        self.assertTrue(kept.exists(), "its program may still come")
        self.py("import obligations,time\nobligations.left_prompts(now=time.time() + 70)")
        self.settle()
        self.assertEqual((self.orders(), self.asks(), self.left()), (["101"], ["merge 101"], []))
        self.assertEqual([r["source_message"]["at"] for r in self.rows("obligations") if r.get("t") == "open" and r.get("part") == 0], [typed])

    def test_a_hook_the_host_ends_has_saved_the_message_whole(self):
        """Its answer is lost with it, his words are not, whether its program had begun or never came."""
        words = "merge 101" + "\nand a long remark" * 9000
        hook = self.there / "hooks" / "prompt-intake.sh"
        text = hook.read_text()
        starts = "exec 3< <("
        self.assertEqual((text.count(starts), re.findall(r"\bdate\b|\bcat\b|\$\((?![<(])", text[:text.index("prompt-unsaved")].split("payload=", 1)[1])), (1, []), "no program before the save")
        hook.write_text(text.replace(starts, "sleep 9; " + starts))  # nothing after the save gets a processor
        self.says(words)
        job = subprocess.Popen(["bash", str(hook)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True,
                               env={**self.env, "CLAUDE_PROJECT_DIR": str(self.project)})
        with self.assertRaises(subprocess.TimeoutExpired):
            job.communicate(json.dumps(self.payload(words)).encode(), timeout=5)  # the host's limit
        os.killpg(job.pid, signal.SIGKILL)
        self.assertEqual(job.communicate()[0], b"")
        kept, = self.saved.iterdir()
        self.assertEqual(json.loads(kept.read_text().split("\n", 3)[3])["prompt"], words)
        hook.write_text(text)
        self.next_pass()
        self.assertEqual((self.orders(), [" ".join(a.split()) for a in self.asks()], self.left()), (["101"], [" ".join(words.split())], []))

    def test_a_program_that_has_not_begun_outlives_a_hook_ended_with_all_its_group(self):
        """He types one order and goes away: nobody else brings it on a server, and at home the clock comes after up to six minutes."""
        script, late = self.there / "bin" / "prompt_hook.py", "from __future__ import annotations\n"
        real = script.read_text()
        script.write_text(real.replace(late, late + "__import__('time').sleep(3 * ('dispatch' in __import__('sys').argv))\n", 1))
        self.says("merge 101")
        job = subprocess.Popen(["bash", str(self.there / "hooks" / "prompt-intake.sh")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True,
                               env={**self.env, "CLAUDE_PROJECT_DIR": str(self.project)})
        with self.assertRaises(subprocess.TimeoutExpired):
            job.communicate(json.dumps(self.payload("merge 101")).encode(), timeout=1)
        os.killpg(job.pid, signal.SIGKILL)
        job.communicate()
        self.settle()
        self.assertEqual((self.orders(), self.asks(), self.left()), (["101"], ["merge 101"], []))

    def test_the_hook_itself_ends_in_time(self):
        self.says("merge 101")
        script = self.there / "bin" / "prompt_hook.py"
        script.write_text(script.read_text().replace("import time\n", "import time\ntime.sleep(8)\n", 1))
        began = time.monotonic()
        self.hook("merge 101")
        self.assertLess(time.monotonic() - began, 5, "the host's limit")
        self.settle()
        self.assertEqual((self.orders(), self.asks(), self.left()), (["101"], ["merge 101"], []))

    def test_a_program_that_dies_after_its_intake_leaves_the_order_to_the_next_prompt(self):
        self.says("merge 101")
        self.hook("merge 101", ended=True, after="obligations.took(kept, 'ledger')\n")
        self.says("add the export button", "s2")
        self.hook("add the export button", "s2")
        self.until(lambda: self.orders() == ["101"] and not self.left())
        self.assertEqual((self.orders(), self.left()), (["101"], []))

    def test_an_order_is_read_without_his_next_message_when_the_refresh_never_gets_to_it(self):
        ledger = self.there / "bin" / "decision_ledger.py"
        real, line = ledger.read_text(), "            root = root_of(payload.get(\"cwd\"))\n            if event in"
        self.assertEqual(real.count(line), 1)
        ledger.write_text(real.replace(line, "            os._exit(9)  # its eight seconds are over\n" + line))
        self.says("merge 101")
        self.hook("merge 101")
        self.settle()
        self.assertEqual((self.orders(), self.left(), list((self.project / ".context/decision-intake").glob("*.json"))), (["101"], [], []))

    def test_a_workers_file_orders_nothing_while_his_own_beside_it_does(self):
        launches = self.there / "state" / "worker-launches"
        launches.mkdir(parents=True)
        (launches / "one.json").write_text(json.dumps(dict(transcripts=[str(self.chat("w1"))])))
        self.lost("merge 102", sid="w1")
        self.lost("merge 101")
        self.says("merge 103", sid="w2")
        self.hook("merge 103", sid="w2", ended=True, AGENT_DELEGATED_WORKER="1")  # the hook keeps nothing of an agent's
        self.next_pass()
        self.assertEqual((self.orders(), self.left()), (["101"], []))

    def test_a_chat_that_is_gone_still_gets_its_row_and_orders_nothing(self):
        self.lost("merge 101")
        self.chat("s1").unlink()
        self.next_pass()
        self.assertEqual((self.orders(), self.asks(), self.left()), ([], ["merge 101"], []))
        self.assertEqual([r["t"] for r in self.rows("decisions") if r.get("t") == "unproven"], ["unproven"])

    def test_words_the_chat_does_not_hold_order_nothing(self):
        """A file nobody typed: whoever wrote it, its words are not in the chat as his."""
        self.says("add the export button")
        self.saved.mkdir(parents=True)
        forged = self.saved / f"{int(time.time()) - 100}-7.json"
        forged.write_text(f"{self.project}\n\n\n" + json.dumps(self.payload("merge 101")))
        self.next_pass()
        self.assertEqual(self.orders(), [])
        self.lost("merge 102")
        self.next_pass()
        self.assertEqual(self.orders(), ["102"])

    def test_two_prompts_in_one_second_both_count(self):
        self.lost("merge 101")
        second = self.lost("merge 102")
        first, = [p for p in self.saved.glob("*.json") if p != second]
        same = self.saved / (first.name.split("-")[0] + "-" + second.name.split("-", 1)[1])
        second.rename(same)
        self.next_pass()
        self.assertEqual((sorted(self.orders()), sorted(self.asks()), self.left()), (["101", "102"], ["merge 101", "merge 102"], []))

    def test_the_file_goes_only_when_both_readers_have_the_message(self):
        kept = self.lost("merge 101")
        payload = dict(self.payload("merge 101"), at=float(kept.name.split("-")[0]), kept=str(kept))
        self.py("import io,json,ask_audit\nask_audit.typed(json.loads(%r))" % json.dumps(payload))  # the ask list first
        self.assertEqual((len(self.asks()), self.orders(), kept.exists()), (1, [], True))
        self.next_pass()
        self.assertEqual((len(self.asks()), self.orders(), self.left()), (1, ["101"], []))
        listing = self.there / "bin" / "ask_audit.py"  # now the ledger first: the hook runs whole, the listing it starts dies
        real = listing.read_text()
        listing.write_text("")
        self.says("merge 102", "s2")
        self.hook("merge 102", "s2")
        self.until(lambda: len(self.orders()) == 2)
        listing.write_text(real)
        self.assertEqual((sorted(self.orders()), len(self.asks())), (["101", "102"], 1))
        self.assertEqual([p.rsplit(".", 1)[1] for p in self.left()], ["fact", "json", "ledger"], "the ask list has not had it yet")
        self.next_pass()
        self.assertEqual((sorted(self.orders()), len(self.asks()), self.left()), (["101", "102"], 2, []))

    def test_an_order_the_ledger_paired_from_the_chat_is_not_logged_twice(self):
        self.lost("merge 101", at=time.time() - 200)
        self.py("import json,decision_ledger\nfrom pathlib import Path\nimport monitoring_only\n"
                "monitoring_only.origin_slug=lambda root: 'acme/shop'\n"
                "print(decision_ledger.pair_orders(Path(%r), json.loads(%r), {'101'}))"
                % (str(self.project), json.dumps(self.payload("merge 101"))))
        self.assertEqual(self.orders(), ["101"])
        self.next_pass()
        self.assertEqual((self.orders(), self.left()), (["101"], []))

    def watch(self, later=0, there=True):
        """One look of bin/ask_audit.py watch, `later` seconds from now; returns every text told so far."""
        out = self.t / "told.jsonl"
        self.py("import json,time,ask_audit\ndef send(root, text):\n    open(%r, 'a').write(json.dumps(text) + chr(10))\n    return %r\n"
                "ask_audit.watch(time.time() + %r, send)" % (str(out if there else self.t / "nobody"), there, later))
        self.settle()
        return [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else []

    def typed(self, words, sid="s1"):
        """A message whose hook ran whole, its readers done."""
        self.says(words, sid)
        self.hook(words, sid)  # on a loaded Mac the script's timer can end even this one; a later pass then has to do
        self.until(lambda: not self.left())

    def watched_since(self, seconds, sid="s1"):
        note = self.there / "state" / "typed-chats" / (sid + ".json")
        row = json.loads(note.read_text())
        note.write_text(json.dumps(dict(row, since=row["since"] - seconds)))

    def test_merge_words_that_leave_no_row_are_told_once(self):
        words = f"merge {self.LINK}101 also does our shop skill need an update too?"
        self.typed(words)
        self.typed("merge 102")
        self.assertEqual(self.orders(), ["102"], "what counts as an order is as before")
        self.assertEqual(self.watch(), [], "younger than five minutes")
        told = self.watch(400)
        self.assertEqual(len(told), 1)
        line, = [row for row in told[0].splitlines() if row.startswith("- ")]
        self.assertRegex(line, r"^- chat s1 \(no terminal, shop\) \d\d \w{3} \d\d:\d\d: merge words with a pull request, and no "
                               r'order row\. Starts: "merge ')
        self.assertEqual(self.watch(800), told)
        self.py("import typed_messages as g\nfor text in (%r, '<hc from=\"t1\">' + %r + '</hc>'):\n    assert g.own_text(text) == ''" % (told[0], told[0]))

    def test_a_queued_message_is_recorded_and_a_late_one_is_told(self):
        self.typed("add the export button")
        self.watched_since(600)
        self.says("add the queued button", at=time.time() - 40, queued=True)  # queued while an agent works: no hook at all
        self.assertEqual(self.watch(), [])
        self.assertIn("add the queued button", self.asks())
        self.assertEqual(self.watch(400), [])
        self.says("add the forgotten button", at=time.time() - 400, queued=True)
        told = self.watch()
        self.assertEqual(len(told), 1)
        self.assertIn("not in the ask list after 5 min", told[0])
        self.assertIn('Starts: "add the forgotten button"', told[0])
        self.assertEqual((self.watch(400), self.asks().count("add the forgotten button")), (told, 1))

    def test_a_message_found_missing_gets_its_own_time_and_no_receipt_of_another(self):
        """The watch behind one message lists another: until 31 Dec 2026 that one got the first one's time, and the first one's file its receipt."""
        self.typed("add the export button")
        self.watched_since(600)
        at = time.time() - 40
        self.says("add the queued button", at=at, queued=True)
        self.typed("merge 101")
        self.assertEqual(sorted(self.asks()), ["add the export button", "add the queued button", "merge 101"])
        when = {r["item"]: r["source_message"]["at"] for r in self.rows("obligations") if r.get("t") == "open" and r.get("part") == 0}
        self.assertLess(abs(when["add the queued button"] - at), 2)

    def test_a_saved_file_younger_than_a_minute_is_no_missing_message(self):
        self.typed("add the export button")
        self.watched_since(600)
        kept = self.lost("add the second button", at=time.time() - 40)
        self.old(kept, 40)
        self.assertEqual((self.watch(), self.asks()), ([], ["add the export button"]), "its reader may still be at work")
        self.old(kept)
        self.watch()
        self.assertEqual((self.watch(), self.asks(), self.left()), ([], ["add the export button", "add the second button"], []))

    def test_a_message_recorded_late_is_told_once_and_kept_while_nobody_listens(self):
        kept = self.lost("add the slow button", at=time.time() - 400)
        kept.rename(self.saved / f"{int(time.time()) - 400}-7.json")
        self.next_pass()
        self.assertEqual(self.watch(there=False), [], "no Orchestrator: it waits")
        told = self.watch()
        self.assertEqual(len(told), 1)
        self.assertIn("in the ask list only after 7 min", told[0])
        self.assertEqual((self.watch(400), sorted(p.name for p in self.saved.iterdir())), (told, []))

    def test_a_failed_save_is_told(self):
        self.saved.parent.mkdir(parents=True)
        self.saved.write_text("")  # a file where the folder of saved messages belongs: every save fails
        self.says("add the export button")
        self.hook("add the export button", HC_TERMINAL_ID="t4")
        self.settle()  # the prompt's own background look is over: it may have read the mark already, and holds its line until one can send it
        told = self.watch()
        self.assertEqual(len(told), 1)
        self.assertIn("terminal t4: a message of his could not be saved", told[0])
        self.assertEqual(self.watch(), told)
        sent = self.t / "sent"  # with no sender of the test's own it goes the way an overdue row goes, to the Orchestrator
        (self.there / "bin" / "supervisor.py").write_text(
            "def overdue_send(root, text, target=None):\n    open(%r, 'a').write(str(root) + chr(10) + text + chr(10))\n    return True\n" % str(sent))
        (self.there / "state" / "prompt-unsaved-1-2-t5").write_text("")
        self.py("import ask_audit\nask_audit.watch()")
        root, first, *_ = sent.read_text().splitlines()
        self.assertEqual((Path(root), first[:19]), (self.there, "[from typed watch] "))

    def test_the_count_names_each_late_and_missing_message(self):
        home = self.t / ".claude" / "projects" / "".join(c if c.isalnum() else "-" for c in str(self.project))
        home.mkdir(parents=True)
        self.chats = home
        now = time.time()
        self.says("add the first button", at=now - 3000)
        self.says("add the late button", at=now - 2000)
        self.says("add the lost button", at=now - 1000, queued=True)
        self.says('<hc from="t4">add the agent button</hc>', at=now - 900)
        self.says("add the program button", at=now - 800, entrypoint="sdk-cli", promptSource="sdk", origin={})
        self.says('<pasted_content id="1">add the dictated button</pasted_content>', at=now - 700)
        for words, ago, took in (("add the first button", 3000, 2), ("add the late button", 2000, 900)):
            self.py("import obligations\nobligations.write_message(%r, 's1', %r, %r)" % (str(self.project), now - ago, words),
                    OBLIGATIONS_NOW=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ago + took)))
        said = self.py("import ask_audit\nsys.exit(ask_audit.main(['count', '--since', %r, '--folder', %r]))"
                       % (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 4000)), str(self.project)))
        lines = said.strip().splitlines()
        self.assertIn("typed 3, recorded 2, late 1, missing 1, younger than 5 min 0", lines[0])
        self.assertIn("not counted: 1, of them missing 1", lines[2])
        self.assertEqual([(line.split()[0], line.split('"')[1]) for line in lines[3:]], [("late", "add the late button"), ("missing", "add the lost button")])
        shared = ("import ask_audit, record_sync\nfrom pathlib import Path\nrecord_sync.is_shared = lambda root: True\n"
                  "record_sync.known = lambda root: ('p', 'n')\nrecord_sync.db.login_for = lambda *a: 'x'\nrecord_sync.held = lambda *a: []\n"
                  "record_sync.unsent = lambda *a: []\n%s\n"
                  "print(ask_audit.count_lines(0, ask_audit.count(%r, [%r])))")
        answers = "record_sync.db.query = lambda *a: Path(%r).read_text().splitlines()" % str(self.project / ".context" / "obligations.jsonl")
        silent = "def none(*a):\n    raise record_sync.db.Away('down')\nrecord_sync.db.query = none"
        read = self.py(shared % (answers, now - 4000, str(self.project)))
        self.assertIn("recorded 2, late 1, missing 1", read)
        self.assertIn("of the recorded: 0 on this Mac only", read)
        self.assertIn("database not read for shop", self.py(shared % (silent, now - 4000, str(self.project))))
        self.chats = home  # he resumes the chat: a copy under a new id, and the rows stand under the first one
        (home / "s0.jsonl").write_text((home / "s1.jsonl").read_text().replace('"sessionId":"s1"', '"sessionId":"s0"'))
        asked = "import ask_audit\nsys.exit(ask_audit.main(['count', '--since', %r, %r, %r]))"
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 4000))
        for flag, where, why in (("--folder", self.project, "one message in two copies is counted once"),
                                 ("--chat", home / "s0.jsonl", "the copy alone: its rows stand under the first chat's id")):
            said = self.py(asked % (since, flag, str(where)))
            self.assertIn("typed 3, recorded 2, late 1, missing 1", said, why)

    def refused(self):
        return [r for r in self.rows("decisions") if r.get("t") == "unproven"]

    def pairs(self, newest, sid="s1"):
        """What the next hook's catch-up logs from the chat (bin/decision_ledger.py pair_orders)."""
        self.py("import json,decision_ledger\nfrom pathlib import Path\nimport monitoring_only\n"
                "monitoring_only.origin_slug=lambda root: 'acme/shop'\n"
                "decision_ledger.pair_orders(Path(%r), json.loads(%r), {'101'})" % (str(self.project), json.dumps(self.payload(newest, sid))))

    def test_an_order_read_back_counts_though_he_typed_more_after_it(self):
        self.lost("merge 101")
        self.says("wait, is the table in the right order?")
        self.next_pass()
        self.says("merge #101", "s2", at=time.time() - 200, queued=True)
        self.says("add the export button", "s2", at=time.time() - 190)
        self.pairs("add the export button", "s2")
        self.assertEqual((self.orders(), self.refused(), self.left()), (["101"], [], []))

    def test_a_recovered_mixed_message_orders_only_what_he_orders(self):
        self.says("merge #101 but leave #102 alone", "s2", at=time.time() - 200, queued=True)
        self.pairs("carry on", "s2")
        self.assertEqual(self.orders(), ["101"])
        self.lost("merge #101 and hold #102")
        self.next_pass()
        self.assertEqual(set(self.orders()), {"101"})

    def test_the_bare_link_after_an_order_is_its_second_half_not_a_later_word(self):
        self.lost("merge when ready v")
        self.says(self.LINK + "101")
        self.next_pass()
        self.pairs(self.LINK + "101")
        self.assertEqual((self.orders(), [r for r in self.refused() if r.get("held")]), (["101"], []))

    def test_an_order_read_back_after_five_minutes_goes_past_the_lead(self):
        self.lost("merge 101", at=time.time() - 400)
        self.next_pass()
        self.assertEqual((self.orders(), [r["reason"] for r in self.refused()]), ([], ["it was read back more than 5 min after he typed it"]))
        self.py("import json,decision_ledger\nfrom pathlib import Path\nimport monitoring_only\n"
                "monitoring_only.origin_slug=lambda root: 'acme/shop'\n"
                "decision_ledger.pair_orders(Path(%r), json.loads(%r), {'101'})" % (str(self.project), json.dumps(self.payload("x"))))
        self.assertEqual(self.orders(), [], "nor does the pairing from the chat log what is held for the lead")

    def test_a_row_the_chat_writes_after_the_hook_still_proves_the_order(self):
        self.hook("merge 101", ended=True)
        later = threading.Timer(5, self.says, ["merge 101"])
        later.start()
        self.addCleanup(later.join)
        self.next_pass()
        self.assertEqual((self.orders(), self.refused()), (["101"], []))

    def test_an_order_refused_as_unproven_stays_in_the_alarm(self):
        kept = self.lost("merge #101 when you can")
        self.chat("s1").rename(self.t / "not-yet")
        self.next_pass()
        self.assertEqual((self.orders(), len(self.refused())), ([], 1))
        (self.t / "not-yet").rename(self.chat("s1"))  # the chat's row comes at last
        told = self.watch(400)
        self.assertEqual(len(told), 1, kept.name)
        self.assertIn("no order row", told[0])

    def test_words_the_chat_does_not_hold_order_nothing_through_a_later_answer(self):
        for words in ("merge #101 when you can", "merge #101 but not today"):
            self.lost(words)
            self.chat("s1").rename(self.t / "not-yet")
            self.next_pass()
            (self.t / "not-yet").rename(self.chat("s1"))
            self.next_pass()
            self.assertEqual(self.orders(), [], words)

    def test_a_file_that_does_not_read_is_told_once_and_set_aside(self):
        self.saved.mkdir(parents=True)
        at = int(time.time()) - 400
        for name, text in ((f"{at}-1.json", ""), (f"{at}-2.json", f"{self.project}\n\n\n{{\"prompt\": \"mer")):
            (self.saved / name).write_text(text)
            os.utime(self.saved / name, (at, at))
        self.py("import obligations\nobligations.left_prompts()")
        told = self.watch()
        self.assertEqual(len(told), 1)
        self.assertEqual(told[0].count("a saved message cannot be read"), 2)
        self.assertEqual((self.watch(400), sorted(p.name for p in self.saved.iterdir())), (told, [f"{at}-1.json.broken", f"{at}-2.json.broken"]))

    def chat_home(self):
        """The chats where Claude Code keeps them, so the watch can look at every one of them."""
        self.chats = self.t / ".claude" / "projects" / "".join(c if c.isalnum() else "-" for c in str(self.project))
        self.chats.mkdir(parents=True)

    def test_a_send_from_a_chat_the_watch_does_not_follow_is_not_his(self):
        self.chat_home()
        self.typed("add the export button")
        self.watched_since(600)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
        call = dict(type="tool_use", name="Bash", input=dict(command="hc send t4 'add the other button'"))
        self.chat("w9").write_text(json.dumps(dict(type="assistant", timestamp=stamp, cwd=str(self.project), message=dict(content=[call])),
                                              separators=(",", ":")) + "\n")
        self.says("add the other button", at=time.time() - 40, queued=True)
        told = self.watch()
        self.assertNotIn("add the other button", self.asks())
        self.assertEqual(len(told), 1)
        self.assertIn('another chat sent these words, so they are not listed as his. Starts: "add the other button"', told[0])
        self.assertEqual(self.watch(400), told)

    def test_a_resumed_chats_copy_is_no_second_message(self):
        self.typed("add the export button")
        for copy, later in (("s2", 0), ("s3", 400)):
            if later:
                self.assertEqual(self.watch(later), [], "the first copy")
            self.chat(copy).write_text(self.chat("s1").read_text().replace('"sessionId":"s1"', f'"sessionId":"{copy}"'))
            self.typed(f"add the {copy} button", copy)
            self.watched_since(600, copy)
        self.assertEqual(self.watch(800), [])
        self.assertEqual(self.asks().count("add the export button"), 1)

    def test_with_the_folder_gone_only_a_named_side_gets_his_words(self):
        self.saved.mkdir(parents=True)
        (self.there / "identity.local.json").write_text(json.dumps(dict(profiles=dict(
            personal=dict(owner=True), work={"class": "work", "match": [str(self.t / "gone-work")]}))))
        at = int(time.time()) - 400
        for pid, folder in ((1, self.t / "gone-work" / "shop"), (2, self.t / "gone-else")):
            late = self.saved / f"{at + pid}-{pid}.late"
            late.write_text(f"{folder}\n\n\n" + json.dumps(dict(self.payload(f"add secret button {pid}"), cwd=str(folder))))
        out = self.t / "sent.jsonl"
        self.py("import json,ask_audit\ndef send(root, text, *to):\n    open(%r, 'a').write(json.dumps([str(root), text, list(to)]) + chr(10))\n"
                "    return True\nask_audit.watch(None, send)" % str(out))
        sent = {tuple(to): (root, text) for root, text, to in (json.loads(line) for line in out.read_text().splitlines())}
        self.assertEqual(sorted(sent), [(), ("work",)])
        self.assertIn('Starts: "add secret button 1"', sent["work",][1])
        self.assertNotIn("secret", sent[()][1])
        self.assertNotIn("gone-else", sent[()][1])
        self.assertIn("folder unknown", sent[()][1])

    def test_many_prompts_on_a_busy_machine_are_all_recorded(self):
        """Two processes keep the processor busy for under a minute; what the hook had no time for goes on behind it."""
        busy = [subprocess.Popen(["/usr/bin/python3", "-c", "import time\nend = time.time() + 40\nwhile time.time() < end: pass"]) for _ in range(2)]
        try:
            for n in range(101, 109):
                self.says(f"merge {n}")
                self.hook(f"merge {n}")
            cut = len(list(self.saved.glob("*.json")))
        finally:
            for job in busy:
                job.kill()
                job.wait()
        self.settle()
        end = time.monotonic() + 240
        while (len(self.asks()), len(self.orders())) != (8, 8) and time.monotonic() < end:
            self.next_pass()
        print(f"load run: 8 typed, {len(self.asks())} in the ask list, {len(self.orders())} orders, {cut} still held a saved file when the typing ended")
        self.assertEqual((sorted(self.orders()), len(self.asks()), self.left()), ([str(n) for n in range(101, 109)], 8, []))


def in_parts(parts=3):
    """The cases mostly wait, each in a folder of its own, so they run in parts at once: in a row they took nine of the ten minutes they have."""
    every = [f"TypedNeverLost.{name}" for name in unittest.defaultTestLoader.getTestCaseNames(TypedNeverLost)]
    with ThreadPoolExecutor(parts) as pool:
        done = list(pool.map(lambda n: subprocess.run([sys.executable, __file__, *every[n::parts]], capture_output=True, text=True), range(parts)))
    for part in sorted(done, key=lambda d: d.returncode != 0):  # a failure last: the contract prints the end
        sys.stderr.write(part.stderr)
    return int(any(part.returncode for part in done))


if __name__ == "__main__":
    sys.exit(unittest.main() if sys.argv[1:] else in_parts())
