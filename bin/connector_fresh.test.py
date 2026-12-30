#!/usr/bin/env python3
"""The fresh start of a claude.ai connector: what the command may do and whose login it takes. No claude, no Slack."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import connector_fresh as fresh

WRITE_WORDS = ('send', 'schedule', 'reaction', 'create', 'update', 'add_', 'upload')


class Fresh(unittest.TestCase):
    def test_the_read_command_allows_reads_only_and_denies_every_write_by_name(self):
        argv = fresh.read_command('slack')
        allowed = argv[argv.index('--allowedTools') + 1].split(',')
        self.assertIn('mcp__claude_ai_Slack__slack_read_thread', allowed)
        denied = argv[argv.index('--disallowedTools') + 1]
        self.assertTrue(all('read' in t or 'search' in t for t in allowed), allowed)
        self.assertFalse(any(w in t for t in allowed for w in WRITE_WORDS), allowed)
        for word in ('slack_send_message', 'slack_schedule_message', 'slack_add_reaction', 'Bash', 'Edit', 'Write'):
            self.assertIn(word, denied)
        self.assertIn('dontAsk', argv)
        self.assertEqual(argv[argv.index('--tools') + 1], '')

    def test_another_service_names_its_read_tools_and_no_write_passes(self):
        argv = fresh.read_command('linear', tools=['list_issues', 'get_issue'])
        self.assertIn('mcp__claude_ai_Linear__list_issues', argv[argv.index('--allowedTools') + 1])
        for bad in ([], ['save_issue'], ['create_comment'], ['get_or_create_issue'], ['list_issues,delete_issue'],
                    ['execute_query'], ['fetch_and_run'], ['get_secret'], ['slack_read_thread']):
            with self.assertRaises(ValueError):
                fresh.read_command('linear', tools=bad)

    def test_a_fresh_start_only_reads(self):
        self.assertFalse(hasattr(fresh, 'send_command'), 'no send recipe: a send goes over the routes that have his yes')
        argv = fresh.read_command('slack')
        self.assertEqual(argv[argv.index('--setting-sources') + 1], '', 'no allow rule of the settings reaches the run')
        for tool in ('execute_query', 'fetch_and_run', 'slack_send_message', 'run_query'):
            with self.assertRaises(ValueError):
                fresh.read_command('slack', tools=[tool])
        with self.assertRaises(ValueError):
            fresh.read_command('unheard-of')

    def test_a_lean_run_carries_only_what_the_read_needs(self):
        plain = fresh.read_command('slack', tools=['slack_read_thread'])
        argv = fresh.read_command('slack', tools=['slack_read_thread'], lean=True)
        self.assertNotIn('--system-prompt', plain)
        self.assertIn('data', argv[argv.index('--system-prompt') + 1])
        self.assertIn('--disable-slash-commands', argv)
        self.assertEqual(json.loads(argv[argv.index('--settings') + 1]), {'allowedMcpServers': [{'serverUrl': 'https://mcp.slack.com/*'}]})
        denied = argv[argv.index('--disallowedTools') + 1].split(',')
        self.assertIn('mcp__claude_ai_Slack__slack_search_public', denied, 'a tool not asked for stays out of the context')
        self.assertNotIn('mcp__claude_ai_Slack__slack_read_thread', denied)
        self.assertEqual(argv[argv.index('--allowedTools') + 1], 'mcp__claude_ai_Slack__slack_read_thread')

    def test_a_login_that_cannot_be_proven_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            identity = dict(profiles={'own': dict(label='Own', **{'class': 'personal'}, owner=True, emails=['me@home.test']),
                                      'bare': dict(label='Bare', **{'class': 'work'}, match=['BareOrg/'])})
            path = Path(temp) / 'identity.json'
            path.write_text(json.dumps(identity))
            with patch.dict(os.environ, AGENT_IDENTITY_FILE=str(path), CLAUDE_CODE_OAUTH_TOKEN='x', ANTHROPIC_API_KEY='x'):
                env = fresh.login_env('own', account=lambda folder: 'Me@home.test')
                self.assertFalse({'CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY'} & set(env), 'they outrank the login that was checked')
                self.assertEqual(env['MCP_CONNECTION_NONBLOCKING'], 'false', 'the run waits for its connectors')
                for profile, who in (('own', ''), ('own', None), ('own', 'stranger@else.test'), ('bare', 'me@home.test'),
                                     ('', 'me@home.test'), ('nobody', 'me@home.test')):
                    with self.assertRaises(ValueError, msg=(profile, who)):
                        fresh.login_env(profile, account=lambda folder, who=who: who)

    def test_the_login_is_the_one_of_the_sessions_own_boundary(self):
        with tempfile.TemporaryDirectory() as temp:
            identity = dict(profiles={'own': dict(label='Own', **{'class': 'personal'}, owner=True, emails=['me@home.test'],
                                                  logins=dict(claude=temp + '/own')),
                                      'firm': dict(label='Firm', **{'class': 'work'}, match=['FirmOrg/'], emails=['me@firm.test'])})
            path = Path(temp) / 'identity.json'
            path.write_text(json.dumps(identity))
            with patch.dict(os.environ, AGENT_IDENTITY_FILE=str(path), CLAUDE_CONFIG_DIR=temp + '/own'):
                accounts = {temp + '/own': 'me@home.test', '': 'me@firm.test'}
                env = fresh.login_env('firm', account=lambda folder: accounts[folder])
                self.assertNotIn('CLAUDE_CONFIG_DIR', env)
                self.assertEqual(fresh.login_env('own', account=lambda folder: accounts[folder])['CLAUDE_CONFIG_DIR'], temp + '/own')
                with self.assertRaises(ValueError):
                    fresh.login_env('firm', account=lambda folder: 'me@home.test')


if __name__ == '__main__':
    unittest.main()
