#!/usr/bin/env python3
"""Retained callbacks record ownership and messages without becoming workflow guards."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE=Path(__file__).resolve().parent
import agent_roles
import agent_door
import config_branches
import obligations
import prompt_hook
import quiet_reports
import worker_liveness


class Callbacks(unittest.TestCase):
    def test_heartbeat_failure_is_logged_and_cannot_skip_the_unanswered_human_hold(self):
        payload=dict(hook_event_name='Stop',session_id='fixture',cwd='/fixture')
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ,{'AGENT_DELEGATED_WORKER':''}))
            heartbeat=stack.enter_context(patch.object(config_branches,'heartbeat',side_effect=RuntimeError('fixture')))
            import config_events
            journal=stack.enter_context(patch.object(config_events,'record_hook_error'))
            for name,value in (('capture_pr_question',None),('needs_driver',False),('promise_note',None),('unanswered_input','fixture-human'),('quiet_context','fresh')):
                stack.enter_context(patch.object(obligations,name,return_value=value))
            import outcome_verification
            import pr_status
            stack.enter_context(patch.object(outcome_verification,'completion_problem'))
            stack.enter_context(patch.object(pr_status,'record_sent'))
            feedback=stack.enter_context(patch.object(prompt_hook,'stop_feedback',return_value='unanswered human hold'))
            self.assertEqual(obligations.hook(payload),'unanswered human hold')
            heartbeat.assert_called_once()
            journal.assert_called_once()
            self.assertEqual(journal.call_args.args[0],'bin/obligations.py')
            self.assertIsInstance(journal.call_args.args[1],RuntimeError)
            feedback.assert_called_once()

    def test_delegated_workers_do_not_refresh_branch_ownership(self):
        with patch.dict(os.environ,{'AGENT_DELEGATED_WORKER':'1'}), patch.object(config_branches,'heartbeat') as heartbeat:
            for event in ('UserPromptSubmit','Stop'):
                obligations.config_branch_heartbeat(dict(hook_event_name=event,session_id='fixture'))
            heartbeat.assert_not_called()

    def test_producer_errors_fail_open_with_journal(self):
        with tempfile.TemporaryDirectory() as folder:
            env={**os.environ,'HOME':folder,'AGENT_HOME':folder,'CONFIG_EVENTS_HOME':str(Path(folder)/'events')}
            for script,arg in (('agent_roles.py','role-hook'),('connector_fallback.py','hook'),('config_branches.py','hook')):
                result=subprocess.run([sys.executable,str(HERE/script),arg],input='not json',text=True,capture_output=True,env=env,timeout=15)
                self.assertEqual((result.returncode,result.stdout,result.stderr),(0,'',''),script)
            rows=[json.loads(line) for path in (Path(folder)/'events').glob('events-*.jsonl') for line in path.read_text().splitlines()]
            self.assertEqual({r['component'] for r in rows},{'bin/agent_roles.py','bin/connector_fallback.py','bin/config_branches.py'})
            self.assertEqual({r['reason'] for r in rows},{'JSONDecodeError'})

    def test_role_helper_failure_is_also_logged_and_silent(self):
        with tempfile.TemporaryDirectory() as folder:
            state=Path(folder)/'not-a-directory';state.write_text('fixture')
            roles=json.loads((HERE.parent/'contracts/agent_roles.json').read_text())['roles']
            skill=next(r['skill'] for r in roles if r['role']=='orchestrator')
            payload=dict(hook_event_name='UserPromptSubmit',session_id='fixture',prompt='/sk:'+skill)
            env={**os.environ,'HOME':folder,'AGENT_ROLE_STATE_DIR':str(state),'AGENT_DELEGATED_WORKER':'','CONFIG_EVENTS_HOME':str(Path(folder)/'events')}
            result=subprocess.run([sys.executable,str(HERE/'agent_roles.py'),'role-hook'],input=json.dumps(payload),text=True,capture_output=True,env=env,timeout=15)
            self.assertEqual((result.returncode,result.stdout,result.stderr),(0,'',''))
            self.assertTrue(list((Path(folder)/'events').glob('events-*.jsonl')))

    def test_native_sendmessage_counts_and_settles_only_with_receipt(self):
        fleet=dict(tops={'top'},terms={'top':dict(name='lead-name')})
        payload=dict(hook_event_name='PostToolUse',tool_name='SendMessage',tool_input=dict(to='lead-name',message='complete unlabelled report'),tool_response=dict(success=True,message='Resuming agent fixture-agent',resumedAgentId='fixture-agent',pin=dict(summary='fixture receipt')))
        with patch.dict(os.environ,{'HC_TERMINAL_ID':'fixture-worker'}), patch.object(agent_roles,'role_of',return_value=agent_roles.SUB), patch.object(agent_roles,'seats',return_value=fleet), patch.object(agent_door,'check') as counted, patch.object(quiet_reports,'settle',return_value='must never be printed') as settled, patch.object(quiet_reports,'refusal',side_effect=AssertionError('removed label gate called')), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(worker_liveness.send_hook(payload),'')
            counted.assert_called_once_with('top','complete unlabelled report')
            self.assertTrue(settled.call_args.kwargs['proved'])
            payload['tool_response']='unknown response'
            self.assertEqual(worker_liveness.send_hook(payload),'')
            self.assertFalse(settled.call_args.kwargs['proved'])
            self.assertEqual(output.getvalue(),'')

    def test_automatic_claim_and_refused_landing_reach_the_builder(self):
        spec=importlib.util.spec_from_file_location('branch_fixtures',HERE/'config_branches.test.py')
        fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
        with tempfile.TemporaryDirectory() as folder:
            config=fixture.make_repo(folder)
            fixture.draft(config,'silent-owned')
            payload=dict(hook_event_name='PostToolUse',session_id='owner',tool_name='Bash',tool_input=dict(command='git worktree add /fixture/draft -b config-update/silent-owned origin/main'))
            with patch.dict(os.environ,{'AGENT_HOME':str(config),'AGENT_DELEGATED_WORKER':''}), contextlib.redirect_stdout(io.StringIO()) as output:
                config_branches.hook(payload)
                self.assertEqual(config_branches.load(config,'config-update/silent-owned')['session'],'owner')
                self.assertEqual(output.getvalue(),'')
                config_branches.block(config,'config-update/silent-owned','owner','fixture check refused the landing',by='marshal')
                prompt=dict(hook_event_name='UserPromptSubmit',session_id='owner',cwd=str(config),prompt='continue')
                import outcome_verification
                from types import SimpleNamespace
                before=config_branches.load(config,'config-update/silent-owned')['heartbeat']
                fake=SimpleNamespace(rows=[],inbox_missed=[],root=config,sid='owner')
                with contextlib.ExitStack() as stack:
                    for name,value in (('capture_prior_pr_question',None),('needs_driver',False),('reconcile_replies',None),('take_in',None),('settle_parts',None),('capture_subagent_asks',None),('settle_pr_question',False),('latest_final',None),('handed_rows',[]),('perhaps_note',[]),('pending_context',''),('_ledger_text','')):
                        stack.enter_context(patch.object(obligations,name,return_value=value))
                    stack.enter_context(patch.object(outcome_verification,'scan'))
                    stack.enter_context(patch.object(outcome_verification,'pending_context',return_value=[]))
                    stack.enter_context(patch.object(obligations,'ObligationSnapshot',return_value=fake))
                    stack.enter_context(patch.object(obligations.record_sync,'old',return_value=''))
                    stack.enter_context(patch.object(obligations,'quiet_context',side_effect=lambda root,sid,kind,findings:'\n'.join(text for _,text in findings)))
                    result=obligations.prompt_context(prompt)
                shown=json.loads(result)['hookSpecificOutput']['additionalContext']
                self.assertIn('config-update/silent-owned',shown)
                self.assertIn('fixture check refused the landing',shown)
                self.assertNotIn('permissionDecision',result)
                self.assertGreater(config_branches.load(config,'config-update/silent-owned')['heartbeat'],before)


if __name__=='__main__':
    unittest.main()
