#!/usr/bin/env python3
"""Offline Claude launcher checks with temporary projects and fake binaries."""
import contextlib
import fcntl
import io
import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).with_name('claude-launch.py')
SPEC = importlib.util.spec_from_file_location('claude_launcher_under_test', SOURCE)
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='claude-launch-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.project = self.base / 'repo'
        self.nested = self.project / 'src'
        self.nested.mkdir(parents=True)
        self.home = self.base / 'home'
        self.home.mkdir()
        self.addCleanup(patch.stopall)
        patch.object(Path, 'home', return_value=self.home).start()
        patch.dict(os.environ, {'HOME': str(self.home), 'PATH': os.defpath}, clear=True).start()
        subprocess.run(['git', 'init', '-q', str(self.project)], check=True)

    def test_excludes_project_and_ancestor_instructions_but_not_personal_sources(self):
        patterns = launcher.exclusion_patterns(self.nested)
        root = self.project.resolve()
        self.assertIn(str(root / 'AGENTS.md'), patterns)
        self.assertIn(str(root / 'CLAUDE.local.md'), patterns)
        self.assertIn(str(root / '**/.claude/rules/**'), patterns)
        self.assertIn(str(root / '**/AGENTS.md'), patterns)
        self.assertNotIn(str(self.home / '.agents/CLAUDE.md'), patterns)

    def test_settings_merge_preserves_caller_options_and_exclusions(self):
        settings_file = self.base / 'settings.json'
        settings_file.write_text(json.dumps({'env': {'FIXTURE': 'yes'},
                                             'claudeMdExcludes': ['/caller/rule.md']}))
        settings, args = launcher.merged_settings(
            ['--settings', str(settings_file), '--model', 'fixture'],
            self.nested, ['/repo/AGENTS.md'])
        self.assertEqual(settings['env'], {'FIXTURE': 'yes'})
        self.assertEqual(settings['claudeMdExcludes'], ['/caller/rule.md', '/repo/AGENTS.md'])
        self.assertEqual(args, ['--model', 'fixture'])

    def test_private_settings_are_not_in_argv_and_are_removed_on_exit(self):
        binary = self.base / 'stub-claude'
        output = self.base / 'observed.json'
        binary.write_text('#!' + sys.executable + '\nimport json,sys\nfrom pathlib import Path\n'
                          'Path(sys.argv[-1]).write_text(json.dumps({"argv":sys.argv[1:],'
                          '"settings":json.loads(Path(sys.argv[2]).read_text())}))\n')
        binary.chmod(0o700)
        status = launcher.run_with_settings(str(binary), [str(output)],
                                            {'env': {'SECRET_FIXTURE': 'private'}}, self.nested)
        self.assertEqual(status, 0)
        observed = json.loads(output.read_text())
        self.assertEqual(observed['settings']['env']['SECRET_FIXTURE'], 'private')
        self.assertNotIn('SECRET_FIXTURE', ' '.join(observed['argv']))
        self.assertFalse(Path(observed['argv'][1]).exists())

    def test_supervisor_forwards_signal_and_cleans_private_settings(self):
        binary = self.base / 'waiting-claude'
        marker = self.base / 'settings-path'
        binary.write_text('#!' + sys.executable + '\nimport signal,sys,time\nfrom pathlib import Path\n'
                          'Path(sys.argv[-1]).write_text(sys.argv[2])\n'
                          'signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n'
                          'print("ready", flush=True)\n'
                          'while True: time.sleep(0.05)\n')
        binary.chmod(0o700)
        runner = ('import importlib.util,sys\n'
                  'from pathlib import Path\n'
                  'sys.path.insert(0,str(Path(sys.argv[1]).parent))\n'
                  's=importlib.util.spec_from_file_location("launcher",sys.argv[1])\n'
                  'm=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n'
                  'sys.exit(m.run_with_settings(sys.argv[2],[sys.argv[3]],{"fixture":True},Path(sys.argv[4])))\n')
        parent = subprocess.Popen([sys.executable, '-c', runner, str(SOURCE), str(binary),
                                   str(marker), str(self.nested)], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(select.select([parent.stdout], [], [], 5)[0], 'child did not become ready')
            self.assertEqual(parent.stdout.readline().strip(), 'ready')
            time.sleep(0.1)
            parent.send_signal(signal.SIGTERM)
            _, errors = parent.communicate(timeout=5)
            self.assertEqual(parent.returncode, 0, errors)
            self.assertFalse(Path(marker.read_text()).exists())
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait()

    def test_supervisor_kills_only_stubborn_child_after_grace(self):
        binary = self.base / 'stubborn-claude'
        marker = self.base / 'stubborn-settings-path'
        binary.write_text('#!' + sys.executable + '\nimport os,signal,sys,time\nfrom pathlib import Path\n'
                          'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                          'Path(sys.argv[-1]).write_text(sys.argv[2])\n'
                          'print("ready", flush=True)\n'
                          'while True: time.sleep(0.05)\n')
        binary.chmod(0o700)
        runner = ('import importlib.util,sys\nfrom pathlib import Path\n'
                  'sys.path.insert(0,str(Path(sys.argv[1]).parent))\n'
                  's=importlib.util.spec_from_file_location("launcher",sys.argv[1])\n'
                  'm=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n'
                  'm.TERMINATION_GRACE_SECONDS=0.2\n'
                  'sys.exit(m.run_with_settings(sys.argv[2],[sys.argv[3]],{"fixture":True},Path(sys.argv[4])))\n')
        parent = subprocess.Popen([sys.executable, '-c', runner, str(SOURCE), str(binary),
                                   str(marker), str(self.nested)], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(select.select([parent.stdout], [], [], 5)[0], 'child did not become ready')
            self.assertEqual(parent.stdout.readline().strip(), 'ready')
            time.sleep(0.1)
            parent.send_signal(signal.SIGTERM)
            parent.communicate(timeout=5)
            self.assertNotEqual(parent.returncode, 0)
            self.assertFalse(Path(marker.read_text()).exists())
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait()

    def test_sigint_does_not_start_termination_deadline(self):
        binary = self.base / 'interactive-claude'
        marker = self.base / 'interactive-settings-path'
        binary.write_text('#!' + sys.executable + '\nimport signal,sys,time\nfrom pathlib import Path\n'
                          'signal.signal(signal.SIGINT, signal.SIG_IGN)\n'
                          'signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n'
                          'Path(sys.argv[-1]).write_text(sys.argv[2])\n'
                          'print("ready", flush=True)\n'
                          'while True: time.sleep(0.05)\n')
        binary.chmod(0o700)
        runner = ('import importlib.util,sys\nfrom pathlib import Path\n'
                  'sys.path.insert(0,str(Path(sys.argv[1]).parent))\n'
                  's=importlib.util.spec_from_file_location("launcher",sys.argv[1])\n'
                  'm=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n'
                  'm.TERMINATION_GRACE_SECONDS=0.2\n'
                  'sys.exit(m.run_with_settings(sys.argv[2],[sys.argv[3]],{"fixture":True},Path(sys.argv[4])))\n')
        parent = subprocess.Popen([sys.executable, '-c', runner, str(SOURCE), str(binary),
                                   str(marker), str(self.nested)], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(select.select([parent.stdout], [], [], 5)[0], 'child did not become ready')
            self.assertEqual(parent.stdout.readline().strip(), 'ready')
            parent.send_signal(signal.SIGINT)
            time.sleep(0.5)
            self.assertIsNone(parent.poll())
            parent.send_signal(signal.SIGTERM)
            parent.communicate(timeout=5)
            self.assertEqual(parent.returncode, 0)
            self.assertFalse(Path(marker.read_text()).exists())
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait()

    def test_disabled_policy_passes_arguments_through_and_enabled_adds_settings(self):
        binary = self.base / 'claude'
        binary.write_text('fixture')
        binary.chmod(0o700)
        with patch.object(launcher, 'project', return_value=(None, {}, 'personal')), \
             patch.object(launcher, 'executable', return_value=str(binary)), \
             patch.object(launcher.os, 'chdir'), patch.object(launcher.os, 'execve') as execute, \
             patch.object(launcher.sys, 'argv', ['claude-launch.py', '--version']):
            launcher.launch()
        self.assertEqual(execute.call_args.args[1], [str(binary), '--version'])
        with patch.object(launcher, 'project', return_value=(None, {'ignoreProjectInstructions': True}, 'personal')), \
             patch.object(launcher, 'executable', return_value=str(binary)), \
             patch.object(launcher, 'run_with_settings', return_value=0) as run, \
             patch.object(launcher.sys, 'argv', ['claude-launch.py', '--version']):
            with self.assertRaises(SystemExit) as caught:
                launcher.launch()
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(run.call_args.args[1], ['--version'])
        self.assertIn('claudeMdExcludes', run.call_args.args[2])

    def test_a_terminal_chat_drops_the_mark_of_the_program_that_opened_it(self):
        binary = self.base / 'claude'
        binary.write_text('fixture')
        binary.chmod(0o700)
        for argv, terminal, kept in (([], True, False), (['-p', 'brief'], True, True), (['--input-format', 'stream-json'], False, True)):
            with patch.dict(os.environ, {'CLAUDE_CODE_ENTRYPOINT': 'sdk-cli'}), \
                 patch.object(launcher, 'project', return_value=(None, {}, 'personal')), \
                 patch.object(launcher, 'executable', return_value=str(binary)), patch.object(launcher.sys, 'stdin') as stdin, \
                 patch.object(launcher.os, 'chdir'), patch.object(launcher.os, 'execve') as execute, \
                 patch.object(launcher.sys, 'argv', ['claude-launch.py', *argv]):
                stdin.isatty.return_value = terminal
                launcher.launch()
            self.assertEqual('CLAUDE_CODE_ENTRYPOINT' in execute.call_args.args[2], kept, argv)

    def test_print_runs_are_marked_as_delegated_workers_and_streaming_sessions_are_not(self):
        binary = self.base / 'claude'
        binary.write_text('fixture')
        binary.chmod(0o700)
        for argv, marked in ((['-p', 'brief'], True), (['--print', 'brief'], True),
                             (['--output-format', 'stream-json', '--input-format', 'stream-json'], False),
                             (['--', '-p'], False)):
            os.environ.pop('AGENT_DELEGATED_WORKER', None)
            with patch.object(launcher, 'project', return_value=(None, {}, 'personal')), \
                 patch.object(launcher, 'executable', return_value=str(binary)), \
                 patch.object(launcher.os, 'chdir'), patch.object(launcher.os, 'execve') as execute, \
                 patch.object(launcher.sys, 'argv', ['claude-launch.py', *argv]):
                launcher.launch()
            self.assertEqual(execute.call_args.args[2].get('AGENT_DELEGATED_WORKER') == '1', marked, argv)

    def test_claude_worker_launch_carries_the_worker_page_outside_task_text(self):
        patch.dict(os.environ, {'AGENT_WORKER_LAUNCH_ID': 'fixture-launch'}).start()
        import agent_runtime
        shared = self.base / 'shared'
        page = shared / 'skills/sk/skills/work-worker/SKILL.md'
        page.parent.mkdir(parents=True)
        page.write_text('---\nname: work-worker\ndescription: Worker role\n---\n'
                        '# Worker\n## File operations\n\nDO preserve the fixture safeguard.\n')
        roles = shared / 'contracts/agent_roles.json'
        roles.parent.mkdir()
        roles.write_text(json.dumps({'roles': [{'role': 'worker', 'skill': 'work-worker'}]}))
        for ignored in (False, True):
            os.environ.pop('AGENT_DELEGATED_WORKER', None)
            with patch.object(launcher, 'ROOT', shared), \
                 patch.object(launcher, 'project', return_value=(None, {'ignoreProjectInstructions': ignored}, 'personal')), \
                 patch.object(launcher, 'executable', return_value='/fixture/claude'), \
                 patch.object(launcher, 'lower_worker_priority'), patch.object(launcher.os, 'chdir'), \
                 patch.object(launcher.os, 'execve'), patch.object(launcher, 'run_with_settings', return_value=0), \
                 patch.object(launcher.sys, 'argv', ['claude-launch.py', '-p', 'literal task']):
                try:
                    launcher.launch()
                except SystemExit as status:
                    self.assertEqual(status.code, 0)
            self.assertEqual(os.environ['AGENT_DELEGATED_WORKER'], '1')
            for event, source, expected in (('SessionStart','startup',1), ('SessionStart','resume',1),
                                            ('SessionStart','compact',1), ('SubagentStart','startup',0)):
                output = io.StringIO()
                with patch.object(agent_runtime, 'ROOT', shared), \
                     patch.object(agent_runtime, 'project', return_value=(None, {}, 'personal')), \
                     patch.object(agent_runtime.sys, 'argv', ['agent_runtime.py', 'policy-hook']), \
                     patch.object(agent_runtime.sys, 'stdin', io.StringIO(json.dumps({'cwd': str(self.project), 'hook_event_name': event, 'source': source}))), \
                     contextlib.redirect_stdout(output):
                    agent_runtime.main()
                result = json.loads(output.getvalue()).get('hookSpecificOutput', {})
                if expected:
                    self.assertEqual(result['hookEventName'], event)
                self.assertEqual(result.get('additionalContext','').count('DO preserve the fixture safeguard.'), expected,
                                 (event, source))

    def paged_launch(self, argv, listed='PAGE', switch=True, **env):
        """(argv, settings, environment) Claude Code was started with, from a real launch() on a fake build."""
        import agent_setup
        shared, seen = (self.base / 'shared').resolve(), []
        (shared / 'worker-pages/start').mkdir(parents=True, exist_ok=True)
        page = shared / 'worker-pages/start/CLAUDE.md'
        page.write_text('start rules')
        build, asked = self.base / 'claude', self.base / 'asked'
        rows = {'PAGE': [page], 'NONE': [], 'BOTH': [page, '/h/rules/a.md']}[listed]
        table = ''.join(f'| Project | {row} | 7.7k |\n' for row in rows)
        build.write_text(f'#!/bin/sh\necho "$@" >> {asked}\ncat <<X\n### Memory Files\n\n{table}\nX\n')
        build.chmod(0o755)
        on = self.base / 'switch'
        on.write_text('') if switch else on.unlink(missing_ok=True)
        os.environ.update({'AGENT_WORKER_LAUNCH_ID': 'one', 'AGENT_WORKER_ROLE': 'implementer', 'AGENT_PROMPT_STATE': str(self.base / 'state'),
                           agent_setup.START_SWITCH_AT: str(on), **env})
        ran = lambda binary, args, settings, cwd: seen.append((args, settings, dict(os.environ))) or 0
        with patch.object(launcher, 'ROOT', shared), patch.object(launcher, 'project', return_value=(None, {}, 'personal')), \
             patch.object(launcher, 'executable', return_value=str(build)), patch.object(launcher, 'lower_worker_priority'), \
             patch.object(agent_setup, 'worker_context'), patch.object(launcher.os, 'chdir'), \
             patch.object(launcher.os, 'execve', side_effect=lambda binary, args, env: seen.append((args[1:], None, env))), \
             patch.object(launcher, 'run_with_settings', side_effect=ran), patch.object(launcher.sys, 'argv', ['claude-launch.py', *argv]), \
             contextlib.redirect_stderr(io.StringIO()):
            try:
                launcher.launch()
            except SystemExit as status:
                self.assertEqual(status.code, 0)
        self.assertEqual(len(seen), 1)
        self.probes = asked.read_text().splitlines() if asked.exists() else []
        return seen[0]

    def test_agents_chats_leave_unused_connectors_out_and_his_own_keep_them(self):
        denied = [{'serverName': name} for name in launcher.UNUSED_CONNECTORS]
        self.assertEqual(launcher.without_unused({'deniedMcpServers': [{'serverName': 'x'}]})['deniedMcpServers'],
                         [{'serverName': 'x'}, *denied])
        for env, lean in (({}, False), ({'AGENT_DELEGATED_WORKER': '1'}, True), ({'AGENT_DELEGATED_WORKER': '0'}, True),
                          ({'AGENT_DELEGATED_WORKER': '1', 'AGENT_ALL_CONNECTORS': '1'}, False)):
            self.assertEqual(launcher.agents_chat(env), lean, env)
        args, settings, _ = self.paged_launch(['task text'], switch=False, AGENT_DELEGATED_WORKER='0')
        settings = settings or json.loads(args[args.index('--settings') + 1])
        self.assertEqual(settings['deniedMcpServers'], denied)

    def test_the_switch_gives_a_worker_the_start_page_and_keeps_everything_else(self):
        mine = json.dumps({'permissions': {'allow': ['Read'], 'deny': ['Edit(/x)']}, 'claudeMdExcludes': ['/mine'], 'hooks': {'Stop': []}})
        args, settings, env = self.paged_launch(['--settings', mine, '--model', 'm', 'task text'])
        folder = str((self.base / 'shared').resolve() / 'worker-pages/start')
        self.assertEqual(args, ['--add-dir=' + folder, '--model', 'm', 'task text'])
        self.assertEqual(settings['permissions'], {'allow': ['Read'], 'deny': ['Edit(/x)', 'Edit(/' + folder + '/**)']})
        self.assertEqual(settings['hooks'], {'Stop': []})
        for wanted in ('/mine', str(self.home / '.claude/CLAUDE.md'), str(self.home / '.claude/rules/**'),
                       str((self.base / 'shared').resolve() / 'rules/**')):
            self.assertIn(wanted, settings['claudeMdExcludes'])
        self.assertEqual((env['AGENT_WORKER_START_TEXT'], env['CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD']), ('short', '1'))
        self.assertEqual(len(self.probes), 1)
        again = self.paged_launch(['--add-dir=' + folder, '--model', 'm', 'again'])  # a restarted session brings the flag along
        self.assertEqual((again[0], again[2]['AGENT_WORKER_START_TEXT']), (['--add-dir=' + folder, '--model', 'm', 'again'], 'short'))
        self.assertEqual(len(self.probes), 1, 'one look per build and page')

    def test_the_excluded_folder_follows_another_login_and_a_checkout_of_this_config(self):
        other = self.base / 'login'
        other.mkdir()
        (self.base / 'real-rules').mkdir()
        (other / 'rules').symlink_to(self.base / 'real-rules')
        (self.project / 'worker-pages/start').mkdir(parents=True)
        # novm: asked first whether this Python has it
        with contextlib.chdir(self.project) if hasattr(contextlib, 'chdir') else patch.object(launcher, 'launch_cwd', return_value=self.project):
            _, settings, _ = self.paged_launch(['go'], CLAUDE_CONFIG_DIR=str(other))
        for wanted in (other / 'CLAUDE.md', other / 'rules/**', (self.base / 'real-rules').resolve() / '**', self.project.resolve() / 'CLAUDE.md'):
            self.assertIn(str(wanted), settings['claudeMdExcludes'])

    def test_every_other_start_is_the_one_without_the_switch(self):
        off = self.paged_launch(['--model', 'm', 'go'], switch=False)
        self.assertNotIn('AGENT_WORKER_START_TEXT', off[2])
        self.assertEqual(self.probes, [])
        for name, env, argv in (('reviewer', {'AGENT_WORKER_ROLE': 'reviewer'}, []), ('no job named', {'AGENT_WORKER_ROLE': ''}, []),
                                ('judge', {'AGENT_ROLE': 'judge'}, []), ('no managed worker', {'AGENT_WORKER_LAUNCH_ID': ''}, []),
                                ('a folder of its own', {}, ['--add-dir', '/y'])):
            with self.subTest(name), patch.dict(os.environ, {}):
                plain, paged = (self.paged_launch(['--model', 'm', 'go', *argv], switch=switch, AGENT_DELEGATED_WORKER='1', **env) for switch in (False, True))
                self.assertEqual(plain[:2], paged[:2])
                self.assertEqual(paged[2]['AGENT_WORKER_START_TEXT'], 'full')
                self.assertNotIn('CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD', paged[2])
                self.assertEqual(self.probes, [])

    def test_a_build_that_does_not_load_the_page_alone_keeps_every_rule(self):
        for listed in ('NONE', 'BOTH'):
            with self.subTest(listed), patch.dict(os.environ, {'AGENT_PROMPT_STATE': ''}):
                off = self.paged_launch(['go'], switch=False)
                args, settings, env = self.paged_launch(['go'], listed=listed, AGENT_PROMPT_STATE=str(self.base / listed))
                self.assertEqual((args, settings), off[:2])
                self.assertEqual(env['AGENT_WORKER_START_TEXT'], 'full')

    def test_a_helper_of_a_short_worker_does_not_inherit_its_start(self):
        _, _, env = self.paged_launch(['-p', 'helper'], AGENT_WORKER_START_TEXT='short', CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD='1')
        self.assertEqual(env['AGENT_WORKER_START_TEXT'], 'full')
        self.assertNotIn('CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD', env)

    def test_missing_worker_page_refuses_claude_before_exec_or_settings_run(self):
        with patch.dict(os.environ, {'AGENT_WORKER_LAUNCH_ID':'fixture-launch'}), \
             patch.object(launcher, 'ROOT', self.base / 'missing-config'), \
             patch.object(launcher, 'project', return_value=(None, {}, 'personal')), \
             patch.object(launcher, 'executable', return_value='/fixture/claude'), \
             patch.object(launcher, 'lower_worker_priority'), \
             patch.object(launcher.sys, 'argv', ['claude-launch.py', '-p', 'literal task']), \
             patch.object(launcher.os, 'execve') as execute, \
             patch.object(launcher, 'run_with_settings') as settings, \
             patch.object(launcher.os, 'chdir'), \
             self.assertRaises(SystemExit) as caught:
            launcher.launch()
        self.assertEqual(caught.exception.code, 1)
        execute.assert_not_called()
        settings.assert_not_called()

    def test_first_task_with_worker_onboarding_disabled(self):
        # The same launch entry that receives a remote worker's brief, with an empty home.
        binary = self.base / 'capture-claude'
        binary.write_text('#!' + sys.executable + '\n'
                          'import json,sys\nfrom pathlib import Path\n'
                          'args=sys.argv[1:]\nvalue=args[args.index("--settings")+1]\n'
                          'settings=json.loads(value if value.startswith("{") else Path(value).read_text())\n'
                          'print(json.dumps([settings,args[args.index("--")+1:]]))\n')
        binary.chmod(0o700)
        machine = self.base / 'machine.json'
        baseline = {'permissions': {'deny': ['Bash(curl *)']}, 'sandbox': {'enabled': True},
                    'skillOverrides': {'machine': 'name-only', 'auto-mode-setup': 'on'}}
        machine.write_text(json.dumps(baseline))
        task = '--settings={"keep":"this is the literal first task"}'
        env = dict(os.environ, AGENT_CLAUDE_BIN=str(binary), AGENT_MACHINE_SETTINGS=str(machine),
                   AGENT_DELEGATED_WORKER='1')
        for files in (False, True):
            args = ['--settings={"skillOverrides":{"caller":"off"}}'] if files else []
            if not files:
                env['AGENT_MACHINE_SETTINGS'] = str(self.base / 'absent')
            else:
                env['AGENT_MACHINE_SETTINGS'] = str(machine)
            result = subprocess.run([sys.executable, str(SOURCE), *args, '--', task],
                                    cwd=self.project, env=env, capture_output=True, text=True, timeout=8)
            self.assertEqual(result.returncode, 0, result.stderr)
            settings, delivered = json.loads(result.stdout)
            self.assertEqual(delivered, [task])
            self.assertEqual(settings['skillOverrides']['auto-mode-setup'], 'off')
            if files:
                self.assertEqual(settings, {**baseline, 'skillOverrides': {
                    'auto-mode-setup': 'off', 'machine': 'name-only', 'caller': 'off'},
                    'deniedMcpServers': [{'serverName': name} for name in launcher.UNUSED_CONNECTORS]})
        self.assertEqual(json.loads(machine.read_text()), baseline)

    def test_a_launcher_asks_the_databases_for_all_as_long_as_it_lives_and_no_longer(self):
        """31 Dec 2026: eight workers of a machine without a watch of its own asked each for itself, in 900 connections an hour."""
        binary = self.base / 'waiting-claude'
        binary.write_text('#!' + sys.executable + '\nimport sys\nsys.stdin.read()\n')
        binary.chmod(0o700)
        room = self.base / 'rooms'
        env = dict(os.environ, AGENT_CLAUDE_BIN=str(binary), AGENT_MACHINE_SETTINGS=str(self.base / 'absent'), AGENT_DELEGATED_WORKER='1',
                   CONFIG_DB_HOME=str(self.home), CONFIG_DB_STATE=str(room))

        def held():
            lock = room / '_all/line/lock'
            if not lock.exists():
                return False
            with open(lock, 'a') as mine:
                try:
                    fcntl.flock(mine, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    return True
            return False

        def comes(want):
            until = time.monotonic() + 15
            while held() is not want and time.monotonic() < until:
                time.sleep(0.05)
            return held() is want
        for end in (signal.SIGKILL, signal.SIGTERM):
            chat = subprocess.Popen([sys.executable, str(SOURCE), '--settings={}'], cwd=self.project, env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertTrue(comes(True), end)
            chat.send_signal(end)
            self.assertEqual((comes(False), chat.communicate(timeout=15)[0]), (True, ''), 'nothing on the screen of the chat')

    def test_single_worker_settings_follow_native_layer_recovery(self):
        file = self.base / 'settings.json'
        denied = {'deny': ['Bash(curl *)']}
        for raw, loads, wanted in (
                ('{// operator note\n}', False, {}),
                (json.dumps({'claudeMdExcludes': [5], 'permissions': denied}), False, {}),
                (json.dumps({'permissions': denied, 'sandbox': {'enabled': True}}), True,
                 {'permissions': denied, 'sandbox': {'enabled': True}})):
            with self.subTest(raw=raw):
                file.write_text(raw)
                response = subprocess.CompletedProcess([], 0, json.dumps({'loads': loads}), '')
                with patch.object(launcher.subprocess, 'run', return_value=response) as probe:
                    settings, argv = launcher.merged_settings(
                        ['--settings', str(file), '--', 'first task'], self.nested, [], True, 'claude')
                self.assertEqual(settings, {**wanted, 'skillOverrides': {'auto-mode-setup': 'off'}})
                self.assertEqual(argv, ['--', 'first task'])
                if not raw.startswith('{//'):
                    self.assertEqual(probe.call_args.args[0], ['claude', '--check-settings-text'])
        file.write_text('{"claudeMdExcludes":[5]}')
        with self.assertRaisesRegex(ValueError, 'claudeMdExcludes'):
            launcher.merged_settings(['--settings', str(file)], self.nested, ['/required'], True)

    def test_native_replacement_decode_preserves_caller_policy(self):
        path = self.base / 'legacy-label.json'
        raw = b'{"permissions":{"deny":["Read(/fixture-settings-deny)"]},"sandbox":{"enabled":true},"env":{"SYNTHETIC_LABEL":"caf\xe9"}}'
        path.write_bytes(raw)
        loaded = subprocess.CompletedProcess([], 0, '{"loads":true}', '')
        with patch.object(launcher.subprocess, 'run', return_value=loaded) as validator:
            settings, args = launcher.merged_settings(['--settings', str(path)], self.nested, [], True, 'claude')
        self.assertEqual(settings['permissions']['deny'], ['Read(/fixture-settings-deny)'])
        self.assertTrue(settings['sandbox']['enabled'])
        self.assertEqual(settings['env']['SYNTHETIC_LABEL'], 'caf\ufffd')
        self.assertEqual(settings['skillOverrides']['auto-mode-setup'], 'off')
        self.assertEqual(validator.call_args.kwargs['input'], raw.decode('utf-8', errors='replace'))
        self.assertEqual(path.read_bytes(), raw)

    def test_worker_settings_at_native_byte_limit(self):
        path = self.base / 'boundary.json'
        source = json.dumps({'permissions': {'deny': ['Read(/fixture)']}, 'note': ''}, separators=(',', ':'))
        source = source[:-2] + 'x' * (launcher.MAX_SETTINGS_BYTES - len(source)) + source[-2:]
        path.write_text(source)
        loaded = subprocess.CompletedProcess([], 0, '{"loads":true}', '')
        with patch.object(launcher.subprocess, 'run', return_value=loaded) as validator:
            settings, args = launcher.merged_settings(['--settings', str(path)], self.nested, [], True, 'claude')
        self.assertEqual(validator.call_args.kwargs['input'], source)
        self.assertEqual(settings['permissions']['deny'], ['Read(/fixture)'])
        self.assertEqual(settings['skillOverrides'], {'auto-mode-setup': 'off'})
        with patch.object(launcher.subprocess, 'Popen') as child, self.assertRaisesRegex(ValueError, '2 MiB'):
            launcher.run_with_settings('claude', args, settings, self.nested)
        child.assert_not_called()
        self.assertEqual(path.read_text(), source)

    def test_native_unicode_output_fits_without_changing_settings(self):
        # ASCII escapes exceed 2 MiB here. UTF-8 fits and the isolated surrogate
        # must still be emitted as a JSON escape.
        original = {'env': {'FIXTURE': 'ü' * 360000}, 'skillOverrides': {'fixture\ud800': 'off'}}
        popen = subprocess.Popen
        def checked_child(argv, **kwargs):
            self.assertEqual(json.loads(Path(argv[2]).read_bytes()), original)
            return popen(['/usr/bin/true'])
        with patch.object(launcher.subprocess, 'Popen', side_effect=checked_child):
            self.assertEqual(launcher.run_with_settings('claude', [], original, self.nested), 0)

    def test_unverified_malformed_override_does_not_launch(self):
        with patch.object(launcher.subprocess, 'run', side_effect=OSError('unavailable')):
            with self.assertRaisesRegex(ValueError, 'skillOverrides'):
                launcher.merged_settings(['--settings={"skillOverrides":42}'], self.nested, [], True, 'claude')

    def test_bundled_schema_fallback_is_an_empty_session_control(self):
        raw = {'apiKeyHelper': 'fixture-helper', 'permissions': {'deny': ['Bash(curl *)']}}
        missing = subprocess.CompletedProcess([], 1, '', "error: unknown option '--check-settings-text'")
        reply = json.dumps({'type': 'control_response', 'response': {
            'request_id': 'validate-layer', 'subtype': 'success'}})
        success = subprocess.CompletedProcess([], 0, reply, '')
        with patch.object(launcher.subprocess, 'run', side_effect=[missing, success]) as run:
            self.assertEqual(launcher.native_worker_layer('claude', raw, json.dumps(raw)), raw)
        command = run.call_args.args[0]
        self.assertNotIn('--settings', command)
        self.assertIn('--bare', command)
        self.assertIn('--safe-mode', command)
        control = json.loads(run.call_args.kwargs['input'])
        self.assertEqual(control['type'], 'control_request')
        self.assertEqual(control['request'], {'subtype': 'apply_flag_settings', 'settings': raw})
        with patch.object(launcher.subprocess, 'run', side_effect=OSError('diagnostic unavailable')):
            self.assertEqual(launcher.native_worker_layer('claude', raw, json.dumps(raw)), raw)

    def test_worker_version_probe_keeps_native_argv(self):
        with patch.dict(os.environ, AGENT_DELEGATED_WORKER='1'), \
             patch.object(launcher, 'project', return_value=(None, {}, 'personal')), \
             patch.object(launcher, 'executable', return_value='claude'), \
             patch.object(launcher.os, 'chdir'), patch.object(launcher.os, 'execve') as execute, \
             patch.object(launcher.sys, 'argv', ['claude-launch.py', '--version']):
            launcher.launch()
        self.assertEqual(execute.call_args.args[1], ['claude', '--version'])

    def test_interactive_settings_keep_onboarding(self):
        args = ['--settings={"skillOverrides":{"auto-mode-setup":"on"}}', 'ordinary session']
        with patch.object(launcher, 'project', return_value=(None, {}, 'personal')), \
             patch.object(launcher, 'executable', return_value='claude'), \
             patch.object(launcher.os, 'chdir'), patch.object(launcher.os, 'execve') as execute, \
             patch.object(launcher.sys, 'argv', ['claude-launch.py', *args]):
            launcher.launch()
        self.assertEqual(execute.call_args.args[1], ['claude', *args])

    def test_a_resumed_session_print_run_keeps_its_own_plan(self):
        binary = self.base / 'claude'
        binary.write_text('fixture')
        binary.chmod(0o700)
        os.environ.pop('AGENT_DELEGATED_WORKER', None)
        with patch.dict(os.environ, {'AGENT_SESSION_RESUMED': '1'}), \
             patch.object(launcher, 'project', return_value=(None, {}, 'personal')), \
             patch.object(launcher, 'executable', return_value=str(binary)), \
             patch.object(launcher.os, 'chdir'), patch.object(launcher.os, 'execve') as execute, \
             patch.object(launcher.sys, 'argv', ['claude-launch.py', '-p', '--resume', 'sid', 'go']):
            launcher.launch()
        self.assertNotIn('AGENT_DELEGATED_WORKER', execute.call_args.args[2])

    def test_binary_selection_skips_itself(self):
        with patch.dict(os.environ, {'AGENT_CLAUDE_BIN': str(SOURCE)}):
            with self.assertRaisesRegex(ValueError, 'not found'):
                launcher.executable()

    def test_a_delegated_worker_launches_below_the_interactive_role_agents(self):
        binary = self.base / 'claude'
        binary.write_text('fixture')
        binary.chmod(0o700)
        for marker, current, expected in (('1', 0, [((launcher.os.PRIO_PROCESS, 0, 5),)]), (None, 0, []),
                                          ('1', 10, [])):
            env = {'AGENT_DELEGATED_WORKER': marker} if marker else {}
            with patch.dict(os.environ, env), \
                 patch.object(launcher, 'project', return_value=(None, {}, 'personal')), \
                 patch.object(launcher, 'executable', return_value=str(binary)), \
                 patch('agent_runtime.os.getpriority', return_value=current), \
                 patch('agent_runtime.os.setpriority') as setpriority, \
                 patch.object(launcher.os, 'chdir'), patch.object(launcher.os, 'execve'), \
                 patch.object(launcher, 'run_with_settings', return_value=0), \
                 patch.object(launcher.sys, 'argv', ['claude-launch.py', 'go']):
                if not marker:
                    os.environ.pop('AGENT_DELEGATED_WORKER', None)
                try:
                    launcher.launch()
                except SystemExit:
                    pass
            self.assertEqual([c.args for c in setpriority.call_args_list], [a[0] for a in expected],
                             'worker marker %r at nice %d' % (marker, current))

    def test_binary_selection_takes_the_active_native_build(self):
        home = self.base / 'home'
        versions, path_dir = home / '.local/share/claude/versions', self.base / 'path'
        for path in (path_dir / 'claude', versions / '2.1.353', versions / '2.1.360'):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('fixture')
            path.chmod(0o700)
        (home / '.local/bin').mkdir(parents=True)
        (home / '.local/bin/claude').symlink_to(versions / '2.1.353')
        env = {'HOME': str(home), 'PATH': str(path_dir)}
        with patch.dict(os.environ, env):
            os.environ.pop('AGENT_CLAUDE_BIN', None)
            # the installer's active 2.1.353 beats PATH; the cached, inactive 2.1.360 is never run
            self.assertEqual(launcher.executable(), str((versions / '2.1.353').resolve()))
            (home / '.local/bin/claude').unlink()
            self.assertEqual(launcher.executable(), str((path_dir / 'claude').resolve()))
        with patch.dict(os.environ, dict(env, AGENT_CLAUDE_BIN=str(versions / '2.1.360'))):
            self.assertEqual(launcher.executable(), str((versions / '2.1.360').resolve()))

if __name__ == '__main__':
    unittest.main()
