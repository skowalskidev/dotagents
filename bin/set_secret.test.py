#!/usr/bin/env python3
"""Offline secret hand-off controls, using synthetic tokens only.
mainstream: unittest and pty, Python standard library, https://docs.python.org/3/library/unittest.html
"""
import contextlib
import getpass
import io
import os
import pty
import select
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parent))
import set_secret as secret


class SecretHandoff(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='secret-handoff-')
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        boundary=patch.dict(os.environ,{'GIT_CEILING_DIRECTORIES':str(self.root.parent)})
        boundary.start();self.addCleanup(boundary.stop)
        self.path=self.root/'keys.env'
        self.value='fixture_prefix_alpha123'

    def call(self,value=None,path=None):
        output=io.StringIO();error=io.StringIO()
        with patch.object(secret,'read_secret',return_value=value or self.value),contextlib.redirect_stdout(output),contextlib.redirect_stderr(error):
            rc=secret.main([str(path or self.path),'SERVICE_KEY','fixture_prefix_'])
        self.assertNotIn(self.value,output.getvalue()+error.getvalue())
        return rc,output.getvalue(),error.getvalue()

    def test_append_is_absolute_and_private_from_another_cwd(self):
        old=Path.cwd()
        try:
            os.chdir('/')
            rc,out,_=self.call()
        finally:
            os.chdir(old)
        self.assertEqual(rc,0)
        self.assertEqual(out,f'saved SERVICE_KEY ({len(self.value)} chars)\n')
        self.assertEqual(self.path.read_text(),'SERVICE_KEY='+self.value+'\n')
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode),0o600)

    def test_replace_removes_duplicate_key_and_preserves_other_lines_and_export(self):
        self.path.write_bytes(b'# keep\r\nexport SERVICE_KEY=old\r\nOTHER=keep\r\nSERVICE_KEY=stale\r\n')
        self.assertEqual(self.call()[0],0)
        self.assertEqual(self.path.read_bytes(),('# keep\r\nexport SERVICE_KEY='+self.value+'\r\nOTHER=keep\r\n').encode())

    def test_prefix_and_injection_rejections_never_touch_target(self):
        self.path.write_text('OTHER=keep\n')
        for value in ('wrong_prefix','fixture_prefix_','fixture_prefix_a\nINJECT=bad','fixture_prefix_a;echo bad','fixture_prefix_${EXPAND}'):
            self.assertEqual(self.call(value)[0],1)
            self.assertEqual(self.path.read_text(),'OTHER=keep\n')

    def test_non_absolute_and_symlink_targets_are_rejected_before_prompt(self):
        self.path.write_text('OTHER=keep\n')
        link=self.root/'link.env';link.symlink_to(self.path)
        for path in (Path('keys.env'),link):
            with patch.object(secret,'read_secret') as prompt,contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(secret.main([str(path),'SERVICE_KEY','fixture_prefix_']),1)
                prompt.assert_not_called()

    def test_tracked_and_unignored_repo_files_are_rejected_but_ignored_file_works(self):
        subprocess.run(['git','init','-q',str(self.root)],check=True)
        (self.root/'.gitignore').write_text('keys.env\n')
        self.assertEqual(self.call()[0],0)
        self.assertEqual(self.call(path=self.root/'unignored.env')[0],1)
        subprocess.run(['git','-C',str(self.root),'add','-f','keys.env'],check=True)
        self.assertEqual(self.call()[0],1)

    def test_concurrent_updates_keep_both_keys_and_preserve_private_mode(self):
        from concurrent.futures import ThreadPoolExecutor

        def write(i):
            secret.save(self.path, f'KEY_{i}', 'fixture_', f'fixture_value_{i}')

        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(write, range(8)))
        self.assertEqual(set(self.path.read_text().splitlines()), {f'KEY_{i}=fixture_value_{i}' for i in range(8)})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_atomic_failure_preserves_old_file_and_does_not_print_exception_value(self):
        self.path.write_text('OTHER=keep\n')
        with patch.object(secret.atomic_file,'write_text',side_effect=OSError(self.value)):
            self.assertEqual(self.call()[0],1)
        self.assertEqual(self.path.read_text(),'OTHER=keep\n')

    def test_unknown_git_boundary_failure_stops_before_prompt(self):
        failure=subprocess.CompletedProcess([],128,'','fatal: detected dubious ownership')
        with patch.object(secret.subprocess,'run',return_value=failure),patch.object(secret,'read_secret') as prompt,contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(secret.main([str(self.path),'SERVICE_KEY','fixture_prefix_']),1)
            prompt.assert_not_called()

    def test_getpass_cannot_fall_back_to_echoing(self):
        with patch.object(getpass,'getpass',side_effect=getpass.GetPassWarning('echo unavailable')):
            with self.assertRaises(getpass.GetPassWarning):secret.read_secret()

    def test_two_values_in_one_go_and_a_wrong_paste_is_asked_again(self):
        """31 Dec 2026: the two test keys of a machine are one step for a person, and a wrong paste is no second round."""
        said=io.StringIO();typed=iter(['pk_test_abc','pk_test_abc','sk_test_def'])
        with patch.object(secret,'read_secret',side_effect=lambda key:typed.__next__()) as prompt,contextlib.redirect_stdout(said),contextlib.redirect_stderr(said):
            self.assertEqual(secret.main([str(self.path),'PUBLIC','pk_test_','PRIVATE','sk_test_']),0)
        self.assertEqual([c.args[0] for c in prompt.call_args_list],['PUBLIC','PRIVATE','PRIVATE'])
        self.assertEqual(self.path.read_text(),'PUBLIC=pk_test_abc\nPRIVATE=sk_test_def\n')
        self.assertIn('PRIVATE starts with sk_test_',said.getvalue())
        self.assertNotIn('sk_test_def',said.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(secret.main([str(self.path),'PUBLIC']),1)

    def test_another_machine_gets_the_same_program_in_a_terminal_and_no_value(self):
        """31 Dec 2026: a shared Mac needed two test keys and this only wrote here; plain ssh does not know that Mac's key, the register does."""
        import machine_allocator
        route=['ssh','-o','StrictHostKeyChecking=yes','agents@mini'];ran=[]
        def run(argv):
            ran.append(argv);return subprocess.CompletedProcess(argv,0)
        words=['--on','mini',str(Path.home()/'work/shop/.env'),'PUBLIC','pk_test_','PRIVATE','sk_test_']
        with patch.object(machine_allocator,'ssh_argv',return_value=route),patch.object(secret.subprocess,'run',side_effect=run),patch.object(secret,'read_secret') as prompt,\
                contextlib.redirect_stderr(io.StringIO()) as said,patch.object(sys,'stdin') as stdin:
            stdin.isatty.return_value=False
            self.assertEqual(secret.main(words),1)
            self.assertEqual(ran,[])
            stdin.isatty.return_value=True
            self.assertEqual(secret.main(words),0)
        prompt.assert_not_called()
        self.assertIn('A person types the value',said.getvalue())
        self.assertEqual(ran[0][:-1],[*route[:-1],'-tt','agents@mini'])
        self.assertEqual(ran[0][-1],"python3 ~/.agents/bin/set_secret.py '~/work/shop/.env' PUBLIC pk_test_ PRIVATE sk_test_")

    def test_a_worktree_is_no_home_for_a_key(self):
        """29 Dec 2026: a test key stood in one, went with it, and its owner had to make another."""
        main=self.root/'main';main.mkdir()
        git=lambda *words:subprocess.run(['git','-C',str(main),'-c','user.name=t','-c','user.email=t@t',*words],check=True,capture_output=True)
        git('init','-q');(main/'.gitignore').write_text('.env.local\n');git('add','.');git('commit','-qm','one')
        git('worktree','add','-q',str(self.root/'side'))
        self.assertEqual(self.call(path=main/'.env.local')[0],0)
        rc,_,said=self.call(path=self.root/'side'/'.env.local')
        self.assertEqual(rc,1)
        self.assertIn('~/.config/<project>/<name>.env',said)
        self.assertFalse((self.root/'side'/'.env.local').exists())

    def test_a_key_is_given_once_and_asked_for_before_it_ends(self):
        """31 Dec 2026: one key was made twice, pasted twice over, and no agent found it: 0 of 16 keys had an end on record."""
        import json
        import connector_registry as registry
        import login_ends
        roots=self.root/'roots';roots.mkdir();home=self.root/'kept'/'dev.env';home.parent.mkdir()
        (roots/'index.json').write_text(json.dumps({'boundary':'work','match':['YourOrg/']}))
        route=lambda name,**more:{'id':name,'name':name,'kind':'api','serves':['shop'],'auth':{'how':'a key','steps':['Make it there']},**more}
        (roots/'maps.json').write_text(json.dumps({'provider':'maps','capabilities':['maps.read'],'routes':[
            route('dev',secret={'path':str(home),'var':'MAPS_KEY','prefix':'maps_test_'}),
            route('other',secret={'path':str(self.root/'none.json')}),
            route('write',secret={'path':str(self.root/'none.env'),'var':'W','prefix':'w_'},enabledOnDemand=True)]}))
        identity={'connectorRoots':{'work':str(roots)}}
        def sitting(pasted,ends):
            said=io.StringIO()
            with patch.object(registry,'read_identity',return_value=identity),patch.object(registry,'session_boundary',return_value='work'),\
                    patch.object(secret,'read_secret',side_effect=pasted) as asked,patch('builtins.input',return_value=ends),\
                    contextlib.redirect_stdout(said),contextlib.redirect_stderr(said):
                self.assertEqual(secret.main(['--missing']),0)
            return asked.call_count,said.getvalue()
        def ends():
            with patch.object(registry,'read_identity',return_value=identity):
                return [(r['what'],r['ends'],r.get('now')) for r in login_ends.service_keys()]
        self.assertEqual(ends(),[],'a key that never stood here is no news')
        asked,said=sitting(['maps_test_abc'*2],'2999-03-31')
        self.assertEqual(asked,1)
        self.assertIn('once: it was pasted more than once',said)
        self.assertIn('maps/other: Make it there',said)
        self.assertNotIn('maps/write',said)
        self.assertEqual(home.read_text(),'MAPS_KEY=maps_test_abc\n')
        self.assertEqual(ends(),[('key maps/dev','2999-03-31T00:00:00Z',None)])
        with patch.object(registry,'session_profile',return_value=('work','work')):
            registry.record('maps','dev','ok',str(self.root),remote='YourOrg/shop',identity=identity)
        self.assertEqual(ends(),[('key maps/dev','2999-03-31T00:00:00Z',None)],'the next success forgot the end')
        self.assertEqual(sitting([],'')[0],0,'what is there is never asked for again')
        home.unlink()
        self.assertTrue(ends()[0][2].startswith('gone from '))
        sitting(['maps_test_def'],'')
        self.assertEqual(ends(),[],'the new key has no end, the old one stayed on record')

    def test_only_a_whole_value_given_over_and_over_counts_as_one(self):
        for value,one in (('sk-ab'*2,'sk-ab'),('sk-ab'*3,'sk-ab'),('sk-abab','sk-abab'),('sk-','sk-'),('sk-sk-','sk-sk-'),('','')):
            self.assertEqual(secret.once(value,'sk-'),one,value)

    def test_native_hidden_prompt_never_echoes_typed_value(self):
        pid,fd=pty.fork()
        if pid==0:
            os.execv(sys.executable,[sys.executable,str(Path(secret.__file__).resolve()),str(self.path),'SERVICE_KEY','fixture_prefix_'])
        output=b'';sent=False;ended=False
        try:
            deadline=time.monotonic()+10
            while time.monotonic()<deadline:
                ready,_,_=select.select([fd],[],[],0.1)
                if ready:
                    try:chunk=os.read(fd,4096)
                    except OSError:break
                    if not chunk:break
                    output+=chunk
                    if b'Paste SERVICE_KEY (hidden):' in output and not sent:
                        os.write(fd,(self.value+'\n').encode());sent=True
                done,status=os.waitpid(pid,os.WNOHANG)
                if done:
                    ended=True;self.assertEqual(os.waitstatus_to_exitcode(status),0);break
            self.assertTrue(sent)
            self.assertIn(b'saved SERVICE_KEY (',output)
            self.assertNotIn(self.value.encode(),output)
            self.assertEqual(self.path.read_text(),'SERVICE_KEY='+self.value+'\n')
        finally:
            os.close(fd)
            if not ended:
                done,_=os.waitpid(pid,os.WNOHANG)
                if not done:
                    os.kill(pid,9);os.waitpid(pid,0)


if __name__=='__main__':unittest.main()
