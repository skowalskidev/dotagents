#!/usr/bin/env python3
"""Offline dispatch/navigation regression tests; temporary registry, no keys or live services."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import connector_fallback as fallback
import connector_registry as registry
import worker_launch


class ConnectorFirstTests(unittest.TestCase):
    def setUp(self):
        admission = patch.object(worker_launch, 'update_admission', return_value=contextlib.nullcontext(True))
        admission.start()
        self.addCleanup(admission.stop)  # transport/lock behavior is covered by herdr_update.test.py
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.cwd = self.base / 'project'
        self.cwd.mkdir()
        self.root = self.base / 'registry'
        (self.root / 'projects').mkdir(parents=True)
        (self.root / 'index.json').write_text(json.dumps({'boundary': 'personal', 'match': [str(self.cwd)]}))
        (self.root / 'projects' / 'sample.json').write_text(json.dumps({'match': [str(self.cwd)]}))
        self.ident = self.base / 'identity.json'
        self.ident.write_text(json.dumps({'connectorRoots': {'personal': str(self.root)}}))
        self.env = patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(self.ident),
                                         'AGENT_CONNECTOR_ROOTS': 'personal=' + str(self.root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.record = {'provider': 'revenuecat', 'scope': 'shared-account',
                       'capabilities': ['revenuecat.read'], 'routes': [
                           {'id': 'local', 'name': 'vendor-local', 'kind': 'api'},
                           {'id': 'vault', 'name': 'vendor-vault', 'kind': 'api'}]}
        self.save()
        self.brief = 'API route first, then open RevenueCat dashboard webhook deliveries in the signed-in Chrome browser.'

    def save(self):
        (self.root / 'revenuecat.json').write_text(json.dumps(self.record))

    def failures(self):
        for route in ('local', 'vault'):
            registry.record('revenuecat', route, 'fail', str(self.cwd), reason='requested read unavailable')

    def output(self, as_json=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            registry.main(['resolve', 'revenuecat', '--cwd', str(self.cwd)] + (['--json'] if as_json else []))
        return out.getvalue()

    def hook(self, tool, data):
        result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] /
                                'hooks/connector-first-guard.py')], input=json.dumps({
                                    'tool_name': tool, 'tool_input': data, 'cwd': str(self.cwd)}),
                                capture_output=True, text=True, cwd=self.cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)['hookSpecificOutput'].get('permissionDecision', 'allow') if result.stdout else 'allow'

    def auth(self, entries):
        path = self.base / 'session.jsonl'
        path.write_text('\n'.join(json.dumps(entry) for entry in entries) + '\n')
        return fallback.auth_problems(str(path))

    def use(self, command, uid='resolve', tool='Bash'):
        return {'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'name': tool, 'id': uid,
             'input': {'cmd' if tool == 'exec_command' else 'command': command}}]}}

    def result(self, text, uid='resolve', **extra):
        return {'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': uid, 'content': text, **extra}]}}

    def say(self, text):
        return {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': text}]}}

    def ladder(self, provider='github', outcome='fail', json_output=False):
        output = (json.dumps({'routes': [{'provider': provider, 'route': 'cli'}]}) if json_output else
                  f'personal routes for {provider}.media.read, try in this order:\n1. {provider}/cli  [cli gh]  ok')
        return [self.use(f'python3 connector_registry.py resolve {provider}.media.read'), self.result(output),
                self.use(f'python3 connector_registry.py record {provider} cli {outcome}', 'record'),
                self.result(f'recorded {outcome} for {provider}/cli at now', 'record')]

    def test_login_gate_without_any_resolve_and_unmatched_prompt(self):
        ask = self.say('Action needed: Sign in to GitHub to view the PR video.')
        self.assertIn('resolve github.', ' '.join(self.auth([ask])))
        for text in ('Action needed: Log-in to Hostinger hPanel.',
                     'Action needed: Open the Hostinger dashboard.',
                     '1. Sign in to GitHub.', '**Action needed:** Sign in to GitHub.',
                     'Please sign in to ExampleVendor.'):
            self.assertTrue(self.auth([self.say(text)]), text)

    def test_login_gate_requires_resolver_output_and_completed_record(self):
        ask = self.say('Please sign in to GitHub.')
        for entries in (self.ladder()[:1], self.ladder()[:2], self.ladder()[:3],
                        self.ladder()[:3] + [self.result('permission denied', 'record', is_error=True)]):
            self.assertTrue(self.auth(entries + [ask]))
        for as_json in (False, True):
            self.assertFalse(self.auth(self.ladder(json_output=as_json) + [ask]))

    def test_success_and_unrelated_resolve_do_not_authorize_login_ask(self):
        ask = self.say('Action needed: Sign in to GitHub.')
        self.assertIn('successful route', ' '.join(self.auth(self.ladder(outcome='ok') + [ask])))
        self.assertIn('resolve github.', ' '.join(self.auth(self.ladder('slack') + [ask])))
        self.assertTrue(self.auth([self.use('echo "connector_registry.py resolve github.media.read"'),
                                   self.result('no personal route declares github.media.read; check tools'), ask]))

    def test_empty_resolution_and_session_receipts_survive_user_turns(self):
        entries = [self.use('python3 connector_registry.py resolve hostinger.metrics.read'),
                   self.result('no personal route declares hostinger.metrics.read; check the host tool list', is_error=True),
                   {'type': 'user', 'message': {'role': 'user', 'content': 'Continue.'}},
                   self.say('Action needed: Open the Hostinger dashboard.')]
        self.assertFalse(self.auth(entries))
        # A later empty unrelated resolve cannot erase an outstanding route.
        self.assertTrue(self.auth(self.ladder()[:2] + entries + [self.say('Sign in to GitHub.')]))

    def test_profile_resolver_output_counts_as_a_receipt(self):
        # The resolver names a profile root's boundary, which may hold a hyphen, and the session profile.
        entries = [self.use('python3 connector_registry.py resolve hostinger.metrics.read'),
                   self.result('no client-co route declares hostinger.metrics.read (profile client-co); check the '
                               'host tool list', is_error=True),
                   self.say('Action needed: Open the Hostinger dashboard.')]
        self.assertFalse(self.auth(entries))
        ladder = self.ladder()
        ladder[1] = self.result('client-co routes for github.media.read (profile client-co, project p), try in this '
                                'order:\n1. github/cli  [cli gh]  ok')
        self.assertFalse(self.auth(ladder + [self.say('Please sign in to GitHub.')]))

    def test_a_profile_root_replaces_the_class_root_for_provider_hosts(self):
        client = self.base / 'client-registry'
        client.mkdir()
        (client / 'index.json').write_text(json.dumps({'boundary': 'client', 'match': []}))
        (client / 'vendor.json').write_text(json.dumps({
            'provider': 'vendor', 'scope': 'shared-account', 'dashboardHosts': ['console.client.test'],
            'routes': [{'id': 'api', 'name': 'vendor-api', 'kind': 'api'}]}))
        self.ident.write_text(json.dumps({'profiles': {'personal': {'owner': True},
                                                       'client': {'match': [str(self.cwd)]}}}))
        roots = 'personal=' + str(self.root) + ',client=' + str(client)
        with patch.dict(os.environ, {'AGENT_CONNECTOR_ROOTS': roots}):
            hosts = fallback.providers(str(self.cwd))
            self.assertEqual((hosts.get('vendor'), 'revenuecat' in hosts), (['console.client.test'], False))
            self.ident.write_text(json.dumps({'profiles': {'personal': {'owner': True}, 'client': {'match': ['x/']}}}))
            self.assertEqual(('vendor' in fallback.providers(str(self.cwd)),
                              'revenuecat' in fallback.providers(str(self.cwd))), (False, True))

    def test_auth_explanations_app_walks_and_old_requests_do_not_flag(self):
        for text in ('No login required; GitHub fetch worked.', 'GitHub is already signed in.',
                     'Do not sign in to GitHub.', 'The login screen renders correctly.',
                     'Action needed: Tap Sign in on the localhost preview.'):
            self.assertFalse(self.auth([self.say(text)]), text)
        self.assertFalse(self.auth([self.say('Please sign in to GitHub.'), self.use('gh --version'),
                                    self.say('The authenticated fetch worked.')]))

    def test_native_codex_command_receipts(self):
        entries = []
        for item in self.ladder():
            block = item['message']['content'][0]
            if block['type'] == 'tool_use':
                payload = {'type': 'function_call', 'name': 'exec_command', 'call_id': block['id'],
                           'arguments': json.dumps({'cmd': block['input']['command']})}
            else:
                payload = {'type': 'function_call_output', 'call_id': block['tool_use_id'],
                           'output': json.dumps({'exit_code': 0, 'output': block['content']})}
            entries.append({'type': 'response_item', 'payload': payload})
        entries.append({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant',
                         'content': [{'type': 'output_text', 'text': 'Please sign in to GitHub.'}]}})
        self.assertFalse(self.auth(entries))
        self.assertTrue(self.auth(entries[-1:]))

    def test_browser_context_covers_read_click_and_cli_routes(self):
        for tool in ('mcp__chrome-devtools__list_pages', 'mcp__claude-in-chrome__read_page',
                     'mcp__playwright__browser_click', 'mcp__cua_repl__js'):
            self.assertIn('resolve', fallback.browser_advice(tool, {}, str(self.cwd)))
        with patch.object(fallback.shutil, 'which', return_value='/bin/gh'):
            self.assertIn('github', fallback.browser_advice('mcp__chrome-devtools__new_page',
                          {'url': 'https://github.com/user-attachments/assets/fixture'}, str(self.cwd)))
        for kind in ('cli', 'mcp-http', 'codex-app', 'claude-connector'):
            self.record['routes'][0]['kind'] = self.record['routes'][1]['kind'] = kind
            self.save()
            self.assertEqual(self.hook('mcp__chrome-devtools__navigate_page',
                                      {'url': 'https://app.revenuecat.com'}), 'deny')

    def test_worker_dispatch_blocks_before_launch_with_control(self):
        args = type('Args', (), {'brief': self.brief, 'cwd': str(self.cwd), 'name': 'fixture',
                               'on': None, 'parent': None, 'wait': 0})()
        run = unittest.mock.Mock()
        rc, result = worker_launch.launch(args, run=run)
        self.assertEqual(rc, 2)
        self.assertIn('Connector-first', result['error'])
        run.assert_not_called()
        # Removing this guard restores the original hc dispatch on the same bad brief.
        run.return_value = subprocess.CompletedProcess([], 0, '', '')
        # Billing-boundary reads and recovery receipt capture are not under test here.
        with patch.object(fallback, 'brief_problem', return_value=None), patch.object(
                worker_launch, 'started', return_value=(True, '')), patch.object(
                worker_launch, 'login_problem', return_value=''), patch.object(
                worker_launch, 'remember_launch'), patch.object(
                worker_launch, 'repo_profile', return_value='personal'), patch.object(
                worker_launch, 'place_worker', return_value=(0, {'local': True, 'name': 'here'}, 'fixture')):
            rc, _ = worker_launch.launch(args, run=run)
        self.assertEqual(rc, 0)
        dispatches = [call.args[0] for call in run.call_args_list
                      if call.args and call.args[0][:2] == ['hc', 'run']]
        self.assertEqual(len(dispatches), 1)
        self.assertEqual(dispatches[0][2:6], ['--bg', '--name', 'fixture', '--cwd'])

    def test_brief_requires_resolver_and_actual_failures(self):
        self.assertIsNotNone(fallback.brief_problem(self.brief, str(self.cwd)))
        claim = self.brief + '\n' + self.output() + '\nAll revenuecat API routes failed.'
        self.assertIsNotNone(fallback.brief_problem(claim, str(self.cwd)))
        registry.record('revenuecat', 'local', 'fail', str(self.cwd), reason='unavailable')
        self.assertIn('vault', fallback.brief_problem(claim, str(self.cwd)))
        self.failures()
        self.assertIsNotNone(fallback.brief_problem(self.brief, str(self.cwd)))
        for as_json in (False, True):
            full = self.brief + '\n' + self.output(as_json) + '\nAll revenuecat API routes failed.'
            self.assertIsNone(fallback.brief_problem(full, str(self.cwd)))

    def test_success_stale_and_other_project_failures_do_not_clear(self):
        self.failures()
        registry.record('revenuecat', 'vault', 'ok', str(self.cwd))
        self.assertIsNotNone(fallback.navigation_problem('https://app.revenuecat.com', str(self.cwd)))
        self.failures()
        health = json.loads((self.root / 'health.json').read_text())
        health['revenuecat/vault'].pop('lastSuccess', None)
        health['revenuecat/vault']['lastFailure']['project'] = 'other'
        (self.root / 'health.json').write_text(json.dumps(health))
        self.assertIsNotNone(fallback.navigation_problem('https://app.revenuecat.com', str(self.cwd)))
        health['revenuecat/vault']['lastFailure'].update(at='2000-01-01T00:00:00Z', project='sample')
        (self.root / 'health.json').write_text(json.dumps(health))
        self.assertIsNotNone(fallback.navigation_problem('https://app.revenuecat.com', str(self.cwd)))

    def test_browser_tool_names_and_app_preview(self):
        for tool in ('mcp__claude-in-chrome__navigate', 'mcp__chrome-devtools__navigate_page',
                     'mcp__chrome_devtools__new_page', 'mcp__playwright__browser_navigate'):
            self.assertEqual(self.hook(tool, {'url': 'https://app.revenuecat.com/projects'}), 'deny')
            for url in ('http://localhost:3000', 'http://127.0.0.1:55221/app',
                        'https://preview.example.test', 'https://www.revenuecat.com/docs',
                        'https://app.revenuecat.com.evil.test', 'https://example.test/?next=https://app.revenuecat.com'):
                self.assertEqual(self.hook(tool, {'url': url}), 'allow', url)
        self.failures()
        self.assertEqual(self.hook('mcp__claude-in-chrome__navigate', {'url': 'https://app.revenuecat.com'}), 'allow')

    def test_hc_send_launch_and_agent_briefs(self):
        self.assertEqual(self.hook('Bash', {'command': 'hc send t9 ' + shlex.quote(self.brief)}), 'deny')
        self.assertEqual(self.hook('Bash', {'command': 'hc run --bg claude ' + shlex.quote(self.brief)}), 'deny')
        self.assertEqual(self.hook('Agent', {'prompt': self.brief}), 'deny')
        self.assertEqual(self.hook('Bash', {'command': 'python3 worker_launch.py --name x --cwd ' +
                                         shlex.quote(str(self.cwd)) + ' ' + shlex.quote(self.brief)}), 'deny')
        self.failures()
        full = self.brief + '\n' + self.output() + '\nAll revenuecat API routes failed.'
        self.assertEqual(self.hook('Bash', {'command': 'hc send t9 ' + shlex.quote(full)}), 'allow')

    def test_file_backed_relay_and_browser_launches(self):
        brief = self.base / 'brief.txt'
        brief.write_text(self.brief)
        self.assertEqual(self.hook('Bash', {'command': 'hc send t9 "$(cat ' + str(brief) + ')"'}), 'deny')
        for cmd in ('test-browser.sh launch https://app.revenuecat.com',
                    'open -a "Google Chrome for Testing" https://app.revenuecat.com',
                    'npx playwright open https://app.revenuecat.com',
                    'node -e "page.goto(\'https://app.revenuecat.com\')"'):
            self.assertEqual(self.hook('Bash', {'command': cmd}), 'deny', cmd)
        script = self.base / 'walk.py'
        script.write_text('from playwright.sync_api import sync_playwright\npage.goto("https://app.revenuecat.com")\n')
        self.assertEqual(self.hook('Bash', {'command': 'python3 ' + str(script)}), 'deny')
        for cmd in ('rg app.revenuecat.com .', 'echo https://app.revenuecat.com',
                    'test-browser.sh launch http://localhost:3000'):
            self.assertEqual(self.hook('Bash', {'command': cmd}), 'allow', cmd)

    def test_private_host_mapping_unknown_provider_and_no_api_routes(self):
        self.record['dashboardHosts'] = ['console.vendor.test']
        self.save()
        self.assertIsNotNone(fallback.navigation_problem('https://console.vendor.test', str(self.cwd)))
        self.assertIsNone(fallback.navigation_problem('https://unknown.vendor.test', str(self.cwd)))
        self.record['routes'][0]['kind'] = self.record['routes'][1]['kind'] = 'browser'
        self.save()
        self.assertIsNone(fallback.navigation_problem('https://console.vendor.test', str(self.cwd)))

    def test_wrong_boundary_and_negative_brief_pass(self):
        (self.root / 'index.json').write_text(json.dumps({'boundary': 'work'}))
        self.assertIsNone(fallback.brief_problem(self.brief, str(self.cwd)))
        (self.root / 'index.json').write_text(json.dumps({'boundary': 'personal'}))
        self.assertIsNone(fallback.brief_problem("Do not open RevenueCat dashboard. Resolve connectors first.", str(self.cwd)))

    def test_url_only_negative_opener_and_unrelated_preview(self):
        for brief in ('Inspect https://app.revenuecat.com/projects/x',
                      'Do not use an improvised API. Open RevenueCat dashboard in Chrome.'):
            self.assertIsNotNone(fallback.brief_problem(brief, str(self.cwd)), brief)
        for brief in ('Read RevenueCat API. Open http://localhost:3000 in browser.',
                      'Read RevenueCat API and open http://localhost:3000 in browser.',
                      'Read RevenueCat documentation in browser at https://www.revenuecat.com/docs'):
            self.assertIsNone(fallback.brief_problem(brief, str(self.cwd)), brief)
        self.assertEqual(self.hook('Bash', {'command': 'echo open https://app.revenuecat.com'}), 'allow')
        self.assertEqual(self.hook('Bash', {'command': 'echo open https://app.revenuecat.com; '
                                         'test-browser.sh launch https://app.revenuecat.com'}), 'deny')

    def test_remote_worker_uses_dispatch_checkout_not_remote_path(self):
        args = type('Args', (), {'brief': self.brief, 'cwd': '/home/worker/remote-project', 'name': 'fixture',
                               'on': 'remote', 'parent': None, 'wait': 0})()
        run = unittest.mock.Mock()
        with patch.object(worker_launch.Path, 'cwd', return_value=self.cwd):
            rc, _ = worker_launch.launch(args, run=run)
        self.assertEqual(rc, 2)
        run.assert_not_called()
        cmd = 'python3 worker_launch.py --name x --on remote --cwd /home/worker/remote-project ' + shlex.quote(self.brief)
        self.assertEqual(self.hook('Bash', {'command': cmd}), 'deny')

    def test_automatic_remote_placement_rechecks_dispatch_context_before_auth(self):
        # The source has no vendor route in its boundary; the dispatch project has one.
        # The final remote path must never stand in for that local dispatch context.
        source = self.base / 'unregistered-source'
        self.ident.write_text(json.dumps({'workOrgMatch': 'WorkOrg',
                                         'connectorRoots': {'personal': str(self.root)}}))
        args = type('Args', (), {'brief': self.brief, 'cwd': str(source), 'name': 'fixture',
                               'on': None, 'parent': None, 'wait': 0})()
        check_brief = fallback.brief_problem
        with patch.object(registry, 'origin', side_effect=lambda cwd: 'git@example.test:WorkOrg/app.git'
                          if str(cwd) == str(source) else 'git@example.test:me/app.git'), patch.object(
                worker_launch.Path, 'cwd', return_value=self.cwd), patch.object(
                worker_launch, 'repo_profile', return_value='personal'), patch.object(
                worker_launch, 'place_worker', return_value=(0, {'local': False, 'name': 'remote'}, 'fixture')), \
                patch.object(worker_launch, 'targets', return_value=('remote-ssh', 'remote-herdr')), patch.object(
                worker_launch, 'remote_home', return_value='/home/worker'), patch.object(
                fallback, 'brief_problem', wraps=check_brief) as checked, patch.object(
                worker_launch, 'login_problem') as login:
            run = unittest.mock.Mock()
            rc, result = worker_launch.launch(args, run=run)
        self.assertEqual(rc, 2)
        self.assertIn('Connector-first', result['error'])
        self.assertEqual([c.args[1] for c in checked.call_args_list], [str(source), str(self.cwd)])
        login.assert_not_called()
        run.assert_not_called()
        self.assertIsNone(args.on)
        self.assertEqual(args.cwd, str(source))

    def test_automatic_local_placement_keeps_source_connector_context(self):
        args = type('Args', (), {'brief': 'Review the patch.', 'cwd': str(self.cwd), 'name': 'fixture',
                               'on': None, 'parent': None, 'wait': 0})()
        run = unittest.mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with patch.object(worker_launch, 'repo_profile', return_value='personal'), patch.object(
                worker_launch, 'place_worker', return_value=(0, {'local': True, 'name': 'here'}, 'fixture')), patch.object(
                worker_launch, 'started', return_value=(True, '')), patch.object(
                worker_launch, 'login_problem', return_value='') as login, patch.object(
                fallback, 'brief_problem', return_value=None) as checked:
            rc, _ = worker_launch.launch(args, run=run)
        self.assertEqual(rc, 0)
        self.assertEqual([c.args[1] for c in checked.call_args_list], [str(self.cwd), str(self.cwd)])
        login.assert_called_once()
        self.assertNotIn('--on', run.call_args.args[0])

    def test_malformed_hook_and_offline_python_pass(self):
        self.assertEqual(self.hook('mcp__claude-in-chrome__navigate', {'url': 'https://[bad'}), 'allow')
        script = self.base / 'offline.py'
        script.write_text('text = "playwright https://app.revenuecat.com"\nprint(text)\n')
        self.assertEqual(self.hook('Bash', {'command': 'python3 ' + str(script)}), 'allow')

    def test_invalid_dashboard_mapping_rejected(self):
        for hosts in ('console.vendor.test', ['https://console.vendor.test'], ['*.vendor.test']):
            self.record['dashboardHosts'] = hosts
            self.save()
            self.assertTrue(registry.load_all()[0]['errors'])


if __name__ == '__main__':
    unittest.main()
