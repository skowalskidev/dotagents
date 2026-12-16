#!/usr/bin/env python3
"""Real isolated Git fixtures for native hook paths, preservation and ignored-file setup."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import native_worktrees as worktrees


class NativeWorktreesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='native-worktree-fixture-')
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.repo = self.home / 'source repo'
        self.repo.mkdir()
        self.env = {**os.environ, 'GIT_AUTHOR_NAME': 'fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid',
                    'GIT_COMMITTER_NAME': 'fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid'}
        self.git('init', '-q')
        (self.repo / 'tracked').write_text('base\n')
        (self.repo / '.gitignore').write_text('ignored/*\n!.worktreeinclude\n')
        (self.repo / '.worktreeinclude').write_text('ignored/*.local\n!ignored/other.local\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        self.first = self.git('rev-parse', 'HEAD')
        (self.repo / 'tracked').write_text('actual caller head\n')
        self.git('commit', '-qam', 'fixture head')
        self.head = self.git('rev-parse', 'HEAD')
        (self.repo / 'ignored').mkdir()
        (self.repo / 'ignored/config.local').write_text('test fixture, no credential\n')
        (self.repo / 'ignored/other.local').write_text('excluded\n')
        (self.repo / 'ignored/not-selected').write_text('not included\n')
        self.payload = {'hook_event_name': 'WorktreeCreate', 'name': 'task-copy',
                        'session_id': 'fixture-session', 'cwd': str(self.repo)}

    def git(self, *args, cwd=None):
        return subprocess.run(['git', '-C', str(cwd or self.repo), *args], check=True, text=True,
                              capture_output=True, env=self.env).stdout.strip()

    def create(self):
        return worktrees.create(self.payload, self.home)

    def remove(self, path, **extra):
        worktrees.remove({**self.payload, 'hook_event_name': 'WorktreeRemove',
                          'worktree_path': str(path), **extra}, self.home)

    def test_create_uses_external_root_and_actual_caller_head(self):
        path = self.create()
        self.assertEqual(path.parent, self.home / '.herdr/worktrees/source-repo')
        self.assertNotIn('.claude', path.parts)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=path), self.head)
        self.assertEqual((path / 'tracked').read_text(), 'actual caller head\n')
        self.assertFalse((self.repo / '.claude').exists())
        self.assertEqual(path, self.create())
        self.assertEqual((path / 'ignored/config.local').read_text(), 'test fixture, no credential\n')
        self.assertFalse((path / 'ignored/other.local').exists())
        self.assertFalse((path / 'ignored/not-selected').exists())

    def test_linked_caller_identity_and_head_are_preserved(self):
        caller = self.home / 'caller'
        self.git('worktree', 'add', '--detach', str(caller), self.first)
        self.payload['cwd'] = str(caller)
        path = self.create()
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=path), self.first)
        self.assertEqual(worktrees.common(path), worktrees.common(caller))

    def test_native_stdout_contract_is_only_absolute_path(self):
        output, errors = io.StringIO(), io.StringIO()
        with patch('sys.stdin', io.StringIO(json.dumps(self.payload))), patch.object(Path, 'home', return_value=self.home), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(worktrees.main(), 0)
        path = Path(output.getvalue().strip())
        self.assertTrue(path.is_absolute() and path.is_dir())
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertEqual(errors.getvalue(), '')

    def test_removes_only_owned_unchanged_tree_and_branch(self):
        path = self.create()
        branch = self.git('symbolic-ref', '--short', 'HEAD', cwd=path)
        peer = self.repo / 'peer-file'
        peer.write_text('retain\n')
        self.remove(path)
        self.assertFalse(path.exists())
        self.assertEqual(peer.read_text(), 'retain\n')
        self.assertNotIn(str(path), self.git('worktree', 'list', '--porcelain'))
        self.assertNotIn(branch, self.git('for-each-ref', '--format=%(refname)', 'refs/heads'))

    def test_keeps_foreign_owner_dirty_unique_and_unknown_ignored_work(self):
        for kind in ('owner', 'tracked', 'untracked', 'ignored', 'changed-copy', 'commit'):
            self.payload['name'] = 'keep-' + kind
            path = self.create()
            if kind == 'tracked': (path / 'tracked').write_text('new work\n')
            elif kind == 'untracked': (path / 'untracked').write_text('new work\n')
            elif kind == 'ignored': (path / 'ignored/unlisted').write_text('new work\n')
            elif kind == 'changed-copy': (path / 'ignored/config.local').write_text('new work\n')
            elif kind == 'commit':
                (path / 'tracked').write_text('committed work\n')
                self.git('commit', '-qam', 'new work', cwd=path)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                self.remove(path, **({'session_id': 'different-owner'} if kind == 'owner' else {}))
            self.assertTrue(path.is_dir())

    def test_refuses_ownerless_remove_and_traversal(self):
        for name in ('../escape', '/absolute', 'a/b', '', 'a\nb'):
            self.payload['name'] = name
            with self.subTest(name=name), self.assertRaises(ValueError): self.create()
        self.payload['name'] = 'owned'
        path = self.create()
        with self.assertRaises(ValueError): self.remove(path, session_id='')
        with self.assertRaises(ValueError): self.remove(path / '..' / path.name)
        with self.assertRaises(ValueError): self.remove(self.repo)
        self.assertTrue(path.exists())

    def test_symlink_root_and_include_escape_are_rejected(self):
        external = self.home / 'external'
        external.mkdir()
        (self.home / '.herdr').symlink_to(external, target_is_directory=True)
        with self.assertRaises(ValueError): self.create()
        (self.home / '.herdr').unlink()
        (self.repo / 'ignored/config.local').unlink()
        (self.repo / 'ignored/config.local').symlink_to(external / 'missing')
        with self.assertRaises(ValueError): self.create()
        self.assertEqual(list(external.iterdir()), [])

    def test_foreign_existing_path_or_branch_is_not_adopted(self):
        path = self.create()
        record = next((self.home / '.agents/state/native-worktrees').glob('*.json'))
        record.unlink()
        with self.assertRaises(ValueError): self.create()
        self.assertTrue(path.is_dir())

    def test_branch_movement_during_cleanup_retains_the_branch(self):
        path = self.create()
        branch = self.git('symbolic-ref', '--short', 'HEAD', cwd=path)
        original = worktrees.git
        def raced(cwd, *args, **kwargs):
            if args[:3] == ('update-ref', '--no-deref', '-d'):
                self.git('update-ref', 'refs/heads/' + branch, self.first)
            return original(cwd, *args, **kwargs)
        with patch.object(worktrees, 'git', side_effect=raced), self.assertRaises(ValueError):
            self.remove(path)
        self.assertFalse(path.exists())
        self.assertEqual(self.git('rev-parse', 'refs/heads/' + branch), self.first)


if __name__ == '__main__':
    unittest.main()
