#!/usr/bin/env python3
"""Offline contracts for bin/connector_registry.py: loader, resolver order, health and migration.

Every root, identity overlay and repo here is temporary; nothing reads the real registry.
"""
import contextlib
import subprocess
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

SOURCE = Path(__file__).with_name('connector_registry.py')
SPEC = importlib.util.spec_from_file_location('connector_registry_under_test', SOURCE)
reg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reg)

WORK_REMOTE = 'git@github.com:WorkOrg/alpha.git'
NOW = datetime.datetime(2026, 11, 6, 12, 0, tzinfo=datetime.timezone.utc)


def stamp(hours_ago):
    return (NOW - datetime.timedelta(hours=hours_ago)).isoformat().replace('+00:00', 'Z')


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='connector-registry-test-')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.cwd = self.base / 'alpha'
        self.cwd.mkdir()
        self.roots = {'work': self.base / 'work', 'personal': self.base / 'personal'}
        self.identity = {'workOrgMatch': 'WorkOrg/', 'workEmail': 'a@work.test',
                         'connectorRoots': {k: str(v) for k, v in self.roots.items()}}
        patch.dict(os.environ, {}, clear=False).start()
        os.environ.pop('AGENT_CONNECTOR_ROOTS', None)
        os.environ['AGENT_IDENTITY_FILE'] = str(self.base / 'no-identity.json')  # never the live registry
        self.addCleanup(patch.stopall)
        self.root('work', match=['WorkOrg/'], projects={'alpha': ['WorkOrg/alpha'], 'beta': ['WorkOrg/beta']})
        self.root('personal', match=['PersonalOrg/'], projects={})

    def root(self, boundary, match, projects):
        path = self.roots[boundary]
        (path / 'projects').mkdir(parents=True, exist_ok=True)
        (path / 'index.json').write_text(json.dumps({'boundary': boundary, 'match': match}))
        for name, values in projects.items():
            (path / 'projects' / (name + '.json')).write_text(json.dumps({'match': values}))

    def provider(self, boundary, provider, routes, scope='shared-account', capabilities=None):
        record = {'provider': provider, 'scope': scope, 'routes': routes,
                  'capabilities': capabilities or [provider + '.send']}
        (self.roots[boundary] / (provider + '.json')).write_text(json.dumps(record))

    def health(self, boundary, value):
        (self.roots[boundary] / 'health.json').write_text(json.dumps(value))

    def resolve(self, capability, account='', remote=WORK_REMOTE):
        routes, boundary, project = reg.resolve(capability, self.cwd, remote=remote, identity=self.identity,
                                                claude_account=account, at=NOW)
        return [item['route'] for item in routes], routes, boundary, project

    # ---------------------------------------------------------------- resolver order

    def test_proven_route_ranks_above_untested_and_open_circuit_ranks_last(self):
        self.provider('work', 'chat', [{'id': 'first', 'name': 'chat'},
                                       {'id': 'second', 'name': 'chat-b'},
                                       {'id': 'third', 'name': 'chat-c'}])
        self.health('work', {'chat/first': {'lastFailure': {'at': stamp(1), 'reason': 'not loaded'}},
                             'chat/third': {'lastSuccess': {'at': stamp(30)}}})
        order, routes, _, _ = self.resolve('chat.send')
        self.assertEqual(order, ['third', 'second', 'first'])
        self.assertEqual([item['state'] for item in routes], ['ok', 'untested', 'open'])

    def test_failed_route_reopens_after_the_cooldown(self):
        self.provider('work', 'chat', [{'id': 'first', 'name': 'chat'}, {'id': 'second', 'name': 'chat-b'}])
        self.health('work', {'chat/first': {'lastFailure': {'at': stamp(reg.COOLDOWN_HOURS + 1)}}})
        order, routes, _, _ = self.resolve('chat')
        self.assertEqual(order, ['first', 'second'])
        self.assertEqual(routes[0]['state'], 'half-open')

    def test_success_after_a_failure_closes_the_circuit(self):
        self.provider('work', 'chat', [{'id': 'first', 'name': 'chat'}, {'id': 'second', 'name': 'chat-b'}])
        self.health('work', {'chat/first': {'lastFailure': {'at': stamp(5)}, 'lastSuccess': {'at': stamp(1)}}})
        self.assertEqual(self.resolve('chat.send')[0], ['first', 'second'])

    def test_declared_preference_orders_proven_routes(self):
        self.provider('work', 'chat', [{'id': 'native', 'name': 'chat'}, {'id': 'fallback', 'name': 'chat-b'}])
        self.health('work', {'chat/native': {'lastSuccess': {'at': stamp(48)}},
                             'chat/fallback': {'lastSuccess': {'at': stamp(1)}}})
        self.assertEqual(self.resolve('chat.send')[0], ['native', 'fallback'])

    def test_account_bound_route_is_blocked_on_another_login_and_the_fallback_runs(self):
        # The fix for a Slack send that asked Simon to reconnect while a proven app route existed.
        self.provider('work', 'chat', [
            {'id': 'claude-ai', 'name': 'chat', 'kind': 'claude-connector', 'requires': {'claudeAccount': 'workEmail'}},
            {'id': 'claude-ai-second', 'name': 'chat', 'kind': 'claude-connector',
             'requires': {'claudeAccount': 'b@work.test'}},
            {'id': 'codex-app', 'name': 'chat-codex', 'kind': 'codex-app'}])
        self.health('work', {'chat/claude-ai': {'lastSuccess': {'at': stamp(400)}},
                             'chat/claude-ai-second': {'lastFailure': {'at': stamp(2), 'reason': 'not loaded'}},
                             'chat/codex-app': {'lastSuccess': {'at': stamp(20)}}})
        order, routes, _, _ = self.resolve('chat.send', account='b@work.test')
        self.assertEqual(order, ['codex-app', 'claude-ai-second', 'claude-ai'])
        self.assertIn('a@work.test', routes[-1]['blocker'])
        self.assertEqual(self.resolve('chat.send', account='a@work.test')[0][0], 'claude-ai')

    # ---- a dead claude.ai connector heals by a fresh start (30 Dec 2026)

    def chat_ladder(self, routes, account='b@work.test', identity=None, capability='slack.read'):
        self.provider('work', 'slack', routes, capabilities=['slack.send', 'slack.read'])
        out, _, _ = reg.resolve(capability, self.cwd, remote=WORK_REMOTE, identity=identity or self.identity,
                                claude_account=account, at=NOW, fresh=True)
        return out

    def test_a_claude_connector_has_a_fresh_start_right_after_it(self):
        routes = self.chat_ladder([{'id': 'claude-ai', 'name': 'chat', 'kind': 'claude-connector'},
                                   {'id': 'codex-app', 'name': 'chat-app', 'kind': 'codex-app'}], account='a@work.test')
        self.assertEqual([r['route'] for r in routes], ['claude-ai', 'claude-ai-fresh', 'codex-app'])
        recipe = ' '.join(routes[1]['recipe'])
        self.assertIn('connector_fresh.py', recipe)
        self.assertNotIn('send_message', recipe)
        send = self.chat_ladder([{'id': 'claude-ai', 'name': 'chat', 'kind': 'claude-connector'}],
                                account='a@work.test', capability='slack.send')
        self.assertEqual([r['route'] for r in send], ['claude-ai'], 'a fresh start only reads')
        self.assertNotIn('claude -p', str([r['recipe'] for r in send]))

    def test_a_dead_connector_keeps_its_fresh_start_next_in_line(self):
        self.provider('work', 'slack', [{'id': 'claude-ai', 'name': 'chat', 'kind': 'claude-connector'},
                                        {'id': 'codex-app', 'name': 'chat-app', 'kind': 'codex-app'}],
                      capabilities=['slack.read'])
        reg.record('slack', 'claude-ai', 'fail', self.cwd, reason='404', remote=WORK_REMOTE, identity=self.identity, at=NOW)
        out, _, _ = reg.resolve('slack.read', self.cwd, remote=WORK_REMOTE, identity=self.identity,
                                claude_account='a@work.test', at=NOW, fresh=True)
        self.assertEqual([r['route'] for r in out], ['claude-ai-fresh', 'codex-app', 'claude-ai'])

    def test_any_work_login_counts_unless_that_login_has_its_own_route(self):
        identity = dict(self.identity, workClaudeLogins=['b@work.test', 'c@work.test'])
        routes = [{'id': 'claude-ai', 'name': 'chat', 'kind': 'claude-connector', 'requires': {'claudeAccount': 'workEmail'}},
                  {'id': 'claude-b', 'name': 'chat', 'kind': 'claude-connector', 'requires': {'claudeAccount': 'b@work.test'}}]
        third = self.chat_ladder(routes, account='c@work.test', identity=identity)
        self.assertEqual([(r['route'], r['blocker']) for r in third], [('claude-ai', ''), ('claude-ai-fresh', ''), ('claude-b', '')])
        own = {r['route']: r['blocker'] for r in self.chat_ladder(routes, account='b@work.test', identity=identity)}
        self.assertEqual(own['claude-b'], '')
        self.assertIn('a@work.test', own['claude-ai'])
        outside = self.chat_ladder(routes, account='me@personal.test', identity=identity)
        self.assertTrue(all(r['blocker'] for r in outside))

    def test_record_takes_every_name_resolve_prints(self):
        self.provider('work', 'slack', [{'id': 'claude-ai', 'name': 'chat', 'kind': 'claude-connector'},
                                        {'id': 'codex-app', 'name': 'chat-app', 'kind': 'codex-app'}])
        kwargs = dict(remote=WORK_REMOTE, identity=self.identity, at=NOW)
        for name in ('slack/codex-app', 'chat-app', 'claude-ai-fresh', 'slack/claude-ai-fresh'):
            reg.record('slack', name, 'fail', self.cwd, **kwargs)
        health = json.loads((self.roots['work'] / 'health.json').read_text())
        self.assertEqual(sorted(health), ['slack/claude-ai-fresh', 'slack/codex-app'])
        self.assertEqual(reg.route_words(['record', 'slack/codex-app', 'fail']), ['record', 'slack', 'codex-app', 'fail'])
        self.assertEqual(reg.route_words(['record', 'slack', 'slack/codex-app', 'ok']), ['record', 'slack', 'codex-app', 'ok'])
        for words in (['record', '--cwd=/a/b', 'slack', 'codex-app', 'ok'], ['record', 'slack', '--cwd=/a/b', 'codex-app', 'ok']):
            self.assertEqual(reg.route_words(words), words, 'an option is no route name')
        with self.assertRaises(reg.RegistryError):
            reg.record('slack', 'codex-app-fresh', 'ok', self.cwd, **kwargs)

    def test_a_read_takes_the_codex_app_read_recipe_and_the_ladder_line_prints(self):
        # The fix for a Slack read whose codex-app route ran its approve-all write recipe, was denied by the
        # auto-mode classifier, and was then dropped for a question to Simon while routes remained.
        approve = "codex exec -c 'apps.app_x.default_tools_approval_mode=\"approve\"' \"$(cat p)\""
        self.provider('work', 'chat', [
            {'id': 'codex-app', 'name': 'chat-codex', 'kind': 'codex-app', 'recipe': ['Write the prompt.', approve],
             'readRecipe': ['Write the prompt.', 'codex exec -s read-only "$(cat p)"']},
            {'id': 'claude-ai', 'name': 'chat', 'kind': 'claude-connector'}],
            capabilities=['chat.send', 'chat.read'])
        self.health('work', {'chat/codex-app': {'lastSuccess': {'at': stamp(5)}}})
        _, routes, _, _ = self.resolve('chat.read')
        self.assertEqual(routes[0]['recipe'][1], 'codex exec -s read-only "$(cat p)"')
        self.assertEqual(self.resolve('chat.send')[1][0]['recipe'][1], approve)
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}), \
                patch.object(reg, 'origin', return_value=WORK_REMOTE), \
                patch.object(reg, 'current_claude_account', return_value=''), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(reg.main(['resolve', 'chat.read', '--cwd', str(self.cwd)]), 0)
        text = out.getvalue()
        self.assertIn('LADDER: a failure, refusal or denial (permission, auto-mode classifier)', text)
        self.assertIn('read recipe: codex exec -s read-only', text)
        self.assertNotIn('approval_mode', text)

    def test_a_read_route_with_only_an_approve_all_recipe_is_invalid(self):
        approve = "codex exec -c 'apps.app_x.default_tools_approval_mode=\"approve\"' p"
        record = {'provider': 'chat', 'scope': 'shared-account', 'capabilities': ['chat.send', 'chat.read'],
                  'routes': [{'id': 'codex-app', 'name': 'chat-codex', 'kind': 'codex-app', 'recipe': [approve]}]}
        with self.assertRaises(reg.RegistryError) as caught:
            reg.validate_provider(record, 'work', 'chat.json')
        self.assertIn('readRecipe', str(caught.exception))
        record['routes'][0]['readRecipe'] = [approve]
        with self.assertRaises(reg.RegistryError):
            reg.validate_provider(record, 'work', 'chat.json')
        record['routes'][0]['readRecipe'] = ['codex exec -s read-only p']
        reg.validate_provider(record, 'work', 'chat.json')
        record['capabilities'] = ['chat.send']
        del record['routes'][0]['readRecipe']
        reg.validate_provider(record, 'work', 'chat.json')

    def test_on_demand_route_is_listed_with_its_gate_after_the_rest(self):
        self.provider('work', 'db', [{'id': 'write', 'name': 'db-write', 'enabledOnDemand': True},
                                     {'id': 'read', 'name': 'db-read'}], capabilities=['db.read'])
        order, routes, _, _ = self.resolve('db.read')
        self.assertEqual(order, ['read', 'write'])
        self.assertIn('per-write yes', routes[1]['blocker'])

    def test_resolve_prints_each_routes_key_location_and_never_a_value(self):
        # The fix for a resolve that listed a Linear api route but not the file and variable holding its key.
        key_file = self.base / 'keys.env'
        key_file.write_text('TRACKER_KEY_ALPHA=value-that-must-not-print\n')
        self.provider('work', 'tracker', [
            {'id': 'api', 'name': 'tracker', 'kind': 'api',
             'secret': {'path': str(key_file), 'var': 'TRACKER_KEY_ALPHA'}},
            {'id': 'pair', 'name': 'tracker-b', 'kind': 'api',
             'secret': {'path': '~/keys/pair.env', 'var': ['PAIR_SID', 'PAIR_SECRET']}},
            {'id': 'oauth', 'name': 'tracker-mcp', 'kind': 'mcp-http'}])
        _, routes, _, _ = self.resolve('tracker')
        self.assertEqual([item['secret'] for item in routes],
                         [{'store': 'local', 'path': str(key_file), 'var': ['TRACKER_KEY_ALPHA']},
                          {'store': 'local', 'path': '~/keys/pair.env', 'var': ['PAIR_SID', 'PAIR_SECRET']},
                          None])
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        outputs = {}
        with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}), \
                patch.object(reg, 'origin', return_value=WORK_REMOTE), \
                patch.object(reg, 'current_claude_account', return_value=''):
            for flag in ([], ['--json']):
                with patch('sys.stdout', new_callable=io.StringIO) as out:
                    self.assertEqual(reg.main(['resolve', 'tracker', '--cwd', str(self.cwd)] + flag), 0)
                outputs[tuple(flag)] = out.getvalue()
        self.assertIn('key in ' + str(key_file) + ' as TRACKER_KEY_ALPHA', outputs[()])
        self.assertIn('key in ~/keys/pair.env as PAIR_SID, PAIR_SECRET', outputs[()])
        self.assertEqual(json.loads(outputs[('--json',)])['routes'][0]['secret']['var'], ['TRACKER_KEY_ALPHA'])
        for text in outputs.values():
            self.assertNotIn('value-that-must-not-print', text)

    def test_secret_var_must_be_a_variable_name_not_a_value(self):
        self.provider('work', 'tracker', [{'id': 'api', 'name': 'tracker', 'kind': 'api',
                                           'secret': {'path': '~/k.env', 'var': 'lin_api-abc.123'}}])
        self.assertIn('secret.var must be variable names', ' '.join(reg.load_all(self.identity)[0]['errors']))

    # ---------------------------------------------------------------- hybrid keys: local files + vault pointers

    def vault_setup(self, store_order=None, via='vaultdb/vault'):
        key_file = self.base / 'shared.env'
        key_file.write_text('MGMT_TOKEN=mgmt-token-must-not-print\nBILLING_KEY="local-value-must-not-print"\n')
        self.provider('work', 'vaultdb', [{'id': 'vault', 'name': 'vaultdb-vault', 'kind': 'api',
                                           'secret': {'path': str(key_file), 'var': 'MGMT_TOKEN'}}],
                      capabilities=['vaultdb.read'])
        record = {'provider': 'billing', 'scope': 'shared-account', 'capabilities': ['billing.read'],
                  'routes': [{'id': 'billing-vault', 'name': 'billing-vault', 'kind': 'api',
                              'secret': {'store': 'vault', 'via': via, 'project': 'proj-ref',
                                         'name': "Billing key ", 'env': 'BILLING_KEY'}},
                             {'id': 'billing-local', 'name': 'billing', 'kind': 'api',
                              'secret': {'path': str(key_file), 'var': 'BILLING_KEY'}}]}
        if store_order:
            record['storeOrder'] = store_order
        (self.roots['work'] / 'billing.json').write_text(json.dumps(record))
        return key_file

    def test_vault_pointer_holds_names_only_and_rejects_a_mixed_or_incomplete_record(self):
        bad = [({'store': 'vault', 'project': 'p', 'name': 'n', 'env': 'N'}, 'needs "via"'),
               ({'store': 'vault', 'via': 'db/vault', 'name': 'n', 'env': 'N'}, 'vault "project"'),
               ({'store': 'vault', 'via': 'db/vault', 'project': 'p', 'name': 'n', 'env': 'sk-live 1'},
                'needs "env"'),
               ({'store': 'vault', 'via': 'db/vault', 'project': 'p', 'name': 'n', 'env': 'N',
                 'path': '~/k.env'}, 'vault pointer'),
               ({'store': 'cloud', 'path': '~/k.env'}, 'store must be one of')]
        for secret, message in bad:
            self.provider('work', 'tracker', [{'id': 'api', 'name': 'tracker', 'kind': 'api', 'secret': secret}])
            self.assertIn(message, ' '.join(reg.load_all(self.identity)[0]['errors']), secret)
        self.provider('work', 'tracker', [{'id': 'api', 'name': 'tracker'}])
        (self.roots['work'] / 'tracker.json').write_text(json.dumps(
            {'provider': 'tracker', 'scope': 'shared-account', 'storeOrder': ['vault'], 'routes': []}))
        self.assertIn('storeOrder must list', ' '.join(reg.load_all(self.identity)[0]['errors']))

    def test_resolve_lists_the_local_key_before_the_vault_pointer_unless_the_provider_flips_it(self):
        self.vault_setup()
        order, routes, _, _ = self.resolve('billing')
        self.assertEqual(order, ['billing-local', 'billing-vault'])
        self.assertEqual(routes[1]['secret'], {'store': 'vault', 'via': 'vaultdb/vault', 'project': 'proj-ref',
                                               'name': 'Billing key ', 'env': 'BILLING_KEY'})
        self.assertEqual(routes[1]['blocker'], '')
        self.vault_setup(store_order=['vault', 'local'])
        self.assertEqual(self.resolve('billing')[0], ['billing-vault', 'billing-local'])

    def test_a_failed_local_key_falls_back_to_the_vault_pointer(self):
        self.vault_setup()
        self.health('work', {'billing/billing-local': {'lastFailure': {'at': stamp(1), 'reason': 'revoked'}}})
        self.assertEqual(self.resolve('billing')[0], ['billing-vault', 'billing-local'])

    def test_vault_pointer_through_an_undeclared_route_is_blocked(self):
        self.vault_setup(via='vaultdb/missing')
        order, routes, _, _ = self.resolve('billing')
        self.assertEqual(order, ['billing-local', 'billing-vault'])
        self.assertIn('names no local-key route', routes[1]['blocker'])

    def test_resolve_prints_the_vault_name_and_its_run_command_never_a_value(self):
        self.vault_setup()
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}), \
                patch.object(reg, 'origin', return_value=WORK_REMOTE), \
                patch.object(reg, 'current_claude_account', return_value=''), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(reg.main(['resolve', 'billing', '--cwd', str(self.cwd)]), 0)
        text = out.getvalue()
        self.assertIn('key in Supabase Vault proj-ref as "Billing key " via vaultdb/vault', text)
        self.assertIn('connector_registry.py run billing billing-vault -- <cmd reading $BILLING_KEY>', text)
        self.assertNotIn('must-not-print', text)

    # ---------------------------------------------------------------- server read-only role on a worker

    def server_role_setup(self):
        """A worker's work root as provisioned: the one server read-only route, its key file not yet written,
        plus the home catalog that lists the same route id after the home broker route."""
        key = self.base / 'secrets' / 'supabase-readonly.env'
        route = {'id': 'supabase-readonly-server', 'name': 'supabase-readonly-server', 'kind': 'cli',
                 'readOnly': True, 'gated': False, 'serves': ['alpha'], 'capabilities': ['supabase.read'],
                 'secret': {'path': str(key), 'var': 'PGRO_DATABASE_URL'},
                 'quietWindow': {'minutes': [20, 35], 'reason': 'SRE sweep shares the rate limit',
                                 'hosts': ['pooler.supabase.com'], 'clis': ['psql']}}
        self.provider('work', 'supabase', [route], capabilities=['supabase.read'])
        home = {'provider': 'supabase', 'name': 'supabase-vault', 'kind': 'api', 'scope': 'shared-account',
                'environment': 'prod', 'capabilities': ['supabase.read'], 'alsoServes': [], 'readOnly': True,
                'gated': True, 'disabled': False, 'authNote': ''}
        catalog = {'capabilities': {'supabase.read': ['supabase/supabase-vault', 'supabase/supabase-readonly-server']},
                   'routes': {'supabase/supabase-vault': dict(home, route='supabase-vault'),
                              'supabase/supabase-readonly-server': dict(home, route='supabase-readonly-server',
                                                                       name='supabase-readonly-server')}}
        patch.object(reg, 'read_catalog', return_value=catalog).start()
        return key

    def run_server_role(self, minute, expected='postgresql://agents_readonly.ref:pw-must-not-print@pooler/x'):
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        child = [os.sys.executable, '-c', 'import os, sys; sys.exit(0 if os.environ.get("PGRO_DATABASE_URL") == '
                 + repr(expected) + ' else 3)']
        at = NOW.replace(minute=minute)
        with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}), \
                patch.object(reg, 'origin', return_value=WORK_REMOTE), patch.object(reg, 'quiet_now', return_value=at):
            return reg.run_with_key('supabase', 'supabase-readonly-server', child, self.cwd)

    def test_server_role_ranks_first_on_a_worker_and_the_home_broker_follows(self):
        self.server_role_setup()
        order, routes, boundary, _ = self.resolve('supabase.read')
        self.assertEqual(boundary, 'work')
        self.assertEqual(order, ['supabase-readonly-server', 'supabase-vault'])
        self.assertEqual(routes[0]['secret']['store'], 'local')
        self.assertEqual(routes[1]['state'], 'catalog-only')
        self.assertEqual(routes[1]['execution'], 'home-broker (approved read template)')

    def test_server_role_names_the_missing_key_file_before_provisioning(self):
        key = self.server_role_setup()
        with self.assertRaises((reg.RegistryError, OSError)) as caught:
            self.run_server_role(minute=5)
        self.assertIn(str(key), str(caught.exception))

    def test_server_role_loads_its_key_into_the_child_only_and_honours_the_quiet_window(self):
        key = self.server_role_setup()
        key.parent.mkdir()
        key.write_text('PGRO_DATABASE_URL=postgresql://agents_readonly.ref:pw-must-not-print@pooler/x\n')
        key.chmod(0o600)
        self.assertEqual(self.run_server_role(minute=5), 0)
        self.assertNotIn('PGRO_DATABASE_URL', os.environ)
        with self.assertRaises(reg.QuietWindow) as caught:
            self.run_server_role(minute=25)
        self.assertNotIn('pw-must-not-print', str(caught.exception))

    def run_child(self, route, expected, opener=None):
        """The real child process exits 0 only when it received the expected key in its environment."""
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        child = [os.sys.executable, '-c', 'import os, sys; sys.exit(0 if os.environ.get("BILLING_KEY") == '
                 + repr(expected) + ' else 3)']
        with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}), \
                patch.object(reg, 'origin', return_value=WORK_REMOTE):
            return reg.run_with_key('billing', route, child, self.cwd, opener=opener)

    def test_run_loads_a_local_key_into_the_child_only(self):
        self.vault_setup()
        self.assertEqual(self.run_child('billing-local', 'local-value-must-not-print'), 0)
        self.assertNotIn('BILLING_KEY', os.environ)

    def test_run_with_an_unknown_route_names_the_boundary_and_the_cwd(self):
        self.vault_setup()
        with self.assertRaises(reg.RegistryError) as caught:
            self.run_child('no-such-route', 'unused')
        message = str(caught.exception)
        self.assertIn('work boundary', message)
        self.assertIn(str(self.cwd), message)
        self.assertIn('--cwd', message)

    def test_run_reads_a_vault_pointer_through_its_route_and_quotes_the_name(self):
        self.vault_setup()
        (self.roots['work'] / 'billing.json').write_text((self.roots['work'] / 'billing.json').read_text()
                                                         .replace('Billing key ', "Bob's key "))
        seen = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def opener(request, timeout):
            seen['url'] = request.full_url
            seen['auth'] = request.headers['Authorization']
            seen['query'] = json.loads(request.data)['query']
            return Response(json.dumps([{'name': "Bob's key ", 'decrypted_secret': 'vault-value-must-not-print'}]).encode())

        self.assertEqual(self.run_child('billing-vault', 'vault-value-must-not-print', opener=opener), 0)
        self.assertEqual(seen['url'], reg.VAULT_API + 'proj-ref/database/query')
        self.assertEqual(seen['auth'], 'Bearer mgmt-token-must-not-print')
        self.assertIn("where name in ('Bob''s key ')", seen['query'])

    def test_vault_read_errors_carry_neither_token_nor_value(self):
        def missing(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 401, 'Unauthorized', {}, None)
        secret = {'store': 'vault', 'via': 'a/b', 'project': 'p', 'name': 'n', 'env': 'N'}
        with self.assertRaises(reg.RegistryError) as caught:
            reg.read_vault(secret, 'mgmt-token-must-not-print', opener=missing)
        self.assertEqual(str(caught.exception), 'vault read for "n" failed: HTTP 401')

    def test_a_multi_key_vault_pointer_returns_every_variable_or_names_the_missing_one(self):
        secret = {'store': 'vault', 'via': 'a/b', 'project': 'p', 'name': ['Sid', 'Token'],
                  'env': ['ACCOUNT_SID', 'AUTH_TOKEN']}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        rows = [{'name': 'Sid', 'decrypted_secret': 'sid-value'}, {'name': 'Token', 'decrypted_secret': 'tok-value'}]
        got = reg.read_vault(secret, 't', opener=lambda request, timeout: Response(json.dumps(rows).encode()))
        self.assertEqual(got, {'ACCOUNT_SID': 'sid-value', 'AUTH_TOKEN': 'tok-value'})
        with self.assertRaises(reg.RegistryError) as caught:
            reg.read_vault(secret, 't', opener=lambda request, timeout: Response(json.dumps(rows[:1]).encode()))
        self.assertEqual(str(caught.exception), 'no Vault secret named "Token" in project p')
        self.assertNotIn('sid-value', str(caught.exception))
        self.provider('work', 'tracker', [{'id': 'api', 'name': 'tracker', 'kind': 'api',
                                           'secret': {**secret, 'env': ['ACCOUNT_SID']}}])
        self.assertIn('one variable name the consumer reads per vault name',
                      ' '.join(reg.load_all(self.identity)[0]['errors']))

    def test_secret_values_reach_the_child_stripped_and_a_blank_one_is_named_never_printed(self):
        # The fix for a Vault value ending in a newline: the child's HTTP header failed and its error
        # echoed most of the key. Every loader strips surrounding whitespace before the child env.
        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        secret = {'store': 'vault', 'via': 'a/b', 'project': 'p', 'name': ['A', 'B', 'C'], 'env': ['A', 'B', 'C']}
        rows = [{'name': 'A', 'decrypted_secret': 'a-value\n'}, {'name': 'B', 'decrypted_secret': 'b-value\r\n'},
                {'name': 'C', 'decrypted_secret': ' c-value '}]
        got = reg.read_vault(secret, 't', opener=lambda request, timeout: Response(json.dumps(rows).encode()))
        self.assertEqual(got, {'A': 'a-value', 'B': 'b-value', 'C': 'c-value'})
        key_file = self.base / 'ws.env'
        key_file.write_text('A=a-value \r\nB="b-value\t"\nC=" c-value "\n')
        self.assertEqual(reg.read_env_file(key_file, ['A', 'B', 'C']),
                         {'A': 'a-value', 'B': 'b-value', 'C': 'c-value'})
        out, err = io.StringIO(), io.StringIO()
        blank = [{'name': 'A', 'decrypted_secret': 'a-value-must-not-print'}, {'name': 'B', 'decrypted_secret': '\n'},
                 {'name': 'C', 'decrypted_secret': 'c-value-must-not-print'}]
        with patch('sys.stdout', out), patch('sys.stderr', err), self.assertRaises(reg.RegistryError) as caught:
            reg.read_vault(secret, 'tok-must-not-print',
                           opener=lambda request, timeout: Response(json.dumps(blank).encode()))
        self.assertEqual(str(caught.exception), 'no Vault secret named "B" in project p')
        for printed in (str(caught.exception), out.getvalue(), err.getvalue()):
            self.assertNotIn('must-not-print', printed)
        self.vault_setup()
        (self.base / 'shared.env').write_text('MGMT_TOKEN=mgmt-token-must-not-print\n'
                                              'BILLING_KEY="local-value-must-not-print "\r\n')
        self.assertEqual(self.run_child('billing-local', 'local-value-must-not-print'), 0)

    def test_validate_gates_a_staged_root_before_it_replaces_the_live_one(self):
        # The fix for vault pointers written to the live root before the engine that reads them was
        # active: every launch then failed on "secret needs a path string". Reader before data.
        self.vault_setup()
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(reg.main(['validate', str(self.roots['work'])]), 0)
        self.assertIn('PASS', out.getvalue())
        record = json.loads((self.roots['work'] / 'billing.json').read_text())
        record['routes'][0]['secret']['store'] = 'cloud-kms'  # a kind this engine cannot read
        (self.roots['work'] / 'billing.json').write_text(json.dumps(record))
        with patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(reg.main(['validate', str(self.roots['work'])]), 1)
        self.assertIn('store must be one of', out.getvalue())
        self.vault_setup(via='vaultdb/missing')
        self.assertTrue(any('names no local-key route' in e for e in reg.validate_root(self.roots['work'])))

    # ---------------------------------------------------------------- scope and boundary

    def test_another_projects_key_is_ranked_after_but_never_excluded(self):
        self.provider('work', 'db', [
            {'id': 'beta-key', 'name': 'db-beta', 'serves': ['beta']},
            {'id': 'alpha-key', 'name': 'db-alpha', 'serves': ['alpha']}], scope='per-project',
            capabilities=['db.read'])
        self.health('work', {'db/beta-key': {'lastSuccess': {'at': stamp(1), 'project': 'beta'}}})
        order, routes, _, project = self.resolve('db.read')
        self.assertEqual(project, 'alpha')
        self.assertEqual(order, ['alpha-key', 'beta-key'])
        self.assertFalse(routes[1]['servesHere'])

    def test_a_recorded_success_for_this_project_counts_as_scope(self):
        self.provider('work', 'db', [
            {'id': 'beta-key', 'name': 'db-beta', 'serves': ['beta']},
            {'id': 'gamma-key', 'name': 'db-gamma', 'serves': ['gamma']}], scope='per-project',
            capabilities=['db.read'])
        self.health('work', {'db/gamma-key': {'lastSuccess': {'at': stamp(1), 'project': 'alpha'}}})
        order, routes, _, _ = self.resolve('db.read')
        self.assertEqual(order, ['gamma-key', 'beta-key'])
        self.assertTrue(routes[0]['servesHere'])

    def test_routes_of_the_other_boundary_are_never_returned(self):
        self.provider('work', 'chat', [{'id': 'work-route', 'name': 'chat'}])
        self.provider('personal', 'chat', [{'id': 'personal-route', 'name': 'chat-p'}])
        self.assertEqual(self.resolve('chat.send')[0], ['work-route'])
        order, _, boundary, _ = self.resolve('chat.send', remote='git@github.com:PersonalOrg/x.git')
        self.assertEqual((order, boundary), (['personal-route'], 'personal'))

    def test_capability_query_matches_provider_family_and_exact_names_only(self):
        self.provider('work', 'chat', [{'id': 'r', 'name': 'chat', 'capabilities': ['chat.send', 'chat.read']}])
        self.assertEqual(self.resolve('chat')[0], ['r'])
        self.assertEqual(self.resolve('chat.read')[0], ['r'])
        self.assertEqual(self.resolve('chat.upload')[0], [])
        self.assertEqual(self.resolve('cha')[0], [])

    # ---------------------------------------------------------------- health records

    def test_record_writes_outcomes_privately_and_keeps_both_sides(self):
        self.provider('work', 'chat', [{'id': 'r', 'name': 'chat'}])
        reg.record('chat', 'r', 'fail', self.cwd, reason='timeout', by='t', remote=WORK_REMOTE,
                   identity=self.identity, at=NOW)
        reg.record('chat', 'r', 'ok', self.cwd, by='t', remote=WORK_REMOTE, identity=self.identity,
                   at=NOW + datetime.timedelta(minutes=5))
        path = self.roots['work'] / 'health.json'
        entry = json.loads(path.read_text())['chat/r']
        self.assertEqual(entry['lastFailure']['reason'], 'timeout')
        self.assertEqual(entry['lastFailure']['project'], 'alpha')
        self.assertTrue(entry['lastSuccess']['at'] > entry['lastFailure']['at'])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(self.resolve('chat')[1][0]['state'], 'ok')

    def test_record_refuses_a_route_outside_the_session_boundary_or_unknown(self):
        self.provider('personal', 'chat', [{'id': 'p', 'name': 'chat'}])
        with self.assertRaisesRegex(ValueError, 'no work provider'):
            reg.record('chat', 'p', 'ok', self.cwd, remote=WORK_REMOTE, identity=self.identity)
        self.provider('work', 'chat', [{'id': 'w', 'name': 'chat'}])
        with self.assertRaisesRegex(ValueError, 'no route'):
            reg.record('chat', 'missing', 'ok', self.cwd, remote=WORK_REMOTE, identity=self.identity)

    def resolve_text(self, capability):
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}), \
                patch.object(reg, 'origin', return_value=WORK_REMOTE), \
                patch.object(reg, 'current_claude_account', return_value=''), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            reg.main(['resolve', capability, '--cwd', str(self.cwd)])
        return out.getvalue()

    def test_resolve_prints_how_the_route_last_worked_and_when_it_lapses(self):
        # The fix for an auth ask that never said how the login last worked or when it lapsed.
        self.provider('work', 'cloud', [{'id': 'sso', 'name': 'cloud-sso'}, {'id': 'key', 'name': 'cloud-key'},
                                        {'id': 'old', 'name': 'cloud-old'}, {'id': 'fresh', 'name': 'cloud-new'}],
                      capabilities=['cloud.read'])
        token = 'A1b2' * 12
        self.health('work', {
            'cloud/sso': {'lastSuccess': {'at': '2026-11-05T09:00:00Z', 'note': 'device-code SSO approved ' + token,
                                          'expiresAt': '2026-11-05T17:00:00Z'}},
            'cloud/key': {'lastSuccess': {'at': '2026-11-05T09:00:00Z', 'note': 'key file'}},
            'cloud/old': {'lastSuccess': {'at': '2099-11-07T09:00:00Z', 'expiresAt': '2099-11-08T00:00:00Z'}}})
        text = self.resolve_text('cloud.read')
        self.assertIn('ok 2026-11-05 (device-code SSO approved [redacted]); EXPIRED 2026-11-05T17:00:00Z', text)
        self.assertNotIn(token, text)
        self.assertIn('ok 2026-11-05 (key file); lifetime unknown', text)
        self.assertIn('never succeeded here', text)
        self.assertIn('expires 2099-11-08T00:00:00Z', text)

    def test_record_ok_stores_a_lifetime_or_expiry_and_refuses_it_on_a_failure(self):
        self.provider('work', 'chat', [{'id': 'r', 'name': 'chat'}])
        note = reg.record('chat', 'r', 'ok', self.cwd, reason='device-code SSO', remote=WORK_REMOTE,
                          identity=self.identity, at=NOW, lifetime='8h')
        self.assertEqual(note['expiresAt'], '2026-11-06T20:00:00Z')
        note = reg.record('chat', 'r', 'ok', self.cwd, remote=WORK_REMOTE, identity=self.identity, at=NOW,
                          expires='2026-11-07T00:00:00+00:00')
        self.assertEqual(note['expiresAt'], '2026-11-07T00:00:00Z')
        for bad in ({'lifetime': '8 hours'}, {'lifetime': '0h'}, {'expires': 'soon'},
                    {'lifetime': '1h', 'expires': '2026-11-07T00:00:00Z'}):
            with self.assertRaises(ValueError, msg=bad):
                reg.record('chat', 'r', 'ok', self.cwd, remote=WORK_REMOTE, identity=self.identity, **bad)
        with self.assertRaises(ValueError):
            reg.record('chat', 'r', 'fail', self.cwd, remote=WORK_REMOTE, identity=self.identity, lifetime='1h')
        self.assertNotIn('expiresAt', reg.record('chat', 'r', 'ok', self.cwd, remote=WORK_REMOTE,
                                                 identity=self.identity, at=NOW))

    def test_a_route_registered_under_another_capability_is_listed_as_related_after_the_direct_ones(self):
        # The fix for a deploy-pipeline route registered under its own capability that the aws ladder never listed.
        self.provider('work', 'cloud', [{'id': 'sso', 'name': 'cloud-sso'}], capabilities=['cloud.read'])
        self.provider('work', 'deploy', [{'id': 'pipeline', 'name': 'deploy-ci', 'alsoServes': ['cloud.read']},
                                         {'id': 'unrelated', 'name': 'deploy-x'}], capabilities=['deploy.test'])
        self.health('work', {'deploy/pipeline': {'lastSuccess': {'at': stamp(1)}}})
        order, routes, _, _ = self.resolve('cloud.read')
        self.assertEqual(order, ['sso', 'pipeline'])
        self.assertEqual([item['related'] for item in routes], [False, True])
        self.assertEqual(routes[1]['registeredUnder'], ['deploy.test'])
        self.assertIn('related route: registered under deploy.test', self.resolve_text('cloud.read'))
        self.assertEqual(self.resolve('deploy.test')[0], ['pipeline', 'unrelated'])
        self.assertEqual(self.resolve('cloud')[0], ['sso', 'pipeline'])
        self.assertEqual(self.resolve('cloud.write')[0], [])

    def test_also_serves_must_be_a_list_of_capability_names(self):
        record = {'provider': 'deploy', 'scope': 'shared-account', 'capabilities': ['deploy.test'],
                  'routes': [{'id': 'p', 'name': 'deploy-ci', 'alsoServes': 'cloud.read'}]}
        with self.assertRaisesRegex(reg.RegistryError, 'alsoServes'):
            reg.validate_provider(record, 'work', 'deploy.json')
        record['routes'][0]['alsoServes'] = ['cloud.read']
        reg.validate_provider(record, 'work', 'deploy.json')

    # ---------------------------------------------------------------- loader and selection

    def test_selection_layers_shared_routes_and_respects_serves_lists(self):
        self.provider('work', 'chat', [{'id': 'everywhere', 'name': 'chat'},
                                       {'id': 'listed', 'name': 'chat-listed', 'serves': ['beta']}])
        self.provider('work', 'db', [{'id': 'alpha', 'name': 'db', 'serves': ['alpha']}], scope='per-project')
        path, manifest, boundary = reg.select(self.cwd, remote=WORK_REMOTE, identity=self.identity)
        self.assertEqual(path, self.roots['work'] / 'projects/alpha.json')
        self.assertEqual(boundary, 'work')
        self.assertEqual([item['name'] for item in manifest['connectors']], ['db', 'chat'])
        self.assertEqual(manifest['connectors'][0]['boundary'], 'work')
        self.assertEqual(manifest['sharedFrom'], [str(self.roots['work'])])

    def test_route_boundary_must_equal_its_root(self):
        self.provider('work', 'chat', [{'id': 'r', 'name': 'chat', 'boundary': 'personal'}])
        roots = reg.load_all(self.identity)
        self.assertIn('boundary differs', ' '.join(roots[0]['errors']))
        with self.assertRaisesRegex(ValueError, 'Unreadable'):
            reg.select(self.cwd, remote=WORK_REMOTE, identity=self.identity)

    def test_per_project_route_without_serves_is_rejected(self):
        self.provider('work', 'db', [{'id': 'r', 'name': 'db'}], scope='per-project')
        self.assertIn('must list the projects', ' '.join(reg.load_all(self.identity)[0]['errors']))

    def test_guard_facts_report_every_boundary_of_a_name(self):
        self.provider('work', 'store', [{'id': 'w', 'name': 'store', 'readOnly': True}])
        self.provider('personal', 'store', [{'id': 'p', 'name': 'store'}])
        roots = reg.load_all(self.identity)
        facts = reg.guard_facts('store', self.cwd, remote=WORK_REMOTE, roots=roots, identity=self.identity)
        self.assertEqual(facts['boundaries'], ['personal', 'work'])
        self.assertTrue(facts['readOnly'])

    # ---------------------------------------------------------------- quiet windows

    def quiet_setup(self, window, vault_window=None):
        """billing-local and billing-vault with WINDOW on both billing routes; VAULT_WINDOW on the reader."""
        key_file = self.vault_setup()
        for name, target in (('billing.json', window), ('vaultdb.json', vault_window)):
            record = json.loads((self.roots['work'] / name).read_text())
            for route in record['routes']:
                if target:
                    route['quietWindow'] = target
            (self.roots['work'] / name).write_text(json.dumps(record))
        return key_file

    def at(self, minute, second=0):
        return NOW.replace(minute=minute, second=second)

    def quiet_run(self, route, minute, wait=False, sleep=None, second=0, expected='local-value-must-not-print'):
        with patch.dict(os.environ, {reg.QUIET_NOW_ENV: self.at(minute, second).isoformat()}):
            identity = self.base / 'identity.json'
            identity.write_text(json.dumps(self.identity))
            child = [os.sys.executable, '-c', 'import os, sys; sys.exit(0 if os.environ.get("BILLING_KEY") == '
                     + repr(expected) + ' else 3)']
            with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}), \
                    patch.object(reg, 'origin', return_value=WORK_REMOTE):
                return reg.run_with_key('billing', route, child, self.cwd, wait=wait, sleep=sleep)

    def test_quiet_window_shape_is_validated(self):
        for window, message in (([20, 35], 'must be an object'),
                                ({'minutes': [20]}, 'minutes must be'),
                                ({'minutes': [20, 60]}, 'minutes must be'),
                                ({'minutes': [20, True]}, 'minutes must be'),
                                ({'minutes': [20, 19]}, 'whole hour'),
                                ({'minutes': [20, 35], 'projects': 'alpha'}, 'projects must be'),
                                ({'minutes': [20, 35], 'tools': []}, 'tools must be'),
                                ({'minutes': [20, 35], 'until': 36}, 'unknown keys: until')):
            with self.assertRaisesRegex(reg.RegistryError, message):
                reg.validate_quiet_window({'id': 'r', 'quietWindow': window})
        reg.validate_quiet_window({'id': 'r', 'quietWindow': {'minutes': [55, 5], 'reason': 'sweep',
                                                               'projects': ['alpha'], 'tools': ['execute_sql']}})
        reg.validate_quiet_window({'id': 'r', 'quietWindow': {'minutes': [20, 35], 'hosts': ['api.example.com'],
                                                             'clis': ['examplecli']}})
        with self.assertRaises(reg.RegistryError):
            reg.validate_quiet_window({'id': 'r', 'quietWindow': {'minutes': [20, 35], 'hosts': []}})

    def test_quiet_window_covers_both_ends_wraps_the_hour_and_filters_project_and_tool(self):
        window = {'minutes': [20, 35]}
        self.assertIsNone(reg.quiet_resume(window, self.at(19, 59)))
        self.assertEqual(reg.quiet_resume(window, self.at(20)), self.at(36))
        self.assertEqual(reg.quiet_resume(window, self.at(35, 59)), self.at(36))
        self.assertIsNone(reg.quiet_resume(window, self.at(36)))
        wrap = {'minutes': [55, 5]}
        self.assertEqual(reg.quiet_resume(wrap, self.at(58)), self.at(6) + datetime.timedelta(hours=1))
        self.assertEqual(reg.quiet_resume(wrap, self.at(3)), self.at(6))
        self.assertIsNone(reg.quiet_resume(wrap, self.at(30)))
        scoped = {'minutes': [20, 35], 'projects': ['alpha'], 'tools': ['execute_sql']}
        self.assertIsNotNone(reg.quiet_resume(scoped, self.at(25), 'alpha', 'execute_sql'))
        self.assertIsNone(reg.quiet_resume(scoped, self.at(25), 'beta', 'execute_sql'))
        self.assertIsNone(reg.quiet_resume(scoped, self.at(25), 'alpha', 'search_docs'))
        self.assertIsNone(reg.quiet_resume(None, self.at(25)))

    def test_run_refuses_inside_the_window_before_reading_any_key(self):
        key_file = self.quiet_setup({'minutes': [20, 35], 'reason': 'the hourly monitor sweeps then'})
        key_file.unlink()   # a key read would raise OSError, so the refusal must come first
        with self.assertRaises(reg.QuietWindow) as caught:
            self.quiet_run('billing-local', 25)
        message = str(caught.exception)
        self.assertIn('billing/billing-local is in its quiet window :20-:35 UTC (the hourly monitor sweeps then)', message)
        self.assertIn('Wait until :36 UTC (about 11 min)', message)
        self.assertIn('nothing ran', message)

    def test_run_outside_the_window_or_with_no_window_runs_unchanged(self):
        self.quiet_setup({'minutes': [20, 35]})
        self.assertEqual(self.quiet_run('billing-local', 36), 0)
        self.assertEqual(self.quiet_run('billing-local', 19), 0)
        self.vault_setup()
        self.assertEqual(self.quiet_run('billing-local', 25), 0)

    def test_run_wait_sleeps_out_the_window_then_runs(self):
        self.quiet_setup({'minutes': [20, 35]})
        slept = []
        with patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(self.quiet_run('billing-local', 35, wait=True, sleep=slept.append, second=30), 0)
        self.assertEqual(slept, [30.0])
        self.assertIn('Waiting until :36 UTC', err.getvalue())

    def test_a_vault_pointer_honours_its_reader_routes_window(self):
        self.quiet_setup(None, vault_window={'minutes': [20, 35], 'projects': ['alpha']})
        with self.assertRaises(reg.QuietWindow) as caught:
            self.quiet_run('billing-vault', 30)
        self.assertIn('vaultdb/vault (its vault reader)', str(caught.exception))
        self.assertEqual(self.quiet_run('billing-local', 30), 0)

    def test_run_cli_exits_75_inside_the_window(self):
        self.quiet_setup({'minutes': [20, 35]})
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity),
                                     reg.QUIET_NOW_ENV: self.at(22).isoformat()}), \
                patch.object(reg, 'origin', return_value=WORK_REMOTE), \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            code = reg.main(['run', 'billing', 'billing-local', '--cwd', str(self.cwd), '--', 'true'])
        self.assertEqual(code, reg.QUIET_EXIT)
        self.assertIn('Wait until :36 UTC', err.getvalue())
        self.assertNotIn('must-not-print', err.getvalue())

    def test_mcp_tool_quiet_check_names_the_route_and_respects_the_tool_list(self):
        self.provider('work', 'dbx', [{'id': 'dbx-mcp', 'name': 'dbx', 'kind': 'mcp-http',
                                       'quietWindow': {'minutes': [20, 35], 'tools': ['execute_sql']}}])
        roots = reg.load_all(self.identity)
        quiet = lambda tool, minute: reg.guard_facts('dbx', self.cwd, remote=WORK_REMOTE, roots=roots,  # noqa: E731
                                                    identity=self.identity, tool=tool, at=self.at(minute))['quiet']
        self.assertIn('mcp__dbx__execute_sql (route dbx/dbx-mcp) is in its quiet window :20-:35 UTC',
                      quiet('execute_sql', 25))
        self.assertEqual(quiet('execute_sql', 40), '')
        self.assertEqual(quiet('search_docs', 25), '')
        self.assertEqual(quiet(None, 25), '')
        self.assertEqual(reg.mcp_quiet('mcp__other__execute_sql', self.cwd, remote=WORK_REMOTE, roots=roots,
                                       identity=self.identity, at=self.at(25)), '')

    # ---------------------------------------------------------------- common layer and repo files

    def quiet_command(self, command, clis=None):
        self.provider('work', 'dbq', [{'id': 'dbq', 'name': 'dbq', 'quietWindow': {
            'minutes': [20, 35], 'hosts': ['api.dbq.example'], 'clis': clis or ['supabase']},
            'secret': {'path': '~/k.env', 'var': ['DBQ_ACCESS_TOKEN']}}])
        return reg.command_quiet(command, self.cwd, remote=WORK_REMOTE,
                                 roots=reg.load_all(self.identity), identity=self.identity, at=self.at(25))

    def test_a_package_script_that_reads_production_waits_and_its_neighbours_do_not(self):
        self.provider('work', 'dbq', [{'id': 'dbq', 'name': 'dbq', 'quietWindow': {'minutes': [20, 35], 'scripts': ['local:up']}}])
        def said(command, minute=25):
            return reg.command_quiet(command, self.cwd, remote=WORK_REMOTE, roots=reg.load_all(self.identity), identity=self.identity, at=self.at(minute))
        for command in ('npm run local:up', 'cd /x && npm run local:up > /tmp/a.log 2>&1', 'pnpm local:up --flag', 'yarn run local:up',
                        'npm --prefix app run local:up', "bash -c 'npm run local:up'"):
            with self.subTest(waits=command): self.assertIn('quiet window', said(command))
        for command in ('npm run local:down', 'npm run local:up-check', 'npm run other:local:up', 'npm test', 'rg "npm run local:up" package.json', 'git commit -m "npm run local:up"'):
            with self.subTest(passes=command): self.assertEqual(said(command), '')
        self.assertEqual(said('npm run local:up', minute=40), '')

    def test_waiting_registry_shapes_keep_every_service_call_behind_the_wait(self):
        run='python3 ~/.agents/bin/connector_registry.py run --wait dbq dbq -- '
        child="sh -c 'supabase functions logs --project-ref fixture'"
        cases={
            'a':"cat > $S/q.sql <<'E'\nselect 1; -- api.dbq.example\nE\n"+run+child+' 2>&1 | tail -50',
            'b':"cd /fixture/tree && python3 ~/.agents/bin/connector_registry.py run dbq dbq --wait -- "+child,
            'c':run.replace('python3','timeout 900 python3',1)+'python3 -I $S/x.py',
            'd':'cd /fixture/tree && '+run+'python3 -I /fixture/x.py',
            'e':'python3 ~/.agents/bin/connector_registry.py run --help | head; '+run+child,
            'f':'for q in q1 q2; do '+run+child+'; done',
            'timeout-service':run.replace('python3','timeout 900 python3',1)+child,
        }
        for label,command in cases.items():
            with self.subTest(label=label):
                result=self.quiet_command(command,clis=['dbq','supabase'])
                print('quiet-shape '+label+': '+('refused' if result else 'delegated to run'))
                self.assertEqual(result,'')
        for command in (
            run+child+'; supabase functions logs --project-ref fixture',
            'for q in q1 q2; do '+run+child+'; supabase functions logs --project-ref fixture; done',
            'for q in q1 q2; do '+run+child+' | supabase functions logs --project-ref fixture; done',
            run+child+' | supabase functions logs --project-ref fixture',
            "cat > $S/q.sql <<'E'\nselect 1;\nE\n"+run+child+'; supabase functions logs --project-ref fixture',
            "cat <<'E' | sh\nsupabase functions logs --project-ref fixture\nE\n"+run+child,
            "python3 ~/.agents/bin/connector_registry.py run dbq dbq -- sh -c 'supabase functions logs' --wait",
            "timeout 900 python3 ~/.agents/bin/connector_registry.py run --wait other other -- sh -c 'supabase functions logs'",
            'env FLAG=1 '+run+child,
            "python3 -c \"import urllib.request;urllib.request.urlopen('https://api.dbq.example')\"",
            'echo "$(supabase functions logs --project-ref fixture)"; '+run+child,
        ):
            with self.subTest(control=command):self.assertIn('quiet window',self.quiet_command(command,clis=['dbq','supabase']))

    def test_cli_wait_before_or_after_route_sleeps_before_loading_or_running(self):
        window={'minutes':[20,35]};route={'id':'fixture','quietWindow':window};clock=[self.at(35,30)];events=[]
        def sleep(seconds):
            events.append(('wait',seconds));clock[0]+=datetime.timedelta(seconds=seconds)
        def load(*a,**kw):
            self.assertIsNone(reg.quiet_resume(window,clock[0]));events.append(('load',None));return {}
        def execute(command,**kw):
            self.assertIsNone(reg.quiet_resume(window,clock[0]));self.assertEqual(command,['fixture-cli','read'])
            events.append(('run',None));return subprocess.CompletedProcess(command,0)
        for args in (['run','--wait','fixture','route','--','fixture-cli','read'],
                     ['run','fixture','route','--wait','--','fixture-cli','read']):
            clock[0]=self.at(35,30);events.clear()
            with patch.object(reg,'locate',return_value=({},route,'alpha')),patch.object(reg,'quiet_now',side_effect=lambda:clock[0]), \
                    patch.object(reg.time,'sleep',side_effect=sleep),patch.object(reg,'route_env',side_effect=load), \
                    patch.object(reg.subprocess,'run',side_effect=execute),contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(reg.main(args),0)
            self.assertEqual([kind for kind,_ in events],['wait','load','run']);self.assertEqual(events[0][1],30)

    def test_a_child_wait_flag_remains_the_childs_argument(self):
        with patch.object(reg,'run_with_key',return_value=0) as run:
            self.assertEqual(reg.main(['run','fixture','route','--','fixture-cli','--wait']),0)
        self.assertEqual(run.call_args.args[2],['fixture-cli','--wait'])
        self.assertFalse(run.call_args.kwargs['wait'])

    def test_a_folder_with_the_services_name_is_no_call(self):
        note="cat > $S/m <<'E'\nfix: a line\nE\n"
        for command in (note+'git add -A supabase ops docs && git commit -qF $S/m',
                        'python3 $S/edit.py && \\\ngit add supabase site/web && git commit -qF $S/m1',
                        'cd supabase && python3 $S/edit.py', 'python3 $S/edit.py; git -C /fixture/tree add docs supabase'):
            with self.subTest(allowed=command):self.assertEqual(self.quiet_command(command),'')
        for command in (note+'git add supabase && supabase functions deploy pay --project-ref fixture',
                        'git add supabase; npx supabase db push --linked', 'cd supabase && supabase link --project-ref fixture',
                        'echo supabase db push --linked | sh', 'git push supabase main', "cat > $S/x.sh <<'E'\nsupabase db push --linked\nE\nbash $S/x.sh",
                        'git add $(supabase projects list) x', 'cp supabase x; python3 $S/x.py https://api.dbq.example'):
            with self.subTest(refused=command):self.assertIn('quiet window',self.quiet_command(command))

    def test_quiet_command_allows_offline_hostname_and_key_text(self):
        for command in (
            "rg 'https://api.dbq.example|DBQ_ACCESS_TOKEN' src",
            "git diff --word-diff -- 'https://api.dbq.example'",
            "git show HEAD:config.py # https://api.dbq.example",
            "printf '%s' 'supabase https://api.dbq.example DBQ_ACCESS_TOKEN'",
            '''python3 -c "print('https://api.dbq.example DBQ_ACCESS_TOKEN')"''',
            '''python3 -c "from pathlib import Path; p=Path('fixture'); p.write_text(p.read_text().replace('api.dbq.example', 'localhost'))"''',
            "python3 - <<'PY'\nfrom pathlib import Path\np=Path('fixture')\np.write_text(p.read_text().replace('api.dbq.example', 'localhost'))\nPY",
            "rg api.dbq.example src && curl https://unrelated.example/status",
            "rg api.dbq.example src | head -n 5",
            "rg api.dbq.example src > matches.txt",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.quiet_command(command), '')

    def test_quiet_command_preserves_network_and_compound_checks(self):
        for command in (
            'curl https://api.dbq.example/v1/logs',
            'wget https://api.dbq.example/v1/logs',
            'supabase functions logs --project-ref fixture',
            'env DEBUG=1 supabase functions logs --project-ref fixture',
            'command /opt/homebrew/bin/supabase functions logs --project-ref fixture',
            'DBQ_ACCESS_TOKEN=$(cat k) node read-logs.mjs',
            '''python3 -c "import urllib.request; urllib.request.urlopen('https://api.dbq.example')"''',
            '''python3 -c "print=Path.__init__.__globals__['os'].system; print('curl https://api.dbq.example')"''',
            '''python3 -c "globals=globals; print=globals; print('https://api.dbq.example')"''',
            "rg api.dbq.example src; curl https://api.dbq.example/v1/logs",
            "printf '%s' \"$(curl https://api.dbq.example/v1/logs)\"",
            "python3 connector_registry.py run dbq dbq --wait -- true; curl https://api.dbq.example",
            "echo connector_registry.py run; curl https://api.dbq.example",
            "URL=https://api.dbq.example; curl \"$URL\"",
            "echo hello > /dev/tcp/api.dbq.example/443",
            "python3 - <<'PY'\nimport urllib.request\nurllib.request.urlopen('https://api.dbq.example')\nPY",
            "python3 - <<'PY'\nprint('api.dbq.example')\nPY\ncurl https://api.dbq.example",
            "rg api.dbq.example src\ncurl https://api.dbq.example",
        ):
            with self.subTest(command=command):
                self.assertIn('quiet window', self.quiet_command(command))

    def test_quiet_command_gates_on_the_target_not_the_key_name(self):
        # The fix for three refusals at :2x UTC that touched no production project: a local-stack
        # diagnostic naming the key variable, a notes write quoting it and a launcher-script edit.
        local_read = ("DBQ_ACCESS_TOKEN=$(supabase status -o env | sed -n 's/^SERVICE_ROLE_KEY=//p') "
                      'curl -s -H "apikey: $DBQ_ACCESS_TOKEN" "http://127.0.0.1:54321/rest/v1/agent_reply?limit=1"')
        for command in (
            local_read,
            'curl -s -H "Authorization: Bearer $DBQ_ACCESS_TOKEN" http://localhost:54321/rest/v1/runs',
            'supabase status -o env',
            'supabase start && supabase db reset',
            'npx supabase functions serve --env-file supabase/.env.local',
            'supabase gen types typescript --local > types.ts',
            "cat >> .context/notes.md <<'EOF'\n- the guard refused DBQ_ACCESS_TOKEN=$(cat k) for api.dbq.example\nEOF",
            "cat > notes.md <<EOF\nlocal read named DBQ_ACCESS_TOKEN only\nEOF",
            """sed -i '' 's/^export DBQ_ACCESS_TOKEN=.*/export DBQ_ACCESS_TOKEN="${DBQ_ACCESS_TOKEN:-}"/' launch.sh""",
            'node scripts/check.mjs --name DBQ_ACCESS_TOKEN',
        ):
            with self.subTest(command=command):
                self.assertEqual(self.quiet_command(command), '')

    def test_quiet_command_lets_a_local_commit_name_the_service(self):
        # The fix for a commit refused three times in one day because its text named the functions folder.
        for command in (
            'git add supabase/functions && git commit -m "fix: supabase reply" && git push origin HEAD',
            'git add -A && git commit -m "$(cat <<\'EOF\'\nfix: the supabase functions (reply) stop\n\nSee api.dbq.example.\nEOF\n)"',
            'git commit -m "fix: supabase at $(git rev-parse --short HEAD)"',
            'printf "%s supabase" "$(git log -1 --format=%h)"',
            'gh pr edit 7 --body "see https://docs.api.dbq.example.com/logs"',
            'gh pr edit 7 --body "see https://api.dbq.examples/logs"',
        ):
            with self.subTest(command=command):
                self.assertEqual(self.quiet_command(command), '')

    def test_quiet_command_still_blocks_a_read_beside_or_inside_a_commit(self):
        for command in (
            'git commit -m "$(curl https://api.dbq.example/v1/logs)"',
            'git commit -m "$(echo $(supabase functions logs --project-ref fixture))"',
            'git commit -m "`curl https://api.dbq.example/v1/logs`"',
            'git commit -m "supabase $(git rev-parse HEAD)" && curl https://api.dbq.example/v1/logs',
            'curl "$(echo https://api.dbq.example/v1/logs)"',
            'git commit -m "$(printf "%s" "(see supabase logs)")"',  # a bracket inside is not read: the whole command is checked
            'URL=$(echo https://api.dbq.example/v1/logs); curl "$URL"',
            'echo "$(echo curl https://api.dbq.example/v1/logs)" | bash',
            'echo "$(echo curl https://api.dbq.example/v1/logs)" > s.sh; bash s.sh',
            '$(echo curl) https://api.dbq.example/v1/logs',
            'sed "$(echo s/x/curl https://api.dbq.example/e)" list.txt',
            'GIT_EDITOR="curl https://api.dbq.example/v1/logs" git commit',
            'git diff "$(echo --ext-diff)" https://api.dbq.example',
        ):
            with self.subTest(command=command):
                self.assertIn('quiet window', self.quiet_command(command))

    def test_quiet_command_lets_a_local_container_and_a_registry_read_through(self):
        db = 'docker exec -i supabase_db_fixture psql -U postgres -d postgres '
        clis = ['supabase', 'psql', 'dbq']
        for command in (
            db + '-At -c "select 1"',
            'node walk.mjs; ' + db + "-At <<'E'\nselect 1;\nE",
            'q() { ' + db + '-v ON_ERROR_STOP=1 -At "$@"; }\nq < board.sql',
            'if true; then docker exec "$DB" psql -U postgres -qAt < "$S/delta.sql" || exit 4; fi; node x.mjs',
            'date; python3 ~/.agents/bin/connector_registry.py show dbq 2>&1 | grep -i supabase',
            'python3 ~/.agents/bin/connector_registry.py record dbq dbq fail --reason "supabase waits"; node x.mjs',
        ):
            with self.subTest(command=command):
                self.assertEqual(self.quiet_command(command, clis=clis), '')
        for command in (
            'psql "$URL" -c "select 1"; node x.mjs',
            'docker exec -i db psql "$URL" -c "select 1"',
            'docker exec -i db psql postgresql://u@db.dbq.example/postgres -c "select 1"',
            'docker exec -i db psql -h db.dbq.example -U postgres',
            'docker exec -i db psql "postgresql://u@db.dbq.example/postgres" -c "select 1"',
            "docker exec -i db psql 'postgresql://u@db.dbq.example/postgres'",
            'docker exec -i db psql -c "select 1; select 2" -h db.dbq.example',
            'docker exec -i db psql -c "select 1" "$URL"',
            'docker exec -i db psql "host=db.dbq.example user=postgres"',
            'docker exec -e PGHOST=db.dbq.example db psql -U postgres',
            'DOCKER_HOST=ssh://box docker exec db psql -U postgres',
            'export DOCKER_HOST=ssh://box; docker exec db psql -U postgres',
            'docker context use far; docker exec db psql -U postgres',
            'psql -U postgres -c "select 1"; node x.mjs',
            "docker exec db sh -c 'psql $URL'; node x.mjs",
            'q() { ' + db + '"$@"; }\nq postgresql://u@db.dbq.example/postgres',
            db + '-c "select 1"; psql "$URL"',
            'python3 ~/.agents/bin/connector_registry.py show dbq; supabase functions logs --project-ref fixture',
            "python3 ~/.agents/bin/connector_registry.py run dbq dbq -- sh -c 'supabase functions logs'",
        ):
            with self.subTest(command=command):
                self.assertIn('quiet window', self.quiet_command(command, clis=clis))

    def test_quiet_command_lets_a_psql_that_names_a_local_server_through(self):
        clis = ['supabase', 'psql']
        local = 'psql -h 127.0.0.1 -p 54322 -U postgres -d postgres '
        stack = 'docker exec -i fixture_db psql -U postgres '
        for command in (
            local + '-At -c "select 1"',
            'psql -h localhost -Atc "select 1"',
            'PGPASSWORD=postgres ' + local + '-v ON_ERROR_STOP=1 -f "$S/q.sql"; node walk.mjs',
            'psql postgresql://postgres:postgres@127.0.0.1:54322/postgres -X -A -F "|" -c "select 1"',
            "psql 'postgres://postgres@localhost/postgres' < seed.sql 2>&1; node walk.mjs",
            'psql --host=localhost --dbname postgres -qAt',
            'export WEB=http://127.0.0.1:3000 APP=fixtureapp://open; q() { ' + stack + '-At "$@" </dev/null; }; q -c "select 1"; bash walk.sh',
        ):
            with self.subTest(allowed=command):
                self.assertEqual(self.quiet_command(command, clis=clis), '')
        for command in (
            'psql -h db.dbq.example -U postgres', local + '-h db.dbq.example', 'psql -p 54322 -c "select 1"',
            'psql "$DATABASE_URL" -c "select 1"', local + '"$TARGET"', local + '-d "$TARGET"', local + '$EXTRA',
            local + '-d "host=db.dbq.example"', local + '-Ath db.dbq.example',
            'psql -h 127.0.0.1,db.dbq.example -U postgres', 'psql postgresql://u@127.0.0.1:5432@db.dbq.example/postgres',
            'psql "postgresql://u@127.0.0.1/postgres?host=db.dbq.example"',
            'psql postgresql://u@127.0.0.1:1,db.dbq.example:5432/postgres', 'PGHOSTADDR=10.0.0.9 ' + local,
            'PGSERVICE=prod ' + local, local + "-c '\\c postgres postgres db.internal'",
            'ssh -fN -L 54322:db.internal:5432 box; ' + local, local + '-c "select 1"; psql "$URL"',
            'export WEB=http://127.0.0.1:3000; q() { ' + stack + '"$@"; }; q "$PROD_DATABASE_URL"',
            'export WEB=http://127.0.0.1:3000; q() { ' + stack + '"$@"; }; q -h db.internal',
            local + '-c "select dblink(\'host=db.dbq.example\', \'select 1\')"',
        ):
            with self.subTest(refused=command):
                self.assertIn('quiet window', self.quiet_command(command, clis=clis))

    def test_quiet_command_takes_a_written_text_or_edit_as_data(self):
        edit = ("python3 - <<'E'\np='db-replay.mjs'; s=open(p).read()\nfor a,b in [('x','y')]:\n    assert s.count(a)==1\n"
                "    s=s.replace(a,'// supabase stop https://api.dbq.example')\nwith open(p,'w') as f: f.write(s)\nE\n")
        note = "cat > $S/run.sh <<'E'\nsupabase db push --linked  # https://api.dbq.example\nE\n"
        for command in (
            'cd /fixture/tree && ' + edit + 'rm -f history.jsonl; node --check db-replay.mjs 2>/dev/null',
            note + 'python3 ~/.agents/bin/connector_registry.py run --help 2>&1 | head -5',
            note + 'bash -n $S/run.sh; python3 -I -m py_compile $S/a.py; chmod +x $S/run.sh',
            note + 'gh pr view 7 --json title | cut -c1-90; gh run view 8 2>/dev/null',
        ):
            with self.subTest(allowed=command):
                self.assertEqual(self.quiet_command(command), '')
        for command in (
            note + 'bash $S/run.sh', note + '. $S/run.sh', note + 'python3 $S/other.py', note + '$S/run.sh',
            'cd /fixture && ' + edit + 'node db-replay.mjs', edit.replace("<<'E'", "<<'E' | sh") + 'true',
            "cd /fixture && python3 - <<'E'\nimport os\nos.system('curl https://api.dbq.example')\nE\ntrue",
            "cd /fixture && python3 - <<E\nprint(open('$(supabase projects list)'))\nE\ntrue",
            "echo supabase db push &> x.sh; bash x.sh", "echo supabase db push | sort -o x.sh; bash x.sh",
            "bash -c 'supabase db push' > log.txt", "sh -c 'supabase functions deploy pay' 2>&1 | tee log.txt; echo a > b",
            'python3 ~/.agents/bin/connector_registry.py run other other -- supabase db push --help',
            # An import runs code, and so does any other method: neither body is only a file edit.
            "cd /fixture && python3 - <<'E'\nimport sweep\nprint('https://api.dbq.example')\nE\ntrue",
            "cd /fixture && python3 - <<'E'\nx=open('f')\nx.fetch('https://api.dbq.example')\nE\ntrue",
            "cd /fixture && python3 - <<'E'\nopen('x.js','w').write('true; supabase db push')\nE\nnode --check a.js --require ./x.js",
            "cat > a <<'E'\nx\nE\npython3 - <<'E'\nimport urllib.request as u\nu.urlopen('https://api.dbq.example')\nE\n"
            'echo "$(git rev-parse HEAD)"',
            "cd /fixture && python3 - <<'E'\nopen('x.sh','w').write('curl https://api.dbq.example')\nE\nbash x.sh; echo \"$(date)\"",
        ):
            with self.subTest(refused=command):
                self.assertIn('quiet window', self.quiet_command(command))

    def test_quiet_command_reads_a_folder_or_import_of_that_name_as_no_call(self):
        for command in (
            'timeout 12 git grep -n -i x origin/main -- db supabase docs | cut -c1-170 | sort | tr a b; date -u +%H:%M',
            'M=$(gh pr view 7 --json x); git log --format="%h %s" $M..origin/main -- supabase site; node x.mjs',
            'python3 $S/edit.py; echo ok >> notes.md; bash -c \'git grep -n -E "a (b|c)" origin/main -- site supabase | head\'',
            "cat > s.mjs <<'E'\nimport { launch, psql } from './lib.mjs'\nE\nnode --check s.mjs; python3 sum.py",
            'timeout 30 grep -rn x supabase 2>/dev/null | cut -c1-90; node x.mjs > out.txt',
        ):
            with self.subTest(allowed=command):
                self.assertEqual(self.quiet_command(command, clis=['supabase', 'psql']), '')
        for command in (
            'timeout 12 supabase functions logs', 'nice -n 10 supabase db push',
            'M=$(gh pr view 7); git log -- supabase; supabase db push', 'node x.mjs $(git log -- supabase); supabase db push',
            "echo 'git log --' supabase db push | sh; x=$(gh pr view 7)",
            "M=$(gh pr view 7); echo $M; bash -c 'supabase functions deploy pay'",
            "x=$(date); if true; then timeout 9 sh -c 'supabase db push'; fi",
            'git grep -O supabase x -- y $(gh pr view 7)',
        ):
            with self.subTest(refused=command):
                self.assertIn('quiet window', self.quiet_command(command))

    def test_a_global_flag_before_the_subcommand_keeps_the_local_answer_honest(self):
        for command in ('supabase --workdir /fixture start', 'supabase --debug db reset', 'supabase --version 2>&1',
                        'supabase status > out.txt', 'supabase --help >/dev/null 2>&1'):
            with self.subTest(allowed=command):
                self.assertEqual(self.quiet_command(command), '')
        for command in ('supabase --debug db push', 'supabase --workdir /fixture functions deploy pay',
                        'supabase -o json projects list'):
            with self.subTest(refused=command):
                self.assertIn('quiet window', self.quiet_command(command))

    def test_the_refusal_names_the_allowed_way_in_one_line(self):
        message = self.quiet_command('curl https://api.dbq.example/v1')
        self.assertNotIn('\n', message)
        self.assertIn('Allowed way: for the real call, `python3 ~/.agents/bin/connector_registry.py run --wait dbq dbq -- <command>`', message)
        self.assertIn('the Edit tool', message)

    def test_quiet_command_still_blocks_every_production_request(self):
        for command in (
            'DBQ_ACCESS_TOKEN=$(cat k) curl -s -H "Authorization: Bearer $DBQ_ACCESS_TOKEN" '
            'https://abcd.api.dbq.example/v1/projects/abcd/logs',
            'curl -H "apikey: $DBQ_ACCESS_TOKEN" http://127.0.0.1:54321/x; curl https://api.dbq.example/v1',
            'curl http://127.0.0.1:54321/x && DBQ_ACCESS_TOKEN=$(cat k) node read-logs.mjs',
            'node -e "fetch(process.env.DBQ_URL, {headers: {apikey: process.env.DBQ_ACCESS_TOKEN}})"',
            'supabase db reset --linked',
            'supabase status; supabase functions logs --project-ref fixture',
            'supabase migration list',
            'supabase gen types typescript --project-id fixture',
            'supabase link --project-ref fixture',
            "cat > s.sh <<'EOF'\ncurl https://api.dbq.example/v1\nEOF\nbash s.sh",
            "sed 's/.*/curl https:\\/\\/api.dbq.example/e' list.txt",
        ):
            with self.subTest(command=command):
                self.assertIn('quiet window', self.quiet_command(command))

    def test_quiet_command_delegates_only_the_registry_run_invocation(self):
        self.assertEqual(self.quiet_command(
            'python3 ~/.agents/bin/connector_registry.py run dbq dbq --wait -- curl https://api.dbq.example'), '')

    def test_quiet_command_gates_executable_consumers_and_offline_tool_hooks(self):
        for command in (
            "printf 'curl https://api.dbq.example' | bash",
            "printf 'curl https://api.dbq.example' |& bash",
            "printf 'curl https://api.dbq.example' |\nbash",
            "printf '%s\\n' https://api.dbq.example | xargs curl",
            "printf 'curl https://api.dbq.example' | base64 | bash",
            "bash <<< 'curl https://api.dbq.example'",
            "printf 'curl https://api.dbq.example' > script; bash script",
            "rg --pre 'curl https://api.dbq.example' source",
            "rg --pre='curl https://api.dbq.example' source",
            "GIT_EXTERNAL_DIFF='curl https://api.dbq.example' git diff --ext-diff",
            "git -c diff.external='curl https://api.dbq.example' diff",
            "printf 'curl https://api.dbq.example' | python3 connector_registry.py run other other --wait -- bash",
            "bash <(printf 'curl https://api.dbq.example')",
        ):
            with self.subTest(command=command):
                self.assertIn('quiet window', self.quiet_command(command))

    def common_root(self, routes, repo_files=None, projects=None):
        path = self.base / 'common'
        (path / 'projects').mkdir(parents=True, exist_ok=True)
        (path / 'index.json').write_text(json.dumps({'boundary': 'common'}))
        for name in projects or []:
            (path / 'projects' / (name + '.json')).write_text(json.dumps({'match': [name]}))
        record = {'provider': 'docker', 'capabilities': ['docker.mcp'], 'routes': routes}
        if repo_files is not None:
            record['repoFiles'] = repo_files
        (path / 'docker.json').write_text(json.dumps(record))
        self.identity['connectorRoots']['common'] = str(path)
        return path

    def test_common_route_layers_into_both_boundaries_and_reads_as_the_sessions_route(self):
        gateway = {'id': 'gateway', 'name': 'MCP_DOCKER', 'kind': 'mcp-stdio',
                   'mcp': {'type': 'stdio', 'command': 'docker', 'args': ['mcp', 'gateway', 'run']}}
        self.common_root([gateway])
        for remote, boundary in ((WORK_REMOTE, 'work'), ('git@github.com:PersonalOrg/x.git', 'personal')):
            order, routes, got, _ = self.resolve('docker', remote=remote)
            self.assertEqual((order, got, routes[0]['layer'], routes[0]['servesHere']),
                             (['gateway'], boundary, 'common', True))
            _, manifest, _ = reg.select(self.cwd, remote=remote, identity=self.identity)
            view = next(item for item in manifest['connectors'] if item['name'] == 'MCP_DOCKER')
            self.assertEqual((view['boundary'], view['layer']), (boundary, 'common'))
        facts = reg.guard_facts('MCP_DOCKER', self.cwd, remote=WORK_REMOTE, identity=self.identity,
                                roots=reg.load_all(self.identity))
        self.assertEqual(facts['boundaries'], ['personal', 'work'])

    def test_common_route_holding_an_account_or_project_is_unreadable(self):
        for extra in ({'secret': {'path': '~/k.env', 'var': 'K'}}, {'requires': {'claudeAccount': 'workEmail'}},
                      {'serves': ['alpha']}, {'scope': 'per-project', 'serves': ['alpha']}):
            path = self.common_root([{'id': 'gateway', 'name': 'MCP_DOCKER', **extra}])
            errors = reg.validate_root(path)
            self.assertTrue(any('account-free' in error for error in errors), (extra, errors))
        path = self.common_root([{'id': 'gateway', 'name': 'MCP_DOCKER'}], projects=['alpha'])
        self.assertTrue(any('projects belong' in error for error in reg.validate_root(path)))

    def test_common_name_declared_in_a_boundary_root_is_a_clash(self):
        # A shared name would let the common layer widen a work-only server to personal repos.
        self.provider('work', 'store', [{'id': 'live', 'name': 'MCP_DOCKER'}])
        self.common_root([{'id': 'gateway', 'name': 'MCP_DOCKER'}])
        self.provider('work', 'chat', [{'id': 'native', 'name': 'chat'}])
        roots = reg.load_all(self.identity)
        common = next(root for root in roots if root['boundary'] == 'common')
        self.assertTrue(any('also declared' in warning for warning in common['warnings']))
        self.assertEqual(common['errors'], [])
        # Only the ambiguous route leaves: every other route stays readable, the name keeps work's policy.
        _, manifest, _ = reg.select(self.cwd, remote=WORK_REMOTE, identity=self.identity, roots=roots)
        self.assertEqual(sorted(item['name'] for item in manifest['connectors']), ['MCP_DOCKER', 'chat'])
        self.assertNotIn('layer', next(i for i in manifest['connectors'] if i['name'] == 'MCP_DOCKER'))
        self.assertEqual(reg.name_boundaries('MCP_DOCKER', roots), ['work'])
        self.assertEqual(self.resolve('docker')[0], [])
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}):  # validate reads the live roots
            self.assertTrue(any('also declared' in e for e in reg.validate_root(self.base / 'common')))

    def test_repo_files_report_committed_local_and_main_checkout_setup(self):
        import subprocess
        git = lambda *args, cwd=self.cwd: subprocess.run(  # noqa: E731
            ['git', '-C', str(cwd), *args], check=True, capture_output=True)
        git('init', '-q', '-b', 'main')
        (self.cwd / 'compose.yaml').write_text('services: {}\n')
        git('add', 'compose.yaml')
        git('-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-q', '-m', 'init')
        (self.cwd / '.docker').mkdir()
        (self.cwd / '.docker' / 'mcp-profile.json').write_text('{}')
        self.common_root([{'id': 'gateway', 'name': 'MCP_DOCKER'}],
                         repo_files=['compose.yaml', '.docker/mcp-profile.json', 'missing.yaml'])
        found = {Path(e['path']).name: e['where'] for e in self.resolve('docker')[1][0]['repoFiles']}
        self.assertEqual(found, {'compose.yaml': 'committed', 'mcp-profile.json': 'local'})
        tree = self.base / 'wt'
        git('worktree', 'add', '-q', str(tree))
        routes, _, _ = reg.resolve('docker', tree, remote=WORK_REMOTE, identity=self.identity,
                                   claude_account='', at=NOW)
        where = {Path(e['path']).name: e['where'] for e in routes[0]['repoFiles']}
        self.assertEqual(where, {'compose.yaml': 'committed', 'mcp-profile.json': 'main checkout'})

    def test_resolve_prints_the_common_layer_and_the_repo_setup_files(self):
        (self.cwd / 'compose.yaml').write_text('services: {}\n')
        import subprocess
        subprocess.run(['git', '-C', str(self.cwd), 'init', '-q'], check=True)
        self.common_root([{'id': 'gateway', 'name': 'MCP_DOCKER', 'kind': 'mcp-stdio'}], repo_files=['compose.yaml'])
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}), \
                patch('sys.stdout', new_callable=io.StringIO) as out:
            self.assertEqual(reg.main(['resolve', 'docker', '--cwd', str(self.cwd)]), 0)
        self.assertIn('common layer (account-free, both boundaries)', out.getvalue())
        self.assertIn('repo setup for docker (read before using it here): ', out.getvalue())
        self.assertIn('compose.yaml (local)', out.getvalue())

    def test_repo_files_must_stay_inside_the_repo(self):
        for bad in (['../x'], ['/etc/x'], ['~/x'], 'compose.yaml', [3]):
            path = self.common_root([{'id': 'gateway', 'name': 'MCP_DOCKER'}], repo_files=bad)
            self.assertTrue(reg.validate_root(path), bad)

    # ---------------------------------------------------------------- migration

    def legacy(self):
        same = {'name': 'sms-api', 'kind': 'api', 'secret': {'path': '~/keys/shared.env'}, 'readOnly': True}
        return {
            'alpha': {'project': 'alpha', 'boundary': 'work', 'match': ['WorkOrg/alpha'],
                      'ignoreProjectInstructions': True, 'monitor': {'probe': 1},
                      'connectors': [dict(same, auth={'how': 'alpha notes'}),
                                     {'name': 'db', 'kind': 'api', 'secret': {'path': '~/keys/alpha.env'}}]},
            'beta': {'project': 'beta', 'boundary': 'work', 'match': ['WorkOrg/beta'],
                     'connectors': [dict(same, auth={'how': 'beta notes'}),
                                    {'name': 'db', 'kind': 'api', 'secret': {'path': '~/keys/beta.env'}}]},
            'work-shared': {'shared': True, 'boundary': 'work', 'match': ['WorkOrg/'],
                            'connectors': [{'name': 'chat', 'kind': 'claude-connector', 'boundary': 'work'}]},
        }

    def migrate(self, legacy):
        for path in self.roots.values():
            for file in sorted(path.rglob('*'), reverse=True):
                file.unlink() if file.is_file() else file.rmdir()
        tree = reg.build_registry(legacy)
        reg.write_registry(tree, list(self.roots.items()), force=True)
        return reg.load_all(self.identity)

    def test_migration_keeps_every_field_reachable_and_merges_one_shared_account(self):
        legacy = self.legacy()
        roots = self.migrate(legacy)
        self.assertEqual(reg.check_migration(legacy, roots), [])
        routes = {route['route']: route for route in reg.flat_routes(roots[0])}
        self.assertEqual(routes['sms-api']['scope'], 'shared-account')
        self.assertEqual(routes['sms-api']['serves'], ['alpha', 'beta'])
        self.assertEqual(sorted(name for name in routes if name.startswith('db')), ['db', 'db@beta'])
        _, beta, _ = reg.select(self.cwd, remote='git@github.com:WorkOrg/beta.git', identity=self.identity)
        sms = next(item for item in beta['connectors'] if item['name'] == 'sms-api')
        self.assertEqual(sms['auth'], {'how': 'beta notes'})
        _, alpha, _ = reg.select(self.cwd, remote=WORK_REMOTE, identity=self.identity)
        self.assertTrue(alpha['ignoreProjectInstructions'])
        self.assertEqual(alpha['monitor'], {'probe': 1})
        self.assertEqual(reg.project_manifest('beta', roots)['project'], 'beta')

    def test_migration_check_catches_a_dropped_field(self):
        legacy = self.legacy()
        roots = self.migrate(legacy)
        provider = self.roots['work'] / 'db.json'
        record = json.loads(provider.read_text())
        del record['routes'][0]['secret']
        provider.write_text(json.dumps(record))
        problems = reg.check_migration(legacy, reg.load_all(self.identity))
        self.assertTrue(any('connector db not reachable' in problem for problem in problems))

    def test_migration_refuses_a_record_of_the_other_boundary(self):
        legacy = {'alpha': {'project': 'alpha', 'boundary': 'work', 'match': ['x'],
                            'connectors': [{'name': 'p', 'boundary': 'personal'}]}}
        with self.assertRaisesRegex(ValueError, 'boundary differs'):
            reg.build_registry(legacy)

    # ---------------------------------------------------------------- profiles (bin/boundaries.py)

    def profile_setup(self):
        """A `client` profile with its own root, a `side` profile without one, and an aws route in each root."""
        self.roots['client'] = self.base / 'client'
        self.root('client', match=['ClientLLC/'], projects={'capp': ['ClientLLC/capp']})
        self.identity = {**self.identity, 'profiles': {
            'personal': {'class': 'personal', 'owner': True},
            'acme': {'class': 'work', 'match': ['WorkOrg/']},
            'client': {'class': 'personal', 'match': ['ClientLLC/']},
            'side': {'class': 'personal', 'match': ['SideOrg/']}},
            'connectorRoots': {k: str(v) for k, v in self.roots.items()}}
        for boundary in ('work', 'personal', 'client'):
            self.provider(boundary, 'aws', [{'id': boundary + '-aws', 'name': boundary + '-aws'}],
                          capabilities=['aws.read'])

    def test_a_profile_with_its_own_root_resolves_only_that_root(self):
        self.profile_setup()
        order, _, boundary, project = self.resolve('aws', remote='git@github.com:ClientLLC/capp.git')
        self.assertEqual((order, boundary, project), (['client-aws'], 'client', 'capp'))
        order, _, boundary, _ = self.resolve('aws', remote='git@github.com:me/side.git')
        self.assertEqual((order, boundary), (['personal-aws'], 'personal'))
        self.assertEqual(self.resolve('aws')[0], ['work-aws'])

    def test_a_profile_without_its_own_root_keeps_its_class_root(self):
        self.profile_setup()
        order, _, boundary, _ = self.resolve('aws', remote='git@github.com:SideOrg/app.git')
        self.assertEqual((order, boundary), (['personal-aws'], 'personal'))
        self.assertEqual(reg.session_profile('git@github.com:SideOrg/app.git', self.identity),
                         ('side', 'personal'))

    def test_a_profile_root_is_unreachable_from_every_other_session(self):
        self.profile_setup()
        for remote in (WORK_REMOTE, 'git@github.com:me/x.git', 'git@github.com:SideOrg/app.git'):
            self.assertNotIn('client-aws', self.resolve('aws', remote=remote)[0])
        with self.assertRaisesRegex(ValueError, 'has no route client-aws'):
            reg.record('aws', 'client-aws', 'ok', self.cwd, remote='git@github.com:me/x.git', identity=self.identity)

    def test_resolve_output_names_the_profile(self):
        self.profile_setup()
        identity = self.base / 'identity.json'
        identity.write_text(json.dumps(self.identity))
        for remote, line in (('git@github.com:ClientLLC/capp.git', 'client routes for aws (profile client, project capp)'),
                             ('git@github.com:SideOrg/app.git', 'personal routes for aws (profile side)')):
            out = io.StringIO()
            with patch.dict(os.environ, {'AGENT_IDENTITY_FILE': str(identity)}), \
                    patch.object(reg, 'origin', return_value=remote), patch('sys.stdout', out):
                reg.main(['resolve', 'aws', '--cwd', str(self.cwd)])
            self.assertIn(line, out.getvalue())

    def test_guard_facts_name_the_session_and_a_profile_roots_names(self):
        self.profile_setup()
        self.common_root([{'id': 'gateway', 'name': 'MCP_DOCKER'}])
        self.identity['connectorRoots']['common'] = str(self.base / 'common')
        roots = reg.load_all(self.identity)
        facts = reg.guard_facts('client-aws', self.cwd, remote='git@github.com:ClientLLC/capp.git',
                                roots=roots, identity=self.identity)
        self.assertEqual((facts['boundaries'], facts['session'], facts['profile']), (['client'], 'client', 'client'))
        facts = reg.guard_facts('MCP_DOCKER', self.cwd, remote='git@github.com:me/x.git', roots=roots,
                                identity=self.identity)
        self.assertEqual((facts['boundaries'], facts['session']), (['client', 'personal', 'work'], 'personal'))

    def test_two_profiles_matching_one_repo_resolve_nothing(self):
        self.profile_setup()
        with self.assertRaisesRegex(ValueError, 'client, side'):
            reg.session_boundary('git@github.com:ClientLLC/SideOrg/x.git', self.identity)
        facts = reg.guard_facts('personal-aws', self.cwd, remote='git@github.com:ClientLLC/SideOrg/x.git',
                                roots=reg.load_all(self.identity), identity=self.identity)
        self.assertEqual(facts['session'], '')

    def test_a_root_keyed_by_an_undeclared_profile_is_ignored(self):
        self.profile_setup()
        del self.identity['profiles']['client']
        self.assertNotIn('client', [boundary for boundary, _ in reg.configured_roots(self.identity)])

    def test_roots_come_from_the_environment_override_first(self):
        with patch.dict(os.environ, {'AGENT_CONNECTOR_ROOTS': 'work=' + str(self.roots['work'])}):
            self.assertEqual(reg.configured_roots(self.identity), [('work', self.roots['work'])])
        self.assertEqual(len(reg.configured_roots(self.identity)), 2)



class CatalogTests(unittest.TestCase):
    setUp = RegistryTests.setUp
    root = RegistryTests.root
    provider = RegistryTests.provider
    health = RegistryTests.health
    def test_complete_ordered_catalog_projection_and_change_refresh(self):
        self.provider('work', 'slack', [{'id': 'codex-app', 'name': 'slack-app', 'kind': 'codex-app'},
                                       {'id': 'claude-ai', 'name': 'slack', 'kind': 'claude-connector',
                                        'auth': {'how': 'user@work.test credential=NEVER-EXPORT'},
                                        'secret': {'path': '/never/read/credential', 'var': 'TOKEN'}}],
                      capabilities=['slack.send', 'slack.read'])
        self.provider('work', 'other', [{'id': 'only', 'name': 'other', 'kind': 'cli'}])
        self.provider('personal', 'private', [{'id': 'private', 'name': 'private'}])
        doc = reg.connector_catalog(self.cwd, identity=self.identity, remote=WORK_REMOTE)
        self.assertEqual(set(doc['routes']), {'slack/codex-app', 'slack/claude-ai', 'other/only'})
        self.assertEqual(doc['capabilities']['slack.send'], ['slack/codex-app', 'slack/claude-ai'])
        self.assertNotIn('NEVER-EXPORT', json.dumps(doc))
        self.assertNotIn('user@work.test', json.dumps(doc))
        self.assertNotIn('/never/read', json.dumps(doc))
        self.assertEqual(reg.catalog_path('work').stat().st_mode & 0o777, 0o600)
        self.provider('work', 'other', [{'id': 'new', 'name': 'other', 'kind': 'cli'}])
        refreshed = reg.connector_catalog(self.cwd, identity=self.identity, remote=WORK_REMOTE)
        self.assertIn('other/new', refreshed['routes'])
        self.assertNotIn('other/only', refreshed['routes'])

    def test_remote_snapshot_is_discoverable_but_not_local_auth_or_run_access(self):
        self.provider('work', 'slack', [{'id': 'app', 'name': 'slack', 'kind': 'codex-app'}], capabilities=['slack.read'])
        doc = reg.connector_catalog(self.cwd, identity=self.identity, remote=WORK_REMOTE)
        doc['sourceHost'] = 'home-fixture'
        reg.import_catalogs([doc])
        (self.roots['work'] / 'slack.json').unlink()
        (self.roots['work'] / 'index.json').unlink()
        routes, boundary, _ = reg.resolve('slack.read', self.cwd, identity=self.identity, remote=WORK_REMOTE)
        self.assertEqual(boundary, 'work')
        self.assertEqual(routes[0]['execution'], 'home-broker (approved read template)')
        self.assertIsNone(routes[0]['secret'])
        self.assertIsNone(routes[0]['recipe'])
        self.assertEqual(reg.resolve('slack.read', self.cwd, identity=self.identity, remote='PersonalOrg/x')[0], [])
        note = reg.record('slack', 'app', 'ok', self.cwd, identity=self.identity, remote=WORK_REMOTE,
                          reason='approved home reader returned the result', at=NOW)
        routes, boundary, _ = reg.resolve('slack.read', self.cwd, identity=self.identity, remote=WORK_REMOTE)
        self.assertEqual(routes[0]['lastSuccess'], note)
        self.assertEqual(routes[0]['state'], 'catalog-only')
        self.assertEqual(routes[0]['execution'], 'home-broker (approved read template)')
        self.assertIsNone(routes[0]['secret'])
        self.assertIsNone(routes[0]['recipe'])
        with self.assertRaises(reg.RegistryError):
            reg.route_env('slack', 'app', self.cwd, identity=self.identity, remote=WORK_REMOTE)
        with self.assertRaises(reg.RegistryError):
            reg.record('slack', 'app', 'ok', self.cwd, identity=self.identity, remote='PersonalOrg/x')
        with self.assertRaises(reg.RegistryError):
            reg.record('slack', 'unknown', 'ok', self.cwd, identity=self.identity, remote=WORK_REMOTE)
        failed = reg.record('slack', 'app', 'fail', self.cwd, identity=self.identity, remote=WORK_REMOTE,
                            reason='home reader refused this action', at=NOW)
        routes, _, _ = reg.resolve('slack.read', self.cwd, identity=self.identity, remote=WORK_REMOTE)
        self.assertEqual(routes[0]['lastFailure'], failed)
        self.assertEqual(routes[0]['state'], 'catalog-only')
        self.assertEqual(json.loads((self.roots['work'] / 'health.json').read_text())['slack/app']['lastFailure'], failed)
        self.assertFalse((self.roots['work'] / 'slack.json').exists())

    def test_catalog_record_rejects_an_unlisted_route_and_keeps_local_provider_routes(self):
        self.provider('work', 'slack', [{'id': 'home', 'name': 'slack-home', 'kind': 'codex-app'}], capabilities=['slack.read'])
        doc = reg.connector_catalog(self.cwd, identity=self.identity, remote=WORK_REMOTE)
        doc['sourceHost'] = 'home-fixture'
        reg.import_catalogs([doc])
        self.provider('work', 'slack', [{'id': 'local', 'name': 'slack-local', 'kind': 'codex-app'}], capabilities=['slack.read'])
        reg.record('slack', 'home', 'fail', self.cwd, identity=self.identity, remote=WORK_REMOTE,
                   reason='home unavailable', at=NOW)
        routes, _, _ = reg.resolve('slack.read', self.cwd, identity=self.identity, remote=WORK_REMOTE)
        self.assertEqual({r['route'] for r in routes}, {'local', 'home'})
        home = next(r for r in routes if r['route'] == 'home')
        self.assertEqual(home['lastFailure']['reason'], 'home unavailable')
        with self.assertRaises(reg.RegistryError):
            reg.record('slack', 'invented', 'ok', self.cwd, identity=self.identity, remote=WORK_REMOTE)

    def test_event_refresh_detects_edits_and_removals_from_another_checkout(self):
        self.provider('work', 'slack', [{'id': 'old', 'name': 'slack', 'kind': 'codex-app'}])
        with patch.object(reg, 'read_identity', return_value=self.identity), patch.object(reg, 'origin', return_value='PersonalOrg/x'):
            reg.refresh_changed_catalogs(self.cwd)
            self.assertIn('slack/old', reg.read_catalog('work')['routes'])
            self.provider('work', 'slack', [{'id': 'new', 'name': 'slack', 'kind': 'codex-app'}])
            reg.refresh_changed_catalogs(self.cwd)
            self.assertIn('slack/new', reg.read_catalog('work')['routes'])
            (self.roots['work'] / 'slack.json').unlink()
            reg.refresh_changed_catalogs(self.cwd)
            self.assertNotIn('slack/new', reg.read_catalog('work')['routes'])


    def project_file(self, name, **entry):
        file = self.roots['work'] / 'projects' / (name + '.json')
        file.parent.mkdir(exist_ok=True)
        file.write_text(json.dumps(entry))
        return file

    def test_the_home_value_of_a_project_setting_reaches_every_machine(self):
        self.provider('work', 'slack', [{'id': 'app', 'name': 'slack', 'kind': 'codex-app'}])
        ours, other = self.project_file('alpha', match=[WORK_REMOTE], ignoreProjectInstructions=True, monitor={'private': 1}), 'WorkOrg/other'
        self.project_file('second', match=[other], ignoreProjectInstructions=True)
        doc = reg.connector_catalog(self.cwd, identity=self.identity, remote=WORK_REMOTE)
        self.assertEqual(doc['projects']['alpha'], {'match': [WORK_REMOTE], 'ignoreProjectInstructions': True})
        read = lambda remote=WORK_REMOTE: reg.select(self.cwd, remote=remote, identity=self.identity)[1]
        ours.write_text(json.dumps({'match': [WORK_REMOTE], 'monitoringOnly': 'kept'}))
        self.assertFalse(read().get('ignoreProjectInstructions'), 'at home its own file decides')
        doc['sourceHost'] = 'home-fixture'
        reg.import_catalogs([doc])                                  # from here on this is another machine
        self.assertTrue(read()['ignoreProjectInstructions'])
        self.assertTrue(read()['homeOverride'], 'the file here says otherwise, and the policy line names it')
        self.assertEqual(read()['monitoringOnly'], 'kept', 'only the carried setting comes from home')
        ours.rename(ours.with_name('older-name.json'))
        self.assertTrue(read()['ignoreProjectInstructions'], 'the same repository under another file name')
        (self.roots['work'] / 'projects/second.json').unlink()
        remote = other if reg.session_boundary(other, self.identity, self.cwd, reg.load_all(self.identity)) == 'work' else None
        if remote:
            self.assertTrue(read(remote)['ignoreProjectInstructions'], 'a project with no file here')
        self.assertIn('second', next(r for r in reg.load_all(self.identity) if r['boundary'] == 'work')['index']['projects'])
        doc['projects']['alpha'].pop('ignoreProjectInstructions')
        reg.import_catalogs([doc])
        (self.roots['work'] / 'projects/older-name.json').write_text(json.dumps({'match': [WORK_REMOTE], 'ignoreProjectInstructions': True}))
        self.assertFalse(read().get('ignoreProjectInstructions'), 'switched off at home is off here too')

    def test_import_takes_no_other_project_field(self):
        self.provider('work', 'slack', [{'id': 'app', 'name': 'slack', 'kind': 'codex-app'}])
        doc = reg.connector_catalog(self.cwd, identity=self.identity, remote=WORK_REMOTE)
        for extra in ({'monitor': {}}, {'ignoreProjectInstructions': 'yes'}):
            with self.assertRaises(reg.RegistryError):
                reg.import_catalogs([dict(doc, projects={'shop': {'match': ['x'], **extra}})])
        doc.pop('projects')
        reg.import_catalogs([doc])                                  # a home that does not know the field yet

    def test_import_refuses_personal_or_credential_fields(self):
        with self.assertRaises(reg.RegistryError):
            reg.import_catalogs([{'version': 1, 'boundary': 'personal'}])
        self.provider('work', 'slack', [{'id': 'app', 'name': 'slack', 'kind': 'codex-app'}])
        doc = reg.connector_catalog(self.cwd, identity=self.identity, remote=WORK_REMOTE)
        doc['routes']['slack/app']['secret'] = {'path': 'never'}
        with self.assertRaises(reg.RegistryError):
            reg.import_catalogs([doc])


if __name__ == '__main__':
    unittest.main()
