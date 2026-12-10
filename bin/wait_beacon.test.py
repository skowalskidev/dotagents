#!/usr/bin/env python3
"""Tests for bin/wait_beacon.py: run `/usr/bin/python3 bin/wait_beacon.test.py`."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wait_beacon  # noqa: E402


class BeaconTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "waits"

    def tearDown(self):
        self.tmp.cleanup()

    def test_publish_writes_one_line_and_clear_removes_it(self):
        rec = wait_beacon.publish("config suite", "heavy slot 1 held\nby x", every=180, directory=self.dir)
        path = self.dir / f"{os.getpid()}.json"
        text = path.read_text()
        self.assertEqual(text.count("\n"), 1)
        self.assertEqual(json.loads(text), rec)
        self.assertEqual(rec["reason"], "heavy slot 1 held by x")
        self.assertEqual(rec["every"], 180)
        wait_beacon.clear(directory=self.dir)
        self.assertFalse(path.exists())

    def test_labels_are_capped(self):
        rec = wait_beacon.publish("w" * 500, "r" * 500, directory=self.dir)
        self.assertEqual(len(rec["what"]), wait_beacon.MAX_LABEL)
        self.assertEqual(len(rec["reason"]), wait_beacon.MAX_LABEL)

    def test_prune_drops_dead_pids_only(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        wait_beacon.publish("a", "b", pid=dead.pid, directory=self.dir)
        wait_beacon.publish("a", "b", directory=self.dir)
        wait_beacon.prune(self.dir)
        self.assertEqual(sorted(p.name for p in self.dir.glob("*.json")), [f"{os.getpid()}.json"])

    def test_an_unwritable_directory_never_raises(self):
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("x")
        self.assertIsNone(wait_beacon.publish("a", "b", directory=blocker / "waits"))

    def test_run_publishes_while_the_command_runs_and_passes_its_exit_code(self):
        seen = Path(self.tmp.name) / "seen"
        probe = ("import os,sys,pathlib;d=pathlib.Path(os.environ['HERDR_WAITS_DIR']);"
                 "pathlib.Path(sys.argv[1]).write_text(''.join(p.read_text() for p in d.glob('*.json')));sys.exit(3)")
        env = dict(os.environ, HERDR_WAITS_DIR=str(self.dir))
        r = subprocess.run([sys.executable, str(HERE / "wait_beacon.py"), "run", "--what", "CI on #12", "--",
                            sys.executable, "-c", probe, str(seen)], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 3, r.stderr)
        beacon = json.loads(seen.read_text())
        self.assertEqual((beacon["what"], beacon["state"]), ("CI on #12", "waiting"))
        self.assertEqual(list(self.dir.glob("*.json")), [], "removed when the command ends")


if __name__ == "__main__":
    unittest.main()
