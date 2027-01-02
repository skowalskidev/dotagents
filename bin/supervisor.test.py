#!/usr/bin/env python3
"""Tests for bin/supervisor.py: run `/usr/bin/python3 bin/supervisor.test.py`."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ['AGENT_SEATS'] = '[]'  # no case reads the live fleet's roles
import supervisor as sv  # noqa: E402

SID = "11111111-2222-4333-8444-555555555555"
OTHER = "99999999-8888-4777-8666-555555555555"


def procs(*rows):
    return {r[0]: {"pid": r[0], "ppid": r[1], "pgid": r[2], "tpgid": r[3], "name": r[4]} for r in rows}


# claude 100 (group 100) -> zsh 200 (own group 200, the task's shell) -> python 201 (group 200, holds the file)
TREE = procs((1, 0, 1, 0, "launchd"), (100, 1, 100, 0, "claude"), (200, 100, 200, 0, "zsh"),
             (201, 200, 200, 0, "Python"))


ASKS_PASS = sv.asks_pass
WATCH_PASS = getattr(sv, "watch_pass", None)
OVERDUE_PASS = getattr(sv,'overdue_pass',None)
REPAIR_PASS = getattr(sv, "repair_pass", None)
import boundaries as _boundaries  # noqa: E402
REAL_PROFILES = _boundaries.pass_profiles


class Base(unittest.TestCase):
    def setUp(self):
        alerts = mock.patch.object(sv, "overdue_pass", return_value={"status":"isolated fixture"}, create=True)
        alerts.start(); self.addCleanup(alerts.stop)
        asks = mock.patch.object(sv, "asks_pass", return_value="isolated fixture")
        watch = mock.patch.object(sv, "watch_pass", return_value="isolated fixture", create=True)
        watch.start(); self.addCleanup(watch.stop)
        repair = mock.patch.object(sv, "repair_pass", return_value="isolated fixture", create=True)  # it starts a real repair look
        repair.start(); self.addCleanup(repair.stop)
        asks.start()
        self.addCleanup(asks.stop)
        self.tmp = Path(tempfile.mkdtemp(prefix="sup-")).resolve()
        self.env = mock.patch.dict(os.environ, {
            "AGENT_SUPERVISOR_STATE": str(self.tmp / "state"),
            "DECISION_LEDGER_HOME": str(self.tmp / "ledger"),
            "CONFIG_REPAIR_STATE": str(self.tmp / "repair"),
            "AGENT_ORCHESTRATOR_LOG": str(self.tmp / "pass-events.jsonl"),
            "AGENT_QUIET_CONTEXT_STATE": str(self.tmp / "quiet"),
            "AGENT_DELEGATED_WORKER": "0",
            "AGENT_SUPERVISOR_TASKS_ROOT": str(self.tmp / "tasks"),
            "AGENT_SUPERVISOR_CAPACITY_DIR": str(self.tmp / "cap"),
            "AGENT_CLAUDE_SESSIONS_DIR": str(self.tmp / "sessions"),
            "AGENT_SUPERVISOR_PROJECTS": str(self.tmp / "projects"),
            "AGENT_SUPERVISOR_REAPER_LOG": str(self.tmp / "reaper.jsonl"),
            "HERDR_WAITS_DIR": str(self.tmp / "waits"),
            "AGENT_SUPERVISOR_CONFIG_GIT": str(self.tmp / "no-config-git"),
        })
        self.env.start()
        os.environ.pop("AGENT_SUPERVISOR", None)
        os.environ.pop("AGENT_SUPERVISOR_NOW", None)

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def item(self, age_min=45, sid=SID, task="babc123"):
        t = time.time()
        return {"path": f"/x/{sid}/tasks/{task}.output", "sid": sid, "task": task, "changed": t - age_min * 60}



class OverdueRowsAcrossRoots(Base):
    def setUp(self):
        super().setUp()
        import obligations, config_home
        self.ob, self.config_home = obligations, config_home
        self.registry = self.tmp/'obligation-ledgers.txt'
        patcher=mock.patch.object(obligations,'REGISTRY',self.registry);patcher.start();self.addCleanup(patcher.stop)
        self.root=self.tmp/'shop';(self.root/obligations.STORE).parent.mkdir(parents=True)
        self.registry.write_text(str(self.root/'.context/intent-ledger.md')+'\n')
        self.sent=[]
        import boundaries
        import quota_resume
        patcher=mock.patch.object(quota_resume,'soft_stop',return_value=None);self.plan=patcher.start();self.addCleanup(patcher.stop)
        every=type('Every',(set,),{'__contains__':lambda self,_:True})()  # one machine-wide pass, but for the case of the profiles
        patcher=mock.patch.object(boundaries,'pass_profiles',return_value=every);patcher.start();self.addCleanup(patcher.stop)
    def seed(self, **values):
        row=dict(t='open',id='ask-demo',source='ask-audit',owner='worker-z',session='source-session',ts=10000,
                 item='render the demo widget',next='open its report',source_message={'session':'source-session','at':9990},
                 evidence='',next_check_at=10060)
        self.ob.store_add(self.root,{**row,**values})
    def passing(self, at, send=None):
        self.assertIsNotNone(OVERDUE_PASS,'no cross-root safety pass exists')
        sender=send or (lambda root,text: self.sent.append((root,text)) or True)
        with mock.patch.object(self.config_home,'is_home',return_value=(True,'fixture home')), \
             mock.patch.object(sv,'HOME',self.tmp/'host'),mock.patch.object(sv,'now',return_value=at), \
             mock.patch.object(sv,'overdue_pass',side_effect=lambda t,cwd,dry:OVERDUE_PASS(t,cwd,dry,send=sender)), \
             mock.patch.object(sv,'task_files',return_value=[]),mock.patch.object(sv,'ps_table',return_value={}), \
             mock.patch.object(sv,'live_sessions',return_value={}),mock.patch.object(sv,'lease_guard',return_value=(set(),set())), \
             mock.patch.object(sv,'stalled_workers',return_value=[]),mock.patch.object(sv,'landers',return_value=[]):
            return sv.run_pass(cwd=str(self.tmp/'unrelated-project'),event='tick:fixture')
    def test_silent_owner_alerts_from_an_unrelated_session_once_without_a_typed_prompt(self):
        self.seed()
        self.assertEqual(self.passing(10100)['overdue_rows']['sent'],1)
        self.assertEqual(self.passing(10200)['overdue_rows']['sent'],0)
        self.assertEqual(len(self.sent),1)
        self.assertTrue(all(word in self.sent[0][1] for word in ('ask-demo','worker-z','render the demo widget','no proof yet')))
        self.assertEqual(self.ob.store_state(self.root)[0]['ask-demo']['state'],'open')
    def test_fresh_next_check_does_not_alert_and_empty_evidence_never_finishes_it(self):
        self.seed(next_check_at=11000)
        self.assertEqual(self.passing(10100)['overdue_rows']['sent'],0)
        self.assertEqual(self.sent,[])
        row=self.ob.store_state(self.root)[0]['ask-demo']
        self.assertEqual((row['state'],row['evidence']),('open',''))
    def test_old_missing_metadata_is_unknown_not_a_quiet_pass(self):
        row=dict(t='open',id='ask-old',source='ask-audit',owner='worker-z',session='source-session',ts=10000,item='render the demo widget',next='read proof')
        (self.root/self.ob.STORE).write_text(json.dumps(row)+'\n')
        got=self.passing(10001)['overdue_rows']
        self.assertEqual((got['sent'],got['unknown']),(1,1))
        self.assertIn('unknown evidence or next check',self.sent[0][1])
        folded=self.ob.store_state(self.root)[0]['ask-old']
        self.assertIsNone(folded['evidence']);self.assertIsNone(folded['next_check_at'])
    def test_a_long_backlog_is_told_once_his_asks_first_and_all_of_them_by_name(self):
        row=lambda i,source:dict(t='open',id=f'{source}-{i:03}',source=source,owner='worker-z',ts=10000+i,item=f'finish fixture {i}',next='read proof')
        rows=[row(i,'handoff') for i in range(300)]+[row(i,'request') for i in reversed(range(30))]
        (self.root/self.ob.STORE).write_text(''.join(json.dumps(r)+'\n' for r in rows))
        named=lambda text:[line.split(' |')[0][2:] for line in text.splitlines() if line.startswith('- ')]
        result=self.passing(11000)['overdue_rows']
        self.assertEqual((len(self.sent),result['due'],result['unknown']),(1,330,330))
        text=self.sent[0][1]
        self.assertIn('330 rows new or changed; 30 of the 330 are asks he typed; 330 with unknown fields',text)
        self.assertEqual(named(text),[f'request-{i:03}' for i in range(20)]+[f'handoff-{i:03}' for i in range(self.ob.ALERT_NAMED)])
        self.assertIn('290 more are not named here',text)
        self.assertIn('obligations.py open --all --root',text)
        self.assertEqual(self.passing(11001)['overdue_rows']['sent'],0)
        self.passing(11000+self.ob.ALERT_GAP_S)
        self.assertEqual(named(self.sent[1][1]),[f'request-{i:03}' for i in range(20,30)])
        for days in (1,2,30): self.assertEqual(self.passing(11000+days*86400)['overdue_rows']['due'],0)
        self.assertEqual(sum(r['state']=='open' for r in self.ob.store_state(self.root)[0].values()),330)

    def test_a_report_its_pull_requests_settled_closes_with_that_proof_and_nothing_else_does(self):
        ends=lambda at:time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(at))
        states={'2001':['MERGED',ends(10500)],'2002':['CLOSED',ends(10500)],'2003':['OPEN',''],'2005':['MERGED',ends(10500)],'2004':['MERGED',ends(9000)]}
        live=[{'address':'box/t1','agent':'codex','state':'live'}]
        report=lambda i,text,**extra:{**dict(t='open',id=i,source='handoff',owner='t1',ts=10000,item=text,next='read it'),'from':'box/t9',**extra}
        rows=[report('both-ended','READY #2001, replaces #2002'),report('link-only','READY https://github.com/o/r/pull/2001'),
              report('sender-gone','READY #2001, next is #2003',pr='2001'),report('sender-lives','READY #2005, next is #2003',pr='2005',**{'from':'box/t1'}),
              report('one-open','READY #2003'),report('about-another','#2003 waits for #2001',pr='2003'),report('unreadable','READY #2009'),
              report('after-merge','#2004: one real fault on production'),report('no-pr','the page is ready'),
              report('his-words','Simon (verbatim): "check the price on #2001"'),report('his-order','Simon ordered #2001 merged'),
              report('ordered','close #2002'),report('for-him','#2001 needs a word',owner='simon'),
              report('a-promise','tell the team when #2001 is live',after={'prs':['2001']}),
              report('for-after','READY #2001. Tell me when it is merged; I then read its first log'),report('a-ticket','READY #2001. Please file one more ticket: the slow test'),
              report('his-choice','READY #2001. Simon decides: the table of perks'),report('unpushed','READY #2001. The other fix is built, not pushed'),
              report('was-cut','READY #2001',report='READY #2001 '+'x'*(self.ob.REPORT_MAX-12)),report('cut-before','READY #2001',report='READY #2001 '+'x'*988),
              dict(report('his-ask','why is #2001 slow?'),source='request')]
        rows+=[report('has-an-owner','READY #2001'),dict(t='block',id='has-an-owner',ts=10001,evidence='look at the page',reason='look at the page',owner='t1')]
        (self.root/self.ob.STORE).write_text(''.join(json.dumps(r)+'\n' for r in rows))
        with mock.patch.dict(os.environ,{'OBLIGATIONS_PR_STATES':json.dumps(states),'OBLIGATIONS_LIVE':json.dumps(live)}), \
             mock.patch.object(self.ob,'origin_repo',return_value=('o','r')), \
             mock.patch.object(self.ob,'_decisions',return_value=[{'pr':'2002'}]):
            self.assertEqual(self.ob.settle_reports(self.root,11000),2)
            self.ob._decisions.return_value=[]
            self.assertEqual(self.ob.settle_reports(self.root,11000),2)
            self.assertEqual(self.ob.settle_reports(self.root,11000),0)
        state=self.ob.store_state(self.root)[0]
        self.assertEqual({i for i,r in state.items() if r['state']=='closed'},{'both-ended','link-only','sender-gone','ordered'})
        self.assertRegex(state['both-ended']['evidence'],r'#2001 merged [^,]+, #2002 closed ')
        self.assertIn('box/t9 ended',state['sender-gone']['evidence'])

    def test_a_removal_by_hand_is_proven_only_by_a_look_on_every_machine(self):
        import machine_allocator as alloc
        fleet=[dict(name='here',local=True),dict(name='far',herdr='far'),dict(name='off',herdr='off',runs=['none'])]
        said={'here':'looked\n','far':'looked\n'}
        def run(argv,**_):
            where=argv[3] if argv[0]=='hc' else 'here'
            self.assertIn('.agents/hooks/old.py',argv); seen.append(where)
            return subprocess.CompletedProcess(argv,0 if said[where] else 1,said[where],'')
        def close(*paths):
            seen.clear()
            with mock.patch.object(alloc,'read_registry',return_value={'machines':fleet}): return self.ob.gone_everywhere(paths,run)
        seen=[]
        self.assertEqual(close('~/.agents/hooks/old.py'),'absent on all 2 machines: ~/.agents/hooks/old.py'); self.assertEqual(seen,['here','far'],'one he ruled out is never asked')
        said['far']='.agents/hooks/old.py\nlooked\n'; self.assertRaisesRegex(SystemExit,'still on far',close,'~/.agents/hooks/old.py')
        said['far']=''; self.assertRaisesRegex(SystemExit,'far could not be read',close,'~/.agents/hooks/old.py')
        fleet[1]['_quiet_order']={'machine':'far'}; self.assertRaisesRegex(SystemExit,'quiet',close,'~/.agents/hooks/old.py')
        self.assertRaisesRegex(SystemExit,'inside the home folder',close,'/etc/hosts')

    def test_a_worker_on_a_machine_out_of_reach_has_not_ended(self):
        listed=lambda **more:self.ob.TerminalInventory([dict(address='t1',agent='claude-code',state='idle')],**more)
        self.assertEqual([self.ob.owner_alive('box/t4',t) for t in (listed(),listed(away=['box']))],[False,None])
        self.assertEqual([self.ob.owner_alive(o,listed()) for o in ('t1 export-page','t2 export-page')],[True,False],'signed with its name')

    def test_an_old_backlog_told_for_the_first_time_is_not_called_new(self):
        day,typed=86400,dict(source='request',next=self.ob.TYPED_NEXT,evidence=None,next_check_at=None)
        self.seed(id='old-report',source='handoff'); self.seed(id='old-words',**typed); self.seed(id='today',ts=10000+2*day)
        with mock.patch.object(self.ob,'typed_daily',return_value=0):
            self.passing(11000+2*day)
        text=self.sent[0][1]
        self.assertIn('1 rows new or changed, and 1 older ones never confirmed as told before; 1 of the 2 are asks he typed',text)
        self.assertNotIn('old-words',text,'the daily list has it')

    def test_his_words_without_a_next_step_are_named_when_new_and_once_more_after_three_days(self):
        day,ob=86400,self.ob
        ask=lambda i,at,**more:{**dict(t='open',id=i,source='request',owner='orchestrator',ts=at,item='ok and '+i,next=ob.TYPED_NEXT,evidence='x',next_check_at=10**9),**more}
        for row in (ask('first',10000),ask('second',11000),ask('young',2*day),ask('planned',10000,next='ask the vendor'),ask('done',10000)): ob.store_add(self.root,row)
        ob.store_add(self.root,dict(t='close',id='done',ts=10001,evidence='#1'))
        lists=lambda:[[l.split(' |')[0][2:] for l in text.splitlines() if l.startswith('- ')] for _,text in self.sent if 'Daily list' in text]
        self.assertTrue(ob.TYPED_DAILY)
        with mock.patch.object(ob,'TYPED_DAILY',False): self.passing(11000+day)
        self.assertEqual(lists(),[],'one switch turns it off'); self.sent.clear()
        answers,typed=['pending','pending',True],[]
        for at in (11000+day,11300+day,11600+day):
            self.passing(at,send=lambda root,text:typed.append(text) or answers.pop(0))
        self.assertEqual(len(set(typed)),1,'an unconfirmed list is only looked up again')
        self.passing(12000+day); self.assertEqual(lists(),[],'once a day')
        ob.store_add(self.root,dict(t='block',id='first',ts=12001+day,evidence='waits for the vendor',reason='waits for the vendor',owner='t4'))
        self.passing(12000+2*day); self.passing(12000+3*day+1000); self.passing(12000+4*day+2000)
        self.assertEqual(lists(),[[],['young'],['second']],'told and unchanged is only counted; after three days once more')

    def test_a_closing_report_that_leaves_nothing_ends_with_its_worker(self):
        git=lambda *a:subprocess.run(['git','-C',str(self.root),'-c','user.name=t','-c','user.email=t@t',*a],check=True,capture_output=True,text=True).stdout.strip()
        git('init','-q'); git('commit','-q','--allow-empty','-m','one'); pushed=git('rev-parse','HEAD')
        git('update-ref','refs/remotes/origin/main',pushed); git('commit','-q','--allow-empty','-m','two'); only_here=git('rev-parse','HEAD')
        last=lambda kept,more='':f'REPORT: done\nStopped. {more}\ndone, preserved: {kept}, learned: 235d'
        report=lambda i,text,sender='box/t9':{**dict(t='open',id=i,source='handoff',owner='t1',ts=10000,item=text,report=text,next='read it'),'from':sender}
        rows=[report('kept-nothing',last('none')),report('pushed',last(pushed)),report('only-here',last(only_here)),report('lives',last('none'),'box/t1'),
              report('asks',last('none','Please choose A or B.')),report('no-learning','done, preserved: none'),report('plain','the page is ready')]
        (self.root/self.ob.STORE).write_text(''.join(json.dumps(r)+'\n' for r in rows))
        with mock.patch.dict(os.environ,{'OBLIGATIONS_LIVE':json.dumps([{'address':'box/t1','agent':'codex','state':'live'}])}):
            self.assertEqual(self.ob.settle_reports(self.root,11000),2)
        state=self.ob.store_state(self.root)[0]
        self.assertEqual({i:r['evidence'] for i,r in state.items() if r['state']=='closed'},
                         {'kept-nothing':'its worker box/t9 ended and it kept nothing','pushed':f'its worker box/t9 ended and {pushed} is on the remote'})

    def test_a_pending_summary_waits_out_the_gap_before_it_is_typed_again(self):
        import agent_roles
        self.seed()
        with mock.patch.object(agent_roles,'load',return_value={}),mock.patch.object(agent_roles,'profile_here',return_value=('fixture',True)), \
             mock.patch.object(agent_roles,'find',return_value={'address':'top'}), \
             mock.patch.object(agent_roles,'send',return_value=(2,'PENDING top')) as typed,mock.patch.object(sv,'run',return_value=(0,str(self.root))):
            self.passing(10100,send=sv.overdue_send)
            self.seed(id='ask-next')  # the count in the text changes, so it would queue as a second message
            self.passing(10700,send=sv.overdue_send)
            texts=lambda:len({c.args[3] for c in typed.call_args_list})  # the same text again only reads its receipt
            self.assertEqual(texts(),1)
            self.passing(10100+self.ob.ALERT_GAP_S,send=sv.overdue_send)
            self.assertEqual(texts(),2)
        self.assertFalse(any(row.get('last_overdue_alert') for row in self.ob.store_state(self.root)[0].values()))

    def test_a_pending_summary_counts_as_sent_only_once_the_receiver_has_it(self):
        self.seed()
        answers,typed=['pending','pending',True],[]
        send=lambda root,text:typed.append(text) or answers.pop(0)
        self.assertEqual([self.passing(at,send=send)['overdue_rows']['sent'] for at in (10100,10400,10700,11000)],[0,0,1,0])
        self.assertEqual(len(set(typed)),1,'the same text only reads its receipt')
        self.assertTrue(self.ob.store_state(self.root)[0]['ask-demo']['last_overdue_alert'])
        self.seed(id='ask-next',next_check_at=11001)
        answers[:]=['pending','pending',True]
        self.passing(10100+self.ob.ALERT_GAP_S,send=send)
        got=self.passing(10100+2*self.ob.ALERT_GAP_S,send=send)['overdue_rows']
        self.assertEqual((got['sent'],got['waiting']),(0,1),'never confirmed: it goes into the next summary')

    def test_each_row_is_alerted_to_the_orchestrator_of_the_chat_it_came_from(self):
        import agent_roles
        route=lambda profile:{'role':'orchestrator','profile':profile}
        self.seed(id='ask-acme',reply_to=route('acme'))
        self.seed(id='ask-mine',reply_to=route('personal'))
        self.seed(id='fault-own')  # no origin: the ledger root's own Orchestrator
        self.seed(id='ask-lost',reply_to=None)  # its origin could not be read
        self.seed(id='ask-gone',reply_to=route('no-such-profile'))
        profiles={'personal':{'owner':True},'acme':{}}
        with mock.patch.object(agent_roles,'load',return_value={}),mock.patch.object(agent_roles,'profile_here',return_value=('personal',True)), \
             mock.patch.object(agent_roles.boundaries,'profiles',return_value=profiles), \
             mock.patch.object(agent_roles,'find',return_value={'address':'top'}) as find, \
             mock.patch.object(agent_roles,'send',return_value=(0,'top')) as typed,mock.patch.object(sv,'run',return_value=(0,str(self.root))):
            got=self.passing(10100,send=sv.overdue_send)['overdue_rows']
            named={c.kwargs.get('target_profile'):sorted(line.split(' |')[0] for line in c.args[3].splitlines() if line.startswith('- '))
                   for c in typed.call_args_list}
            self.assertEqual(named,{None:['- ask-mine','- fault-own'],'acme':['- ask-acme']})
            self.assertEqual({(c.kwargs['profile'],c.kwargs['owner']) for c in find.call_args_list},{('acme',False),('personal',True)})
        self.assertEqual((got['due'],got['sent'],got['unknown'],got['messages']),(5,3,2,2))
        state=self.ob.store_state(self.root)[0]
        self.assertEqual(sorted(i for i,row in state.items() if row.get('last_overdue_alert')),['ask-acme','ask-mine','fault-own'])

    def test_a_chat_tells_only_its_own_profile_and_the_other_list_waits_for_a_chat_there(self):
        """27 Dec 2026: the lists of a work project reached its Orchestrator with a personal chat as their sender."""
        import agent_roles, boundaries
        config=self.tmp/'host/.agents'
        (config/self.ob.STORE).parent.mkdir(parents=True)
        row=dict(t='open',source='ask-audit',owner='worker-z',session='s',ts=10000,item='render it',next='open it',evidence='',next_check_at=10060)
        self.ob.store_add(self.root,dict(row,id='shop-row'))
        self.ob.store_add(self.root,dict(row,id='asked-at-home',reply_to={'role':'orchestrator','profile':'personal'}))
        self.ob.store_add(config,dict(row,id='config-row'))
        self.ob.store_add(config,dict(row,id='asked-at-acme',reply_to={'role':'orchestrator','profile':'acme'}))
        side=lambda path:'acme' if 'shop' in str(path) else 'personal'
        told=[]
        send=lambda root,text,target='':told.append((Path(root).name,target,sorted(l.split(' |')[0][2:] for l in text.splitlines() if l.startswith('- ')))) or True
        def chat(profile, at):
            del told[:]
            with mock.patch.object(boundaries,'pass_profiles',return_value={profile}):
                self.passing(at,send=send)
            return sorted(told)
        with mock.patch.dict(os.environ,{'AGENT_HOME':str(config)}),mock.patch.object(agent_roles.boundaries,'profiles',return_value={'personal':{'owner':True},'acme':{}}), \
             mock.patch.object(agent_roles,'profile_here',side_effect=lambda root,ident=None:(side(root),side(root)=='personal')):
            before=(self.root/self.ob.STORE).read_bytes()
            self.assertEqual(chat('personal',10100),[('.agents','',['config-row'])])
            self.assertEqual((self.root/self.ob.STORE).read_bytes(),before,'nothing says it was told')
            self.assertEqual(chat('personal',10100+self.ob.ALERT_GAP_S),[],'and it stays with the other side')
            self.assertEqual(chat('acme',10200+self.ob.ALERT_GAP_S),[('.agents','acme',['asked-at-acme']),('shop','',['asked-at-home','shop-row'])],'it waited, and came once a chat there ran')
            self.assertEqual(chat('acme',10300+2*self.ob.ALERT_GAP_S),[])
        lists=[r for r in map(json.loads,(self.tmp/'pass-events.jsonl').read_text().splitlines()) if r['t']=='obligation-lists']
        self.assertEqual([(r['sent'],r['crossed']) for r in lists],[(1,0),(2,0)])

    def test_the_profiles_of_a_pass_are_those_of_the_chat_that_started_it(self):
        import boundaries
        homes={'personal':{'logins':{'claude':'~/.claude-mine'}},'shop':{'logins':{'claude':'~/.claude-mine'}},'acme':{'logins':{}}}
        with mock.patch.object(boundaries,'profiles',return_value=homes),mock.patch.object(boundaries,'origin',return_value=''), \
             mock.patch.object(boundaries,'profile_of',return_value='folder'),mock.patch.dict(os.environ,{'CLAUDECODE':'1'}):
            for name in ('CODEX_THREAD_ID','CODEX_SESSION_ID','CLAUDE_CONFIG_DIR'): os.environ.pop(name,None)
            self.assertEqual(REAL_PROFILES(),{'acme'},'the default login')
            os.environ['CLAUDE_CONFIG_DIR']=str(Path.home()/'.claude-mine')
            self.assertEqual(REAL_PROFILES(),{'personal','shop'})
            os.environ['CODEX_THREAD_ID']='c1'
            self.assertEqual(REAL_PROFILES(),{'folder'},'its login is the same for all')
            del os.environ['CODEX_THREAD_ID'],os.environ['CLAUDECODE'],os.environ['CLAUDE_CONFIG_DIR']
            os.environ['HC_TERMINAL_ID']='t1'
            self.assertEqual(REAL_PROFILES(),{'folder'},'a timer, or a chat that no login names')

    def test_a_row_from_another_profiles_chat_is_not_config_work_for_being_in_this_repository(self):
        import agent_roles
        term=lambda a,parent,**labels:dict(address=a,parent=parent,name='',state='live',agent='codex',status=dict(state='idle'),labels=labels)
        fleet=json.dumps([term('t1',None,role='orchestrator',profile='personal'),
            term('t30','t1',role='sub-orchestrator',scope='config',profile='personal',area='config')])
        self.seed(id='ask-acme',reply_to={'role':'orchestrator','profile':'acme'})
        self.seed(id='loose')
        sent=[]
        send=lambda root,text,target='':sent.append((target,[l.split(' |')[0][2:] for l in text.splitlines() if l.startswith('- ')])) or True
        with mock.patch.dict(os.environ,{'AGENT_SEATS':fleet,'AGENT_HOME':str(self.root)}), \
             mock.patch.object(agent_roles.boundaries,'profiles',return_value={'personal':{'owner':True},'acme':{}}), \
             mock.patch.object(agent_roles,'profile_here',return_value=('personal',True)):
            self.passing(10100,send=send)
        self.assertEqual(dict(sent),{'acme':['ask-acme'],self.ob.CONFIG_CONTACT:['loose']})

    def fleet(self, worker='idle'):
        term=lambda a,parent,state,**labels:dict(address=a,parent=parent,name='',state='live',agent='codex',status=dict(state=state),labels=labels)
        return json.dumps([term('t1',None,'idle',role='orchestrator',profile='fixture'),
            term('t10','t1','idle',role='sub-orchestrator',scope='project',profile='fixture',area='pr-checks'),term('t11','t10',worker)])

    def test_a_live_check_goes_to_its_areas_lead_and_comes_up_when_it_is_silent(self):
        import agent_roles
        check=dict(id='c1',signal='signups',deadline_seconds=0,cadence_seconds=0)
        self.seed(id='product-watch-700',source='product',owner='orchestrator',session='',pr='700',repo='o/r',criteria=[check],
                  landed_at=10000,next_check_at=None)
        sent=[]
        send=lambda root,text,target='':sent.append((target,text)) or True
        with mock.patch.dict(os.environ,{'AGENT_SEATS':self.fleet()}),mock.patch.object(agent_roles,'profile_here',return_value=('fixture',True)):
            self.passing(10100,send=send)
            self.passing(10100+agent_roles.SILENT_S-60,send=send)
            self.assertEqual([t for t,_ in sent],['area:fixture:pr-checks'])
            self.passing(10100+agent_roles.SILENT_S,send=send)
            self.passing(10100+agent_roles.SILENT_S+self.ob.ALERT_GAP_S,send=send)
        self.assertEqual([t for t,_ in sent],['area:fixture:pr-checks',''])
        self.assertIn('up: its area was told over 30 minutes ago',sent[1][1])
        self.assertNotIn('sub-orchestrator:after-merge',[t for t,_ in sent])
        self.assertNotIn('up:',sent[0][1])

    def test_a_watch_check_is_told_to_one_role_only(self):
        import agent_roles
        self.seed(id='product-watch-701',source='product',owner='orchestrator',session='',pr='701',repo='o/r',landed_at=10000,
                  next_check_at=None,delivery=dict(watch=dict(since=10000,checks=[10050,99000])),criteria=[dict(id='c1',signal='signups',deadline_seconds=0,cadence_seconds=0)])
        sent=[]
        send=lambda root,text,target='':sent.append(target) or True
        with mock.patch.dict(os.environ,{'AGENT_SEATS':self.fleet()}),mock.patch.object(agent_roles,'profile_here',return_value=('fixture',True)):
            self.passing(10100,send=send)
        self.assertEqual(sent,['sub-orchestrator:after-merge'])

    def test_a_row_a_working_agent_holds_does_not_come_up(self):
        import agent_roles
        self.seed(id='ask-busy',source='handoff',owner='t11')
        sent=[]
        send=lambda root,text,target='':sent.append(target) or True
        with mock.patch.dict(os.environ,{'AGENT_SEATS':self.fleet('working')}),mock.patch.object(agent_roles,'profile_here',return_value=('fixture',True)):
            self.passing(10100,send=send)
            self.passing(10100+agent_roles.SILENT_S,send=send)
        self.assertEqual(sent,['area:fixture:pr-checks'])

    def test_only_what_the_orchestrator_has_counts_as_delivered(self):
        import agent_roles
        for code,want in ((0,True),(2,'pending'),(agent_roles.KEPT,'pending'),(4,False)):
            with self.subTest(code),mock.patch.object(agent_roles,'profile_here',return_value=('work',True)), \
                 mock.patch.object(agent_roles,'find',return_value={'address':'home/t1'}), \
                 mock.patch.object(agent_roles,'send',return_value=(code,'a line')),mock.patch.object(sv,'run',return_value=(0,str(self.root))):
                self.forget()
                self.assertEqual(sv.overdue_send(self.root,'text'),want)

    def forget(self):
        (sv.state_dir()/'notices.json').unlink(missing_ok=True)

    def door(self, send, session='chat', chat=None):
        """overdue_send to one live Orchestrator, whose own file (`self.took`) says what it took."""
        import agent_roles, merge_record, worker_liveness
        for one in (mock.patch.object(agent_roles,'load',return_value={}),mock.patch.object(agent_roles,'profile_here',return_value=('fixture',True)),
                    mock.patch.object(agent_roles,'find',return_value=chat or {'address':'top','created_ms':1,'agent':'claude-code'}),
                    mock.patch.object(agent_roles,'send',side_effect=send),mock.patch.object(sv,'run',return_value=(0,str(self.root))),
                    mock.patch.object(merge_record,'terminal_session',return_value=session),
                    mock.patch.object(worker_liveness,'taken',side_effect=lambda address,text,*_:text in self.took)):
            one.start();self.addCleanup(one.stop)
        self.took=set()

    def at(self, t, text):
        with mock.patch.object(sv,'now',return_value=t): return sv.overdue_send(self.root,text)

    def test_a_notice_without_a_receipt_is_typed_once(self):
        """31 Dec 2026 to 2 Jan 2027: one note was typed 92 times, because such a send ended in an error and nobody noted it."""
        typed=[]
        def send(roles,role,cwd,text,**kw):
            typed.append(text); raise SystemExit('agent_roles: unconfirmed dispatch to top')
        self.door(send)
        self.assertEqual([self.at(1000+n*600,'two steps are due') for n in range(20)],['pending']*20)
        self.assertEqual(len(typed),1)
        self.took={'two steps are due'}
        self.assertIs(self.at(14000,'two steps are due'),True,'its own file shows that it took it')
        self.assertEqual(len(typed),1)

    def test_a_chat_that_did_not_take_the_last_notice_gets_no_second_one(self):
        typed=[]
        self.door(lambda roles,role,cwd,text,**kw:typed.append(text) or (2,'PENDING'))
        self.assertEqual((self.at(1000,'one row'),self.at(9000,'two rows')),('pending',False))
        self.took={'one row'}
        self.assertEqual(self.at(9600,'three rows'),'pending')
        self.assertEqual(typed,['one row','three rows'])

    def test_a_chat_nobody_can_read_waits_only_the_usual_gap(self):
        typed=[]
        self.door(lambda roles,role,cwd,text,**kw:typed.append(text) or (2,'PENDING'),session='')
        self.at(1000,'one row'); self.at(2000,'two rows'); self.at(1000+self.ob.ALERT_GAP_S,'three rows')
        self.assertEqual(typed,['one row','three rows'])

    def test_a_chat_with_an_empty_plan_gets_nothing_until_its_reset(self):
        typed=[]
        self.door(lambda roles,role,cwd,text,**kw:typed.append(text) or (0,'top'))
        self.plan.return_value=('seven_day',99,5000)
        self.assertEqual([self.at(1000+n,f'{n} rows') for n in range(5)],[False]*5)
        self.plan.return_value=None
        self.assertIs(self.at(6000,'6 rows'),True)
        self.assertEqual(typed,['6 rows'])

    def test_a_new_chat_in_the_same_terminal_is_told_again(self):
        typed=[]; chat={'address':'top','created_ms':1}
        self.door(lambda roles,role,cwd,text,**kw:typed.append(text) or (0,'top'),chat=chat)
        self.at(1000,'one row'); self.at(1100,'one row'); chat['created_ms']=2; self.at(1200,'one row')
        self.assertEqual(typed,['one row','one row'])

    def test_an_area_summary_is_sent_to_that_lead_and_wakes_nobody(self):
        import agent_roles
        with mock.patch.object(agent_roles.boundaries,'profiles',return_value={'work':{}}), \
             mock.patch.object(agent_roles,'find',return_value={'address':'t10'}), \
             mock.patch.object(agent_roles,'send',return_value=(0,'t10')) as typed,mock.patch.object(sv,'run',return_value=(0,str(self.root))):
            self.assertTrue(sv.overdue_send(self.root,'text','area:work:pr-checks'))
        self.assertEqual(typed.call_args.args[1],'sub-orchestrator')
        self.assertEqual((typed.call_args.kwargs['area'],typed.call_args.kwargs['target_profile'],typed.call_args.kwargs['wake']),
                         ('pr-checks','work',False))

    def test_a_list_for_the_config_lead_alone_waits_when_there_is_none(self):
        import agent_roles
        for live in (True, False):
            found=lambda roles,name,**kw: {'address':'t9'} if name=='orchestrator' or live and kw.get('scope')=='config' else None
            with mock.patch.object(agent_roles,'load',return_value={}),mock.patch.object(agent_roles,'profile_here',return_value=('fixture',True)), \
                 mock.patch.object(agent_roles,'find',side_effect=found),mock.patch.object(agent_roles,'send',return_value=(0,'t9')) as typed, \
                 mock.patch.object(sv,'run',return_value=(0,str(self.root))), mock.patch.dict(os.environ,{'AGENT_HOME':str(self.root)}):
                self.assertEqual(sv.overdue_send(self.root,'rows',self.ob.CONFIG_LEAD),live)
            self.assertEqual([(c.args[1],c.kwargs.get('scope')) for c in typed.call_args_list],[('sub-orchestrator','config')] if live else [])

    def test_what_falls_due_after_a_merge_goes_to_that_role_and_with_none_live_the_orchestrator_is_told_to_start_it(self):
        import agent_roles
        for live,role,area,start in ((True,'sub-orchestrator','after-merge',False),(False,'orchestrator',None,True)):
            found=lambda roles,name,**kw: {'address':'top'} if name=='orchestrator' or live else None
            with mock.patch.object(agent_roles,'load',return_value={}),mock.patch.object(agent_roles,'profile_here',return_value=('fixture',True)), \
                 mock.patch.object(agent_roles,'find',side_effect=found),mock.patch.object(agent_roles,'send',return_value=(0,'top')) as typed, \
                 mock.patch.object(sv,'run',return_value=(0,str(self.root))):
                self.assertTrue(sv.overdue_send(self.root,'two are due',self.ob.AFTER_MERGE_OWNER))
            self.assertEqual((typed.call_args.args[1],typed.call_args.kwargs.get('area')),(role,area))
            self.assertEqual('agent_roles.py start sub-orchestrator --area after-merge' in typed.call_args.args[3],start)
            self.assertTrue(live or typed.call_args.args[3].startswith('[from '),'a label put in front on the way would hide that the chat took it')

    def test_a_config_row_with_no_recorded_origin_says_so(self):
        self.seed(id='ask-old')
        sent=[]
        keep=lambda root,text:sent.append(text) or True
        with mock.patch.dict(os.environ,{'AGENT_HOME':str(self.root)}):
            got=self.passing(10100,send=keep)['overdue_rows']
        self.assertEqual((got['sent'],got['unknown']),(1,1))
        self.assertIn('no record of who asked',sent[0])
        self.seed(id='ask-shop')
        self.passing(10100+self.ob.ALERT_GAP_S,send=keep)
        self.assertNotIn('no record of who asked',sent[1])  # a project's own row stays with its own Orchestrator

    def test_a_config_row_reaches_the_config_contact_when_no_orchestrator_lives_there(self):
        import agent_roles
        self.seed(id='machine-health',owner='orchestrator')
        for home,live,want in ((True,(),'sub-orchestrator'),(True,('orchestrator',),'orchestrator'),(False,(),None)):
            found=lambda roles,role,**kw:{'address':'top'} if role in (live or ('sub-orchestrator',)) else None  # noqa: B023,E731
            with mock.patch.object(agent_roles,'load',return_value={}),mock.patch.object(agent_roles,'profile_here',return_value=('personal',True)), \
                 mock.patch.object(agent_roles,'find',side_effect=found),mock.patch.object(agent_roles,'send',return_value=(0,'top')) as typed, \
                 mock.patch.object(sv,'run',return_value=(0,str(self.root))), \
                 mock.patch.dict(os.environ,{'AGENT_HOME':str(self.root if home else self.root.parent)}):
                self.forget()
                self.assertEqual(sv.overdue_send(self.root,'text'),want is not None)
            self.assertEqual([c.args[1] for c in typed.call_args_list],[want] if want else [])

    def test_a_failed_delivery_is_counted_and_the_rest_of_the_pass_still_runs(self):
        self.seed()
        def gone(root,text): raise SystemExit('agent_roles: hc ls failed: fixture')
        got=self.passing(10100,send=gone)
        self.assertEqual((got['overdue_rows']['unknown'],got['overdue_rows']['sent']),(1,0))
        self.assertIn('hc ls failed',got['overdue_rows']['reasons'][0])
        self.assertEqual((got['asks'],got['queue_check']),('isolated fixture','isolated fixture'))
        events=[json.loads(line) for line in (self.tmp/'pass-events.jsonl').read_text().splitlines()]
        self.assertIn('hc ls failed',[e for e in events if e['t']=='supervisor-pass'][0]['overdue_rows']['reasons'][0])
        self.assertEqual(self.passing(10200,send=gone)['overdue_rows']['unknown'],0)  # it may have been typed: the gap holds

    def test_a_broken_alert_pass_still_writes_its_row_and_starts_the_later_checks(self):
        with mock.patch.object(sv,'pass_lock',side_effect=[contextlib.nullcontext(True),PermissionError('fixture')]):
            got=self.passing(10100)
        self.assertEqual(got['overdue_rows']['status'],'failed')
        self.assertEqual(got['queue_check'],'isolated fixture')
        self.assertIn('supervisor-pass',(self.tmp/'pass-events.jsonl').read_text())

    def test_a_log_that_cannot_be_written_stops_no_later_check(self):
        import orchestrator_log
        with mock.patch.object(orchestrator_log,'_append',side_effect=PermissionError('fixture')) as wrote:
            got=self.passing(10100)
        self.assertTrue(wrote.called)
        self.assertEqual((got['asks'],got['queue_check']),('isolated fixture','isolated fixture'))

    def test_a_pass_that_finds_the_alerts_taken_leaves_the_row_to_the_one_that_holds_them(self):
        with mock.patch.object(sv,'pass_lock',side_effect=[contextlib.nullcontext(True),contextlib.nullcontext(False)]):
            got=self.passing(10100)
        self.assertEqual((got['overdue_rows']['status'],got['queue_check']),('alerts in flight','isolated fixture'))
        log=self.tmp/'pass-events.jsonl'
        self.assertNotIn('supervisor-pass',log.read_text() if log.exists() else '')

    def test_the_configs_own_checks_start_once_an_hour_on_any_machine_and_never_stop_the_pass(self):
        calls, home, checks = [], self.tmp/'watch-home', self.tmp/'checks'
        def begin(at, dry=False, start=lambda argv,**kw:calls.append((argv,kw))):
            with mock.patch.object(sv,'HOME',home),mock.patch.object(self.config_home,'is_home',return_value=(False,'a server')), \
                 mock.patch.dict(os.environ,{'AGENT_CHECKS_STATE':str(checks),'CLAUDE_CODE_SESSION_ID':'x'}):
                return WATCH_PASS(at,dry,start=start)
        self.assertEqual(begin(1e6),'not here')  # no config on this machine
        (home/'.agents/.git').mkdir(parents=True)
        self.assertEqual([begin(1e6,dry=True),begin(1e6),begin(1e6+3000),begin(1e6+3600)],['not here','started','not due','started'])
        argv,given=calls[0]
        self.assertEqual((argv[-2:],given['start_new_session'],given['stdout']),([str(sv.HERE/'config_checks.py'),'run'],True,subprocess.DEVNULL))
        self.assertNotIn('CLAUDE_CODE_SESSION_ID',given['env'])
        self.assertEqual(len(calls),2,'a machine that is not home asks no other')
        del calls[:]
        with mock.patch.object(sv,'HOME',home),mock.patch.object(self.config_home,'is_home',return_value=(True,'')), \
             mock.patch.dict(os.environ,{'AGENT_CHECKS_STATE':str(checks)}):
            self.assertEqual(WATCH_PASS(1.5e6,False,start=lambda argv,**kw:calls.append((argv,kw))),'started')
        self.assertEqual([c[0][4:] for c in calls],[[str(sv.HERE/'config_checks.py'),'run'],[str(sv.HERE/'session-reaper.py'),'fleet','--event','Hourly','--no-timer']])
        def broken(*_,**__): raise OSError('fixture')
        self.assertEqual(begin(2e6,start=broken),'OSError')
        with mock.patch.object(sv,'watch_pass',return_value='OSError'):
            self.assertEqual(self.passing(10100)['queue_check'],'isolated fixture')

    def test_a_pass_of_a_test_starts_no_repair_of_its_own(self):
        """29 Dec 2026: a pass in a test started two real repair looks from a copy whose state held a due one."""
        self.assertEqual(self.passing(10100)['repair'], 'isolated fixture')

    def test_a_repair_that_found_no_room_is_looked_at_again_by_the_pass_when_due(self):
        calls, state = [], self.tmp/'repair'
        state.mkdir()
        look = lambda dry=False: REPAIR_PASS(dry, start=lambda argv,**kw:calls.append((argv,kw)))
        with mock.patch.dict(os.environ,{'CONFIG_REPAIR_STATE':str(state),'CONFIG_REPAIR_NOW':'1000000','CLAUDE_CODE_SESSION_ID':'x'}):
            self.assertEqual(look(),'not due')  # no pass without room left a time
            (state/'again.json').write_text(json.dumps({'at':1000001,'until':1003000}))
            self.assertEqual(look(),'not due')
            (state/'again.json').write_text(json.dumps({'at':999999,'until':1003000}))
            self.assertEqual([look(dry=True),look()],['not due','started'])
            with mock.patch.object(sv,'repair_pass',return_value='started') as asked:
                self.assertEqual(self.passing(10100)['repair'],'started')
            asked.assert_called_once()
        argv,given=calls[0]
        self.assertEqual((argv[-3:],given['start_new_session'],given['stdout']),([str(sv.HERE/'config_repair.py'),'work','--again'],True,subprocess.DEVNULL))
        self.assertNotIn('CLAUDE_CODE_SESSION_ID',given['env'])

    def test_an_unchanged_row_is_told_once_and_a_changed_one_again(self):
        self.seed()
        self.assertEqual(self.passing(10100)['overdue_rows']['sent'],1)
        self.assertEqual(self.passing(10100+3*3600)['overdue_rows']['sent'],0)
        self.assertEqual(self.passing(10100+7*86400)['overdue_rows']['sent'],1)  # past its deadline: named once more
        self.assertEqual(self.passing(10100+7*86400+3*3600)['overdue_rows']['sent'],0)
        self.seed(next_check_at=10200)
        self.assertEqual(self.passing(10100+8*86400)['overdue_rows']['sent'],1)
        self.assertEqual(len(self.sent),3)

    def test_rows_that_fall_due_one_by_one_share_a_summary_every_two_hours(self):
        self.seed()
        self.passing(10100)
        for i in range(6):
            self.seed(id=f'ask-later-{i}',next_check_at=10200+i*600)
            self.assertEqual(self.passing(10300+i*600)['overdue_rows']['sent'],0)
        self.assertEqual(self.passing(10100+self.ob.ALERT_GAP_S)['overdue_rows']['sent'],6)
        self.assertEqual(len(self.sent),2)

    def test_refused_send_marks_no_row_and_retries_the_next_pass(self):
        self.seed()
        self.assertEqual(self.passing(10100,send=lambda root,text:False)['overdue_rows']['sent'],0)
        self.assertFalse(self.ob.store_state(self.root)[0]['ask-demo'].get('last_overdue_alert'))
        self.assertEqual(self.passing(10101)['overdue_rows']['sent'],1)

    def test_a_row_of_the_config_contact_reaches_it_or_any_live_orchestrator(self):
        import agent_roles
        self.seed(id='outcome-1',owner='sub-orchestrator',scope='config',source='real-use',reply_to={'role':'orchestrator','profile':'home'})
        for n,(live,want) in enumerate(((('sub-orchestrator','acme'),('sub-orchestrator',{'scope':'config','wake':False})),
                                        (('acme',),('orchestrator',{'target_profile':'acme'})),((),None))):
            def find(roles,role,profile=None,**kw): return {'address':'t1'} if (role if role=='sub-orchestrator' else profile) in live else None
            with mock.patch.object(agent_roles,'load',return_value={}),mock.patch.object(agent_roles,'find',side_effect=find), \
                 mock.patch.object(agent_roles.boundaries,'profiles',return_value={'home':{'owner':True},'acme':{}}), \
                 mock.patch.object(agent_roles,'profile_here',return_value=('home',True)), \
                 mock.patch.object(agent_roles,'send',return_value=(2,'PENDING')) as typed,mock.patch.object(sv,'run',return_value=(0,str(self.root))):
                self.passing(10100+n*self.ob.ALERT_GAP_S,send=sv.overdue_send)
            got=[(c.args[1],c.kwargs) for c in typed.call_args_list]
            self.assertEqual(got,[want] if want else [],live)

    def test_slow_sender_holds_neither_main_pass_lock_nor_row_journal(self):
        self.seed()
        entered,release=threading.Event(),threading.Event()
        errors=[]
        def slow(root,text):
            entered.set()
            if not release.wait(5): raise RuntimeError('fixture sender not released')
            return True
        def invoke():
            try:self.passing(10100,send=slow)
            except BaseException as error:errors.append(error)
        thread=threading.Thread(target=invoke)
        thread.start()
        try:
            self.assertTrue(entered.wait(3),'fake sender was never called')
            with sv.pass_lock() as got:self.assertTrue(got,'network send holds the main pass lock')
            self.seed(id='ask-independent')
            self.assertIn('ask-independent',self.ob.store_state(self.root)[0])
        finally:
            release.set();thread.join(5)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[])

    def test_unknown_project_identity_never_relays_its_ask_to_a_default_profile(self):
        import agent_roles
        self.assertIsNotNone(getattr(sv,'overdue_send',None),'no profile-safe alert sender exists')
        with mock.patch.object(sv,'run',return_value=(128,'')),mock.patch.object(agent_roles,'send') as send:
            self.assertFalse(sv.overdue_send(self.root,'private fixture ask'))
        send.assert_not_called()

    def test_progress_moves_the_check_and_real_proof_is_retained(self):
        self.seed()
        self.ob.store_add(self.root,dict(t='update',id='ask-demo',ts=10050,changes={'next':'verify report'}))
        row=self.ob.store_state(self.root)[0]['ask-demo']
        self.assertEqual(row['next_check_at'],10050+self.ob.OVERDUE_MIN*60)
        self.assertEqual(self.passing(10100)['overdue_rows']['sent'],0)
        self.ob.store_add(self.root,dict(t='close',id='ask-demo',ts=10110,evidence='https://example.invalid/proof/7'))
        self.assertEqual(self.ob.store_state(self.root)[0]['ask-demo']['evidence'],'https://example.invalid/proof/7')


class AsksCadence(Base):
    def test_the_pass_offers_the_open_asks_check_one_run_per_half_hour_on_the_home_machine(self):
        import config_home
        repo = self.tmp / "shop"
        (repo / "sub").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        started, envs = [], []
        def offer(t, cwd=str(repo / "sub"), dry=False, home=True):
            with mock.patch.object(config_home, "is_home", return_value=(home, "test")):
                return ASKS_PASS(t, cwd, dry, start=lambda argv, **kw: (started.append(argv), envs.append(kw["env"])))
        self.assertEqual([offer(1e6, dry=True), offer(1e6, home=False), offer(1e6, cwd="")], ["not here"] * 3)
        with mock.patch.dict(os.environ, HC_TERMINAL_ID="t9", AGENT_DELEGATED_WORKER="1"):
            self.assertEqual([offer(1e6), offer(1e6 + 60), offer(1e6 + 1801)], ["started", "not due", "started"])
        self.assertFalse([k for e in envs for k in sv.CHAT_IDENTITY if k in e], "it would write as the chat that was typed in")
        self.assertIn("PATH", envs[0])
        self.assertEqual([(Path(a[4]).name, a[-1]) for a in started],
                         [(name, str(repo.resolve())) for name in ("ask_audit.py", "auditor.py")] * 2)
        self.assertNotIn("--file", started[0], "it writes no rows before it is switched on")
        with mock.patch.object(sv, "HOME", self.tmp):
            (self.tmp / ".agents").mkdir()
            subprocess.run(["git", "init", "-q", str(self.tmp / ".agents")], check=True)
            self.assertEqual(offer(1e6, cwd=str(self.tmp / ".agents")), "not here")


    def test_every_pass_offers_the_config_repo_its_check(self):
        import config_home
        (self.tmp / ".agents").mkdir()
        repo = self.tmp / "shop"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        started = []
        logins = {}
        def fake(argv, **kw):
            started.append(argv)
            if Path(argv[4]).name != "supervisor.py":  # the queue's check asks no model
                logins[Path(argv[argv.index("--root") + 1]).name] = kw["env"].get("CLAUDE_CONFIG_DIR", "default")
        def passed(at, cwd="", dry=False):
            del started[:]
            with mock.patch.object(config_home, "is_home", return_value=(True, "test")), mock.patch.object(sv, "HOME", self.tmp), \
                 mock.patch.object(sv, "asks_pass", side_effect=lambda t, c, d, **kw: ASKS_PASS(t, c, d, start=fake, **kw)), \
                 mock.patch.object(sv, "now", return_value=at), mock.patch.object(sv, "task_files", return_value=[]), \
                 mock.patch.object(sv, "ps_table", return_value={}), mock.patch.object(sv, "live_sessions", return_value={}), \
                 mock.patch.object(sv, "lease_guard", return_value=(set(), set())), \
                 mock.patch.object(sv, "stalled_workers", return_value=[]), mock.patch.object(sv, "landers", return_value=[]):
                sv.run_pass(cwd=cwd, event="tick", dry=dry)
            return [(Path(a[4]).name, a[5], Path(a[a.index("--root") + 1]).name) for a in started if Path(a[4]).name != "supervisor.py"]
        config = [("ask_audit.py", "tick", ".agents"), ("auditor.py", "tick", ".agents")]
        self.assertEqual(passed(1e6, dry=True), [])
        self.assertEqual(passed(1e6), config)  # no project folder is given
        self.assertEqual(["--file" in a for a in started[:2]], [True, False])
        self.assertEqual(passed(1e6 + 60), [])
        import boundaries
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR="/whoever"), mock.patch.object(boundaries, "folder_profile", side_effect=lambda r: "own" if r.endswith(".agents") else "work"), \
                mock.patch.object(boundaries, "login_env", side_effect=lambda p, agent: ["CLAUDE_CONFIG_DIR=/own"] if p == "own" else []):
            self.assertEqual(passed(1e6 + 1801, str(repo)),
                             [("ask_audit.py", "tick", "shop"), ("auditor.py", "tick", "shop")] + config)
        self.assertEqual(logins, {"shop": "default", ".agents": "/own"}, "each folder's own login pays, not the one of the chat that had its turn")
        self.assertEqual([a[-2:] for a in started if "ask_audit.py" in a[4]], [["--root", str(repo)], ["--root", str(self.tmp / ".agents")]])
        self.assertEqual(["--every" in a and a[a.index("--every") + 1] for a in started if "ask_audit.py" in a[4]], ["24", False], "a project's run is daily")
        self.assertEqual(passed(1e6 + 3700, str(self.tmp / ".agents")), config)


class QueueAudit(Base):
    def report(self, actionable=True):
        lines=['CAPACITY: box; queued job fits'] if actionable else ['HELD: waits on a named human step']
        return json.dumps(dict(findings=lines,actionable=lines if actionable else [],actionable_keys=[['CAPACITY',['box'],['job'],[]]] if actionable else [],summary='queue status'))

    def invoke(self, actionable=True, delivered=None, orchestrator=True):
        import config_home
        import agent_roles
        import worker_liveness
        target=dict(address='t-project',state='live',created_ms=1) if orchestrator else None
        with mock.patch.object(config_home,'is_home',return_value=(True,'home')), \
                mock.patch.object(agent_roles,'profile_here',return_value=('work',False)), \
                mock.patch.object(agent_roles,'find',return_value=target) as find, \
                mock.patch('scheduled_tasks.native_parent',return_value=target), \
                mock.patch.object(worker_liveness,'dispatch',return_value=delivered or {'delivered':True}) as send, \
                mock.patch.object(sv,'run',return_value=(1,self.report(actionable))) as run, \
                mock.patch.dict(os.environ,HC_TERMINAL_ID='random-worker'):
            result=sv.queue_result(str(self.tmp))
        self.assertNotIn('--apply',run.call_args.args[0])
        self.assertNotIn('HC_TERMINAL_ID',run.call_args.kwargs['env'])
        return result,send,find

    def test_queue_audit_is_read_only_before_and_after_the_later_switch(self):
        self.assertFalse(sv.QUEUE_AUTO_START)
        result,send,_=self.invoke()
        self.assertEqual(send.call_args.args[0],'t-project')
        import worker_liveness
        with mock.patch.dict(os.environ,clear=True):
            self.assertEqual(worker_liveness.untagged_sender(send.call_args.args[1]),[])
        self.assertIn('off',send.call_args.args[1].lower())
        with mock.patch.object(sv,'QUEUE_AUTO_START',True):
            result,send,_=self.invoke()
        self.assertIn('check --apply',send.call_args.args[1])
        self.assertEqual(send.call_args.args[0],'t-project')

    def test_queue_audit_goes_to_the_standing_area(self):
        import config_home, agent_roles, worker_liveness
        seats={agent_roles.SUB:dict(address='t-lead',state='live',created_ms=2),'orchestrator':dict(address='t-project',state='live',created_ms=1)}
        with mock.patch.object(config_home,'is_home',return_value=(True,'home')),mock.patch.object(agent_roles,'profile_here',return_value=('work',False)), \
                mock.patch.object(agent_roles,'find',side_effect=lambda roles,role,**kw:seats[role] if role!=agent_roles.SUB or kw.get('area')=='pr-checks' else None), \
                mock.patch('scheduled_tasks.native_parent',side_effect=lambda a,b=None:next(t for t in seats.values() if t['address']==a)), \
                mock.patch.object(worker_liveness,'dispatch',return_value={'delivered':True}) as send, \
                mock.patch.object(sv,'run',return_value=(1,self.report())):
            sv.queue_result(str(self.tmp))
        self.assertEqual(send.call_args.args[0],'t-lead')

    def test_the_config_queue_is_told_to_its_own_sub_orchestrator_and_nobody_else(self):
        import config_home, agent_roles, worker_liveness
        seat=dict(address='t-config',state='live',created_ms=3)
        asleep=dict(address='t-asleep',state='live',created_ms=1)
        def audit(live):
            find=lambda roles,role,**kw:(live and seat) if role==agent_roles.SUB and kw.get('scope')=='config' else asleep
            with mock.patch.object(config_home,'is_home',return_value=(True,'home')),mock.patch.object(agent_roles,'profile_here',return_value=('own',True)), \
                    mock.patch.object(agent_roles,'find',side_effect=find),mock.patch.dict(os.environ,AGENT_HOME=str(self.tmp)), \
                    mock.patch('scheduled_tasks.native_parent',side_effect=lambda a,b=None:seat if a=='t-config' else asleep), \
                    mock.patch.object(worker_liveness,'dispatch',return_value={'delivered':True}) as send, \
                    mock.patch.object(sv,'run',return_value=(1,self.report())):
                return sv.queue_result(str(self.tmp)),[c.args[0] for c in send.call_args_list]
        result,told=audit(None)
        self.assertEqual((result['status'],told),('waiting',[]))
        self.assertIn('No live config Sub-orchestrator',result['waiting'])
        self.assertEqual(audit(True)[1],['t-config'])

    def test_idle_and_unchanged_results_cost_no_orchestrator_turn(self):
        _,send,find=self.invoke(actionable=False)
        send.assert_not_called();find.assert_not_called()
        self.invoke()
        _,send,_=self.invoke()
        send.assert_not_called()

    def test_pending_and_failed_deliveries_are_not_told_and_retry_next_pass(self):
        for delivery in ({'pending':True},{'delivered':False}):
            # Keep each result's state distinct while exercising the same durable reader.
            report=sv.queue_result_path(str(self.tmp))
            if report.exists(): report.unlink()
            result,send,_=self.invoke(delivered=delivery)
            self.assertNotEqual(result['status'],'told')
            _,send,_=self.invoke()
            send.assert_called_once()

    def test_elapsed_minutes_and_counts_do_not_send_the_same_finding_again(self):
        first=self.report()
        with mock.patch.object(self,'report',return_value=first):self.invoke()
        changed=json.loads(first);changed['findings']=['CAPACITY: box; queued job fits; waited 85 min, 4 pending']
        changed['actionable']=changed['findings']
        with mock.patch.object(self,'report',return_value=json.dumps(changed)):
            result,send,_=self.invoke()
        send.assert_not_called()

    def test_failed_read_keeps_delivery_identity_and_does_not_repeat_after_recovery(self):
        self.invoke()
        with mock.patch.object(self,'report',return_value='invalid json'):
            result,send,_=self.invoke()
        self.assertIn('last_told',result)
        result,send,_=self.invoke()
        send.assert_not_called()

    def test_no_live_project_orchestrator_is_a_named_persistent_wait(self):
        result,send,_=self.invoke(orchestrator=False)
        send.assert_not_called()
        self.assertIn('Orchestrator',result['waiting'])
        stored=json.loads(sv.queue_result_path(str(self.tmp)).read_text())
        self.assertEqual(stored['waiting'],result['waiting'])
        self.assertIn('Orchestrator',sv.summary())

    def test_shared_helper_canonicalizes_worktrees_and_starts_only_after_the_pass_lock(self):
        import config_home
        repo=self.tmp/'repo';repo.mkdir()
        subprocess.run(['git','init','-q',str(repo)],check=True)
        (repo/'a').write_text('a');(repo/'message').write_text('test: seed')
        subprocess.run(['git','-C',str(repo),'add','a'],check=True)
        subprocess.run(['git','-C',str(repo),'-c','user.name=t','-c','user.email=t@example.invalid',
                        '-c','commit.gpgsign=false','commit','-q','-F',str(repo/'message')],check=True)
        worktree=self.tmp/'worktree'
        subprocess.run(['git','-C',str(repo),'worktree','add','-q','--detach',str(worktree)],check=True)
        calls=[]
        with mock.patch.object(config_home,'is_home',return_value=(True,'home')):
            first=ASKS_PASS(10000,str(repo),False,start=lambda argv,**kw:calls.append((argv,kw)),kind='queue')
            second=ASKS_PASS(10001,str(worktree),False,start=lambda *a,**kw:None,kind='queue')
        self.assertEqual((first,second),('started','not due'))
        self.assertEqual(calls[0][0][-1],str(repo))
        self.assertNotIn('HC_TERMINAL_ID',calls[0][1]['env'])
        import contextlib
        held=[]
        @contextlib.contextmanager
        def lock():
            held.append(True)
            try: yield True
            finally: held.pop()
        def detached(*a,**kw):
            self.assertFalse(held,'deferred checks started while the machine-wide pass lock was held')
            return 'started'
        with mock.patch.object(sv,'pass_lock',side_effect=lock),mock.patch.object(sv,'asks_pass',side_effect=detached), \
                mock.patch.object(sv,'task_files',return_value=[]),mock.patch.object(sv,'ps_table',return_value={}), \
                mock.patch.object(sv,'live_sessions',return_value={}),mock.patch.object(sv,'lease_guard',return_value=(set(),set())), \
                mock.patch.object(sv,'stalled_workers',return_value=[]),mock.patch.object(sv,'landers',return_value=[]):
            sv.run_pass(cwd=str(repo))

    def test_six_hours_without_a_good_run_of_the_check_are_told_once(self):
        import config_home, auditor
        repo = self.tmp / "shop"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        state = self.tmp / "auditor"; state.mkdir()
        told = []
        def ran(at, ok):
            with open(state / "ask-runs.jsonl", "a") as f:
                f.write(json.dumps(dict(at=at, root=str(repo.resolve()), ok=ok, **({} if ok else dict(error="near its limit")))) + "\n")
        def offer(hours):
            with mock.patch.object(config_home, "is_home", return_value=(True, "test")):
                ASKS_PASS(hours * 3600.0, str(repo), False, start=lambda *a, **k: None, send=lambda root, text: told.append(text) or True)
            return len(told)
        with mock.patch.object(auditor, "STATE", state):
            ran(0, True); ran(3600, False)
            self.assertEqual(offer(5), 0, "under six hours is no alarm")
            self.assertEqual([offer(7), offer(9), offer(30)], [1, 1, 1], "one alarm for one outage")
            self.assertIn("near its limit", told[0])
            self.assertIn("His asks were last checked", auditor.down_line(repo))
            ran(31 * 3600, True)
            self.assertEqual((offer(32), auditor.down_line(repo, 32 * 3600), auditor.down_line(self.tmp)), (1, "", ""))
            ran(41 * 3600, False)
            self.assertEqual(offer(42), 1, "one failure long after a good run is not yet six hours of failing")
            self.assertEqual(offer(48), 2, "the next outage is told again")

    def test_each_folder_of_one_profile_is_told_of_its_own_outage(self):
        import config_home, auditor, boundaries
        repos = [self.tmp / "shop", self.tmp / "depot"]
        state = self.tmp / "auditor"; state.mkdir()
        with open(state / "ask-runs.jsonl", "w") as f:
            for repo in repos:
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                for at, ok in ((0, True), (3600, False)):
                    f.write(json.dumps(dict(at=at, root=str(repo.resolve()), ok=ok)) + "\n")
        told = []
        with mock.patch.object(auditor, "STATE", state), mock.patch.object(config_home, "is_home", return_value=(True, "test")), \
                mock.patch.object(boundaries, "folder_profile", return_value="home"), mock.patch.object(boundaries, "login_env", return_value=[]):
            for hours in (8, 9):
                for repo in repos:
                    ASKS_PASS(hours * 3600.0 + repos.index(repo), str(repo), False, start=lambda *a, **k: None,
                              send=lambda root, text: told.append(root.name) or True)
        self.assertEqual(told, ["shop", "depot"], "one alarm for each folder's outage, once")

    def test_no_key_in_the_environment_pays_for_the_check(self):
        import config_home, boundaries
        repo = self.tmp / "shop"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        envs = []
        with mock.patch.object(config_home, "is_home", return_value=(True, "test")), \
                mock.patch.dict(os.environ, {key: "made-up" for key in boundaries.KEY_ENV["claude"]}):
            ASKS_PASS(1e6, str(repo), False, start=lambda argv, **kw: envs.append(kw["env"]))
        self.assertTrue(envs)
        self.assertFalse([k for e in envs for k in boundaries.KEY_ENV["claude"] if k in e], "an API key would pay instead of the login")

    def test_a_check_that_stopped_running_shows_and_is_told(self):
        import config_home, auditor
        repo = self.tmp / "shop"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        state = self.tmp / "auditor"; state.mkdir()
        (state / "ask-runs.jsonl").write_text(json.dumps(dict(at=0, root=str(repo.resolve()), ok=True)) + "\n")
        told = []
        def offer(hours):
            with mock.patch.object(config_home, "is_home", return_value=(True, "test")):
                ASKS_PASS(hours * 3600.0, str(repo), False, start=lambda *a, **k: None, send=lambda root, text: told.append(text) or True)
            return len(told)
        with mock.patch.object(auditor, "STATE", state):
            self.assertEqual(auditor.down_line(repo, 20 * 3600), "", "a good run within its cadence is no news")
            self.assertIn("His asks were last checked", auditor.down_line(repo, 40 * 3600))
            self.assertEqual(offer(40), 0, "the first pass after a quiet night starts the check before anybody is told")
            self.assertEqual([offer(42), offer(47), offer(48)], [0, 1, 1], "six hours after it was offered and still no run: told once")
            self.assertIn("no good run", told[0])

    def test_at_its_stop_the_check_starts_on_another_plan_of_the_same_side(self):
        import boundaries, quota_resume, subscription_balance
        subs = [dict(provider="anthropic", account="a@work.test"), dict(provider="anthropic", account="b@home.test", profile="home"),
                dict(provider="anthropic", account="c@home.test", profile="spare")]
        folders = {None: "", "home": "/login/home", "spare": "/login/spare"}
        signed = {"": "a@work.test", "/login/home": "b@home.test", "/login/spare": "c@home.test"}
        full, read = {"/login/home"}, {"", "/login/home", "/login/spare"}
        for one in (mock.patch.object(subscription_balance, "load_subs", return_value=subs), mock.patch.object(subscription_balance, "sub_folder", lambda s: folders[s.get("profile")]),
                    mock.patch.object(subscription_balance, "signed_in_here", return_value=True), mock.patch.object(quota_resume, "login_address", lambda folder=None: signed[folder]),
                    mock.patch.object(quota_resume, "soft_stop", lambda runtime, folder=None: ("week", 99, 0) if folder in full else None),
                    mock.patch.object(quota_resume, "claude_windows", lambda folder=None: {"week": 1} if folder in read else {}),
                    mock.patch.object(boundaries, "folder_profile", return_value="home"),
                    mock.patch.object(boundaries, "profiles", return_value={"home": {"class": "personal", "emails": ["b@home.test", "c@home.test"]},
                                                                            "side": {"class": "personal", "emails": ["d@side.test"]},
                                                                            "shop": {"class": "work", "emails": []}})):
            one.start(); self.addCleanup(one.stop)
        self.assertEqual(sv.paying_login("/repo", "/login/home"), "/login/spare", "the work login stays untouched, the other personal plan is taken")
        read.discard("/login/spare")
        self.assertEqual(sv.paying_login("/repo", "/login/home"), "/login/home", "a plan whose use nobody has read is not spent")
        read.add("/login/spare")
        for address, why in (("z@work.test", "a login listed nowhere is unknown, never moved to"), ("d@side.test", "another personal profile's login is not this one's")):
            signed["/login/spare"] = address
            self.assertEqual(sv.paying_login("/repo", "/login/home"), "/login/home", why)
        signed["/login/spare"] = "c@home.test"
        full.clear()
        self.assertEqual(sv.paying_login("/repo", "/login/home"), "/login/home", "below its stop it pays itself")

    def test_no_check_starts_off_home(self):
        import config_home
        with mock.patch.object(config_home,'is_home',return_value=(False,'server')),mock.patch.object(sv,'run') as run:
            result=sv.queue_result(str(self.tmp))
        run.assert_not_called()
        self.assertEqual(result['status'],'not here')


class Classify(Base):
    def test_phases(self):
        t = time.time()
        it = self.item(45)
        self.assertEqual(sv.classify(it, {}, TREE, {}, t)["phase"], "finished")
        self.assertEqual(sv.classify(self.item(5), {self.item(5)["path"]: [201]}, TREE, {}, t)["phase"], "working")
        stale = sv.classify(it, {it["path"]: [201]}, TREE, {}, t)
        self.assertEqual(stale["phase"], "stale")
        self.assertEqual(stale["group"]["pgid"], 200)

    def test_a_live_beacon_makes_it_queued_until_its_until(self):
        t = time.time()
        it = self.item(120)
        b = {201: {"what": "config suite", "reason": "lock", "since": t - 600, "until": t + 600}}
        self.assertEqual(sv.classify(it, {it["path"]: [201]}, TREE, b, t)["phase"], "queued")
        b[201]["until"] = t - 1
        self.assertEqual(sv.classify(it, {it["path"]: [201]}, TREE, b, t)["phase"], "stale")
        b[201].update(until=0, since=t - 7 * 3600)
        self.assertEqual(sv.classify(it, {it["path"]: [201]}, TREE, b, t)["phase"], "stale")

    def test_live_beacons_need_a_running_pid_and_a_fresh_beat(self):
        d = self.tmp / "waits"
        d.mkdir()
        t = time.time()
        (d / "201.json").write_text(json.dumps({"pid": 201, "beat": t - 10, "every": 60}))
        (d / "202.json").write_text(json.dumps({"pid": 202, "beat": t - 10, "every": 60}))
        (d / "200.json").write_text(json.dumps({"pid": 200, "beat": t - 1000, "every": 60}))
        self.assertEqual(set(sv.live_beacons(TREE, t)), {201})


class Ownership(Base):
    def test_owned_group_is_a_claude_child_leading_its_own_group(self):
        g = sv.owned_group([201], TREE)
        self.assertEqual((g["pgid"], g["leader"], g["parent"], g["orphan"]), (200, 200, 100, False))

    def test_never_claudes_own_group(self):
        tree = procs((1, 0, 1, 0, "launchd"), (100, 1, 100, 0, "claude"), (200, 100, 100, 0, "zsh"))
        self.assertEqual(sv.owned_group([200], tree), {})

    def test_a_shell_simon_types_in_has_no_claude_parent_and_is_never_owned(self):
        tree = procs((1, 0, 1, 0, "launchd"), (50, 1, 50, 0, "herdr"), (60, 50, 60, 60, "zsh"), (61, 60, 61, 60, "vim"))
        self.assertEqual(sv.owned_group([61], tree), {})

    def test_orphan_after_claude_ended(self):
        tree = procs((1, 0, 1, 0, "launchd"), (200, 1, 200, 0, "zsh"), (201, 200, 200, 0, "Python"))
        g = sv.owned_group([201], tree)
        self.assertTrue(g["orphan"])
        self.assertEqual(g["pgid"], 200)


class Decide(Base):
    def stale(self, sid=SID, tree=TREE):
        it = self.item(sid=sid)
        return sv.classify(it, {it["path"]: [201]}, tree, {}, time.time())

    def test_own_session_stops_other_live_session_is_due(self):
        live = {SID: 100}
        self.assertEqual(sv.decide(self.stale(), SID, live, TREE, set(), []), "stop")
        self.assertTrue(sv.decide(self.stale(), OTHER, live, TREE, set(), []).startswith("due"))
        self.assertTrue(sv.decide(self.stale(), "", live, TREE, set(), []).startswith("due"))

    def test_an_orphan_is_reported_never_proposed(self):
        tree = procs((1, 0, 1, 0, "launchd"), (200, 1, 200, 0, "zsh"), (201, 200, 200, 0, "Python"))
        it = self.stale(tree=tree)
        self.assertTrue(sv.decide(it, "", {}, tree, set(), []).startswith("orphan"))
        self.assertTrue(sv.decide(it, SID, {}, tree, set(), []).startswith("orphan"))
        self.assertTrue(sv.decide(it, "", {SID: 5}, tree, set(), []).startswith("kept"))

    def test_interactive_foreground_is_kept(self):
        tree = procs((1, 0, 1, 0, "launchd"), (100, 1, 100, 0, "claude"), (200, 100, 200, 200, "zsh"),
                     (201, 200, 200, 200, "Python"))
        self.assertIn("interactive", sv.decide(self.stale(tree=tree), SID, {SID: 100}, tree, set(), []))

    def test_a_heavy_lease_holder_is_kept(self):
        self.assertIn("lease", sv.decide(self.stale(), SID, {SID: 100}, TREE, {201}, []))

    def test_a_leased_stack_workspace_is_kept(self):
        ws = str(self.tmp)
        self.assertIn("stack", sv.decide(self.stale(), SID, {SID: 100}, TREE, set(), [os.path.realpath(ws)],
                                         cwd=lambda pid: ws + "/sub"))
        self.assertEqual(sv.decide(self.stale(), SID, {SID: 100}, TREE, set(), [os.path.realpath(ws)],
                                   cwd=lambda pid: "/elsewhere"), "stop")

    def test_lease_guard_reads_lease_pids_and_stack_workspaces(self):
        cap = self.tmp / "cap"
        cap.mkdir()
        (cap / "lease.json").write_text(json.dumps({"pid": 7, "child": {"pid": 8, "pgid": 8, "pid_start": "x"}}))
        (cap / "lease-3.json").write_text("")
        (cap / "stacks.json").write_text(json.dumps({str(self.tmp): {"owner": "a", "created": 1}}))
        pids, ws = sv.lease_guard()
        self.assertEqual(pids, {7, 8})
        self.assertEqual(ws, [os.path.realpath(str(self.tmp))])


class Stop(Base):
    G = {"pgid": 200, "leader": 200, "name": "zsh", "parent": 100, "orphan": False, "tpgid": 0}

    def test_sigterm_then_gone(self):
        calls, seen = [], [TREE, TREE, {}]
        out = sv.stop_group(self.G, 5, observe=lambda: seen.pop(0) if len(seen) > 1 else seen[0],
                            kill=lambda g, s: calls.append((g, s)), sleep=lambda s: None)
        self.assertEqual(out, "stopped")
        self.assertEqual(calls, [(200, signal.SIGTERM)])

    def test_sigkill_after_the_grace_period(self):
        calls = []
        out = sv.stop_group(self.G, 1, observe=lambda: TREE, kill=lambda g, s: calls.append((g, s)),
                            sleep=lambda s: None)
        self.assertEqual(out, "killed")
        self.assertEqual(calls, [(200, signal.SIGTERM), (200, signal.SIGKILL)])

    def test_a_reused_pid_is_never_signalled(self):
        calls = []
        moved = procs((100, 1, 100, 0, "claude"), (200, 100, 200, 0, "node"))
        out = sv.stop_group(self.G, 1, observe=lambda: moved, kill=lambda g, s: calls.append((g, s)),
                            sleep=lambda s: None)
        self.assertEqual((out, calls), ("changed", []))


@unittest.skipUnless(shutil.which("lsof") and Path("/bin/sh").exists(), "needs lsof and /bin/sh")
class RealProcesses(Base):
    """End to end on real processes: a fake `claude` (a symlink to /bin/sh) starts two background tasks in groups of
    their own, each holding its session's output file open."""

    def start(self, sid, task):
        tasks = self.tmp / "tasks" / "-proj" / sid / "tasks"
        tasks.mkdir(parents=True, exist_ok=True)
        out = tasks / f"{task}.output"
        out.write_text("")
        old = time.time() - 3600
        os.utime(out, (old, old))
        bindir = self.tmp / "bin"
        bindir.mkdir(exist_ok=True)
        claude = bindir / "claude"
        if not claude.exists():
            claude.symlink_to("/bin/sh")  # ps names it claude; a copied /bin/sh is killed by macOS code signing
        child = (f"import os,time; os.setpgid(0,0); f=open({str(out)!r},'a'); "
                 f"open({str(self.tmp / (task + '.ready'))!r},'w').close(); time.sleep(120)")
        p = subprocess.Popen([str(claude), "-c", f"{sys.executable} -c \"{child}\" & wait"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if (self.tmp / f"{task}.ready").exists():
                break
            time.sleep(0.05)
        return p

    def group_alive(self, task):
        rows = sv.ps_table()
        return any(p["name"] == "claude" and p["pid"] == self.procs[task].pid for p in rows.values()) and any(
            r["ppid"] == self.procs[task].pid for r in rows.values())

    def cleanup(self):
        for p in self.procs.values():
            for pid in [r["pid"] for r in sv.ps_table().values() if r["ppid"] == p.pid]:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
            p.kill()
            p.wait()

    def test_a_pass_signals_nothing_and_proposes_only_its_own_task_then_apply_stops_it(self):
        self.procs = {"bmine": self.start(SID, "bmine"), "btheirs": self.start(OTHER, "btheirs")}
        try:
            with mock.patch.object(sv, "live_sessions", return_value={SID: 1, OTHER: 2}), \
                    mock.patch.object(sv, "reaper_turn", return_value="x"), \
                    mock.patch.object(sv.os, "killpg", side_effect=AssertionError("a pass never signals")):
                r = sv.run_pass(session=SID, event="turn")
            acts = {a["target"]: a["action"] for a in r["actions"]}
            self.assertEqual((acts.get("bmine"), acts.get("btheirs")), ("proposed", "due"), r)
            self.assertTrue(self.group_alive("bmine"), "a pass only proposes")
            lines = sv.proposal_lines(SID)
            self.assertEqual(len(lines), 2)
            self.assertIn("supervisor.py apply", lines[1])
            self.assertEqual(sv.proposal_lines(OTHER), [])
            pid_ = next(iter(sv.read_proposals()))
            with mock.patch.object(sv, "GRACE_S", 2.0):
                code, line = sv.apply(pid_)
            self.assertEqual(code, 0, line)
            time.sleep(0.3)
            self.assertFalse(self.group_alive("bmine"))
            self.assertTrue(self.group_alive("btheirs"), "another live session's task must keep running")
            self.assertEqual(sv.read_proposals(), {})
            self.assertEqual(sv.apply(pid_)[0], 1, "a proposal applies once")
            self.assertEqual(json.loads((self.tmp / "state" / "kpi.json").read_text())["stale_over_1h"], 2)
        finally:
            self.cleanup()

    def test_apply_refuses_when_the_task_wrote_output_since(self):
        self.procs = {"bmine": self.start(SID, "bmine")}
        try:
            with mock.patch.object(sv, "live_sessions", return_value={SID: 1}), \
                    mock.patch.object(sv, "reaper_turn", return_value="x"):
                sv.run_pass(session=SID, event="turn")
            out = next(iter(sv.read_proposals().values()))["proof"]["path"]
            os.utime(out, None)
            code, line = sv.apply(next(iter(sv.read_proposals())))
            self.assertEqual(code, 1)
            self.assertIn("changed", line)
            self.assertTrue(self.group_alive("bmine"))
        finally:
            self.cleanup()

    def test_off_switch_proposes_nothing_and_apply_refuses(self):
        self.procs = {"bmine": self.start(SID, "bmine")}
        try:
            with mock.patch.dict(os.environ, {"AGENT_SUPERVISOR": "off"}), \
                    mock.patch.object(sv, "live_sessions", return_value={SID: 1}):
                r = sv.run_pass(session=SID, event="turn")
                self.assertEqual(sv.apply("anything")[0], 1)
            self.assertEqual([a["action"] for a in r["actions"]], ["would propose"])
            self.assertEqual(sv.read_proposals(), {})
            self.assertTrue(self.group_alive("bmine"))
        finally:
            self.cleanup()


class Workers(Base):
    def setUp(self):
        super().setUp()
        import machine_allocator as alloc
        self.alloc = alloc
        self.parked = self.tmp / "parked.json"
        self.p1 = mock.patch.object(alloc, "registry_path", return_value=self.tmp / "machines.json")   # the list and its lock stand beside it
        self.p1.start()
        alloc._write_rows(self.parked, [
            {"label": "pr-1234 fix", "state": "running", "worker": "t7", "brief": "fix it"},
            {"label": "simon session", "state": "running", "worker": "remote/t2", "brief": "#55"},
            {"label": "no pr", "state": "running", "worker": "t8", "brief": "research"}])
        (self.tmp / "sessions").mkdir()
        for pid, sid in ((70, SID), (80, OTHER)):
            (self.tmp / "sessions" / f"{pid}.json").write_text(json.dumps({"sessionId": sid}))
            f = self.tmp / "projects" / "p" / f"{sid}.jsonl"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("{}\n")
            os.utime(f, (time.time() - 3600, time.time() - 3600))

    def tearDown(self):
        self.p1.stop()
        super().tearDown()

    def hc_get(self, *args):
        if args[0] == "kill":
            self.killed.append(args[1])
            return 0, None
        return 0, {"status": "working", "pid": {"t7": 70, "t8": 80}.get(args[1]), "name": args[1], "cwd": "",
                   "parent": self.parent}

    killed = []
    parent = "t1"

    def stalled(self, is_open=lambda n, c: n == 1234, beacons=None, terminal="t1"):
        return sv.stalled_workers(time.time(), False, beacons or {}, {}, SID, terminal, hc_get=self.hc_get,
                                  is_open=is_open)

    def test_a_pass_proposes_the_requeue_and_apply_does_it_then_the_dead_set(self):
        self.killed = []
        with mock.patch.object(sv, "hc", side_effect=self.hc_get):
            for n in range(sv.RESTART_MAX):
                out = self.stalled()
                self.assertEqual([(o["target"], o["action"]) for o in out], [("pr-1234 fix", "proposed")])
                self.assertEqual(self.killed, ["t7"] * n, "a pass never ends a terminal")
                row = dict(out[0], id="w%d" % n, created=time.time())
                sv.write_proposals({row["id"]: row})
                code, line = sv.apply(row["id"])
                self.assertEqual(code, 0, line)
                rows = self.alloc.read_parked()
                r = next(r for r in rows if r["label"] == "pr-1234 fix")
                self.assertEqual((r["state"], r["worker"]), ("queued", None))
                self.assertIn("Continue PR #1234", r["brief"])
                r.update(state="running", worker="t7")
                self.alloc._write_rows(self.parked, rows)
            self.assertEqual(self.killed, ["t7"] * sv.RESTART_MAX)
            out = self.stalled()
        self.assertEqual([o["action"] for o in out], ["dead"])
        self.assertTrue((sv.state_dir() / "dead.jsonl").exists())

    def test_a_row_is_changed_on_the_list_as_it_stands_and_never_beside_a_round_of_the_queue(self):
        """31 Dec 2026: both writers here wrote a list read before, without the lock the queue holds for up to 40 s."""
        import work_queue
        self.killed = []
        with mock.patch.object(sv, "hc", side_effect=self.hc_get):
            prop = dict(self.stalled()[0])
            with mock.patch.object(work_queue, "LOCK_WAIT_S", 0), work_queue.queue_lock():
                self.assertEqual(sv.requeue_worker(prop, time.time()), "the queue is busy")
            self.assertEqual(self.killed, [], "nothing is ended for a row that can't be written")

            def kill(address):
                self.assertRaises(BlockingIOError, work_queue.queue_lock(wait=False).__enter__)
                return 0
            self.assertEqual(sv.requeue_worker(prop, time.time(), kill), "requeued")
            self.assertEqual(sv.requeue_worker(prop, time.time(), kill), "changed", "the row has no such worker any more")

    def test_another_sessions_worker_is_never_proposed(self):
        self.assertEqual(self.stalled(terminal="t99"), [])
        self.assertEqual(sv.stalled_workers(time.time(), False, {}, {}, "", "", hc_get=self.hc_get), [])

    def test_remote_workers_and_workers_without_an_open_pr_are_left_alone(self):
        self.assertEqual(self.stalled(is_open=lambda n, c: False), [])

    def test_a_worker_with_a_live_beacon_waits_on_purpose(self):
        out = self.stalled(is_open=lambda n, c: True, beacons={70: {}})
        self.assertNotIn("pr-1234 fix", [o["target"] for o in out])


class HookAndReadouts(Base):
    def test_hook_debounces_and_prints_this_sessions_lines(self):
        sv.append(sv.inbox(SID), {"ts": 1, "line": "Supervisor stopped x"})
        sv.append(sv.inbox(OTHER), {"ts": 1, "line": "not mine"})
        with mock.patch.object(sv.subprocess, "Popen") as popen:
            out = sv.hook({"session_id": SID, "hook_event_name": "UserPromptSubmit", "cwd": "/"})
            again = sv.hook({"session_id": SID, "hook_event_name": "Stop", "cwd": "/"})
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["additionalContext"], "Supervisor stopped x")
        sv.write_proposals({"abc": {"id": "abc", "sid": SID, "kind": "task", "target": "b1", "reason": "quiet",
                                    "created": time.time()}})
        with mock.patch.object(sv.subprocess, "Popen"):
            shown = sv.hook({"session_id": SID, "hook_event_name": "UserPromptSubmit", "cwd": "/"})
        self.assertIn("supervisor.py apply abc", shown)
        self.assertEqual(again, "")
        self.assertEqual(sum(bool(call.args and isinstance(call.args[0], list) and str(Path(sv.__file__).resolve()) in call.args[0]) for call in popen.call_args_list), 1)
        self.assertEqual(sv.take_inbox(OTHER), ["not mine"])

    def test_a_delegated_worker_does_not_take_the_fleet_lines(self):
        sv.append(sv.inbox(sv.FLEET), {"ts": 1, "line": "fleet"})
        with mock.patch.object(sv.subprocess, "Popen"), mock.patch.dict(os.environ, {"AGENT_DELEGATED_WORKER": "1"}):
            self.assertEqual(sv.hook({"session_id": SID, "hook_event_name": "UserPromptSubmit"}), "")
        with mock.patch.object(sv.subprocess, "Popen"):
            self.assertEqual(json.loads(sv.hook({"session_id": SID, "hook_event_name": "UserPromptSubmit"}))["hookSpecificOutput"]["additionalContext"], "fleet")

    def test_session_line_and_summary(self):
        t = time.time()
        self.assertEqual(sv.session_line(t), "")
        st = sv.state_dir()
        st.mkdir(parents=True)
        (st / "kpi.json").write_text(json.dumps({"ts": t, "stale_over_1h": 0}))
        self.assertEqual(sv.session_line(t), "")
        (st / "kpi.json").write_text(json.dumps({"ts": t, "stale_over_1h": 2}))
        self.assertIn("2 stale item(s) older than 1 h", sv.session_line(t))
        (st / "kpi.json").write_text(json.dumps({"ts": t - 4 * 3600, "stale_over_1h": 0}))
        self.assertIn("no supervisor pass for 4 h", sv.session_line(t))
        sv.append(st / "actions.jsonl", {"ts": t, "kind": "task", "action": "stopped", "target": "b1", "event": "apply"})
        sv.append(st / "actions.jsonl", {"ts": t, "kind": "task", "action": "proposed", "target": "b1"})
        sv.append(st / "actions.jsonl", {"ts": t, "kind": "worker", "action": "requeued", "target": "x"})
        stamp = lambda s: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(s))  # noqa: E731  as session-reaper.py log_line writes it
        (self.tmp / "reaper.jsonl").write_text("".join(json.dumps({"at": stamp(s), "workers": {"ended": ["t1"]},
                                                                   "spaces": {"closed": ["s1", "s2"]}}) + "\n" for s in (t - 3 * 86400, t - 60)))
        line = sv.summary(t)
        self.assertIn("1 stop(s) proposed, 1 applied by their owner", line)
        self.assertIn("1 worker(s) re-queued", line)
        self.assertIn("1 finished worker(s) ended, 2 space(s) closed", line)


class Landers(Base):
    """(f): stuck and duplicate config landers, by policy (Simon, 2026-12-10)."""

    def setUp(self):
        super().setUp()
        self.g = self.tmp / "git"
        (self.g / "agent-config-land-queue").mkdir(parents=True)
        for name in ("agent-config-suite.lock", "agent-config-land.lock"):
            (self.g / name).write_text("")
        os.environ["AGENT_SUPERVISOR_CONFIG_GIT"] = str(self.g)
        # session claude 100: task shells 200 (lander 201 holds the suite lock) and 300 (lander 301 waits);
        # marshal 500 (ppid 1) runs its own lander 501
        self.tree = procs((1, 0, 1, 0, "launchd"), (100, 1, 100, 0, "claude"), (200, 100, 200, 0, "zsh"),
                          (201, 200, 200, 0, "Python"), (300, 100, 300, 0, "zsh"), (301, 300, 300, 0, "Python"),
                          (500, 1, 500, 0, "Python"), (501, 500, 500, 0, "Python"))
        (self.g / "agent-config-suite.lock").write_text(json.dumps({"pid": 201, "branch": "suite"}))
        self.branches = {201: "config-update/a", 301: "config-update/b", 501: "config-update/c"}

    def run_landers(self, t, session=SID, cpu=0.0, open_pids=(201, 301), dry=False):
        suite = str(self.g / "agent-config-suite.lock")
        return sv.landers(t, session, {SID: 100}, self.tree, dry,
                          holders_fn=lambda paths: {suite: list(open_pids)}, cwd=lambda pid: str(pid),
                          cpu=lambda tree: cpu, branch=lambda c: self.branches.get(int(c), ""))

    def queue(self, branch):
        (self.g / "agent-config-land-queue" / (branch.replace("/", "__") + ".json")).write_text(
            json.dumps({"branch": branch}))

    def test_a_duplicate_of_a_queued_branch_is_proposed_at_once(self):
        self.queue("config-update/b")
        out = self.run_landers(time.time())
        self.assertEqual([(o["target"], o["action"], o["pgid"]) for o in out], [("config-update/b", "proposed", 300)])
        self.assertIn("duplicate", out[0]["reason"])

    def test_a_stuck_suite_holder_is_proposed_only_after_15_min_without_cpu(self):
        t = time.time()
        self.assertEqual(self.run_landers(t - 16 * 60, cpu=5.0), [])
        out = self.run_landers(t, cpu=5.5)
        self.assertEqual([(o["target"], o["action"], o["pgid"]) for o in out], [("config-update/a", "proposed", 200)])

    def test_a_holder_on_one_machine_is_not_stuck_because_a_suite_waits_on_another(self):
        t, own = time.time(), str(self.g / "agent-config-suite.lock.box")
        Path(own).write_text(json.dumps({"pid": 201, "branch": "suite"}))
        def out(at, theirs):
            return sv.landers(at, SID, {SID: 100}, self.tree, False, cwd=str, cpu=lambda tree: 5.0, branch=lambda c: self.branches.get(int(c), ""),
                              holders_fn=lambda paths: {own: theirs, str(self.g / "agent-config-suite.lock"): [301]})
        out(t - 16 * 60, [201])
        self.assertEqual((out(t, [201]), [o["target"] for o in out(t, [201, 301])]), ([], ["config-update/a"]))

    def test_a_suite_at_work_on_another_machine_is_not_stuck(self):
        stamp = lambda s: time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(s))  # noqa: E731
        t = time.time()
        for age, proposed in ((5, 0), (20, 1), (None, 1)):
            (sv.state_dir() / "landers.json").unlink(missing_ok=True)
            row = {"pid": 201, "branch": "suite", "progress": stamp(t)}
            (self.g / "agent-config-suite.lock").write_text(json.dumps(dict(row, **({"remote": stamp(t - age * 60)} if age else {}))))
            self.run_landers(t - 16 * 60, cpu=5.0)
            self.assertEqual(len(self.run_landers(t, cpu=5.5)), proposed, age)

    def test_a_holder_making_progress_is_kept(self):
        t = time.time()
        self.run_landers(t - 16 * 60, cpu=5.0)
        self.assertEqual(self.run_landers(t, cpu=60.0), [])

    def test_a_quiet_holder_nobody_waits_for_is_kept(self):
        t = time.time()
        self.run_landers(t - 16 * 60, cpu=5.0, open_pids=(201,))
        self.assertEqual(self.run_landers(t, cpu=5.0, open_pids=(201,)), [])

    def test_the_marshal_and_its_own_lander_are_never_named(self):
        (self.g / "agent-config-marshal.lock").write_text("500")
        self.queue("config-update/c")
        self.assertEqual(self.run_landers(time.time(), open_pids=(501,)), [])

    def test_another_live_sessions_lander_is_due_not_proposed(self):
        self.queue("config-update/b")
        out = self.run_landers(time.time(), session=OTHER)
        self.assertEqual([o["action"] for o in out], ["due"])

    def test_a_detached_lander_of_an_ended_session_is_reported_only(self):
        self.tree = procs((1, 0, 1, 0, "launchd"), (700, 1, 700, 0, "Python"))
        self.branches[700] = "config-update/b"
        self.queue("config-update/b")
        out = self.run_landers(time.time(), session="", open_pids=(700,))
        self.assertEqual([o["action"] for o in out], ["orphan"])

    def test_cputime_parsing(self):
        self.assertEqual(sv.parse_cputime("1-02:03:04"), 86400 + 7384)
        self.assertEqual(sv.parse_cputime("0:02.50"), 2.5)


class LandCheckBeacon(Base):
    def test_a_blocked_lock_wait_publishes_a_beacon_and_clears_it(self):
        spec = importlib.util.spec_from_file_location("land", HERE / "config-land-check.py")
        land = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(land)
        lock = self.tmp / "suite.lock"
        import fcntl
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        seen = []

        def peek():
            time.sleep(0.6)
            seen.extend(p.name for p in (self.tmp / "waits").glob("*.json"))
        th = threading.Thread(target=peek)
        th.start()
        with redirect_stdout(io.StringIO()), mock.patch.object(land, "note", lambda *a, **k: None):
            with self.assertRaises(land.LockTimeout):
                with land.landing_lock(str(lock), 1.2, {"branch": "x"}, what="suite lock"):
                    pass
        th.join()
        os.close(fd)
        self.assertEqual(seen, [f"{os.getpid()}.json"])
        self.assertEqual(list((self.tmp / "waits").glob("*.json")), [])


if __name__ == "__main__":
    unittest.main()
