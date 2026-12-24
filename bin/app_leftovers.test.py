#!/usr/bin/env python3
"""bin/app_leftovers.py through the real sweep of bin/ended_sessions.py, in a throwaway home folder. Every case names what
a wrong sweep would cost: an app he still uses, unpushed work, a note saved nowhere else, or an SSH config he did not edit
himself."""
import importlib.util
import json
import os
import plistlib
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import app_leftovers as a  # noqa: E402
import ended_sessions as e  # noqa: E402

spec = importlib.util.spec_from_file_location("_ended_sessions_test", BIN / "ended_sessions.test.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
TODAY, ID = time.strftime("%Y-%m-%d"), "com.example.workspaces"


class Apps(unittest.TestCase):
    clone, sweep = fixture.Sweep.clone, fixture.Sweep.sweep

    def setUp(self):
        fixture.Sweep.setUp(self)
        self.running = ["Finder"]
        for p in (patch.object(a, "HOME", self.home), patch.object(a, "MAC", True),
                  patch.object(a, "STATE", self.home / "apps.json", create=True),
                  patch.object(a, "APP_DIRS", (self.home / "Applications",)), patch.object(a, "spotlight", return_value=[]),
                  patch.object(a, "LAUNCH_DIRS", (self.home / "Library/LaunchAgents",)),
                  patch("supervisor.ps_table", lambda: {n: {"name": x} for n, x in enumerate(self.running)}),
                  patch.object(e, "open_paths", return_value={"/dev/null"}),
                  patch.object(e, "programs", return_value={})):
            p.start()
            self.addCleanup(p.stop)
        self.data = self.home / "Library/Application Support" / ID
        self.data.mkdir(parents=True)
        (self.data / "db.json").write_text("data")
        self.work = self.home / "example-workspaces"
        self.work.mkdir()
        self.record()

    def record(self, **changes):
        row = {"name": "Example Workspaces", "bundleId": ID, "removed": TODAY, "marks": ["example_workspaces_config"],
               "folders": ["~/example-workspaces", f"~/Library/Application Support/{ID}"], **changes}
        (self.home / "id.json").write_text(json.dumps({"workOrgMatch": "our-org", "removedApps": [row]}))

    def bundle(self, name, ident):
        path = self.home / "Applications" / f"{name}.app" / "Contents"
        path.mkdir(parents=True)
        (path / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": ident}))
        return path.parent

    def apps(self, dry=False, hours=0):
        return self.sweep(hours, dry)["apps"]

    def test_a_removed_apps_folders_move_to_the_holding_folder_and_a_second_run_does_nothing(self):
        self.clone("pushed", where=self.work)
        other = self.home / "example-workspaces-2"
        other.mkdir()
        out = self.apps(dry=True)
        self.assertEqual(out["moved"], sorted([str(self.data), str(self.work)]))
        self.assertTrue(self.data.exists() and self.work.exists() and not e.HOLD.exists(), "a dry run only lists")
        self.assertEqual(a.session_line(), [])
        self.assertEqual(self.apps()["moved"], out["moved"])
        self.assertFalse(self.data.exists() or self.work.exists())
        held = next(e.HOLD.glob("*")) / str(self.data).strip("/")
        self.assertEqual((held / "db.json").read_text(), "data", "it can still be taken back")
        self.assertTrue(other.exists(), "a folder with a similar name is nobody's record")
        self.assertEqual(self.apps(hours=1), {"moved": [], "kept": {}, "not_gone": {}, "tell": [], "proposed": []})
        self.apps(hours=24 * 8)
        self.assertFalse(held.exists(), "the holding folder keeps its own seven days")

    def test_app_folders_stand_on_the_pass_own_list_and_wait_to_be_read_too(self):
        with patch.object(e, "DELETES", False):
            out = self.apps()
            self.assertEqual((out["moved"], self.data.exists()), ([str(self.work)], True))
            self.assertIn("db.json", out["kept"][str(self.data)])
            rows = json.loads((self.home / e.LISTING).read_text())
            self.assertEqual(([r["path"] for r in rows["goes"]], [r["path"] for r in rows["waits"]]),
                             ([str(self.work)], [str(self.data)]))
            e.mark_read([str(self.data)])
            self.assertEqual(self.apps(hours=1)["moved"], [str(self.data)])

    def test_an_app_that_is_still_here_loses_nothing(self):
        app = self.home / "Applications/Tools/Renamed.app/Contents"
        app.mkdir(parents=True)
        (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": ID}))
        self.assertIn("still installed", self.apps()["not_gone"]["Example Workspaces"])
        (app / "Info.plist").unlink()
        with patch.object(a, "spotlight", return_value=["/Volumes/x/Example.app"]):
            self.assertIn("still installed", self.apps()["not_gone"]["Example Workspaces"])
        with patch.object(a, "spotlight", side_effect=OSError("no index")):
            self.assertIn("not checked", self.apps()["not_gone"]["Example Workspaces"])
        self.running.append("Example Workspaces Helper")
        self.assertIn("running", self.apps()["not_gone"]["Example Workspaces"])
        self.running[:] = []
        self.assertIn("not checked", self.apps()["not_gone"]["Example Workspaces"])
        self.running.append("Finder")
        a.LAUNCH_DIRS[0].mkdir(parents=True)
        (a.LAUNCH_DIRS[0] / "x.plist").write_bytes(plistlib.dumps({"Label": "x", "ProgramArguments": ["/Example Workspaces.app/run"]}))
        self.assertIn("started by", self.apps()["not_gone"]["Example Workspaces"])
        self.assertTrue(self.data.exists() and self.work.exists())

    def test_nothing_moves_without_a_full_record_or_while_the_sweep_is_held(self):
        for changes in ({"removed": "last week"}, {"removed": "2999-01-01"}, {"bundleId": ""}, {"name": ""}):
            self.record(**changes)
            self.assertEqual((self.apps()["moved"], len(self.apps()["not_gone"])), ([], 1), changes)
        self.record()
        with patch.object(e, "held", return_value="waiting"):
            self.assertEqual(a.sweep(fixture.reaper, False, time.time(), set()), {"held": "waiting"})
        helper = Path(a.LAUNCH_DIRS[0]) / "helper.plist"
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text("not a plist")
        out = self.apps()
        self.assertEqual(out["moved"], [])
        self.assertIn("unreadable", "".join(out["not_gone"].values()))
        helper.unlink()
        listdir = a.os.listdir
        def unreadable(path="."):
            if Path(path) == helper.parent:
                raise PermissionError(13, "not allowed")
            return listdir(path)
        with patch.object(a.os, "listdir", side_effect=unreadable):
            out = self.apps()
        self.assertEqual((out["moved"], len(out["not_gone"])), ([], 1), "a launch folder nobody can read counted as empty")
        (self.home / "id.json").write_text("{}")
        self.assertEqual(self.apps()["moved"], [])
        self.assertTrue(self.data.exists() and self.work.exists())

    def test_unsaved_work_a_newer_file_an_open_file_and_a_shared_place_are_only_told(self):
        def why(path, **changes):
            self.record(**changes)
            out = self.apps()
            self.assertTrue(Path(path).exists(), out)
            self.assertIn(str(Path(path)).replace(str(self.home), "~"), "".join(out["tell"]))
            return out["kept"][str(path)]
        ahead = self.clone("ahead", where=self.work, pushed=False)
        self.assertIn("unpushed", why(self.work))
        fixture.git(ahead, "push", "-q", "-f", "origin", "main:ahead")
        (ahead / "new.txt").write_text("x")
        self.assertIn("uncommitted", why(self.work))
        (ahead / "new.txt").unlink()
        fixture.git(ahead, "worktree", "add", "-q", "--detach", str(self.home / "elsewhere"))
        self.assertIn("worktree elsewhere", why(self.work))
        fixture.git(ahead, "worktree", "remove", str(self.home / "elsewhere"))
        fixture.git(self.work, "init", "-q", "--bare", "store")
        self.assertIn("bare git", why(self.work))
        e.shutil.rmtree(self.work / "store")
        with patch.object(e, "open_paths", return_value={str(self.work / "log")}):
            self.assertIn("open", why(self.work))
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "db.json").write_text("written by something else")
        self.assertIn("newer", why(self.data, removed="2026-01-31"))
        for shared in ("~/Library", "~/Library/Application Support", "~/.ssh/example_workspaces_config", "~/linked"):
            path = self.home / shared[2:]
            path.parent.mkdir(exist_ok=True)
            if shared == "~/linked":
                path.symlink_to(self.repo)
            elif ".ssh" in shared:
                path.write_text("Host x")
            self.assertTrue(why(path, folders=[shared]))
        self.record(folders=["/", "~", "~/..", str(self.base / "tmp")])
        self.assertEqual(self.apps()["moved"], [])

    def test_a_file_of_his_own_that_is_saved_nowhere_else_keeps_its_folder_and_is_named(self):
        note = self.work / "notes.txt"
        note.write_text("only here")
        out = self.apps()
        self.assertEqual(out["kept"], {str(self.work): f"{note} is saved nowhere else"})
        self.assertIn("~/example-workspaces/notes.txt is saved nowhere else", a.session_line()[0])
        self.assertEqual(note.read_text(), "only here")
        note.unlink()
        repo = self.clone("pushed", where=self.work)
        (repo / ".git/info").mkdir(exist_ok=True)
        (repo / ".git/info/exclude").write_text(".env\nnode_modules/\nout/\n*.tsbuildinfo\n")
        for name in (".env", "node_modules/x/readme.md", "out/page.html", "app.tsbuildinfo"):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text("x")
        self.assertEqual(self.apps(hours=1)["kept"], {str(self.work): f"{repo / '.env'} is saved nowhere else"}, "git hides it")
        (repo / ".env").unlink()
        self.assertEqual(self.apps(hours=2)["moved"], [str(self.work)], "packages and build output can be made again")

    def test_each_moved_folder_is_told_once_with_its_place_and_its_last_day(self):
        self.apps()
        batch = next(e.HOLD.glob("*"))
        lines = a.session_line()
        self.assertEqual(len(lines), 2, lines)
        day = time.strftime("%Y-%m-%d", time.localtime(time.time() + e.HOLD_D * 86400))
        for path in (self.data, self.work):
            place = "~/" + str((batch / str(path).strip("/")).relative_to(self.home))
            self.assertTrue([x for x in lines if place in x and day in x and a.short(path) in x], (place, lines))
        self.assertEqual(a.session_line(), [], "once")
        self.apps(hours=1)
        self.assertEqual(a.session_line(), [], "a later sweep does not tell it again")

    def test_an_app_missing_in_two_sweeps_a_day_apart_is_proposed_once_and_nothing_moves(self):
        (self.home / "id.json").write_text("{}")
        self.bundle("Other", "com.example.other")
        logs = self.home / "Library/Logs" / ID
        logs.mkdir(parents=True)
        mine = self.bundle("Example Workspaces", ID)
        with patch.object(a, "cask_paths", return_value=[f"~/Library/Logs/{ID}", "~/Library/Logs/not-there"]):
            self.assertEqual(self.apps()["proposed"], [])
            e.shutil.rmtree(mine)
            self.assertEqual(self.apps(hours=1)["proposed"], [], "an update takes it away for a moment")
            self.assertEqual(self.apps(hours=24)["proposed"], [], "23 hours are not a day")
            self.bundle("Example Workspaces", ID)
            self.apps(hours=26)
            e.shutil.rmtree(mine)
            self.assertEqual(self.apps(hours=30)["proposed"], [], "it was back in between, so the day starts again")
            (self.home / "Applications").rename(self.home / "unmounted")
            self.assertEqual(self.apps(hours=60)["proposed"], [], "no application folder says nothing about any app")
            (self.home / "unmounted").rename(self.home / "Applications")
            self.assertEqual(self.apps(dry=True, hours=61)["proposed"], self.apps(hours=61)["proposed"], "a dry run saves nothing")
            line = a.session_line()
            self.assertEqual(len(line), 1, line)
            for part in (f"Example Workspaces ({ID})", a.short(self.data), f"~/Library/Logs/{ID}", "Say yes"):
                self.assertIn(part, line[0])
            self.assertNotIn("not-there", line[0])
            self.assertEqual((self.apps(hours=90)["proposed"], a.session_line()), ([], []), "once")
        self.assertTrue(self.data.exists() and logs.exists() and not e.HOLD.exists(), "nobody recorded it")

    def test_a_vanished_app_that_runs_elsewhere_or_is_recorded_already_is_not_proposed(self):
        self.bundle("Other", "com.example.other")
        (self.home / "id.json").write_text("{}")
        mine = self.bundle("Example Workspaces", ID)
        self.apps()
        e.shutil.rmtree(mine)
        self.apps(hours=1)
        with patch.object(a, "spotlight", return_value=["/Volumes/x/Example Workspaces.app"]):
            self.assertEqual(self.apps(hours=30)["proposed"], [])
        self.record(folders=[])
        self.assertEqual(self.apps(hours=31)["proposed"], [])

    def test_ssh_and_tool_config_lines_are_told_by_number_and_never_changed(self):
        ssh, rc = self.home / ".ssh/config", self.home / ".zshrc"
        ssh.parent.mkdir()
        text = "Host a\n  User secret-user\nInclude ~/.ssh/example_workspaces_config\nHost my-example_workspaces_config\n"
        ssh.write_text(text)
        rc.write_text(f'export PATH="$HOME/example-workspaces/bin:$PATH"\nexport A=~/example-workspaces-2\nexport B={self.work}\n')
        before = ssh.stat().st_mtime_ns
        line = "Example Workspaces is uninstalled but left something: delete line 3 of ~/.ssh/config; delete lines 1, 3 of ~/.zshrc"
        self.assertEqual(self.apps()["tell"], [line])
        self.assertEqual(a.session_line()[0], line)
        self.assertEqual((ssh.read_text(), ssh.stat().st_mtime_ns), (text, before))
        self.assertEqual(a.session_line(), [line])
        ssh.write_text("Host a\n")
        rc.unlink()
        self.assertEqual(a.session_line(), [], "a line he deleted is not told again")
        self.assertEqual(self.apps()["tell"], [])

    def test_the_cask_adds_only_exact_paths_that_carry_the_bundle_id(self):
        zap = [{"trash": [f"~/Library/Caches/{ID}", f"~/Library/Logs/{ID}*", "~/.shared"], "rmdir": "~/.x"},
               {"delete": f"/Library/{ID}"}]
        reply = json.dumps({"casks": [{"artifacts": [{"app": ["Example.app"]}, {"zap": zap}]}]})
        with patch.object(a.subprocess, "run", return_value=a.subprocess.CompletedProcess([], 0, reply, "")) as brew:
            self.assertEqual(a.cask_paths({"bundleId": ID, "cask": "example"}), [f"~/Library/Caches/{ID}", f"/Library/{ID}"])
            self.assertEqual(a.cask_paths({"bundleId": ID, "cask": "--zap"}), [])
            self.assertEqual(brew.call_count, 1)
        with patch.object(a.subprocess, "run", side_effect=OSError):
            self.assertEqual(a.cask_paths({"bundleId": ID, "cask": "example"}), [])


if __name__ == "__main__":
    unittest.main()
