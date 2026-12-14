#!/usr/bin/env python3
"""Offline incident replays: observed progress, dispatch and session isolation."""
import argparse
import ast
import contextlib
import datetime as dt
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import worker_liveness as wl
import obligations as ob
import scheduled_tasks as st
import worker_launch as launch
# The liveness suite runs on system Python 3.9; the native adapter requires Python 3.11.
# Load the pure environment function from its owner without importing native TOML support.
source = Path(__file__).with_name('agent_runtime.py')
node = next((n for n in ast.parse(source.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == 'worker_environment'), None)
namespace = {'os': os}
if node:
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), 'exec'), namespace)
worker_environment = namespace.get('worker_environment', lambda *a, **kw: {})


class Progress(unittest.TestCase):
    def setUp(self):
        admission = patch.object(launch, 'update_admission', return_value=contextlib.nullcontext(True))
        admission.start()
        self.addCleanup(admission.stop)  # hc/ssh are fixtures; real locks live in herdr_update.test.py
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.environment = patch.dict(os.environ, {'AGENT_DELEGATED_WORKER':'0', 'AGENT_MODEL_PROVIDER':'anthropic','HC_TERMINAL_ID':'t1',
                                                 'AGENT_MACHINE_HEALTH':'off'})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        # Main now persists Stop attempts before observation. Keep these incident replays offline.
        self.stop_mark = patch.object(ob, '_stop_mark', return_value=self.root / 'stop.json')
        self.stop_mark.start()
        self.addCleanup(self.stop_mark.stop)
        self.term = dict(address='box/t7', name='walk', agent='codex', state='live', status='working', turn=12)

    def human_snapshot(self):
        from types import SimpleNamespace
        row = dict(id='h1', owner='simon', session='s1', source='handoff', status='simon',
                   item='review PR', pr='101', next='merge #101', since=1)
        return SimpleNamespace(root=self.root, sid='s1', rows=[row], now=100, tasks=[],
                               terminal='t1', terms=[], transcript='', refused=[])

    def test_human_delivery_receipt_survives_quiet_turn_and_resets(self):
        snap = self.human_snapshot()
        self.assertEqual(ob.continuation_gate(snap, 'Action needed: merge #101'), '')
        for _ in range(5):
            self.assertEqual(ob.continuation_gate(snap, 'Unchanged.'), '')
        self.assertEqual(ob.stop_miss_notice('s1'), '')
        snap.rows[0]['next'] = 'walk the changed #101 head'
        self.assertIn('h1', ob.continuation_gate(snap, 'Unchanged.'))
        self.assertEqual(ob.continuation_gate(snap, 'Action needed: walk #101'), '')
        ob.reset_human_delivery(self.root, 's1', 'okay', [])
        self.assertEqual(ob.continuation_gate(snap, 'Unchanged.'),'')

    def test_named_reply_delivers_human_item_and_background_keeps_receipt(self):
        snap = self.human_snapshot()
        self.assertEqual(ob.continuation_gate(snap, 'Action needed: reply merge 101'), '')
        for prompt in ('<hc from="t9">PASS #101</hc>', st.wake_prompt('s1')):
            ob.reset_human_delivery(self.root, 's1', prompt, [])
            self.assertEqual(ob.continuation_gate(snap, 'Unchanged.'), '')

    def test_recorded_future_eta_admits_local_busy_and_present_remote_owner(self):
        now=dt.datetime(2026,12,14,17).astimezone().timestamp()
        for owner,address,screen in [('t12b','t12b','Working (2s · esc to interrupt)'),
                                      ('t85','remote/t85','❯\n  ⏵⏵ auto mode on · 1 shell · esc to interrupt')]:
            snap=self.human_snapshot();snap.now=now
            snap.rows[0].update(owner=owner,next='complete work',reason='owner waits for CI, ETA 18:45',since=now-60)
            snap.terms=[dict(address=address,agent='claude-code',state='live',status='working',turn=1)]
            snap.worker_status=lambda _:wl.inspect_terminal(snap.terms[0],screen)
            snap.busy=lambda _:snap.worker_status(owner)['verdict']=='RUNNING'
            self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')

    def test_named_eta_survives_background_turn_until_expiry(self):
        snap=self.human_snapshot();snap.now=dt.datetime(2026,12,14,17).astimezone().timestamp()
        snap.rows[0].update(owner='t9',next='finish work',since=snap.now)
        snap.terms=[dict(address='remote/t9',agent='claude-code',state='live',status='working',turn=1)]
        snap.worker_status=lambda _:dict(verdict='RUNNING');snap.busy=lambda _:True
        self.assertEqual(ob.continuation_gate(snap,'h1 ETA 18:45'),'')
        snap.turn_id='later';snap.now+=60
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        snap.turn_id='expired';snap.now+=7200
        self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))

    def test_identical_block_preserves_progress_time_and_human_receipt(self):
        ob.store_add(self.root,dict(t='open',id='human',source='promise',owner='simon',session='s1',item='decide',next='approve',ts=1))
        for ts in (2,3):
            ob.store_add(self.root,dict(t='block',id='human',owner='simon',session='s1',reason='same ask',ts=ts))
        rows,_=ob.collect(self.root,'','s1',now=5,complete=True,include_old=True,facts={})
        self.assertEqual(rows[0]['since'],2)
        snap=self.human_snapshot();snap.rows=rows
        self.assertEqual(ob.continuation_gate(snap,'Action needed: approve human'),'')
        snap.rows[0]['since']=99;snap.rows[0]['status']='overdue';snap.turn_id='next'
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')

    def test_block_updates_owner_and_next_and_migrates_prior_human_receipt(self):
        import hashlib
        ob.store_add(self.root,dict(t='open',id='human',source='promise',owner='t9',session='s1',item='decide',next='old step',ts=1))
        for ts in (2,3):
            ob.store_add(self.root,dict(t='block',id='human',owner='simon',session='s1',reason='same ask',ts=ts))
        rows,_=ob.collect(self.root,'','s1',now=5,complete=True,include_old=True,facts={})
        row=rows[0];self.assertEqual((row['owner'],row['next'],row['since']),('simon','same ask',2))
        legacy=[str(self.root.resolve()),'human','decide','old step','simon',row.get('pr'),row.get('head'),3,'same ask',row.get('state'),row.get('status')]
        (self.root/'stop.simon.json').write_text(json.dumps({'human':hashlib.sha256(json.dumps(legacy).encode()).hexdigest()}))
        snap=self.human_snapshot();snap.rows=rows
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        snap.rows[0]['next']='a different approval'
        self.assertIn('human',ob.continuation_gate(snap,'Unchanged.'))

    def test_unchanged_findings_stay_quiet_on_later_turns(self):
        snap=self.human_snapshot();snap.turn_id='one'
        self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))
        for turn in ('two','three','four'):
            snap.turn_id=turn
            self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        snap.rows[0]['next']='new human-only step'
        self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))
        for n in range(5):
            snap.rows[0]['next']='another step '+str(n)
            self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')

    def test_existing_unchanged_guidance_migrates_without_a_fresh_visible_dump(self):
        snap=self.human_snapshot();snap.turn_id='new'
        (self.root/'stop.seen.json').write_text(json.dumps(dict(turn='old',items={'h1':'prior-format'},observed={'h1':'prior-format'},row_ids=['h1'])))
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        snap.rows.append(dict(snap.rows[0],id='h2',item='new approval'))
        self.assertIn('h2',ob.continuation_gate(snap,'Unchanged.'))

    def test_native_unobserved_continuation_cannot_rearm_delivered_worker_guidance(self):
        snap=self.human_snapshot();snap.turn_id='first'
        snap.rows[0].update(owner='t9',next='waiting on a worker',reason='ETA 00:01',since=1)
        term=dict(address='remote/t9',agent='codex',state='live',status='idle',turn=1)
        snap.terms=[term];snap.worker_status=lambda _:dict(verdict='STALLED');snap.busy=lambda _:False
        self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))
        for n in range(3):
            snap.terms=None;snap.stop_hook_active=True
            self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
            snap.turn_id='next'+str(n);snap.stop_hook_active=False;snap.terms=[term]
            self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')



    def test_worker_reconcile_status_is_not_a_new_obligation(self):
        text='## 2026-12-14T00:01:00Z · reconcile\n<!-- session: s1 -->\n- t12g browser update -> open: browser test running | owner: t12g\n'
        rows,_=ob.collect(self.root,text,'s1',include_old=True,complete=True,facts={})
        self.assertEqual(rows,[])
        text=('## 2026-12-14T00:00:00Z · ask · session s1\n\n```text\nFix browser capture before setup completes\n```\n'+
              text.replace('t12g browser update','Fix browser capture before setup completes'))
        rows,_=ob.collect(self.root,text,'s1',include_old=True,complete=True,facts={})
        self.assertEqual(rows,[])  # A recorded verdict already accounts for this typed ask.
        pending=text.split('## 2026-12-14T00:01:00Z')[0]
        rows,_=ob.collect(self.root,pending,'s1',include_old=True,complete=True,facts={})
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['source'],'ask')



    def test_reconcile_projects_existing_id_without_duplicate(self):
        ob.store_add(self.root, dict(t='open', id='p123abc', owner='simon', source='promise',
                                     item='one click link', next='approve the link', session='s1'))
        ledger = ('## 2026-12-14T00:00:00Z · reconcile\n<!-- session: s1 -->\n'
                  '- one click link p123abc -> blocked: Simon approves | owner: simon\n')
        with patch.dict(os.environ, OBLIGATIONS_PR_STATES='{}', OBLIGATIONS_LIVE='[]'):
            rows, _ = ob.collect(self.root, ledger, 's1', include_old=True, complete=True, facts={})
        self.assertEqual([r['id'] for r in rows], ['p123abc'])
        # A human blocker without an existing id remains a real obligation.
        rows, _ = ob.collect(self.root, ledger.replace('p123abc', 'unique'), 's1', include_old=True,
                             complete=True, facts={})
        self.assertEqual(len(rows), 2)

    def test_reconcile_status_aliases_reuse_existing_human_items(self):
        for ident, item in [('p1','seven PRs conflicting again main abcdef12 added quiz migration'),
                            ('p2',"Timesheet note one click link checkout on link doesn't work")]:
            ob.store_add(self.root,dict(t='open',id=ident,source='promise',owner='simon',session='s1',
                                        item=item,next='Simon chooses'))
        ledger=('## 2026-12-14T00:00:00Z · reconcile\n<!-- session: s1 -->\n'
                '- main abcdef12 quiz migration -> blocked: Simon merges | owner: simon\n'
                "- one click link checkout on link doesn't work -> blocked: Simon chooses | owner: simon\n")
        rows,_=ob.collect(self.root,ledger,'s1',complete=True,include_old=True,facts={})
        self.assertEqual([r['id'] for r in rows], ['p1','p2'])
        ob.store_add(self.root,dict(t='close',id='p2',session='s1',evidence='resolved'))
        self.assertEqual([r['id'] for r in ob.collect(self.root,ledger,'s1',complete=True,include_old=True,facts={})[0]],['p1'])

    def test_worker_reports_share_pr_step_without_losing_followup(self):
        for ident, sender in [('h1','t7'), ('h2','t8')]:
            ob.store_add(self.root, dict(t='open', id=ident, source='handoff', owner='simon', session='s1',
                                         item=sender+' gate PASS #101', pr='101', next='merge #101', **{'from':sender}))
        ob.store_add(self.root, dict(t='open', id='p1', source='promise', owner='simon', session='s1',
                                     item='smoke #101 after deploy', pr='101', next='approve production smoke'))
        rows, _ = ob.collect(self.root, '', 's1', include_old=True, complete=True, facts={})
        self.assertEqual(len([r for r in rows if r['source']=='handoff']), 1)
        self.assertIn('p1', [r['id'] for r in rows])

    def test_completed_native_receipt_does_not_need_another_turn(self):
        receipt = dict(started=True, status='done')
        self.assertEqual(wl.send_receipt({'stdout':json.dumps(receipt)}), receipt)
        with patch.object(wl, 'hc_json', side_effect=AssertionError('completed receipt needs no polling')):
            self.assertTrue(wl.confirm_send('box/t7', 'finish', before=12, already_sent=True,
                                           observe_only=True, receipt=receipt)['delivered'])
        self.assertIsNone(wl.send_receipt(dict(started=True, status='working')))
        self.assertIsNone(wl.send_receipt(dict(receipt, error='failed')))

    def test_self_scheduled_work_needs_no_second_wake_but_overdue_does(self):
        at = dt.datetime(2026,12,14,12)
        with patch.object(st, 'now', return_value=at):
            st.on_create(self.root, dict(session_id='s1', tool_input=dict(cron='0 13 * * *',
                         prompt='check deployment', recurring=False), tool_response={'id':'job1'}))
            st.on_list(self.root, dict(session_id='s1', tool_response=[{'id':'job1'}]))
            row = dict(id='task-job1', source='scheduled', owner='t1', status='waiting',session='s1')
            self.assertEqual(st.session_wake(self.root, 's1', [row]), '')
        with patch.object(st, 'now', return_value=at.replace(hour=14)):
            self.assertIn('CronCreate',st.session_wake(self.root, 's1', [row]))
        with patch.object(st, 'now', return_value=at):
            st.on_list(self.root, dict(session_id='s1',tool_response=[]))
            self.assertIn('CronCreate',st.session_wake(self.root,'s1',[row]))

    def test_unchanged_wake_is_skipped_but_changes_and_uncovered_work_are_not(self):
        snap = self.human_snapshot()
        task = dict(session='s1',status='pending',job_id='wake',recurring=True,prompt=st.wake_prompt('s1'))
        snap.tasks = [(task,'pending',None)]
        snap.prs = {'101':dict(state='OPEN',headRefOid='abcdef1')}
        self.assertFalse(ob.quiet_session_wake(snap, task['prompt']))
        self.assertTrue(ob.quiet_session_wake(snap, task['prompt']))
        snap.prs['101']['headRefOid']='abcdef2'
        self.assertFalse(ob.quiet_session_wake(snap, task['prompt']))
        self.assertTrue(ob.quiet_session_wake(snap, task['prompt']))
        snap.terms=[dict(address='t9',turn=7,status='done')]
        self.assertFalse(ob.quiet_session_wake(snap, task['prompt']))
        snap.rows[0].update(owner='orchestrator',next='finish it')
        self.assertFalse(ob.quiet_session_wake(snap, task['prompt']))
        self.assertFalse(ob.quiet_session_wake(snap, 'Simon asks a question'))

    def test_report_folds_into_pr_merge_step(self):
        ob.store_add(self.root, dict(t='open',id='merge',source='promise',owner='simon',session='s1',
                                     item='merge #101',next='merge #101',pr='101'))
        ob.store_add(self.root, dict(t='open',id='h1',source='handoff',owner='t1',session='s1',
                                     item='gate PASS #101',next='review #101',pr='101'))
        rows,_=ob.collect(self.root,'','s1',complete=True,include_old=True,facts={})
        self.assertEqual([r['id'] for r in rows], ['merge'])

    def test_later_block_cannot_revive_superseded_pr_report(self):
        for ident in ('old','latest'):
            ob.store_add(self.root,dict(t='open',id=ident,source='handoff',owner='t1',session='s1',
                                       item='gate PASS #101',next='review #101',pr='101'))
        ob.store_add(self.root,dict(t='block',id='old',owner='simon',session='s1',reason='await reply'))
        rows,_=ob.collect(self.root,'','s1',complete=True,include_old=True,facts={})
        self.assertEqual([r['id'] for r in rows],['latest'])

    def test_migration_batch_rule_stops_main_churn_remerge(self):
        source = Path(__file__).resolve().parents[1] / 'references/git-pr-deploy.md'
        rule = source.read_text().split('NUMBER: one base merge per PR per merge prep.',1)[1].split('### Refresh',1)[0]
        for phrase in ('one completed remerge pass','merge in order now','until Simon merges',
                       'explicitly requests another pass','without claiming the old heads still merge cleanly'):
            self.assertIn(phrase,rule)

    def test_stop_after_prior_refusals_clears_stale_kpi_notice(self):
        snap=self.human_snapshot()
        with patch.object(ob,'event') as log:
            self.assertEqual([bool(ob.continuation_gate(snap,'Unchanged.')) for _ in range(3)], [True,False,False])
            self.assertEqual(ob.continuation_gate(snap,'Action needed: merge #101'),'')
            self.assertEqual(ob.stop_miss_notice('s1'),'')
            log.assert_not_called()

    def test_foreign_cancelled_task_cannot_mask_human_message(self):
        snap=self.human_snapshot()
        self.assertEqual(ob.continuation_gate(snap,'Action needed: merge #101'),'')
        task=dict(session='foreign',status='cancelled',prompt='check CI')
        ob.reset_human_delivery(self.root,'s1','check CI',[(task,'closed',None)])
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')

    def test_data_request_and_postdeploy_report_survive_ready_report(self):
        for ident, item in [('data','DATA REQUEST: credentials for #101'),
                            ('smoke','smoke #101 after deploy'),('ready','gate PASS #101')]:
            ob.store_add(self.root,dict(t='open',id=ident,source='handoff',owner='t1',session='s1',
                                       item=item,next='serve data request' if ident=='data' else 'review #101',
                                       pr='101',**{'from':ident}))
        rows,_=ob.collect(self.root,'','s1',complete=True,include_old=True,facts={})
        self.assertEqual({r['id'] for r in rows},{'data','smoke','ready'})

    def test_shared_head_never_hides_new_human_permission(self):
        ob.store_add(self.root,dict(t='open',id='build',source='promise',owner='t1',session='s1',
                                   item='compile abcdef12',next='compile it',pr=''))
        ledger=('## 2026-12-14T00:00:00Z · reconcile\n<!-- session: s1 -->\n'
                '- approve spend abcdef12 -> blocked: Simon approves | owner: simon\n')
        rows,_=ob.collect(self.root,ledger,'s1',complete=True,include_old=True,facts={})
        self.assertEqual(len(rows),2)
        self.assertTrue(any(r['owner']=='simon' for r in rows))

    def test_reviewer_step_mentioning_simon_keeps_wake_active(self):
        snap=self.human_snapshot()
        snap.rows[0].update(owner='t1',status='waiting',next=ob.next_for('READY #101','t7',{}))
        task=dict(session='s1',status='pending',job_id='wake',recurring=True,prompt=st.wake_prompt('s1'))
        snap.tasks=[(task,'pending',None)];snap.prs={'101':dict(state='OPEN',headRefOid='abcdef1')}
        self.assertFalse(ob.waits_on_simon(snap.rows[0]))
        self.assertFalse(ob.quiet_session_wake(snap,task['prompt']))
        self.assertFalse(ob.quiet_session_wake(snap,task['prompt']))

    def test_cron_expiring_before_its_next_due_cannot_cover_item(self):
        at=dt.datetime(2026,12,14,12)
        task=dict(id='weekly',session='s1',status='pending',job_id='weekly',armed_session='s1',
                  listed_session='s1',recurring=True,created='2026-12-08T13:00:00',
                  last_fired='2026-12-14T11:00:00',result='OBSERVED',cron='0 11 * * 1')
        kind,due=st.state(task,at)
        self.assertEqual(kind,'pending');self.assertEqual(st.state(task,due)[0],'expired')
        self.assertFalse(st.task_covers(dict(id='task-weekly'),'s1',task,at))

    def test_completed_receipt_allows_cli_hint_and_rejects_error_wrapper(self):
        receipt='{"started":true,"status":"done"}\nhint: watch checks'
        self.assertEqual(wl.send_receipt({'stdout':receipt}),dict(started=True,status='done'))
        self.assertIsNone(wl.send_receipt(dict(stdout=receipt,is_error=True)))

    def test_background_prompt_does_not_demand_reprinting_delivered_items(self):
        snap=self.human_snapshot()
        self.assertEqual(ob.continuation_gate(snap,'Action needed: merge #101'),'')
        with patch.object(ob,'_root',return_value=self.root), patch.object(ob,'ObligationSnapshot',return_value=snap), \
             patch.object(ob,'reconcile_obligations'), patch.object(ob,'record_handoffs'), \
             patch.object(ob,'quiet_session_wake',return_value=False),patch.object(ob,'heartbeat',return_value={'findings':[]}):
            snap.observe=lambda:snap
            output=ob.hook(dict(hook_event_name='UserPromptSubmit',session_id='s1',prompt='<hc from="t9">still waiting</hc>'))
            self.assertNotIn('NEEDS SIMON',output or '')

    def test_store_lock_recovers_after_transient_contention(self):
        import fcntl
        lock=self.root / ob.STORE.with_name(ob.STORE.name+'.lock')
        lock.parent.mkdir(parents=True,exist_ok=True)
        with open(lock,'a') as held:
            fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with patch.object(ob.time,'sleep',side_effect=lambda _:fcntl.flock(held,fcntl.LOCK_UN)) as pause:
                ob.store_add(self.root,dict(t='open',id='after-lock',owner='t1'),blocking=False)
            self.assertEqual(pause.call_count,1)
        self.assertEqual([r['id'] for r in ob.store_rows(self.root)],['after-lock'])

    def test_busy_store_lock_has_five_bounded_attempts_and_no_partial_append(self):
        import fcntl
        lock=self.root / ob.STORE.with_name(ob.STORE.name+'.lock')
        lock.parent.mkdir(parents=True,exist_ok=True)
        with open(lock,'a') as held:
            fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with patch.object(ob.time,'sleep') as pause:
                with self.assertRaises(BlockingIOError):
                    ob.store_add(self.root,dict(t='open',id='blocked'),blocking=False)
            self.assertEqual(pause.call_count,4)
            self.assertEqual(sum(c.args[0] for c in pause.call_args_list),2)
        self.assertEqual(ob.store_rows(self.root),[])

    def test_hook_transient_lock_preserves_prior_stop_budget_and_never_blocks(self):
        mark=self.root/'stop.json'
        before=json.dumps(dict(n=2,findings=['real work'],pending_notice=False))
        mark.write_text(before)
        def contended(_):
            mark.write_text(json.dumps(dict(n=3,findings=['real work'])))
            raise BlockingIOError('writer briefly holds the store')
        with patch.object(ob,'_hook',side_effect=contended):
            self.assertEqual(ob.hook(dict(hook_event_name='Stop',session_id='s1')),'')
        self.assertEqual(mark.read_text(),before)
        deferred=json.loads(mark.with_suffix('.deferred.json').read_text())
        self.assertEqual(deferred['reason'],'store-lock-contention')
        self.assertTrue(deferred['allowed'])
        mark.unlink()
        with patch.object(ob,'_hook',side_effect=contended):
            self.assertEqual(ob.hook(dict(hook_event_name='Stop',session_id='s1')),'')
        self.assertFalse(mark.exists())
        with patch.object(ob,'_hook',side_effect=ValueError('bad evidence')):
            with self.assertRaises(ValueError):
                ob.hook(dict(hook_event_name='Stop',session_id='s1'))

    def test_one_shot_firing_does_not_reset_delivered_human_steps(self):
        snap=self.human_snapshot()
        self.assertEqual(ob.continuation_gate(snap,'Action needed: merge #101'),'')
        task=dict(session='s1',status='done',fired_session='s1',last_fired=st.stamp(st.now()),prompt='check CI')
        ob.reset_human_delivery(self.root,'s1','check CI',[(task,'closed',None)])
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        task['status']='cancelled'
        ob.reset_human_delivery(self.root,'s1','check CI',[(task,'closed',None)])
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        self.assertEqual(ob.continuation_gate(snap,'Action needed: merge #101'),'')
        task['status']='done'
        task['last_fired']='2026-01-01T00:00:00'
        ob.reset_human_delivery(self.root,'s1','check CI',[(task,'closed',None)])
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')

    def test_blocked_until_human_approval_remains_a_human_wait(self):
        snap=self.human_snapshot()
        snap.rows[0].update(owner='t1',status='blocked',next='blocked until Simon approves the spend')
        self.assertTrue(ob.waits_on_simon(snap.rows[0]))
        self.assertEqual(ob.continuation_gate(snap,'Action needed: approve #101 spend'),'')

    def test_native_hook_output_is_quiet_under_real_store_contention(self):
        import fcntl,io,contextlib
        lock=self.root / ob.STORE.with_name(ob.STORE.name+'.lock');lock.parent.mkdir(parents=True,exist_ok=True)
        payload=json.dumps(dict(hook_event_name='Stop',session_id='s1',cwd=str(self.root),last_assistant_message='Unchanged.'))
        with open(lock,'a') as held:
            fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
            output=io.StringIO()
            with patch.object(ob,'_root',return_value=self.root),patch.object(ob.sys,'stdin',io.StringIO(payload)), \
                 patch.object(ob.time,'sleep'),contextlib.redirect_stdout(output):
                self.assertEqual(ob.main(['hook']),0)
        self.assertEqual(output.getvalue(),'')

    def test_human_command_pointer_is_rejected_and_reply_words_work(self):
        snap=self.human_snapshot()
        reason=ob.continuation_gate(snap,'Action needed: run obligations.py open')
        self.assertIn('yourself',reason)
        self.assertNotIn('add an obligations.py open pointer',reason)
        self.assertEqual(ob.continuation_gate(snap,'Action needed: reply merge 101'),'')
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')

    def test_older_human_steps_are_rendered_without_command_pointer(self):
        snap=self.human_snapshot()
        old=dict(snap.rows[0],id='legacy',pr='102',session='',item='approve older PR',next='merge #102')
        snap.rows.append(old)
        said='Action needed: reply merge 101.\n- Reply merge 102 for the older PR.'
        self.assertEqual(ob.continuation_gate(snap,said),'')
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')

    def test_status_renders_merge_words_and_never_hands_over_shell_loops(self):
        row=dict(id='a',priority='normal',item='Review PR',link='',pr='101',done=0,total=0,
                 state='for n in 101; do gh pr merge "$n"; done',owner='simon',simon=True,age_min=0)
        rendered=ob.render_status([row])
        self.assertIn('merge 101',rendered)
        self.assertNotIn('gh pr merge',rendered)
        row.update(pr='',state='obligations.py open --root /task')
        self.assertNotIn('obligations.py open',ob.render_status([row]))

    def test_same_turn_state_allows_repeated_false_and_true_stop_flags(self):
        snap=self.human_snapshot();snap.turn_id='turn1';snap.stop_hook_active=False
        self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))
        for flag in (False,True,False,True):
            snap.stop_hook_active=flag
            self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        self.assertEqual(ob.stop_miss_notice('s1'),'')
        saved=json.loads((self.root/'stop.seen.json').read_text())
        self.assertTrue(saved['stop_hook_active'])
        self.assertEqual(saved['suppressed'],4)

    def test_stop_continuation_reports_only_new_or_changed_items(self):
        snap=self.human_snapshot();snap.turn_id='turn1';snap.stop_hook_active=False
        self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))
        snap.stop_hook_active=True
        snap.rows.append(dict(snap.rows[0],id='h2',pr='102',item='second approval',next='merge #102'))
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        snap.turn_id='turn2';snap.stop_hook_active=False
        reason=ob.continuation_gate(snap,'Unchanged.')
        self.assertIn('h2',reason);self.assertNotIn('h1 (',reason)
        snap.rows[0]['next']='approve the changed head'
        snap.turn_id='turn3'
        reason=ob.continuation_gate(snap,'Unchanged.')
        self.assertIn('h1',reason);self.assertNotIn('h2 (',reason)
        snap.turn_id='turn4';snap.stop_hook_active=False
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')

    def test_first_active_stop_without_prior_state_allows(self):
        snap=self.human_snapshot();snap.turn_id='turn1';snap.stop_hook_active=True
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        snap.rows[0]['next']='approve a changed action'
        self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))

    def test_evidence_errors_are_reported_once_even_if_active_stays_false(self):
        payload=dict(hook_event_name='Stop',session_id='s1',stop_hook_active=False)
        self.assertIn('ValueError',ob.stop_evidence_error(payload,ValueError('bad evidence')))
        self.assertEqual(ob.stop_evidence_error(payload,ValueError('same evidence')),'')
        self.assertIn('TypeError',ob.stop_evidence_error(payload,TypeError('changed evidence')))
        (self.root/'stop.turn.json').write_text(json.dumps({'turn':'next'}))
        self.assertIn('ValueError',ob.stop_evidence_error(payload,ValueError('new input')))

    def test_status_preserves_holds_prerequisites_and_choices(self):
        for step in ('Walk the preview before merge','Do not merge until QA passes','Choose merge or close'):
            self.assertEqual(ob.human_status_step(dict(pr='2048',simon=True,state=step)),step)

    def test_reply_markdown_is_valid_but_fenced_shell_is_not_delivery(self):
        snap=self.human_snapshot()
        self.assertEqual(ob.continuation_gate(snap,'Action needed: reply `merge 101`'),'')
        ob.reset_human_delivery(self.root,'s1','new human message',[])
        reason=ob.continuation_gate(snap,'Action needed: run this for #101\n```bash\ngh pr merge 101\n```')
        self.assertIn('yourself',reason)

    def test_fenced_action_draft_cannot_deliver_human_step(self):
        for draft in ('```text\nAction needed: reply merge 101\n```\nDraft only.',
                      '````text\n```\nAction needed: reply merge 101\n````\nDraft only.'):
            snap=self.human_snapshot()
            self.assertFalse(ob.action_block(draft))
            ob.continuation_gate(snap,draft)
            _,delivered=ob.human_delivery(snap)
            self.assertEqual(delivered,{})

    def test_conditional_shell_status_preserves_trailing_prerequisite(self):
        step=ob.human_status_step(dict(pr='101',simon=True,state='Run gh pr merge 101 only after QA passes'))
        self.assertIn('only after QA passes',step)
        self.assertNotIn('gh pr merge',step)
        step=ob.human_status_step(dict(pr='101',simon=True,state='gh pr merge 101 once QA passes'))
        self.assertIn('once QA passes',step)

    def test_changed_human_title_with_same_next_step_is_new_guidance(self):
        snap=self.human_snapshot();snap.turn_id='one'
        self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))
        snap.rows[0]['item']='approve rollout instead of design'
        snap.turn_id='two'
        self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))

    def test_identical_missing_listener_guidance_is_not_reprinted(self):
        snap=self.human_snapshot();snap.turn_id='one'
        snap.rows[0].update(owner='t1',status='waiting',wake={'kind':'gh-event','expires':999,'pid':77,'identity':'live'},next='finish work')
        with patch.object(ob,'_listener_identity',return_value=None):
            snap.turn_id='two'
            self.assertIn('h1',ob.continuation_gate(snap,'Unchanged.'))
        with patch.object(ob,'_listener_identity',return_value='live'):
            self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')
        with patch.object(ob,'_listener_identity',return_value=None):
            snap.turn_id='three'
            self.assertEqual(ob.continuation_gate(snap,'Unchanged.'),'')

    def test_first_active_seed_includes_missing_wake_condition(self):
        snap=self.human_snapshot();snap.turn_id='one';snap.stop_hook_active=True
        snap.rows[0].update(owner='orchestrator',status='waiting',next='finish work')
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.',require_wake=True),'')
        snap.stop_hook_active=False
        self.assertEqual(ob.continuation_gate(snap,'Unchanged.',require_wake=True),'')

    def test_alternating_errors_report_each_type_once_after_normal_baseline(self):
        snap=self.human_snapshot();snap.turn_id='one'
        self.assertEqual(ob.continuation_gate(snap,'Action needed: reply merge 101'),'')
        (self.root/'stop.turn.json').write_text(json.dumps({'turn':'one'}))
        payload=dict(hook_event_name='Stop',session_id='s1',stop_hook_active=True)
        results=[bool(ob.stop_evidence_error(payload,err)) for err in (ValueError(),TypeError(),ValueError(),TypeError())]
        self.assertEqual(results,[True,True,False,False])

    def test_native_seed_records_global_wake_guidance_without_relisting(self):
        snap=self.human_snapshot();snap.turn_id='native-one'
        snap.rows[0].update(owner='orchestrator',status='waiting',next='finish work')
        snap.observe=lambda:snap
        with patch.object(ob,'_root',return_value=self.root),patch.object(ob,'ObligationSnapshot',return_value=snap), \
             patch.object(ob,'reconcile_obligations'):
            payload=dict(hook_event_name='Stop',session_id='s1',last_assistant_message='Unchanged.')
            self.assertEqual(ob.hook(dict(payload,stop_hook_active=True)),'')
            self.assertEqual(ob.hook(dict(payload,stop_hook_active=False)),'')

    def test_existing_session_false_flags_use_stable_transcript_prompt_id(self):
        snap=self.human_snapshot();path=self.root/'turn.jsonl';snap.transcript=str(path)
        first=dict(type='user',promptId='same-native-turn',timestamp='2026-12-14T09:00:00Z',message={'content':'Stop hook feedback'})
        path.write_text(json.dumps(first)+'\n')
        before=ob.stop_turn(snap)
        path.write_text(path.read_text()+json.dumps(dict(first,timestamp='2026-12-14T09:00:01Z'))+'\n')
        self.assertEqual(ob.stop_turn(snap),before)
        self.assertEqual(before,'prompt:same-native-turn')

    def test_wake_is_background_not_a_human_ask(self):
        self.assertEqual(ob.own_words(st.wake_prompt('s1')), '')

    def test_queued_idle_is_wedged_even_when_status_says_working(self):
        r = wl.inspect_terminal(self.term, 'Messages to be submitted after next tool call\n› \n')
        self.assertEqual(r['verdict'], 'WEDGED')
        self.assertIn('relaunch', r['next'])

    def test_busy_queue_is_not_wedged(self):
        self.assertEqual(wl.inspect_terminal(self.term, 'Messages to be submitted after next tool call\n• Working (esc to interrupt)\n› \n')['verdict'], 'RUNNING')

    def test_unchanged_progress_beyond_two_eta(self):
        state = {}
        wl.observe_terminal(self.term, '• Working (esc to interrupt)', state, now=100, eta_seconds=10)
        r = wl.observe_terminal(self.term, '• Working (esc to interrupt)', state, now=121, eta_seconds=10)
        self.assertEqual(r['verdict'], 'WEDGED')
        self.term['turn'] += 1
        self.assertEqual(wl.observe_terminal(self.term, '• Working (esc to interrupt)', state, now=122, eta_seconds=10)['verdict'], 'RUNNING')

    def test_busy_timer_does_not_reset_progress(self):
        state = {}
        wl.observe_terminal(self.term, '• Working (1s • esc to interrupt)', state, now=100, eta_seconds=10)
        self.assertEqual(wl.observe_terminal(self.term, '• Working (30s • esc to interrupt)', state, now=121, eta_seconds=10)['verdict'], 'WEDGED')

    def test_owner_matches_name_and_none_status(self):
        self.term.update(status=None, state=None)
        for owner in ('walk', 'box/t7', 't7'):
            self.assertTrue(ob.owner_alive(owner, [self.term]), owner)
        self.term['state'] = 'finished'
        self.assertFalse(ob.owner_alive('walk', [self.term]))
        self.assertIsNone(ob.owner_alive('walk', None))

    def test_owner_machine_label_is_not_a_terminal_address(self):
        with patch.object(launch.machine_allocator, 'read_registry', return_value={
                'machines': [{'name': 'allocator', 'herdr': 'box'}]}):
            self.assertTrue(ob.owner_alive('walk@allocator', [self.term]))

            self.assertIsNone(ob.owner_alive('walk@other', [self.term]))
            self.assertFalse(ob.owner_alive('box/t99', [self.term]))
        with patch.object(launch.machine_allocator, 'read_registry', side_effect=OSError):
            self.assertIsNone(ob.owner_alive('walk@allocator', [self.term]))
        with patch.object(launch.machine_allocator, 'read_registry', return_value={
                'machines': [{'name': 'allocator', 'herdr': 'old-box'}]}):
            self.assertIsNone(ob.owner_alive('walk@allocator', [self.term]))
        self.assertIsNone(ob.owner_alive('walk', [self.term, dict(self.term, address='other/t7')]))
        receipts = self.root / '.agents/state/worker-launches'
        receipts.mkdir(parents=True)
        (receipts / 'restarts.json').write_text('[100, 200]')
        with patch.object(Path, 'home', return_value=self.root), \
                patch.object(launch.machine_allocator, 'read_registry', return_value={
                    'machines': [{'name': 'allocator', 'herdr': 'old-box'}]}):
            self.assertIsNone(ob.owner_alive('walk@allocator', [self.term]))
            (receipts / 'launch.json').write_text(json.dumps(dict(name='walk', on='allocator', address='box/t7')))
            self.assertTrue(ob.owner_alive('walk@allocator', [self.term]))

    def test_cached_absence_never_proves_a_new_worker_dead(self):
        cache = self.root / 'obligation-hc-ls.json'
        cache.write_text(json.dumps({'t': ob.time.time(), 'terminals': []}))
        with patch.object(ob, 'LOG', self.root / 'events.jsonl'), patch.dict(os.environ):
            os.environ.pop('OBLIGATIONS_LIVE', None)
            with patch.object(ob.subprocess, 'run', side_effect=AssertionError('cached read must not probe')):
                self.assertIsNone(ob.owner_alive('box/t7', ob.live_terminals()))
            cache.unlink()
            with patch.object(ob.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    ['hc', 'ls'], 0, json.dumps({'terminals': []}), '')):
                self.assertFalse(ob.owner_alive('box/t7', ob.live_terminals()))

    def test_human_ack_survives_next_reply_but_changed_steps_reblock(self):
        row = dict(t='open', id='human', owner='simon', session='s', source='promise',
                   item='approve production change', next='approve the write', pr='')
        ob.store_add(self.root, row)
        with patch.object(ob, 'refused_config', return_value=[]):
            snap = ob.ObligationSnapshot(self.root, 's', now=100)
            self.assertEqual(ob.continuation_gate(snap, 'Action needed: approve human production write.'), '')
            # A second Stop and the next wake use a shorter final message.
            for _ in range(4):
                snap = ob.ObligationSnapshot(self.root, 's', now=101)
                self.assertEqual(ob.continuation_gate(snap,
                    'Unchanged.'), '')
            ob.store_add(self.root, dict(t='update', id='human', session='s',
                         changes={'next': 'approve the changed price'}, ts=102))
            snap = ob.ObligationSnapshot(self.root, 's', now=103)
            self.assertIn('human', ob.continuation_gate(snap,
                'Unchanged.'))

    def test_old_recorded_wakes_create_no_ask_debt_in_either_view(self):
        text = ('## 2026-12-13T10:00:00Z · ask · session s\n\n```text\n'
                'SESSION WAKE [cron123]: inspect all open owners\n```\n')
        with patch.object(ob, '_ledger_text', return_value=text), \
                patch.object(ob, '_scheduled', return_value=[]):
            rows, _ = ob.collect(self.root, text, 's', facts={})
            snap = ob.ObligationSnapshot(self.root, 's')
            self.assertEqual([r['id'] for r in rows], [r['id'] for r in snap.rows])
            self.assertEqual(rows, [])
            ledger = self.root / '.context/intent-ledger.md'
            ledger.parent.mkdir(exist_ok=True)
            ledger.write_text(text)
            with patch.object(ob, 'registered', return_value=[ledger]), patch.object(ob, 'live_terminals', return_value=[]):
                self.assertEqual(ob.index(), [])

    def test_unreconciled_ask_updated_to_human_is_grouped_as_human(self):
        text = ('## 2026-12-13T10:00:00Z · ask · session s\n\n```text\n'
                'approve the extension store submission\n```\n')
        with patch.object(ob, '_scheduled', return_value=[]):
            rows, _ = ob.collect(self.root, text, 's', facts={})
            ob.store_add(self.root, dict(t='update', id=rows[0]['id'], changes={'owner':'simon'}, session='s'))
            rows, _ = ob.collect(self.root, text, 's', facts={})
            self.assertEqual(rows[0]['status'], 'simon')
            self.assertTrue(ob.waits_on_simon(rows[0]))

    def test_authorized_starts_are_not_human_action_requests(self):
        for text in ('Action needed: say run the follow-up queue.',
                     'Say start cleanup when you want me to begin.',
                     'Action needed: say run config learning now.'):
            self.assertTrue(ob.closing_asks(text), text)
        for text in ('Action needed: approve the production write.',
                     'Action needed: type merge #42.',
                     'Action needed: sign in to upload the extension.'):
            self.assertFalse(ob.closing_asks(text), text)

    def test_launch_receipt_binds_native_birth_and_captures_on_target(self):
        path = self.root / 'receipt.json'
        native = dict(address='t7', created_ms=42, foreground={'pid': 765432})
        receipt = dict(address='box/t7', created_ms=42, name='walk')
        with patch.object(launch, 'receipt_path', return_value=path), \
                patch.object(wl, 'hc_json', return_value=native), \
                patch.object(launch, 'local_process_evidence', return_value={
                    'process_births': {'765432': 'boot:123'}, 'transcripts': ['/task/rollout.jsonl']}) as capture:
            self.assertTrue(launch.store_local_receipt(receipt))
            saved = json.loads(path.read_text())
            self.assertEqual(saved['process_births'], {'765432': 'boot:123'})
            self.assertEqual(saved['address'], 't7')
            native['created_ms'] += 1
            self.assertFalse(launch.store_local_receipt(receipt))
            self.assertEqual(capture.call_count, 1)
        native['created_ms'] = 42
        calls = []
        def run(cmd, **kw):
            calls.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, 0, '{}', '')
        args = argparse.Namespace(name='walk', parent='dispatcher/t1', on='allocator', cwd='/task', brief='finish task')
        with patch.object(launch, 'receipt_path', return_value=path), \
                patch.object(launch, 'find_terminal', return_value={'address': 'box/t7'}), \
                patch.object(wl, 'hc_json', return_value=native), \
                patch.object(launch, 'targets', return_value=('ssh-alias', 'box')), \
                patch.object(launch, 'remote_home', return_value='/home/worker'), \
                patch.object(launch, 'store_local_receipt') as local:
            launch.remember_launch(args, 'openai', run)
            self.assertFalse(local.called)
            self.assertEqual(calls[0][0][:6], ['hc', 'exec', '--on', 'box', '-i', 'python3'])
            self.assertIn('receipt-store', calls[0][0])
            self.assertEqual(json.loads(calls[0][1]['input'])['created_ms'], 42)

    def test_dispatch_needs_turn_advance(self):
        turns = iter([12, 12, 12, 13])
        sends = []
        def run(cmd, **kw):
            if cmd[1] == 'get':
                return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(self.term, status='done', turn=next(turns, 13))), '')
            if cmd[1] == 'send': sends.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'started': True, 'turn':12, 'text':'›'}), '')
        r = wl.confirm_send('box/t7', 'resume work', run=run, sleep=lambda _: None, polls=2)
        self.assertTrue(r['delivered'])
        self.assertEqual(len(sends), 2)

    def test_dispatch_queue_never_counts_started_true_as_delivery(self):
        def run(cmd, **kw):
            value = self.term if cmd[1] == 'get' else {'text': 'Messages to be submitted after next tool call\n› \n'}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(value), '')
        r = wl.confirm_send('box/t7', 'resume work', run=run, sleep=lambda _: None, polls=2)
        self.assertFalse(r['delivered'])
        self.assertIn('relaunch', r['next'])

    def test_busy_send_is_pending_and_deduplicated_until_its_turn_ends(self):
        sends=[]
        term=dict(self.term)
        def run(cmd,**kw):
            if cmd[1]=='get': value=term
            elif cmd[1]=='read': value={'text':'• Working (esc to interrupt)' if term['status']=='working' else '›'}
            else:
                sends.append(cmd)
                value={'turn':12,'started':True}
            return subprocess.CompletedProcess(cmd,0,json.dumps(value),'')
        with patch.object(wl,'state_dir',return_value=self.root):
            self.assertTrue(wl.dispatch('box/t7','resume',run=run,sleep=lambda _:None)['pending'])
            self.assertTrue(wl.dispatch('box/t7','resume',run=run,sleep=lambda _:None)['pending'])
            self.assertEqual(len(sends),1)
            term.update(turn=13,status='done')
            self.assertTrue(wl.dispatch('box/t7','resume',run=run,sleep=lambda _:None)['delivered'])
            self.assertEqual(len(sends),1)
            self.assertEqual(list(self.root.glob('pending-*')),[])

    def test_rejected_send_cannot_be_confirmed_by_an_unrelated_turn(self):
        def run(cmd,**kw):
            value=dict(self.term,turn=13,status='done') if cmd[1]=='get' else ({'text':'›'} if cmd[1]=='read' else {'error':'status_mismatch'})
            return subprocess.CompletedProcess(cmd,0,json.dumps(value),'')
        self.assertFalse(wl.confirm_send('box/t7','resume',before=12,run=run,sleep=lambda _:None)['delivered'])

    def test_long_healthy_work_keeps_pending_receipt_without_resending(self):
        sends=[]
        progress=[0]
        def run(cmd,**kw):
            if cmd[1]=='get': value=self.term
            elif cmd[1]=='read':
                progress[0]+=1
                value={'text':f'Completed {progress[0]} test groups\n• Working (esc to interrupt)'}
            else:
                sends.append(cmd)
                value={'turn':12,'started':True}
            return subprocess.CompletedProcess(cmd,0,json.dumps(value),'')
        with patch.object(wl,'state_dir',return_value=self.root):
            results=[]
            for at in (100,2501,2502):
                with patch.object(wl.time,'time',return_value=at):
                    results.append(wl.dispatch('box/t7','run suite',run=run,sleep=lambda _:None))
            self.assertEqual([r.get('pending') for r in results],[True,True,True])
            self.assertEqual(len(sends),1)

    def test_done_idle_worker_never_acquires_a_progress_deadline(self):
        state={}
        term=dict(self.term,status='done')
        wl.observe_terminal(term,'›',state,now=100,eta_seconds=10)
        self.assertEqual(wl.observe_terminal(term,'›',state,now=200,eta_seconds=10)['verdict'],'STALLED')

    def test_relaunch_rechecks_birth_owner_and_preserves_task(self):
        receipt = dict(name='walk', created_ms=77, parent='t1', session='s1', cwd='/tmp', on='box', brief='original task')
        path = self.root / 'receipt.json'
        path.write_text(json.dumps(receipt))
        calls = []
        def run(cmd, **kw):
            calls.append(cmd)
            value = dict(self.term, created_ms=77, parent='t1') if cmd[1] == 'get' else {'text':'Messages to be submitted after next tool call\n› \n'}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(value), '')
        with patch.dict(os.environ, HC_TERMINAL_ID='t1', CLAUDE_CODE_SESSION_ID='s1'), patch.object(wl,'state_dir',return_value=self.root), patch.object(launch, 'receipt_path', side_effect=lambda name:self.root/'counter.json' if name.startswith('restarts:') else path), patch.object(launch, 'launch', return_value=(0,{'name':'resumed'})) as start:
            result = launch.recover_dispatch('box/t7', 'finish next step', run=run)
            self.assertTrue(result['relaunched'])
            self.assertIn('original task', start.call_args.args[0].brief)
            self.assertIn('finish next step', start.call_args.args[0].brief)
            self.assertIn(['hc','kill','box/t7'], calls)
            calls.clear()
            receipt['created_ms'] = 76
            path.write_text(json.dumps(receipt))
            self.assertFalse(launch.recover_dispatch('box/t7', 'finish', run=run)['relaunched'])
            self.assertFalse(any(c[1]=='kill' for c in calls))

    def test_delivery_hook_records_then_checks_native_send(self):
        command = 'hc send box/t7 "finish the task"'
        payload = dict(session_id='s1', tool_input={'command':command}, tool_response={'stdout':json.dumps({'turn':12,'started':True})})
        with patch.object(wl, 'state_dir', return_value=self.root), patch.object(wl, 'hc_json', return_value={'turn':12}), patch.object(wl, 'dispatch', return_value={'delivered':False, 'next':'relaunch box/t7'}) as send:
            self.assertEqual(wl.send_hook(dict(payload,hook_event_name='PreToolUse')), '')
            out = wl.send_hook(dict(payload,hook_event_name='PostToolUse'))
            self.assertIn('UNCONFIRMED DISPATCH', out)
            self.assertEqual(send.call_args.kwargs['before'],12)
            self.assertTrue(send.call_args.kwargs['already_sent'])
            self.assertTrue(send.call_args.kwargs['observe_only'])
        self.assertEqual(list(self.root.glob('dispatch-*')), [])

    def test_documentation_never_retries_a_send(self):
        for command in ('echo hc send box/t7 hello', 'python3 -c "hc send box/t7 hello"', 'cat <<EOF\n; hc send box/t7 hello\nEOF', 'echo ";" hc send box/t7 hello', 'false && hc send box/t7 hello'):
            with patch.object(wl,'hc_json') as query:
                self.assertEqual(wl.send_hook(dict(session_id='s1',hook_event_name='PreToolUse',tool_input={'command':command})), '')
                query.assert_not_called()

    def test_busy_queue_is_unconfirmed_even_after_a_turn_change(self):
        turns=iter([12,13])
        def run(cmd,**kw):
            value=dict(self.term,turn=next(turns,13)) if cmd[1]=='get' else {'text':'Messages to be submitted after next tool call\n• Working (esc to interrupt)\n›'}
            return subprocess.CompletedProcess(cmd,0,json.dumps(value),'')
        self.assertFalse(wl.confirm_send('box/t7','resume',run=run,sleep=lambda _:None)['delivered'])

    def test_conditional_send_retry_preserves_its_condition(self):
        calls=[]
        def run(cmd,**kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd,0,json.dumps(self.term if cmd[1]=='get' else {}),'')
        wl.confirm_send('box/t7','resume',run=run,sleep=lambda _:None,send_options=['--if','idle'])
        self.assertTrue(all(c[2:4]==['--if','idle'] for c in calls if c[1]=='send'))

    def task(self, sid='s1'):
        with patch.object(st, 'now', return_value=dt.datetime(2026, 12, 12, 12)):
            st.on_create(self.root, dict(session_id=sid, tool_input=dict(cron='*/30 * * * *', prompt=st.wake_prompt(sid), recurring=True), tool_response={'id': 'wake1'}))

    def test_foreign_start_list_fire_never_adopts_task(self):
        self.task()
        before = st.load(self.root)
        with patch.object(st, 'now', return_value=dt.datetime(2026, 12, 12, 12, 31)):
            self.assertIn('Do not run or re-arm',st.on_start(self.root, dict(session_id='s2', source='startup')))
            self.assertIn('Do not run or re-arm',st.on_prompt(self.root, dict(session_id='s2', prompt=st.wake_prompt('s1'))))
            st.on_list(self.root, dict(session_id='s2', tool_response=[{'id': 'wake1'}]))
        self.assertEqual(st.load(self.root), before)

    def test_same_prompt_in_two_sessions_is_two_records(self):
        self.task()
        t = st.load(self.root)[0]
        st.on_create(self.root, dict(session_id='s2', tool_input=dict(cron=t['cron'], prompt=t['prompt']), tool_response={'id': 'other'}))
        self.assertEqual([(t['session'], t['armed_session']) for t in st.load(self.root)], [('s1','s1'), ('s2','s2')])

    def test_wake_required_until_actual_cron_create_and_removed_when_done(self):
        row = dict(id='a', owner='orchestrator', session='s1', status='waiting', source='manual', item='finish it')
        self.assertIn('CronCreate', st.session_wake(self.root, 's1', [row]))
        self.task()
        self.assertEqual(st.session_wake(self.root, 's1', [row]), '')
        self.assertIn('CronDelete', st.session_wake(self.root, 's1', []))
        self.assertEqual(st.session_wake(self.root, 's2', []), '')
        self.assertIn('CronDelete', st.session_wake(self.root, 's1', [dict(row, owner='simon', status='simon')]))

    def test_stop_heartbeat_and_obligations_share_wedged_and_wake_checks(self):
        row = dict(id='a', owner='box/t7', session='s1', status='worker', source='manual', item='finish #1', pr='1', next='finish', since=0)
        snap = ob.ObligationSnapshot.__new__(ob.ObligationSnapshot)
        snap.root, snap.sid, snap.terminal, snap.transcript = self.root, 's1', 't1', ''
        snap.now, snap.deadline = 100, 0
        snap.terms, snap.rows, snap.tasks = [dict(self.term,parent='t1')], [row], []
        snap.screens = {'box/t7':'Messages to be submitted after next tool call\n› \n'}
        with patch.object(wl,'state_dir',return_value=self.root), patch.object(ob,'refused_config',return_value=[]), patch.object(ob,'bounded_stop',side_effect=lambda s,f:'\n'.join(f)), patch.object(ob,'_subagents',return_value=[]), patch.object(ob,'_land_queue',return_value=None), patch.object(ob,'_draft_rows',return_value=[]), patch.object(ob,'_fresh_tasks',return_value=0), patch.object(ob,'_ledger_text',return_value=''):
            self.assertIn('WEDGED',ob.continuation_gate(snap,'#1 ETA 00:00'))
            hb=ob.heartbeat(self.root,'s1','t1',now=100,snapshot=snap)
            self.assertTrue(any('WEDGED' in f for f in hb['findings']))
            self.assertTrue(any('CronCreate' in f for f in hb['findings']))
            self.assertFalse(any('working' in f for f in hb['moving']))

            snap.rows[0]['next'] = 'worker runs tests, ETA 23:59 UTC'
            snap.terms[0]['status'] = 'done'
            hb = ob.heartbeat(self.root, 's1', 't1', now=100, snapshot=snap)
            self.assertFalse(any(f.startswith(('WEDGED WORKER', 'IDLE WORKER')) for f in hb['findings']), hb)
            self.assertTrue(any('recorded ETA' in line for line in hb['moving']))

    def test_missing_cronlist_job_requires_wake_again(self):
        self.task()
        st.on_list(self.root,dict(session_id='s1',tool_response=[]))
        self.assertIn('CronCreate',st.session_wake(self.root,'s1',[dict(session='s1',owner='t1',status='waiting')]))

    def test_wake_refusals_are_bounded_and_codex_has_no_impossible_gate(self):
        from types import SimpleNamespace
        row=dict(id='a',owner='orchestrator',session='s1',item='finish',status='waiting',source='manual',next='finish')
        snap=SimpleNamespace(root=self.root,sid='s1',terminal='t1',terms=[],rows=[row],tasks=[],now=100,transcript='')
        with patch.object(ob,'refused_config',return_value=[]),patch.object(ob,'_stop_mark',return_value=self.root/'stop.json'):
            self.assertEqual([bool(ob.continuation_gate(snap,'',require_wake=True)) for _ in range(4)],[True,False,False,False])
        snap.terms=[dict(address='t1',agent='codex')]
        self.assertEqual(ob.session_wake_requirement(snap),'')

    def test_both_native_launchers_share_worker_environment(self):
        for args in (['exec'], ['review'], ['-p', 'task'], ['--print=task'], ['-C','/tmp','-m','fixture','review','--base','main']):
            self.assertEqual(worker_environment(args, {})['AGENT_DELEGATED_WORKER'], '1')
        self.assertNotIn('AGENT_DELEGATED_WORKER', worker_environment([], {}))
        self.assertNotIn('AGENT_DELEGATED_WORKER', worker_environment(['--model','review'], {}))
        self.assertNotIn('AGENT_DELEGATED_WORKER', worker_environment(['-C','/tmp','-p','personal'], {}))
        self.assertNotIn('AGENT_DELEGATED_WORKER', worker_environment(['exec'], {'AGENT_SESSION_RESUMED':'1'}))

    def test_worker_launch_marks_local_remote_and_both_providers(self):
        for remote in (None, 'box'):
            for provider in ('openai', 'anthropic'):
                calls = []
                def run(cmd, **kw):
                    calls.append(cmd)
                    return subprocess.CompletedProcess(cmd, 0, '{}', '')
                args = argparse.Namespace(on=remote, cwd='/tmp', brief='task', name='w', parent='t1', boundary=None, wait=1)
                with patch.object(launch.connector_fallback, 'brief_problem', return_value=''), patch.object(launch, 'identity', return_value={}), patch.object(launch, 'targets', return_value=(remote,remote)), patch.object(launch, 'repo_profile', return_value='personal'), patch.object(launch, 'place_worker', return_value=(0, {'local': True, 'name': 'here'}, 'fixture')), patch.object(launch, 'order', return_value=[provider]), patch.object(launch, 'login_problem', return_value=''), patch.object(launch, 'started', return_value=(True,'')), patch.object(launch, 'record_priority', return_value=None), patch.object(launch, 'launcher_path', return_value='/launcher'):
                    launch.launch(args, run=run)
                command = next(c for c in calls if c[:2] == ['hc','run'])
                self.assertIn('AGENT_DELEGATED_WORKER=1', command)


if __name__ == '__main__':
    unittest.main()
