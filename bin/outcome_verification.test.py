#!/usr/bin/env python3
"""Fresh-use proof, reopening, KPI history and hand-back enforcement, isolated from live state."""
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import atexit
import shutil
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(AGENT_SENDS_STORE=_own + '/sends.jsonl')
atexit.register(shutil.rmtree, _own, True)
sys.path.insert(0,str(Path(__file__).resolve().parent))
import outcome_verification as outcome
import obligations

SEATS=[dict(address='t1',agent='claude-code',state='live',labels=dict(role='orchestrator',profile='personal')),
       dict(address='t5',agent='claude-code',state='live',parent='t1',labels=dict(role='sub-orchestrator',scope='project',profile='personal',area='exports')),
       dict(address='t6',agent='claude-code',state='live',parent='t5'),
       dict(address='t7',agent='claude-code',state='live',parent='t1',labels=dict(role='sub-orchestrator',scope='config',profile='personal',area='config')),
       dict(address='t8',agent='zsh',state='live',parent='t5')]
os.environ['AGENT_SEATS']=json.dumps(SEATS)  # no test reads the machine's terminals
os.environ.update(HC_TERMINAL_ID='t1',CLAUDE_CODE_SESSION_ID='reader-session')  # who judges here
REAL=(outcome.running_session,outcome.written_at)
outcome.running_session,outcome.written_at=lambda:'reader-session',lambda path:0  # the fixtures' files are old

def on_main(root):
    """A commit on main of a repository made in this folder."""
    git=lambda *a:subprocess.run(['git','-C',str(root),'-c','user.email=f@example.com','-c','user.name=F',*a],capture_output=True,text=True,check=True).stdout.strip()
    git('init','-q','-b','main');git('commit','-q','--allow-empty','-m','x')
    return git('rev-parse','HEAD')

class Outcomes(unittest.TestCase):
    def test_the_open_records_criterion_keeps_dropped_and_dated_together(self):
        source = self.root/'orchestrator-log.jsonl'
        source.write_text(json.dumps(dict(t='noticed', result='open-records', epoch=100,
                                          missed=3, parts={'dropped': 3}, dated=9))+'\n')
        criterion = dict(id='open-records', registered_at=90, source=source.name, live_log=str(source), offset=0, inode=None,
                         check=dict(where={'t':'noticed', 'result':'open-records'}, field='missed', op='eq', value=0),
                         cadence_seconds=300, checks=[])
        outcome.scan_criterion(criterion, 120, deadline=outcome.time.monotonic()+1)
        check = criterion['checks'][-1]
        self.assertEqual(check['result'], 'fail', 'dated parts do not make dropped parts pass')
        self.assertEqual(check['counts'], {'dropped': 3, 'dated': 9})
        self.assertEqual(check['reading'], 'dropped 3, dated 9')
        self.assertEqual(criterion['last_reading'], check['reading'])

    def test_a_reader_keeps_its_place_over_a_restart_and_a_cut(self):
        """31 Dec 2026: a restart gave the disk another device number, so the daily cut no longer moved the saved places, and 302 readers
        answered "live log rotated" from then on."""
        log=self.root/'events.jsonl'
        row=lambda epoch,ok:json.dumps(dict(t='use',epoch=epoch,ok=ok,note='x'*200))+'\n'
        old=[row(n*100,True) for n in range(1,2001)]  # 480 kB, one row each 100 s
        def reader(offset,**more):
            return dict(dict(id='use',source=log.name,live_log=str(log),registered_at=50,cadence_seconds=3600,offset=offset,checks=[],
                             inode=log.stat().st_ino,device=log.stat().st_dev,check=dict(where={'t':'use'},field='ok',op='eq',value=True)),**more)
        def scan(c):
            outcome.scan_criterion(c,10**6,deadline=outcome.time.monotonic()+20);return [(h['event_at'],h['result']) for h in c['checks']]
        log.write_text(''.join(old));end=log.stat().st_size
        with self.subTest('a restart: the same file under another device number is read on where it was left'):
            c=reader(end);c['device']+=5
            with log.open('a') as f:f.write(row(200100,False))
            self.assertEqual(scan(c),[(200100,'fail')]);self.assertEqual(c['device'],log.stat().st_dev);self.assertNotIn('found_again_at',c)
        counted=dict(result='pass',at=150000,event_at=150000,window_id=(150000-50)//3600,cycle_at=None,evidence='e',evidence_id='e')
        with self.subTest('a cut nobody told it of: it goes on from the last row it counted, and counts that window once'):
            c=reader(end*3,checks=[dict(counted)])
            cut=self.root/'cut';cut.write_text(''.join(old[1000:])+row(200100,False));os.replace(cut,log)
            got=scan(c)
            self.assertEqual(got[0],(150000,'pass'));self.assertEqual(got[-1],(200100,'fail'))
            self.assertGreater(min(at for at,_ in got[1:]),150000,'a window from before it may have left the list, so it is not counted anew')
            self.assertEqual(len({h['window_id'] for h in c['checks']}),len(got),'no window twice')
            self.assertEqual((c['inode'],c['offset'],c['found_again_at']),(log.stat().st_ino,log.stat().st_size,10**6))
            before=len(got);self.assertEqual(len(scan(c)),before,'the next look has nothing new')
        with self.subTest('a log that holds nothing younger, an empty one and rows without a time'):
            for text in ('',row(100,True),'{"t": "use", "ok": false}\n'*2000):
                c=reader(7,checks=[dict(counted)]);other=self.root/'other';other.write_text(text);os.replace(other,log)
                self.assertEqual(scan(c),[(150000,'pass')],text[:40])

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.env=mock.patch.dict(os.environ,AGENT_OUTCOME_STATE=str(self.root/'outcomes.json'))
        self.env.start();self.addCleanup(self.env.stop)
        self.log=self.root/'live.jsonl';self.log.write_text('old use\n')
    def register(self,**kwargs):
        return outcome.register('session','ask','the export opens','next 3 uses within 24 h',
                                str(self.log),now=100,**kwargs)
    def append(self,words):
        offset=self.log.stat().st_size
        with self.log.open('a') as f:f.write(words+'\n')
        return offset
    def test_live_proof_duplicate_replay_and_reopen(self):
        row=self.register();ident=row['id']
        with self.assertRaisesRegex(ValueError,'baseline'):outcome.observe(ident,0,'old','pass',101)
        pos=self.append('unit tests passed')
        with self.assertRaisesRegex(ValueError,'ineligible'):outcome.observe(ident,pos,'passed','pass',102)
        for n in range(3):
            pos=self.append('customer journey succeeded')
            row=outcome.observe(ident,pos,'succeeded','pass',103+n)
        self.assertEqual(row['state'],'observed')
        with self.assertRaisesRegex(ValueError,'baseline'):outcome.observe(ident,pos,'succeeded','pass',106)
        asks=[dict(verdict='done',session='session',id='ask',closed_at=106)]
        self.assertEqual(outcome.metrics(asks)['observedBeforeCloseRatio'],1)
        self.assertFalse(outcome.metrics(asks)['asksReopenedAfterClose'])
        pos=self.append('customer journey failed')
        row=outcome.observe(ident,pos,'failed','fail',107)
        self.assertEqual(row['state'],'reopened')
        self.assertFalse(outcome.verdict('session','ask'))
        stats=outcome.metrics(asks)
        self.assertEqual(stats['asksReopenedAfterClose'],1)
        self.assertEqual(stats['observedBeforeCloseRatio'],1) # historical closure proof remains real
        outcome.reset(ident,108)
        self.assertEqual(outcome.read()[ident]['successes'],0)
    def test_deadline_reopens_lesson(self):
        row=self.register(within_h=1)
        rows=outcome.scan(3700)
        self.assertEqual(rows[0]['state'],'reopened')
        self.assertIn('reopened',outcome.pending_context('session','')[0][1])
        self.assertEqual(outcome.pending_context('other','nobody'),[])
        self.assertIn(row['id'],(self.root/'outcome-lessons.md').read_text())
        self.assertEqual(outcome.metadata('Outcome: metric\nObserve: next 3 events within 24 hours'),
                         dict(outcome='metric',observe='next 3 events within 24 hours'))
        self.assertEqual(outcome.metadata('fix(x): y\n\nplain words'),{})
    def test_placement_windows_are_real_distinct_events_and_later_miss_reopens(self):
        row=self.register(required=2,placement=dict(events=10,machine='fast',min_share=.6))
        self.append(json.dumps(dict(t='placement',os='linux',epoch=101,machine='fast')))
        self.assertEqual(outcome.scan(102)[0].get('window_rows',[]),[]) # reservation alone is not a live start
        for window in range(2):
            for n in range(10):
                self.append(json.dumps(dict(t='placement',phase='started',os='linux',epoch=101+window*10+n,
                                            machine='fast' if n<7 else 'slow')))
            rows=outcome.scan(120+window)
            self.assertEqual(rows[0]['successes'],window+1)
        self.assertEqual(rows[0]['state'],'observed')
        self.assertEqual(outcome.scan(122)[0]['successes'],2) # no new event proves nothing
        for n in range(10):
            self.append(json.dumps(dict(t='placement',phase='started',os='linux',epoch=130+n,machine='slow')))
        self.assertEqual(outcome.scan(140)[0]['state'],'reopened')

    def test_a_start_the_strong_machine_could_not_take_says_nothing_about_the_choice(self):
        self.register(required=1,placement=dict(events=10,machine='fast',min_share=.6))
        start=lambda n,machine,**kw:self.append(json.dumps(dict(t='placement',phase='started',os='linux',epoch=101+n,machine=machine,**kw)))
        for n in range(8): start(n,'slow',refused={'fast':'no free core'}) if n%2 else start(n,'slow',busy={'fast':'at its cap'})
        for n in range(8,18): start(n,'fast' if n<15 else 'slow',refused={'other':'boundary'})
        self.assertEqual(outcome.scan(130)[0]['state'],'observed')
    def test_completion_hook_requires_proof_but_progress_and_questions_pass(self):
        ask=dict(id='ask',session='session',verdict='done',ask='fix worker allocation')
        payload=dict(hook_event_name='Stop',session_id='session',cwd=str(self.root),last_assistant_message='Fixed.')
        with mock.patch.object(obligations,'_ledger_text',return_value='ledger'), \
             mock.patch.object(obligations,'ledger_asks',return_value=[]), \
             mock.patch.object(obligations,'ask_verdicts',return_value=[ask]):
            self.assertEqual(obligations.hook(payload),'')
            for claim in ('Landed. Tests green.','Shipped, all tests pass.','Done; observation pending.'):
                self.assertTrue(outcome.completion_problem(self.root,'session',claim),claim)
            self.assertEqual(obligations.hook(dict(payload,last_assistant_message='Landed.\nReal-use verification pending.')),'')
            self.assertEqual(obligations.hook(dict(payload,last_assistant_message='Landed, unverified; observation pending.')),'')
            self.assertEqual(obligations.hook(dict(payload,last_assistant_message='Tests completed; next I will deploy.')),'')
            row=self.register(required=1)
            pos=self.append('customer journey succeeded')
            outcome.observe(row['id'],pos,'succeeded','pass')
            self.assertEqual(obligations.hook(payload),'')
        with mock.patch.object(obligations,'_ledger_text',return_value='ledger'), \
             mock.patch.object(obligations,'ledger_asks',return_value=[]), \
             mock.patch.object(obligations,'ask_verdicts',return_value=[dict(ask,id='old',closed_at=100),dict(ask,id='q',verdict='answered',ts=200,ask='why was it merged?')]):
            self.assertEqual(obligations.hook(dict(payload,last_assistant_message='It merged because the queue accepted it.')),'')
        with mock.patch.object(obligations,'_ledger_text',return_value='ledger'), \
             mock.patch.object(obligations,'ledger_asks',return_value=[]), \
             mock.patch.object(obligations,'ask_verdicts',return_value=[dict(ask,verdict='answered',ask='why is this slow?')]):
            self.assertEqual(obligations.hook(payload),'')
    def test_missing_observation_is_measured_as_a_miss(self):
        asks=[dict(verdict='done',session='session',id='ask',closed_at=105)]
        self.assertEqual(outcome.metrics(asks)['observedBeforeCloseRatio'],0)
        self.assertFalse(outcome.metrics(asks)['observedBeforeCloseSloMet'])
        self.assertIsNone(outcome.metrics([])['observedBeforeCloseRatio'])
    def test_all_contributing_commit_outcomes_survive_collection(self):
        bodies='Outcome: follow-up control holds\nObserve: next 3 uses within 24 hours\n\nOutcome: intended result holds\nObserve: next 10 real events within 24 hours\n'
        fields=outcome.metadata(bodies)
        self.assertIn('follow-up control holds',fields['outcome'])
        self.assertIn('intended result holds',fields['outcome'])
        self.assertIn('next 10 real events',fields['observe'])
        self.assertNotIn('outcome',outcome.metadata('Outcome:\nObserve: next 3 uses within 24 hours'))

    def test_future_dependency_parks_without_proof_then_resumes_on_event(self):
        row=self.register(within_h=1,required=1);ident=row['id']
        wait=dict(owner='t6',by=90000,trigger='human merge decision',next_observation='inspect next deployed real use',
                  reason='requested change is held for human review')
        for key in wait:
            with self.assertRaises(ValueError):outcome.park(ident,**dict(wait,**{key:''}))
        parked=outcome.park(ident,**wait,now=101)
        self.assertEqual((parked['owner'],parked['waiting']['terminal']),('sub-orchestrator:exports','t6'),'a terminal ends, its area stays')
        self.assertEqual(parked['state'],'pending')
        self.assertFalse(outcome.verdict('session','ask'))
        self.assertEqual(outcome.scan(8000)[0]['state'],'pending')
        context=outcome.pending_context('session','')[0][1]
        for word in ('parked, unobserved','sub-orchestrator:exports','human merge decision','next deployed real use'):
            self.assertIn(word,context)
        self.assertEqual(outcome.pending_context('other-session','t6')[0][1],context)
        pos=self.append('customer journey succeeded')
        with self.assertRaisesRegex(ValueError,'resume'):outcome.observe(ident,pos,'succeeded','pass',8001)
        with self.assertRaisesRegex(ValueError,'resume'):outcome.reset(ident,8001)
        with self.assertRaises(ValueError):outcome.resume(ident,'',8001)
        resumed=outcome.resume(ident,'merge and deploy receipts',8002)
        self.assertNotIn('waiting',resumed)
        self.assertEqual(resumed['due_at'],11602)
        self.assertFalse(outcome.verdict('session','ask'))
        with self.assertRaisesRegex(ValueError,'baseline'):outcome.observe(ident,pos,'succeeded','pass',8003)
        pos=self.append('customer journey succeeded after deploy')
        self.assertEqual(outcome.observe(ident,pos,'succeeded','pass',8004)['state'],'observed')

    def test_failure_while_parked_reopens_instead_of_hiding_the_miss(self):
        row=self.register()
        outcome.park(row['id'],'t6','merge decision','next real use','held by human',101,by=90000)
        pos=self.append('customer use failed')
        failed=outcome.observe(row['id'],pos,'failed','fail',102)
        self.assertEqual(failed['state'],'reopened')
        self.assertNotIn('waiting',failed)
        with self.assertRaisesRegex(ValueError,'pending'):outcome.park(row['id'],'t6','merge','next use','held',101,by=90000)

    def test_orchestrator_stop_pattern_36_asks_120_status_turns_never_loops(self):
        # Shape and status lines recovered from the actual long-running parent session.
        asks=[dict(id='ask-'+str(i),session='session',verdict='done',closed_at=100,
                   ask='deliver requested change') for i in range(36)]
        statuses=('Every item stays open until it is seen working in real use, and nothing has been merged.',
                  'Nothing in this-repo has been merged.', 'No PRs have been merged.',
                  'Work has not yet been deployed.', 'No change since the last update.',
                  'Landed, unverified; real-use observation pending.')
        payload=dict(hook_event_name='Stop',session_id='session',cwd=str(self.root))
        with mock.patch.object(obligations,'_ledger_text',return_value='ledger'), \
             mock.patch.object(obligations,'ledger_asks',return_value=[]), \
             mock.patch.object(obligations,'ask_verdicts',return_value=asks):
            for i in range(120):
                self.assertEqual(obligations.hook(dict(payload,last_assistant_message=statuses[i%len(statuses)])),'')
            self.assertEqual(obligations.hook(dict(payload,last_assistant_message='Done.')),'')
            for i in range(120):
                self.assertEqual(obligations.hook(dict(payload,last_assistant_message='Done.',stop_hook_active=bool(i%2))),'')
            self.assertEqual(outcome.metrics(asks)['observedBeforeCloseRatio'],0)
            asks.append(dict(asks[-1],id='ask-new'))
            self.assertEqual(obligations.hook(dict(payload,last_assistant_message='Done.')),'')



    def test_36_parked_records_pass_the_first_stop_even_after_an_earlier_notice(self):
        for prior_notice in (False,True):
            sid='parked-session-'+str(prior_notice)
            asks=[dict(id='ask-'+str(i),session=sid,verdict='done',closed_at=100,
                       ask='deliver requested change') for i in range(36)]
            records=[outcome.register(sid,a['id'],'the first export opens','next real use after deploy',
                                      live_log=str(self.log),owner='parent',now=100) for a in asks]
            payload=dict(hook_event_name='Stop',session_id=sid,cwd=str(self.root))
            with self.subTest(prior_notice=prior_notice), \
                 mock.patch.object(obligations,'_ledger_text',return_value='ledger'), \
                 mock.patch.object(obligations,'ledger_asks',return_value=[]), \
                 mock.patch.object(obligations,'ask_verdicts',return_value=asks):
                if prior_notice:
                    self.assertEqual(obligations.hook(dict(payload,last_assistant_message='Landed. Tests green.')),'')
                for row in records:
                    outcome.park(row['id'],'t6','human merge followed by deploy','inspect first production run',
                                 'parent confirmed current human merge hold',101,by=90000)
                # The real incident mentioned another landed fix while all historical proof was parked.
                claims=('A preview config fix landed. Its phone-login check waits for the next actual phone test.',
                        'Landed. Tests green.','Done.')
                for i in range(120):
                    self.assertEqual(obligations.hook(dict(payload,last_assistant_message=claims[i%len(claims)])),'')
                self.assertEqual(outcome.metrics(asks)['observedBeforeCloseRatio'],0)
                for row in records:
                    self.assertFalse(outcome.verdict(sid,row['ask']))
                    self.assertEqual(outcome.read()[row['id']]['state'],'pending')
                outcome.resume(records[0]['id'],'actual merge and deployment receipts',102)
                problem=outcome.completion_problem(self.root,sid,'Done.')
                self.assertIn('ask-0',problem)
                self.assertNotIn('ask-1,',problem)
                self.assertEqual(obligations.hook(dict(payload,last_assistant_message='Done.')),'')

    def test_parked_latest_open_ask_is_quiet_but_incomplete_wait_metadata_is_not_exempt(self):
        row=self.register()
        ask=dict(id='ask',session='session',verdict='open',ask='deliver requested change')
        with mock.patch.object(obligations,'_ledger_text',return_value='ledger'), \
             mock.patch.object(obligations,'ledger_asks',return_value=[]), \
             mock.patch.object(obligations,'ask_verdicts',return_value=[ask]):
            outcome.park(row['id'],'t6','merge and deploy','next actual use','actual human hold',101,by=90000)
            self.assertEqual(outcome.completion_problem(self.root,'session','Done.'),'')
            for wait in ({}, {'trigger':'merge','next':'check','reason':''}, ['not valid metadata']):
                with outcome.transaction() as data:data[row['id']]['waiting']=wait
                self.assertTrue(outcome.completion_problem(self.root,'session','Done.'))
            with outcome.transaction() as data:
                data[row['id']].update(waiting=dict(trigger='merge',next='check',reason='human hold'),state='reopened')
            self.assertTrue(outcome.completion_problem(self.root,'session','Done.'))

    def test_record_without_live_log_names_reset_then_observes_once_bound(self):
        ident=outcome.register('session','ask','the export opens','next 3 uses within 24 h',now=100)['id']
        with self.assertRaisesRegex(ValueError,'reset <id> --live-log'):outcome.observe(ident,0,'ok','pass',101)
        outcome.reset(ident,now=102,live_log=str(self.log))
        pos=self.append('customer journey succeeded')
        self.assertEqual(outcome.observe(ident,pos,'succeeded','pass',103)['successes'],1)
    def test_missing_fields_and_changed_registration_refuse(self):
        with self.assertRaises(ValueError):outcome.register('s','a','','later')
        self.register()
        with self.assertRaises(ValueError):outcome.register('session','ask','different','later')

    def reads(self, *checks, **over):
        """A landing read by these checks instead of the full suite."""
        got=mock.patch.object(outcome,'SUITE_READS',[dict(dict(id='count',source='orchestrator-log.jsonl',cadence_seconds=300,deadline_seconds=3600),**c,**over) for c in checks])
        got.start();self.addCleanup(got.stop)

    def test_a_check_reads_its_own_event_after_the_landing(self):
        source = self.root/'orchestrator-log.jsonl'
        source.write_text(json.dumps(dict(t='observation-sample',epoch=90,count=8))+'\n')
        self.reads(dict(deadline_seconds=1800,check=dict(where={'t':'observation-sample'},field='count',op='ge',value=3)))
        body='Outcome: reads live counts'
        prepared=outcome.arm_config_observation(self.root,'abc',body,now=95)
        self.assertTrue(prepared['staged'])
        with source.open('a') as fh:
            fh.write(json.dumps(dict(t='observation-sample',epoch=98,count=100))+'\n')
        outcome.scan_acceptance(now=99)
        self.assertEqual(outcome.read()[prepared['id']]['criteria'][0]['checks'],[])
        row=outcome.config_landed(self.root,'abc',body,now=100)
        outcome.scan_acceptance(now=110)
        self.assertEqual(outcome.read()[row['id']]['criteria'][0]['checks'],[])
        with source.open('a') as fh:
            fh.write((json.dumps(dict(t='other-native-event',epoch=114))+'\n')*80)
            fh.write(json.dumps(dict(t='observation-sample',epoch=115,count=50,mode='fixture'))+'\n')
            fh.write(json.dumps(dict(t='observation-sample',epoch=155,count=2))+'\n')
        outcome.scan_acceptance(now=411)
        parsed=outcome.read()[row['id']]
        check=parsed['criteria'][0]['checks'][0]
        self.assertEqual((check['event_at'],check['at'],check['result']),(155,411,'fail'))
        self.assertEqual(parsed['state'],'reopened')
        self.assertEqual(parsed['first_due_at'],100+24*3600)

    def test_acceptance_scan_budget_preserves_next_offset(self):
        self.log.write_text('{"t":"other","epoch":101}\n{"t":"real","epoch":102,"count":1}\n')
        c=dict(live_log=str(self.log),source='orchestrator-log.jsonl',registered_at=100,offset=0,cadence_seconds=300,
               check=dict(where={'t':'real'},field='count',op='ge',value=1))
        with mock.patch.object(outcome.time,'monotonic',side_effect=[0,2]):
            outcome.scan_criterion(c,105,deadline=1)
        self.assertEqual(c['offset'], self.log.read_bytes().index(b'\n')+1)
        self.assertNotIn('checks',c)
        self.assertIn('budget',c['read_state'])
        outcome.scan_criterion(c,110,deadline=outcome.time.monotonic()+1,max_bytes=3)
        self.assertIn('budget',c['read_state'])
        outcome.scan_criterion(c,115,deadline=outcome.time.monotonic()+1)
        self.assertEqual((c['checks'][0]['event_at'],c['checks'][0]['at']), (102,115))
        with outcome.transaction():
            self.assertEqual(outcome.scan_acceptance()['reason'],'outcome store busy')

    def test_window_dedup_and_later_failure_replace_success(self):
        self.log.write_text('')
        c=dict(live_log=str(self.log),source='orchestrator-log.jsonl',registered_at=100,cycle_at=100,offset=0,
               cadence_seconds=300,check=dict(where={'t':'real'},field='count',op='ge',value=1))
        for at,count in [(101,1),(102,1),(103,0),(401,1)]:
            with self.log.open('a') as f:f.write(json.dumps(dict(t='real',epoch=at,count=count))+'\n')
        for _ in range(4):outcome.scan_criterion(c,500,deadline=outcome.time.monotonic()+1)
        self.assertEqual([(h['window_id'],h['result']) for h in c['checks']],[(0,'fail'),(1,'pass')])
        self.assertEqual(c['checks'][0]['checked_at'],500)

    def test_delayed_failure_in_previous_window_reopens_and_preserves_reader_time(self):
        body='Outcome: observed result'
        self.reads(dict(check=dict(where={'t':'live'},field='n',op='ge',value=1)))
        row=outcome.config_landed(self.root,'a'*40,body,now=100)
        log=Path(outcome.read()[row['id']]['criteria'][0]['live_log'])
        for event,detected,value in [(101,105,1),(401,405,1),(110,705,0)]:
            with log.open('a') as stream:stream.write(json.dumps(dict(t='live',epoch=event,n=value))+'\n')
            result=outcome.scan_acceptance(detected)
        state=outcome.read()[row['id']]
        self.assertEqual(state['state'],'reopened')
        self.assertEqual(result['incidents'][0]['failed_at'],110)
        self.assertEqual(result['incidents'][0]['detected_at'],705)
        self.assertEqual(state['criteria'][0]['checks'][0]['first_read']['at'],105)

    def test_a_transaction_that_changes_nothing_writes_nothing_and_starts_no_pass(self):
        """31 Dec 2026: 7 of 19 writes in three minutes changed nothing, and each started a pass over all lists."""
        import config_db
        with outcome.transaction() as data:data['x']={'state':'pending'}
        before=outcome.state_path().stat().st_ino
        with mock.patch.object(config_db,'share_items') as shared:
            with outcome.transaction() as data:data['x']=dict(data['x'])
            self.assertEqual((shared.call_count,outcome.state_path().stat().st_ino),(0,before))
            with outcome.transaction() as data:data['x']['state']='met'
            self.assertEqual((shared.call_count,outcome.read()['x']['state']),(1,'met'))

    def test_prearm_missing_producer_busy_store_and_native_recovery(self):
        body='Outcome: actual result'
        with outcome.transaction(), mock.patch.object(outcome,'LANDING_WAIT_S',0):
            with self.assertRaises(BlockingIOError):outcome.arm_config_observation(self.root,'a'*40,body,now=100)
        held,free=threading.Event(),threading.Event()
        def hold():
            with outcome.transaction():held.set();free.wait(10)
        other=threading.Thread(target=hold);other.start();held.wait(10);threading.Timer(.4,free.set).start()
        self.assertTrue(outcome.arm_config_observation(self.root,'b'*40,body,now=100)['id'],'a landing waits for a store in use')
        other.join()
        row=outcome.arm_config_observation(self.root,'a'*40,body,now=100)
        self.assertIsNone(row['criteria'][0]['inode'])
        import kpi
        with mock.patch.object(kpi,'config_landing_history',return_value=[dict(result='landed',sha='a'*40,landed_at=101)]):
            outcome.recover_config_landings(110)
        recovered=outcome.read()[row['id']]
        self.assertFalse(recovered['staged'])
        self.assertEqual(recovered['landed_at'],101)

    def armed(self, bodies, sha='a'*40, now=1000):
        outcome.arm_config_observation('/r',sha,bodies,now=now)
        outcome.config_landed('/r',sha,bodies,now=now)
        return outcome.record_id('config',sha)

    def native(self, *events):
        log=outcome.source_path('orchestrator-log.jsonl')
        log.parent.mkdir(parents=True,exist_ok=True)
        with log.open('a') as f:
            f.writelines(json.dumps(e)+'\n' for e in events)

    REVERT='revert(config): x\n\nMain is usable again.\n'

    def test_a_landing_that_names_nothing_to_watch_is_read_by_the_next_full_suite(self):
        self.native(dict(t='post-merge-suite',epoch=900,result='fail'))
        with mock.patch.object(outcome,'own_misses'):
            good,bad=self.armed(self.REVERT),self.armed(self.REVERT,'b'*40,5000)
            self.native(dict(t='post-merge-suite',epoch=1500,result='pass'))
            outcome.scan_acceptance(now=4700)
            self.assertEqual(outcome.read()[good]['state'],'observed')
            self.native(dict(t='post-merge-suite',epoch=5500,result='fail'))
            outcome.scan_acceptance(now=9000)
        self.assertEqual(outcome.read()[bad]['state'],'reopened')

    def test_a_failure_from_before_a_judgement_never_undoes_it(self):
        """28 Dec 2026: two rows judged on 27 Dec were to open again a day later on the failure they had been judged on."""
        with mock.patch.object(outcome,'own_misses'):
            replaced,holds=self.armed(self.REVERT),self.armed(self.REVERT,'b'*40)
            self.native(dict(t='post-merge-suite',epoch=1500,result='fail'))
            outcome.scan_acceptance(now=4700)
            self.assertEqual({outcome.read()[i]['state'] for i in (replaced,holds)},{'reopened'})
            with outcome.transaction() as data:
                for ident,result in ((replaced,'superseded'),(holds,'holds')):
                    data[ident]['history'].append(dict(result=result,at=5000,judged=True))
                    data[ident].update(state='observed',observed_at=5000)
            outcome.scan_acceptance(now=200000)
            self.assertEqual({outcome.read()[i]['state'] for i in (replaced,holds)},{'observed'},'old failure, old deadline')
            self.native(dict(t='post-merge-suite',epoch=210000,result='fail'))
            outcome.scan_acceptance(now=300000)
        rows=outcome.read()
        self.assertEqual((rows[replaced]['state'],rows[holds]['state']),('observed','reopened'),'only a new failure opens the one that holds')

    LINES='fix(x): y\n\nObserve: within 7 days of the landing, a stop is followed by its reason within 10 minutes.\nObserve: the next list within 2 days.\n'

    def test_each_observe_line_keeps_its_own_time_and_verdict(self):
        """30 Dec 2026: the shortest "within" of all lines decided, so a landing was called late 13 minutes after it."""
        day=86400;home=self.root/'config';home.mkdir();on_main(home);(home/'report.md').write_text('seen\n')
        with mock.patch.dict(os.environ,AGENT_HOME=str(home)),mock.patch.object(outcome,'own_misses'):
            ident=self.armed(self.LINES);row=lambda:outcome.read()[ident]
            self.assertEqual([x['within_h'] for x in row()['looks']],[168,48])
            outcome.scan(1000+800);self.assertEqual(row()['state'],'pending','10 minutes describe the case, not the date')
            outcome.scan(1000+2*day+1);self.assertEqual(row()['state'],'reopened')
            self.assertIn('look 2: the next list',row()['history'][-1]['reason'])
            text=outcome.list_text([row()],1000+2*day+1)
            self.assertIn('look 2 of 2: the next list',text);self.assertIn('--look 2',text)
            with self.assertRaisesRegex(ValueError,'2 looks'):outcome.judge(ident,'holds','report.md:1',now=3*day,look=3)
            outcome.judge(ident,'holds','report.md:1',now=3*day,look=2)
            self.assertEqual((row()['state'],row()['due_at']),('pending',1000+7*day),'the other line waits for its own date')
            self.assertIn('look 2',outcome.settled_miss(row()))
            outcome.scan(1000+7*day+1);self.assertIn('look 1:',row()['history'][-1]['reason'])
            self.assertEqual(row()['state'],'reopened','a line nobody saw is still late')
            outcome.judge(ident,'holds','report.md:1',now=8*day,look=1)
            self.assertEqual(row()['state'],'observed')
            outcome.reset(ident,now=9*day);self.assertEqual(row()['due_at'],11*day,'a reset watches every line again')

    def test_a_row_closes_only_when_every_line_has_its_verdict(self):
        """30 Dec 2026: one verdict closed a parked row of three lines, since its lines had no dates."""
        import kpi
        home=self.root/'config';home.mkdir();base=on_main(home);(home/'report.md').write_text('seen\n')
        git=lambda *a:subprocess.run(['git','-C',str(home),'-c','user.email=f@example.com','-c','user.name=F',*a],capture_output=True,text=True,check=True).stdout.strip()
        git('commit','-q','--allow-empty','-m',self.LINES+'Observe: the third within 3 days.\n');sha=git('rev-parse','HEAD')
        with mock.patch.dict(os.environ,AGENT_HOME=str(home)),mock.patch.object(outcome,'own_misses'):
            ident=self.armed(self.LINES,sha);row=lambda:outcome.read()[ident]
            with outcome.transaction() as data:
                data[ident].pop('looks');data[ident]['range_base']=base
            outcome.park(ident,'orchestrator',by='1970-02-01',next_observation='the third',now=1500)
            outcome.scan(2000)
            self.assertEqual([x.get('due_at') for x in row()['looks']],[1000+n*86400 for n in (7,2,3)],'a parked row has its dates too')
            self.assertTrue(row()['waiting'],'and still waits')
            with outcome.transaction() as data:
                for look in data[ident]['looks']:look.pop('due_at')
            counted=lambda:kpi.checks_judged({ident:row()},0,10**9)
            with self.assertRaisesRegex(ValueError,'3 lines are open.*--look'):outcome.judge(ident,'holds','report.md:1',now=2500)
            self.assertNotIn('holds',[h['result'] for h in row()['history']])
            for look in (1,3):
                outcome.judge(ident,'holds','report.md:1',now=3000,look=look)
                self.assertEqual((row()['state'],bool(row()['waiting']),counted()),('pending',True,0),'lines without a verdict are left')
            outcome.judge(ident,'holds','report.md:1',now=3000)  # one line is left, so it is the one that is meant
            self.assertEqual((row()['state'],counted()),('observed',1))

    def test_the_time_of_one_line(self):
        for line,hours in (('within 7 days of the landing, an answer within 10 minutes',168),('an answer within 10 minutes, within 3 days after the landing',72),
                           ('next 3 uses within 24 hours',24),('within 2 hours or within 3 days',2),('the next start',24),
                           ('its first case within 24 hours, the numbers again within 90 days',24),('seen by 1970-01-03, all of it within 9 days',None)):
            hours=hours or datetime.datetime(1970,1,3).timestamp()/3600
            self.assertEqual(outcome.look_within_h(line,0),hours,line)

    def test_a_row_from_before_gets_its_lines_and_a_false_late_waits_again(self):
        home=self.root/'config';home.mkdir();base=on_main(home)
        git=lambda *a:subprocess.run(['git','-C',str(home),'-c','user.email=f@example.com','-c','user.name=F',*a],capture_output=True,text=True,check=True).stdout.strip()
        git('commit','-q','--allow-empty','-m',self.LINES);sha=git('rev-parse','HEAD')
        with mock.patch.dict(os.environ,AGENT_HOME=str(home)),mock.patch.object(outcome,'own_misses'):
            ident=self.armed(self.LINES,sha)
            with outcome.transaction() as data:
                row=data[ident];row.pop('looks');row.update(range_base=base,within_h=1/6,due_at=1600)
                outcome.reopen(row,'observation deadline missed; inspect',1800)
            outcome.scan(2000)
            row=outcome.read()[ident]
            self.assertEqual((row['state'],[x['within_h'] for x in row['looks']],row['due_at']),('pending',[168,48],1000+2*86400))
            self.assertEqual(outcome.put_off(row),[],'the correction puts nothing off')
        store=self.root/'store';store.mkdir()
        with mock.patch.dict(os.environ,AGENT_HOME=str(store)):
            outcome.own_misses([dict(row,state='reopened')],2000,store);outcome.own_misses([row],2001,store)
        self.assertEqual(obligations.store_state(store)[0]['outcome-'+ident]['state'],'closed','its open miss goes with it')

    def test_a_row_whose_signal_a_landing_took_out_goes_to_a_reader(self):
        """30 Dec 2026: three rows stood red on a signal that a later landing had taken out without an `Ends:` line."""
        home=self.root/'config';home.mkdir();on_main(home);(home/'bin').mkdir()
        def commit(at,body):
            (home/'bin'/'links.py').write_text(body);env=dict(os.environ,GIT_COMMITTER_DATE=f'@{at} +0000',GIT_AUTHOR_DATE=f'@{at} +0000')
            for args in (('add','-A'),('commit','-q','-m','x')):
                subprocess.run(['git','-C',str(home),'-c','user.email=f@example.com','-c','user.name=F',*args],check=True,env=env)
            return subprocess.run(['git','-C',str(home),'rev-parse','HEAD'],capture_output=True,text=True).stdout.strip()
        def row(sha,*extra):
            ident=self.armed(self.REVERT,sha*40,1000)
            with outcome.transaction() as data:
                suite=data[ident]['criteria'][0]
                data[ident]['criteria']+=[dict(suite,id=name,check=dict(where=dict(t=kind),field='unlinked',op='eq',value=0)) for name,kind in extra]
            return ident
        state=lambda ident:outcome.read()[ident]['state']
        commit(500,'signal("links-seen", unlinked=0)\nsignal("sums-seen", unlinked=0)\n')
        with mock.patch.dict(os.environ,AGENT_HOME=str(home)),mock.patch.object(outcome,'own_misses'):
            red,never,failed,both=row('a',('links','links-seen')),row('c',('built','put-together')),row('d',('sums','sums-seen')),row('e',('sums','sums-seen'),('links','links-seen'))
            with outcome.transaction() as data:
                for ident in (red,both):data[ident]['criteria'][-1]['cycle_due_at']=4000  # nobody wrote one by then
            self.native(dict(t='post-merge-suite',epoch=1500,result='pass'),dict(t='sums-seen',epoch=1600,unlinked=4))
            outcome.scan_acceptance(now=4700)
            self.assertEqual([state(i) for i in (red,failed,both)],['reopened']*3,'their signals are still written')
            sha=commit(5000,'signal("other")\n')
            with mock.patch.object(outcome,'repo_of',lambda row:self.root/'nowhere'):
                outcome.scan_acceptance(now=8000)
            self.assertEqual(state(red),'reopened','git does not answer: nothing is gone')
            outcome.scan_acceptance(now=9000)
            held=outcome.read()[red]
            self.assertEqual((held['state'],held['history'][-1]['result']),('pending','signal gone'))
            self.assertIn('its signal is gone since '+sha[:12],outcome.settled_miss(held))
            self.assertEqual(outcome.past_date(held,9000),9000,'it is on the list of the reader')
            self.assertIn('links: its signal is gone since '+sha[:12],outcome.list_text([held],9000))
            for ident in (failed,both):
                bad=outcome.read()[ident]
                self.assertEqual((bad['state'],outcome.settled_miss(bad)),('reopened',''),'it was seen to fail: that is no missed date')
                self.assertEqual(outcome.past_date(bad,9000),9000,'the reader has it at once')
                self.assertIn('sums: it failed, and its signal is gone since '+sha[:12],outcome.list_text([bad],9000))
            with mock.patch.object(outcome,'builder_of',lambda row:'another'):
                self.assertEqual(outcome.judge(both,'superseded','taken out by '+sha,now=9001)['state'],'observed')
            outcome.scan_acceptance(now=12700)
            self.assertEqual([state(i) for i in (failed,both)],['reopened','observed'])
            outcome.scan_acceptance(now=1000+90000)
            self.assertEqual([state(i) for i in (red,never)],['pending','reopened'],'a name no commit took out still has its date')
            self.native(dict(t='post-merge-suite',epoch=95000,result='fail'))
            outcome.scan_acceptance(now=99000)
            self.assertEqual(state(red),'reopened','what can still be read decides')
            self.assertIsNone(outcome.for_a_reader(outcome.read()[red]),'and its failure is a repair')
            outcome.reset(red,now=100000);self.native(dict(t='post-merge-suite',epoch=100500,result='pass'));outcome.scan_acceptance(now=104000)
            self.assertEqual(state(red),'pending','nothing read it, so nothing calls it good')
            with mock.patch.object(outcome,'builder_of',lambda row:'another'):
                self.assertEqual(outcome.judge(red,'superseded','taken out by '+sha,now=104001)['state'],'observed')

    def test_one_commit_is_searched_once_for_a_name_and_every_new_name_or_commit_is_searched(self):
        home=self.root/'config';home.mkdir();on_main(home);(home/'bin').mkdir()
        def commit(body):
            (home/'bin'/'links.py').write_text(body)
            for args in (('add','-A'),('commit','-q','-m','x')):
                subprocess.run(['git','-C',str(home),'-c','user.email=f@example.com','-c','user.name=F',*args],check=True)
        commit('signal("one")\n')
        run=subprocess.run
        with mock.patch.object(outcome.subprocess,'run',side_effect=run) as ran:
            asked=lambda *kinds:outcome.written_signals(home,'main',set(kinds))
            searched=lambda:sum('grep' in call.args[0] for call in ran.call_args_list)
            self.assertEqual((asked('one','two'),asked('one'),asked('two','one'),searched()),({'one'},{'one'},{'one'},1))
            self.assertEqual((asked('one','other'),searched()),({'one'},2),'a new name is searched')
            commit('signal("two")\n')
            self.assertEqual((asked('one','two'),searched()),({'two'},3),'a new commit is searched')

    def test_a_criterion_a_landing_ended_holds_no_row_open_while_its_signal_stays_unwritten(self):
        """30 Dec 2026: three rows stayed red on a signal that Simon's order had taken out the day before, and no reset could close them."""
        home=self.root/'config';home.mkdir();on_main(home);(home/'bin').mkdir()
        def commit(text,at,body):
            (home/'bin'/'links.py').write_text(body);env=dict(os.environ,GIT_COMMITTER_DATE=f'@{at} +0000',GIT_AUTHOR_DATE=f'@{at} +0000')
            for args in (('add','-A'),('commit','-q','-m',text)):
                subprocess.run(['git','-C',str(home),'-c','user.email=f@example.com','-c','user.name=F',*args],check=True,env=env)
        def row(sha,at,*extra):
            ident=self.armed(self.REVERT,sha*40,at)
            with outcome.transaction() as data:
                suite=data[ident]['criteria'][0]
                data[ident]['criteria']+=[dict(suite,id=name,check=dict(where=dict(t='links-seen'),field='unlinked',op='eq',value=0)) for name in extra]
            return ident
        state=lambda ident:outcome.read()[ident]['state']
        git_head=lambda:subprocess.run(['git','-C',str(home),'rev-parse','HEAD'],capture_output=True,text=True).stdout.strip()
        commit('one',500,'signal("links-seen", unlinked=0)\n')
        with mock.patch.dict(os.environ,AGENT_HOME=str(home)),mock.patch.object(outcome,'own_misses'):
            red,told,late=row('a',1000,'links'),row('f',1000,'links'),row('1',1000,'links')
            with outcome.transaction() as data:data[late]['criteria'][1].update(offset=10**6,inode=None,cycle_due_at=4000)  # it finds none by then
            self.native(dict(t='post-merge-suite',epoch=1500,result='pass'),dict(t='links-seen',epoch=1600,unlinked=4))
            outcome.scan_acceptance(now=4700)
            self.assertEqual([state(red),state(told),state(late)],['reopened']*3,'the signal is still written')
            commit('two\n\nEnds: links: the writer went, on his order of 29 Dec\n',5000,'signal("other")\n')
            both,kept,only,later=row('b',4800,'links'),row('c',4800,'links','not-ended'),row('d',4800,'links'),row('e',6000,'links')
            with outcome.transaction() as data:
                data[only]['criteria'].pop(0)
            outcome.reset(red,now=6000)
            self.native(dict(t='post-merge-suite',epoch=6500,result='pass'))
            outcome.scan_acceptance(now=9700)
            self.assertEqual([state(i) for i in (red,both,kept,only,later)],['observed','observed','pending','pending','pending'],
                             'what is read decides; a row with nothing left to read is never called good')
            self.assertEqual(outcome.read()[red]['history'][-1]['ended'],['links'])
            bad=outcome.read()[told]
            self.assertEqual((bad['state'],outcome.settled_miss(bad),bool(outcome.past_date(bad,9700))),('reopened','',True),'seen to fail: only a judgement or a reset ends that')
            self.assertEqual(state(late),'observed','nobody saw it in time, and the landing says why')
            with mock.patch.object(outcome,'builder_of',lambda row:'another'):
                self.assertEqual(outcome.judge(told,'superseded','taken out by '+git_head(),now=9701)['state'],'observed')
            outcome.scan_acceptance(now=4800+90000)
            self.assertEqual([state(i) for i in (red,both,kept,only)],['observed','observed','pending','pending'],'the date counts only for what can still be read')
            self.assertTrue(outcome.past_date(outcome.read()[kept],4800+90000),'what no landing ended goes to a reader')
            commit('three',95000,'signal("links-seen", unlinked=0)\n')
            self.assertEqual(outcome.ended_criteria(outcome.read().values()),set(),'taken back: the signal is written again')
            with mock.patch.object(outcome,'repo_of',lambda row:self.root/'nowhere'):
                self.assertEqual(outcome.ended_criteria(outcome.read().values()),set(),'git does not answer: nothing has ended')

    def test_a_reader_that_is_behind_reads_on_and_never_counts_as_a_miss(self):
        self.native(dict(t='x',epoch=1))
        ident=self.armed(self.REVERT)
        self.native(*[dict(t='other',epoch=1100,n=n) for n in range(20000)],dict(t='post-merge-suite',epoch=1500,result='pass'))
        real=outcome.scan_criterion
        with mock.patch.object(outcome,'own_misses'):
            with mock.patch.object(outcome,'scan_criterion',lambda c,at,deadline:real(c,at,deadline=deadline,max_bytes=4096)):
                outcome.scan_acceptance(now=1000+90000)
            row=outcome.read()[ident]
            self.assertEqual((row['state'],row['criteria'][0]['next_read_at']),('pending',91000))
            outcome.scan_acceptance(now=91001)
        self.assertEqual(outcome.read()[ident]['state'],'observed','20,000 records in one pass')

    def test_only_a_row_without_a_reader_is_closed_by_hand_and_only_on_named_evidence(self):
        home=self.root/'config';home.mkdir();landed=on_main(home);(home/'report.md').write_text('a\n\n40 of 40\n')
        env=mock.patch.dict(os.environ,AGENT_HOME=str(home));env.start();self.addCleanup(env.stop)
        read=self.armed(self.REVERT)
        old=outcome.register('config','c'*40,'x','within 1 hour',sha='c'*40,now=1)['id']
        for ident,evidence in ((read,'report.md:3'),(old,'looks fine')):
            with self.assertRaises(ValueError):
                outcome.judge(ident,'holds',evidence)
        with self.assertRaises(ValueError):outcome.judge(read,'superseded','read again by '+landed)
        self.armed(self.REVERT,landed)
        self.assertEqual(outcome.judge(read,'superseded','read again by '+landed)['state'],'observed')
        self.assertEqual(outcome.judge(old,'holds','40 of 40 pull requests, report.md:3',now=9)['state'],'observed')

    def test_a_landing_that_says_a_criterion_ended_settles_the_row_that_waited_for_it(self):
        home=self.root/'config';home.mkdir();on_main(home)
        git=lambda *a:subprocess.run(['git','-C',str(home),'-c','user.email=f@example.com','-c','user.name=F',*a],capture_output=True,text=True,check=True).stdout.strip()
        base=git('rev-parse','HEAD')
        git('commit','-q','--allow-empty','-m','two\n\nEnds: copied: the copy went, his words of 27 Dec\n')
        last=git('rev-parse','HEAD')
        with mock.patch.dict(os.environ,AGENT_HOME=str(home)):
            row=dict(sha='a'*40,required=3,criteria=[dict(id='copied',registered_at=0)])
            later=dict(session='config',root=str(home),sha=last,range_base=base,criteria=[])
            again=lambda **over:outcome.reads_again(dict(row,**over),{'l':later},'ended by '+last)
            self.assertEqual((again(),again(criteria=[dict(id='copied',registered_at=0),dict(id='kept',registered_at=0)])),(True,False))
            since=lambda *results:[dict(id='copied',registered_at=0),dict(id='kept',cycle_at=100,checks=[dict(result='fail',at=50),*(dict(result=r,at=200) for r in results)])]
            self.assertEqual([again(criteria=since(*r)) for r in (('pass',)*3,('pass','pass'),('pass',)*3+('fail',))],[True,False,False],'only a failure from before the reset is over')


ASK_TS=1797865390.0  # 2026-12-21T15:03:10Z


def stamp(offset):
    import datetime
    return datetime.datetime.fromtimestamp(ASK_TS+offset,datetime.timezone.utc).isoformat().replace('+00:00','Z')


class MissesHaveAnOwner(unittest.TestCase):
    """23 Dec 2026: 35 landed changes had missed their real-use check, for up to eight days, and nobody had them."""

    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)

    def row(self,**kw):
        return dict(id='r1',session='config',sha='abcdef1234',state='reopened',outcome='cards are read',
                    history=[dict(result='fail',at=1,reason='criterion failed: cards')],**kw)

    def rows(self):
        import obligations
        return obligations.store_state(self.root)[0]

    def test_a_miss_is_one_owned_row_until_it_holds(self):
        outcome.own_misses([self.row()],100,self.root)
        outcome.own_misses([self.row()],200,self.root)
        import obligations
        self.assertEqual(len(obligations.store_rows(self.root)),1)
        held=self.rows()['outcome-r1']
        self.assertEqual((held['state'],held['owner']),('open','sub-orchestrator'))
        self.assertIn('criterion failed: cards',held['item'])
        outcome.own_misses([dict(self.row(),state='pending')],250,self.root)
        self.assertEqual(self.rows()['outcome-r1']['state'],'open','a new attempt is no proof yet')
        outcome.own_misses([dict(self.row(),state='observed',observed_at=290)],300,self.root)
        self.assertEqual(self.rows()['outcome-r1']['state'],'closed')

    def test_service_fault_row_keeps_the_home_role_route_without_state_proof(self):
        import agent_roles
        self.assertIsNotNone(getattr(agent_roles,'reply_route',None),'profile route helper missing')
        with mock.patch.object(agent_roles,'reply_route',return_value=dict(role='orchestrator',profile='fixture-home')):
            outcome.own_misses([self.row()],100,self.root)
        held=self.rows()['outcome-r1']
        self.assertEqual(held.get('reply_to'),dict(role='orchestrator',profile='fixture-home'))
        self.assertEqual((held['scope'],held['state'],held['evidence']),('config','open',''))

    def test_only_landed_config_changes_and_never_from_a_test_store(self):
        outcome.own_misses([dict(self.row(),session='a-chat'),self.row(staged=True)],100,self.root)
        self.assertEqual(self.rows(),{})
        with mock.patch.dict(os.environ,AGENT_OUTCOME_STATE=str(self.root/'o.json')):
            os.environ.pop('AGENT_HOME',None)
            with mock.patch('obligations.store_add') as add:
                outcome.own_misses([self.row()],100)
            add.assert_not_called()


class LandingBehaviourCheck(unittest.TestCase):
    """The landing's own outcome row lists the clauses to be read in real use."""

    def setUp(self):
        import ask_audit, auditor
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.repo=self.root/'repo';self.store=self.root/'store'
        env=mock.patch.dict(os.environ,AGENT_OUTCOME_STATE=str(self.root/'outcomes.json'),AGENT_AUDITOR_STATE=str(self.store),
                            GIT_AUTHOR_NAME='t',GIT_AUTHOR_EMAIL='t@example.test',GIT_COMMITTER_NAME='t',
                            GIT_COMMITTER_EMAIL='t@example.test')
        for patcher in (env,mock.patch.object(auditor,'STATE',self.store),
                        mock.patch.object(ask_audit,'land_history',lambda root=None:[])):
            patcher.start();self.addCleanup(patcher.stop)
        self.ask=ask_audit
        self.repo.mkdir();self.git('init','-q','-b','main');self.base=self.commit('start')
        self.git('checkout','-q','-b','config-update/unit')
        import config_branches
        config_branches.claim(self.repo,'config-update/unit','drafter-session')
        self.commit('one\n\nClause: 31, 37 (table row 6), and the older note\nOutcome: a table\nObserve: the next table within 1 day')
        self.head=self.commit('two\n\nClause: 31 and B7\nOutcome: a walk\nObserve: the next walk within 2 days')
        self.bodies=self.git('log','--format=%B',f'{self.base}..{self.head}')

    def git(self,*args):
        return subprocess.run(['git','-C',str(self.repo),*args],check=True,capture_output=True,text=True).stdout.strip()

    def commit(self,message):
        self.git('commit','-q','--allow-empty','-m',message);return self.git('rev-parse','HEAD')

    def test_clause_lines_name_numbers_and_ids_only(self):
        self.assertEqual(outcome.clause_numbers('Clause: 13, and fault a of the smoke test\nClause: 43 (row 6)\nClause: B7 & 5\nno Clause: 9'),
                         ['13','43','B7','5'])

    def test_the_live_landing_writes_its_check_on_its_own_row(self):
        outcome.arm_config_observation(self.repo,self.head,self.bodies,now=50,base=self.base)
        outcome.plan_behaviour(self.repo,self.head,self.base,self.bodies)
        self.assertEqual(self.ask.clause_rows(),{})  # nothing is reopened before it is live
        row=outcome.config_landed(self.repo,self.head,self.bodies,now=100)
        check=row['real_use']
        self.assertEqual(sorted(check['clauses']),['B7','C31','C37'])
        self.assertEqual(check['clauses']['C31'],'the next walk within 2 days; the next table within 1 day')
        self.assertEqual(check['clauses']['C37'],'the next table within 1 day')
        self.assertEqual((check['at'],check['kept'],len(outcome.read())),(100,{},1))
        logged=[json.loads(x) for x in (self.root/'orchestrator-log.jsonl').read_text().splitlines()]
        self.assertEqual([(r['sha'],r['listed'],r['failed']) for r in logged if r['t']=='behaviour-check'],[(self.head,3,0)])
        self.assertEqual(self.ask.clause_rows()['C31']['barred'],['drafter-session'])

    def test_a_landing_recovered_from_history_writes_it_too(self):
        outcome.arm_config_observation(self.repo,self.head,self.bodies,now=50,base=self.base)
        outcome.plan_behaviour(self.repo,self.head,self.base,self.bodies)
        import kpi
        with mock.patch.object(kpi,'config_landing_history',return_value=[dict(result='landed',sha=self.head,landed_at=100)]):
            outcome.recover_config_landings()
        self.assertEqual(sorted(outcome.read()[outcome.record_id('config',self.head)]['real_use']['clauses']),['B7','C31','C37'])

    def test_a_check_that_could_not_be_written_is_on_the_row_and_the_landing_stands(self):
        outcome.arm_config_observation(self.repo,self.head,self.bodies,now=50,base=self.base)
        with mock.patch.object(self.ask,'clause_path',side_effect=OSError('gone')), \
             mock.patch.dict(sys.modules,ask_audit=self.ask):
            row=outcome.config_landed(self.repo,self.head,self.bodies,now=100)
        self.assertEqual((row['staged'],row['real_use']['clauses']),(False,{}))
        self.assertIn('OSError: gone',row['real_use']['error'])
        gaps=outcome.behaviour_gaps(outcome.read(),{},200)
        self.assertEqual([(g['overdue'],g['key']) for g in gaps],[(True,'error')])

    def test_a_count_that_cannot_be_logged_leaves_the_check(self):
        import orchestrator_log
        outcome.arm_config_observation(self.repo,self.head,self.bodies,now=50,base=self.base)
        outcome.plan_behaviour(self.repo,self.head,self.base,self.bodies)
        with mock.patch.object(orchestrator_log,'_append',side_effect=OSError('full disk')):
            row=outcome.config_landed(self.repo,self.head,self.bodies,now=100)
        self.assertEqual((row['staged'],sorted(row['real_use']['clauses'])),(False,['B7','C31','C37']))

    def test_a_test_store_without_its_own_rows_writes_none(self):
        os.environ.pop('AGENT_AUDITOR_STATE')
        outcome.arm_config_observation(self.repo,self.head,self.bodies,now=50,base=self.base)
        self.assertNotIn('real_use',outcome.config_landed(self.repo,self.head,self.bodies,now=100))
        self.assertFalse((self.store/'clauses.json').exists())


class RecordedDependencies(unittest.TestCase):
    """The Stop check counts forwards and live dependencies already in the transcript (2026-12-21 Reviewer incident)."""
    ASK=dict(id='ask-fwd',session='session',verdict='none',ts=ASK_TS,ask='also reply to the client and investigate the two DMs')

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        env=mock.patch.dict(os.environ,AGENT_OUTCOME_STATE=str(self.root/'outcomes.json'),
                            TRANSCRIPT_INDEX_HOME=str(self.root/'index'))
        env.start();self.addCleanup(env.stop)
        self.transcript=self.root/'session.jsonl';self.transcript.write_text('')
        self.n=0
        for target in (obligations,):
            for name,value in (('_ledger_text','ledger'),('ledger_asks',[]),('ask_verdicts',[dict(self.ASK)])):
                patch=mock.patch.object(target,name,return_value=value);patch.start();self.addCleanup(patch.stop)

    def write(self,*entries):
        with self.transcript.open('a') as f:
            for e in entries:f.write(json.dumps(e)+'\n')

    def bash(self,offset,command,output,background=False,error=False):
        self.n+=1;ident=f'toolu_{self.n}'
        self.write(dict(type='assistant',timestamp=stamp(offset),message=dict(role='assistant',content=[
                       dict(type='tool_use',id=ident,name='Bash',input=dict(command=command,run_in_background=background))])),
                   dict(type='user',timestamp=stamp(offset+1),message=dict(role='user',content=[
                       dict(type='tool_result',tool_use_id=ident,content=output,is_error=error)])))

    def heard(self,offset,text):
        self.write(dict(type='user',timestamp=stamp(offset),message=dict(role='user',content=text)))

    def problem(self,said='Done.'):
        return outcome.completion_problem(self.root,'session',said,str(self.transcript))

    def test_unowned_ask_still_blocks_and_names_the_one_call_fix(self):
        problem=self.problem()
        self.assertIn('ask-fwd',problem)
        for words in ('register --session session --ask <ask-id>','--park --owner'):self.assertIn(words,problem)
        self.assertIn('ask-fwd',outcome.completion_problem(self.root,'session','Done.'))  # no transcript: unchanged

    def test_delivered_forward_parks_the_ask_on_its_target(self):
        self.bash(5,'hc send t1 "t14j forward: Simon (typed, verbatim): \'also reply to the client and investigate the two DMs\'. Yours." 2>&1 | tail -1',
                  '{"started":true,"status":"working","turn":3393}')
        self.assertEqual(self.problem(),'')
        row=outcome.read()[outcome.record_id('session','ask-fwd')]
        self.assertEqual((row['owner'],row['waiting']['terminal'],row['state']),('orchestrator','t1','pending'))
        self.assertIn('reports back',row['waiting']['trigger'])
        self.assertIn('turn 3393',row['waiting']['reason'])
        self.assertFalse(outcome.verdict('session','ask-fwd'))  # parked is never proof
        self.assertEqual(self.problem(),'')
        self.assertEqual(outcome.read()[row['id']],row,'a later Stop never moves the date')

    def test_status_ping_undelivered_or_failed_forward_keeps_the_ask_here(self):
        quote="'also reply to the client and investigate the two DMs'"
        self.bash(5,f'hc send t1 "t14j: Simon typed {quote}. Will report."','{"started":true,"status":"done","turn":3312}')
        self.bash(6,f'hc send t1 "t14j forward: {quote}"','error: terminal t1 not found',error=True)
        self.bash(7,f'hc send t1 "t14j forward: {quote}"; hc send t2 "t14j forward: {quote}" | tail -1',
                  '{"started":true,"status":"done","turn":1}')
        self.bash(-300,f'hc send t1 "t14j forward: {quote}"','{"started":true,"status":"done","turn":1}')
        self.assertIn('ask-fwd',self.problem())
        self.assertEqual(outcome.read(),{})

    def test_live_background_task_started_after_the_ask_holds_until_it_ends(self):
        self.bash(-600,'npm run dev','Command running in background with ID: old1. Output is being written to: x',True)
        self.assertIn('ask-fwd',self.problem())
        self.bash(8,'gh run watch 1 --exit-status','Command running in background with ID: bz2eemc74. Output is being written to: x',True)
        self.assertEqual(self.problem(),'')
        self.heard(60,'<task-notification>\n<task-id>bz2eemc74</task-id>\n<status>completed</status>\n</task-notification>')
        self.assertIn('ask-fwd',self.problem())
        self.assertEqual(self.problem('Done. Waiting on old1.'),'')  # a live task the reply names
        self.assertEqual(outcome.read(),{})

    def test_silent_worker_launched_for_the_ask_or_named_in_the_reply_holds_until_it_reports(self):
        self.bash(-900,'hc send box/t131 "t14j: matrix rerun"','{"started":true,"status":"done","turn":7}')
        self.assertIn('ask-fwd',self.problem())
        self.assertEqual(self.problem('Done. Waiting on box/t131.'),'')
        self.bash(9,'python3 worker_launch.py launch --brief "reply to the client: investigate the two DMs"',
                  'worker address: box/t13d\n{"name": "client-dms"}')
        self.assertEqual(self.problem(),'')
        self.heard(90,'<hc from="box/t13d label">t13d: READY</hc>')
        self.heard(91,'<hc from="box/t131">t131: done</hc>')
        self.assertIn('ask-fwd',self.problem())
        self.assertIn('ask-fwd',self.problem('Done. Waiting on box/t131.'))

    def test_hc_send_parsing(self):
        self.assertEqual(outcome.hc_sends('cd x && hc send --if idle --force t1 "a b" 2>&1 | tail -1; hc send m/t2 c'),
                         [('t1','a b'),('m/t2','c')])
        self.assertEqual(outcome.hc_sends("hc send t5 -- 'a b' | tail -1; hc send t6 c"),[('t5','a b'),('t6','c')])
        self.assertEqual(outcome.hc_sends('echo "unbalanced'),[])

    def test_stop_hook_passes_the_transcript(self):
        self.bash(5,'hc send t1 "forwarded: \'also reply to the client and investigate the two DMs\'"','{"turn":2}')
        payload=dict(hook_event_name='Stop',session_id='session',cwd=str(self.root),last_assistant_message='Done.',
                     transcript_path=str(self.transcript))
        with mock.patch.object(obligations,'_root',return_value=self.root):
            self.assertEqual(json.loads(obligations.hook(payload) or '{}').get('decision'),None)


class OneCallParking(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.env=dict(os.environ,AGENT_OUTCOME_STATE=str(Path(self.tmp.name)/'outcomes.json'))
        self.script=str(Path(__file__).resolve().parent/'outcome_verification.py')

    def run_cli(self,*args):
        import subprocess
        return subprocess.run([sys.executable,self.script,*args],capture_output=True,text=True,env=self.env)

    def test_register_park_and_park_by_ask_id(self):
        wait=['--owner','t1','--by',str(datetime.date.today()+datetime.timedelta(days=5)),'--trigger','t1 reports back','--next-observation','t1 report','--reason','forwarded, delivered']
        missing=self.run_cli('register','--session','s','--ask','ask-a','--outcome','o','--observe','b','--park','--owner','t1')
        self.assertNotEqual(missing.returncode,0);self.assertIn('--by',missing.stderr)
        done=self.run_cli('register','--session','s','--ask','ask-a','--outcome','o','--observe','b','--park',*wait)
        self.assertEqual(done.returncode,0,done.stderr)
        self.assertEqual(json.loads(done.stdout)['waiting']['trigger'],'t1 reports back')
        self.run_cli('register','--session','s2','--ask','ask-b','--outcome','o','--observe','b')
        self.assertEqual(self.run_cli('park','ask-b',*wait).returncode,0)
        self.run_cli('register','--session','s3','--ask','ask-b','--outcome','o','--observe','b')
        self.assertIn('several sessions',self.run_cli('park','--ask','ask-b',*wait).stderr)
        self.assertEqual(json.loads(self.run_cli('park','--ask','ask-b','--session','s3',*wait).stdout)['owner'],'orchestrator')
        self.assertIn('register --session',self.run_cli('park','ask-none',*wait).stderr)


class PastTheirDate(unittest.TestCase):
    """25 Dec 2026: 128 records were past their date in silence, 48 of them as a wait nobody had to look at again."""
    WAIT=dict(trigger='the next export',next_observation='read the export page',reason='no export ran yet')

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name).resolve()/'config';(self.home/'state').mkdir(parents=True);(self.home/'.git').mkdir()
        (self.home/'.context').mkdir()
        self.shop=self.home.parent/'shop';(self.shop/'.git').mkdir(parents=True)
        env=mock.patch.dict(os.environ,AGENT_OUTCOME_STATE=str(self.home/'state/outcomes.json'),AGENT_HOME=str(self.home),AGENT_SEATS=json.dumps(SEATS))
        env.start();self.addCleanup(env.stop)
        self.sent=[]

    def add(self,ask,outcome_text='the export opens',root=None,**kw):
        return outcome.register(kw.pop('session','chat'),ask,outcome_text,'read the export page',now=100,root=str(root or self.shop),**kw)['id']

    def old(self,ident,**fields):
        """A record as it was written before 25 Dec: a wait without a date, a person or an ended terminal as owner."""
        with outcome.transaction() as data:data[ident].update(fields)

    def lists(self,now,send=None,seats=SEATS):
        import agent_roles
        with mock.patch.dict(os.environ,AGENT_SEATS=json.dumps(seats)):
            live=agent_roles.area_seats(me='')
        send=send or (lambda root,text,target=None:self.sent.append((Path(root),target,text)) or True)
        return outcome.daily_list(self.home,send,now,live,profile_here=lambda root:('personal',True))

    def test_only_a_reading_counts_as_read_in_time(self):
        import kpi
        waits=dict(state='pending',due_at=500,history=[dict(result='parked',at=150)])
        self.assertEqual(kpi.checks_read(dict(a=waits),0,1000),(0,1),'a check put off is due and not read')
        self.assertEqual(kpi.checks_read(dict(a=dict(waits,history=waits['history']+[dict(result='pass',at=400)])),0,1000),(1,1))

    def test_a_wait_has_a_date_and_an_owner_that_lives(self):
        ident=self.add('a');bad=lambda words,owner='orchestrator',by=90000:self.assertRaisesRegex(ValueError,words,outcome.park,ident,owner,now=200,by=by,**self.WAIT)
        for by in (None,'','soon',150,'1969-12-30'):bad('date to look again',by=by)
        for owner in ('Simon','you'):bad('never owns',owner)
        bad('has ended','t8');bad('has ended','t99');bad('no lead of area prices','sub-orchestrator:prices');bad('no agent role','my worker')
        self.assertNotIn('waiting',outcome.read()[ident])
        with self.assertRaisesRegex(ValueError,'never owns'):self.add('b',owner='Simon')
        for owner,role in (('t6','sub-orchestrator:exports'),('t5 exports','sub-orchestrator:exports'),('t7','sub-orchestrator'),('t1','orchestrator'),
                           ('box/t3','orchestrator'),('reviewer','reviewer'),('sub-orchestrator:exports','sub-orchestrator:exports')):
            self.assertEqual(outcome.park(ident[:10],owner,now=200,by=90000,**self.WAIT)['owner'],role)
        outcome.scan(10**6)
        self.assertEqual(outcome.past_date(outcome.read()[ident],10**6),90000,'the wait ends on its date')

    def test_each_lead_gets_one_list_a_day_with_the_rows_of_ended_owners(self):
        kept=self.add('kept');self.old(kept,owner='t6')
        person=self.add('person');self.old(person,owner='Simon',waiting=dict(trigger='x',next='his answer',reason='z'))
        landed=self.add('landed',session='config');self.old(landed,owner='t18')
        lost=self.add('lost',root='');self.old(lost,owner='t44',root='')
        self.add('young',within_h=1000)
        self.assertEqual(self.lists(200)[:2],(0,set()))
        self.assertEqual({outcome.read()[i]['owner'] for i in (person,lost)},{'orchestrator'})
        self.assertEqual((outcome.read()[landed]['owner'],outcome.read()[kept]['area']),('sub-orchestrator','exports'))
        gone=[s for s in SEATS if s['address']!='t6']
        now=100+90000
        self.assertEqual(self.lists(now,seats=gone)[0],3)
        self.assertEqual(outcome.read()[kept]['owner'],'sub-orchestrator:exports')
        by={target:(root,text) for root,target,text in self.sent}
        self.assertEqual(set(by),{None,'area:personal:exports','config-lead'})
        named={t:[i for i in (kept,person,landed,lost) if i[:12] in text] for t,(_,text) in by.items()}
        self.assertEqual(named,{None:[person,lost],'area:personal:exports':[kept],'config-lead':[landed]})
        self.assertEqual(by[None][0],self.shop,'sent from the project, where its lead stands')
        self.assertTrue(all(outcome.read()[i].get('listed') for i in (kept,person,landed,lost)))
        counted=[json.loads(l) for l in (self.home/'state/orchestrator-log.jsonl').read_text().splitlines()]
        self.assertEqual([(r['t'],r['lists'],r['past'],r['on_no_list']) for r in counted],[('outcome-list',3,4,0)])
        self.assertEqual(self.lists(now+3600,seats=gone)[:2],(0,set()),'once a day')
        (self.home/'report.md').write_text('a\nb\nthe export opened\n')
        outcome.judge(person[:12],'holds','report.md:3')
        outcome.park(lost,'orchestrator',now=now,by=now+10**6,**self.WAIT)
        self.sent.clear()
        self.assertEqual(self.lists(now+86400,seats=gone)[0],2,'closed and dated rows left the list')

    def test_a_lead_that_was_not_reached_is_counted_and_a_failing_count_stops_no_list(self):
        import orchestrator_log
        self.add('one');self.add('two',session='config');now=100+3*86400
        self.lists(now,lambda root,text,target=None:target is None)
        row=json.loads((self.home/'state/orchestrator-log.jsonl').read_text())
        self.assertEqual((row['lists'],row['undelivered'],row['on_no_list']),(1,1,1))
        with mock.patch.object(orchestrator_log,'_append',side_effect=OSError('full disk')):
            self.assertEqual(self.lists(now+300)[0],1)

    def test_a_list_that_is_not_confirmed_is_never_typed_twice_and_an_unread_fleet_waits(self):
        ident=self.add('a');now,answers,typed=100+90000,['pending','pending',False],[]
        send=lambda root,text,target=None:typed.append(text) or answers.pop(0)
        self.assertEqual(outcome.daily_list(self.home,send,now,None),(0,set(),set()))
        self.assertEqual(typed,[])
        for step in range(4):self.lists(now+300*step,send)
        self.assertEqual((len(typed),len(set(typed)),answers),(3,1,[]),'the same text again only looks at its receipt; without one it counts as told')
        self.assertEqual(self.lists(now+2000,send),(0,set(),{ident}))
        keys,looked=[],set()
        def door(root,text,target=None):  # agent_roles.send ends with SystemExit when it typed and finds no receipt
            if text not in looked:
                looked.add(text);keys.append(text);return 'pending'
            looked.remove(text);raise SystemExit('agent_roles: unconfirmed dispatch')
        for step in range(8):self.lists(now+90000+300*step,door)
        self.assertEqual(len(keys),1,'typed once that day, whoever sends it')

    def test_the_overdue_pass_sends_the_list_and_no_message_for_each_row(self):
        for n in range(3):
            ident=self.add('landed'+str(n),session='config')
            self.old(ident,sha=str(n)*40)
        outcome.scan(100+90000)
        store=obligations.store_state(self.home)[0]
        self.assertEqual(sum(r['state']=='open' for r in store.values()),3)
        self.assertTrue(all('was not seen in real use' in r['item'] for r in store.values()))
        send=lambda root,text,target=None:self.sent.append(text) or True
        with mock.patch('agent_roles.profile_here',return_value=('personal',True)):
            for step in range(3):obligations.alert_overdue(self.home,send,100+90000+7300*step)
        self.assertEqual([t.count('\n- ') for t in self.sent],[3])

    def test_how_often_and_how_far_is_for_whoever_leads_it(self):
        ident=self.add('a');day=86400
        for n in range(3):
            row=outcome.park(ident,'orchestrator',now=200+n*day,by=200+(n+40)*day)
            self.assertIsNone(outcome.past_date(row,201+n*day),n)
        self.assertEqual(outcome.past_date(row,200+43*day),200+42*day)
        self.assertIn('; first due '+outcome.local_time(100+day)+', put off 3 times |',outcome.list_text([row],200+43*day))
        self.assertEqual([self.lists(300+n*day)[0] for n in (3,43)],[0,1],'it stands on the list once its date is over')

    def test_evidence_must_exist(self):
        ident=self.add('a');mine=on_main(self.home)
        shop=on_main(self.shop)
        (self.shop/'notes.md').write_text('one\n\nthree\n')
        (self.home/'.context/asks.jsonl').write_text(json.dumps(dict(id='row-77aa',text='row-88bb'))+'\n')
        for text in ('notes.md','notes.md:2','notes.md:9','gone.md:1','a'*40,'https://example.com/','asks.jsonl row-88bb','asks.jsonl','state/outcomes.json:2'):
            with self.assertRaisesRegex(ValueError,'evidence that exists',msg=text):outcome.judge(ident,'holds',text)
        self.assertEqual(outcome.read()[ident]['history'],[])
        row=outcome.read()[ident]
        for text,found in (('see notes.md:3 there','notes.md:3'),(f'{shop[:9]} merged',shop[:9]+' on main'),(mine,mine+' on main'),('asks.jsonl row-77aa','asks.jsonl row-77aa')):
            self.assertEqual(outcome.evidence_found(text,row),found)
        self.assertEqual(outcome.evidence_found(shop,dict(row,sha=shop)),'','that a change landed never shows that it works')

    def test_a_closing_by_judgement_says_who_and_never_the_builder(self):
        import config_branches,config_land_queue,kpi
        (self.home/'report.md').write_text('the export opened\n')
        planned,older,free=(self.add(a,session='config') for a in ('planned','older','free'))
        self.old(planned,real_use_plan=dict(builder='reader-session'));self.old(older,sha='b'*40)
        with mock.patch.object(config_land_queue,'history',return_value=[dict(sha='b'*40,branch='config-update/x')]),\
             mock.patch.object(config_branches,'load',return_value=dict(session='reader-session')):
            for ident in (planned,older):
                with self.assertRaisesRegex(ValueError,'did not build it'):outcome.judge(ident,'holds','report.md:1')
            with mock.patch.object(outcome,'running_session',return_value='another'):
                entry=outcome.judge(older,'holds','report.md:1',now=300)['history'][-1]
        self.assertEqual((entry['judged'],entry['by'],entry['session'],entry['found'],'builder' in entry),(True,'t1','another','report.md:1',False))
        with mock.patch.dict(os.environ,HC_TERMINAL_ID='',CLAUDE_CODE_SESSION_ID='',CODEX_THREAD_ID=''):
            with mock.patch.object(outcome,'running_session',return_value=''),self.assertRaisesRegex(ValueError,'no terminal or session'):
                outcome.judge(free,'holds','report.md:1')
        self.assertEqual(outcome.judge(free,'holds','report.md:1',now=300)['history'][-1]['builder'],'not known')
        records=outcome.read()
        self.assertEqual((kpi.checks_read(records,0,10**6),kpi.checks_judged(records,0,10**6)),((0,3),2),'judged in time is still no reading')

    def test_a_row_without_a_date_stops_no_writer(self):
        ident=self.add('dated',within_h=48);first=outcome.read()[ident]['first_due_at']
        with outcome.transaction() as data:
            data['bare']=dict(id='bare',state='pending')
        with outcome.transaction() as data:
            data[ident]['first_due_at']=1
        self.assertEqual(outcome.read()[ident]['first_due_at'],first,'the others keep theirs')
        self.assertNotIn('first_due_at',outcome.read()['bare'])

    def test_no_verb_moves_the_first_date(self):
        day=86400
        for verbs in (['reset']*3,['park','resume','reset'],['park','park','park','resume'],['later']*3):
            ident=self.add('-'.join(verbs),within_h=48);first=outcome.read()[ident]['first_due_at']
            for n,verb in enumerate(verbs):
                at=200+n*day/2
                if verb=='reset':outcome.reset(ident,now=at)
                elif verb=='resume':outcome.resume(ident,'the export ran',now=at)
                elif verb=='park':outcome.park(ident,'orchestrator',now=at,by=at+(n+2)*day,**self.WAIT)
                else:  # a verb nobody has written yet
                    with outcome.transaction() as data:
                        data[ident].update(state='pending',due_at=at+5*day,first_due_at=at+5*day);data[ident]['history'].append(dict(result=verb,at=at))
                row=outcome.read()[ident]
                self.assertEqual(row['first_due_at'],first,verbs)
        silent=self.add('silent')
        old=outcome.read()[silent];old.pop('first_due_at')
        self.assertEqual(outcome.first_due(dict(old,due_at=10**9,history=[dict(result='reset',at=50*day)])),51*day,'an old row has it from its first entry')

    def test_a_closing_needs_a_running_session_and_evidence_the_closer_did_not_just_write(self):
        import session_park
        note=self.home/'notes.md';note.write_text('it works\n');home=self.home.parent/'user';now=note.stat().st_mtime
        landed=self.add('landed',session='config');asked=self.add('asked')
        (home/'.claude-x/sessions').mkdir(parents=True);chats=home/'.claude/projects/p';(chats/'me/subagents').mkdir(parents=True)
        (home/'.claude-x/sessions/77.json').write_text(json.dumps(dict(sessionId='me')))
        with mock.patch.object(outcome,'user_home',return_value=home),mock.patch.object(outcome,'running_session',REAL[0]),mock.patch.object(outcome,'written_at',REAL[1]):
            for invented in ('','other'):
                with mock.patch.dict(os.environ,CLAUDE_CODE_SESSION_ID=invented),mock.patch.object(session_park,'ancestors',return_value=[5,6]):
                    with self.assertRaisesRegex(ValueError,'no running session is on record'):outcome.judge(landed,'holds','notes.md:1')
            with mock.patch.dict(os.environ,CLAUDE_CODE_SESSION_ID='other'),mock.patch.object(session_park,'ancestors',return_value=[5,77]):
                self.assertEqual(outcome.running_session(),'me')
                self.old(landed,real_use_plan=dict(builder='me'))
                with self.assertRaisesRegex(ValueError,'did not build it'):outcome.judge(landed,'holds','notes.md:1')
                with self.assertRaisesRegex(ValueError,'did not just write'):outcome.judge(asked,'holds','notes.md:1')
            stamp=lambda at:datetime.datetime.fromtimestamp(at,datetime.timezone.utc).isoformat()
            wrote=lambda name,at:json.dumps(dict(type='assistant',timestamp=stamp(at),message=dict(content=[dict(type='tool_use',input=dict(command='echo works > '+name))])))+'\n'
            for chat in (chats/'me.jsonl',chats/'me/subagents/agent-1.jsonl'):
                chat.write_text(wrote('notes.md',now-7200)+wrote('notes.md',now-5)+wrote('else.md',now-1))
                self.assertFalse(outcome.of_another(note,'me',now+600),'the closer wrote it')
                self.assertTrue(outcome.of_another(note,'me',now+3700),'it stood for an hour')
                chat.write_text(wrote('notes.md',now-7200)+wrote('else.md',now-1))
                self.assertTrue(outcome.of_another(note,'me',now+600),'another session wrote it')
                self.assertFalse(outcome.of_another(note,'me',now+30),'written a moment ago')
                chat.unlink()
            self.assertFalse(outcome.of_another(note,'',now+600),'an unknown session proves nothing')
            sid='0a1b2c3d-0000-4000-8000-000000000001'
            (chats/(sid+'.jsonl')).write_text(json.dumps(dict(type='user',message=dict(content='it works on my phone')))+'\n'+json.dumps(dict(type='assistant',message=dict(content='it works')))+'\n')
            row=outcome.read()[asked]
            self.assertEqual([bool(outcome.evidence_found(f'{sid}.jsonl:{n}',row,session=s)) for s in ('me',sid) for n in (1,2)],[True,True,True,False])

    def test_a_log_nobody_writes_to_any_more_is_no_reader(self):
        (self.home/'report.md').write_text('the export opened\n');day=86400
        def row(name,age,within_h=24,**fields):
            log=self.home/(name+'.log');log.write_text('started\n');os.utime(log,(10*day-age,)*2)
            ident=self.add(name,live_log=str(log),within_h=within_h);self.old(ident,**fields);return ident,log
        for name,age,fields in (('written',3600,dict(within_h=5*24)),('not-due',2*day,dict(within_h=11*24)),('not-there-yet',2*day,dict(within_h=11*24)),('unread',2*day,{}),
                                ('read',2*day,dict(history=[dict(result='fail',at=200)])),('counted',2*day,dict(within_h=5*24,criteria=[dict(id='x',checks=[])]))):
            ident,log=row(name,age,**fields)
            if name in ('counted','not-there-yet'):log.unlink()
            if name=='unread':log.write_text('started\nthe export failed\n');os.utime(log,(8*day,)*2)
            with self.subTest(name),self.assertRaisesRegex(ValueError,'has a reader|holds lines nobody read'):outcome.judge(ident,'holds','report.md:1',now=10*day)
        still,_=row('still',2*day);gone,log=row('gone',0);log.unlink()
        landed,_=row('landed',2*day,session='config',real_use_plan={})
        with mock.patch.object(outcome,'running_session',return_value='me'),mock.patch.object(outcome,'builder_of',return_value=''),\
             self.assertRaisesRegex(ValueError,'nobody knows which session built'):outcome.judge(landed,'holds','report.md:1',now=10*day)
        for ident in (still,gone):
            with self.assertRaisesRegex(ValueError,'evidence that exists'):outcome.judge(ident,'holds','missing.md:1',now=10*day)
            self.assertEqual(outcome.judge(ident,'holds','report.md:1',now=10*day)['state'],'observed')
        # A reset jumps over what the log says: lines nobody read, or a new log, leave a row that only a reading closes.
        for name,grow,other in (('jumped',True,False),('swapped',False,True),('plain',False,False)):
            ident,log=row(name,2*day)
            if grow:log.write_text('started\nthe export failed\n')
            new=self.home/'quiet.log';new.write_text('')
            outcome.reset(ident,now=day,live_log=str(new) if other else None)
            for f in (log,new):os.utime(f,(8*day,)*2)
            with self.subTest(name):
                if name=='plain':self.assertEqual(outcome.judge(ident,'holds','report.md:1',now=10*day)['state'],'observed')
                else:
                    with self.assertRaisesRegex(ValueError,'has a reader'):outcome.judge(ident,'holds','report.md:1',now=10*day)

    def test_a_reader_that_never_read_for_a_week_does_not_hold_a_row_for_ever(self):
        (self.home/'report.md').write_text('the export opened\n');day=86400
        for name,late,checks,closes in (('never',8,[],True),('young',6,[],False),('failed',8,[dict(result='fail',at=300)],False),('passed',8,[dict(result='pass',at=300)],False)):
            ident=self.add(name,within_h=(20-late)*24);self.old(ident,criteria=[dict(id='x',checks=checks)])
            with self.subTest(name):
                if closes:
                    with self.assertRaisesRegex(ValueError,'evidence that exists'):outcome.judge(ident,'holds','missing.md:1',now=20*day)
                    self.assertEqual(outcome.judge(ident,'holds','report.md:1',now=20*day)['state'],'observed')
                else:
                    with self.assertRaisesRegex(ValueError,'has a reader'):outcome.judge(ident,'holds','report.md:1',now=20*day)
        landed=self.add('landed',session='config',within_h=12*24);self.old(landed,criteria=[dict(id='x',checks=[])])
        with mock.patch.object(outcome,'running_session',return_value='me'),mock.patch.object(outcome,'builder_of',return_value='me'),\
             self.assertRaisesRegex(ValueError,'did not build it'):outcome.judge(landed,'holds','report.md:1',now=20*day)

    def test_a_silent_reader_never_hides_what_waits_in_its_log(self):
        day=86400;now=20*day;log=self.home/'uses.jsonl';log.write_text('{"id":"old","t":"use","ok":true}\n');(self.home/'report.md').write_text('seen\n')
        rule=dict(id='x',source='uses.jsonl',live_log=str(log),registered_at=0,cadence_seconds=3600,deadline_seconds=day,due_at=day,offset=0,checks=[],
                  inode=log.stat().st_ino,device=log.stat().st_dev,check=dict(where={'t':'use'},field='ok',op='eq',value=True))
        def row(name,**changes):
            ident=self.add(name,within_h=12*24);self.old(ident,**changes);return ident
        log.write_text(log.read_text()+json.dumps(dict(t='use',ok=False,epoch=300))+'\n')
        for name,changes in dict(waiting=dict(criteria=[dict(rule,offset=len('{"id":"old","t":"use","ok":true}\n'))]),later=dict(criteria=[dict(rule,offset=log.stat().st_size,cycle_due_at=30*day)]),
                                 reset=dict(due_at=now+3600),parked=dict(waiting=dict(until=now+day)),staged=dict(staged=True)).items():
            with self.subTest(name),self.assertRaisesRegex(ValueError,'has a reader'):outcome.judge(row(name,**{'criteria':[dict(rule,offset=log.stat().st_size)],**changes}),'holds','report.md:1',now=now)
        outcome.judge(row('nothing-new',criteria=[dict(rule,offset=log.stat().st_size)]),'holds','report.md:1',now=now)
        busy=row('busy',live_log=str(log),offset=len('{"id":"old","t":"use","ok":true}\n'))
        with self.assertRaisesRegex(ValueError,'holds lines nobody read'):outcome.judge(busy,'holds','report.md:1',now=now)
        self.assertEqual(outcome.judge(busy,'holds',str(log)+':2',now=now)['state'],'observed')

    def test_a_row_without_a_working_reader_is_closed_by_another_look_at_real_use(self):
        day=86400;(self.home/'report.md').write_text('seen\n');git=lambda *a:subprocess.run(['git','-C',str(self.home),*a],capture_output=True,text=True)
        def row(name,**changes):
            ident=self.add(name,within_h=12*24);self.old(ident,criteria=[dict(id='x',checks=[])],**changes);return ident
        with mock.patch.object(outcome,'running_session',return_value='me'),self.assertRaisesRegex(ValueError,'promised this'):
            outcome.judge(row('mine',session='me'),'holds','report.md:1',now=20*day)
        git('init','-q');(self.home/'README.md').write_text('words\n');git('add','README.md')
        with mock.patch.object(outcome,'repo_of',return_value=self.home):
            with self.assertRaisesRegex(ValueError,'belongs to the code'):outcome.judge(row('code'),'holds','README.md:1',now=20*day)
            with mock.patch.object(outcome,'evidence_found',return_value='abcdef12 on main'),self.assertRaisesRegex(ValueError,'older than this row'):
                outcome.judge(row('old'),'holds','abcdef12',now=20*day)

    def test_a_reverted_landing_closes_on_its_revert(self):
        landed=on_main(self.home);ident=self.add('landed',session='config',sha=landed);self.old(ident,criteria=[dict(id='x',checks=[])])
        git=lambda *a:subprocess.run(['git','-C',str(self.home),'-c','user.email=f@example.com','-c','user.name=F',*a],capture_output=True,text=True,check=True).stdout.strip()
        git('commit','-q','--allow-empty','-m','docs: names '+landed[:12]);other=git('rev-parse','HEAD')
        git('commit','-q','--allow-empty','-m','revert(config): auto-revert '+landed[:12]);back=git('rev-parse','HEAD')
        with self.assertRaisesRegex(ValueError,'has a reader'):outcome.judge(ident,'superseded',other,now=86400)
        self.assertEqual(outcome.judge(ident,'superseded',back)['state'],'observed')
        log=self.home/'dead.log';log.write_text('x\n');os.utime(log,(100,)*2)   # its log is dead and its builder unknown: the revert still closes it
        dead=self.add('dead',session='config',sha=landed,live_log=str(log),within_h=24);self.old(dead,real_use_plan={})
        with mock.patch.object(outcome,'running_session',return_value='me'),mock.patch.object(outcome,'builder_of',return_value=''):
            with self.assertRaisesRegex(ValueError,'nobody knows which session built'):outcome.judge(dead,'superseded',other,now=10*86400)
            self.assertEqual(outcome.judge(dead,'superseded',back,now=10*86400)['state'],'observed')

    def test_without_a_delivered_list_each_row_is_told_by_itself(self):
        for n in range(3):self.old(self.add('landed'+str(n),session='config'),sha=str(n)*40)
        now=100+90000;outcome.scan(now)
        log=self.home/'state/orchestrator-log.jsonl'
        single=lambda:[t for t in self.sent if 'Daily list' not in t]
        import agent_roles
        def run(at,refuse=False,unread=False):
            def send(root,text,target=None):
                if refuse and 'Daily list' in text:return False
                self.sent.append(text);return True
            with mock.patch('agent_roles.profile_here',return_value=('personal',True)),mock.patch('agent_roles.area_seats',return_value=None if unread else live):
                obligations.alert_overdue(self.home,send,at)
        live=agent_roles.area_seats(me='')
        run(now);self.assertEqual((len(self.sent),single()),(1,[]),'a delivered list holds them')
        run(now+3600,unread=True);self.assertEqual(single(),[],'so does the list of this morning when the terminals are unread')
        run(now+90000,refuse=True);self.assertEqual(len(single()),1);self.assertIn('- 3 rows a program made: outcome 3',single()[0])
        rows=[json.loads(l) for l in log.read_text().splitlines() if '"outcome-list"' in l]
        self.assertEqual([(r['lists'],r['undelivered'],r['past'],r['on_no_list']) for r in rows],[(1,0,3,0),(0,'unread',3,0),(0,1,3,0)])
        run(now+3*86400,refuse=True)
        self.assertEqual(json.loads(log.read_text().splitlines()[-1])['on_no_list'],3,'the list of three days ago reaches nobody today')

    def test_unread_terminals_with_no_list_leave_the_single_alerts(self):
        self.old(self.add('landed',session='config'),sha='1'*40);now=100+90000;outcome.scan(now)
        for broken in (False,True):
            self.sent.clear()
            with mock.patch('agent_roles.profile_here',return_value=('personal',True)),mock.patch('agent_roles.area_seats',return_value=None),\
                 mock.patch.object(outcome,'daily_list',**({'side_effect':OSError('store')} if broken else {'wraps':outcome.daily_list})):
                with mock.patch.object(obligations,'alert_version',return_value='v'+str(broken)):
                    obligations.alert_overdue(self.home,lambda root,text,target=None:self.sent.append(text) or True,now+1801+7300*broken)
            self.assertEqual([('Daily list' in t) for t in self.sent],[False],broken)
        rows=[json.loads(l) for l in (self.home/'state/orchestrator-log.jsonl').read_text().splitlines()]
        self.assertEqual([(r['lists'],r['undelivered']) for r in rows if r.get('t')=='outcome-list'],[(0,'unread')]*2)

    def test_only_a_named_reading_counts_as_one(self):
        import kpi
        row=lambda *results,**kw:dict(a=dict(state='pending',due_at=500,history=[dict(result=r,at=100) for r in results],**kw))
        for result in ('parked','resumed','superseded','holds','owner','named','reset','handoff','something new',None):
            self.assertEqual(kpi.checks_read(row(result),0,1000),(0,1),result)
        for result in ('pass','fail','observed'):self.assertEqual(kpi.checks_read(row('parked',result),0,1000),(1,1),result)
        missed=dict(result='fail',at=100,reason='criterion observation deadline missed: x')
        self.assertEqual(kpi.checks_read(dict(a=dict(row()['a'],history=[missed])),0,1000),(0,1))
        self.assertEqual(kpi.checks_read(row('holds',observed_at=100),0,1000),(0,1),'a judged closing sets observed_at too')
        self.assertEqual(kpi.checks_read(row(criteria=[dict(checks=[dict(result='pass',checked_at=100)])]),0,1000),(1,1))
        self.assertEqual((kpi.checks_judged(row('holds'),0,1000),kpi.checks_judged(row('pass','superseded'),0,1000)),(1,0))
        self.assertIn('4 0%! (+2 judged)',kpi.ten_text(dict(ten={'4':dict(value=0,miss=True,judged=2)})))

    def landing(self,*checks,sha='a'*40):
        log=self.home/'state/orchestrator-log.jsonl'
        with log.open('a') as f:f.write(json.dumps(dict(t='seed',epoch=1))+'\n')
        rows=[dict(id='c'+str(n),source='orchestrator-log.jsonl',cadence_seconds=300,deadline_seconds=3600,required_observations=2,
                   check=dict(where=where,field=field,op='ge',value=1)) for n,(where,field) in enumerate(checks)]
        body='Outcome: exports are counted'
        with mock.patch.object(outcome,'SUITE_READS',rows),mock.patch.object(outcome,'plan_behaviour'),mock.patch.object(outcome,'activate_behaviour'):
            return outcome.config_landed(str(self.home),sha,body,now=1000)['id']

    def test_a_check_without_a_reading_says_which_kind_of_nothing_it_was(self):
        log=self.home/'state/orchestrator-log.jsonl'
        log.write_text(''.join(json.dumps(r)+'\n' for r in (dict(t='export',epoch=500,rows=4),dict(t='bare',epoch=500),dict(t='wordy',epoch=500,rows='4'))))
        ident=self.landing(({'t':'export'},'rows'),({'t':'nowhere'},'rows'),({'t':'bare'},'rows'),({'t':'wordy'},'rows'),({'t':'seen'},'rows'))
        with log.open('a') as f:f.write(json.dumps(dict(t='seen',epoch=1200,rows=2))+'\n')
        with mock.patch.object(outcome,'recover_config_landings'):
            outcome.scan(1300);self.assertNotIn('unseen',outcome.read()[ident]['criteria'][0])
            outcome.scan(5000)
        row=outcome.read()[ident]
        self.assertEqual([c['unseen']['kind'] for c in row['criteria']],['none','row','field','field','few'])
        self.assertIn('only 1 of 2',row['criteria'][4]['unseen']['why'])
        self.assertIn('correct the check c1, c2, c3',row['next'])
        lead=obligations.store_state(self.home)[0]['outcome-'+ident]
        self.assertEqual(lead['owner'],'sub-orchestrator')
        self.assertIn('its check is wrong',lead['item']);self.assertIn('correct the check',lead['next'])
        self.assertIn('no real case came',self.lists(5000) and self.sent[0][2])
        with mock.patch.object(outcome,'recover_config_landings'),mock.patch.object(outcome,'unseen',side_effect=AssertionError('searched again')):
            outcome.scan(5400)
            outcome.reset(ident,now=6000);self.assertIsNone(outcome.past_date(outcome.read()[ident],9000))

    def test_a_name_across_two_search_steps_is_found_and_a_slow_search_says_so(self):
        log=self.home/'state/orchestrator-log.jsonl'
        ident=self.landing(({'t':'export'},'rows'))
        line=json.dumps(dict(t='export',epoch=500,rows=4))
        log.write_text(line+'\n'+' '*(16*1024*1024-len(line)+8)+'\n')
        check=outcome.read()[ident]['criteria'][0]
        import time
        self.assertEqual(outcome.unseen(check,2,time.monotonic()+30)[0],'none')
        self.assertEqual(outcome.unseen(check,2,0)[0],'unknown')

    def test_a_waiting_result_is_still_read_by_its_own_check(self):
        """27 Dec 2026: six parked rows had checks nobody ran, one with 276 passing cases unread for ten days."""
        log=self.home/'state/orchestrator-log.jsonl'
        def add(**event):
            with log.open('a') as f:f.write(json.dumps(event)+'\n')
        def scan(now):
            with mock.patch.object(outcome,'recover_config_landings'):outcome.scan(now)
        held,broke,old,quiet=(self.landing(({'t':t},'rows'),sha=t[0]*40) for t in ('held','broke','old','quiet'))
        add(t='old',epoch=1050,rows=0)
        for ident in (held,broke,old,quiet):outcome.park(ident,'orchestrator',now=1100,by=90000,**self.WAIT)
        add(t='held',epoch=1200,rows=2);add(t='held',epoch=1600,rows=2);add(t='broke',epoch=1200,rows=0)
        add(t='old',epoch=1200,rows=2);add(t='old',epoch=1600,rows=2)
        scan(1700);scan(9000)  # the second pass lies behind the checks' own deadline
        rows=outcome.read()
        self.assertEqual([rows[i]['state'] for i in (held,broke,old,quiet)],['observed','reopened','pending','pending'])
        self.assertEqual(['waiting' in rows[i] for i in (held,broke,old,quiet)],[False,False,True,True])

    def test_a_wait_that_ends_gives_its_own_checks_a_new_date(self):
        ident=self.landing(({'t':'export'},'rows'))
        outcome.park(ident,'orchestrator',now=1100,by=90000,**self.WAIT)
        outcome.resume(ident,'the export ran',now=80000)
        with mock.patch.object(outcome,'recover_config_landings'):outcome.scan(80100)
        self.assertEqual(outcome.read()[ident]['state'],'pending')

    def test_a_long_list_of_checks_is_cut_and_every_verdict_stays(self):
        """29 Dec 2026: one criterion had 3,435 checks, one row 1.8 MB, and each reading copied it whole into the database."""
        def check(n, result='pass'):
            return dict(result=result, at=1000.0+n, checked_at=1000.0+n, event_at=1000.0+n, window_id=n, evidence=f'log@{n}', evidence_id=f'log@{n}')
        fails = {5, 700, *range(1500, 1530), 2000}
        criterion = dict(id='c', registered_at=1000, cycle_at=1600, due_at=2000,
                         checks=[check(n, 'fail' if n in fails else 'pass') for n in range(3000)])
        was = list(criterion['checks'])
        gone = outcome.shorten(criterion, required=12)
        self.assertEqual({h['window_id'] for h in gone+criterion['checks'] if h['result'] == 'fail'}, fails, 'no failure is lost')
        kept = criterion['checks']
        self.assertLessEqual(len(kept), 60)
        self.assertEqual(kept, [h for h in was if h in kept], 'the order stays')
        self.assertEqual(sum(criterion['older'].values())+len(kept), 3000)
        cycle = [h for h in kept if h['at'] >= 1600]
        self.assertEqual(cycle[:12], was[600:612], 'the count by the date')
        self.assertEqual(kept[:12], was[:12], 'the first readings, for the numbers')
        self.assertEqual(kept[-1], was[-1], 'the newest reading')
        self.assertEqual([h['window_id'] for h in cycle if h['result'] == 'fail'][::len([h for h in cycle if h['result'] == 'fail'])-1], [700, 2000])
        again = json.dumps(criterion)
        outcome.shorten(criterion, required=12)
        self.assertEqual(json.dumps(criterion), again, 'a second pass takes nothing')
        short = dict(registered_at=1000, checks=was[:9])
        outcome.shorten(short)
        self.assertEqual((len(short['checks']), 'older' in short), (9, False))
        outcome.keep_failures([dict(row='r', criterion='c', at=h['at'], evidence=h['evidence'], check=h) for h in gone], 4000)
        with outcome.failures_path().open('a') as torn:
            torn.write('{"row": "r", "cri')
        whole = outcome.with_failures({'r': dict(id='r', criteria=[criterion])})['r']['criteria'][0]['checks']
        self.assertEqual({h['window_id'] for h in whole if h['result'] == 'fail'}, fails)
        self.assertEqual(len({h['window_id'] for h in whole}), len(whole))
        reused = outcome.with_failures({'r': dict(id='r', criteria=[dict(criterion, checks=[dict(gone[0], event_at=9999.0, at=9999.0)])])})
        self.assertEqual(len(reused['r']['criteria'][0]['checks']), len(gone)+1, 'an old place in the cut log is another failure')
        moved = [dict(h, evidence='log-archived@'+str(n)) for n, h in enumerate(gone)]
        again = outcome.with_failures({'r': dict(id='r', criteria=[dict(criterion, checks=moved)])})['r']['criteria'][0]['checks']
        self.assertEqual(len(again), len(gone), 'the cut log rewrote where a check stands: still one check')
        with mock.patch.object(outcome, 'FAILURES_BYTES', 10):
            outcome.keep_failures([dict(row='r', criterion='c', at=9e6, evidence='new', check={})], 9e6)
        self.assertEqual([g['evidence'] for g in outcome._failures()], ['new'], 'failures over 35 days old leave the file')


if __name__=='__main__':unittest.main()
