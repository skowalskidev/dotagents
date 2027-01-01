#!/usr/bin/env python3
"""hooks/bash-guards.py: every guard keeps its own say, whatever happens to the others, and nothing it says is lost."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("bash_guards", HERE / "bash-guards.py")
bg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bg)
sys.path.insert(0, str(HERE.parent / "bin"))
import config_events  # noqa: E402

DENY = 'print(json.dumps({"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny",' \
       '"permissionDecisionReason":"%s"}}))'
SAY = 'print(json.dumps({"hookSpecificOutput":{"hookEventName":"PreToolUse",%s}}))'


class Runner(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="bash guards ")  # with a space, as a home folder may have
        self.addCleanup(folder.cleanup)
        self.addCleanup(bg.signal.alarm, 0)  # main() called in here leaves its own end time running, which ended this file on a full machine
        self.dir = Path(folder.name).resolve()
        (self.dir / "hooks").mkdir()
        self.state = self.dir / "state"
        self.state.mkdir()

    def guard(self, name, body, limit=20, args="", head="#!/usr/bin/env python3\nimport json, os, sys, time\n"):
        path = self.dir / "hooks" / name
        path.write_text(head + body + "\n")
        path.chmod(0o755)
        return dict(type="command", command=f"'{path}' {args}".strip(), timeout=limit)

    def ask(self, *handlers, tool_input=None, way=None):
        given = {"command": "ls"} if tool_input is None else tool_input
        raw = json.dumps(dict(session_id="s", tool_name="Bash", tool_input=given)).encode()
        self.runs = (way or bg.run_forked)(list(handlers), raw)
        return bg.combine(self.runs, given)

    def test_a_guard_taken_out_does_not_run_and_a_hard_stop_always_does(self):
        out = self.state / "guards-out.json"
        soft, hard = (dict(command=f"$HOME/.agents/hooks/{n}.py", timeout=5) for n in ("soft", "hard"))
        hard["hard_stop"] = "lost data"
        with patch.object(bg, "OUT", out):
            self.assertEqual(bg.in_use([soft, hard]), [soft, hard], "no file takes nothing out")
            out.write_text(json.dumps({"hooks/soft.py": {}, "hooks/hard.py": {}}))
            self.assertEqual(bg.in_use([soft, hard]), [hard])
            for broken in ("{", "7", "null"):
                out.write_text(broken)
                self.assertEqual(bg.in_use([soft, hard]), [soft, hard], broken)

    def test_a_crash_a_hang_and_a_missing_guard_leave_the_refusal_standing(self):
        handlers = (self.guard("crash.py", "raise KeyError('x')"), self.guard("hang.py", "time.sleep(60)", limit=0.5),
                    dict(type="command", command=f"'{self.dir}/hooks/gone.py'", timeout=5),
                    self.guard("exits.py", "os._exit(7)"), self.guard("no.py", DENY % "not that one"))
        for way in (bg.run_forked, bg.run_apart):
            began = time.monotonic()
            answer = self.ask(*handlers, way=way)
            self.assertLess(time.monotonic() - began, 40)
            self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny", way)
            self.assertEqual(answer["hookSpecificOutput"]["permissionDecisionReason"], "not that one\n[hooks/no.py]")
            self.assertIsNone(self.runs[1]["rc"])
            self.assertNotIn(0, [r["rc"] for r in self.runs[:4]])

    def test_the_strongest_answer_wins_and_every_reason_of_it_is_told(self):
        allow = self.guard("a.py", SAY % '"permissionDecision":"allow","permissionDecisionReason":"fine"')
        ask = self.guard("b.py", SAY % '"permissionDecision":"ask","permissionDecisionReason":"sure?"')
        block = self.guard("d.py", "print('stop here', file=sys.stderr); sys.exit(2)")
        self.assertEqual(self.ask(allow, ask)["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(self.ask(allow)["hookSpecificOutput"]["permissionDecision"], "allow")
        out = self.ask(allow, ask, self.guard("c.py", DENY % "first"), block)["hookSpecificOutput"]
        self.assertEqual((out["permissionDecision"], out["permissionDecisionReason"]), ("deny", "first\n[hooks/c.py]\n\nstop here\n[hooks/d.py]"))

    def test_notes_are_kept_and_two_repairs_meet_in_one_input(self):
        given = {"command": "pgrep -fl x", "timeout": 5, "description": "d"}
        one = self.guard("one.py", SAY % '"updatedInput":{"command":"pgrep -f x","timeout":5,"description":"d"},'
                                         '"additionalContext":"narrowed"')
        two = self.guard("two.py", SAY % '"updatedInput":{"command":"pgrep -fl x","timeout":900,"description":"d"},'
                                         '"additionalContext":"longer"')
        out = self.ask(one, two, tool_input=given)["hookSpecificOutput"]
        self.assertEqual(out["updatedInput"], {"command": "pgrep -f x", "timeout": 900, "description": "d"})
        self.assertEqual(out["additionalContext"], "narrowed\n\nlonger")
        self.assertNotIn("permissionDecision", out)  # a repair never skips the normal permission question
        refused = self.ask(one, self.guard("no.py", DENY % "no"), tool_input=given)["hookSpecificOutput"]
        self.assertNotIn("updatedInput", refused)

    def test_a_simulator_step_is_moved_or_says_why_it_stays_and_no_answer_gets_weaker(self):
        sys.path.insert(0, str(HERE.parent / "bin"))
        import run_there

        def said(answer, *guards, command="xcrun simctl boot x", **more):
            payload = dict(session_id="abc-1", tool_name="Bash", cwd="/", tool_input=dict(command=command, **more))
            with patch.object(run_there, "sim_step", side_effect=answer if isinstance(answer, Exception) else None, return_value=answer) as asked:
                got = bg.to_the_phone_mac(self.ask(*guards, tool_input=payload["tool_input"]) if guards else {}, payload)
            return got.get("hookSpecificOutput"), asked.called
        with patch.dict(os.environ):
            os.environ.pop("LOCAL_CAPACITY_RUN_ROOT", None)
            moved, _ = said(("there 'x'", ""))
            self.assertEqual((moved["updatedInput"], "permissionDecision" in moved), ({"command": "there 'x'", "timeout": 420000}, False))
            stays, _ = said((None, "phone-mac: does not answer"))
            self.assertEqual(stays, {"hookEventName": "PreToolUse", "additionalContext": "This simulator step runs on this Mac: phone-mac: does not answer"})
            self.assertEqual(said((None, ""))[0], None)
            fault = said(OSError("no"))[0]
            self.assertEqual(("updatedInput" in fault, "could not be asked (OSError: no)" in fault["additionalContext"]), (False, True), "a fault never stops the step, and is said")
            self.assertEqual(said(("there", ""), command="ls -la")[1], False, "another command asks nobody")
            denied, asked = said(("there", ""), self.guard("one.py", DENY % "no"))
            self.assertEqual((denied["permissionDecision"], asked), ("deny", False))

    def test_a_heavy_step_goes_through_the_gate_and_no_answer_gets_weaker(self):
        def said(command, *guards, **more):
            payload = dict(session_id="abc-1", tool_name="Bash", tool_input=dict(command=command, description="d", **more))
            return bg.through_the_gate(self.ask(*guards, tool_input=payload["tool_input"]) if guards else {}, payload)
        with patch.object(bg, "ROOT", self.dir), patch.dict(os.environ), patch.object(sys, "path", [str(HERE.parent / "bin"), *sys.path]):
            os.environ.pop("LOCAL_CAPACITY_RUN_ROOT", None)
            (self.dir / "state/local-capacity").mkdir(parents=True)
            got = said("cd x && npx tsc 2>&1 | tail -3")["hookSpecificOutput"]
            self.assertEqual(got, {"hookEventName": "PreToolUse", "updatedInput": {"description": "d", "timeout": 420000, "command":
                             "cd x && python3 ~/.agents/bin/local-capacity.py run --owner abc-1 -- npx tsc 2>&1 | tail -3"}})
            self.assertEqual([said("npx tsc", timeout=t)["hookSpecificOutput"]["updatedInput"]["timeout"] for t in (60000, 500000, 900000)], [360000, 600000, 900000])
            self.assertNotIn("timeout", said("npx tsc", run_in_background=True)["hookSpecificOutput"]["updatedInput"])
            for body, want in ((DENY % "no", "deny"), (SAY % '"permissionDecision":"ask","permissionDecisionReason":"sure?"', "ask")):
                answer = said("npx tsc", self.guard("one.py", body))["hookSpecificOutput"]
                self.assertEqual((answer["permissionDecision"], "updatedInput" in answer), (want, False))
            other = said("npx tsc", self.guard("two.py", SAY % '"updatedInput":{"command":"npx tsc -p b","description":"d"}'))["hookSpecificOutput"]
            self.assertEqual(other["updatedInput"]["command"], "npx tsc -p b")
            self.assertEqual((said("ls"), said("npx vitest run a.test.ts")), ({}, {}))
            row, = map(json.loads, (self.dir / "state/local-capacity/telemetry.jsonl").read_text().splitlines())
            self.assertEqual((row["event"], row["kind"], row["why"], "vitest" in json.dumps(row)), ("ungated", "unit-test", "few files", False))
            slot = self.dir / "state/local-capacity/lease-3.json"
            gone = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True).stdout
            for lease, stays in ((dict(owner="abc-1", pid=os.getpid()), True), (dict(owner="other", pid=os.getpid()), False), (dict(owner="abc-1", pid=int(gone)), False),
                                 ({}, False), (dict(pid=os.getpid()), False), ("cut {", False)):
                slot.write_text(lease if isinstance(lease, str) else json.dumps(lease))
                self.assertEqual(said("npx tsc") == {}, stays, lease)   # 31 Dec 2026: two steps waited 300 s each for their own chat's slot and never ran
            rows = [json.loads(line) for line in (self.dir / "state/local-capacity/telemetry.jsonl").read_text().splitlines()]
            self.assertEqual([(r["kind"], r["why"]) for r in rows[1:]], [("types", "its chat has a step running")])
            os.environ["LOCAL_CAPACITY_RUN_ROOT"] = "/x"
            self.assertEqual(said("npx tsc"), {}, "a step inside a step has its place already")

    def test_a_guard_runs_as_the_program_it_is(self):
        (self.dir / "hooks" / "beside.py").write_text("NAME = 'beside'\n")
        body = ("import beside\nfrom dataclasses import dataclass\n@dataclass\nclass A:\n    x: int = 1\n"
                "if __name__ == '__main__':\n    p = json.load(sys.stdin)\n"
                "    print(json.dumps([sys.argv[1:], p['tool_input'], beside.NAME, os.path.basename(__file__), os.getcwd(),"
                " sys.modules['__main__'].A().x]))\n    sys.exit(main() if 'main' in globals() else None)")
        self.ask(self.guard("me.py", body, args="hook 'two words'"))
        self.assertEqual(json.loads(self.runs[0]["out"]),
                         [["hook", "two words"], {"command": "ls"}, "beside", "me.py", os.getcwd(), 1])
        self.assertEqual(self.runs[0]["rc"], 0)
        shell = self.guard("shell.sh", 'read -r x; echo "$1 $x"; exit 2', head="#!/bin/bash\n", args="arg")
        self.ask(shell)
        self.assertTrue(self.runs[0]["out"].startswith('arg {"session_id"'))
        self.assertEqual(self.runs[0]["rc"], 2)

    def test_a_guard_with_words_of_its_own_is_started_for_them_and_judges_the_same(self):
        """30 Dec 2026: in a forked copy on a Mac each reading of the local time took 1 ms and more, so every merge was "too slow"."""
        body = ("own = 'unittest' not in sys.modules  # a copy keeps what this test loaded\nassert __name__ == '__main__' and sys.argv[1:] == ['one', 'two words']\n"
                "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny', 'permissionDecisionReason': "
                "f\"{'own' if own else 'copy'} {json.load(sys.stdin)['tool_input']['command']}\"}}))")
        guard = {**self.guard("m.py", body, args="one 'two words'"), "own_start": "merge|graphql"}

        def said(command, handler=guard):
            return self.ask(handler, tool_input={"command": command})["hookSpecificOutput"]["permissionDecisionReason"].split("\n")[0]
        self.assertEqual(said("ls"), "copy ls", "every other command is spared the start")
        for command in ("gh pr merge 7", "gh api GraphQL", "echo 'a\nb'; gh pr Merge 7 \u00e9"):
            self.assertEqual(said(command), f"own {command}".split("\n")[0])
        self.assertEqual(said("gh pr merge 7", {k: v for k, v in guard.items() if k != "own_start"}), "copy gh pr merge 7")
        with patch.object(bg.sys, "executable", str(self.dir / "gone")):
            self.assertEqual(said("gh pr merge 7"), "copy gh pr merge 7", "a start that fails never loses the refusal")

    def test_a_started_guard_past_its_time_is_stopped_with_what_it_started(self):
        mark = self.dir / "lives"
        below = f"import time; time.sleep(2); open({str(mark)!r}, 'w')"
        body = f"import subprocess\nsubprocess.Popen([sys.executable, '-c', {below!r}])\ntime.sleep(60)"
        began = time.monotonic()
        self.ask({**self.guard("h.py", body, limit=1), "own_start": "merge"}, tool_input={"command": "gh pr merge 7"})
        self.assertIsNone(self.runs[0]["rc"])
        self.assertLess(time.monotonic() - began, 10)
        time.sleep(2.5)
        self.assertFalse(mark.exists())

    def test_guards_do_not_see_each_other(self):
        first = self.guard("first.py", "import json as j; j.dumps = None; os.environ['LEAK'] = '1'; os.chdir('/')")
        second = self.guard("second.py", "time.sleep(.2); print(json.dumps([os.environ.get('LEAK'), os.getcwd()]))")
        here = os.getcwd()
        self.ask(first, second)
        self.assertEqual(json.loads(self.runs[1]["out"]), [None, here])
        self.assertEqual(os.getcwd(), here)

    def test_a_program_a_guard_starts_in_the_background_holds_nobody_up(self):
        body = ("import subprocess\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(40)'], start_new_session=True)\n"
                + DENY % "quick")
        began = time.monotonic()
        answer = self.ask(self.guard("starts.py", body))
        self.assertLess(time.monotonic() - began, 20)
        self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_guard_past_its_time_is_stopped_with_what_it_started(self):
        mark = self.dir / "late"
        late = f"import time; time.sleep(1.2); open({str(mark)!r}, 'w')"
        body = f"import subprocess\nsubprocess.run([sys.executable, '-c', {late!r}])"
        self.ask(self.guard("slow.py", body, limit=0.4))
        self.assertIsNone(self.runs[0]["rc"])
        time.sleep(1.5)
        self.assertFalse(mark.exists())

    def test_a_long_answer_arrives_whole(self):
        answer = self.ask(self.guard("long.py", DENY.replace('"%s"', "'y' * 300000")))
        self.assertEqual(len(answer["hookSpecificOutput"]["permissionDecisionReason"].replace("\n[hooks/long.py]", "")), 300000)

    def test_a_broken_runner_starts_every_guard_the_old_way(self):
        log = self.dir / "log"
        first = f"time.sleep(.5); open({str(log)!r}, 'a').write('x')\n" + DENY % "still here"
        handlers, real = [self.guard("no.py", first), self.guard("ok.py", "")], os.fork
        calls = []

        def second_fails():
            calls.append(1)
            if len(calls) == 2:
                raise BlockingIOError("no more processes")
            return real()
        payload = json.dumps(dict(session_id="s", tool_input={"command": "ls"})).encode()
        with patch.object(bg, "catalog", return_value=handlers), patch.object(bg.os, "fork", second_fails), \
                patch.dict(os.environ, HOME=str(self.dir)), patch.object(bg.sys, "stdin") as given, \
                patch("builtins.print") as said:
            given.buffer.read.return_value = payload
            self.assertEqual(bg.main(), 0)
        self.assertIn("still here", said.call_args[0][0])
        time.sleep(0.8)
        self.assertEqual(log.read_text(), "x", "a guard ran to its end twice")

    def test_a_failed_guard_stops_a_codex_command_and_not_a_claude_one(self):
        payload = json.dumps(dict(session_id="s", tool_input={"command": "ls"})).encode()
        for handlers, strict, want in (([self.guard("crash.py", "raise KeyError('x')"), self.guard("ok.py", "")], "1", 3),
                                       ([self.guard("hang.py", "time.sleep(9)", limit=0.3)], "1", 3),
                                       ([self.guard("ok.py", "")], "1", 0),
                                       ([self.guard("crash.py", "raise KeyError('x')")], "", 0)):
            with patch.object(bg, "catalog", return_value=handlers), patch.object(bg.sys, "stdin") as given, \
                    patch.dict(os.environ, HOME=str(self.dir), AGENT_BASH_GUARDS_STRICT=strict), patch("builtins.print"):
                given.buffer.read.return_value = payload
                self.assertEqual(bg.main(), want, (handlers, strict))

    def test_a_failed_guard_is_written_down_and_so_is_its_repair(self):
        broken, slow = self.guard("crash.py", "raise KeyError('x')"), self.guard("slow.py", "time.sleep(9)", limit=0.3)
        self.ask(broken, slow, self.guard("ok.py", ""))
        bg.note_failures(self.runs, "s1", self.state)
        rows = config_events.guard_events("hook_error", 0, self.state)
        self.assertEqual([(r["component"], r["outcome"], r["session_id"]) for r in rows],
                         [("hooks/crash.py", "error", "s1"), ("hooks/slow.py", "timed_out", "s1")])
        self.assertIn("KeyError", rows[0]["reason"])
        self.assertIn("timeout 300 ms", rows[1]["reason"])
        self.ask(self.guard("crash.py", ""))
        bg.note_failures(self.runs, "s2", self.state)
        bg.note_failures(self.runs, "s2", self.state)
        self.assertEqual([r["component"] for r in config_events.guard_events("hook_ok", 0, self.state)], ["hooks/crash.py"])
        self.assertIn("hooks/crash.py\0PreToolUse", config_events.hook_ok(self.state))


GOOD = 17  # the guards beside the faulty one


def temp_folders(home):
    """TMPDIR as it can be: missing, without write rights, not set."""
    closed = home / "closed"
    closed.mkdir(mode=0o500)
    return [str(home / "gone"), str(closed), ""]


class FaultyGuards(unittest.TestCase):
    """One planted faulty guard among good ones, each time through the real entry, hooks/bash-guards.sh."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="faulty guards ")
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.root = self.home / ".agents"
        self.log = self.root / "state/config-events/bash-guards.jsonl"
        for part in ("hooks", "contracts"):
            (self.root / part).mkdir(parents=True)
        for name in ("bash-guards.sh", "bash-guards.py"):
            shutil.copy(HERE / name, self.root / "hooks" / name)

    def ask(self, faulty="", limit=2, last=DENY % "the last one refuses", strict="", **env):
        """The faulty guard runs first, the refusing one last, and each good one leaves a mark that it answered."""
        head = "#!/usr/bin/env python3\nimport builtins, json, os, signal, sys, time\n"
        mark = f"open({str(self.home)!r} + '/ran-' + os.path.basename(__file__), 'w').write(json.dumps(" \
               "[os.getcwd(), os.environ.get('LEAK'), hasattr(builtins, 'LEAK'), '/leak' in sys.path, json.loads(sys.stdin.read())['session_id']]))\n"
        bodies = [("faulty.py", faulty, limit)] + [(f"g{k:02}.py", mark + (last if k == GOOD - 1 else ""), 20) for k in range(GOOD)]
        for name, body, _ in bodies:
            (self.root / "hooks" / name).write_text(head + body + "\n")
            (self.root / "hooks" / name).chmod(0o755)
        (self.root / "contracts/bash_guards.json").write_text(json.dumps({"handlers": [
            dict(type="command", command=f"$HOME/.agents/hooks/{name}", timeout=t) for name, _, t in bodies]}, indent=2) + "\n")
        for old in self.home.glob("ran-*"):
            old.unlink()
        began = time.monotonic()
        self.done = subprocess.run([str(self.root / "hooks/bash-guards.sh")], input=json.dumps(dict(session_id="s", tool_input={"command": "ls"})),
                                   text=True, capture_output=True, cwd=self.home, timeout=85,
                                   env={**os.environ, "HOME": str(self.home), "AGENT_BASH_GUARDS_STRICT": strict, **env})
        self.took = time.monotonic() - began
        self.saw = [json.loads(p.read_text()) for p in sorted(self.home.glob("ran-*"))]
        return json.loads(self.done.stdout or "{}").get("hookSpecificOutput", {})

    def rows(self):
        return [(r["component"], r["outcome"]) for r in map(json.loads, self.log.read_text().splitlines()) if r["kind"] == "hook_error"]

    def still_refused(self, out):
        self.assertEqual((len(self.saw), out.get("permissionDecision")), (GOOD, "deny"), self.done)
        self.assertIn("the last one refuses", out["permissionDecisionReason"])
        self.assertIn("hooks/g16.py", out["permissionDecisionReason"])

    def test_1_a_guard_that_hangs_loses_only_its_own_say(self):
        for hang in ("time.sleep(60)", "signal.signal(signal.SIGTERM, signal.SIG_IGN)\nwhile True: pass"):
            self.still_refused(self.ask(hang, limit=1))
            self.assertLess(self.took, 30)
            self.assertEqual(self.rows()[-1], ("hooks/faulty.py", "timed_out"))

    def test_1_the_runner_ends_before_the_hook_limit(self):
        limit = next(h["timeout"] for g in json.loads((HERE.parent / "settings.json").read_text())["hooks"]["PreToolUse"] for h in g["hooks"]
                     if h["command"].endswith("bash-guards.sh"))
        self.assertLessEqual(max(h["timeout"] for h in bg.catalog()) + 5, bg.ENDS_AFTER)
        self.assertLess(bg.ENDS_AFTER + 15, limit)  # 15: what each guard gets when bash-guards.sh asks it itself
        runner = self.root / "hooks/bash-guards.py"
        runner.write_text(runner.read_text().replace("ENDS_AFTER = 70", "ENDS_AFTER = 1").replace("    waiting = list(runs)\n", "    time.sleep(60)\n"))
        late = self.home / "late"
        self.still_refused(self.ask(f"time.sleep(9); open({str(late)!r}, 'w')", limit=1))
        self.assertLess(self.took, 40)
        self.assertEqual(self.rows(), [("hooks/bash-guards.py", "error")])
        time.sleep(max(0, 10.5 - self.took))
        self.assertFalse(late.exists(), "a guard ran on after the runner was gone")

    def test_2_a_crash_an_exit_and_no_memory_lose_only_their_own_say(self):
        for fault in ("raise KeyError('x')", "sys.exit(1)", "sys.exit('text')", "os._exit(9)", "raise MemoryError", "raise KeyboardInterrupt",
                      "os.kill(os.getpid(), signal.SIGKILL)", "this does not compile"):
            self.still_refused(self.ask(fault, limit=20))
            self.assertEqual(self.rows()[-1], ("hooks/faulty.py", "error"), fault)

    def test_3_a_runner_that_is_missing_or_broken_or_killed_checks_the_command_all_the_same(self):
        runner = self.root / "hooks/bash-guards.py"
        whole = runner.read_text()
        for text in (None, "#!/usr/bin/env python3\nnot python", "#!/no/such/python\n", "", "#!/usr/bin/env python3\nimport os\nos.kill(os.getpid(), 9)",
                     "#!/usr/bin/env python3\nprint('half an ans')\nraise SystemExit(1)"):
            runner.unlink(missing_ok=True)
            if text is not None:
                runner.write_text(text)
                runner.chmod(0o755)
            before = len(self.rows()) if self.log.exists() else 0
            self.still_refused(self.ask("raise KeyError('x')"))
            self.assertEqual(self.rows()[before:], [("hooks/bash-guards.py", "error")], text)
        told = self.ask("", last="")
        self.assertNotIn("permissionDecision", told)
        self.assertIn("Repair the runner first", told["additionalContext"])
        self.assertEqual(self.done.returncode, 0)
        self.ask("raise KeyError('x')", last="", strict="1")
        self.assertEqual(self.done.returncode, 1, "Codex stops a command when a guard failed")
        runner.write_text(whole)
        self.ask("", last="")
        self.assertIn('"kind": "hook_ok", "component": "hooks/bash-guards.py"', self.log.read_text())

    def test_3_a_temp_folder_that_cannot_be_written_switches_no_guard_off(self):
        folders = temp_folders(self.home)
        for folder in folders:
            self.still_refused(self.ask(TMPDIR=folder))
            self.assertEqual((self.done.returncode, self.done.stderr, self.log.exists()), (0, "", False), "the runner itself answers")
        (self.root / "hooks/bash-guards.py").unlink()
        for folder in folders:
            self.still_refused(self.ask(TMPDIR=folder))
            self.assertNotIn("permissionDecision", self.ask(last="", TMPDIR=folder))
            self.assertEqual(self.done.returncode, 0, self.done.stderr)

    def test_3_a_guard_that_hangs_after_the_runner_broke_gets_the_time_that_is_left(self):
        (self.root / "hooks/bash-guards.py").unlink()
        entry = self.root / "hooks/bash-guards.sh"
        text = entry.read_text()
        self.assertEqual(text.count("-le 15 ] || limit=15"), 1)
        entry.write_text(text.replace("-le 15 ] || limit=15", "-le 2 ] || limit=2"))
        self.still_refused(self.ask("time.sleep(40)", limit=40))
        self.assertLess(self.took, 25)

    def test_2_a_failed_guard_stops_a_codex_command_through_the_whole_hook(self):
        self.ask("raise KeyError('x')", last="", strict="1")
        self.assertEqual((self.done.returncode, self.done.stderr.strip().splitlines()[-1]), (1, "failed: hooks/faulty.py"))
        self.ask("raise KeyError('x')", last="")
        self.assertEqual((self.done.returncode, self.done.stdout), (0, ""))
        self.ask(last="", strict="1")
        self.assertEqual((self.done.returncode, self.done.stdout), (0, ""))

    def test_4_a_guard_changes_nothing_for_the_next_one(self):
        leak = "os.chdir('/'); os.environ['LEAK'] = '1'; builtins.LEAK = 1; sys.path.append('/leak'); json.loads = None; os.close(0)"
        self.still_refused(self.ask(leak))
        self.assertEqual(self.saw, [[str(self.home), None, False, False, "s"]] * GOOD)

    def test_5_the_refusal_names_its_guard_on_every_path(self):
        for apart in (False, True):
            if apart:
                (self.home / ".config/agents").mkdir(parents=True)
                (self.home / ".config/agents/bash-guards-apart").touch()
            self.still_refused(self.ask())
            self.ask(last="print('no', file=sys.stderr); sys.exit(2)")
            self.assertIn("hooks/g16.py", self.done.stdout + self.done.stderr)
            self.assertEqual(self.done.returncode, 2 if apart else 0)
        self.assertFalse(self.log.exists(), "the way back is no fault")


class AfterChecks(unittest.TestCase):
    """The checks after a command, each time through the real entry, hooks/bash-after.sh."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="after checks ")
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.root = self.home / ".agents"
        self.log = self.root / "state/config-events/bash-guards.jsonl"
        for part in ("hooks", "contracts"):
            (self.root / part).mkdir(parents=True)
        for name in ("bash-after.sh", "bash-guards.sh", "bash-guards.py"):
            shutil.copy(HERE / name, self.root / "hooks" / name)

    def ask(self, *bodies, limit=20, limits=None, entry="bash-after.sh", catalog="bash_after", **env):
        """Every check first leaves a mark with what it was given, then does what its body says."""
        head = "#!/usr/bin/env python3\nimport json, os, signal, sys, time\ngiven = json.loads(sys.stdin.read())\n" \
               f"open({str(self.home)!r} + '/ran-' + os.path.basename(__file__), 'w').write(json.dumps(" \
               "[sys.argv[1:], os.getcwd(), os.environ.get('LEAK'), given['session_id'], given['tool_response']]))\n"
        handlers = []
        for k, body in enumerate(bodies):
            path = self.root / "hooks" / f"c{k:02}.py"
            path.write_text(head + body + "\n")
            path.chmod(0o755)
            handlers.append(dict(type="command", command=f"$HOME/.agents/hooks/{path.name} hook", timeout=(limits or {}).get(k, limit)))
        (self.root / f"contracts/{catalog}.json").write_text(json.dumps({"handlers": handlers}, indent=2) + "\n")
        for old in self.home.glob("ran-*"):
            old.unlink()
        given = dict(session_id="s", hook_event_name="PostToolUse", tool_name="Bash", tool_input={"command": "ls"}, tool_response={"stdout": "é"})
        began = time.monotonic()
        self.done = subprocess.run([str(self.root / "hooks" / entry)], input=json.dumps(given), text=True, capture_output=True, cwd=self.home,
                                   timeout=85, env={**{k: v for k, v in os.environ.items() if not k.startswith("AGENT_")}, "HOME": str(self.home), **env})
        self.took = time.monotonic() - began
        self.ran = [p.name[4:7] for p in sorted(self.home.glob("ran-*"))]
        return json.loads(self.done.stdout or "{}")

    def apart(self, on):
        switch = self.home / ".config/agents/bash-after-apart"
        switch.parent.mkdir(parents=True, exist_ok=True)
        switch.touch() if on else switch.unlink(missing_ok=True)

    def rows(self):
        return [(r["component"], r["hook_event"], r["outcome"]) for r in map(json.loads, self.log.read_text().splitlines()) if r["kind"] == "hook_error"]

    def test_every_text_arrives_word_for_word_from_one_start_and_the_way_back(self):
        note = 'print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": %r}}))'
        both = 'print(json.dumps({"systemMessage": %r, "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": %r}}))'
        bodies = (note % 'one "quoted" \\n line', "", both % ("told", "one"), note % "one", "print('to stderr, é', file=sys.stderr); sys.exit(2)",
                  'print(json.dumps({"decision": "block", "reason": "look"}))', "print('plain')", both % ("again", ""),
                  'print(json.dumps({"continue": False, "stopReason": "stop"}))',
                  'print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": {"stdout": "x"}}}))',
                  "print(json.dumps(['no', 'object']))", "raise KeyError('x')")
        want = {"continue": False, "stopReason": "stop", "decision": "block", "reason": "to stderr, é\n\nlook", "systemMessage": "told\nagain",
                "hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": {"stdout": "x"},
                                       "additionalContext": 'one "quoted" \\n line\n\none\n\none'}}
        for apart in (False, True):
            self.apart(apart)
            self.assertEqual(self.ask(*bodies), want, apart)
            self.assertEqual((self.done.returncode, len(self.ran)), (0, len(bodies)))
            codex = self.ask(*bodies, AGENT_HOOK_HOST="codex")["hookSpecificOutput"]["additionalContext"]
            self.assertTrue(codex.endswith("one\n\none\n\nplain"), codex)  # the Codex adapter shows plain text to the agent
            self.assertEqual(self.ask("", ""), {})
            self.assertEqual((self.done.returncode, self.done.stdout, self.done.stderr), (0, "", ""))

    def test_a_check_that_breaks_never_stops_the_next_one(self):
        say = 'print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "still here"}}))'
        for fault, outcome in (("time.sleep(60)", "timed_out"), ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\nwhile True: pass", "timed_out"),
                               ("raise KeyError('x')", "error"), ("sys.exit(1)", "error"), ("os._exit(9)", "error"),
                               ("os.kill(os.getpid(), signal.SIGKILL)", "error"), ("os.chdir('/'); os.environ['LEAK'] = '1'; sys.exit(3)", "error")):
            answer = self.ask(fault, "", say, limits={0: 1})
            self.assertEqual(answer["hookSpecificOutput"]["additionalContext"], "still here", fault)
            self.assertEqual((self.done.returncode, self.ran), (0, ["c00", "c01", "c02"]))
            self.assertLess(self.took, 30)
            self.assertEqual(self.rows()[-1], ("hooks/c00.py", "PostToolUse", outcome), fault)
            self.assertEqual(json.loads((self.home / "ran-c02.py").read_text()), [["hook"], str(self.home), None, "s", {"stdout": "é"}])
        self.ask("", "", say)
        self.assertIn("hooks/c00.py\0PostToolUse", config_events.hook_ok(self.log.parent))

    def test_a_missing_check_and_a_broken_runner_leave_the_others_running(self):
        say = 'print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "still here"}}))'
        runner = self.root / "hooks/bash-guards.py"
        whole = runner.read_text()
        for text in (None, "#!/usr/bin/env python3\nnot python", "#!/usr/bin/env python3\nimport os\nos.kill(os.getpid(), 9)",
                     "#!/usr/bin/env python3\nprint('half an ans')\nraise SystemExit(1)"):
            runner.unlink(missing_ok=True)
            if text is not None:
                runner.write_text(text)
                runner.chmod(0o755)
            told = self.ask("raise KeyError('x')", say)["hookSpecificOutput"]["additionalContext"]
            self.assertTrue(told.startswith("still here\n\n"), told)
            self.assertIn("Repair the runner first", told)
            self.assertEqual((self.done.returncode, self.ran, self.rows()[-1]), (0, ["c00", "c01"], ("hooks/bash-guards.py", "PostToolUse", "error")))
        before = self.rows()
        self.apart(True)  # the way back never asks the broken runner
        self.assertEqual(self.ask("", say)["hookSpecificOutput"]["additionalContext"], "still here")
        self.assertEqual(self.rows(), before)
        self.apart(False)
        runner.write_text(whole)
        self.ask("", entry="bash-guards.sh", catalog="bash_guards")
        self.assertNotIn("hook_ok", self.log.read_text(), "a clean run before a command does not repair the one after it")
        self.ask("")
        self.assertIn("hooks/bash-guards.py\0PostToolUse", config_events.hook_ok(self.log.parent))

    def test_a_failed_check_ends_a_codex_turn_and_not_a_claude_one(self):
        for apart in (False, True):
            self.apart(apart)
            for body in ("raise KeyError('x')", "sys.exit(2)"):
                self.ask(body, "", AGENT_BASH_GUARDS_STRICT="1", AGENT_HOOK_HOST="codex")
                self.assertEqual((self.done.returncode, self.ran), (1, ["c00", "c01"]), (apart, body))
                self.ask(body, "")
                self.assertEqual(self.done.returncode, 0)
            self.ask("", "", AGENT_BASH_GUARDS_STRICT="1")
            self.assertEqual(self.done.returncode, 0)

    def test_the_checks_codex_ran_itself_are_left_out_and_a_guard_never_is(self):
        for apart in (False, True):
            self.apart(apart)
            self.ask("", "", "", AGENT_BASH_AFTER_DONE="bin/c00.py hooks/c01.py")
            self.assertEqual(self.ran, ["c00", "c02"])
        for fallback in (False, True):
            if fallback:
                (self.home / ".config/agents/bash-guards-apart").touch()
            self.ask("", "", entry="bash-guards.sh", catalog="bash_guards", AGENT_BASH_AFTER_DONE="hooks/c00.py hooks/c01.py")
            self.assertEqual(self.ran, ["c00", "c01"])


class Needed(unittest.TestCase):
    """A guard that the lists leave out for a call is one that would have looked at the command and ended."""

    def started(self, command, catalog=bg.CATALOG, env={}, **payload):
        raw = json.dumps(dict({"session_id": "s", "tool_name": "Bash", "tool_input": {"command": command}}, **payload)).encode()
        with patch.dict(bg.os.environ, env):
            return {bg.part(h["command"]) for h in bg.needed(bg.catalog(catalog), raw)}

    def test_a_plain_command_starts_the_guards_that_always_run_and_words_of_another_start_it(self):
        always = {"hooks/work-resource-guard.sh", "hooks/secret-echo-guard.py", "hooks/view-focus-guard.py",
                  "hooks/outbound-message-guard.py", "bin/worker_liveness.py"}
        self.assertEqual(self.started("ls -la src"), always)
        for command in ("pkill node", "killall node", "a\nkill -1", "pgrep -f x | xargs kill"):
            self.assertEqual(self.started(command), always | {"hooks/process-kill-guard.py"}, command)
        for command in ("worker_launch.py a", "superspeed-dispatch x", "local-capacity.py run -- x", "claude -p hi"):
            self.assertEqual(self.started(command), always | {"bin/quota_resume.py"}, command)

    def test_a_guard_for_messages_to_people_has_no_filter(self):
        for catalog in (bg.CATALOG, bg.AFTER):
            for handler in bg.catalog(catalog):
                if bg.part(handler["command"]) in ("hooks/outbound-message-guard.py", "bin/worker_liveness.py"):
                    self.assertFalse({"when", "recent", "chats", "lead", "stale"} & handler.keys(), handler)

    def test_a_call_that_cannot_be_read_starts_every_guard(self):
        every = bg.catalog()
        for raw in (b"no json", b"[]", b"{}", b'{"tool_input": {"command": 7}}', b'{"tool_input": "ls"}'):
            self.assertEqual(bg.needed(every, raw), every, raw)

    def test_after_a_command_each_check_starts_for_what_it_acts_on(self):
        with tempfile.TemporaryDirectory() as home:
            look, role, chat = (Path(home, ".agents/state", f) for f in ("session-reaper/pressure-look.stamp", "agent-role/s", "chat.jsonl"))
            for file in (look, role, chat):
                file.parent.mkdir(parents=True, exist_ok=True)
            look.touch()
            chat.write_text("nothing\n")
            env = dict(HOME=home, AGENT_DELEGATED_WORKER="1", AGENT_ROLE="")
            own = dict(env, AGENT_DELEGATED_WORKER="")
            always = {"bin/quota_resume.py", "bin/worker_liveness.py"}

            def after(command="ls", env=env, **more):
                return self.started(command, bg.AFTER, env, **{"transcript_path": str(chat), **more})

            self.assertEqual(after(), always)
            self.assertEqual(after(env=own), always | {"bin/decision_ledger.py", "bin/machine_allocator.py"})
            self.assertEqual(after(env=own, agent_id="a1"), always)
            role.write_text("orchestrator")
            self.assertIn("bin/obligations.py", after(env=own))
            self.assertNotIn("bin/obligations.py", after())
            os.utime(look, (0, 0))
            self.assertIn("bin/session-reaper.py", after())
            chat.write_text('{"command": "gh pr merge 7"}\n')  # its result stands in the chat only at the next call
            self.assertIn("bin/decision_ledger.py", after())
            self.assertIn("bin/decision_ledger.py", after(transcript_path=str(chat) + ".gone"))
            for command, check in (("git push origin x", "hooks/intent-ledger.sh"), ("cd /x && ls", "hooks/intent-ledger.sh"),
                                   ("git worktree add x -b config-update/x", "bin/config_branches.py"), ("gh pr close 7", "bin/session-reaper.py"),
                                   ("gh pr view 7", "bin/connector_fallback.py"), ("sed -i s/a/b/ connectors/x.json", "bin/connector_fallback.py")):
                self.assertIn(check, after(command), command)


class Wiring(unittest.TestCase):
    def test_every_tool_keeps_the_checks_it_had_after_a_call(self):
        groups = json.loads((HERE.parent / "settings.json").read_text())["hooks"]["PostToolUse"]
        after = [bg.part(h["command"]) for h in bg.catalog(bg.AFTER)]
        text = bg.AFTER.read_text()
        self.assertEqual(text, json.dumps(json.loads(text), indent=2) + "\n")  # hooks/bash-guards.sh reads it line by line
        self.assertEqual(len(after), len(set(after)))
        self.assertEqual(len(after), 9)
        every = {"bin/quota_resume.py", "bin/machine_allocator.py", "bin/obligations.py"}
        self.assertLessEqual(every, set(after))
        for tool in ("Bash", "Edit", "Read", "Skill", "mcp__x__Bash", "TaskOutput", "Bashful"):
            # Claude Code: a name or a|b matches exactly, anything else is an unanchored expression
            seen = {bg.part(h["command"]) for g in groups for h in g["hooks"]
                    if (tool in g["matcher"].split("|") if bg.re.fullmatch(r"[\w |,-]*", g["matcher"]) else bg.re.search(g["matcher"], tool))}
            self.assertEqual(seen, {"hooks/bash-after.sh"}) if tool == "Bash" else self.assertLessEqual(every, seen, tool)

    def test_the_catalog_reads_the_same_for_the_shell_and_starts_with_the_two_boundary_guards(self):
        text = (HERE.parent / "contracts/bash_guards.json").read_text()
        self.assertEqual(text, json.dumps(json.loads(text), indent=2) + "\n")
        self.assertEqual({tuple(k for k in h if k not in ("own_start", "when")) for h in bg.catalog()}, {("hard_stop", "type", "command", "timeout")})
        self.assertEqual([bg.part(h["command"]) for h in bg.catalog()[:2]], ["hooks/work-resource-guard.sh", "hooks/secret-echo-guard.py"])

    def test_the_whole_hook_refuses_and_passes_from_the_real_catalog(self):
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if k != "AGENT_ALLOW_PATTERN_KILL"}
            env.update(HOME=home, CLAUDE_HAIKU_JUDGE="off")

            def said(command):
                payload = dict(session_id="s", hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": command},
                               cwd=home, transcript_path="/nonexistent")
                done = subprocess.run([str(HERE / "bash-guards.sh")], input=json.dumps(payload), text=True, env=env, cwd=home,
                                      capture_output=True, timeout=60)
                self.assertEqual((done.returncode, done.stderr), (0, ""))
                return json.loads(done.stdout or "{}").get("hookSpecificOutput", {})
            for folder in temp_folders(Path(home)):  # 31 Dec 2026: with a missing one every command passed
                env.pop("TMPDIR", None)
                env.update({"TMPDIR": folder} if folder else {})
                self.assertEqual(said("ls -la"), {}, folder)
                self.assertEqual(said("pkill node")["permissionDecision"], "deny", folder)
            both = said("pkill node; gh auth token")["permissionDecisionReason"]
            self.assertIn("pattern kill", both)
            self.assertIn("credential value", both)
            log = Path(home) / ".agents/state/config-events/bash-guards.jsonl"
            rows = log.read_text().splitlines() if log.exists() else []
            self.assertEqual([r for r in rows if json.loads(r)["outcome"] == "error"], [], "a guard crashed")

    def test_a_monitor_command_is_judged_like_a_bash_call(self):
        """29 Dec 2026: under a `Bash` matcher the host drops a rewrite of a Monitor command, so `pgrep -fl` ran as written."""
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if k != "AGENT_ALLOW_PATTERN_KILL"}
            env.update(HOME=home, CLAUDE_HAIKU_JUDGE="off")

            def said(tool, given):
                payload = dict(session_id="s", hook_event_name="PreToolUse", tool_name=tool, tool_input=given, cwd=home,
                               transcript_path="/nonexistent")
                done = subprocess.run([str(HERE / "bash-guards.sh")], input=json.dumps(payload), text=True, env=env, cwd=home,
                                      capture_output=True, timeout=60)
                self.assertEqual((done.returncode, done.stderr), (0, ""))
                return json.loads(done.stdout or "{}").get("hookSpecificOutput", {})

            def monitor(command):
                return said("Monitor", dict(command=command, description="d", timeout_ms=60000))

            for apart in (False, True):  # the runner, then each guard as its own program
                if apart:
                    (Path(home) / ".config/agents").mkdir(parents=True, exist_ok=True)
                    (Path(home) / ".config/agents/bash-guards-apart").touch()
                for command in ("pkill node", "gh auth token", "hc keys $T enter"):
                    for answer in (said("Bash", {"command": command}), monitor(command)):
                        self.assertEqual(answer.get("permissionDecision"), "deny", (apart, command))
                for command in ("until grep -q ready app.log; do sleep 10; done; echo ready",
                                'tail -f app.log | grep --line-buffered -E "ERROR|Traceback"'):
                    self.assertEqual(monitor(command), {}, (apart, command))
                self.assertIn("updatedInput", said("Bash", {"command": "pgrep -fl node"}), apart)
                rewritten = monitor("pgrep -fl node")  # the host would run the command as written
                self.assertEqual((rewritten.get("permissionDecision"), "updatedInput" in rewritten), ("deny", False), apart)
                self.assertIn("Bash tool", rewritten["permissionDecisionReason"])
                self.assertEqual(said("Monitor", dict(ws={"url": "wss://example.com"}, description="d", timeout_ms=60000)), {})
                # Without the removed capacity-timeout fixer, this hook leaves the tool's timeout policy to the host.
                for minutes, lasts, refused in ((10, None, False), (10, 1800000, False), (33, 3600000, False)):
                    given = dict(command=f"local-capacity.py run --owner s --max-min {minutes} -- true", description="d")
                    answer = said("Monitor", dict(given, **({"timeout_ms": lasts} if lasts else {})))
                    self.assertEqual(answer.get("permissionDecision") == "deny", refused, (apart, minutes, lasts))
                # No time it names stops the handover: the guards still judge, and a plain command still passes.
                for lasts in ("60000", "soon", "\u00b2", "9" * 5000, None, -1, 0, True, [60000], {}):
                    given = dict(description="d", timeout_ms=lasts)
                    self.assertEqual(said("Monitor", dict(given, command="pkill node")).get("permissionDecision"), "deny", (apart, lasts))
                    self.assertEqual(said("Monitor", dict(given, command="ls")), {}, (apart, lasts))
                # A handover that fails for any other reason refuses: nothing is passed on unjudged.
                for given in (dict(command=["pkill", "node"]), "pkill node"):
                    payload = dict(session_id="s", hook_event_name="PreToolUse", tool_name="Monitor", tool_input=given, cwd=home)
                    done = subprocess.run([str(HERE / "bash-guards.sh")], input=json.dumps(payload), text=True, env=env, cwd=home,
                                          capture_output=True, timeout=60)
                    self.assertEqual((done.returncode, done.stdout), (2, ""), (apart, given))
                    self.assertIn("refused", done.stderr)

    def test_a_reader_of_the_wiring_sees_each_guard(self):
        hooks = json.loads((HERE.parent / "settings.json").read_text())["hooks"]
        seen = [h["command"] for g in config_events.expand(hooks, HERE.parent)["PreToolUse"] if g["matcher"] == "Bash|Monitor"
                for h in g["hooks"]]
        self.assertEqual(seen, [h["command"] for h in bg.catalog()])
        self.assertEqual(len(seen), 7)
        self.assertIn("$HOME/.agents/hooks/work-resource-guard.sh", seen)
        after = [h["command"] for g in config_events.expand(hooks, HERE.parent)["PostToolUse"] if g["matcher"] == "Bash" for h in g["hooks"]]
        self.assertEqual(after, [h["command"] for h in bg.catalog(bg.AFTER)])


if __name__ == "__main__":
    unittest.main()
