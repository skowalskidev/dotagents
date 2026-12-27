#!/usr/bin/env python3
"""Offline dispatch/navigation regression tests; temporary registry, no keys or live services."""
import contextlib
import argparse
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import connector_fallback as fallback
import connector_registry as registry
import worker_launch

LIFECYCLE_HOOK = Path(os.environ.get('CONNECTOR_LADDER_TEST_HOOK',
                      str(Path(__file__).resolve().parents[1] / 'hooks/connector-first-guard.py')))


class ConnectorFirstTests(unittest.TestCase):
    def setUp(self):
        scan = patch.object(worker_launch.machine_allocator, "schedule_outcome_scan")
        scan.start()
        self.addCleanup(scan.stop)
        binary = patch.object(worker_launch, 'provider_available',return_value=True)
        binary.start()
        self.addCleanup(binary.stop)
        # The fixture terminal below is a Codex one; the host's live provider order must not pick another.
        providers = patch.object(worker_launch, 'order', return_value=['openai'])
        providers.start()
        self.addCleanup(providers.stop)
        receipt = patch.object(worker_launch, 'bound_terminal', return_value={'address':'t7','agent':'codex','state':'live','created_ms':7})
        receipt.start()
        self.addCleanup(receipt.stop)
        admission = patch.object(worker_launch, 'update_admission', return_value=contextlib.nullcontext(True))
        admission.start()
        self.addCleanup(admission.stop)  # transport/lock behavior is covered by herdr_update.test.py
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        kept = patch.object(worker_launch, 'receipt_path', side_effect=lambda name: self.base / 'receipts' / (name.replace(':', '-') + '.json'))
        kept.start()
        self.addCleanup(kept.stop)  # never this machine's own record of launches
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
        said = json.loads(result.stdout)['hookSpecificOutput'] if result.stdout else {}
        self.assertNotIn('permissionDecision', said)  # it advises and refuses nothing (Simon, 26 Dec 2026)
        return 'advised' if 'Rule: rules/connectors.md' in said.get('additionalContext', '') else 'allow'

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

    def test_catalog_only_resolution_never_demands_a_local_record(self):
        # A worker imports the home catalog, not the home's executable provider records.
        ask = self.say('Action needed: Sign in to GitHub.')
        for output in (
                'work routes for github.read (profile work), try in this order; record each outcome:\n'
                '1. github/home-cli  [cli gh]  catalog-only; home-broker (approved read template); untested',
                json.dumps({'routes': [{'provider': 'github', 'route': 'home-cli',
                                       'state': 'catalog-only'}]})):
            with self.subTest(output=output):
                entries = [self.use('python3 connector_registry.py resolve github.read'),
                           self.result(output),
                           self.use('python3 connector_registry.py record github home-cli fail', 'record'),
                           self.result('connector registry: no work provider named github', 'record', is_error=True), ask]
                problems = self.auth(entries)
                self.assertIn('approved home broker', ' '.join(problems))
                self.assertIn('to your parent', ' '.join(problems))
                self.assertIn('home owner', ' '.join(problems))
                self.assertNotIn('hold no recorded outcome', ' '.join(problems))
                # An agent's prose and a forged local success cannot convert home metadata
                # into an applicable remote login or local credential route.
                self.assertTrue(self.auth(entries[:-1] + [
                    self.say('The broker is unavailable.'),
                    self.use('python3 connector_registry.py record github home-cli ok', 'pretend-ok'),
                    self.result('recorded ok for github/home-cli at now', 'pretend-ok'), ask]))

    def test_catalog_only_route_does_not_hide_a_local_route_without_outcome(self):
        for output in (
                'work routes for github.read (profile work), try in this order; record each outcome:\n'
                '1. github/local-cli  [cli gh]  untested\n'
                '2. github/home-cli  [cli gh]  catalog-only; home-broker (approved read template); untested',
                json.dumps({'routes': [{'provider': 'github', 'route': 'local-cli', 'state': 'untested'},
                                       {'provider': 'github', 'route': 'home-cli', 'state': 'catalog-only'}]})):
            with self.subTest(output=output):
                problems = self.auth([self.use('python3 connector_registry.py resolve github.read'),
                                      self.result(output), self.say('Please sign in to GitHub.')])
                missing = [problem for problem in problems if 'hold no recorded outcome' in problem]
                self.assertIn('github/local-cli', ' '.join(missing))
                self.assertNotIn('github/home-cli', ' '.join(missing))
                self.assertIn('approved home broker', ' '.join(problems))

    def test_new_resolution_replaces_home_metadata_without_erasing_other_capabilities(self):
        home = [self.use('python3 connector_registry.py resolve github.read'), self.result(json.dumps({
            'routes': [{'provider': 'github', 'route': 'home-cli', 'state': 'catalog-only'}]}))]
        unrelated = [self.use('python3 connector_registry.py resolve hostinger.read', 'other'),
                     self.result('no work route declares hostinger.read; check tools', 'other')]
        self.assertTrue(self.auth(home + unrelated + [self.say('Please sign in to GitHub.')]))
        local = [self.use('python3 connector_registry.py resolve github.read', 'local'),
                 self.result(json.dumps({'routes': []}), 'local')]
        self.assertFalse(self.auth(home + local + [self.say('Please sign in to GitHub.')]))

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

    def test_portable_work_project_requires_its_own_api_failure_receipts(self):
        target = 'https://github.com/ExampleWork/product'
        other = 'https://github.com/ExampleWork/another'
        work = self.base/'work-registry'
        self.root.rename(work)
        (work/'index.json').write_text(json.dumps({'boundary':'work','match':['ExampleWork/']}))
        for name, slug in [('sample','ExampleWork/product'),('another','ExampleWork/another')]:
            (work/'projects'/(name+'.json')).write_text(json.dumps({'match':[slug]}))
        self.ident.write_text(json.dumps({'workOrgMatch':'ExampleWork','connectorRoots':{'work':str(work)}}))
        request = argparse.Namespace(repo='sample',cwd=None,brief=self.brief,name='fixture',wait=0,parent=None)
        with patch.dict(os.environ,AGENT_CONNECTOR_ROOTS='work='+str(work)), patch.object(
                registry,'origin',return_value='https://github.com/ExamplePersonal/dispatcher'):
            self.assertIsNone(fallback.brief_problem(self.brief,str(self.cwd)))
            for route in ('local','vault'):
                registry.record('revenuecat',route,'fail',str(self.cwd),remote=other,reason='fixture API unavailable')
            self.assertIn('failures for this project',fallback.brief_problem(self.brief,'',remote=target))
            self.assertIn('failures for this project',fallback.shell_problem(
                'worker_launch.py --repo sample '+shlex.quote(self.brief),str(self.cwd)))
            for on in (None,'remote'):
                request.on=on
                with patch.object(worker_launch,'place_worker',return_value=(0,dict(name='remote',local=False),'fixture')), patch.object(
                        worker_launch,'targets',return_value=('remote','native')), patch.object(
                        worker_launch,'registered_checkout',return_value='/srv/product'), patch.object(
                        worker_launch,'checkout_origin',return_value=target), patch.object(
                        worker_launch,'login_problem') as login, patch.object(worker_launch,'sync_worker_catalog') as sync:
                    rc,result=worker_launch.launch(request,run=unittest.mock.Mock())
                self.assertEqual(rc,2)
                self.assertIn('failures for this project',result['error'])
                login.assert_not_called()
                sync.assert_not_called()

        with patch.dict(os.environ,AGENT_CONNECTOR_ROOTS='work='+str(work)), patch.object(registry,'origin',return_value=other):
            for route in ('local','vault'):
                registry.record('revenuecat',route,'fail',str(self.cwd),remote=target,reason='requested read failed')
            routes,_,_=registry.resolve('revenuecat',str(self.cwd),remote=target)
            request.brief=self.brief+'\nAll revenuecat API routes failed.\n'+json.dumps({'routes':routes},default=str)
            self.assertIsNotNone(fallback.brief_problem(request.brief,str(self.cwd)))
            self.assertIsNone(fallback.shell_problem('worker_launch.py --repo sample '+shlex.quote(request.brief),str(self.cwd)))
            for declared in (['ExampleWork/product'],['git@github.com:ExampleWork/product.git'],
                             ['https://github.com/ExampleWork/product.git'],
                             ['git@github.com:ExampleWork/product.git','https://github.com/examplework/product.git']):
                (work/'projects/sample.json').write_text(json.dumps({'match':declared}))
                self.assertIsNone(fallback.shell_problem('worker_launch.py --repo sample '+shlex.quote(request.brief),str(self.cwd)))
                for request.on in (None,'remote'):
                    with patch.object(worker_launch,'place_worker',return_value=(0,dict(name='remote',local=False),'fixture')), patch.object(
                            worker_launch,'targets',return_value=('remote','native')), patch.object(
                            worker_launch,'registered_checkout',return_value='/srv/product'), patch.object(
                            worker_launch,'checkout_origin',return_value=target), patch.object(
                            worker_launch,'sync_worker_catalog',return_value=True) as sync, patch.object(
                            worker_launch,'login_problem',return_value=''), patch.object(
                            worker_launch,'remember_launch'), patch.object(worker_launch,'remote_home',return_value='/home/fixture'):
                        run=unittest.mock.Mock(return_value=subprocess.CompletedProcess([],0,'',''))
                        rc,result=worker_launch.launch(request,run=run)
                    sync.assert_called_once()
                    self.assertEqual(rc,0,result)
                    self.assertEqual(sum(call.args[0][:2]==['hc','run'] for call in run.call_args_list),1)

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
                                      {'url': 'https://app.revenuecat.com'}), 'advised')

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
                worker_launch, 'checkout_origin', return_value='git@example.test:me/app.git'), patch.object(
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
            self.assertEqual(self.hook(tool, {'url': 'https://app.revenuecat.com/projects'}), 'advised')
            for url in ('http://localhost:3000', 'http://127.0.0.1:55221/app',
                        'https://preview.example.test', 'https://www.revenuecat.com/docs',
                        'https://app.revenuecat.com.evil.test', 'https://example.test/?next=https://app.revenuecat.com'):
                self.assertEqual(self.hook(tool, {'url': url}), 'allow', url)
        self.failures()
        self.assertEqual(self.hook('mcp__claude-in-chrome__navigate', {'url': 'https://app.revenuecat.com'}), 'allow')

    def test_hc_send_launch_and_agent_briefs(self):
        self.assertEqual(self.hook('Bash', {'command': 'hc send t9 ' + shlex.quote(self.brief)}), 'advised')
        self.assertEqual(self.hook('Bash', {'command': 'hc run --bg claude ' + shlex.quote(self.brief)}), 'advised')
        self.assertEqual(self.hook('Agent', {'prompt': self.brief}), 'advised')
        self.assertEqual(self.hook('Bash', {'command': 'python3 worker_launch.py --name x --cwd ' +
                                         shlex.quote(str(self.cwd)) + ' ' + shlex.quote(self.brief)}), 'advised')
        self.failures()
        full = self.brief + '\n' + self.output() + '\nAll revenuecat API routes failed.'
        self.assertEqual(self.hook('Bash', {'command': 'hc send t9 ' + shlex.quote(full)}), 'allow')

    def test_file_backed_relay_and_browser_launches(self):
        brief = self.base / 'brief.txt'
        brief.write_text(self.brief)
        self.assertEqual(self.hook('Bash', {'command': 'hc send t9 "$(cat ' + str(brief) + ')"'}), 'advised')
        for cmd in ('test-browser.sh launch https://app.revenuecat.com',
                    'open -a "Google Chrome for Testing" https://app.revenuecat.com',
                    'npx playwright open https://app.revenuecat.com',
                    'node -e "page.goto(\'https://app.revenuecat.com\')"'):
            self.assertEqual(self.hook('Bash', {'command': cmd}), 'advised', cmd)
        script = self.base / 'walk.py'
        script.write_text('from playwright.sync_api import sync_playwright\npage.goto("https://app.revenuecat.com")\n')
        self.assertEqual(self.hook('Bash', {'command': 'python3 ' + str(script)}), 'advised')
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

    def test_a_message_that_only_names_a_browser_and_a_provider_passes(self):
        for brief in ('Walk it on the local stack: RevenueCat test mode, desktop Chrome, after CI.',
                      'Clean: stack down, browser closed, 14 RevenueCat test subscriptions cancelled.',
                      'By browser: revenuecat in-app 413, Chrome Android 24.',
                      '1,479 browser tests pass, RevenueCat and gh work.'):
            self.assertIsNone(fallback.brief_problem(brief, str(self.cwd)), brief)
            self.assertEqual(self.hook('Bash', {'command': 'hc send t9 ' + shlex.quote(brief)}), 'allow', brief)
        for brief in ('Sign in to RevenueCat in the test browser.', 'Read the RevenueCat webhook list in Chrome.',
                      'The test browser is signed out of RevenueCat.', 'Set up RevenueCat with your browser agent.',
                      'Check the RevenueCat settings through Playwright.', 'Look at the RevenueCat dashboard.', 'The RevenueCat dashboard shows two products.',
                      'Inspect https://app.revenuecat.com/projects/x with the browser.'):
            self.assertIsNotNone(fallback.brief_problem(brief, str(self.cwd)), brief)
            self.assertEqual(self.hook('Bash', {'command': 'hc send t9 ' + shlex.quote(brief)}), 'advised', brief)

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
                                         'test-browser.sh launch https://app.revenuecat.com'}), 'advised')

    def test_remote_worker_uses_dispatch_checkout_not_remote_path(self):
        args = type('Args', (), {'brief': self.brief, 'cwd': '/home/worker/remote-project', 'name': 'fixture',
                               'on': 'remote', 'parent': None, 'wait': 0})()
        run = unittest.mock.Mock()
        with patch.object(worker_launch.Path, 'cwd', return_value=self.cwd):
            rc, _ = worker_launch.launch(args, run=run)
        self.assertEqual(rc, 2)
        self.assertTrue(run.called)
        cmd = 'python3 worker_launch.py --name x --on remote --cwd /home/worker/remote-project ' + shlex.quote(self.brief)
        self.assertEqual(self.hook('Bash', {'command': cmd}), 'allow')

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
                worker_launch, 'checkout_origin', return_value='git@example.test:me/app.git'), patch.object(
                worker_launch, 'place_worker', return_value=(0, {'local': False, 'name': 'remote'}, 'fixture')), \
                patch.object(worker_launch, 'targets', return_value=('remote-ssh', 'remote-herdr')), patch.object(
                worker_launch, 'remote_home', return_value='/home/worker'), patch.object(
                fallback, 'brief_problem', wraps=check_brief) as checked, patch.object(
                worker_launch, 'login_problem') as login:
            run = unittest.mock.Mock()
            rc, result = worker_launch.launch(args, run=run)
        self.assertEqual(rc, 2)
        self.assertIn('Connector-first', result['error'])
        self.assertEqual([c.args[1] for c in checked.call_args_list], [str(source), str(source)])
        login.assert_not_called()
        run.assert_not_called()
        self.assertIsNone(args.on)
        self.assertEqual(args.cwd, str(source))

    def test_automatic_local_placement_keeps_source_connector_context(self):
        args = type('Args', (), {'brief': 'Review the patch.', 'cwd': str(self.cwd), 'name': 'fixture',
                               'on': None, 'parent': None, 'wait': 0})()
        run = unittest.mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        with patch.object(worker_launch, 'checkout_origin', return_value='git@example.test:me/app.git'), patch.object(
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



class LadderOutcomeTests(unittest.TestCase):
    save = ConnectorFirstTests.save

    def setUp(self):
        ConnectorFirstTests.setUp(self)
        (self.root / 'slack.json').write_text(json.dumps({
            'provider': 'slack', 'scope': 'shared-account', 'capabilities': ['slack.read', 'slack.send'],
            'routes': [{'id': 'codex-app', 'name': 'slack-codex', 'kind': 'codex-app', 'gated': True},
                       {'id': 'claude-ai', 'name': 'slack', 'kind': 'claude-connector'}]}))

    def payload(self, **changes):
        return {'cwd': str(self.cwd), 'session_id': 'fixture-ladder',
                'hook_event_name': 'PostToolUse', 'tool_name': 'mcp__slack__send_message',
                'tool_input': {}, 'tool_use_id': 'failure-1',
                'tool_response': {'isError': True, 'content': [{'type': 'text', 'text': 'Error: 404 not connected'}]},
                **changes}

    def lifecycle(self, payload):
        proc = subprocess.run([sys.executable, str(LIFECYCLE_HOOK)],
                              input=json.dumps(payload), capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def test_404_prints_codex_app_and_records_only_error_class(self):
        out = self.lifecycle(self.payload())
        advice = out['hookSpecificOutput']['additionalContext']
        self.assertIn('slack/codex-app [codex-app]', advice)
        health = json.loads((self.root / 'health.json').read_text())
        self.assertIn('lastFailure', health['slack/claude-ai'])
        self.assertNotIn('404 not connected', json.dumps(health))
        self.assertIn('confirmed policy denials', advice)
        self.assertIn('verify delivery', advice)

    def test_stop_refuses_blocked_until_exact_capability_routes_exhausted(self):
        self.lifecycle(self.payload())
        stopped = self.lifecycle(self.payload(hook_event_name='Stop', last_assistant_message='Slack send is blocked.'))
        self.assertEqual(stopped['decision'], 'block')
        self.assertIn('slack/codex-app', stopped['reason'])
        self.lifecycle(self.payload(tool_use_id='failure-2', tool_name='mcp__codex_apps__slack_send_message'))
        self.assertEqual(self.lifecycle(self.payload(hook_event_name='Stop', last_assistant_message='Slack send is blocked.')), {})

    def test_a_block_of_another_sentence_says_nothing_of_the_service(self):
        """22 Dec 2026: two replies were held for a "can't" about a layout and for a refusal that no route could change."""
        self.lifecycle(self.payload())
        said = lambda text: self.lifecycle(self.payload(hook_event_name='Stop', last_assistant_message=text))
        for text in ("I won't post it through another Slack login. The safety check blocked the message itself.",
                     "Each screen picks its lines, so the layout can't break. Slack shows four of them."):
            self.assertEqual(said(text), {}, text)
        for text in ("Slack is down. I can't send it.", "Nothing went out: Slack is unavailable."):
            self.assertEqual(said(text).get('decision'), 'block', text)

    def test_stop_does_not_enforce_home_catalog_as_a_local_route(self):
        (self.root / 'github.json').write_text(json.dumps({
            'provider': 'github', 'scope': 'shared-account', 'capabilities': ['github.read'],
            'routes': [{'id': 'home-cli', 'name': 'gh', 'kind': 'cli'}]}))
        doc = registry.catalog_document('personal', str(self.cwd))
        doc['sourceHost'] = 'home-fixture'
        registry.write_json(registry.catalog_path('personal'), doc)
        (self.root / 'github.json').unlink()
        # Resolver output remains metadata-only: record keeps the outcome of the listed route, never of an unlisted one.
        routes, _, _ = registry.resolve('github.read', str(self.cwd))
        self.assertEqual(routes[0]['state'], 'catalog-only')
        with self.assertRaisesRegex(registry.RegistryError, 'no personal provider named github'):
            registry.record('github', 'never-listed', 'fail', str(self.cwd))
        registry.record('github', 'home-cli', 'fail', str(self.cwd), reason='home reader refused')
        routes, _, _ = registry.resolve('github.read', str(self.cwd))
        self.assertEqual((routes[0]['state'], routes[0]['lastFailure']['reason']), ('catalog-only', 'home reader refused'))
        stopped = self.lifecycle(self.payload(hook_event_name='Stop',
                                             last_assistant_message='GitHub read is blocked on this worker.'))
        self.assertEqual(stopped, {})
        # Restoring a native route restores enforcement, irrespective of the imported snapshot.
        (self.root / 'github.json').write_text(json.dumps({
            'provider': 'github', 'scope': 'shared-account', 'capabilities': ['github.read'],
            'routes': [{'id': 'local-cli', 'name': 'gh-local', 'kind': 'cli'}]}))
        stopped = self.lifecycle(self.payload(hook_event_name='Stop',
                                             last_assistant_message='GitHub read is blocked on this worker.'))
        self.assertEqual(stopped.get('decision'), 'block')
        self.assertIn('github/local-cli', stopped['reason'])
        self.assertNotIn('then use github/home-cli', stopped['reason'])

    def test_read_success_never_clears_send_and_other_boundary_is_not_a_route(self):
        self.lifecycle(self.payload(tool_use_id='ok-read', tool_name='mcp__codex_apps__slack_read_thread', tool_response={'ok': True}))
        self.lifecycle(self.payload())
        stopped = self.lifecycle(self.payload(hook_event_name='Stop', last_assistant_message='Slack send is blocked.'))
        self.assertEqual(stopped.get('decision'), 'block')
        self.assertNotIn('work', stopped['reason'])

    def test_denied_quiet_and_auth_events_keep_existing_gates(self):
        for event, error in [('PostToolUseFailure', 'HTTP 401 unauthorized'),
                             ('PermissionDenied', 'auto mode classifier denied')]:
            out = self.lifecycle(self.payload(hook_event_name=event, error=error, tool_use_id=event + error))
            self.assertIn('REQUIRED NEXT STEP', out['hookSpecificOutput']['additionalContext'])
            self.assertNotIn('retry', out['hookSpecificOutput'])
            self.assertNotIn('permissionDecision', out['hookSpecificOutput'])

    def test_no_duplicate_record_for_same_tool_result_and_success_unblocks(self):
        self.lifecycle(self.payload())
        path = self.root / 'health.json'
        before = path.read_text()
        self.lifecycle(self.payload())
        self.assertEqual(before, path.read_text())
        self.lifecycle(self.payload(tool_use_id='send-success', tool_name='mcp__codex_apps__slack_send_message', tool_response={'ok': True}))
        self.assertEqual(self.lifecycle(self.payload(hook_event_name='Stop', last_assistant_message='Slack send is blocked.')), {})

    def test_unrelated_tools_and_nonblocked_handoffs_are_quiet(self):
        self.assertEqual(self.lifecycle(self.payload(tool_name='mcp__unknown__get', tool_response={'isError': True})), {})
        self.lifecycle(self.payload())
        for text in ('Slack send is not blocked.', 'Slack fallback is running; nothing needed from you.', 'Build failed.'):
            self.assertEqual(self.lifecycle(self.payload(hook_event_name='Stop', last_assistant_message=text)), {})

    def test_pretool_refusal_is_recovered_from_actual_transcript_result(self):
        path = self.base / 'refusal.jsonl'
        use = {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'pre-denied',
               'name': 'mcp__slack__send_message', 'input': {'text': 'private-message-not-for-cache'}}]}}
        result = {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'pre-denied',
                  'is_error': True, 'content': 'PreToolUse denied: route quiet window'}]}}
        path.write_text(json.dumps(use) + '\n' + json.dumps(result) + '\n')
        out = self.lifecycle(self.payload(hook_event_name='Stop', transcript_path=str(path),
                                         last_assistant_message='Slack send blocked.'))
        self.assertEqual(out['decision'], 'block')
        self.assertIn('--wait', out['reason'])
        state = fallback.ladder_state(self.payload())
        self.assertEqual(state['attempts'], {})
        self.assertEqual(state['events']['pre-denied']['outcome'], 'wait')
        self.assertNotIn('private-message-not-for-cache', json.dumps(fallback.session_receipts(str(path))))

    def test_long_transcript_catches_up_across_stops_instead_of_restarting(self):
        path = self.base / 'long.jsonl'
        use = {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'late-denied',
               'name': 'mcp__slack__send_message', 'input': {}}]}}
        result = {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'late-denied',
                  'is_error': True, 'content': 'PreToolUse denied: route quiet window'}]}}
        filler = json.dumps({'type': 'user', 'message': {'content': 'x' * 1000}}) + '\n'
        path.write_text(filler * 13000 + json.dumps(use) + '\n' + json.dumps(result) + '\n')  # 13 MB, four chunks
        stop = self.payload(hook_event_name='Stop', transcript_path=str(path), last_assistant_message='Slack send blocked.')
        with patch.object(fallback, 'RECEIPT_BUDGET_S', 0):
            self.assertIsNone(fallback.session_receipts(str(path)))
            self.assertEqual(fallback.auth_problems(str(path)), [])
            # Which Slack action this was is still unknown, so nothing is stored under the bare provider name.
            fallback.observe_outcome(self.payload(hook_event_name='PostToolUseFailure', transcript_path=str(path),
                                                  tool_name='mcp__slack__unknown_action', tool_use_id='u1', error='refused'))
            self.assertNotIn('slack', fallback.ladder_state(self.payload())['attempts'])
            answers = [fallback.blocked_problems(stop) for _ in range(3)]
        self.assertTrue(answers[-1], 'the check runs once the index has caught up')

    def test_a_stop_reads_the_registry_once_however_many_results_it_replays(self):
        # Recorded 2026-12-21/22: 83 Stops of one session killed at the 10 s limit. A result that is no connector call
        # is never saved, so every Stop replayed all of them, each with its own git call and registry read.
        path = self.base / 'many.jsonl'
        rows = []
        for n in range(30):
            rows += [{'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'no-route-%d' % n,
                      'name': 'mcp__unlisted__thing', 'input': {}}]}},
                     {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'no-route-%d' % n,
                      'is_error': True, 'content': 'denied'}]}}]
        path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        self.assertEqual(len(fallback.session_receipts(str(path))['toolEvents']), 30)
        with patch.object(registry, 'origin', wraps=registry.origin) as origin:
            fallback.blocked_problems(self.payload(hook_event_name='Stop', transcript_path=str(path),
                                                   last_assistant_message='All done.'))
        self.assertLess(origin.call_count, 5)

    def test_the_readiness_check_starts_the_same_few_processes_for_any_number_of_connectors(self):
        # Recorded 2026-12-22: hooks/session-connectors.sh killed at 10 s in 27 session starts on a busy machine.
        home = self.base / 'home'
        shim = self.base / 'shim'
        home.mkdir()
        shim.mkdir()
        real = shutil.which('jq')
        if not real:
            self.skipTest('jq is not installed')
        (shim / 'jq').write_text('#!/bin/sh\necho x >> "%s/calls"\nexec "%s" "$@"\n' % (self.base, real))
        (shim / 'jq').chmod(0o755)
        (home / 'key').write_text('')
        (home / '.claude.json').write_text(json.dumps({'mcpServers': {'mcp-here': {}}}))

        def check(routes):
            (self.root / 'chat.json').write_text(json.dumps({'provider': 'chat', 'scope': 'shared-account',
                                                             'capabilities': ['chat.read'], 'routes': routes}))
            (self.base / 'calls').write_text('')
            env = dict(os.environ, HOME=str(home), PATH=str(shim) + ':' + os.environ['PATH'])
            out = subprocess.run(['bash', str(Path(__file__).with_name('connectors-provision.sh')), '--check', str(self.cwd)],
                                 capture_output=True, text=True, env=env).stdout
            return ({line.split('\t')[0]: line.split('\t')[1:] for line in out.splitlines()},
                    len((self.base / 'calls').read_text().splitlines()))

        few, calls_few = check([{'id': 'a', 'name': 'mcp-here', 'kind': 'mcp-stdio'}])
        many, calls_many = check([
            {'id': 'a', 'name': 'mcp-here', 'kind': 'mcp-stdio'}, {'id': 'b', 'name': 'mcp-gone', 'kind': 'mcp-stdio'},
            {'id': 'c', 'name': 'later', 'kind': 'mcp-http', 'enabledOnDemand': True, 'env': 'prod'},
            {'id': 'd', 'name': 'keyed', 'kind': 'api', 'secret': {'path': '~/key'}},
            {'id': 'e', 'name': 'unkeyed', 'kind': 'api', 'secret': {'path': '~/nope'}},
            {'id': 'f', 'name': 'tool', 'kind': 'cli', 'secret': {'path': '~/nope'}}])
        self.assertEqual(few['mcp-here'][:3], ['mcp-stdio', '', 'registered'])
        expected = {
            'mcp-here': 'registered', 'mcp-gone': 'missing', 'later': 'on-demand', 'keyed': 'key-present',
            'unkeyed': 'key-missing', 'tool': 'cli,key-missing'}
        self.assertEqual({name: many[name][2] for name in expected}, expected)
        self.assertEqual(many['later'][1], 'prod')
        self.assertEqual(calls_many, calls_few)

    def test_old_outcomes_are_not_replayed_as_fresh_route_failures(self):
        path = self.base / 'old.jsonl'
        rows = [{'type': 'assistant', 'timestamp': '2026-01-01T00:00:00Z', 'message': {'content': [{'type': 'tool_use',
                 'id': 'old-denied', 'name': 'mcp__slack__send_message', 'input': {}}]}},
                {'type': 'user', 'timestamp': '2026-01-01T00:00:01Z', 'message': {'content': [{'type': 'tool_result',
                 'tool_use_id': 'old-denied', 'is_error': True, 'content': 'PreToolUse denied: route quiet window'}]}}]
        path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        fallback.blocked_problems(self.payload(hook_event_name='Stop', transcript_path=str(path),
                                               last_assistant_message='Slack send blocked.'))
        self.assertEqual(fallback.ladder_state(self.payload())['events'], {})

    def test_registry_run_401_records_outcome_and_advises_next_cli_route(self):
        (self.root / 'cloud.json').write_text(json.dumps({'provider': 'cloud', 'scope': 'shared-account',
            'capabilities': ['cloud.read'], 'routes': [
                {'id': 'local', 'name': 'cloud-cli', 'kind': 'cli', 'cli': {'name': 'cloud-cli'}},
                {'id': 'app', 'name': 'cloud-app', 'kind': 'codex-app'}]}))
        out = self.lifecycle(self.payload(tool_name='Bash', tool_use_id='cli-fail',
            tool_input={'command': 'python3 connector_registry.py run cloud local -- cloud-cli read'},
            tool_response={'exit_code': 1, 'output': 'HTTP 401 unauthorized'}))
        self.assertIn('cloud/app', out['hookSpecificOutput']['additionalContext'])
        self.assertIn('cloud/local', json.loads((self.root / 'health.json').read_text()))

    def test_success_content_is_not_an_auth_failure_and_cancel_is_not_a_route_failure(self):
        self.assertEqual(fallback.failure_code({'isError': False, 'content': [
            {'type': 'text', 'text': 'Error: 401 example from documentation'}]}), '')
        self.assertEqual(self.lifecycle(self.payload(hook_event_name='PostToolUseFailure', is_interrupt=True)), {})
        self.assertFalse((self.root / 'health.json').exists())

    def test_receipt_cache_drops_run_arguments_and_keeps_only_routing_ids(self):
        state = fallback._receipt_init()
        entry = {'message': {'content': [{'type': 'tool_use', 'id': 'secret-free', 'name': 'Bash',
                 'input': {'command': 'python3 connector_registry.py run slack claude-ai -- query PRIVATE-QUERY'}}]}}
        fallback._receipt_step(state, entry, None)
        self.assertNotIn('PRIVATE-QUERY', json.dumps(state))


    def test_prior_send_success_does_not_clear_a_new_action_failure(self):
        self.lifecycle(self.payload(tool_use_id='earlier-send', tool_name='mcp__codex_apps__slack_send_message', tool_response={'ok': True}))
        advice = self.lifecycle(self.payload())
        self.assertIn('slack/codex-app', advice['hookSpecificOutput']['additionalContext'])
        stopped = self.lifecycle(self.payload(hook_event_name='Stop', last_assistant_message='Slack send is blocked.'))
        self.assertEqual(stopped.get('decision'), 'block')

    def test_ambiguous_alias_records_event_without_inventing_route_success(self):
        file = self.root / 'slack.json'
        doc = json.loads(file.read_text())
        doc['routes'].append({'id': 'other-login', 'name': 'slack', 'kind': 'claude-connector'})
        file.write_text(json.dumps(doc))
        out = self.lifecycle(self.payload())
        self.assertIn('ambiguous', out['hookSpecificOutput']['additionalContext'])
        self.assertIn('slack/codex-app', out['hookSpecificOutput']['additionalContext'])
        state = fallback.ladder_state(self.payload())
        self.assertEqual(state['events']['failure-1']['outcome'], 'fail')
        self.assertEqual(state['events']['failure-1']['route'], '')
        self.assertEqual(state['attempts'], {})

    def test_quiet_refusal_is_a_wait_without_failure_or_route_fallback(self):
        file=self.root/'cloud.json'
        file.write_text(json.dumps({'provider':'cloud','scope':'shared-account','capabilities':['cloud.read'],
            'routes':[{'id':'local','name':'cloud-cli','kind':'cli'}, {'id':'app','name':'cloud-app','kind':'codex-app'}]}))
        payload=self.payload(tool_name='Bash',tool_use_id='quiet-wait',
            tool_input={'command':'python3 connector_registry.py run cloud local -- cloud-cli read'},
            tool_response={'exit_code':75,'output':'connector registry: route is in its quiet window; nothing ran'})
        out=self.lifecycle(payload)['hookSpecificOutput']['additionalContext']
        self.assertIn('--wait',out);self.assertIn('wait',out.lower());self.assertNotIn('cloud/app',out)
        self.assertFalse((self.root/'health.json').exists())
        state=fallback.ladder_state(payload)
        self.assertEqual(state['attempts'],{});self.assertEqual(state['events']['quiet-wait']['outcome'],'wait')
        stopped=self.lifecycle(dict(payload,hook_event_name='Stop',last_assistant_message='Cloud read is blocked.'))
        self.assertIn('--wait',stopped['reason']);self.assertNotIn('cloud/app',stopped['reason'])
        # A later genuine failure clears the wait and follows the ordinary ladder.
        actual=self.lifecycle(dict(payload,tool_use_id='real-failure',tool_response={'exit_code':1,'output':'HTTP 401 unauthorized'}))
        self.assertIn('cloud/app',actual['hookSpecificOutput']['additionalContext'])
        self.assertEqual(fallback.ladder_state(payload)['attempts']['cloud.read']['cloud/local'],'fail')

    def test_quiet_wait_retires_after_success_and_unknown_exit_75_still_fails(self):
        quiet=self.payload(tool_use_id='quiet-one',tool_response={'exit_code':75,'output':'route quiet window; nothing ran'})
        self.lifecycle(quiet)
        self.assertFalse((self.root/'health.json').exists())
        self.lifecycle(dict(quiet,tool_use_id='later-success',tool_response={'ok':True}))
        self.assertEqual(self.lifecycle(dict(quiet,hook_event_name='Stop',last_assistant_message='Slack send is blocked.')),{})
        failure=self.lifecycle(dict(quiet,tool_use_id='unknown-75',tool_response={'exit_code':75,'output':'program failed'}))
        self.assertIn('slack/codex-app',failure['hookSpecificOutput']['additionalContext'])

    def test_quiet_window_refusal_waits_instead_of_using_a_different_window(self):
        window = {'minutes': [10, 20], 'reason': 'shared capacity'}
        file = self.root / 'cloud.json'
        file.write_text(json.dumps({'provider': 'cloud', 'scope': 'shared-account', 'capabilities': ['cloud.read'],
          'routes': [{'id': 'busy', 'name': 'cloud-busy', 'kind': 'cli', 'quietWindow': window},
                     {'id': 'also-busy', 'name': 'cloud-other', 'kind': 'api', 'quietWindow': window},
                     {'id': 'free', 'name': 'cloud-app', 'kind': 'codex-app'}]}))
        with patch.dict(os.environ, {'AGENT_QUIET_NOW': '2026-12-15T10:15:00Z'}):
            out = self.lifecycle(self.payload(tool_name='Bash', tool_use_id='quiet-fail',
                tool_input={'command': 'python3 connector_registry.py run cloud busy -- cloud-read'},
                tool_response={'exit_code': 75, 'output': 'route is inside its quiet window'}))
        self.assertIn('--wait', out['hookSpecificOutput']['additionalContext'])
        self.assertNotIn('cloud/free', out['hookSpecificOutput']['additionalContext'])
        self.assertFalse((self.root / 'health.json').exists())
        self.assertNotIn('then use cloud/also-busy', out['hookSpecificOutput']['additionalContext'])


    def test_work_catalog_sync_uses_metadata_stdin_not_secret_or_personal_overlay(self):
        captured = []
        document = {'version': 1, 'boundary': 'work', 'sourceHost': 'home', 'routes': {}, 'capabilities': {}}
        def run(command, **kw):
            captured.append((command, kw))
            return subprocess.CompletedProcess(command, 0, '', '')
        with patch.object(registry, 'export_catalogs', return_value=[document]):
            self.assertTrue(worker_launch.sync_worker_catalog('fixture-host', 'work', run))
            self.assertEqual(json.loads(captured[0][1]['input']), [document])
            self.assertIn('catalog-import', captured[0][0][-1])
            captured.clear()
            self.assertTrue(worker_launch.sync_worker_catalog('fixture-host', 'personal', run))
            self.assertEqual(captured, [])


    def test_catalog_injection_in_actual_worker_brief(self):
        request = argparse.Namespace(brief='Read Slack with the existing approval.', on='worker')
        text = worker_launch.connector_brief(request, 'personal', 'personal')
        self.assertIn('CONNECTOR CATALOG', text)
        self.assertIn('slack.send: slack/codex-app -> slack/claude-ai', text)
        self.assertIn('home-broker', text)
        self.assertNotIn('secret', json.dumps(registry.connector_catalog(self.cwd).get('routes')))


if __name__ == '__main__':
    unittest.main()
