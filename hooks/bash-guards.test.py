#!/usr/bin/env python3
"""hooks/bash-guards.py: every guard keeps its own say, whatever happens to the others, and nothing it says is lost."""
import importlib.util
import json
import os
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

    def test_a_crash_a_hang_and_a_missing_guard_leave_the_refusal_standing(self):
        handlers = (self.guard("crash.py", "raise KeyError('x')"), self.guard("hang.py", "time.sleep(60)", limit=0.5),
                    dict(type="command", command=f"'{self.dir}/hooks/gone.py'", timeout=5),
                    self.guard("exits.py", "os._exit(7)"), self.guard("no.py", DENY % "not that one"))
        for way in (bg.run_forked, bg.run_apart):
            began = time.monotonic()
            answer = self.ask(*handlers, way=way)
            self.assertLess(time.monotonic() - began, 40)
            self.assertEqual(answer["hookSpecificOutput"]["permissionDecision"], "deny", way)
            self.assertEqual(answer["hookSpecificOutput"]["permissionDecisionReason"], "not that one")
            self.assertIsNone(self.runs[1]["rc"])
            self.assertNotIn(0, [r["rc"] for r in self.runs[:4]])

    def test_the_strongest_answer_wins_and_every_reason_of_it_is_told(self):
        allow = self.guard("a.py", SAY % '"permissionDecision":"allow","permissionDecisionReason":"fine"')
        ask = self.guard("b.py", SAY % '"permissionDecision":"ask","permissionDecisionReason":"sure?"')
        block = self.guard("d.py", "print('stop here', file=sys.stderr); sys.exit(2)")
        self.assertEqual(self.ask(allow, ask)["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(self.ask(allow)["hookSpecificOutput"]["permissionDecision"], "allow")
        out = self.ask(allow, ask, self.guard("c.py", DENY % "first"), block)["hookSpecificOutput"]
        self.assertEqual((out["permissionDecision"], out["permissionDecisionReason"]), ("deny", "first\n\nstop here"))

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
        self.assertEqual(len(answer["hookSpecificOutput"]["permissionDecisionReason"]), 300000)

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
        for handlers, strict, want in (([self.guard("crash.py", "raise KeyError('x')"), self.guard("ok.py", "")], "1", 1),
                                       ([self.guard("hang.py", "time.sleep(9)", limit=0.3)], "1", 1),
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


class Wiring(unittest.TestCase):
    def test_the_whole_hook_refuses_and_passes_from_the_real_catalog(self):
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items() if k != "AGENT_ALLOW_PATTERN_KILL"}
            env.update(HOME=home, CLAUDE_HAIKU_JUDGE="off")

            def said(command):
                payload = dict(session_id="s", hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": command},
                               cwd=home, transcript_path="/nonexistent")
                done = subprocess.run([str(HERE / "bash-guards.py")], input=json.dumps(payload), text=True, env=env, cwd=home,
                                      capture_output=True, timeout=60)
                self.assertEqual((done.returncode, done.stderr), (0, ""))
                return json.loads(done.stdout or "{}").get("hookSpecificOutput", {})
            self.assertEqual(said("ls -la"), {})
            self.assertEqual(said("pkill node")["permissionDecision"], "deny")
            both = said("pkill node; gh auth token")["permissionDecisionReason"]
            self.assertIn("pattern kill", both)
            self.assertIn("credential value", both)
            self.assertFalse((Path(home) / ".agents/state/config-events/bash-guards.jsonl").exists(), "a guard failed")

    def test_a_reader_of_the_wiring_sees_each_guard(self):
        hooks = json.loads((HERE.parent / "settings.json").read_text())["hooks"]
        seen = [h["command"] for g in config_events.expand(hooks, HERE.parent)["PreToolUse"] if g["matcher"] == "Bash"
                for h in g["hooks"]]
        self.assertEqual(seen, [h["command"] for h in bg.catalog()])
        self.assertGreaterEqual(len(seen), 18)
        self.assertIn("$HOME/.agents/hooks/work-resource-guard.sh", seen)


if __name__ == "__main__":
    unittest.main()
