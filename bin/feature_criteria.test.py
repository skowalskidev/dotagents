#!/usr/bin/env python3
"""Offline feature-thread regression, including the parent #1965 progress-bar clause."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import feature_criteria as f


class FeatureCriteria(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('remote', 'add', 'origin', 'https://example.invalid/acme/repo.git')
        (self.repo / '.git/info/exclude').write_text('.context/\n')
        (self.repo / 'README.md').write_text('initial\n')
        self.git('add', 'README.md')
        self.git('commit', '-qm', 'fixture initial')
        self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')
        (self.repo / '.context').mkdir()
        self.env = {k:v for k,v in os.environ.items() if not k.startswith(('AGENT_', 'CLAUDE_'))}
        home = self.root / 'home'
        home.mkdir()
        self.env.update(HOME=str(home), AGENT_HOME=str(Path(__file__).resolve().parents[1]),
                        AGENT_INTENT_LEDGER='on', CLAUDE_CODE_SESSION_ID='feature-fixture',
                        CLAUDE_PROJECT_DIR=str(self.repo))
        self.clean_worker = patch.dict(os.environ, AGENT_DELEGATED_WORKER='0')
        self.clean_worker.start()
        self.addCleanup(self.clean_worker.stop)
        self.bar = dict(id='1965.2', text='Show a thin progress bar on the story video',
                        source='reviewer brief item 2', parent='pr:1965')
        self.watch = dict(id='followup.watch', text='Watch the story video', source='follow-up brief item 1')

    def git(self, *args, root=None):
        return f.git(root or self.repo, *args)

    def seed(self):
        return f.capture(self.repo, dict(feature='story-video', pr='pr:1965', parents=[], criteria=[self.bar]))

    def proof(self, rows, root=None, feature='story-video', head=None):
        root = root or self.repo
        context = root / '.context'
        context.mkdir(exist_ok=True)
        artifact = context / 'observed.log'
        artifact.write_text('Fixture test observation at ' + self.git('rev-parse', 'HEAD', root=root))
        report = dict(feature=feature, head=head or self.git('rev-parse', 'HEAD', root=root), criteria=[
            dict(id=key, verdict='met', method='test', evidence=dict(path='.context/observed.log',
                 sha256=hashlib.sha256(artifact.read_bytes()).hexdigest())) for key in rows])
        (context / 'feature-criteria-proof.json').write_text(json.dumps(report))
        return report

    def test_followup_inherits_parent_progress_bar_even_when_new_brief_omits_it(self):
        with self.assertRaisesRegex(ValueError, 'no feature baseline'):
            f.check(self.repo, required=True)
        self.seed()
        self.git('switch', '-qc', 'followup')
        got = f.capture(self.repo, dict(feature='story-video', pr='pr:2400', parents=['pr:1965'], criteria=[self.watch]))
        self.assertEqual({c['id'] for c in got['criteria']}, {'1965.2', 'followup.watch'})
        self.proof(['followup.watch'])
        # The former brief-only comparison sees its only row as met, missing the accepted parent clause.
        self.assertEqual([r['verdict'] for r in json.loads((self.repo/f.PROOF).read_text())['criteria']], ['met'])
        with self.assertRaisesRegex(ValueError, 'unproved accepted criteria: 1965.2'):
            f.check(self.repo, required=True)
        self.proof(['1965.2', 'followup.watch'])
        self.assertIn('2 clauses', f.check(self.repo, required=True))
        (self.repo/'README.md').write_text('changed\n')
        self.git('add', 'README.md')
        self.git('commit', '-qm', 'fixture followup')
        with self.assertRaisesRegex(ValueError, 'another head'):
            f.check(self.repo)

    def test_parent_links_and_stable_ids_drop_no_clause_and_a_changed_one_is_said(self):
        self.seed()
        self.git('switch', '-qc', 'renamed-feature')
        got = f.capture(self.repo, dict(feature='video-watch', pr='pr:2400', parents=['pr:1965'], criteria=[]))
        self.assertEqual(got['criteria'], [self.bar])
        with self.assertRaisesRegex(ValueError, 'branch already belongs to feature'):
            f.capture(self.repo,dict(feature='other-feature',pr='pr:2400',parents=[],criteria=[self.watch]))
        self.assertEqual(f.baseline(self.repo)['criteria'],[self.bar])
        with contextlib.redirect_stderr(io.StringIO()) as said:
            f.capture(self.repo, dict(feature='video-watch', pr='pr:2400', parents=[], criteria=[dict(self.bar,text='Remove bar')]))
            got = f.capture(self.repo, dict(feature='video-watch', pr='pr:2401', parents=['pr:unknown'], criteria=[self.watch]))
        self.assertEqual([c['text'] for c in got['criteria']], ['Remove bar', self.watch['text']])
        self.assertIn("is now 'Remove bar'", said.getvalue())
        self.assertIn('pr:unknown', said.getvalue())
        self.assertEqual((f.common(self.repo)/'agent-feature-criteria.json').stat().st_mode & 0o777, 0o600)

    def test_shared_metadata_survives_parent_checkout_removal_and_reads_new_clauses(self):
        self.seed()
        worker = self.root/'worker'
        self.git('worktree', 'add', '-q', '-b', 'followup', str(worker))
        f.capture(worker,dict(feature='story-video',pr='pr:2400',parents=['pr:1965'],criteria=[]))
        self.proof(['1965.2'], root=worker)
        self.assertIn('1 clauses', f.check(worker))
        f.capture(self.repo,dict(feature='story-video',pr='pr:1965',parents=[],criteria=[self.watch]))
        with self.assertRaisesRegex(ValueError, 'followup.watch'):
            f.check(worker)
        self.git('worktree', 'remove', '--force', str(worker))
        self.assertEqual(len(f.baseline(self.repo)['criteria']),2)

    def test_remote_worker_uses_repo_bound_export_and_never_writes_parent_registry(self):
        exported = self.seed()
        clone = self.root/'clone'
        subprocess.run(['git','clone','-q',str(self.repo),str(clone)], check=True, capture_output=True)
        self.git('remote','set-url','origin','https://example.invalid/acme/repo.git',root=clone)
        (clone/'.context').mkdir()
        (clone/f.BASELINE).write_text(json.dumps(exported))
        self.proof(['1965.2'],root=clone)
        registry=f.common(self.repo)/'agent-feature-criteria.json'
        before=registry.read_bytes()
        with patch.dict(os.environ,AGENT_DELEGATED_WORKER='1'):
            self.assertIn('PASS',f.check(clone,required=True))
        self.assertEqual(registry.read_bytes(),before)
        self.assertFalse((f.common(clone)/'agent-feature-criteria.json').exists())
        (clone/f.BASELINE).write_text(json.dumps(dict(exported,criteria=[])))
        with self.assertRaisesRegex(ValueError,'no valid accepted feature clauses'):
            f.check(clone,required=True)
        (clone/f.BASELINE).write_text(json.dumps(exported))
        self.git('remote','set-url','origin','https://example.invalid/other/repo.git',root=clone)
        with self.assertRaisesRegex(ValueError,'another repository'):
            f.check(clone,required=True)

    def test_artifact_hash_verdict_and_exactly_once_rows_are_checked(self):
        self.seed()
        report=self.proof(['1965.2'])
        (self.repo/'.context/observed.log').write_text('changed evidence')
        with self.assertRaisesRegex(ValueError,'1965.2'):
            f.check(self.repo)
        report=self.proof(['1965.2'])
        report['criteria'] *= 2
        (self.repo/f.PROOF).write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError,'duplicate proof'):
            f.check(self.repo)

    def test_many_bounded_notes_do_not_hit_one_notes_limit_in_shared_history(self):
        for feature in ('first','second'):
            self.git('switch','-qc',feature)
            f.capture(self.repo,dict(feature=feature,pr='pr:'+feature,parents=[],criteria=[
                dict(id=feature,text='accepted clause ' * 42000,source='original outline')]))
        self.assertGreater((f.common(self.repo)/'agent-feature-criteria.json').stat().st_size,1024*1024)
        self.proof(['second'],feature='second')
        self.assertIn('PASS',f.check(self.repo,required=True))

    def test_a_merge_rechecks_a_later_accepted_clause_after_an_earlier_gate_pass(self):
        self.seed()
        self.proof(['1965.2'])
        script=Path(__file__).resolve().parents[1]/'hooks/merge-record-guard.py'
        spec=importlib.util.spec_from_file_location('feature_merge_guard',script)
        guard=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        head=self.git('rev-parse','HEAD')
        merge='gh pr merge 1965 -R o/shop --match-head-commit '+head
        with patch.dict(os.environ,{'AGENT_ORCHESTRATOR_LOG':str(self.root/'log.jsonl')}):
            import merge_record
            for source in ('gate','stages'):
                merge_record.add(dict(repo='o/shop',branch='main',head=head,source=source,tier='light',result='PASS'))
            nested=self.repo/'site'/'web'
            nested.mkdir(parents=True)
            self.assertEqual(guard.held(merge,str(self.repo))+guard.held(merge,str(nested)),[])
            f.capture(self.repo,dict(feature='story-video',pr='pr:1965',parents=[],criteria=[self.watch]))
            problems=guard.held(merge,str(self.repo))
            self.assertEqual(guard.held(merge,str(self.root)),[],'not checked out there: the PASS stands')
        self.assertIn('followup.watch',' '.join(problems))

    def hook(self,*args):
        return subprocess.run(['bash',str(Path(__file__).resolve().parents[1]/'hooks/intent-ledger.sh'),*args],
                              cwd=self.repo,env=self.env,text=True,capture_output=True)

    def test_intent_note_expands_inheritance_and_refuses_reconcile_and_gate_with_missing_bar(self):
        def note(kind,body):
            src=self.root/'note.json'
            src.write_text(json.dumps(body) if isinstance(body,dict) else body)
            return self.hook('note',kind,str(src))
        first=note('feature',dict(feature='story-video',pr='pr:1965',parents=[],criteria=[self.bar]))
        self.assertEqual(first.returncode,0,first.stderr)
        self.git('switch','-qc','followup')
        result=note('feature',dict(feature='story-video',pr='pr:2400',parents=['pr:1965'],criteria=[self.watch]))
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('1965.2',(self.repo/'.context/intent-ledger.md').read_text())
        self.proof(['followup.watch'])
        result=note('reconcile','- Follow-up watch path -> done, test passed\n')
        self.assertNotEqual(result.returncode,0)
        self.assertIn('1965.2',result.stderr)
        for stage in self.hook('stages','light').stdout.split():
            receipt=self.hook('receipt',stage,str(self.repo))
            self.assertEqual(receipt.returncode,0,receipt.stderr)
        result=self.hook('gate','followup','HEAD','PASS','light','Light docs change; affected checks passed')
        self.assertNotEqual(result.returncode,0)
        self.assertIn('1965.2',result.stderr)
        self.proof(['1965.2','followup.watch'])
        result=note('reconcile','- Every feature clause -> done, tests passed\n')
        self.assertEqual(result.returncode,0,result.stderr)
        result=self.hook('gate','followup','HEAD','PASS','light','Light docs change; affected checks passed')
        self.assertEqual(result.returncode,0,result.stderr)


if __name__ == '__main__':
    unittest.main()
