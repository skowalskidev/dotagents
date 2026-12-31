#!/usr/bin/env python3
"""Herdr updater safety, retries, scheduler integration and health, entirely offline."""
import importlib.util
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import herdr_update as u
import machine_status as status
import machine_health as health
import worker_launch


class Update(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, AGENT_HERDR_UPDATE_STATE=self.tmp.name)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.parts = [{"part": "core", "binary": "/fixture/hc", "version": "0.1.22",
                       "native": True, "method": "hc update"}]

    def execute(self, held=None, fail=None, after="0.1.23"):
        with patch.object(u, "inventory", return_value=self.parts), \
                patch.object(u, "latest", return_value="0.1.23"), \
                patch.object(u, "busy", return_value=held or []), \
                patch.object(u, "staged_core", return_value=contextlib.nullcontext(Path("/staged/core"))), \
                patch.object(u, "running_version", return_value=after), \
                patch.object(u, "command", side_effect=fail) as cmd, \
                patch.object(u, "version", return_value=after):
            result = u.run()
        return result, cmd

    def test_busy_defers_without_mutation_and_next_tick_retries(self):
        row, cmd = self.execute(["t1"])
        self.assertEqual(row["status"], "deferred")
        cmd.assert_not_called()
        row, cmd = self.execute()
        self.assertEqual(row["status"], "ok")
        cmd.assert_called_once_with(["/fixture/hc", "update", "--from", "/staged/core"], timeout=120)
        self.assertEqual(u.read_state()["parts"][0]["version"], "0.1.23")

    def test_failure_and_timeout_persist_and_retry(self):
        for exc in (RuntimeError("update failed"), subprocess.TimeoutExpired("hc", 600)):
            row, _ = self.execute(fail=exc)
            self.assertEqual(row["status"], "failed")
            self.assertEqual(u.read_state()["status"], "failed")
        self.assertEqual(self.execute()[0]["status"], "ok")

    def test_false_success_is_failure(self):
        self.assertEqual(self.execute(after="0.1.22")[0]["status"], "failed")

    def test_current_cli_with_old_running_core_defers_and_then_updates(self):
        self.parts[0].update(version="0.1.23", running="0.1.22")
        self.assertEqual(self.execute(["t-live"])[0]["status"], "deferred")
        row, cmd = self.execute()
        self.assertEqual(row["status"], "ok")
        cmd.assert_called_once_with(["/fixture/hc", "update", "--version", "0.1.23"], timeout=120)
        self.assertEqual(row["parts"][0]["running"], "0.1.23")

    def test_current_and_newer_never_update_or_downgrade(self):
        for value in ("0.1.23", "0.2.0"):
            self.parts[0]["version"] = value
            with patch.object(u, "busy", side_effect=AssertionError("no mutation needed")):
                row, cmd = self.execute()
                self.assertEqual(row["status"], "ok")
                cmd.assert_not_called()
            (Path(self.tmp.name) / "latest.json").unlink()

    def test_daily_cadence_does_not_mask_deferred_or_failed(self):
        u.save(dict(status="ok", verified_at=u.time.time(), parts=[]))
        with patch.object(u, "inventory", side_effect=AssertionError("daily debounce")):
            self.assertEqual(u.run()["status"], "ok")
        for state in ("failed", "deferred"):
            u.save(dict(status=state, verified_at=u.time.time(), parts=[]))
            self.assertEqual(self.execute()[0]["status"], "ok")

    def test_non_native_install_is_not_overwritten(self):
        self.parts[0]["native"] = False
        row, cmd = self.execute()
        self.assertEqual(row["status"], "failed")
        cmd.assert_not_called()

    def test_liveness_fails_closed_and_ignores_other_machines(self):
        for payload in ({}, {"terminals": None}, {"terminals": [{}]}, []):
            with patch.object(u, "command", return_value=json.dumps(payload)):
                with self.assertRaises((RuntimeError, TypeError)):
                    u.busy()
        with patch.object(u, "command", return_value=json.dumps({"terminals": [
                {"address": "other/t1", "state": "live", "status": "working"},
                {"address": "t2", "state": "live", "status": "blocked"},
                {"address": "t3", "state": "live"},
                {"address": "t4", "state": "live", "status": "idle"},
                {"address": "t5", "state": "exited", "status": "working"}]})):
            self.assertEqual(u.busy(), ["t2", "t3"])

    def test_concurrent_pass_cannot_mutate(self):
        import fcntl
        with (Path(self.tmp.name) / "run.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(u, "inventory", side_effect=AssertionError("locked")):
                self.assertEqual(u.run(True)["status"], "locked")

    def test_app_not_installed_on_headless_core_and_liveness_rechecked_per_part(self):
        self.parts.append(dict(part="app", binary="/fixture/app", version="0.1.20", native=True))
        with patch.object(u, "inventory", return_value=self.parts), \
                patch.object(u, "latest", return_value="0.1.23"), \
                patch.object(u, "busy", side_effect=[[], [], ["t-new"]]), \
                patch.object(u, "staged_core", return_value=contextlib.nullcontext(Path("/staged/core"))), \
                patch.object(u, "running_version", return_value="0.1.23"), \
                patch.object(u, "command") as cmd, \
                patch.object(u, "version", return_value="0.1.23"), patch.object(u, "update_app") as app:
            self.assertEqual(u.run()["status"], "deferred")
            cmd.assert_called_once()
            app.assert_not_called()

    def test_app_rechecks_after_downloading_installer(self):
        with patch.object(u, "download", return_value="exit 99"), \
                patch.object(u, "busy", return_value=["t-new"]), patch.object(u, "command") as cmd:
            self.assertFalse(u.update_app())
            cmd.assert_not_called()

    def test_no_inherited_remote_or_session_target(self):
        with patch.dict(os.environ, HC_SESSION="other", HC_ADDRESS="remote/t1", HERDR_RELEASES_URL="bad"):
            env = u.environment()
        self.assertNotIn("HC_SESSION", env)
        self.assertNotIn("HC_ADDRESS", env)
        self.assertNotIn("HERDR_RELEASES_URL", env)

    def test_staging_checksum_failure_never_extracts_or_installs(self):
        manifest = {"version": "0.1.23", "targets": {"linux-x86_64": {
            "url": u.RELEASES + "/core/0.1.23/core.tar.gz", "sha256": "0" * 64}}}
        def download_archive(argv, **kw):
            Path(argv[argv.index("--output") + 1]).write_bytes(b"damaged")
            return ""
        with patch.object(u, "download", return_value=json.dumps(manifest)), \
                patch.object(u.platform, "machine", return_value="x86_64"), patch.object(u.sys, "platform", "linux"), \
                patch.object(u, "command", side_effect=download_archive) as cmd:
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                with u.staged_core("0.1.23"):
                    self.fail("damaged release admitted")
            self.assertEqual(cmd.call_count, 1)

    def test_worker_and_mutation_leases_exclude_each_other(self):
        launcher = str(Path(__file__).with_name("codex-launch.py"))
        with worker_launch.update_admission(None, launcher) as admitted:
            self.assertTrue(admitted)
            with u.mutation_guard() as exclusive:
                self.assertFalse(exclusive)
        with u.mutation_guard() as exclusive:
            self.assertTrue(exclusive)
            with worker_launch.update_admission(None, launcher) as admitted:
                self.assertFalse(admitted)

    def test_pre_update_machine_without_helper_keeps_launching(self):
        launcher = str(Path(self.tmp.name) / "old-config/codex-launch.py")
        with worker_launch.update_admission(None, launcher) as admitted:
            self.assertTrue(admitted)

    def test_present_broken_helper_fails_closed(self):
        helper = Path(self.tmp.name) / "herdr_update.py"
        helper.write_text("raise SystemExit(2)\n")
        with worker_launch.update_admission(None, str(helper.with_name("codex-launch.py"))) as admitted:
            self.assertFalse(admitted)

    def test_startup_idle_and_done_agent_processes_hold_updates(self):
        for state in ("idle", "done", "working", None):
            with patch.object(u, "command", return_value=json.dumps({"terminals": [
                    {"address": "t-new", "agent": "codex", "state": "live", "status": state}]})):
                self.assertEqual(u.busy(), ["t-new"])

    def test_health_reports_stale_and_failed_but_routine_deferral_is_only_status(self):
        for value in ({"status": "failed", "stale": False}, {"status": "ok", "stale": True}):
            findings = health.findings({"box": {"herdr_available": True, "herdr_update": value}})
            self.assertTrue(any(f["kind"].startswith("herdr-update-") for f in findings))
        self.assertFalse(health.findings({"box": {"herdr_available": True,
                                                 "herdr_update": {"status": "ok", "stale": False}}}))
        self.assertFalse(health.findings({"box": {"herdr_available": True,
                                                 "herdr_update": {"status": "deferred", "stale": False}}}))

    def test_status_missing_invalid_and_old_record_stay_visible(self):
        with patch.object(status.Path, "home", return_value=Path(self.tmp.name)):
            self.assertTrue(status.herdr_update_status(1000000)["stale"])
            path = Path(self.tmp.name) / ".agents/state/herdr-update/latest.json"
            path.parent.mkdir(parents=True)
            for content in ("broken", json.dumps({"status": "ok", "verified_at": 1})):
                path.write_text(content)
                self.assertTrue(status.herdr_update_status(1000000)["stale"])
            path.write_text(json.dumps({"status": "deferred", "verified_at": 0, "first_checked_at": 1000000}))
            self.assertFalse(status.herdr_update_status(1000001)["stale"])
            self.assertTrue(status.herdr_update_status(1000000 + 4 * u.DAY)["stale"])

    def test_existing_schedulers_call_one_shared_updater(self):
        here = Path(__file__).resolve().parent
        self.assertIn("herdr_update.scheduled()", (here / "nightly_learning.py").read_text())
        self.assertIn("OnCalendar=hourly", (here / "session-reaper.py").read_text())

    def test_a_machine_that_never_checked_is_checked_by_the_pass_the_home_machine_starts(self):
        spec = importlib.util.spec_from_file_location("session_reaper", Path(__file__).resolve().parent / "session-reaper.py")
        reaper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reaper)
        self.parts[0].update(version="0.1.23", running="0.1.23")
        for event in ("Hourly", "Nightly", "Wake", "Timer"):
            with self.subTest(event), tempfile.TemporaryDirectory() as home:
                record = Path(home) / ".agents/state/herdr-update"
                now = time.time()
                with patch.dict(os.environ, AGENT_HERDR_UPDATE_STATE=str(record), AGENT_HERDR_UPDATE="on"), patch.object(Path, "home", return_value=Path(home)), \
                        patch.object(u, "inventory", return_value=self.parts), patch.object(u, "latest", return_value="0.1.23") as asked, \
                        patch.object(reaper, "STATE", Path(home) / "reaper"), patch.object(reaper, "docker_firewall", return_value=None), \
                        patch.object(reaper, "pressure_park", return_value=None), patch.object(reaper, "supervise"), \
                        patch.object(reaper, "machine_turn", return_value=contextlib.nullcontext(False)), contextlib.redirect_stdout(io.StringIO()):
                    self.assertTrue(status.herdr_update_status(now)["stale"])
                    reaper.tick(event)
                    self.assertFalse(status.herdr_update_status(now + 60)["stale"])
                    self.assertEqual(status.herdr_update_status(now + 60)["parts"][0]["latest"], "0.1.23")
                    reaper.tick(event)
                    asked.assert_called_once()  # a day long the next passes ask nobody


if __name__ == "__main__":
    unittest.main()
