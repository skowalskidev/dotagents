#!/usr/bin/env python3
"""Offline: the other machine is a second home folder on this one, reached through the same bash line that ssh would carry.
mainstream: unittest, Python standard library, https://docs.python.org/3/library/unittest.html"""
import contextlib
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_there as there  # noqa: E402

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]


def git(folder, *words):
    return subprocess.run([*GIT, "-C", str(folder), *words], capture_output=True, text=True, check=True).stdout.strip()


class RunThere(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = Path(tmp.name).resolve()
        self.home, self.other, source = t / "home", t / "other", t / "origin/acme/shop"
        source.mkdir(parents=True)
        git(source, "init", "-q", "-b", "main")
        (source / ".gitignore").write_text(".env\nnode_modules\n"), (source / "a.txt").write_text("one\n"), (source / "package-lock.json").write_text("{}\n")
        git(source, "add", "-A"), git(source, "commit", "-qm", "first")
        for home in (self.home, self.other):
            (home / "dev").mkdir(parents=True)
            subprocess.run([*GIT, "clone", "-q", str(source), str(home / "dev/shop")], check=True)
        self.repo = self.home / "dev/shop"
        (self.other / "dev/shop/node_modules/pkg").mkdir(parents=True)
        (self.other / ".agents/bin").mkdir(parents=True), (self.other / ".local/bin").mkdir(parents=True)
        (self.other / ".agents/bin/local-capacity.py").write_text("import os, sys\nhome = os.path.expanduser('~')\nif sys.argv[1] in ('claim-sim', 'release-sim'):\n    open(home + '/claims', 'a').write(' '.join(sys.argv[1:]) + '\\n')\n    sys.exit(os.path.exists(home + '/taken') and 'taken by chat-2')\ni = sys.argv.index('--')\nprint('line:', *sys.argv[1:i], flush=True)\nos.execvp(sys.argv[i + 1], sys.argv[i + 1:])\n")
        npm = self.other / ".local/bin/npm"
        npm.write_text('#!/bin/bash\necho "$PWD $*" >> "$HOME/npm"; mkdir -p node_modules; echo "$PWD" > "$(git rev-parse --git-path hooks)/pre-commit"\n'), npm.chmod(0o755)
        self.enter(mock.patch.dict(os.environ, {"HOME": str(self.home), "CLAUDE_CODE_SESSION_ID": "chat-1", "AGENT_TASK_PRIORITY": "low", "AGENT_HEAVY_HOLD_FILE": str(t / "none")}))
        self.enter(mock.patch.object(there.machine_allocator, "ssh_argv", return_value=["env", f"HOME={self.other}", "bash", "-c"]))

    def enter(self, patch):
        patch.start()
        self.addCleanup(patch.stop)

    def go(self, *words):
        with tempfile.TemporaryFile("w+") as out:
            keep = os.dup(1)
            os.dup2(out.fileno(), 1)
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    code = there.main(["--on", "mini", "--dir", str(self.repo), "--name", "Try 1", *words])
            finally:
                os.dup2(keep, 1), os.close(keep)
            out.seek(0)
            return code, out.read(), err.getvalue()

    def folder(self):
        return self.other / ".herdr/worktrees/shop/run-there-try-1"

    def test_the_folder_as_it_stands_runs_there_and_leaves_nothing(self):
        (self.repo / "a.txt").write_text("staged\n")
        git(self.repo, "add", "a.txt")
        (self.repo / "a.txt").write_text("not staged\n"), (self.repo / "new.txt").write_text("new\n"), (self.repo / ".env").write_text("KEY=secret\n")
        before = git(self.repo, "status", "--porcelain")
        code, out, _ = self.go("--", "cat a.txt new.txt; ls -A; ls node_modules; exit 7")
        self.assertEqual(code, 7, "the command's own exit code")
        self.assertTrue(out.startswith("line: run --owner chat-1 --priority low --wait-min 60\nnot staged\nnew\n"), out)
        self.assertIn("\npkg\n", out)
        self.assertNotIn(".env\n", out, "an ignored file stays home")
        self.assertEqual(git(self.repo, "status", "--porcelain"), before)
        self.assertEqual(git(self.repo, "show", ":a.txt"), "staged")
        self.assertFalse(self.folder().exists())
        for home in (self.home, self.other):
            self.assertEqual(git(home / "dev/shop", "for-each-ref", "refs/run-there"), "")
        self.assertFalse((self.other / "npm").exists(), "the same lock file: the packages are copied")

    def test_a_kept_folder_takes_the_next_state_and_done_removes_it(self):
        self.assertEqual(self.go("--keep", "--", "true")[0], 0)
        (self.repo / "package-lock.json").write_text('{"b": 1}\n')
        self.assertIn('{"b": 1}', self.go("--keep", "--", "cat", "package-lock.json")[1])
        self.assertEqual((self.other / "npm").read_text().splitlines(), [f"{self.folder()} ci --no-audit --no-fund"], "another lock file: installed")
        # 31 Dec 2026: an install there ran `lefthook install`, and the clone's hooks named a program in the folder that was then deleted.
        self.assertEqual([str(h) for h in self.other.rglob("hooks/pre-commit")], [], "the clone's own Git hooks stay as they were")
        self.assertEqual(self.go("--done")[0], 0)
        self.assertFalse(self.folder().exists())
        self.assertEqual(self.go("--done")[0], 0, "a second time finds nothing")

    def test_a_machine_without_a_clone_of_this_very_repo_gets_nothing(self):
        git(self.other / "dev/shop", "remote", "set-url", "origin", "https://github.com/other/shop.git")
        code, out, said = self.go("--", "true")
        self.assertEqual((code, out), (there.NOT_STARTED, ""))
        self.assertIn("mini has no clone of acme/shop at ~/dev/shop", said)
        self.assertFalse((self.other / ".herdr").exists())

    def test_a_job_there_ends_with_the_run_here(self):
        """31 Dec 2026: ssh without a terminal left the job there running after its caller was gone."""
        for sign, left in ((signal.SIGKILL, True), (signal.SIGTERM, False)):  # only a killed one can't take its folder away
            start = ("import sys, unittest.mock as m; sys.path.insert(0, %r); import run_there as t; m.patch.object(t.machine_allocator, 'ssh_argv', "
                     "return_value=['env', 'HOME=%s', 'bash', '-c']).start(); sys.exit(t.main(sys.argv[1:]))" % (str(Path(there.__file__).parent), self.other))
            run = subprocess.Popen([sys.executable, "-c", start, "--on", "mini", "--dir", str(self.repo), "--name", "Try 1", "--", "echo $$ > pid; exec sleep 300"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            pid = self.wait_for(lambda: (self.folder() / "pid").exists() and (self.folder() / "pid").read_text().strip())
            run.send_signal(sign)
            run.wait(30)
            self.wait_for(lambda: subprocess.run(["ps", "-p", pid], capture_output=True).returncode)
            self.assertEqual(self.folder().exists(), left)
            (self.folder() / "pid").unlink(missing_ok=True)

    def wait_for(self, seen):
        end = time.time() + 30
        while time.time() < end:
            got = seen()
            if got:
                return got
            time.sleep(0.1)
        self.fail("not within 30 s")

    def test_one_repo_in_every_spelling(self):
        self.assertEqual({there.slug(u) for u in ("https://github.com/Acme/shop.git", "git@github.com:acme/shop", "ssh://git@github.com/Acme/Shop.git/")}, {"acme/shop"})

    SIM = "xcrun simctl boot 11111111-1111-1111-1111-111111111111"

    def step(self, text, place=None, cwd=None, his=True):
        """What the hook gets for TEXT, with the placer's answer PLACE."""
        answer = place or {"placements": [{"name": "phone-mac", "local": False}], "refused": {}, "busy": {"desk-mac": "comes last"}}
        real = subprocess.run

        def run(argv, *more, **kw):
            if "place" in argv:
                return subprocess.CompletedProcess(argv, 0, there.json.dumps(answer), "")
            return real(argv, *more, **kw)
        with mock.patch.object(there.machine_allocator, "his_mac", return_value=his), mock.patch.object(there.subprocess, "run", run), \
                mock.patch.object(there.machine_allocator, "read_registry", return_value={"machines": [{"name": "phone-mac", "ssh": "a@phone-mac"}]}), \
                mock.patch.object(there.boundaries, "profile_of", return_value="w"), mock.patch.object(there.boundaries, "profiles", return_value={"w": {"class": "work"}}):
            return there.sim_step(text, str(cwd or self.repo))

    def test_a_simulator_or_xcode_step_goes_to_the_mac_the_placer_names(self):
        walk = Path(tempfile.mkdtemp(dir="/tmp")) / "walk.sh"
        self.addCleanup(there.__dict__.get("shutil", __import__("shutil")).rmtree, walk.parent)
        walk.write_text("set -e\nxcrun simctl launch booted app.x\n")
        (self.repo / "ios").mkdir()
        for text in (self.SIM, "cd no-such-folder; xcrun simctl boot x", "cd ios && xcodebuild test -scheme App", "U=$(xcrun simctl list devices | grep agent); xcrun simctl boot $U", f"cd {self.repo} && timeout 60 xcrun simctl io booted screenshot a.png",
                     "bash -c 'cd ios; xcodebuild build'", f"bash {walk}", f"S={walk.parent}; bash $S/walk.sh", "axe tap --label Next",
                     f"cat > {walk.parent}/new.sh <<'E'\nxcrun simctl boot x\nE\nbash {walk.parent}/new.sh", "python3 ~/.agents/bin/local-capacity.py claim-sim --udid x --owner y"):
            new, why = self.step(text)
            self.assertIsNotNone(new, text)
            self.assertIn("--sim --on phone-mac --dir " + str(self.repo), new)
            self.assertEqual(there.shlex.split(new)[-1], text)
        for text in (f"S=/tmp/x; cd {self.repo}; {self.SIM}", f"date\ncd {self.repo} && {self.SIM}"):  # the project is the first folder it goes to
            self.assertIn(f"--dir {self.repo} ", self.step(text, cwd="/")[0] or "")

    def test_a_command_that_only_speaks_of_simulators_stays_as_it_is(self):
        for text in ("grep -rn 'xcrun simctl boot' references", "rg simctl", 'hc send t1 "then xcrun simctl boot it"', "cat > brief.md <<'E'\nxcrun simctl boot x\nE\ngit status",
                     "git log --grep ios", "date; xcrun simctl list devices | grep Booted", "xcodebuild -version", "axe tap --help", "python3 ~/.agents/bin/local-capacity.py status", "ls ios"):
            self.assertEqual(self.step(text), (None, ""), text)
        self.assertEqual(self.step(self.SIM, his=False), (None, ""), "a Mac for agents runs it itself")

    def test_what_belongs_to_this_mac_stays_and_says_why(self):
        (self.home / "notes.txt").write_text("x")
        for text, why in (("cd ios && xcodebuild archive -scheme App", "signs"), (self.SIM + " && open -a Simulator", "window"), ("git commit -qm x && xcodebuild build", "changes something here"),
                          ("cd ios && xcodebuild build; cat ~/notes.txt", "only on this Mac"), ("npm run local:ios", "local database"), ("docker exec db psql; axe tap --label x", "asks docker"), (self.SIM + "; kill 4711", "changes something here"),
                          ('AGENT_SIM_HERE="he looks at it" ' + self.SIM, "he looks at it")):
            new, said = self.step(text)
            self.assertIsNone(new, text)
            self.assertIn(why, said)

    def test_a_key_never_leaves_this_mac(self):
        box = Path(tempfile.mkdtemp(dir="/tmp")).resolve()
        self.addCleanup(__import__("shutil").rmtree, box)
        for path in (self.repo / ".env", self.repo / ".env.local", box / "push.p8", box / "a.env"):
            path.write_text("secret\n")
            self.assertIn("keys stay on this Mac", self.step(f". {path.name if path.parent == self.repo else path}; " + self.SIM)[1])
            self.assertEqual(there.reads(f"cat {path}", str(self.repo)), set())
        (box / "walk.mjs").write_text("if (process.env.DEBUG) run()\n")
        self.assertIsNotNone(self.step(f"node {box}/walk.mjs; " + self.SIM)[0], "a program that only reads its settings goes")

    def test_no_other_mac_has_room_it_stays_with_the_placers_reason_and_the_folder_stays_with_it(self):
        full = {"placements": [{"name": "desk-mac", "local": True}], "refused": {"box": "needs macOS with Xcode", "phone-mac": "does not answer"}, "busy": {}}
        self.assertEqual(self.step(self.SIM, full), (None, "phone-mac: does not answer"))
        self.assertEqual(self.step(self.SIM), (None, "phone-mac: does not answer"), "its device runs here now")
        there.remember(str(self.repo), "phone-mac")
        for _ in range(2):  # the real machine list is asked: a stand-in for it hid that no second step ever went (1 Jan 2027)
            self.assertIsNotNone(self.step(self.SIM, full)[0], "the built app is there")

    def device(self, home, udid, on=False):
        path = home / there.DEVICES / udid / "device.plist"
        path.parent.mkdir(parents=True)
        path.write_bytes(there.plistlib.dumps({"name": "agent", "UDID": udid, "state": 3 if on else 1}))

    def sim(self, text):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = there.main(["--sim", "--on", "phone-mac", "--dir", str(self.repo), "--", text])
        return code, err.getvalue()

    def test_files_go_along_and_come_back_and_paths_and_devices_fit_there(self):
        box = Path(tempfile.mkdtemp(dir="/tmp")).resolve()
        self.addCleanup(__import__("shutil").rmtree, box)
        self.device(self.home, "AAAA-1")
        (self.other / ".local/bin/xcrun").write_text("""#!/bin/bash\n[ "$2" = list ] && echo '{"devices": {"x": [{"name": "agent", "udid": "BBBB-2"}]}}' || echo "$*" >> "$HOME/calls"\n""")
        (self.other / ".local/bin/xcrun").chmod(0o755)
        (self.repo / ".gitignore").write_text(".env\nnode_modules\n.context\n")
        (self.repo / ".context").mkdir()
        (self.repo / ".context/more.sh").write_text(f"cat {self.repo}/a.txt > {box}/seen.txt\n")
        (box / "walk.sh").write_text(f"bash .context/more.sh; pwd > .context/where.txt; xcrun simctl boot AAAA-1\n")
        text = f"mkdir -p .context/DerivedData && echo big > .context/DerivedData/app && bash {box}/walk.sh && exit 4"
        code, err = self.sim(text)
        self.assertEqual(code, 4, err)
        self.assertEqual((box / "seen.txt").read_text(), "one\n")
        self.assertIn(str(self.other / ".herdr/worktrees/shop"), (self.repo / ".context/where.txt").read_text())
        self.assertFalse((self.repo / ".context/DerivedData").exists(), "what was built stays there")
        self.assertIn("new files came back", err)
        claims = (self.other / "claims").read_text().splitlines()
        self.assertEqual([c.split(" --wait")[0] for c in claims], ["claim-sim --udid BBBB-2 --owner chat-1-sim", "release-sim --udid BBBB-2 --owner chat-1-sim"], "a device that is off is given back")
        # a command that only drives the device sends no folder again, and finds what was built
        code, err = self.sim("xcrun simctl launch AAAA-1 app.x && test -f .context/DerivedData/app")
        self.assertEqual((code, "KiB sent" in err), (0, False), err)
        self.assertEqual((self.other / "calls").read_text(), "simctl boot BBBB-2\nsimctl launch BBBB-2 app.x\n")

    def test_a_device_another_one_has_sends_the_first_step_back_with_the_reason(self):
        (self.other / ".local/bin/xcrun").write_text("""#!/bin/bash\necho '{"devices": {"x": [{"name": "agent", "udid": "BBBB-2"}]}}'\n""")
        (self.other / ".local/bin/xcrun").chmod(0o755)
        (self.other / "taken").touch()
        code, err = self.sim("type xcrun simctl; exit 5")
        self.assertEqual(code, 5)
        self.assertIn("runs on this Mac: phone-mac: taken by chat-2", err)
        there.remember(str(self.repo), "phone-mac", claimed=True, folder=str(self.other / ".herdr/worktrees/shop/run-there-shop-sim"), devices={"agent": "BBBB-2"})
        self.assertEqual(self.sim("type xcrun simctl; exit 5")[0], there.NOT_STARTED, "its built app is there, so it does not start again here")

    def test_a_walk_in_the_notes_folder_goes_with_the_project_the_chat_used_last(self):
        walk = self.home / there.WALKS / "walk-1"
        walk.mkdir(parents=True)
        (walk / "tap.sh").write_text("xcrun simctl launch booted app.x; echo seen > ~/%swalk-1/shot.png\n" % there.WALKS)
        (walk / "report.md").write_text("his words")
        text = f"cd ~/{there.WALKS}walk-1 && bash tap.sh; ls; cat ~/{there.WALKS}walk-1/tap.sh > /dev/null; sleep 9 & kill $!"
        with mock.patch.object(there, "WALK", there.re.compile(r"(?:~|%s|%s)/%s[\w./-]*[\w-]" % (self.home, self.other, there.re.escape(there.WALKS)))):
            self.assertIn("no project folder", self.step(text, cwd=walk)[1])
            there.remember(str(self.repo), "phone-mac", chat="chat-1")
            with mock.patch.object(there, "last_folder", lambda _: self.repo):
                self.assertIn(f"--dir {self.repo} ", self.step(text, cwd=walk)[0])
            self.assertEqual(there.last_folder("chat-1"), self.repo)
            self.assertIsNone(there.last_folder("chat-2"))
            code, err = self.sim(text)
            self.assertIn("1 new files came back", err)
            self.assertEqual((walk / "shot.png").read_text(), "seen\n")
        self.assertFalse((self.other / there.WALKS / "walk-1/report.md").exists(), "a written report stays here")

    def test_the_app_there_reaches_the_server_here_over_one_connection(self):
        ssh = self.home / "bin/ssh"
        ssh.parent.mkdir()
        ssh.write_text(f"""#!/bin/bash
echo "${{*//$'\\n'/ }}" >> "{self.home}/ssh-calls"
case " $* " in *" -O forward "*) [ ! -e "{self.home}/port-taken" ];; *) HOME="{self.other}" exec bash -c "${{@: -1}}";; esac\n""")
        ssh.chmod(0o755)
        with there.socket.socket() as server, mock.patch.object(there.machine_allocator, "ssh_argv", side_effect=lambda _: [str(ssh), "phone-mac"]):
            server.bind(("127.0.0.1", 0)), server.listen()
            port = server.getsockname()[1]
            (self.repo / ".gitignore").write_text("Local.xcconfig\n")
            (self.repo / "ios").mkdir()
            (self.repo / "ios/Local.xcconfig").write_text(f"URL = http:/$()/127.0.0.1:{port}/app\nOFF = http:/$()/127.0.0.1:1099\n")
            self.assertEqual(self.sim("type xcodebuild; cat ios/Local.xcconfig > /dev/null")[0], 0)
            self.assertEqual(self.sim("echo launch")[0], 0)  # a later step names no port, the app still needs it
            (self.home / "port-taken").touch()
            self.assertIn(f"port [{port}] is used by another program", self.sim("echo launch")[1])
        calls = (self.home / "ssh-calls").read_text().splitlines()
        self.assertEqual(sum(f"-O forward -R 127.0.0.1:{port}:127.0.0.1:{port} -o ControlMaster=auto" in c for c in calls), 3)
        self.assertFalse([c for c in calls if "ControlPath=" not in c or ":1099:" in c])

    def test_a_forgotten_device_is_switched_off_but_never_one_that_went_to_another_chat(self):
        gate = self.other / ".agents/bin/local-capacity.py"
        (self.other / ".agents/state").mkdir()
        (self.other / ".local/bin/xcrun").write_text('#!/bin/bash\necho "$*" >> "$HOME/off"\n')
        (self.other / ".local/bin/xcrun").chmod(0o755)
        for owner, off in (("chat-2", False), ("chat-1-sim", True)):
            gate.write_text("import sys\nif sys.argv[1] == 'status':\n    print('simulator claim: BBBB-2 owner=%s')\nelse:\n    sys.exit(1)\n" % owner)
            for _ in range(2):  # a later step starts the time again, and only its own timer counts
                there.shell("phone-mac", there.REST, "BBBB-2", "chat-1-sim", "1", capture_output=True)
            time.sleep(2.5)
            self.assertEqual((self.other / "off").exists() and (self.other / "off").read_text(), off and "simctl shutdown BBBB-2\n", owner)

    def test_a_device_that_already_runs_here_keeps_its_step(self):
        self.device(self.home, "AAAA-1", on=True)
        self.assertEqual(self.step("xcrun simctl launch AAAA-1 app.x"), (None, "its device is already running here"))
        self.assertIsNotNone(self.step("xcrun simctl boot CCCC-3")[0])

    def test_the_folder_there_leaves_when_it_is_gone_here_or_rests_a_day(self):
        self.sim("true")
        left = self.other / ".herdr/worktrees/shop/run-there-shop-sim"
        self.assertTrue(left.is_dir())
        there.sweep()
        self.assertTrue(left.is_dir(), "used today")
        note = there.sim_note(str(self.repo))
        note.write_text(there.json.dumps({**there.json.loads(note.read_text()), "at": 1}))
        there.sweep()
        self.assertFalse(left.exists() or note.exists())

    def test_a_mac_that_does_not_answer_gives_the_step_back(self):
        with mock.patch.object(there, "shell", side_effect=lambda machine, script, *a, **k: subprocess.run(["bash", "-c", "exit 255"], capture_output=True, text=True) if machine else subprocess.run(["bash", "-c", script, "x", *a], **k)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(there.main(["--sim", "--on", "phone-mac", "--dir", str(self.repo), "--", "exit 3"]), 3)
        self.assertIn("runs on this Mac: phone-mac has no clone", err.getvalue())


if __name__ == "__main__":
    unittest.main()
