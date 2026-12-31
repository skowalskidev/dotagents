#!/usr/bin/env python3
"""Offline: rsync itself copies; the other machine is a second home folder on this one, behind an `ssh` that runs its line here.
mainstream: unittest, Python standard library, https://docs.python.org/3/library/unittest.html"""
import contextlib
import io
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import machine_copy as mc  # noqa: E402

SSH = """#!/bin/sh
echo "$@" >> "$ROUTE"; while [ "$1" != box ] && [ "$1" != far@box ]; do shift; done; shift; cd "$FAR" && HOME=$FAR exec sh -c "$*"
"""


@unittest.skipUnless(shutil.which("rsync"), "no rsync here")
class Copy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = Path(tmp.name).resolve()
        self.here, self.far, self.route = t / "here", t / "far", t / "route"
        for d in (self.here, self.far, t / "bin"):
            d.mkdir()
        (t / "bin/ssh").write_text(SSH)
        (t / "bin/ssh").chmod(0o755)
        (t / "known").write_text("fixture key\n")
        (t / "known").chmod(0o600)
        self.fleet = [{"name": "box", "herdr": "the-box", "ssh": "far@box", "ssh_options": {"UserKnownHostsFile": str(t / "known"), "Port": "2222"}},
                      {"name": "out", "ssh": "far@out", "runs": ["none"]}]
        env = mock.patch.dict(os.environ, PATH=f"{t / 'bin'}:{os.environ['PATH']}", FAR=str(self.far), ROUTE=str(self.route), HOME=str(self.here))
        for patch in (env, mock.patch.object(mc.machine_allocator, "read_registry", return_value={"machines": self.fleet})):
            patch.start()
            self.addCleanup(patch.stop)

    def copy(self, *words):
        with contextlib.redirect_stderr(io.StringIO()) as said:
            return mc.main([str(w) for w in words]), said.getvalue()

    def test_both_ways_and_on_after_a_break(self):
        film = os.urandom(900_000)
        (self.far / "films").mkdir()
        (self.far / "films/a.mp4").write_bytes(film)
        (self.here / "a.mp4").write_bytes(film[:400_000])  # what a broken copy left
        self.assertEqual(self.copy("box:films/a.mp4", self.here), (0, ""))
        self.assertEqual((self.here / "a.mp4").read_bytes(), film)
        (self.here / "note.md").write_text("words")
        self.assertEqual(self.copy(self.here / "a.mp4", self.here / "note.md", "the-box:"), (0, ""))
        self.assertEqual(((self.far / "a.mp4").read_bytes(), (self.far / "note.md").read_text()), (film, "words"))
        self.assertEqual(self.copy("box:films", self.here), (0, ""), "a whole folder")
        self.assertEqual((self.here / "films/a.mp4").read_bytes(), film)
        used = self.route.read_text()
        self.assertIn("StrictHostKeyChecking=yes", used)
        self.assertIn("Port=2222", used, "the copy left the machine's registered route")
        self.assertNotEqual(self.copy("box:nothing-there", self.here)[0], 0)

    def test_the_limit_is_the_machines_own_and_a_place_here_has_none(self):
        (self.here / "note.md").write_text("words")
        with mock.patch.object(mc.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
            for kb in (800, None):
                self.fleet[0]["copy_kb_s"] = kb
                self.copy(self.here / "note.md", "box:")
                self.assertEqual(("--bwlimit=800" in run.call_args[0][0], "-z" in run.call_args[0][0]), (bool(kb), True))
        self.assertEqual(mc.command(["a"], "b"), ["rsync", "-a", "--partial", "--timeout=60", "--", "a", "b"])

    def test_nothing_goes_to_a_stranger_or_a_machine_ruled_out(self):
        (self.here / "note.md").write_text("words")
        for words, why in (("stranger:", "no machine of ours"), ("out:", "nothing copied")):
            code, said = self.copy(self.here / "note.md", words)
            self.assertEqual(code, 75)
            self.assertIn(why, said)
        self.assertEqual((self.copy(self.here / "note.md", self.here / "b")[0], self.copy("box:a", "out:b")[0]), (2, 2))
        self.assertFalse(self.route.exists(), "ssh was started")


if __name__ == "__main__":
    unittest.main()
