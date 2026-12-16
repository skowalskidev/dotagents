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
IDENT={'workClaudeLogins':[A,B],'personalEmail':'someone@home.test'}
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
        for obj,name,opts in [
                (login.quota_resume,'state',{'return_value':self.dir}),
                (login.machine_allocator,'herdr_machines',{'return_value':[{'name':'box','state':'connected'}]}),
                (login.subscription_balance,'load_subs',{'return_value':[{'provider':'anthropic','account':x} for x in (A,B)]}),
                (login.boundaries,'identity',{'return_value':IDENT}),
                (login,'call',{'side_effect':self.call}),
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
            self.assertEqual(cmd[-5:-2],['python3','-c',login.PROBE])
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
            return json.dumps({'id':sid})
        if cmd[:2]==['herdr-app','do']:
            d=json.loads(cmd[3])
            if cmd[2]=='space.close':
                self.native[:]=[s for s in self.native if s['id']!=d['id']]
            elif cmd[2]=='tab.new':
                self.assertNotIn('machine',d)
                row=next(s for s in self.native if s['id']==d['space'])
                row['tabs'].append(dict(id='retry',name=d['name'],terminals=[dict(terminal='t2',pane='p2')]))
                self.waiting=True
            return ''
        if cmd[:2]==['hc','read']:
            return self.screens.get(cmd[2], 'Select login method' if self.waiting else 'Welcome back')
        if cmd[:2]==['hc','ls']:
            return dict(terminals=self.rows)
        if cmd[:2]==['hc','get']:
            addr=cmd[2]
            r=next((r for r in self.rows if r['address']==addr),None)
            # hc get supplies process identity but never the provider field from hc ls.
            base=dict(address=addr,created_ms=50,pid=400,identity='native-'+addr,state='live',
                      argv=['claude','/login'],turn=self.login_turn,status=dict(state=self.login_status))
            if r:
                base.update(name=r['name'],parent=r['parent'],argv=['claude'])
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
        self.assertEqual([c[-1] for c in opened],['true','false'])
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
        moved,pending=login.sweep(B,{'box'},IDENT)
        self.assertEqual((moved,pending),(['box/t1'],['box/t3','box/t4']))
        self.assertEqual([c[2:] for c in self.calls if c[:2]==['hc','keys']],
                         [['box/t1','down'],['box/t1','down'],['box/t1','enter']])
        self.assertIsNone(login.mismatch(menu(0),B,dict(IDENT,personalEmail=A)))
        with patch.object(login,'screen',side_effect=[menu(2),'Permission required','Permission required',
                                                       'Permission required','Permission required']):
            self.calls=[]
            self.assertEqual(login.sweep(B,{'box'},IDENT),([],['box/t1']))
            self.assertFalse(any(c[:2]==['hc','keys'] for c in self.calls))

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

    def test_remote_probe_redacts_and_requires_trust(self):
        home=self.dir.resolve()
        (home/'.agents').mkdir()
        (home/'.claude.json').write_text(json.dumps({'projects':{str(home/'.agents'):{'hasTrustDialogAccepted':True}}}))
        fake=home/'claude'
        fake.write_text('#!/bin/sh\n[ "$*" = "auth status" ] || exit 2\nprintf \'%s\\n\' \'{"loggedIn":true,"authMethod":"claude.ai","email":"new@example.test","accessToken":"SECRET_FIXTURE"}\'\n')
        fake.chmod(0o700)
        env=dict(os.environ,HOME=str(home),PATH=str(home)+os.pathsep+os.environ['PATH'])
        env.pop('CLAUDE_CONFIG_DIR',None)
        out=subprocess.check_output([sys.executable,'-c',login.PROBE,'verify'],env=env,text=True)
        self.assertEqual(json.loads(out),{'folder':str(home/'.agents'),'account':B})
        self.assertNotIn('SECRET_FIXTURE',out)
        custom=home/'custom';custom.mkdir();env['CLAUDE_CONFIG_DIR']=str(custom)
        run=lambda: json.loads(subprocess.check_output([sys.executable,'-c',login.PROBE,'open'],env=env,text=True))
        self.assertIsNone(run()['folder'])
        (custom/'.claude.json').write_text((home/'.claude.json').read_text())
        self.assertEqual(run()['folder'],str(home/'.agents'))

if __name__=='__main__':
    unittest.main()
