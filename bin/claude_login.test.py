#!/usr/bin/env python3
"""Offline end-to-end fixture for visible login, native verification, and exact account-copy actions."""
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import claude_login as login

A='old@example.test'
B='new@example.test'
IDENT={'workOrgMatch':'example.test:team/', 'workClaudeLogins':[A,B],'personalEmail':'someone@home.test'}
MENU=['Exit','Change login','Copy to '+B+' and continue',"Continue and don't ask again"]


def menu(pos):
    return '\n'.join(['This session belongs to another account: started as '+A+', logged in as '+B]+[
        ('❯ ' if i==pos else '  ')+str(i+1)+'. '+item for i,item in enumerate(MENU)])


class Flow(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir=Path(temp.name)
        self.accounts={'':A,'box':A}
        self.native=[]
        self.calls=[]
        self.rows=[]
        self.screens={}
        self.waiting=True
        self.login_status='idle'
        self.login_turn=0
        self.trusted=True
        self.quiet={}
        for obj,name,opts in [
                (login.quota_resume,'state',{'return_value':self.dir}),
                (login.machine_allocator,'herdr_machines',{'return_value':[{'name':'box','state':'connected'}]}),
                (login.subscription_balance,'load_subs',{'return_value':[{'provider':'anthropic','account':x} for x in (A,B)]}),
                (login.quota_resume,'known_logins',{'return_value':[]}),
                (login.boundaries,'identity',{'return_value':IDENT}),
                (login,'call',{'side_effect':self.call}),
                (login.machine_allocator,'left_alone',{'side_effect':lambda:self.quiet}),
                (login.time,'sleep',{'return_value':None})]:
            mock=patch.object(obj,name,**opts)
            mock.start()
            self.addCleanup(mock.stop)

    def invoke(self,*args):
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            rc=login.main(list(args))
        return rc,out.getvalue()

    def call(self,cmd,json_result=True):
        self.calls.append(cmd)
        if cmd[:2]==['hc','exec']:
            m=cmd[3] if '--on' in cmd else ''
            if login.WORKER_VERIFY in cmd:
                return self.accounts[m] == cmd[-1] and cmd[-6:-1] == ['/project','work','','/bin/claude-launch.py',A]
            self.assertEqual(cmd[-6:-3],['python3','-c',login.PROBE])
            return {'folder':'/local/.agents' if self.trusted else None,'account':self.accounts[m]}
        if cmd[:2]==['herdr-app','ls']:
            return dict(spaces=copy.deepcopy(self.native))
        if cmd[:3]==['herdr-app','do','space.new']:
            opts=dict(zip(cmd[3::2],cmd[4::2]))
            self.assertEqual(json.loads(opts['--argv']),['claude','/login'])
            self.assertEqual(opts['--folder'],'/local/.agents')
            sid='space-'+opts['--machine']
            self.native.append(dict(id=sid,name=opts['--name'],machine=opts['--machine'],folder=opts['--folder'],
                                    tabs=[dict(id=sid+'t',name='claude-login',terminals=[dict(terminal='t1',pane='p1')])]))
            return json.dumps({'space':sid,'tab':sid+'t','terminal':'t1'})
        if cmd[:2]==['herdr-app','do']:
            d=json.loads(cmd[3])
            if cmd[2]=='space.close':
                self.native[:]=[s for s in self.native if s['id']!=d['id']]
            elif cmd[2]=='tab.new':
                self.assertNotIn('machine',d)
                row=next(s for s in self.native if s['id']==d['space'])
                row['tabs'].append(dict(id='retry',name=d['name'],terminals=[dict(terminal='t2',pane='p2')]))
                self.waiting=True
                return json.dumps({'space':d['space'],'tab':'retry','terminal':'t2'})
            return ''
        if cmd[:2]==['hc','read']:
            text = self.screens.get(cmd[2], 'Select login method' if self.waiting else 'Welcome back')
            return dict(complete=True, how='screen', text=text) if '--json' in cmd else text
        if cmd[:2]==['hc','ls']:
            return dict(terminals=self.rows)
        if cmd[:2]==['hc','get']:
            addr=cmd[2]
            r=next((r for r in self.rows if r['address']==addr),None)
            # hc get supplies process identity but never the provider field from hc ls.
            base=dict(address=addr,created_ms=50,pid=400,identity='native-'+addr,state='live',
                      argv=['claude','/login'],turn=self.login_turn,status=dict(state=self.login_status))
            if r:
                text = self.screens.get(addr, '')
                status = ('permission' if text.startswith('Allow') else 'auth' if text.startswith('This session') else None)
                base.update(name=r['name'],parent=r['parent'],argv=['env','AGENT_DELEGATED_WORKER=1','/bin/claude-launch.py','task'],
                            reported=True,labels={'profile':'work'},status_ms=50,screen='exact',cwd='/project',
                            foreground=dict(name='claude',argv=['claude'],pid=440,cwd='/project'),
                            status=dict(state='blocked' if status else 'working',kind=status))
                base.update(r.get('detail', {}))
            return base
        if cmd[:2]==['hc','keys']:
            addr,key=cmd[2:]
            old=login.mismatch(self.screens[addr],B,IDENT)
            self.assertIsNotNone(old)
            if key=='down':
                self.screens[addr]=menu(old[2]+1)
            else:
                self.assertEqual((key,old[2]),('enter',2))
                self.screens[addr]='Session copied to '+B
            return ''
        raise AssertionError(cmd[:3])

    def test_open_verify_retry_close(self):
        self.assertEqual(self.invoke('open')[0],2)
        self.assertEqual(self.invoke('open','--account','not@allowed.test')[0],2)
        self.assertFalse(self.calls)
        rc,out=self.invoke('open','--account',B)
        self.assertEqual(rc,0)
        self.assertIn(B,out.splitlines()[0])
        opened=[c for c in self.calls if c[:3]==['herdr-app','do','space.new']]
        self.assertEqual([c[-1] for c in opened],['false','false'])  # his view stays put without --show
        self.assertEqual(self.invoke('open')[0],0)
        self.assertEqual(len(self.native),2)
        self.accounts['']=B
        self.waiting=False
        rc,out=self.invoke('verify')
        self.assertEqual(rc,1)
        self.assertIn('box | '+A+' | MISMATCH',out)
        self.assertEqual([s['machine'] for s in self.native],['box'])
        self.assertEqual(len(self.native[0]['tabs']),2)
        self.assertEqual(self.invoke('verify')[0],1)
        self.assertEqual(len(self.native[0]['tabs']),2)
        self.accounts['box']=B
        self.assertEqual(self.invoke('verify')[0],0)
        self.assertFalse(self.native)

    def test_only_show_moves_the_view(self):
        self.assertEqual(self.invoke('open','--account',B,'--show')[0],0)
        opened=[c for c in self.calls if c[:3]==['herdr-app','do','space.new']]
        self.assertEqual([c[-1] for c in opened],['true','false'])
        self.calls.clear()
        self.assertEqual(self.invoke('open')[0],0)
        self.accounts['']=B
        self.waiting=False
        self.invoke('verify')
        self.assertFalse([c for c in self.calls if 'space.select' in c or '"focus": true' in ' '.join(map(str,c))])

    def test_trust_and_ownership(self):
        self.trusted=False
        self.assertEqual(self.invoke('open','--account',B)[0],1)
        self.assertFalse(self.native)
        self.trusted=True
        self.invoke('open')
        self.native[0]['tabs'].append(dict(id='foreign',name='worker',terminals=[]))
        self.accounts=dict.fromkeys(self.accounts,B)
        self.assertEqual(self.invoke('verify')[0],1)
        self.assertEqual(self.native[0]['tabs'][-1]['id'],'foreign')

    def test_active_or_repurposed_login_retained(self):
        self.invoke('open','--account',B)
        self.accounts=dict.fromkeys(self.accounts,B)
        self.login_status='working'
        self.assertEqual(self.invoke('verify')[0],1)
        self.assertEqual(len(self.native),2)
        self.login_status='idle'
        self.login_turn=3
        self.assertEqual(self.invoke('verify')[0],1)
        self.assertEqual(len(self.native),2)

    def test_unconfirmed_creation_recovers_by_id(self):
        normal=login.spaces
        def delayed():
            result=normal()
            for s in result:
                s['tabs']=[]
            return result
        with patch.object(login,'spaces',side_effect=delayed):
            self.assertEqual(self.invoke('open','--account',B)[0],1)
        receipt=json.loads((self.dir/'claude-login.json').read_text())
        self.assertEqual(receipt['owned']['box']['id'],'space-box')
        self.assertEqual(self.invoke('open')[0],0)
        self.assertEqual(len(self.native),2)

    def test_lock_contention(self):
        import fcntl
        with (self.dir/'claude-login.lock').open('a') as f:
            fcntl.flock(f,fcntl.LOCK_EX)
            self.assertEqual(self.invoke('open','--account',B)[0],75)
        self.assertFalse(self.calls)

    def test_exact_sweep_and_denials(self):
        self.rows=[dict(address='box/t'+str(i),name='worker'+str(i),parent='t0',agent='claude-code',state='live')
                   for i in range(1,5)]
        self.screens=dict(zip([r['address'] for r in self.rows],[menu(0),'Allow this permission?',menu(0).replace(A,'nobody@home.test'),
                                                               menu(0)+'\nAllow this permission?']))
        self.accounts['box']=B
        moved,pending=login.sweep(B,{'box'},IDENT)
        self.assertEqual((moved,pending),(['box/t1'],['box/t3','box/t4']))
        self.assertEqual([c[2:] for c in self.calls if c[:2]==['hc','keys']],
                         [['box/t1','down'],['box/t1','down'],['box/t1','enter']])
        self.assertIsNone(login.mismatch(menu(0),B,dict(IDENT,personalEmail=A)))
        self.rows=self.rows[:1]
        self.screens['box/t1']=menu(2)
        with patch.object(login,'exact_screen',side_effect=[menu(2),'Permission required']):
            self.calls=[]
            self.assertEqual(login.sweep(B,{'box'},IDENT),([],['box/t1']))
            self.assertFalse(any(c[:2]==['hc','keys'] for c in self.calls))

    def test_worker_mismatched_profile_current_account_or_native_prompt_prevents_input(self):
        addr='box/t8'
        self.screens[addr]=menu(2)
        for extra,account in [({'labels':{'profile':'personal'}},B),
                              ({'status':{'state':'working'}},B),
                              ({'status':{'state':'blocked','kind':'permission'}},B),
                              ({'screen':'inexact'},B),
                              ({'argv':['env','AGENT_DELEGATED_WORKER=1','CLAUDE_CONFIG_DIR=/other','/bin/claude-launch.py','task']},B),
                              ({},A)]:
            with self.subTest(extra=extra,account=account):
                self.accounts['box']=account
                self.calls=[]
                self.rows=[dict(address=addr,name='worker',parent='t0',agent='claude-code',state='live', detail=extra)]
                self.assertEqual(login.sweep(B,{'box'},IDENT),([], [addr]))
                self.assertFalse(any(c[:2]==['hc','keys'] for c in self.calls))
        self.rows[0]['detail']={}
        self.screens[addr]='This session is from another Claude account'
        self.assertEqual(login.sweep(B,{'box'},IDENT),([], [addr]))

    def test_python_foreground_must_be_the_exact_recorded_worker_launcher(self):
        self.accounts['box']=B
        addr='box/t9'
        for executable, brief, expected in (('/bin/claude-launch.py','task',True),
                                            ('/other/claude-launch.py','task',False),
                                            ('/bin/other.py','task',False),
                                            ('/bin/claude-launch.py','changed',False)):
            with self.subTest(executable=executable,brief=brief):
                self.screens[addr]=menu(2)
                self.calls=[]
                fg=dict(name='Python',pid=440,cwd='/project',argv=['/usr/bin/python3',executable,brief])
                self.rows=[dict(address=addr,name='worker',parent='t0',agent='claude-code',state='live',
                                detail={'foreground':fg})]
                self.assertEqual(login.sweep(B,{'box'},IDENT),([addr],[]) if expected else ([],[addr]))
                self.assertEqual(any(c[:2]==['hc','keys'] for c in self.calls),expected)

    def test_capture_change_before_input_and_unrelated_working_after_enter(self):
        addr='box/t8'
        self.accounts['box']=B
        self.rows=[dict(address=addr,name='worker',parent='t0',agent='claude-code',state='live')]
        self.screens[addr]=menu(2)
        def changed(cmd,json_result=True):
            result=self.call(cmd,json_result)
            if cmd[:2]==['hc','read'] and sum(c[:2]==['hc','read'] for c in self.calls)>1:
                self.rows[0]['detail']={'status_ms':80}
            return result
        with patch.object(login,'call',side_effect=changed):
            self.assertEqual(login.sweep(B,{'box'},IDENT),([], [addr]))
            self.assertFalse(any(c[:2]==['hc','keys'] for c in self.calls))
        self.rows[0].pop('detail')
        def working(cmd,json_result=True):
            result=self.call(cmd,json_result)
            if cmd[:2]==['hc','keys']:
                self.screens[addr]='Working on the task'
            return result
        with patch.object(login,'call',side_effect=working):
            self.assertEqual(login.sweep(B,{'box'},IDENT),([], [addr]))

    def test_no_creation_id_never_adopts_and_closes_concurrent_space(self):
        def call(cmd,json_result=True):
            result=self.call(cmd,json_result)
            return '{}' if cmd[:3]==['herdr-app','do','space.new'] else result
        with patch.object(login,'call',side_effect=call):
            self.assertEqual(self.invoke('open','--account',B)[0],1)
        self.assertEqual(json.loads((self.dir/'claude-login.json').read_text())['owned'],{})
        self.accounts=dict.fromkeys(self.accounts,B)
        self.invoke('verify')
        self.assertEqual(len(self.native),2)

    def test_close_rechecks_shape_after_identity_and_reports_all_accounts(self):
        self.invoke('open','--account',B)
        self.accounts=dict.fromkeys(self.accounts,B)
        def call(cmd,json_result=True):
            result=self.call(cmd,json_result)
            if cmd[:3]==['hc','get','t1']:
                self.native[0]['tabs'].append(dict(id='foreign',name='new work',terminals=[]))
            elif cmd[:3]==['hc','get','box/t1']:
                result.update(state='finished',pid=None,status=None,foreground=None)
            return result
        with patch.object(login,'call',side_effect=call):
            rc,out=self.invoke('verify')
        self.assertEqual((rc,out.count(' | MATCH')), (1,2))
        self.assertEqual([s['machine'] for s in self.native],[''])

    def test_verify_retains_unhandled_worker_for_retry(self):
        self.invoke('open','--account',B)
        self.accounts=dict.fromkeys(self.accounts,B)
        self.rows=[dict(address='box/t8',name='worker',parent='t0',agent='claude-code',state='live')]
        self.screens['box/t8']=menu(2).replace('belongs to another','belongs to\nanother')+'\nPress Esc to exit'
        rc,out=self.invoke('verify')
        self.assertEqual(rc,1)
        self.assertIn('Unconfirmed: box/t8',out)
        self.assertIn('box | '+B+' | MATCH',out)
        self.assertTrue((self.dir/'claude-login.json').exists())
        self.assertFalse(any(c[:2]==['hc','keys'] for c in self.calls))
        self.screens['box/t8']='normal CLI text'
        self.assertEqual(self.invoke('verify')[0],0)

    def test_mismatched_native_tab_receipt_keeps_independent_pane(self):
        self.invoke('open','--account',B)
        self.accounts['']=B
        self.waiting=False
        def unrelated(cmd,json_result=True):
            result=self.call(cmd,json_result)
            if cmd[:3]==['herdr-app','do','tab.new']:
                return json.dumps({'space':'space-box','tab':'other','terminal':'t2'})
            return result
        with patch.object(login,'call',side_effect=unrelated):
            self.assertEqual(self.invoke('verify')[0],1)
        self.accounts['box']=B
        self.assertEqual(self.invoke('verify')[0],1)
        self.assertEqual(self.native[0]['tabs'][-1]['id'],'retry')

    def test_unconfirmed_copy_retires_only_after_same_birth_is_finished(self):
        addr='box/t8'
        self.invoke('open','--account',B)
        self.accounts=dict.fromkeys(self.accounts,B)
        self.rows=[dict(address=addr,name='worker',parent='t0',agent='claude-code',state='live')]
        self.screens[addr]=menu(2)
        def failed(cmd,json_result=True):
            if cmd[:2]==['hc','keys']:
                raise login.Held('delivery unconfirmed')
            return self.call(cmd,json_result)
        with patch.object(login,'call',side_effect=failed):
            self.assertEqual(self.invoke('verify')[0],1)
        self.rows=[]
        def finished(cmd,json_result=True):
            result=self.call(cmd,json_result)
            if cmd[:3]==['hc','get',addr]:
                result.update(state='finished',pid=None,parent='t0',foreground=None,created_ms=self.birth_ms)
            return result
        with patch.object(login,'call',side_effect=finished):
            self.birth_ms=99
            self.assertEqual(self.invoke('verify')[0],1)
            self.birth_ms=50
            rc,out=self.invoke('verify')
            self.assertEqual(rc,0)
            self.assertIn('ended; copy unconfirmed: '+addr,out)
            self.assertIn('Workers moved: none',out)
        state=json.loads((self.dir/'claude-login.json').read_text())
        self.assertEqual(state['ended'][0]['address'],addr)
        self.assertEqual(self.invoke('open','--account',A)[0],0)

    def test_remote_worker_script_proves_both_memberships_and_launcher(self):
        import shutil
        home=self.dir/'remote home'
        bindir=home/'.agents'/'bin'
        bindir.mkdir(parents=True)
        shutil.copyfile(login.boundaries.__file__,bindir/'boundaries.py')
        for name in ('quota_resume.py', 'atomic_file.py'):
            shutil.copyfile(Path(login.__file__).with_name(name), bindir/name)
        launcher=bindir/'claude-launch.py'
        launcher.touch()
        checkout=home/'work checkout'
        checkout.mkdir()
        subprocess.run(['git','init','-q',str(checkout)],check=True)
        subprocess.run(['git','-C',str(checkout),'remote','add','origin','git@example.test:team/app.git'],check=True)
        config=str(home/'work login')
        profile=dict(emails=[A,B],match=['example.test:team/'],logins={'claude':config},**{'class':'work'})
        identity=dict(IDENT,profiles={'work':profile})
        identity_file=home/'.agents'/'identity.local.json'
        fake=bindir/'claude'
        fake.write_text("""#!/bin/sh
[ "$*" = "auth status" ] && [ "$CLAUDE_CONFIG_DIR" = "$EXPECTED" ] || exit 1
echo '{"loggedIn":true,"email":"new@example.test","authMethod":"claude.ai"}'
""")
        fake.chmod(0o700)
        env=dict(os.environ,HOME=str(home),PATH=str(bindir)+os.pathsep+os.environ['PATH'],
                 EXPECTED=config,AGENT_IDENTITY_FILE=str(identity_file))
        def verify(path=launcher):
            identity_file.write_text(json.dumps(identity))
            return json.loads(subprocess.check_output([sys.executable,'-c',login.WORKER_VERIFY,
                str(checkout),'work',config,str(path),A,B],env=env,text=True))
        self.assertTrue(verify())
        for only in (A,B):
            profile['emails']=[only]
            self.assertFalse(verify())
        profile['emails']=[A,B]
        identity['workClaudeLogins']=[B]
        self.assertFalse(verify())
        identity['workClaudeLogins']=[A,B]
        other=checkout/'claude-launch.py'
        other.touch()
        self.assertFalse(verify(other))

    def test_billing_labels_offer_recorded_work_addresses_without_guessing(self):
        with patch.object(login.subscription_balance,'load_subs',return_value=[dict(provider='anthropic',account='work seat')]):
            rc,out=self.invoke('open')
            self.assertEqual(rc,2)
            self.assertIn(A,out)
            self.assertIn(B,out)
            self.assertFalse(self.calls)
            self.assertEqual(self.invoke('open','--account',B)[0],0)

    def test_verified_current_target_profile_checkout_when_config_untrusted(self):
        import shutil
        home=self.dir.resolve()
        bindir=home/'.agents'/'bin'
        bindir.mkdir(parents=True)
        shutil.copyfile(login.boundaries.__file__,bindir/'boundaries.py')
        (bindir/'agent_runtime.py').write_text("def project(cwd): return None, {}, 'work'")
        checkout=home/'fixture repo';checkout.mkdir()
        subprocess.run(['git','init','-q',str(checkout)],check=True)
        subprocess.run(['git','-C',str(checkout),'remote','add','origin','git@example.test:team/app'],check=True)
        native=bindir/'hc'
        native.write_text("#!/bin/sh\necho '"+json.dumps(dict(terminals=[dict(address='t1',state='live',cwd=str(checkout))]))+"'\n")
        native.chmod(0o700)
        identity=bindir.parent/'identity.local.json'
        identity.write_text(json.dumps(IDENT))
        trust=home/'.claude.json'
        trust.write_text(json.dumps({'projects':{str(checkout):{'hasTrustDialogAccepted':True}}}))
        env=dict(os.environ,HOME=str(home),PATH=str(bindir)+os.pathsep+os.environ['PATH'],AGENT_IDENTITY_FILE=str(identity))
        env.pop('CLAUDE_CONFIG_DIR',None)
        def probe(target):
            return json.loads(subprocess.check_output([sys.executable,'-c',login.PROBE,'open','',target],env=env,text=True))['folder']
        self.assertEqual(probe(B),str(checkout))
        self.assertIsNone(probe('foreign@example.test'))
        (bindir/'agent_runtime.py').write_text("def project(cwd): return None, {'ignoreProjectInstructions':True}, 'work'")
        self.assertIsNone(probe(B))
        trust.write_text(json.dumps({'projects':{str(checkout):{'hasTrustDialogAccepted':False}}}))
        self.assertIsNone(probe(B))

    def test_a_worker_started_from_another_login_is_still_read_as_on_the_default_one(self):
        launcher=str(Path(login.__file__).parent/'claude-launch.py')
        detail=dict(labels={'profile':'work'},cwd='/repo',foreground=dict(cwd='/repo',pid=1,name='claude',argv=['claude']),
                    argv=['env','-u','CLAUDE_CONFIG_DIR','AGENT_DELEGATED_WORKER=1',launcher,'the task'])
        ident=dict(IDENT,profiles={'work':{'class':'work','emails':[A,B]}})
        self.assertEqual(login.worker_context(detail,(A,B,1),ident),('/repo','work','',launcher))

    def test_one_profile_signs_in_in_its_own_folder_with_no_key(self):
        own=str(self.dir/'personal login')
        ident={'profiles':{'mine':{'emails':['me@home.test'],'logins':{'claude':own},'class':'personal'},
                           'work':{'emails':[A],'class':'work'}}}
        caller={'CLAUDE_CONFIG_DIR':'/elsewhere','ANTHROPIC_API_KEY':'fixture','CLAUDE_CODE_OAUTH_TOKEN':'fixture'}
        def fake(accounts,rc=0):
            seen=[]
            def run(cmd,**kw):
                seen.append((cmd,kw.get('env')))
                if cmd[2]=='login':
                    return subprocess.CompletedProcess(cmd,rc)
                email=accounts.pop(0)
                return subprocess.CompletedProcess(cmd,0,json.dumps({'loggedIn':bool(email),'email':email}),'')
            return run,seen
        def sign(name,*accounts,rc=0):
            run,seen=fake(list(accounts),rc)
            with patch.dict(os.environ,caller), contextlib.redirect_stdout(io.StringIO()):
                return login.sign_in(name,ident,run),seen
        code,seen=sign('mine','','me@home.test')
        self.assertEqual((code,[c[1:3] for c,_ in seen]),(0,[['auth','status'],['auth','login'],['auth','status']]))
        for _,env in seen:
            self.assertEqual(env['CLAUDE_CONFIG_DIR'],own)
            self.assertNotIn('ANTHROPIC_API_KEY',env)
            self.assertNotIn('CLAUDE_CODE_OAUTH_TOKEN',env)
        code,seen=sign('work',A)
        self.assertEqual((code,len(seen)),(0,1),'a signed-in profile is left as it is')
        self.assertNotIn('CLAUDE_CONFIG_DIR',seen[0][1])
        self.assertEqual(sign('mine','',A)[0],1,'a work account in the personal folder is not accepted')
        self.assertEqual(sign('mine','',rc=1)[0],1)
        self.assertEqual(sign('nobody')[0],2)
        with patch.object(login,'sign_in',return_value=0) as signed:
            self.assertEqual(login.main(['profile','mine']),0)
        signed.assert_called_once_with('mine')

    def test_a_switch_moves_one_profile_and_says_who_still_has_to_follow(self):
        qr=login.quota_resume
        own=str(self.dir/'own')
        ident={'profiles':{'shop':{'emails':[A,B],'class':'work'},'mine':{'emails':['me@home.test'],'logins':{'claude':own},'class':'personal'}}}
        signed={'':A,own:'me@home.test'}
        room=dict(seven_day=dict(pct=40.0,resets_at=2*10**9))
        logged=[]
        def go(name,address,lands=None,also=(),windows=room,ident=ident):
            signed.update({'':A,own:'me@home.test'})
            cmds=[]
            def run(cmd,**kw):
                cmds.append(cmd)
                if cmd[2]=='login':
                    signed['']=lands or address
                    signed.update(also)
                    return subprocess.CompletedProcess(cmd,0)
                return subprocess.CompletedProcess(cmd,0,json.dumps(dict(loggedIn=True,email=signed[''])),'')
            with patch.object(qr,'login_key',lambda folder=None:{'account':signed[folder or '']}), patch.object(qr,'read_claude_meter',return_value=windows) as meter, \
                    patch.object(qr,'soft_stop',return_value=None), patch.object(qr,'follow_login',return_value=[({},0)]) as follow, \
                    patch.object(qr,'sessions_behind',return_value=[('s1','t1'),('s2','t9'),('s3','')]), \
                    patch.object(qr,'log_login',lambda kind,**f:logged.append((kind,f))), \
                    patch.object(login,'call',return_value=dict(terminals=[dict(address='t1',state='live'),dict(address='t9',state='ended')])), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                rc=login.switch(name,address,ident,run)
            return rc,out.getvalue(),[c for c in cmds if c[2]=='login'],meter.call_count,[c.args for c in follow.call_args_list]
        rc,out,logins,meters,followed=go('shop',B.upper())
        self.assertEqual((rc,logins,meters,followed),(0,[['claude','auth','login','--email',B]],1,[('',)]))
        self.assertIn('40% used',out)
        self.assertEqual(logged,[('login-switch',dict(others_changed=0,moved=1,behind=1,meter=True))])
        self.assertIn('1 waiting session(s) now go on at once',out)
        self.assertIn('old login: t1;',out)
        self.assertEqual(go('shop',A)[0::2][:2],(0,[]),'already there: no sign-in')
        for name,address in (('shop','me@home.test'),('mine',B),('nobody',B),('shop',None)):
            self.assertEqual(go(name,address)[0::2][:2],(2,[]),(name,address))
        self.assertEqual((go('shop',B,lands=A)[0],go('shop',B,lands=A)[4]),(1,[]),'he picked the old one again')
        rc,out,_,_,followed=go('shop',B,also={own:B})
        self.assertEqual((rc,followed,logged[-1]),(1,[],('login-switch',dict(others_changed=1))))
        self.assertIn('mine',out)
        both={'profiles':dict(ident['profiles'],twin={'emails':['t@home.test'],'class':'work'})}
        self.assertEqual(go('shop',B,ident=both)[0::2][:2],(2,[]),'one folder for two profiles')
        self.assertEqual(go('shop',B,windows={})[0],0,'no number yet stops nothing')

    def test_one_machine_only(self):
        rc,out=self.invoke('open','--account',B,'--on','here')
        self.assertEqual({c[3] if '--on' in c else '' for c in self.calls if c[:2]==['hc','exec']},{''},out)
        self.calls.clear()
        self.assertEqual(self.invoke('open','--account',B,'--on','nowhere')[0],2)
        self.assertFalse([c for c in self.calls if c[:2]==['hc','exec']])
        self.quiet={'box':'quiet on his order'}
        rc,out=self.invoke('open','--account',B)
        self.assertIn('box | left alone: quiet on his order',out)
        self.assertNotIn('box',[c[3] for c in self.calls if '--on' in c])

    def test_remote_probe_redacts_and_requires_trust(self):
        import shutil
        home=self.dir.resolve()
        (home/'.agents').mkdir()
        bindir = home/'.agents'/'bin'
        bindir.mkdir()
        for name in ('quota_resume.py', 'atomic_file.py'):
            shutil.copyfile(Path(login.__file__).with_name(name), bindir/name)
        (home/'.claude.json').write_text(json.dumps({'projects':{str(home/'.agents'):{'hasTrustDialogAccepted':True}}}))
        fake=home/'claude'
        fake.write_text('#!/bin/sh\n[ "$*" = "auth status" ] || exit 2\nprintf \'%s\\n\' \'{"loggedIn":true,"authMethod":"claude.ai","email":"new@example.test","accessToken":"SECRET_FIXTURE"}\'\n')
        fake.chmod(0o700)
        env=dict(os.environ,HOME=str(home),PATH=str(home)+os.pathsep+os.environ['PATH'])
        env.pop('CLAUDE_CONFIG_DIR',None)
        out=subprocess.check_output([sys.executable,'-c',login.PROBE,'verify'],env=env,text=True)
        self.assertEqual(json.loads(out),{'folder':str(home/'.agents'),'account':B,'login':login.quota_resume.login_fields({'email': B})})
        self.assertNotIn('SECRET_FIXTURE',out)
        custom=home/'custom';custom.mkdir();env['CLAUDE_CONFIG_DIR']=str(custom)
        run=lambda: json.loads(subprocess.check_output([sys.executable,'-c',login.PROBE,'open'],env=env,text=True))
        self.assertIsNone(run()['folder'])
        (custom/'.claude.json').write_text((home/'.claude.json').read_text())
        self.assertEqual(run()['folder'],str(home/'.agents'))

    def test_a_same_address_other_organization_is_never_verified_done(self):
        qr = login.quota_resume
        account = 'you@acme.example'
        wanted = dict(account=account, organization='0000-a', organization_name='Acme', organization_type='team')
        other = dict(wanted, organization='0000-b', organization_type='max')
        self.accounts = {'': account, 'box': account}
        with patch.object(login.subscription_balance, 'load_subs', return_value=[dict(provider='anthropic', account=account)]), \
                patch.object(qr, 'known_logins', return_value=[wanted, other]), \
                patch.object(login, 'probe', side_effect=lambda machine, mode, target: dict(folder='/local/.agents', account=account,
                    login=wanted if not machine else other)):
            rc, out = self.invoke('open', '--account', account)
            self.assertEqual(rc, 2)
            self.assertIn('--organization', out)
            self.assertFalse(self.native, 'ambiguity opens nothing')
            self.assertEqual(self.invoke('open', '--account', account, '--organization', 'team')[0], 0)
            rc, out = self.invoke('verify', '--account', account, '--organization', 'team')
            self.assertEqual(rc, 1)
            self.assertIn('Acme | max | MISMATCH', out)
            self.assertIn('Acme | team | MATCH', out)
            self.assertTrue(any(s['machine'] == 'box' for s in self.native), 'the other plan retains its login space')

    def test_an_organization_picker_is_never_an_account_copy_action(self):
        text = 'This session belongs to another organization\n1. Exit\n2. Change login\n3. Copy and continue'
        self.assertIsNone(login.mismatch(text, B, IDENT))

    def test_sign_in_checks_the_organization_after_the_address(self):
        account = 'you@acme.example'
        ident = {'profiles': {'acme': {'emails': [account], 'class': 'work'}}}
        wanted = dict(account=account, organization='0000-a', organization_type='team')
        commands = []
        def run(argv, **kwargs):
            commands.append(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps(dict(loggedIn=True, email=account,
                orgId='0000-b', subscriptionType='max')), '')
        with patch.object(login.quota_resume, 'known_logins', return_value=[wanted]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(login.sign_in('acme', ident, run, account, 'team'), 1)
        self.assertEqual(sum(argv[:3] == ['claude', 'auth', 'login'] for argv in commands), 1)

if __name__=='__main__':
    unittest.main()
