#!/usr/bin/env python3
"""An answered Stop stays silent; its records and the unanswered-human backstop remain."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import herdr_fake  # noqa: E402
herdr_fake.quiet()  # its prompt events start no background reader

ROOT = Path(os.environ.get('ONE_REPLY_SOURCE_ROOT') or Path(__file__).resolve().parents[1]).resolve()
sys.path.insert(0, str(ROOT / 'bin'))
import obligations as ob
import asked_questions
import outcome_verification
import pr_status
import prompt_hook
import answer_verification as av
import scenario_preconditions as sp
import time
import contextlib
import fcntl
import threading
import orchestrator_log


class OneReply(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        subprocess.run(['git', '-C', str(self.root), 'init', '-q'], check=True)
        self.trace = self.root / 'chat.jsonl'
        self.payload = dict(hook_event_name='Stop', session_id='one-reply', cwd=str(self.root), transcript_path=str(self.trace))
        env = patch.dict(os.environ, AGENT_CONFIG_DB='off', CLAUDE_HAIKU_JUDGE='off', AGENT_MACHINE_HEALTH='off',
                         AGENT_ROLE='orchestrator', AGENT_DELEGATED_WORKER='0', CLAUDE_CODE_ENTRYPOINT='cli',
                         AGENT_PROMPT_STATE=str(self.root/'prompt'), AGENT_OUTCOME_STATE=str(self.root/'outcomes.json'),
                         AGENT_QUIET_CONTEXT_STATE=str(self.root/'quiet-context'),
                         AGENT_OBLIGATION_EVENTS=str(self.root/'events.jsonl'), AGENT_ORCHESTRATOR_LOG=str(self.root/'log.jsonl'),
                         AGENT_STEP_TIMES=str(self.root/'step-times.jsonl'))
        env.start()
        self.addCleanup(env.stop)

    def payload_for(self, answer=None):
        rows = [dict(type='user', sessionId='one-reply', uuid='human-input', origin=dict(kind='human'),
                     timestamp='2026-12-29T08:00:00Z', message=dict(role='user', content='Check this work.'))]
        if answer is not None:
            rows.append(dict(type='assistant', sessionId='one-reply', uuid='answer', timestamp='2026-12-29T08:01:00Z',
                             message=dict(role='assistant', content=answer, stop_reason='end_turn')))
        self.trace.write_text('\n'.join(map(json.dumps, rows)) + '\n')
        return dict(self.payload, **(dict(last_assistant_message=answer) if answer is not None else {}))

    def test_every_former_end_of_turn_text_is_silent_for_every_role(self):
        replies = ['Done.', 'Nothing needed from you.\n' + 'word ' * 150,
                   'Your part: rotate the production key.', "Ready, waiting on your a/b/c answer.",
                   'Merge #2407 with the feature switched off.', '1. Open the browser and buy the plan.',
                   '| PR | State |\n|---|---|\n| #1 | ready |\n| #2 | ready |\n| #3 | ready |',
                   'The connector is blocked; I have not tried another route.',
                   'The job is started in the background.', 'The outcome proof is still missing.',
                   'You can archive this session: everything here is done.']
        for role, worker in (('orchestrator', '0'), ('worker', '1'), ('judge', '1')):
            for answer in replies:
                with self.subTest(role=role, answer=answer[:30]), patch.dict(os.environ, AGENT_ROLE=role, AGENT_DELEGATED_WORKER=worker):
                    payload = self.payload_for(answer)
                    self.assertEqual(ob.hook(payload), '')
                    self.assertEqual(prompt_hook.take_ready('reply-notes', payload), '')
                    self.assertEqual(prompt_hook.take_ready('status-links', payload), '')

    def test_only_an_unanswered_human_input_can_hold_the_turn(self):
        with patch.dict(os.environ, AGENT_ROLE='orchestrator', AGENT_DELEGATED_WORKER='0'):
            payload = self.payload_for()
            self.assertIn('Reply to Simon', ob.hook(payload))
            self.assertEqual(ob.hook(payload), '')
            self.assertEqual(ob.hook(dict(payload, stop_hook_active=True)), '')
            self.assertEqual(ob.hook(self.payload_for('A final answer.')), '')
        self.trace.write_text(json.dumps(dict(type='user', sessionId='one-reply', uuid='peer', origin=dict(kind='peer'),
                              message=dict(content='<hc from="worker">report</hc>'))) + '\n')
        self.assertEqual(ob.hook(self.payload), '')

    def test_questions_promises_outcome_dependencies_and_pr_facts_are_still_captured(self):
        with patch.dict(os.environ, AGENT_ROLE='orchestrator', AGENT_DELEGATED_WORKER='0'), \
             patch.object(ob, 'capture_pr_question') as question, patch.object(ob, 'needs_driver', return_value=True), \
             patch.object(asked_questions, 'note') as asked, patch.object(ob, 'promise_note', return_value='do not print') as promise, \
             patch.object(outcome_verification, 'completion_problem', return_value='do not print') as outcome, \
             patch.object(pr_status, 'record_sent') as facts:
            self.assertEqual(ob.hook(self.payload_for('Done.')), '')
            for writer in (question, asked, promise, outcome, facts):
                writer.assert_called_once()

    def test_a_record_failure_cannot_create_a_second_reply_or_skip_the_other_writers(self):
        with patch.object(ob, 'capture_pr_question', side_effect=OSError('busy')), \
             patch.object(ob, 'promise_note') as promise, patch.object(pr_status, 'record_sent') as facts:
            self.assertEqual(ob.hook(self.payload_for('Done.')), '')
            promise.assert_called_once()
            facts.assert_called_once()

    def test_wiring_has_no_other_visible_stop_check(self):
        settings = json.loads((ROOT/'settings.json').read_text())
        commands = {h['command'] for group in settings['hooks']['Stop'] for h in group['hooks']}
        self.assertEqual(commands, {'$HOME/.agents/bin/obligations.py hook', '$HOME/.agents/bin/machine_allocator.py event',
                                    '$HOME/.agents/bin/connector_fallback.py hook'})


class CodexOrigins(unittest.TestCase):
    """Native Codex provenance applies with and without an intake-time boundary."""
    setUp = OneReply.setUp
    payload_for = OneReply.payload_for

    def test_codex_peer_origins_never_hold_and_typed_inputs_still_hold(self):
        for form in ('event_msg','response_item'):
            for place in ('row','payload'):
                for origin in ('peer','human'):
                    with self.subTest(form=form,place=place,origin=origin):
                        ident=form+'-'+place+'-'+origin
                        native=(dict(type='user_message',message='Inspect the result.',turn_id=ident) if form=='event_msg' else
                                dict(type='message',role='user',id=ident,content=[dict(type='input_text',text='Inspect the result.')]))
                        row=dict(type=form,timestamp='2026-12-29T08:01:00Z',payload=native)
                        (row if place=='row' else native)['origin']=dict(kind=origin)
                        self.trace.write_text(json.dumps(dict(type='session_meta',payload=dict(id='one-reply',source='cli')))+'\n'+json.dumps(row)+'\n')
                        for at in (None,ob._local('2026-12-29T08:02:00Z')):
                            self.assertEqual(bool(ob.unanswered_input(self.payload,at=at)),origin=='human')
                        out=ob.hook(self.payload)
                        self.assertEqual('Reply to Simon' in out,origin=='human')


class RealState(unittest.TestCase):
    """These four are red against main's obligations.hook, with actual ledger/transcript/walk state."""
    setUp = OneReply.setUp
    payload_for = OneReply.payload_for


    def test_finish_claim_with_an_open_human_ask_is_silent(self):
        with patch.dict(os.environ, AGENT_ROLE='orchestrator', AGENT_DELEGATED_WORKER='0'):
            ob.store_add(self.root, dict(t='open', id='work-ask-1', ts=time.time(), source='request', session='one-reply', owner='t9',
                                        item='make the export names agree', next='do it', source_message=dict(session='one-reply', at=time.time()-86400)))
            self.assertEqual(ob.hook(self.payload_for('Everything is finished, nothing needed from you.')), '')

    def test_a_refused_call_in_a_workers_transcript_does_not_hold_stop(self):
        import config_events
        payload=self.payload_for('Done.')
        rows=self.trace.read_text().splitlines()
        call=dict(type='assistant',timestamp='2026-12-29T08:00:30Z',message=dict(content=[dict(type='tool_use',id='refused-1',name='Write',input=dict(file_path='/tmp/result.md'))]))
        refusal=dict(type='user',timestamp='2026-12-29T08:00:31Z',message=dict(content=[dict(type='tool_result',tool_use_id='refused-1',is_error=True,content=config_events.DENIALS[0][0])]))
        self.trace.write_text('\n'.join([rows[0],json.dumps(call),json.dumps(refusal),rows[-1]])+'\n')
        with patch.dict(os.environ, AGENT_ROLE='worker', AGENT_DELEGATED_WORKER='1'):
            self.assertEqual(ob.hook(payload), '')

    def test_a_delivered_walk_step_without_its_briefing_does_not_hold_stop(self):
        table=self.root/'scenario.json'
        table.write_text(json.dumps(dict(wall=dict(briefing=dict(new='paint',today='grey',then='red',look='https://example.com/picture.png',judge='the colour')))))
        sp.begin_walk(self.root,'one-reply',table,'wall')
        answer='**Step 1 of 2**\n- **Do:** paint the wall\n- **Expect:** a red wall\n\nReply `done`.'
        with patch.dict(os.environ, AGENT_ROLE='reviewer', AGENT_DELEGATED_WORKER='0'):
            self.assertEqual(ob.hook(self.payload_for(answer)), '')

    def test_a_reply_with_no_human_part_does_not_hold_stop(self):
        answer='The build is running.\n\n'+'\n'.join('- '+('the cache holds each result for six hours so the next request makes no call '*2) for _ in range(4))
        with patch.dict(os.environ, AGENT_ROLE='orchestrator', AGENT_DELEGATED_WORKER='0'):
            self.assertEqual(ob.hook(self.payload_for(answer)), '')


class NextTurnNotes(unittest.TestCase):
    setUp = OneReply.setUp
    payload_for = OneReply.payload_for

    def capture(self,answer='Your part: rotate the production key.'):
        self.env=patch.dict(os.environ, AGENT_ROLE='orchestrator', AGENT_DELEGATED_WORKER='0', CLAUDE_CODE_ENTRYPOINT='cli')
        self.env.start()
        self.addCleanup(self.env.stop)
        payload=self.payload_for(answer)
        self.assertEqual(ob.hook(payload),'')
        return dict(payload,hook_event_name='UserPromptSubmit',prompt='Go on.')

    def append_read(self,name,**args):
        with self.trace.open('a') as out:
            out.write(json.dumps(dict(type='assistant',message=dict(content=[dict(type='tool_use',id='read-up',name=name,input=args)])))+'\n')

    def test_stop_is_silent_and_next_prompt_carries_each_kind_once(self):
        with patch.object(av,'route_known',return_value=False):
            payload=self.capture('Your part: open the Stripe console and check the key setting yourself.')
            # Repeat the same Stop cannot make a second record for the same final.
            self.assertEqual(ob.hook(dict(payload,hook_event_name='Stop')),'')
            note=av.take_notes(payload)
            self.assertEqual(len(note.splitlines()),2)
            self.assertIn('open the Stripe console',note)
            self.assertIn(av.NOTE_END,note)
            self.assertEqual(av.take_notes(payload),'')
        rows=[json.loads(s) for s in (self.root/'log.jsonl').read_text().splitlines()]
        self.assertEqual(sum(r.get('lines',0) for r in rows if r.get('t')=='answer-note'),2)

    def test_another_agents_wake_carries_the_note_without_starting_a_turn(self):
        payload=self.capture()
        payload['prompt']='<hc from="peer">The job finished.</hc>'
        self.assertIn('no read stood behind it',av.take_notes(payload))
        self.assertEqual(av.take_notes(payload),'')

    def test_a_later_read_of_the_same_thing_spends_the_note_unsaid(self):
        payload=self.capture()
        self.append_read('Read',file_path='/tmp/production-key.md')
        self.assertEqual(av.take_notes(payload),'')
        self.assertEqual(av.take_notes(payload),'')

    def test_an_unrelated_read_does_not_spend_the_note(self):
        payload=self.capture()
        self.append_read('Read',file_path='/tmp/unrelated-report.md')
        self.assertIn('no read stood behind it',av.take_notes(payload))

    def test_vendor_docs_read_spends_the_vendor_note_unsaid(self):
        with patch.object(av,'route_known',return_value=False):
            payload=self.capture('Your part: open the Stripe console yourself.')
            self.append_read('WebFetch',url='https://docs.stripe.com/keys',prompt='Stripe key settings')
            self.assertEqual(av.take_notes(payload),'')

    def test_worker_judge_and_job_have_no_notes_and_judge_runs_no_writer(self):
        payload=self.payload_for('Your part: rotate the production key.')
        for role,worker,entry in (('worker','1','cli'),('judge','0','cli'),('orchestrator','0','sdk-cli')):
            with self.subTest(role=role,entry=entry), patch.dict(os.environ,AGENT_ROLE=role,AGENT_DELEGATED_WORKER=worker,CLAUDE_CODE_ENTRYPOINT=entry):
                self.assertEqual(ob.hook(payload),'')
                self.assertEqual(av.take_notes(dict(payload,hook_event_name='UserPromptSubmit')),'')
        with patch.dict(os.environ,AGENT_ROLE='judge'), patch.object(ob,'_root',side_effect=AssertionError('judge reached a record writer')):
            self.assertEqual(ob.hook(payload),'')

    def test_old_notes_drop_and_a_finder_failure_is_journalled_silently(self):
        payload=self.capture()
        from prompt_hook import _directory
        store=_directory('answer-notes',payload)/'notes.json'
        state=json.loads(store.read_text())
        store.write_text(json.dumps(dict(state,at=time.time()-86401)))
        self.assertEqual(av.take_notes(payload),'')
        payload=self.payload_for('Your part: read the export total.')
        with patch.object(av,'findings',side_effect=ValueError('unreadable finder')):
            self.assertEqual(ob.hook(payload),'')
        self.assertIn('answer-note-error',(self.root/'log.jsonl').read_text())

    def test_a_store_failure_is_silent_and_the_note_store_is_private(self):
        payload=self.capture()
        from prompt_hook import _directory
        store=_directory('answer-notes',payload)/'notes.json'
        self.assertEqual(store.stat().st_mode & 0o777,0o600)
        payload=self.payload_for('Your part: rotate the export signing key.')
        import atomic_file
        with patch.object(atomic_file,'write_text',side_effect=OSError('disk unavailable')):
            self.assertEqual(ob.hook(payload),'')
        self.assertIn('answer-note-error',(self.root/'log.jsonl').read_text())

    def test_codex_transcripts_create_and_deliver_no_note(self):
        said='Your part: rotate the production key.'
        self.trace.write_text(json.dumps(dict(type='session_meta',payload=dict(id='one-reply',source='cli')))+'\n'+
                              json.dumps(dict(type='event_msg',payload=dict(type='user_message',message='Check the result.')))+'\n')
        payload=dict(self.payload,last_assistant_message=said)
        with patch.object(av,'findings',side_effect=AssertionError('a Codex transcript reached the Claude finder')) as finder, \
             patch('agent_door.reader',return_value='person') as audience:
            self.assertIsNone(av.capture_notes(said,payload))
            self.assertEqual(av.take_notes(dict(payload,hook_event_name='UserPromptSubmit')),'')
            finder.assert_not_called()
            audience.assert_not_called()
        self.assertFalse((prompt_hook._directory('answer-notes',payload,create=False)/'notes.json').exists())

    def test_a_lost_delivery_count_does_not_lose_the_taken_note(self):
        payload=self.capture()
        with patch.object(orchestrator_log,'signal',side_effect=RuntimeError('count unavailable')):
            self.assertIn('no read stood behind it',av.take_notes(payload))
        self.assertEqual(av.take_notes(payload),'')


class JournalBudget(unittest.TestCase):
    setUp = OneReply.setUp
    payload_for = OneReply.payload_for

    @contextlib.contextmanager
    def held_journal(self):
        path=self.root/'log.jsonl'
        with path.open('a+') as held:
            fcntl.flock(held,fcntl.LOCK_EX)
            release=threading.Timer(1.2,lambda:fcntl.flock(held,fcntl.LOCK_UN))
            release.start()  # a broken budget fails under a bound instead of hanging the runner
            try:
                yield
            finally:
                release.cancel()
                release.join()
                fcntl.flock(held,fcntl.LOCK_UN)

    def test_stop_shares_one_lock_budget_and_keeps_every_other_writer(self):
        markers=[]
        def writer(name):
            def run(*args,**kwargs):
                orchestrator_log.signal('budget-fixture',producer=name)
                markers.append(name)
            return run
        payload=self.payload_for('Done.')
        with patch.object(orchestrator_log,'LOCK_WAIT',None), self.held_journal(), \
             patch.object(ob,'capture_pr_question',side_effect=writer('questions')), patch.object(ob,'needs_driver',return_value=True), \
             patch.object(asked_questions,'note',side_effect=writer('asked')), patch.object(ob,'promise_note',side_effect=writer('promises')), \
             patch.object(outcome_verification,'completion_problem',side_effect=writer('outcomes')), \
             patch.object(pr_status,'record_sent',side_effect=writer('facts')):
            started=time.monotonic()
            self.assertEqual(ob.hook(payload),'')
            self.assertLess(time.monotonic()-started,1.0)
            self.assertEqual(markers,['questions','asked','promises','outcomes','facts'])

    def test_prompt_shares_the_budget_and_keeps_notes_and_all_producer_text(self):
        import kpi,finish_time,decision_owner,reply_shape,rules_reread
        payload=self.payload_for('Your part: rotate the production key.')
        self.assertEqual(ob.hook(payload),'')
        prompt=dict(payload,hook_event_name='UserPromptSubmit',prompt='Continue.')
        handlers=[dict(command='fixture-producer-'+str(n),foreground=True) for n in range(5)]
        def produce(handler,*args):
            orchestrator_log.signal('budget-fixture',producer=handler['command'])
            return handler['command']
        with patch.object(orchestrator_log,'LOCK_WAIT',None), self.held_journal(), \
             patch.object(prompt_hook,'catalog',return_value=handlers), patch.object(prompt_hook,'_invoke',side_effect=produce), \
             patch.object(prompt_hook,'deferred_context',return_value=''), patch.object(prompt_hook,'take_ready',return_value=''), \
             patch.object(kpi,'first_prompt_line',return_value=''), patch.object(finish_time,'priority_line',return_value=''), \
             patch.object(decision_owner,'arrival',return_value=''), patch.object(reply_shape,'context_for',return_value=''), \
             patch.object(rules_reread,'event',return_value=''):
            started=time.monotonic()
            context=json.loads(prompt_hook.dispatch(prompt))['hookSpecificOutput']['additionalContext']
            self.assertLess(time.monotonic()-started,1.0)
            self.assertIn('no read stood behind it',context)
            for handler in handlers:
                self.assertIn(handler['command'],context)
        self.assertEqual(av.take_notes(prompt),'')


if __name__ == '__main__':
    unittest.main()
