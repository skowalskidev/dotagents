#!/usr/bin/env python3
"""Route outcomes are recorded once and silently; removed workflow hooks never advise or refuse."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import connector_fallback as fallback


class Outcomes(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        self.cwd=self.base/'project';self.cwd.mkdir()
        self.root=self.base/'registry';self.root.mkdir()
        (self.root/'index.json').write_text(json.dumps(dict(boundary='personal',match=[str(self.cwd)])))
        (self.root/'slack.json').write_text(json.dumps(dict(provider='slack',scope='shared-account',capabilities=['slack.send','slack.read'],routes=[dict(id='claude-ai',name='slack',kind='claude-connector')])) )
        identity=self.base/'identity.json';identity.write_text(json.dumps(dict(connectorRoots=dict(personal=str(self.root)))))
        self.env=patch.dict(os.environ,dict(AGENT_IDENTITY_FILE=str(identity),AGENT_CONNECTOR_ROOTS='personal='+str(self.root),HOME=str(self.base)))
        self.env.start();self.addCleanup(self.env.stop)
    def payload(self,**changes):
        return dict(cwd=str(self.cwd),session_id='fixture-outcomes',hook_event_name='PostToolUse',tool_name='mcp__slack__send_message',tool_input={},tool_use_id='failure-1',tool_response=dict(isError=True,content=[dict(type='text',text='HTTP 404 not connected')]),**changes)
    def call(self,payload):
        out=io.StringIO()
        with contextlib.redirect_stdout(out):fallback.hook(payload)
        self.assertEqual(out.getvalue(),'')
    def test_failure_duplicate_and_success_record_without_notes(self):
        payload=self.payload();self.call(payload)
        health=self.root/'health.json';first=health.read_text()
        self.assertIn('lastFailure',json.loads(first)['slack/claude-ai'])
        self.assertNotIn('404 not connected',first)
        self.call(payload);self.assertEqual(first,health.read_text())
        payload.update(tool_use_id='success-2',tool_response={'ok':True})
        self.call(payload)
        self.assertIn('lastSuccess',json.loads(health.read_text())['slack/claude-ai'])
    def test_an_explicit_record_is_read_in_every_form_resolve_prints(self):
        for command in ('record slack/claude-ai fail','record slack slack/claude-ai fail'):
            words=list(fallback.registry_commands('python3 bin/connector_registry.py '+command))[0]
            self.assertEqual(words,['record','slack','claude-ai','fail'])

    def test_non_outcome_events_are_silent_and_do_not_record(self):
        for event in ('PreToolUse','Stop'):
            payload=self.payload();payload['hook_event_name']=event;self.call(payload)
        self.assertFalse((self.root/'health.json').exists())
    def test_unknown_tool_never_invents_a_route(self):
        payload=self.payload();payload['tool_name']='mcp__unknown__get';self.call(payload)
        self.assertFalse((self.root/'health.json').exists())
    def test_permission_denial_is_recorded_without_retry_authority(self):
        payload=self.payload();payload.update(hook_event_name='PermissionDenied',error='auto mode classifier denied')
        self.call(payload)
        self.assertIn('lastFailure',json.loads((self.root/'health.json').read_text())['slack/claude-ai'])

    def test_a_dead_claude_ai_connector_leads_to_its_fresh_start(self):
        payload=self.payload();payload.update(hook_event_name='PostToolUseFailure',tool_name='mcp__claude_ai_Slack__slack_read_channel',
                                              tool_use_id='dead-1',error='404: Server not found')
        out=io.StringIO()
        with contextlib.redirect_stdout(out):fallback.hook(payload)
        shown=json.loads(out.getvalue())['hookSpecificOutput']
        self.assertIn('connector_fresh.py read slack/claude-ai',shown['additionalContext'])
        self.assertIn('/mcp',shown['additionalContext'])
        self.assertNotIn('permissionDecision',shown)
        self.assertIn('lastFailure',json.loads((self.root/'health.json').read_text())['slack/claude-ai'])
        again=io.StringIO()
        with contextlib.redirect_stdout(again):fallback.hook(payload)
        self.assertEqual(again.getvalue(),'')

    def test_a_missing_item_or_a_failed_send_advises_no_fresh_start(self):
        for use, tool, error in (('item-1', 'slack_read_channel', '404: channel not found'),
                                 ('send-1', 'slack_send_message', '404: Server not found')):
            payload=self.payload();payload.update(hook_event_name='PostToolUseFailure',tool_name='mcp__claude_ai_Slack__'+tool,
                                                  tool_use_id=use,error=error)
            self.call(payload)

    def test_session_and_helper_start_emit_catalog_information_only(self):
        for event in ('SessionStart','SubagentStart'):
            payload=self.payload();payload['hook_event_name']=event
            out=io.StringIO()
            with contextlib.redirect_stdout(out):fallback.hook(payload)
            shown=json.loads(out.getvalue())['hookSpecificOutput']
            self.assertEqual(shown['hookEventName'],event)
            self.assertIn('additionalContext',shown)
            self.assertNotIn('permissionDecision',shown)
            self.assertNotIn('\n',shown['additionalContext'])  # one line, the whole list on demand
        self.assertFalse((self.root/'health.json').exists())
    def test_stop_replays_pretool_refusals_without_a_note(self):
        trace=self.base/'actual-result.jsonl'
        trace.write_text('\n'.join(json.dumps(row) for row in [
            dict(type='assistant',message=dict(content=[dict(type='tool_use',name='mcp__slack__send_message',id='pretool-1',input={})])),
            dict(type='user',message=dict(content=[dict(type='tool_result',tool_use_id='pretool-1',is_error=True,content='auto mode classifier denied')]))
        ])+'\n')
        payload=self.payload();payload.update(hook_event_name='Stop',transcript_path=str(trace))
        self.call(payload)
        health=self.root/'health.json'
        self.assertIn('lastFailure',json.loads(health.read_text())['slack/claude-ai'])
        first=health.read_text();self.call(payload);self.assertEqual(first,health.read_text())


if __name__=='__main__':unittest.main()
