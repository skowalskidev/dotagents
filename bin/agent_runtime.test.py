#!/usr/bin/env python3
"""Offline native-adapter contracts; all homes, manifests, and hooks are temporary."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib  # novm: the part under test needs 3.11 too
from unittest import mock
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).with_name('agent_runtime.py')
SPEC = importlib.util.spec_from_file_location('agent_runtime_under_test', SOURCE)
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)
registry = runtime.connector_registry


class RuntimeTests(unittest.TestCase):
    def test_older_hook_interpreter_selects_supported_python_and_preserves_invocation(self):
        system=Path('/usr/bin/python3')
        if not system.is_file():
            self.skipTest('system python unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            script=Path(tmp)/'native-entry.py'
            script.write_text('import sys,os,json\nsys.path.insert(0,'+repr(str(SOURCE.parent))+')\n'
                              'from agent_runtime import ensure_native_python\nensure_native_python()\n'
                              'print(json.dumps([sys.version_info[:2],sys.dont_write_bytecode,sys.stdout.write_through,sys.argv[1:],'
                              'os.environ["RUNTIME_MARK"],os.getcwd()]))\n')
            env=dict(os.environ,PATH=os.pathsep.join(['/usr/bin','/bin',str(Path(sys.executable).parent)]),
                     RUNTIME_MARK='preserve')
            env.pop('PYTHONUNBUFFERED',None)
            for options,environ,unbuffered in (([],env,False),(['-u'],env,True),
                                               ([],dict(env,PYTHONUNBUFFERED='1'),True)):
                with self.subTest(options=options,unbuffered=unbuffered):
                    result=subprocess.run([str(system),'-B',*options,str(script),'two words','--literal'],
                                          env=environ,cwd=tmp,text=True,capture_output=True,timeout=15)
                    self.assertEqual(result.returncode,0,result.stderr)
                    version,no_cache,actual,args,marker,cwd=json.loads(result.stdout)
                    self.assertGreaterEqual(version,[3,11])
                    self.assertTrue(no_cache)
                    self.assertEqual(actual,unbuffered)
                    self.assertEqual((args,marker,Path(cwd).resolve()),(['two words','--literal'],'preserve',Path(tmp).resolve()))
            help_run=subprocess.run([str(system),'-B',str(SOURCE),'--help'],env=env,cwd=tmp,
                                    text=True,capture_output=True,timeout=15)
            self.assertEqual(help_run.returncode,0,help_run.stderr)
            self.assertIn('policy-hook',help_run.stdout)

    def test_missing_supported_python_reports_prerequisite_and_never_launches(self):
        with patch.object(runtime.sys,'version_info',(3,9,6)),patch.object(runtime,'installed_pythons',return_value=['old']), \
             patch.object(runtime.subprocess,'run',return_value=subprocess.CompletedProcess([],1,'','')), \
             patch.object(runtime.os,'execv') as launch:
            with self.assertRaisesRegex(SystemExit,r'Python 3\.11\+ with tomllib'):
                runtime.ensure_native_python()
        launch.assert_not_called()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agent-runtime-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'shared'
        import quota_resume
        self.fresh = patch.object(quota_resume, 'read_codex_meter', side_effect=lambda **kw: quota_resume.codex_windows()).start()   # what meter() wrote
        self.home = self.base / 'home'
        self.cwd = self.base / 'workspace'
        for directory in (self.root / 'rules',
                          self.root / 'bin', self.root / 'dotfiles', self.home, self.cwd):
            directory.mkdir(parents=True, exist_ok=True)
        self.registry_roots = {'work': self.base / 'registry-work', 'personal': self.base / 'registry-personal'}
        self.legacy = {}
        self.write('identity.local.json', {'workOrgMatch': 'WorkOrg/', 'connectorRoots': {
            boundary: str(path) for boundary, path in self.registry_roots.items()}})
        self.write('settings.json', {'hooks': {}})
        (self.root / 'CLAUDE.md').write_text('Canonical instructions v1')
        (self.root / 'rules/example.md').write_text('Canonical rule v1')
        page = self.root / 'skills/sk/skills/work-worker/SKILL.md'
        page.parent.mkdir(parents=True)
        page.write_text('# Worker\nFixture worker page\n\n## File operations\n\nFixture file rule.')
        roles = self.root / 'contracts/agent_roles.json'
        roles.parent.mkdir()
        roles.write_text(json.dumps({'roles': [{'role': 'worker', 'skill': 'work-worker'}]}))
        (self.root / 'dotfiles/global-AGENTS.md').write_text('Shared native entrypoint')
        (self.root / 'dotfiles/codex').mkdir()
        (self.root / 'dotfiles/codex/config.toml').write_text((SOURCE.parent.parent / 'dotfiles/codex/config.toml').read_text())
        self.remote = 'https://github.com/PersonalOrg/project.git'
        self.addCleanup(patch.stopall)
        patch.object(runtime, 'ROOT', self.root).start()
        patch.object(registry, 'AGENT_HOME', self.root).start()
        patch.object(Path, 'home', return_value=self.home).start()
        patch.object(runtime, 'origin', side_effect=lambda cwd: self.remote).start()
        patch.dict(os.environ, {'HOME': str(self.home),
                                'PATH': os.defpath,
                                'CODEX_HOME': str(self.home / '.codex')}, clear=True).start()
        self.meter(10)

    def meter(self, pct):
        """The Codex meter this fixture's machine last read."""
        file = self.home / '.agents/state/quota/codex-reading.json'
        file.parent.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        file.write_text(json.dumps({'read_at': now, 'windows': {'primary': {'pct': pct, 'resets_at': now + 3600}}}))
        file.with_name('meters-read-at').touch()

    def write(self, name, value):
        file = self.root / name
        file.write_text(json.dumps(value))
        return file

    def rebuild(self):
        """Write self.legacy (manifest-shaped fixtures) as a registry through the real migration."""
        for path in self.registry_roots.values():
            if path.exists():
                for file in sorted(path.rglob('*'), reverse=True):
                    file.unlink() if file.is_file() else file.rmdir()
        tree = registry.build_registry(self.legacy)
        registry.write_registry(tree, list(self.registry_roots.items()), force=True)

    def manifest(self, name='personal', match=None, boundary='personal', connectors=None, **extra):
        self.legacy[name] = {'project': name, 'match': match or ['PersonalOrg/'], 'boundary': boundary,
                             'connectors': connectors or [], **extra}
        self.rebuild()
        return self.registry_roots[boundary] / 'projects' / (name + '.json')

    def connector(self, name='linear', url='https://example.invalid/mcp', **extra):
        return {'name': name, 'kind': 'mcp-http', 'mcp': {'type': 'http', 'url': url}, **extra}

    def parsed_overrides(self):
        args, home = runtime.overrides(self.cwd)
        self.assertTrue(all(value == '-c' for value in args[::2]))
        return [tomllib.loads(value) for value in args[1::2]], home

    def stub_hook(self, output=None, exit_code=0, marker=None):
        file = self.root / 'bin' / ('stub-' + str(len(list((self.root / 'bin').iterdir()))) + '.py')
        file.write_text('import json,sys\nfrom pathlib import Path\n'
                        'payload=json.load(sys.stdin)\n'
                        + ('Path(' + repr(str(marker)) + ').write_text(json.dumps(payload))\n' if marker else '')
                        + 'print(' + repr(json.dumps(output or {})) + ')\n'
                        + 'sys.exit(' + str(exit_code) + ')\n')
        return {'type': 'command', 'command': shlex.join([sys.executable, str(file)])}

    def configure_hook(self, event, handler, matcher='*'):
        self.write('settings.json', {'hooks': {event: [{'matcher': matcher, 'hooks': [handler]}]}})

    def test_native_context_names_the_resolver_in_one_line_of_its_boundary(self):
        self.remote = 'https://github.com/WorkOrg/project.git'
        self.manifest('work', match=['WorkOrg/'], boundary='work', connectors=[self.connector('work-route')])
        text = runtime.context(self.cwd)
        self.assertEqual(len([line for line in text.splitlines() if line.startswith('Connectors (work boundary)') and 'resolve <capability>' in line]), 1)
        self.assertNotIn('CONNECTOR CATALOG', text)
        self.assertNotIn('mcp.url', text)

    def test_remote_takes_precedence_over_directory_match(self):
        self.manifest('remote')
        self.manifest('path', match=[str(self.cwd)])
        path, _, boundary = runtime.project(self.cwd)
        self.assertEqual(path.name, 'remote.json')
        self.assertEqual(path.parent.parent, self.registry_roots['personal'])
        self.assertEqual(boundary, 'personal')

    def test_path_fallback_only_without_remote(self):
        self.remote = ''
        self.manifest(match=[str(self.cwd)])
        self.assertIsNotNone(runtime.project(self.cwd)[0])
        self.remote = 'https://github.com/Elsewhere/other.git'
        self.assertIsNone(runtime.project(self.cwd)[0])

    def test_instruction_policy_defaults_off_and_requires_project_boolean(self):
        self.manifest()
        self.assertIn('default', runtime.policy_context(self.cwd))
        self.assertNotIn('project_doc_max_bytes', ' '.join(runtime.overrides(self.cwd)[0]))
        self.manifest(ignoreProjectInstructions='true')
        with self.assertRaisesRegex(ValueError, 'must be a boolean'):
            runtime.project(self.cwd)
        self.manifest(ignoreProjectInstructions=True)
        self.assertIn('project_doc_max_bytes=0', runtime.overrides(self.cwd)[0])
        self.assertIn('ignoreProjectInstructions=true', runtime.policy_context(self.cwd))
        self.assertIn('ignoreProjectInstructions=true', runtime.context(self.cwd))
        self.manifest(ignoreProjectInstructions=False)
        self.assertNotIn('project_doc_max_bytes', ' '.join(runtime.overrides(self.cwd)[0]))

    def test_instruction_policy_rejects_shared_manifest_and_caller_override(self):
        self.shared()
        self.legacy['shared']['ignoreProjectInstructions'] = True
        self.rebuild()
        with self.assertRaisesRegex(ValueError, 'only in a project connector manifest'):
            runtime.project(self.cwd)
        del self.legacy['shared']
        self.rebuild()
        for args in (['-c', 'project_doc_max_bytes=123'],
                     ['--config=project_doc_max_bytes=123'],
                     ['-cproject_doc_max_bytes=123']):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'cannot be overridden'):
                runtime.reject_project_doc_override(args)

    def test_policy_hook_emits_context_only_when_enabled(self):
        self.manifest(ignoreProjectInstructions=True)
        output = io.StringIO()
        with patch.object(runtime.sys, 'argv', ['agent_runtime.py', 'policy-hook']), \
             patch.object(runtime.sys, 'stdin', io.StringIO(json.dumps({'cwd': str(self.cwd)}))), \
             contextlib.redirect_stdout(output):
            runtime.main()
        payload = json.loads(output.getvalue())
        self.assertIn('ignoreProjectInstructions=true',
                      payload['hookSpecificOutput']['additionalContext'])
        self.manifest(ignoreProjectInstructions=False)
        output = io.StringIO()
        with patch.object(runtime.sys, 'argv', ['agent_runtime.py', 'policy-hook']), \
             patch.object(runtime.sys, 'stdin', io.StringIO(json.dumps({'cwd': str(self.cwd)}))), \
             contextlib.redirect_stdout(output):
            runtime.main()
        self.assertEqual(json.loads(output.getvalue()), {})

    def test_ambiguous_manifests_fail(self):
        self.manifest('one')
        self.manifest('two')
        with self.assertRaisesRegex(ValueError, 'Multiple connector manifests'):
            runtime.project(self.cwd)

    def shared(self, name='shared', match=None, boundary='personal', connectors=None):
        self.legacy[name] = {'shared': True, 'match': match or ['PersonalOrg/'], 'boundary': boundary,
                             'connectors': connectors or [self.connector('extra')]}
        self.rebuild()
        return self.registry_roots[boundary] / 'index.json'

    def test_shared_manifest_layers_under_the_project_manifest(self):
        own = self.manifest('project', connectors=[self.connector('linear')])
        self.shared(connectors=[self.connector('linear', url='https://shared.invalid/mcp'),
                                self.connector('extra')])
        path, manifest, _ = runtime.project(self.cwd)
        self.assertEqual(path, own)
        self.assertEqual([item['name'] for item in manifest['connectors']], ['linear', 'extra'])
        self.assertEqual(manifest['connectors'][0]['mcp']['url'], 'https://example.invalid/mcp')
        self.assertEqual(manifest['sharedFrom'], [str(self.registry_roots['personal'])])
        self.assertIn('mcp_servers.extra=', ' '.join(runtime.overrides(self.cwd)[0]))
        self.assertIn('Shared connector routes from: ' + str(self.registry_roots['personal']),
                      runtime.context(self.cwd))

    def test_shared_manifest_alone_never_takes_the_project_slot(self):
        self.shared()
        path, manifest, _ = runtime.project(self.cwd)
        self.assertIsNone(path)
        self.assertEqual([item['name'] for item in manifest['connectors']], ['extra'])

    def test_shared_manifest_matches_by_path_beside_a_remote(self):
        self.manifest('project')
        self.shared(match=[str(self.cwd.resolve())])
        self.assertEqual([item['name'] for item in runtime.project(self.cwd)[1]['connectors']],
                         ['extra'])

    def test_shared_manifest_of_the_other_boundary_is_left_out(self):
        self.manifest('project')
        self.shared(boundary='work')
        manifest = runtime.project(self.cwd)[1]
        self.assertEqual(manifest['connectors'], [])
        self.assertNotIn('sharedFrom', manifest)

    def test_shared_stdio_connector_is_callable_only_inside_its_boundary(self):
        model_api = {'name': 'pal', 'kind': 'mcp-stdio', 'boundary': 'work',
                     'mcp': {'type': 'stdio', 'command': '~/tools/pal/python',
                             'args': ['~/tools/pal/server.py']}}
        self.shared('work-shared', match=['WorkOrg/', 'PersonalOrg/'], boundary='work',
                    connectors=[model_api])
        self.manifest('project')
        self.assertNotIn('mcp_servers.pal', ' '.join(runtime.overrides(self.cwd)[0]))
        self.assertNotIn('pal:', runtime.context(self.cwd))
        self.remote = 'git@github.com:WorkOrg/project.git'
        joined = ' '.join(runtime.overrides(self.cwd)[0])
        self.assertIn('mcp_servers.pal=', joined)
        self.assertIn(str(self.home / 'tools/pal/server.py'), joined)
        self.assertIn('"enabled"=true', joined)
        context = runtime.context(self.cwd)
        self.assertIn('pal: declared', context)
        self.assertIn('Codex inference: ChatGPT subscription only', context)
        self.assertNotIn('Model billing', context)

    def test_work_boundary_comes_from_identity_and_remote(self):
        self.remote = 'git@github.com:WorkOrg/project.git'
        self.manifest(match=['WorkOrg/'], boundary='work')
        self.assertEqual(runtime.project(self.cwd)[2], 'work')
        self.assertEqual(runtime.overrides(self.cwd)[1], self.home / '.codex')

    def test_manifest_boundary_disagreement_fails(self):
        self.manifest(boundary='work')
        with self.assertRaisesRegex(ValueError, 'disagree'):
            runtime.project(self.cwd)

    def test_model_subscription_is_shared_not_selected_by_project_billing(self):
        self.assertEqual(runtime.subscription_home(), self.home / '.codex')
        self.remote = 'git@github.com:WorkOrg/project.git'
        self.assertEqual(runtime.overrides(self.cwd)[1], self.home / '.codex')

    def save_auth(self, value):
        path = runtime.subscription_home() / 'auth.json'
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def test_cached_api_auth_is_rejected_without_mutation(self):
        for auth in ({'auth_mode': 'apikey', 'OPENAI_API_KEY': 'fixture-only'},
                     {'auth_mode': 'chatgpt', 'OPENAI_API_KEY': 'fixture-only', 'tokens': {}},
                     {'OPENAI_API_KEY': 'fixture-only'}, [], {'auth_mode': 'workload_identity'}):
            with self.subTest(auth=auth):
                path = self.save_auth(auth)
                before = (path.read_bytes(), path.stat().st_mtime_ns)
                for args in (['exec', 'task'], ['review'], ['app-server'], ['login', 'status']):
                    with self.assertRaisesRegex(ValueError, 'saved login is not ChatGPT'):
                        runtime.check_subscription_auth(args)
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_absent_or_malformed_subscription_auth_fails_before_inference(self):
        for args in (['exec', 'task'], ['review'], ['exec', 'review']):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'sign in'):
                runtime.check_subscription_auth(args)
        path = self.save_auth({})
        path.write_text('invalid-json')
        with self.assertRaisesRegex(ValueError, 'cannot read saved login'):
            runtime.check_subscription_auth(['exec', 'task'])

    def test_existing_chatgpt_subscription_is_accepted_for_every_role(self):
        self.save_auth({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'fixture-only'}})
        for args in ([], ['exec', 'task'], ['review'], ['exec', 'review'], ['app-server']):
            with self.subTest(args=args):
                runtime.check_subscription_auth(args)
                config = {}
                for value in runtime.subscription_policy(args)[1::2]:
                    config.update(tomllib.loads(value))
                self.assertEqual(config['forced_login_method'], 'chatgpt')
                self.assertEqual(config['model_provider'], 'openai')
                self.assertEqual(config['model_providers'], {})
                self.assertEqual(config['openai_base_url'], 'https://chatgpt.com/backend-api/codex')

    def fake_cli(self, name, script):
        path = self.base / 'fakebin' / name
        path.parent.mkdir(exist_ok=True)
        path.write_text('#!/bin/sh\n' + script)
        path.chmod(0o755)
        return path

    def subscription_env(self, codex_line, claude_json, extra=None):
        codex = self.fake_cli('codex', f"echo '{codex_line}'\n")
        self.fake_cli('claude', f"echo '{claude_json}'\n")
        env = {'PATH': str(self.base / 'fakebin') + ':/usr/bin:/bin', 'AGENT_CODEX_BIN': str(codex)}
        own = patch.object(runtime, 'NON_LOGIN_PATH', env['PATH'])  # else this machine's own CLIs decide
        own.start()
        self.addCleanup(own.stop)
        return env | (extra or {})

    def test_subscription_check_quiet_when_both_signed_in(self):
        env = self.subscription_env('Logged in using ChatGPT', '{"loggedIn": true, "authMethod": "claude.ai"}')
        with patch.dict(os.environ, {'AGENT_CODEX_BIN': env['AGENT_CODEX_BIN']}):
            self.assertEqual(runtime.subscription_alerts(env, 'box'), [])

    def test_subscription_check_flags_each_lost_login(self):
        cases = [
            ('Not logged in', '{"loggedIn": false, "authMethod": "none"}', {}, ['Claude Code on box: logged out', 'Codex on box: logged out']),
            ('Logged in using an API key', '{"loggedIn": true, "authMethod": "api_key"}', {}, ['signed in with api_key', 'Codex on box: signed in with an API key']),
            ('Logged in using ChatGPT', '{"loggedIn": true, "authMethod": "claude.ai"}', {'ANTHROPIC_API_KEY': 'fixture-only'}, ['bills the API']),
            ('Logged in using ChatGPT', 'not json', {}, ['no readable answer']),
        ]
        for codex_line, claude_json, extra, expected in cases:
            with self.subTest(codex=codex_line, claude=claude_json, extra=extra):
                env = self.subscription_env(codex_line, claude_json, extra)
                with patch.dict(os.environ, {'AGENT_CODEX_BIN': env['AGENT_CODEX_BIN']}):
                    alerts = runtime.subscription_alerts(env, 'box')
                self.assertEqual(len(alerts), len(expected))
                for alert, fragment in zip(alerts, expected):
                    self.assertIn(fragment, alert)
                    self.assertIn('Fix:', alert)
                self.assertFalse(any('fixture-only' in alert for alert in alerts))

    def test_signin_and_help_remain_available_without_credentials(self):
        for args in (['login'], ['login', 'status'], ['app-server'], ['--help'], ['--version']):
            runtime.check_subscription_auth(args)

    def test_api_env_and_work_home_never_reach_native_children(self):
        names = ('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_API_BASE',
                 'AZURE_OPENAI_API_KEY', 'AZURE_OPENAI_ENDPOINT', 'CODEX_BEARER_TOKEN')
        with patch.dict(os.environ, dict.fromkeys(names, 'fixture-only') | {
                'CODEX_HOME': str(self.home / '.codex-work'), 'UNRELATED': 'preserved'}):
            environment = runtime.subscription_environment()
            self.assertTrue(all(name not in environment for name in names))
            self.assertEqual(environment['CODEX_HOME'], str(self.home / '.codex'))
            self.assertEqual(environment['UNRELATED'], 'preserved')
            self.assertEqual(os.environ['CODEX_API_KEY'], 'fixture-only')

    def test_billing_overrides_cannot_bypass_policy_including_reviews(self):
        overrides = ('forced_login_method="api"', 'model_provider="proxy"',
                     'model_providers.proxy.env_key="SECRET"',
                     'openai_base_url="https://example.invalid"',
                     'chatgpt_base_url="https://example.invalid"',
                     'cli_auth_credentials_store="keyring"', 'preferred_auth_method="apikey"',
                     '"forced_login_method"="api"')
        for value in overrides:
            for form in (['-c', value], ['--config', value], ['--config=' + value], ['-c' + value]):
                for command in ('exec', 'review', 'app-server'):
                    with self.subTest(form=form, command=command), self.assertRaises(ValueError):
                        runtime.subscription_policy([command, *form])
        for flag in ('--with-api-key', '--oss', '--local-provider=ollama', '--remote=ws://example.invalid'):
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                runtime.subscription_policy(['login', flag])

    def test_native_nonbilling_flags_profiles_and_literal_prompts_remain_supported(self):
        runtime.subscription_policy(['--profile', 'review', '-c', 'model="fixture"', 'exec',
                                     '--', '--with-api-key'])

    def test_exec_gets_an_empty_stdin_only_for_an_idle_open_pipe(self):
        # The fix for a judge run that printed "Reading additional input from stdin..." and hung
        # 25 minutes in a background tool shell.
        read, write = os.pipe()
        try:
            self.assertFalse(runtime.close_idle_stdin(['mcp', 'list'], fd=read, wait=0))
            self.assertTrue(runtime.close_idle_stdin(['exec', 'review'], fd=read, wait=0))
            self.assertEqual(os.read(read, 10), b'')
        finally:
            os.close(read)
            os.close(write)
        read, write = os.pipe()
        try:
            os.write(write, b'notes')
            self.assertFalse(runtime.close_idle_stdin(['exec', 'summarize'], fd=read, wait=0))
            self.assertEqual(os.read(read, 10), b'notes')
        finally:
            os.close(read)
            os.close(write)
        with open(__file__, 'rb') as handle:
            self.assertFalse(runtime.close_idle_stdin(['exec', 'x'], fd=handle.fileno(), wait=0))

    def launched(self, argv, cwd=None):
        self.save_auth({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'fixture-only'}})
        with patch.object(runtime.sys, 'argv', ['codex-launch.py', *argv]), \
             patch.object(runtime.os, 'getcwd', return_value=str(cwd or self.cwd)), \
             patch.object(runtime.os, 'chdir'), \
             patch.object(runtime.os, 'execve') as execute, \
             patch.object(runtime, 'check_models', return_value=[]), \
             patch.object(runtime, 'executable', return_value='/fixture/codex'):
            runtime.launch()
        return execute.call_args.args[1]

    def test_a_full_codex_plan_starts_no_work_and_stops_a_running_chat(self):
        self.meter(95)
        patch.object(runtime, 'review_note', return_value='').start()   # it asks for a checkout of the change, which this case is not about
        for argv in (['exec', 'x'], ['review'], ['resume', '--last'], ['fork'], ['-m', 'a-model', 'fix it'], ['--', 'fix it']):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as said, self.assertRaises(SystemExit):
                self.launched(argv)
            self.assertIn('starts no work from 95% on', said.getvalue())
        for argv in ([], ['login'], ['mcp', 'list'], ['app-server'], ['--help']):
            with self.subTest(argv=argv):
                self.launched(argv)
        self.meter(10)
        self.fresh.side_effect = OSError
        with contextlib.redirect_stderr(io.StringIO()) as said, self.assertRaises(SystemExit):
            self.launched(['exec', 'x'])
        self.assertIn('gives no number', said.getvalue(), 'a low number on file is no reading of now')
        self.meter(98)
        self.write('settings.json', {'hooks': {'PostToolUse': [], 'Stop': []}})
        ask = lambda event, **more: runtime.hook(event, {'session_id': 's', 'cwd': str(self.cwd), 'hook_event_name': event, **more})[0]  # noqa: E731
        self.assertEqual(ask('PreToolUse', tool_name='Bash', tool_input={'command': 'ls'})['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertIn('CODEX STOPS HERE', ask('PostToolUse', tool_name='Bash', tool_input={'command': 'ls'})['hookSpecificOutput']['additionalContext'])
        self.assertIs(ask('Stop')['continue'], False)
        self.assertIs(ask('PreCompact')['continue'], False)
        with patch.object(runtime, 'intake_hooks', return_value=({}, 0)) as written:
            self.assertEqual(ask('UserPromptSubmit', prompt='go on')['decision'], 'block')
        self.assertTrue(written.called, 'his words are written down first')
        self.write('settings.json', {'hooks': {'UserPromptSubmit': []}})
        prompt = [h['command'] for h in runtime.native_hooks()['UserPromptSubmit'][0]['hooks']]
        self.assertTrue(prompt[0].endswith('prompt-intake.sh') and prompt[1].endswith('quota_resume.py credit-hook'), prompt)

    def test_auto_mode_is_the_default_and_a_callers_choice_wins(self):
        # Simon 2026-12-02: default to auto mode so a session never stalls on accept clicks.
        out = self.launched(['do a task'])
        for want in ('model_reasoning_effort="high"', 'approval_policy="on-request"', 'approvals_reviewer="auto_review"',
                     'sandbox_mode="workspace-write"', 'sandbox_workspace_write.network_access=true'):
            self.assertIn(want, out)
        self.assertIn('--dangerously-bypass-hook-trust', out)
        judge = self.launched(['exec', '--sandbox', 'read-only', 'judge this'])
        self.assertFalse(any(v.startswith('sandbox_mode=') for v in judge), judge)
        self.assertIn('--sandbox', judge)
        mine = self.launched(['-a', 'never', '-c', 'approvals_reviewer="user"', 'exec', 'x'])
        self.assertFalse(any(v.startswith('approval_policy=') for v in mine), mine)
        self.assertEqual([v for v in mine if v.startswith('approvals_reviewer=')], ['approvals_reviewer="user"'], mine)

    def test_a_checkout_with_its_own_codex_hooks_keeps_the_native_trust_review(self):
        (self.cwd / '.git').mkdir(exist_ok=True)
        (self.cwd / '.codex').mkdir(exist_ok=True)
        (self.cwd / '.codex' / 'hooks.json').write_text('{}')
        self.assertNotIn('--dangerously-bypass-hook-trust', self.launched(['do a task']))
        (self.cwd / '.codex' / 'hooks.json').unlink()
        (self.cwd / '.codex' / 'config.toml').write_text('[[hooks.PreToolUse]]\ncommand = "x"\n')
        self.assertNotIn('--dangerously-bypass-hook-trust', self.launched(['do a task']))

    def test_codex_defaults_are_written_once_and_keep_simons_values(self):
        path = self.cwd / 'codex-config.toml'
        path.write_text('model = "fixture"\n\n[projects."/x"]\ntrust_level = "trusted"\n')
        added = runtime.codex_defaults(path)
        data = tomllib.loads(path.read_text())
        self.assertEqual((data['approval_policy'], data['approvals_reviewer'], data['sandbox_mode']),
                         ('on-request', 'auto_review', 'workspace-write'))
        self.assertIs(data['sandbox_workspace_write']['network_access'], True)
        self.assertEqual(data['projects']['/x']['trust_level'], 'trusted')
        self.assertEqual(len(added), 7)
        self.assertIs(data['check_for_update_on_startup'], False)  # its question stood over the input with "Update now" chosen
        self.assertEqual(data['sandbox_workspace_write']['writable_roots'][0], str(self.home / '.agents/.intent-ledger'))
        self.assertEqual(data['model_reasoning_effort'], 'high')
        self.assertEqual(runtime.codex_defaults(path), [])
        mine = self.cwd / 'mine.toml'
        mine.write_text('approval_policy = "never"\n[sandbox_workspace_write]\nwritable_roots = []\n')
        runtime.codex_defaults(mine)
        data = tomllib.loads(mine.read_text())
        self.assertEqual(data['approval_policy'], 'never')
        self.assertIs(data['sandbox_workspace_write']['network_access'], True)

    def test_own_repository_is_trusted_once_and_a_foreign_one_is_not(self):
        cfg = self.cwd / 'trust.toml'
        cfg.write_text('model = "x"\n')
        repo = (self.base / 'ownrepo')
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        repo = repo.resolve()
        self.assertEqual(runtime.trust_own_project(repo, '/registry/project.json', cfg), repo)
        self.assertEqual(tomllib.loads(cfg.read_text())['projects'][str(repo)]['trust_level'], 'trusted')
        self.assertIsNone(runtime.trust_own_project(repo, '/registry/project.json', cfg))
        other = self.base / 'foreign'
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        other = other.resolve()
        self.assertIsNone(runtime.trust_own_project(other, None, cfg))
        self.assertNotIn(str(other), tomllib.loads(cfg.read_text())['projects'])

    def test_own_repository_is_trusted_for_claude_and_a_foreign_one_is_not(self):
        state = self.cwd / 'claude.json'
        state.write_text(json.dumps({'numStartups': 3, 'projects': {'/x': {'allowedTools': []}}}))
        repo = (self.base / 'ownrepo-claude')
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        repo = repo.resolve()
        self.assertEqual(runtime.trust_own_claude_project(repo, '/registry/project.json', state), repo)
        data = json.loads(state.read_text())
        self.assertIs(data['projects'][str(repo)]['hasTrustDialogAccepted'], True)
        self.assertEqual(data['numStartups'], 3)  # every other key kept
        self.assertEqual(data['projects']['/x'], {'allowedTools': []})
        self.assertIsNone(runtime.trust_own_claude_project(repo, '/registry/project.json', state))
        other = self.base / 'foreign-claude'
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        self.assertIsNone(runtime.trust_own_claude_project(other.resolve(), None, state))
        self.assertNotIn(str(other.resolve()), json.loads(state.read_text())['projects'])

    def test_a_repo_any_profile_matches_is_own_and_trusted(self):
        repo = (self.base / 'clientrepo')
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        repo = repo.resolve()
        self.remote = 'https://github.com/ClientLLC/app.git'
        self.assertIsNone(runtime.own_root(repo, None))
        self.write('identity.local.json', {'workOrgMatch': 'WorkOrg/', 'profiles': {
            'personal': {'owner': True}, 'work': {'class': 'work', 'match': ['WorkOrg/']},
            'client': {'match': ['clientllc/']}}})
        self.assertEqual(runtime.own_root(repo, None), repo)
        self.remote = 'https://github.com/workorg/app.git'
        self.assertEqual(runtime.own_root(repo, None), repo)  # case-insensitive, as the workOrgMatch test was

    def test_a_cli_missing_from_the_non_login_path_alerts_on_linux_only(self):
        found = lambda *a, **k: subprocess.CompletedProcess(a, 0, '/usr/local/bin/codex\n', '')
        missing = lambda *a, **k: subprocess.CompletedProcess(a, 1, '', '')
        self.assertEqual(runtime.non_login_path_alerts('box', 'Linux', found), [])
        alerts = runtime.non_login_path_alerts('box', 'Linux', missing)
        self.assertEqual(len(alerts), 2)
        self.assertIn('codex on box', alerts[0])
        self.assertEqual(runtime.non_login_path_alerts('mac', 'Darwin', missing), [])

    def test_bare_exec_gets_no_injected_model_override(self):
        # Native Codex config now owns a headless `codex exec`'s default model (Simon's own
        # config.toml `model = "..."`), so the launcher must inject no `-c model=...` override of
        # its own, for a bare `exec` or for any other subcommand.
        self.save_auth({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'fixture-only'}})
        for argv in (['codex-launch.py', 'exec', 'do a task'], ['codex-launch.py', 'mcp', 'list']):
            with self.subTest(argv=argv), \
                 patch.object(runtime.sys, 'argv', argv), \
                 patch.object(runtime.os, 'getcwd', return_value=str(self.cwd)), \
                 patch.object(runtime.os, 'chdir'), \
                 patch.object(runtime.os, 'execve') as execute, \
                 patch.object(runtime, 'executable', return_value='/fixture/codex'):
                runtime.launch()
            argv_out = execute.call_args.args[1]
            self.assertFalse(any(value.startswith('model=') for value in argv_out), argv_out)

    def test_model_check_prints_and_never_blocks_the_launch(self):
        # No models_cache.json or Claude catalog exists under self.home (isolated by setUp's
        # Path.home() patch), so check_models() has nothing to resolve — it must still print a
        # warning line and let the launch proceed, never raise or skip execve.
        self.save_auth({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'fixture-only'}})
        errors = io.StringIO()
        with patch.object(runtime.sys, 'argv', ['codex-launch.py', 'exec', 'do a task']), \
             patch.object(runtime.os, 'getcwd', return_value=str(self.cwd)), \
             patch.object(runtime.os, 'chdir'), \
             patch.object(runtime.os, 'execve') as execute, \
             patch.object(runtime, 'executable', return_value='/fixture/codex'), \
             contextlib.redirect_stderr(errors):
            runtime.launch()
        self.assertTrue(execute.called, 'check_models must never block the exec')
        self.assertIn('agent setup:', errors.getvalue())

    def test_subscription_home_still_rejects_work_personal_boundary_switch(self):
        marker = self.base / 'must-not-run'
        self.configure_hook('PreToolUse', self.stub_hook(marker=marker))
        with patch.dict(os.environ, {'AGENT_CODEX_BOUNDARY': 'work'}):
            output, _ = runtime.hook('PreToolUse', {'cwd': str(self.cwd)})
        self.assertEqual(output['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertFalse(marker.exists())

    def test_launch_directory_and_explicit_cd(self):
        with patch.object(runtime.Path, 'cwd', return_value=self.cwd):
            self.assertEqual(runtime.launch_cwd(['app-server']), self.cwd.resolve())
            self.assertEqual(runtime.launch_cwd(['-C', str(self.home), 'exec']), self.home.resolve())
            self.assertEqual(runtime.launch_cwd(['--cd=' + str(self.home)]), self.home.resolve())
            self.assertEqual(runtime.launch_cwd(['--', '--cd', str(self.home)]), self.cwd.resolve())

    def test_review_is_pinned_to_the_checkout_its_brief_names(self):
        repo = self.base / 'change'
        repo.mkdir()
        git = lambda *a: subprocess.run(['git', '-C', str(repo), '-c', 'user.email=t@example.com',
                                         '-c', 'user.name=t', *a], check=True, capture_output=True, text=True)
        git('init', '-q')
        git('commit', '-q', '--allow-empty', '-m', 'one')
        head = git('rev-parse', 'HEAD').stdout.strip()
        other = 'deadbeef1234567'
        with patch.object(runtime.Path, 'cwd', return_value=self.cwd):
            # No -C: the review may read the shell's checkout, not the change, so the launcher says so and starts it.
            self.assertRegex(runtime.review_note(['review', '--base', 'main', 'check ' + head[:9]], runtime.launch_cwd(['review'])), 'with -C')
            self.assertRegex(runtime.review_note(['exec', 'review', '-'], runtime.launch_cwd(['exec', 'review', '-'])), 'with -C')
            self.assertRegex(runtime.review_note(['-C', str(self.cwd), 'review', '-'], self.cwd.resolve()), 'not a git checkout')
            # The brief names a sha that is not the pinned checkout's HEAD.
            args = ['-C', str(repo), 'review', '--base', 'main', 'Review the PR head ' + other]
            self.assertRegex(runtime.review_note(args, runtime.launch_cwd(args)), 'brief names ' + other)
            for args in (['-C', str(repo), 'review', '--base', 'main', 'Review head ' + head[:7] + ' first'],
                         ['--cd=' + str(repo), 'review', '--commit', other, 'Review ' + other],
                         ['-C', str(repo), 'review', '-'],
                         ['-C', str(repo), 'review', '--uncommitted', 'decade is a word, 1234567 a number'],
                         ['exec', 'not-a-review'], ['app-server']):
                with self.subTest(args=args):
                    self.assertEqual(runtime.review_note(args, runtime.launch_cwd(args)), '')

    def test_toml_round_trip_special_characters(self):
        value = {'quoted.key': 'line\n"quoted" \\ path $HOME `literal` café',
                 'nested': {'yes': True, 'no': False}, 'list': [1, 2.5, 'x', []]}
        self.assertEqual(tomllib.loads('value=' + runtime.toml(value))['value'], value)

    def test_toml_rejects_null(self):
        with self.assertRaises(ValueError):
            runtime.toml(None)

    def test_server_key_uses_native_unquoted_override_segments(self):
        self.assertEqual(runtime.server_key('linear-server'), 'mcp_servers.linear-server')
        self.assertEqual(runtime.server_key('fixture_123'), 'mcp_servers.fixture_123')
        self.manifest(connectors=[self.connector('linear-server')])
        args, _ = runtime.overrides(self.cwd)
        self.assertTrue(any(value.startswith('mcp_servers.linear-server=') for value in args))
        self.assertFalse(any('mcp_servers."' in value for value in args))

    def test_server_key_rejects_names_requiring_quoted_segments(self):
        for name in ('linear.server', '"linear"', "linear's", 'linear server', ''):
            with self.subTest(name=name), self.assertRaises(ValueError):
                runtime.server_key(name)

    def test_overrides_follow_add_change_remove_without_projection_files(self):
        before = set(self.home.rglob('*'))
        self.manifest(connectors=[self.connector()])
        first, _ = self.parsed_overrides()
        self.assertEqual(first[1]['mcp_servers']['linear']['url'], 'https://example.invalid/mcp')
        self.manifest(connectors=[self.connector(url='https://changed.invalid/mcp'), self.connector('second')])
        second, _ = self.parsed_overrides()
        self.assertEqual(second[1]['mcp_servers']['linear']['url'], 'https://changed.invalid/mcp')
        self.assertIn('second', second[2]['mcp_servers'])
        self.manifest(connectors=[])
        final, _ = self.parsed_overrides()
        self.assertFalse(any('mcp_servers' in item for item in final))
        self.assertEqual(set(self.home.rglob('*')), before)

    def test_cli_connectors_are_not_mcp_servers(self):
        self.manifest(connectors=[{'name': 'gh', 'kind': 'cli'}])
        values, _ = self.parsed_overrides()
        self.assertEqual(len(values), 1)

    def test_on_demand_and_wrong_boundary_connectors_disabled(self):
        self.assertFalse(runtime.codex_server(self.connector(enabledOnDemand=True), 'personal')['enabled'])
        self.assertFalse(runtime.codex_server(self.connector(boundary='work'), 'personal')['enabled'])

    def test_stdio_expansion_and_input_not_mutated(self):
        connector = {'name': 'local', 'mcp': {'type': 'stdio', 'command': '~/bin/tool',
                     'args': ['~/config', 'literal'], 'env': {'MODE': 'work'}}}
        with patch.dict(os.environ, {'HOME': str(self.home)}):
            result = runtime.codex_server(connector, 'personal')
        self.assertEqual(result['command'], str(self.home / 'bin/tool'))
        self.assertEqual(result['args'][0], str(self.home / 'config'))
        self.assertEqual(connector['mcp']['type'], 'stdio')

    def test_unsupported_or_sensitive_mcp_shape_fails(self):
        for source in ({'type': 'sse', 'url': 'https://example.invalid'},
                       {'type': 'http', 'url': 'https://example.invalid', 'headers': {'Authorization': 'fixture'}},
                       {'type': 'http'}, {'type': 'stdio', 'command': 'x', 'unexpected': True}):
            with self.subTest(source=source), self.assertRaises(ValueError):
                runtime.codex_server({'name': 'test', 'mcp': source}, 'personal')

    def test_native_hooks_follow_settings_events(self):
        self.assertEqual(set(runtime.native_hooks()), {'SessionStart', 'PreToolUse', 'PreCompact'})
        self.write('settings.json', {'hooks': {'Stop': [], 'UserPromptSubmit': []}})
        self.assertEqual(set(runtime.native_hooks()), {'SessionStart', 'PreToolUse', 'PreCompact', 'Stop', 'UserPromptSubmit'})
        self.write('settings.json', {'hooks': {'Stop': [], 'StopFailure': []}})
        self.assertEqual(set(runtime.native_hooks()), {'SessionStart', 'PreToolUse', 'PreCompact', 'Stop'})
        self.write('settings.json', {'hooks': {'Stop': [], 'WorktreeCreate': [], 'WorktreeRemove': []}})
        self.assertEqual(set(runtime.native_hooks()), {'SessionStart', 'PreToolUse', 'PreCompact', 'Stop'})
        self.write('settings.json', {'hooks': {'InventedEvent': []}})
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            runtime.native_hooks()

    def test_exit_and_interrupt_native_timeouts_are_at_most_three_seconds(self):
        self.write('settings.json', {'hooks': {'SessionEnd': [], 'Interrupt': []}})
        for event in ('SessionEnd', 'Interrupt'):
            for group in runtime.native_hooks()[event]:
                for handler in group['hooks']:
                    self.assertLessEqual(handler['timeout'], 3)

    def test_stdio_transport_inferred_from_manifest_kind(self):
        connector = {'name': 'fixture', 'kind': 'mcp-stdio',
                     'mcp': {'command': 'python3', 'args': ['fixture.py']}}
        self.assertEqual(runtime.codex_server(connector, 'personal'),
                         {'command': 'python3', 'args': ['fixture.py'], 'enabled': True})

    def test_retired_receipt_stores_names_without_connector_settings(self):
        self.manifest(connectors=[self.connector('one'), self.connector('two'),
                                  {'name': 'cli', 'kind': 'cli'}])
        home = self.home / '.codex'
        self.assertEqual(runtime.retired_overrides(self.cwd, home), [])
        receipt = home / '.agent-runtime/managed-mcp-names.json'
        self.assertEqual(json.loads(receipt.read_text()), ['one', 'two'])
        self.assertNotIn('example.invalid', receipt.read_text())
        self.assertFalse((home / '.agent-runtime/managed-mcp-names.tmp').exists())

    def test_retired_connectors_receive_disabled_tombstones_after_deletion(self):
        self.manifest(connectors=[self.connector('retired'), self.connector('kept')])
        home = self.home / '.codex'
        runtime.retired_overrides(self.cwd, home)
        self.manifest(connectors=[self.connector('kept')])
        args = runtime.retired_overrides(self.cwd, home)
        self.assertEqual(args[::2], ['-c'])
        config = tomllib.loads(args[1])['mcp_servers']
        self.assertEqual(config, {'retired': {'command': 'false', 'enabled': False}})
        self.assertEqual(runtime.retired_overrides(self.cwd, home), args)
        self.manifest(connectors=[self.connector('kept'), self.connector('retired')])
        self.assertEqual(runtime.retired_overrides(self.cwd, home), [])

    def test_switching_projects_masks_previous_managed_names_without_editing_config_or_auth(self):
        self.manifest('first', match=['PersonalOrg/first'], connectors=[self.connector('first-server')])
        self.manifest('second', match=['PersonalOrg/second'], connectors=[self.connector('second-server')])
        home = self.home / '.codex'
        home.mkdir()
        native = home / 'config.toml'
        auth = home / 'auth.json'
        native.write_text('model = "fixture"\n')
        auth.write_text('fixture-auth')
        originals = {file: (file.read_bytes(), file.stat().st_mtime_ns)
                     for file in [native, auth, *sorted((self.root / 'connectors').glob('*.json'))]}
        self.remote = 'https://github.com/PersonalOrg/first.git'
        runtime.retired_overrides(self.cwd, home)
        self.remote = 'https://github.com/PersonalOrg/second.git'
        args = runtime.retired_overrides(self.cwd, home)
        self.assertEqual(tomllib.loads(args[1])['mcp_servers']['first-server']['enabled'], False)
        self.assertEqual(json.loads((home / '.agent-runtime/managed-mcp-names.json').read_text()),
                         ['first-server', 'second-server'])
        for file, original in originals.items():
            self.assertEqual((file.read_bytes(), file.stat().st_mtime_ns), original)

    def test_session_start_matcher_checks_source(self):
        marker = self.base / 'resume-hook-ran'
        self.configure_hook('SessionStart', self.stub_hook(marker=marker), '^resume$')
        runtime.hook('SessionStart', {'cwd': str(self.cwd), 'source': 'startup'})
        self.assertFalse(marker.exists())
        runtime.hook('SessionStart', {'cwd': str(self.cwd), 'source': 'resume'})
        self.assertEqual(json.loads(marker.read_text())['source'], 'resume')

    def test_apply_patch_routes_source_destination_and_other_targets(self):
        payload = {'tool_name': 'apply_patch', 'cwd': str(self.cwd), 'tool_input': {'command':
                   '*** Begin Patch\n*** Update File: old.py\n*** Move to: new.py\n'
                   '*** Add File: added.py\n*** Delete File: gone.py\n*** End Patch'}}
        values = runtime.adapted_payloads(payload)
        self.assertEqual([Path(item['tool_input']['file_path']).name for item in values],
                         ['old.py', 'new.py', 'added.py', 'gone.py'])
        self.assertTrue(all(item['tool_name'] == 'Edit' for item in values))

    def test_unparseable_patch_fails_closed(self):
        with self.assertRaisesRegex(ValueError, 'identify'):
            runtime.adapted_payloads({'tool_name': 'apply_patch', 'tool_input': {'command': 'invalid'}})

    def test_shell_and_agent_aliases(self):
        result = runtime.adapted_payloads({'tool_name': 'exec_command', 'tool_input': {'cmd': 'true'}})[0]
        self.assertEqual(result['tool_name'], 'Bash')
        self.assertEqual(result['tool_input']['command'], 'true')
        self.assertEqual(runtime.adapted_payloads({'tool_name': 'spawn_agent'})[0]['tool_name'], 'Agent')

    def test_code_mode_nested_bash_receipts_only_a_canonical_read(self):
        skill = self.home / '.agents/skills/sk/skills/ship-review/SKILL.md'
        skill.parent.mkdir(parents=True)
        body = '---\nname: ship-review\ndescription: Review a change.\n---\n# Review\n'
        skill.write_text(body)
        payload = {'tool_name': 'Bash', 'hook_event_name': 'PostToolUse', 'tool_use_id': 'exec-test',
                   'tool_input': {'command': f'cat {skill}'}, 'tool_response': body, 'cwd': str(self.cwd)}
        events = runtime.adapted_payloads(payload)
        self.assertEqual([event['tool_name'] for event in events], ['Bash', 'Skill'])
        self.assertEqual(events[1]['cwd'], str(self.cwd))
        self.assertEqual(events[1]['tool_input']['skill'], 'sk:ship-review')

        foreign = self.cwd / 'skills/sk/skills/ship-review/SKILL.md'
        foreign.parent.mkdir(parents=True)
        foreign.write_text(body)
        for cmd in [f'cat {foreign}', f'echo "text; cat {skill}; end"', f'cat {skill}.bak',
                    f'printf "{skill}"', 'cat "$SKILL_FILE"', f'true || cat {skill}',
                    f"cat <<'END'\ncat {skill}\nEND"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(len(runtime.adapted_payloads(dict(payload, tool_input={'command': cmd}))), 1)
        for changed in [{'tool_response': 'no such file'}, {'hook_event_name': 'PreToolUse'},
                        {'tool_name': 'exec'}, {'tool_name': 'mcp__foreign__Bash'}]:
            self.assertEqual(len(runtime.adapted_payloads(dict(payload, **changed))), 1)

    def test_native_read_accepts_real_reader_forms_and_rejects_unexecuted_text(self):
        skill = self.home / '.agents/skills/sk/skills/ship-review/SKILL.md'
        skill.parent.mkdir(parents=True)
        body = '---\nname: ship-review\ndescription: Review a change.\n---\n# Review\n'
        skill.write_text(body)
        relative = os.path.relpath(skill, self.cwd)
        for command in (f"cat '{skill}'", f'cat "{skill}"', f'/bin/cat -- {skill}',
                        f'cat {relative}', 'cat ~/.agents/skills/sk/skills/ship-review/SKILL.md',
                        f'head -n 40 {skill}', f"sed -n '1,200p' {skill}"):
            with self.subTest(command=command):
                read = subprocess.run(command, shell=True, executable='/bin/bash', cwd=self.cwd,
                                      capture_output=True, text=True, check=True)
                self.assertEqual(runtime.skill_event.native_reads(command, str(self.cwd), read.stdout),
                                 ['sk:ship-review'])
        alias = self.cwd / 'foreign/ship-review/SKILL.md'
        alias.parent.mkdir(parents=True)
        alias.symlink_to(skill)
        escaped = self.home / '.agents/skills/sk/skills/escape/SKILL.md'
        escaped.parent.mkdir(parents=True)
        outside = self.base / 'outside.md'
        outside.write_text('---\nname: escape\ndescription: Foreign.\n---\n')
        escaped.symlink_to(outside)
        for command in (f'cat {alias}', f'cat {escaped}', f'cat {skill}.bak', f'cat {skill} > /dev/null',
                        f'true || cat {skill}', f'echo "text; cat {skill}; end"', f'cat "$SKILL_FILE"',
                        f'cat $(echo {skill})', f'cat {skill} | head -1', f'sed -i "" s/a/b/ {skill}'):
            with self.subTest(command=command):
                self.assertEqual(runtime.skill_event.native_reads(command, str(self.cwd), body), [])
        for output in ('', body.splitlines()[0], body.replace('name: ship-review', 'name: another'),
                       {'stdout': body}, None):
            self.assertEqual(runtime.skill_event.native_reads(f'cat {skill}', str(self.cwd), output), [])
        work = self.home / '.agents/work/sk-work/skills/local-stage/SKILL.md'
        work.parent.mkdir(parents=True)
        work_body = '---\nname: local-stage\ndescription: Local.\n---\n'
        work.write_text(work_body)
        (self.home / '.agents/skills/sk-work').symlink_to(work.parents[2], target_is_directory=True)
        for path in (work, self.home / '.agents/skills/sk-work/skills/local-stage/SKILL.md'):
            self.assertEqual(runtime.skill_event.native_reads(f'cat {path}', str(self.cwd), work_body),
                             ['sk-work:local-stage'])

    @unittest.skipUnless(shutil.which('jq'), 'The real ledger hook requires jq')
    def test_native_entry_records_only_stages_at_actual_cwd_despite_stale_agent_checkout(self):
        # Run the native dispatcher entry and the unchanged real Skill handler in disposable homes.
        # Distinct histories expose attribution to the launcher or stale Claude agent checkout.
        hook_script = SOURCE.parent.parent / 'hooks/intent-ledger.sh'
        sid, aid = 'native-fixture', 'nested-fixture'
        state = self.home / '.agents/.intent-ledger'
        state.mkdir(parents=True)
        launch = self.base / 'launcher'
        launch.mkdir()
        heads = []
        for repo in (launch, self.cwd):
            def git(*args):
                return subprocess.run(['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
                    '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', *args],
                    check=True, capture_output=True, text=True).stdout.strip()
            git('init', '-q', '-b', repo.name)
            (repo / 'file').write_text(repo.name)
            (repo / 'message').write_text('fixture\n')
            git('add', 'file')
            git('commit', '-q', '-F', 'message')
            (repo / '.git/info/exclude').write_text('.context/\n')
            heads.append(git('rev-parse', 'HEAD'))
        self.assertNotEqual(*heads)
        (state / f'{sid}.agent-{aid}.checkout').write_text(str(launch))
        self.configure_hook('PostToolUse', {'type': 'command', 'command':
                            shlex.join(['bash', str(hook_script), 'skill'])}, '^Skill$')
        entry = self.root / 'bin/agent_runtime.py'
        entry.write_text('import sys,importlib.util\nfrom pathlib import Path\n'
            f'sys.path.insert(0,{str(SOURCE.parent)!r})\n'
            f's=importlib.util.spec_from_file_location("adapter",{str(SOURCE)!r})\n'
            'm=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n'
            f'm.ROOT=Path({str(self.root)!r});m.origin=lambda cwd:""\n'
            'm.main()\n')
        env = dict(os.environ, PATH=os.defpath + os.pathsep + str(Path(shutil.which('jq')).parent),
                   AGENT_HOME=str(self.root), AGENT_CODEX_LAUNCH_CWD=str(launch))
        dispatcher = shlex.split(runtime.native_hooks()['PostToolUse'][0]['hooks'][0]['command'])
        stages = ['plan-stable-persistent-dynamic-complete-full-plan', 'ship-screenshot-changes',
                  'ship-resolve-pr-comments', 'ship-report-and-ensure-correct-user-system-journey',
                  'ship-pr', 'ship-review', 'ship-check-merge-readiness']
        ledger = self.cwd / '.context/intent-ledger.md'
        for plugin, name in [('sk', n) for n in stages] + [('sk', 'agent-config-update'), ('sk-work', 'ship-review')]:
            parent = 'skills/sk' if plugin == 'sk' else 'work/sk-work'
            skill = self.home / f'.agents/{parent}/skills/{name}/SKILL.md'
            skill.parent.mkdir(parents=True)
            body = f'---\nname: {name}\ndescription: Fixture.\n---\n# Skill\n'
            skill.write_text(body)
            command = f'cat "{skill}"'
            read = subprocess.run(command, shell=True, cwd=self.cwd, capture_output=True, text=True, check=True)
            payload = {'session_id': sid, 'agent_id': aid, 'cwd': str(self.cwd),
                       'hook_event_name': 'PostToolUse', 'tool_name': 'Bash',
                       'tool_input': {'command': command}, 'tool_response': read.stdout}
            result = subprocess.run(dispatcher, input=json.dumps(payload), capture_output=True,
                                    text=True, cwd=launch, env=env, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
        receipts = [line for line in ledger.read_text().splitlines() if line.startswith('receipt: ')]
        self.assertEqual(receipts, [f'receipt: sk:{name} {self.cwd.name} {heads[1]} OPENED - - -' for name in stages])
        baseline = ledger.read_bytes()
        stage = self.home / '.agents/skills/sk/skills/ship-review/SKILL.md'
        payload.update(tool_input={'command': f'cat {stage}'}, tool_response=stage.read_text())
        for change in ({'tool_response': 'cat: no such file'}, {'tool_name': 'exec'},
                       {'tool_name': 'mcp__foreign__Bash'}, {'tool_input': {'command': f'echo {skill}'}},
                       {'hook_event_name': 'PreToolUse'}):
            result = subprocess.run(dispatcher, input=json.dumps(dict(payload, **change)), capture_output=True,
                                    text=True, cwd=launch, env=env, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(ledger.read_bytes(), baseline)
        result = subprocess.run([*dispatcher[:-1], 'PreToolUse'], input=json.dumps(payload), capture_output=True,
                                text=True, cwd=launch, env=env, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ledger.read_bytes(), baseline)
        self.assertFalse((launch / '.context/intent-ledger.md').exists())

    def test_native_read_uses_shell_tilde_and_symlink_semantics(self):
        skill = self.home / '.agents/skills/sk/skills/ship-review/SKILL.md'
        skill.parent.mkdir(parents=True)
        body = '---\nname: ship-review\ndescription: Review.\n---\n'
        skill.write_text(body)
        literal = self.cwd / '~/.agents/skills/sk/skills/ship-review/SKILL.md'
        literal.parent.mkdir(parents=True)
        literal.write_text(body)
        padded = self.cwd / ' ~/.agents/skills/sk/skills/ship-review/SKILL.md '
        padded.parent.mkdir(parents=True)
        padded.write_text(body)
        outside = self.base / 'foreign-tree'
        (outside / 'subdir').mkdir(parents=True)
        (outside / 'ship-review').mkdir()
        (outside / 'ship-review/SKILL.md').write_text(body)
        (skill.parent.parent / 'shortcut').symlink_to(outside / 'subdir', target_is_directory=True)
        commands = [('cat "~/.agents/skills/sk/skills/ship-review/SKILL.md"', body),
                    ("cat '~/.agents/skills/sk/skills/ship-review/SKILL.md'", body),
                    (f'cat {skill.parent.parent}/shortcut/../ship-review/SKILL.md', body),
                    ('cat "~/.agents/skills/sk/skills/ship-review/SKILL.md" '
                     '" ~/.agents/skills/sk/skills/ship-review/SKILL.md "', body * 2),
                    (f'cat {outside}/ship-review/SKILL.md # {skill}', body)]
        for command, expected in commands:
            with self.subTest(command=command):
                read = subprocess.run(command, shell=True, executable='/bin/bash', cwd=self.cwd,
                                      capture_output=True, text=True, check=True)
                self.assertEqual(read.stdout, expected)
                self.assertEqual(runtime.skill_event.native_reads(command, str(self.cwd), read.stdout), [])

    def test_hook_event_mismatch_preserves_ordinary_guard_adaptation(self):
        for tool, data, matcher, expected in (
                ('exec_command', {'cmd': 'true'}, '^Bash$', 'Bash'),
                ('apply_patch', {'patch': '*** Update File: example.py\n'}, '^Edit$', 'Edit')):
            marker = self.base / (tool + '-guard.json')
            self.configure_hook('PreToolUse', self.stub_hook(marker=marker), matcher)
            payload = {'cwd': str(self.cwd), 'hook_event_name': 'PostToolUse',
                       'tool_name': tool, 'tool_input': data}
            self.assertEqual(runtime.hook('PreToolUse', payload), ({}, 0))
            self.assertEqual(json.loads(marker.read_text())['tool_name'], expected)

    def test_skill_file_read_maps_to_the_skill_event(self):
        values = runtime.adapted_payloads({'tool_name': 'exec_command', 'tool_input': {'cmd':
                 'sed -n 1,200p ~/.agents/skills/sk/skills/ship-review/SKILL.md && '
                 'cat ~/.agents/skills/sk/skills/ship-review/SKILL.md'}})
        self.assertEqual([v['tool_name'] for v in values], ['Bash', 'Skill'])
        self.assertEqual(values[1]['tool_input'], {'skill': 'sk:ship-review'})
        self.assertEqual(len(runtime.adapted_payloads({'tool_name': 'exec_command',
                                                       'tool_input': {'cmd': 'ls skills/sk'}})), 1)

    def test_only_a_reader_of_the_skill_file_maps_to_the_skill_event(self):
        # bin/skill_event.py: an echo, a hand-typed receipt line or an in-place edit of a SKILL.md runs no skill.
        md = '~/.agents/skills/sk/skills/ship-pr/SKILL.md'
        for cmd in ('echo ' + md, 'printf "receipt: sk:ship-pr main abc1234 %s"' % md, 'sed -i "" s/a/b/ ' + md,
                    'git add ' + md):
            self.assertEqual(len(runtime.adapted_payloads({'tool_name': 'exec_command', 'tool_input': {'cmd': cmd}})),
                             1, cmd)
        for cmd in ('head -80 ' + md, 'nl -ba ' + md, 'FOO=1 cat ' + md, 'cat ~/.agents/work/sk-work/skills/x/SKILL.md'):
            self.assertEqual(len(runtime.adapted_payloads({'tool_name': 'exec_command', 'tool_input': {'cmd': cmd}})),
                             2, cmd)
        old = '~/.agents/skills/sk/skills/claude-config-update/SKILL.md'
        self.assertEqual([p['tool_name'] for p in runtime.adapted_payloads(
            {'tool_name':'exec_command','tool_input':{'cmd':'cat '+old}})],['Bash'])

    def test_skill_read_receipt_lands_in_the_commands_checkout(self):
        pr = self.base / 'belt-1670'
        pr.mkdir()
        cases = [{'cmd': 'cat ~/.agents/skills/sk/skills/ship-pr/SKILL.md', 'workdir': str(pr)},
                 {'cmd': f'cd {pr} && cat ~/.agents/skills/sk/skills/ship-pr/SKILL.md'},
                 {'cmd': 'cd belt-1670 && sed -n 1,80p ~/.agents/skills/sk/skills/ship-pr/SKILL.md'}]
        for data in cases:
            values = runtime.adapted_payloads({'cwd': str(self.base), 'tool_name': 'exec_command', 'tool_input': data})
            self.assertEqual(values[1]['cwd'], str(pr.resolve()), data)
        plain = runtime.adapted_payloads({'cwd': str(self.base), 'tool_name': 'exec_command',
                                          'tool_input': {'cmd': 'cat ~/.agents/skills/sk/skills/ship-pr/SKILL.md'}})
        self.assertEqual(plain[1]['cwd'], str(self.base))

    def test_hook_routing_reads_settings_live(self):
        marker = self.base / 'hook-ran.json'
        handler = self.stub_hook({'hookSpecificOutput': {'additionalContext': 'first'}}, marker=marker)
        self.configure_hook('PreToolUse', handler, '^Bash$')
        payload = {'cwd': str(self.cwd), 'tool_name': 'Bash', 'tool_input': {'command': 'true'}}
        output, code = runtime.hook('PreToolUse', payload)
        self.assertEqual(code, 0)
        self.assertEqual(output['hookSpecificOutput']['additionalContext'], 'first')
        self.assertEqual(json.loads(marker.read_text())['tool_name'], 'Bash')
        second = self.stub_hook({'hookSpecificOutput': {'additionalContext': 'second'}})
        self.configure_hook('PreToolUse', second, '^Bash$')
        self.assertEqual(runtime.hook('PreToolUse', payload)[0]['hookSpecificOutput']['additionalContext'], 'second')
        self.write('settings.json', {'hooks': {}})
        self.assertEqual(runtime.hook('PreToolUse', payload), ({}, 0))

    def test_unmatched_hooks_do_not_execute(self):
        marker = self.base / 'must-not-exist'
        self.configure_hook('PreToolUse', self.stub_hook(marker=marker), '^Edit$')
        self.assertEqual(runtime.hook('PreToolUse', {'cwd': str(self.cwd), 'tool_name': 'Bash'}), ({}, 0))
        self.assertFalse(marker.exists())

    def test_hook_decisions_propagate(self):
        for decision in ({'continue': False, 'stopReason': 'hold'},
                         {'decision': 'block', 'reason': 'hold'},
                         {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny', 'permissionDecisionReason': 'hold'}},
                         {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'ask'}}):
            with self.subTest(decision=decision):
                self.configure_hook('PreToolUse', self.stub_hook(decision))
                self.assertEqual(runtime.hook('PreToolUse', {'cwd': str(self.cwd)}), (decision, 0))

    def test_failed_hook_stops_dispatch(self):
        self.configure_hook('PreToolUse', self.stub_hook(exit_code=2))
        output, code = runtime.hook('PreToolUse', {'cwd': str(self.cwd)})
        self.assertEqual(code, 2)
        self.assertFalse(output['continue'])

    def test_post_tool_siblings_finish_before_returning_quota_context(self):
        marker = self.base/'evidence'
        quota = {'type':'command','command':'$HOME/.agents/bin/quota_resume.py hook','timeout':5}
        writer = self.stub_hook(marker=marker)
        self.write('settings.json', {'hooks':{'PostToolUse':[{'matcher':'Bash','hooks':[quota,writer]}]}})
        payload = {'cwd':str(self.cwd),'session_id':'s','tool_name':'Bash','tool_input':{'command':'git status'}}
        with patch('quota_resume.post_notice',return_value='quota') as dispatch:
            out, code = runtime.hook('PostToolUse', payload)
            dispatch.assert_called_once_with({'cwd':str(self.cwd),'session_id':'s','hook_event_name':'PostToolUse'})
        self.assertEqual((code,out['hookSpecificOutput']['additionalContext']), (0,'quota'))
        marker.unlink()
        with patch('quota_resume.post_notice',side_effect=OSError), patch('syslog.syslog') as local_log:
            self.assertEqual(runtime.hook('PostToolUse',payload), ({},0))
            local_log.assert_called_once()
        self.assertEqual(json.loads(marker.read_text())['tool_input']['command'],'git status')
        writer = self.stub_hook(exit_code=2)
        self.write('settings.json', {'hooks':{'PostToolUse':[{'matcher':'Bash','hooks':[quota,writer]}]}})
        with patch('quota_resume.post_notice',return_value=''):
            self.assertEqual(runtime.hook('PostToolUse', payload)[1], 2)

    def test_installed_attention_notice_on_native_tool_result_is_advisory(self):
        # The launcher's mark of a Codex session. Without it the hook starts a meter reading that outlives this test's folder.
        patch.dict(os.environ, {'AGENT_CODEX_BOUNDARY': 'personal'}).start()
        configured = json.loads((Path(__file__).resolve().parents[1] / 'settings.json').read_text())
        groups = [g for g in configured['hooks']['PostToolUse'] if any(
            h.get('command') == '$HOME/.agents/bin/obligations.py hook' for h in g['hooks'])]
        self.assertEqual([g['matcher'] for g in groups], ['^(?!Bash$).*$'])  # every tool but Bash, which has hooks/bash-after.sh
        catalog = json.loads((Path(__file__).resolve().parents[1] / 'contracts/bash_after.json').read_text())
        self.write('contracts/bash_after.json', catalog)
        groups.append({'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': '$HOME/.agents/hooks/bash-after.sh'}]})
        after = self.home / '.agents/hooks/bash-after.sh'
        after.parent.mkdir(parents=True, exist_ok=True)
        after.write_text('#!/bin/bash\necho "$AGENT_BASH_AFTER_DONE" >> "$HOME/left-out"\n')
        after.chmod(0o755)
        marker = self.base / 'sibling'
        groups.append({'hooks': [self.stub_hook(marker=marker)]})
        self.write('settings.json', {'hooks': {'PostToolUse': groups}})
        payload = {'cwd': str(self.cwd), 'session_id': 's', 'tool_name': 'exec_command',
                   'tool_input': {'cmd': 'git status'}}
        with patch('obligations.hook', return_value=json.dumps({'hookSpecificOutput':
                {'additionalContext': 'Changed footer'}})) as notice:
            result, rc = runtime.hook('PostToolUse', payload)
            self.assertEqual(rc, 0)
            self.assertEqual(result['hookSpecificOutput'], dict(hookEventName='PostToolUse',
                                                               additionalContext='Changed footer'))
            self.assertEqual(notice.call_count, 1)
            self.assertEqual(notice.call_args.args[0]['tool_name'], 'Bash')
        self.assertEqual((self.home / 'left-out').read_text(), 'bin/obligations.py bin/quota_resume.py\n')
        self.assertEqual({c for c in runtime.IN_PROCESS}, {h['command'] for h in catalog['handlers']
                          if h['command'].split('/.agents/')[1].split()[0] in ('bin/obligations.py', 'bin/quota_resume.py')})
        marker.unlink()
        with patch('obligations.hook', side_effect=OSError), patch('syslog.syslog') as local_log:
            self.assertEqual(runtime.hook('PostToolUse', payload), ({}, 0))
            local_log.assert_called_once()
        self.assertTrue(marker.exists())

    def test_tool_hook_timeout_names_native_event(self):
        for event in ('PreToolUse','PostToolUse'):
            self.configure_hook(event, self.stub_hook())
            original = runtime.subprocess.run
            def run(command, *args, **kwargs):
                if kwargs.get('shell'):
                    raise subprocess.TimeoutExpired(command, 5)
                return original(command, *args, **kwargs)
            with self.subTest(event=event), patch.object(runtime.subprocess, 'run', side_effect=run):
                with self.assertRaisesRegex(ValueError, event):
                    runtime.hook(event, {'cwd':str(self.cwd),'tool_name':'Bash'})

    def test_stop_handler_failures_defer_without_an_error_block(self):
        self.configure_hook('Stop', self.stub_hook(exit_code=2))
        with patch.object(runtime, 'stop_diagnostic') as diagnostic:
            self.assertEqual(runtime.hook('Stop', {'cwd':str(self.cwd)}), ({}, 0))
        diagnostic.assert_called_once()
        self.configure_hook('Stop', self.stub_hook({'decision':'block','reason':'Answer Simon’s current message.'}))
        self.assertEqual(runtime.hook('Stop', {'cwd':str(self.cwd)})[0]['decision'], 'block')

    def test_intake_failures_are_quiet_and_do_not_reject_the_prompt(self):
        self.configure_hook('UserPromptSubmit', self.stub_hook(exit_code=2))
        self.assertEqual(runtime.hook('UserPromptSubmit', {'cwd':str(self.cwd)}), ({}, 0))
        with patch.object(runtime.subprocess, 'run', side_effect=subprocess.TimeoutExpired('fixture', 1.8)):
            self.assertEqual(runtime.hook('UserPromptSubmit', {'cwd':str(self.cwd)}), ({}, 0))

    def test_intake_keeps_context_but_cannot_replay_a_blocking_decision(self):
        self.configure_hook('UserPromptSubmit', self.stub_hook({'decision':'block', 'reason':'old reminder',
            'hookSpecificOutput': {'additionalContext':'changed advisory'}}))
        output, code = runtime.hook('UserPromptSubmit', {'cwd':str(self.cwd)})
        self.assertEqual(code, 0)
        self.assertEqual(output, {'hookSpecificOutput': {'hookEventName':'UserPromptSubmit',
                                                      'additionalContext':'changed advisory'}})

    def test_profile_mismatch_denies_before_running_hook(self):
        marker = self.base / 'must-not-exist'
        self.configure_hook('PreToolUse', self.stub_hook(marker=marker))
        with patch.dict(os.environ, {'CODEX_HOME': str(self.home / '.codex-work')}):
            output, _ = runtime.hook('PreToolUse', {'cwd': str(self.cwd)})
        self.assertEqual(output['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertFalse(marker.exists())

    def test_same_boundary_different_manifest_denied_before_shared_hook(self):
        first = self.manifest('first', match=['PersonalOrg/first'])
        self.manifest('second', match=['PersonalOrg/second'])
        marker = self.base / 'must-not-exist'
        self.configure_hook('PreToolUse', self.stub_hook(marker=marker))
        self.remote = 'https://github.com/PersonalOrg/second.git'
        with patch.dict(os.environ, {'AGENT_CODEX_MANIFEST': str(first)}):
            output, code = runtime.hook('PreToolUse', {'cwd': str(self.cwd)})
            start_output, _ = runtime.hook('SessionStart', {'cwd': str(self.cwd)})
        self.assertEqual(code, 0)
        self.assertEqual(output['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertFalse(start_output['continue'])
        self.assertFalse(marker.exists())

    def test_same_manifest_different_cwd_remains_allowed(self):
        manifest = self.manifest()
        other = self.base / 'another-worktree'
        other.mkdir()
        marker = self.base / 'same-manifest-hook-ran'
        self.configure_hook('PreToolUse', self.stub_hook(marker=marker))
        with patch.dict(os.environ, {'AGENT_CODEX_MANIFEST': str(manifest),
                                    'AGENT_CODEX_LAUNCH_CWD': str(self.cwd)}):
            self.assertEqual(runtime.hook('PreToolUse', {'cwd': str(other)}), ({}, 0))
        self.assertEqual(json.loads(marker.read_text())['cwd'], str(other))

    def test_session_context_reads_canonical_rules_live(self):
        self.assertIn('Canonical rule v1', runtime.context(self.cwd))
        (self.root / 'rules/example.md').write_text('Canonical rule v2')
        output, code = runtime.hook('SessionStart', {'cwd': str(self.cwd)})
        self.assertEqual(code, 0)
        self.assertIn('Canonical rule v2', output['hookSpecificOutput']['additionalContext'])

    def test_codex_worker_launch_carries_the_worker_page_outside_task_text(self):
        patch.dict(os.environ, {'AGENT_WORKER_LAUNCH_ID': 'fixture-launch'}).start()
        page = self.root / 'skills/sk/skills/work-worker/SKILL.md'
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text('---\nname: work-worker\ndescription: Worker role\n---\n'
                        '# Worker\n## File operations\n\nDO preserve the fixture safeguard.\n')
        roles = self.root / 'contracts/agent_roles.json'
        roles.parent.mkdir(exist_ok=True)
        roles.write_text(json.dumps({'roles': [{'role': 'worker', 'skill': 'work-worker'}]}))
        self.save_auth({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'fixture-only'}})
        for ignored in (False, True):
            self.manifest(ignoreProjectInstructions=ignored)
            with patch.object(runtime.sys, 'argv', ['codex-launch.py', 'exec', 'literal task']), \
                 patch.object(runtime.os, 'getcwd', return_value=str(self.cwd)), \
                 patch.object(runtime.os, 'chdir'), patch.object(runtime.os, 'execve') as execute, \
                 patch.object(runtime, 'executable', return_value='/fixture/codex'), \
                 patch.object(runtime, 'check_models', return_value=[]), \
                 patch.object(runtime, 'feature_overrides', return_value=[]), \
                 patch.object(runtime, 'lower_worker_priority'), patch.object(runtime, 'close_idle_stdin'):
                runtime.launch()
            argv, env = execute.call_args.args[1:]
            self.assertEqual(argv[-2:], ['exec', 'literal task'])
            self.write('settings.json', {'hooks': {'SessionStart': [{'hooks': [{
                'type': 'command', 'command': '$HOME/.agents/bin/agent_runtime.py policy-hook'}]}]}})
            for source in ('startup', 'resume', 'compact'):
                with patch.dict(os.environ, env, clear=True):
                    output, code = runtime.hook('SessionStart', {'cwd': str(self.cwd), 'source': source})
                self.assertEqual(code, 0)
                text = output['hookSpecificOutput']['additionalContext']
                self.assertEqual(text.count('DO preserve the fixture safeguard.'), 1, source)
                self.assertNotIn('description: Worker role', text)
            with patch.dict(os.environ, env, clear=True):
                output, code = runtime.hook('SubagentStart', {'cwd': str(self.cwd), 'agent_id': 'search-child'})
            self.assertEqual(code, 0)
            self.assertNotIn('fixture safeguard', json.dumps(output))
            page.write_text(page.read_text().replace('fixture safeguard.', 'fixture safeguard v2.'))
            with patch.dict(os.environ, env, clear=True):
                self.assertIn('fixture safeguard v2.', runtime.context(self.cwd))
            page.write_text(page.read_text().replace('fixture safeguard v2.', 'fixture safeguard.'))

    def test_project_hook_worker_uses_the_destination_brief_only(self):
        page = (self.root/'skills/sk/skills/work-worker/SKILL.md').read_text()
        worker = {'AGENT_WORKER_LAUNCH_ID':'fixture-launch','AGENT_WORKER_BRIEF_SHA256':'task-digest'}
        (self.cwd/'.git').mkdir();(self.cwd/'.codex').mkdir()
        for own_hooks in (False,True):
            hooks = self.cwd/'.codex/hooks.json'
            if own_hooks:hooks.write_text('{}')
            with patch.dict(os.environ,worker):
                self.save_auth({'auth_mode':'chatgpt','tokens':{'access_token':'fixture-only'}})
                with patch.object(runtime.sys,'argv',['codex-launch.py','Do the fixture task.']), \
                     patch.object(runtime.os,'getcwd',return_value=str(self.cwd)), patch.object(runtime.os,'chdir'), \
                     patch.object(runtime.os,'execve') as execute, patch.object(runtime,'check_models',return_value=[]), \
                     patch.object(runtime,'executable',return_value='/fixture/codex'):
                    runtime.launch()
            argv,env = execute.call_args.args[1:]
            self.assertEqual(argv[-1].count('Fixture worker page'), int(own_hooks))
            if own_hooks:
                self.assertNotIn('--dangerously-bypass-hook-trust',argv)
                self.assertEqual(env['AGENT_WORKER_PAGE_DELIVERY'],'brief')
                with patch.dict(os.environ,env,clear=True):self.assertNotIn('Fixture worker page',runtime.context(self.cwd))
                recovered = runtime.worker_page_delivery([argv[-1]],self.cwd,dict(env))
                self.assertEqual(recovered[-1].count('Fixture worker page'),1)
                resumed = ['--model','fixture','resume','native-session','Continue the task.']
                self.assertEqual(runtime.worker_page_delivery(resumed,self.cwd,dict(env)),resumed)
        helper = runtime.worker_environment(['exec','helper'],dict(worker,AGENT_WORKER_PAGE_DELIVERY='brief'))
        self.assertEqual(runtime.worker_page_delivery(['exec','helper'],self.cwd,helper),['exec','helper'])
        claude = runtime.worker_environment(['Do the task.'],dict(worker,AGENT_WORKER_PAGE_DELIVERY='brief'),provider='anthropic')
        self.assertEqual(claude.get('AGENT_WORKER_PAGE_DELIVERY'),'')
        self.assertEqual(page,(self.root/'skills/sk/skills/work-worker/SKILL.md').read_text())

    def test_missing_worker_page_refuses_codex_before_exec(self):
        self.save_auth({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'fixture-only'}})
        page = self.root / 'skills/sk/skills/work-worker/SKILL.md'
        page.unlink()
        with patch.dict(os.environ, {'AGENT_WORKER_LAUNCH_ID':'fixture-launch'}), \
             patch.object(runtime.sys, 'argv', ['codex-launch.py', 'exec', 'literal task']), \
             patch.object(runtime.os, 'getcwd', return_value=str(self.cwd)), \
             patch.object(runtime.os, 'execve') as execute, \
             patch.object(runtime.os, 'chdir'), \
             patch.object(runtime, 'executable', return_value='/fixture/codex'), \
             patch.object(runtime, 'check_models', return_value=[]), \
             patch.object(runtime, 'feature_overrides', return_value=[]), \
             patch.object(runtime, 'lower_worker_priority'), patch.object(runtime, 'close_idle_stdin'), \
             self.assertRaises(SystemExit) as caught:
            runtime.launch()
        self.assertEqual(caught.exception.code, 1)
        execute.assert_not_called()

    def test_generic_headless_context_has_only_ownership_and_file_rule(self):
        with patch.dict(os.environ, {'AGENT_DELEGATED_WORKER':'1'}):
            text = runtime.context(self.cwd)
        self.assertIn('your supervisor owns the session plan', text)
        self.assertIn('Fixture file rule.', text)
        self.assertNotIn('Fixture worker page', text)

    def test_a_workers_own_helper_run_gets_no_worker_page(self):
        worker = {'AGENT_DELEGATED_WORKER':'1','AGENT_WORKER_LAUNCH_ID':'fixture-launch','AGENT_WORKER_BRIEF_SHA256':'x'}
        for args, provider in ((['-p','judge this'],'anthropic'),(['--print','x'],'anthropic'),(['exec','x'],'openai')):
            with patch.dict(os.environ, worker):
                os.environ.update(runtime.worker_environment(args, provider=provider))
                text = runtime.context(self.cwd)
            self.assertIn('your supervisor owns the session plan', text)
            self.assertNotIn('Fixture worker page', text)
        for args, provider in ((['a brief'],'anthropic'),(['resume','id','go on'],'openai')):
            self.assertEqual(runtime.worker_environment(args, worker, provider)['AGENT_WORKER_LAUNCH_ID'], 'fixture-launch')

    def test_session_context_names_a_delegated_worker_only_when_marked(self):
        self.assertNotIn('delegated worker', runtime.context(self.cwd))
        with patch.dict(os.environ, {'AGENT_DELEGATED_WORKER': '1', 'AGENT_WORKER_LAUNCH_ID': 'fixture-launch'}):
            self.assertIn('Session role: delegated worker', runtime.context(self.cwd))

    def test_install_is_idempotent_and_keeps_auth_files(self):
        home = self.home / '.codex'
        home.mkdir()
        auth = home / 'auth.json'
        auth.write_bytes(b'fixture-auth-do-not-touch')
        original = auth.stat().st_mtime_ns
        runtime.install(home)
        runtime.install(home)
        self.assertEqual((home / 'AGENTS.md').resolve(), (self.root / 'dotfiles/global-AGENTS.md').resolve())
        self.assertEqual(auth.read_bytes(), b'fixture-auth-do-not-touch')
        self.assertEqual(auth.stat().st_mtime_ns, original)

    def test_install_requires_replace_and_archives_existing_instructions(self):
        home = self.home / '.codex'
        home.mkdir()
        (home / 'AGENTS.md').write_text('old instructions')
        with self.assertRaisesRegex(ValueError, 'already exists'):
            runtime.install(home)
        runtime.install(home, replace=True)
        self.assertEqual((home / 'AGENTS.md.before-shared-config').read_text(), 'old instructions')
        self.assertTrue((home / 'AGENTS.md').is_symlink())

    def test_install_will_not_overwrite_previous_backup(self):
        home = self.home / '.codex'
        home.mkdir()
        (home / 'AGENTS.md').write_text('current')
        (home / 'AGENTS.md.before-shared-config').write_text('previous')
        with self.assertRaisesRegex(ValueError, 'Backup already exists'):
            runtime.install(home, replace=True)
        self.assertEqual((home / 'AGENTS.md').read_text(), 'current')

    def stub_binary(self, path, executable=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\nexit 0\n')
        path.chmod(0o700 if executable else 0o600)
        return path

    def test_launcher_explicit_binary_wins_over_path(self):
        self.stub_binary(self.base / 'path/codex')
        expected = self.stub_binary(self.base / 'explicit-codex')
        with patch.dict(os.environ, {'PATH': str(self.base / 'path'), 'AGENT_CODEX_BIN': str(expected)}):
            self.assertEqual(runtime.executable(), str(expected.resolve()))

    def test_launcher_invalid_explicit_binary_does_not_fall_back(self):
        self.stub_binary(self.base / 'path/codex')
        with patch.dict(os.environ, {'AGENT_CODEX_BIN': str(self.base / 'missing'),
                                     'PATH': str(self.base / 'path')}):
            with self.assertRaisesRegex(ValueError, 'Codex executable not found'):
                runtime.executable()

    def test_launcher_resolves_the_path_install(self):
        expected = self.stub_binary(self.base / 'path/codex')
        with patch.dict(os.environ, {'PATH': str(expected.parent)}):
            self.assertEqual(runtime.executable(), str(expected.resolve()))

    def test_launcher_excludes_root_wrapper_and_fails_when_no_native_remains(self):
        wrapper = self.stub_binary(self.base / 'wrapper/codex')
        with patch.dict(os.environ, {'PATH':str(wrapper.parent), 'AGENT_CODEX_WRAPPER_BIN':str(wrapper)}):
            with patch.object(runtime, 'FIXED_CODEX', ()), self.assertRaisesRegex(ValueError, 'Codex executable not found'):
                runtime.executable()
            fixed = self.stub_binary(self.base / 'homebrew/codex')
            with patch.object(runtime, 'FIXED_CODEX', (str(fixed),)):
                self.assertEqual(runtime.executable(), str(fixed.resolve()))
            native = self.stub_binary(self.home / '.local/share/fnm/node-versions/v24/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/vendor/x86_64/bin/codex')
            self.assertEqual(runtime.executable(),str(native.resolve()))

    def test_launcher_skips_its_own_symlink_on_path(self):
        own = self.stub_binary(self.root / 'bin/codex-launch.py')
        link = self.base / 'links/codex'
        link.parent.mkdir(parents=True)
        link.symlink_to(own)
        expected = self.stub_binary(self.base / 'path/codex')
        with patch.dict(os.environ, {'PATH': os.pathsep.join([str(link.parent), str(expected.parent)])}):
            self.assertEqual(runtime.executable(), str(expected.resolve()))

    def test_launcher_skips_a_wrapper_on_path_that_starts_it_again(self):
        """31 Dec 2026: on the shared Mac mini it picked our own wrapper, came back here and refused its own settings, so no Codex chat started."""
        wrapper = self.stub_binary(self.base / 'launchers/codex')
        wrapper.write_text('#!/bin/sh\nexec "$HOME/.agents/bin/codex-launch.py" "$@"\n')
        expected = self.stub_binary(self.base / 'path/codex')
        with patch.dict(os.environ, {'PATH': os.pathsep.join([str(wrapper.parent), str(expected.parent)])}):
            self.assertEqual(runtime.executable(), str(expected.resolve()))

    def test_provider_guard_distinguishes_metadata_from_inference(self):
        for args in (['--version'], ['--cd', 'review', 'mcp', 'list'], ['login', 'status'],
                     ['--profile', 'review', 'features', 'list']):
            with self.subTest(args=args):
                self.assertFalse(runtime.codex_inference(args))
        for args in ([], ['review', '--base', 'mcp'], ['exec', 'mcp'], ['app-server'],
                     ['--', 'mcp'], ['--model', 'gpt-6-astra', 'review']):
            with self.subTest(args=args):
                self.assertTrue(runtime.codex_inference(args))

    def test_read_only_sandbox_detection_for_the_judge_role(self):
        for args in (['exec', '-s', 'read-only', '-'], ['exec', '--sandbox', 'read-only'],
                     ['exec', '--sandbox=read-only']):
            with self.subTest(args=args):
                self.assertTrue(runtime.read_only_sandbox(args))
        for args in (['exec', '-'], ['exec', '-s', 'workspace-write'], ['exec', '-s', 'read-only', '-s', 'danger-full-access'],
                     ['exec', '--', '-s', 'read-only']):
            with self.subTest(args=args):
                self.assertFalse(runtime.read_only_sandbox(args))

    def test_launcher_executes_only_explicit_fixture_binary(self):
        self.manifest(match=[str(self.cwd)], connectors=[self.connector()])
        binary = self.base / 'stub-codex'
        binary.write_text('#!' + sys.executable + '\nimport json,os,sys\n'
                          'print(json.dumps({"args":sys.argv[1:],"cwd":os.getcwd(),'
                          '"home":os.environ.get("CODEX_HOME"),'
                          '"manifest":os.environ.get("AGENT_CODEX_MANIFEST"),'
                          '"provider":os.environ.get("AGENT_MODEL_PROVIDER"),"launch":os.environ.get("AGENT_CODEX_LAUNCH_CWD")}))\n')
        binary.chmod(0o700)
        runner = ('import importlib.util,sys\nfrom pathlib import Path\n'
                  'sys.path.insert(0,str(Path(sys.argv[1]).parent))\n'
                  's=importlib.util.spec_from_file_location("adapter",sys.argv[1]);m=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n'
                  'm.ROOT=Path(sys.argv[2]);m.origin=lambda cwd:""\n'
                  'sys.argv=["codex-launch.py","app-server","--stdio"];m.launch()\n')
        result = subprocess.run([sys.executable, '-c', runner, str(SOURCE), str(self.root)],
            env={'HOME': str(self.home), 'PATH': os.defpath, 'AGENT_CODEX_BIN': str(binary),
                 'CODEX_HOME': str(self.home / 'wrong')},
            cwd=self.cwd, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output['cwd'], str(self.cwd.resolve()))
        self.assertEqual(output['home'], str(self.home / '.codex'))
        self.assertEqual(output['provider'], 'openai')
        self.assertEqual(output['launch'], str(self.cwd.resolve()))
        self.assertEqual(output['manifest'], str(self.registry_roots['personal'] / 'projects/personal.json'))
        self.assertEqual(output['args'][-2:], ['app-server', '--stdio'])
        self.assertTrue(any(value.startswith('mcp_servers.') for value in output['args']))

    def feature_codex(self, accepts_tables):
        """A stub Codex that rejects (old CLI) or accepts (new CLI) a table-valued feature."""
        binary = self.base / ('codex-new' if accepts_tables else 'codex-old')
        failure = ('echo "Error: config.toml:3:22: invalid type: map, expected a boolean" >&2\n'
                   'echo "    in \\`features\\`" >&2\nexit 1\n')
        binary.write_text('#!/bin/sh\n' + ('exit 0\n' if accepts_tables else failure))
        binary.chmod(0o700)
        return str(binary)

    def write_codex_config(self, text):
        home = self.home / '.codex'
        home.mkdir(parents=True, exist_ok=True)
        (home / 'config.toml').write_text(text)
        return home

    def test_table_valued_features_get_boolean_overrides_only_where_codex_rejects_them(self):
        # The fix for `codex exec` failing on "invalid type: map, expected a boolean in features" after
        # the ChatGPT desktop app wrote `context_management = { experimental_mode = true }`.
        home = self.write_codex_config(
            'model = "fixture"\n[features]\njs_repl = false\n'
            'context_management = { experimental_mode = true }\n'
            'paused = { enabled = false, experimental_mode = true }\nempty = {}\n'
            'nested = { mode = { on = true } }\n')
        original = (home / 'config.toml').read_bytes()
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            old = runtime.feature_overrides(self.feature_codex(False), home, dict(os.environ))
        self.assertEqual(old, ['-c', 'features.context_management=true', '-c', 'features.empty=false',
                               '-c', 'features.nested=true', '-c', 'features.paused=false'])
        self.assertTrue(all(tomllib.loads(value) for value in old[1::2]))
        self.assertIn('features.context_management', errors.getvalue())
        self.assertEqual(runtime.feature_overrides(self.feature_codex(True), home, dict(os.environ)), [])
        self.assertEqual((home / 'config.toml').read_bytes(), original, 'never rewrite the Codex config')

    def test_feature_overrides_skip_the_probe_without_table_values_and_never_block(self):
        missing = str(self.base / 'no-such-codex')
        home = self.write_codex_config('[features]\njs_repl = false\n')
        self.assertEqual(runtime.feature_overrides(missing, home, dict(os.environ)), [])
        home = self.write_codex_config('[features]\nx = { on = true }\n')
        self.assertEqual(runtime.feature_overrides(missing, home, dict(os.environ)), [])
        home = self.write_codex_config('not = [valid toml')
        self.assertEqual(runtime.feature_overrides(self.feature_codex(False), home, dict(os.environ)), [])

    def test_launch_passes_the_feature_override_to_a_codex_that_rejects_tables(self):
        self.save_auth({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'fixture-only'}})
        self.write_codex_config('[features]\ncontext_management = { experimental_mode = true }\n')
        binary = self.feature_codex(False)
        with patch.object(runtime.sys, 'argv', ['codex-launch.py', 'exec', 'do a task']), \
             patch.object(runtime.os, 'getcwd', return_value=str(self.cwd)), \
             patch.object(runtime.os, 'chdir'), \
             patch.object(runtime.os, 'execve') as execute, \
             patch.object(runtime, 'executable', return_value=binary), \
             contextlib.redirect_stderr(io.StringIO()):
            runtime.launch()
        argv = execute.call_args.args[1]
        self.assertIn('features.context_management=true', argv)
        self.assertLess(argv.index('features.context_management=true'), argv.index('exec'))

    def test_launcher_relative_cd_is_not_applied_twice(self):
        self.save_auth({'auth_mode': 'chatgpt', 'tokens': {'access_token': 'fixture-only'}})
        with patch.object(runtime.sys, 'argv', ['codex-launch.py', '-C', 'workspace', 'exec']), \
             patch.object(runtime.os, 'getcwd', return_value=str(self.base)), \
             patch.object(runtime.os, 'chdir') as change_directory, \
             patch.object(runtime.os, 'execve') as execute, \
             patch.object(runtime, 'executable', return_value='/fixture/codex'):
            runtime.launch()
        launch_directory = Path(change_directory.call_args.args[0])
        argv = execute.call_args.args[1]
        effective = launch_directory
        for index, arg in enumerate(argv):
            if arg in ('-C', '--cd'):
                effective = launch_directory / argv[index + 1]
            elif arg.startswith('--cd='):
                effective = launch_directory / arg.split('=', 1)[1]
        self.assertEqual(effective.resolve(), self.cwd.resolve())



class ProfileCodexHomeTests(unittest.TestCase):
    """A client worker keeps its profile's CODEX_HOME; any undeclared home (an old API-key home) falls back."""

    def test_declared_profile_home_is_kept_and_others_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            ident = Path(tmp) / 'identity.local.json'
            ident.write_text(json.dumps({'profiles': {
                'personal': {'owner': True},
                'client': {'match': ['ClientLLC'], 'logins': {'codex': str(Path(tmp) / '.codex-client')}}}}))
            with mock.patch.dict(os.environ, AGENT_IDENTITY_FILE=str(ident)):
                kept = runtime.subscription_home({'CODEX_HOME': str(Path(tmp) / '.codex-client')})
                old = runtime.subscription_home({'CODEX_HOME': str(Path.home() / '.codex-work')})
                unset = runtime.subscription_home({})
        self.assertEqual(kept, Path(tmp) / '.codex-client')
        self.assertEqual(old, Path.home() / '.codex')
        self.assertEqual(unset, Path.home() / '.codex')

if __name__ == '__main__':
    unittest.main()
