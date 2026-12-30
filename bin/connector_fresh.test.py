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
        for bad in ([], ['save_issue'], ['create_comment'], ['get_or_create_issue'], ['list_issues,delete_issue']):
            with self.assertRaises(ValueError):
                fresh.read_command('linear', tools=bad)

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
