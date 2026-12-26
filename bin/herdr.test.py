#!/usr/bin/env python3
"""bin/herdr.py against the shared fake: commands built, failures told apart, a lost answer never called a result."""
import json
import os
import re
import subprocess
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import herdr  # noqa: E402
from herdr_fake import Herdr  # noqa: E402

TWO = [{"address": "t1", "name": "lead", "labels": {"role": "orchestrator"}}, {"address": "box/t2", "name": "worker"}]


def setUpModule():
    """A restart recorded on the machine that runs this must not add a call to the ones counted here."""
    import session_rotate
    nobody = patch.object(session_rotate, "latest", return_value={})
    nobody.start()
    unittest.addModuleCleanup(nobody.stop)


class Module(unittest.TestCase):
    def setUp(self):
        # The fake owns every target; native policy behavior has separate refusal controls.
        p = patch("machine_allocator.ruled_out", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def test_existing_callers_keep_the_transport_contract(self):
        import machine_allocator, quota_resume, session_rotate
        calls = []
        def run(argv, **kw):
            calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, 0, '{"terminals":[]}', '')
        with patch.object(herdr.subprocess, "run", side_effect=run):
            machine_allocator.run_hc(["hc", "ls"], timeout=7, text=True)
            quota_resume.hc("get", "t7", timeout=8)
            session_rotate.hc("get", "t8", timeout=9, stdin="input")
        self.assertEqual([r[0] for r in calls], [["hc", "ls"], ["hc", "get", "t7"], ["hc", "get", "t8"]])
        self.assertEqual([r[1]["timeout"] for r in calls], [7, 8, 9])
        self.assertEqual(calls[-1][1]["input"], "input")
        self.assertNotIn("OPENAI_API_KEY", calls[1][1]["env"])

    def test_the_existing_ruled_out_gate_still_refuses_without_execution(self):
        import machine_allocator
        for caller in (herdr.run_process, machine_allocator.run_hc):
            with patch("machine_allocator.read_registry", return_value={"machines": [{"name": "box", "herdr": "box", "runs": ["none"]}]}), patch.object(herdr.subprocess, "run") as run:
                r = caller(["hc", "send", "box/t2", "hi"])
                self.assertEqual((r.returncode, r.stderr), (125, machine_allocator.SKIPPED))
                with self.assertRaises(subprocess.CalledProcessError):
                    caller(["hc", "exec", "--on", "box", "--", "true"], check=True)
                run.assert_not_called()
        with patch("machine_allocator.read_registry", side_effect=OSError("unknown")), patch.object(herdr.subprocess, "run") as run:
            self.assertEqual(herdr.run_process(["hc", "get", "box/t2"]).returncode, 125)
            run.assert_not_called()

    def test_reads(self):
        with Herdr(TWO, machines=[{"name": "box"}]):
            self.assertEqual([t["address"] for t in herdr.terminals()], ["t1", "box/t2"])
            self.assertEqual([t["address"] for t in herdr.terminals(label="role=orchestrator")], ["t1"])
            self.assertEqual(herdr.get("worker").data["address"], "box/t2")
            self.assertEqual(herdr.machines(), [{"name": "box"}])

    def test_an_unread_list_is_never_an_empty_one(self):
        with Herdr(replies={"ls": (1, "", "core stopped"), "machine": (0, "not json", "")}):
            self.assertIsNone(herdr.terminals())
            self.assertIsNone(herdr.machines())
        with Herdr():
            self.assertEqual(herdr.terminals(), [])

    def test_refusals_keep_herdrs_own_reason(self):
        with Herdr(TWO + [{"address": "t3", "status": "blocked"}], refuse={"box/t2": ("denied", "no route")}):
            r = herdr.send("box/t2", "done")
            self.assertEqual((r.ok, r.kind, r.message, r.unknown), (False, "denied", "no route", False))
            self.assertEqual((herdr.send("t3", "x").kind, herdr.send("t3", "x").code), ("blocked", 9))
            self.assertEqual((herdr.get("t9").kind, herdr.get("t9").code), ("not_found", 3))

    def test_a_lost_answer_is_unknown_only_for_a_change(self):
        with Herdr(TWO, hang={"send", "get", "kill"}):
            for reply, unknown in ((herdr.send("t1", "x", timeout=0.4), True), (herdr.kill("t1", timeout=0.4), True),
                                   (herdr.get("t1", timeout=0.4), False)):
                self.assertEqual((reply.ok, reply.kind, reply.unknown), (False, "timeout", unknown))
        self.assertFalse(herdr.changes(("machine", "ls")))
        self.assertTrue(herdr.changes(("machine", "rm", "box")))

    def test_no_hc_here(self):
        old = os.environ.get(herdr.BIN_ENV)
        os.environ[herdr.BIN_ENV] = "/nonexistent/hc"
        try:
            r = herdr.send("t1", "x")
            self.assertEqual((r.kind, r.unknown, herdr.terminals()), ("missing", False, None))
        finally:
            os.environ.pop(herdr.BIN_ENV) if old is None else os.environ.__setitem__(herdr.BIN_ENV, old)

    def test_commands_built(self):
        with Herdr(TWO) as fake:
            herdr.send("t1", "--looks like an option", "--wait")
            herdr.label("t1", pairs={"role": "worker", "pr": ""})
            made = herdr.run(["sh", "-c", "true"], "--name", "probe", on="box")
            herdr.exec_(["cat"], on="box", limit=5, stdin="hi")
            herdr.ls(on="box")
            herdr.wait("t1", output="ready", limit=3)
            self.assertEqual(fake.sent, [("t1", "--looks like an option")])
            self.assertEqual(made.data["address"], "box/t100")
            self.assertEqual(fake.calls[3], ["exec", "--on", "box", "--timeout", "5", "-i", "--", "cat"])
            self.assertEqual(fake.calls[4], ["exec", "--on", "box", "--", "hc", "ls", "--json"])
            self.assertEqual(fake.calls[5], ["wait", "--json", "--timeout", "3", "--output", "ready", "t1"])
            self.assertEqual(fake.state["terminals"][0]["labels"], {"role": "worker"})

    def test_command_line(self):
        def cli(*args):
            return subprocess.run([sys.executable, str(HERE / "herdr.py"), *args], capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL)
        with Herdr(TWO, hang={"send"}):
            self.assertEqual(json.loads(cli("get", "t1").stdout)["name"], "lead")
            gone, lost = cli("get", "t9"), cli("--timeout", "0.4", "send", "t1", "x")
            self.assertEqual((gone.returncode, json.loads(gone.stderr)["error"]["kind"]), (3, "not_found"))
            self.assertEqual((lost.returncode, json.loads(lost.stderr)["error"]["unknown"]), (124, True))


class OneDoor(unittest.TestCase):
    """ "everything that talks to the terminal app goes through one adapter": no other program starts `hc` itself."""
    DIRECT = re.compile(r"""subprocess\.(?:run|Popen|check_output|check_call|call)\(\s*\[\s*['"]hc['"]""")
    ELSEWHERE = {"bin/claude_login.py": 1}  # words that run on another machine, sent there as one text

    def test_nobody_starts_hc_past_the_adapter(self):
        self.assertTrue(self.DIRECT.search("subprocess.run(\n    ['hc', 'ls'])"))
        found = {}
        for path in [p for place in ("bin", "hooks") for p in sorted((HERE.parent / place).glob("*.py"))]:
            if ".test." not in path.name and (n := len(self.DIRECT.findall(path.read_text(encoding="utf-8")))):
                found[str(path.relative_to(HERE.parent))] = n
        self.assertEqual(found, self.ELSEWHERE, "call it with herdr.run_process(), or machine_allocator.run_hc()")


class LiveShape(unittest.TestCase):
    """The fake and the module agree with the real hc, read only; skipped where hc is not installed."""
    def test_real_hc_error_and_list(self):
        r = herdr.get("no-such-terminal-herdr-test")
        if r.kind in ("missing", "timeout"):
            self.skipTest(r.message)
        self.assertEqual((r.code, r.kind), (3, "not_found"))
        self.assertIsInstance(herdr.terminals(), list)


if __name__ == "__main__":
    unittest.main()
