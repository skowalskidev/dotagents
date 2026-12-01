#!/usr/bin/env python3
"""host_platform.py on Darwin and Linux fixtures: capabilities, `has` exit codes and reasons."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).with_name('host_platform.py')
DARWIN = {'os': 'macos', 'machine': 'arm64', 'capabilities': {
    'macos': True, 'ios-simulator': True, 'android-emulator': True, 'launchd': True, 'lockf': True,
    'homebrew': True, 'apt': False, 'zsh-login': True, 'taskpolicy': True}}
LINUX = {'os': 'linux', 'machine': 'x86_64', 'capabilities': {'apt': True}}


class HostPlatformTests(unittest.TestCase):
    def run_probe(self, fixture, *args):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump(fixture, handle)
        self.addCleanup(os.unlink, handle.name)
        env = dict(os.environ, AGENT_HOST_PLATFORM_FIXTURE=handle.name)
        return subprocess.run([sys.executable, str(SOURCE), *args], capture_output=True, text=True, env=env)

    def test_darwin_has_every_native_capability(self):
        for cap in ('macos', 'ios-simulator', 'lockf', 'launchd', 'zsh-login'):
            with self.subTest(cap=cap):
                self.assertEqual(self.run_probe(DARWIN, 'has', cap).returncode, 0)

    def test_linux_lacks_macos_capabilities_and_says_where_ios_goes(self):
        result = self.run_probe(LINUX, 'has', 'ios-simulator')
        self.assertEqual(result.returncode, 1)
        self.assertIn('not available on this host (linux)', result.stderr)
        self.assertIn('Mac host', result.stderr)
        for cap in ('macos', 'lockf', 'launchd', 'homebrew', 'android-emulator'):
            with self.subTest(cap=cap):
                self.assertEqual(self.run_probe(LINUX, 'has', cap).returncode, 1)
        self.assertEqual(self.run_probe(LINUX, 'has', 'apt').returncode, 0)

    def test_unknown_capability_is_a_usage_error(self):
        self.assertEqual(self.run_probe(LINUX, 'has', 'teleport').returncode, 2)

    def test_summary_and_json_name_the_os(self):
        self.assertIn('host: linux', self.run_probe(LINUX).stdout)
        self.assertEqual(json.loads(self.run_probe(DARWIN, '--json').stdout)['os'], 'macos')

    def test_live_probe_matches_this_host(self):
        env = {k: v for k, v in os.environ.items() if k != 'AGENT_HOST_PLATFORM_FIXTURE'}
        data = json.loads(subprocess.run([sys.executable, str(SOURCE), '--json'], capture_output=True,
                                         text=True, env=env, check=True).stdout)
        self.assertEqual(data['capabilities']['macos'], sys.platform == 'darwin')


class HardwareAndLoadTests(unittest.TestCase):
    def test_audit_json_adds_hardware_and_keeps_probe_keys(self):
        out = subprocess.run([sys.executable, str(SOURCE), '--audit-json'], capture_output=True, text=True)
        data = json.loads(out.stdout)
        self.assertTrue({'os', 'machine', 'capabilities', 'hardware'} <= set(data))
        self.assertTrue({'cores', 'ram_gib', 'disk_free_gib', 'gpu'} <= set(data['hardware']))
        self.assertGreaterEqual(data['hardware']['cores'], 1)

    def test_load_json_reports_live_load_with_null_for_unmeasured(self):
        out = subprocess.run([sys.executable, str(SOURCE), '--load-json'], capture_output=True, text=True)
        data = json.loads(out.stdout)
        self.assertTrue({'load_per_core', 'mem_available_gib', 'steal_percent', 'agents', 'cores', 'ram_gib'} <= set(data))
        if not Path('/proc/stat').exists():
            self.assertIsNone(data['steal_percent'])

    def test_load_fixture_replaces_the_probe(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as handle:
            json.dump({'load_per_core': 9.9}, handle)
        self.addCleanup(os.unlink, handle.name)
        env = dict(os.environ, AGENT_HOST_LOAD_FIXTURE=handle.name)
        out = subprocess.run([sys.executable, str(SOURCE), '--load-json'], capture_output=True, text=True, env=env)
        self.assertEqual(json.loads(out.stdout)['load_per_core'], 9.9)


if __name__ == '__main__':
    unittest.main()
