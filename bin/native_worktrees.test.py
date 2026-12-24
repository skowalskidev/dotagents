#!/usr/bin/env python3
"""Real isolated Git fixtures for native hook paths, preservation and ignored-file setup."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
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

    def filter_fixture(self):
        pointer = 'version https://git-lfs.github.com/spec/v1\noid sha256:' + 'a' * 64 + '\nsize 12\n'
        (self.repo / '.gitattributes').write_text('asset filter=fixture\n')
        (self.repo / 'asset').write_text(pointer)
        self.git('add', '.gitattributes', 'asset')
        self.git('commit', '-qm', 'pointer fixture')
        marker = self.home / 'must-not-run'
        program = self.home / 'fixture-program'
        program.write_text('#!/bin/sh\nprintf invoked > ' + shlex.quote(str(marker)) + '\ncat\n')
        program.chmod(0o755)
        return pointer, marker, program

    def test_local_filter_hook_and_fsmonitor_programs_never_run(self):
        pointer, marker, program = self.filter_fixture()
        for field in ('clean', 'smudge', 'process'):
            self.git('config', '--local', 'filter.fixture.' + field, str(program))
        self.git('config', '--local', 'filter.fixture.required', 'true')
        hookdir = self.home / 'hooks'
        hookdir.mkdir()
        for name in ('post-checkout', 'reference-transaction'):
            (hookdir / name).write_bytes(program.read_bytes())
            (hookdir / name).chmod(0o755)
        self.git('config', '--local', 'core.hooksPath', str(hookdir))
        self.git('config', '--local', 'core.fsmonitor', str(program))
        before = (self.repo / '.git/config').read_bytes()
        path = self.create()
        self.assertEqual((path / 'asset').read_text(), pointer)
        self.assertFalse(marker.exists())
        self.remove(path)  # status must not run a clean/process filter or fsmonitor either.
        self.assertFalse(marker.exists())
        self.assertEqual((self.repo / '.git/config').read_bytes(), before)

    def test_default_repo_hooks_are_disabled_too(self):
        _pointer, marker, program = self.filter_fixture()
        for name in ('post-checkout', 'reference-transaction'):
            hook = self.repo / '.git/hooks' / name
            hook.write_bytes(program.read_bytes())
            hook.chmod(0o755)
        path = self.create()
        self.remove(path)
        self.assertFalse(marker.exists())

    def test_a_missing_worktree_settings_file_stops_no_helper(self):
        """24 Dec 2026: with extensions.worktreeConfig on and no config.worktree file, each isolated start failed."""
        self.git('config', '--local', 'extensions.worktreeConfig', 'true')
        self.assertFalse((self.repo / '.git/config.worktree').exists())
        self.assertTrue(self.create().is_dir())
        (self.repo / '.git/config.worktree').write_text('[broken')  # there and unreadable: still refused
        with self.assertRaises(ValueError):
            worktrees.safe_config(self.repo, worktrees.git_environment())

    def test_included_and_worktree_local_filters_are_neutralized(self):
        pointer, marker, program = self.filter_fixture()
        config = self.home / 'included-config'
        config.write_text('[filter "fixture"]\n smudge = ' + str(program) + '\n required = true\n')
        self.git('config', '--local', 'include.path', str(config))
        self.git('config', '--local', 'extensions.worktreeConfig', 'true')
        self.git('config', '--worktree', 'filter.fixture.clean', str(program))
        path = self.create()
        self.assertEqual((path / 'asset').read_text(), pointer)
        self.assertFalse(marker.exists())

    def test_local_conditional_lfs_and_transport_program_keys_fail_closed(self):
        marker = self.home / 'must-not-run'
        for number, key in enumerate(('includeIf.gitdir:/any.path', 'lfs.customtransfer.fixture.path',
                                     'lfs.customtransfer.fixture.args', 'lfs.standalonetransferagent',
                                     'lfs.extension.fixture.clean', 'core.sshCommand', 'core.askPass',
                                     'core.gitProxy', 'credential.helper', 'credential.https://example.invalid.helper',
                                     'remote.origin.uploadpack', 'remote.origin.receivepack', 'remote.origin.vcs')):
            self.payload['name'] = 'refuse-' + str(number)
            self.git('config', '--local', key, 'touch ' + str(marker))
            with self.subTest(key=key), self.assertRaises(ValueError): self.create()
            self.git('config', '--local', '--unset-all', key)
            self.assertFalse(marker.exists())
        self.assertFalse((self.home / '.herdr').exists())

    def test_unneutralizable_filter_name_fails_before_creation(self):
        with (self.repo / '.git/config').open('a') as output:
            output.write('\n[filter "bad=name"]\n smudge = cat\n')
        with self.assertRaises(ValueError): self.create()
        self.assertFalse((self.home / '.herdr').exists())

    def test_native_replacement_object_behavior_is_preserved(self):
        self.git('replace', self.head, self.first)
        with patch.dict(os.environ, {'GIT_NO_REPLACE_OBJECTS': '0'}):
            path = self.create()
        self.assertEqual((path / 'tracked').read_text(), 'actual caller head\n')

    def test_git_bootstrap_env_cannot_fetch_or_inherit_context_overrides(self):
        with patch.dict(os.environ, {'GIT_DIR': '/not-this-repo', 'GIT_WORK_TREE': '/not-this-tree',
                                   'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.fsmonitor',
                                   'GIT_CONFIG_VALUE_0': '/not-a-program', 'GIT_NO_LAZY_FETCH': '0',
                                   'GIT_ALLOW_PROTOCOL': 'ssh:ext'}):
            env = worktrees.git_environment()
            path = self.create()
        self.assertEqual(env['GIT_NO_LAZY_FETCH'], '1')
        self.assertEqual(env['GIT_ALLOW_PROTOCOL'], '')
        self.assertNotIn('GIT_DIR', env)
        self.assertNotIn('GIT_CONFIG_COUNT', env)
        self.assertNotIn('GIT_CONFIG_VALUE_0', env)
        self.assertTrue(path.is_dir())

    def test_trusted_global_filter_keeps_native_behavior(self):
        pointer, _marker, _program = self.filter_fixture()
        config = self.home / 'global-config'
        config.write_text('[filter "fixture"]\n smudge = sed \'s/size 12/size 13/\'\n')
        with patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': str(config)}):
            path = self.create()
        self.assertEqual((path / 'asset').read_text(), pointer.replace('size 12', 'size 13'))

    def test_missing_partial_clone_object_never_runs_remote_helper(self):
        marker = self.home / 'must-not-run'
        self.git('config', '--local', 'extensions.partialClone', 'fixture')
        self.git('config', '--local', 'remote.fixture.promisor', 'true')
        self.git('config', '--local', 'remote.fixture.url', 'ext::sh -c touch% ' + str(marker))
        blob = self.git('rev-parse', 'HEAD:tracked')
        (self.repo / '.git/objects' / blob[:2] / blob[2:]).unlink()
        with self.assertRaises(ValueError): self.create()
        self.assertFalse(marker.exists())

    def test_other_git_program_families_are_unreachable_from_bootstrap(self):
        _pointer, marker, program = self.filter_fixture()
        command = str(program)
        for key in ('core.editor', 'sequence.editor', 'gpg.program', 'gpg.ssh.program',
                    'diff.external', 'diff.fixture.command', 'diff.fixture.textconv',
                    'merge.fixture.driver', 'difftool.fixture.cmd', 'mergetool.fixture.cmd',
                    'core.alternateRefsCommand', 'core.pager', 'pager.worktree'):
            self.git('config', '--local', key, command)
        self.git('config', '--local', 'alias.status', '!' + command)
        self.git('config', '--local', 'submodule.fixture.update', '!' + command)
        self.git('config', '--local', 'submodule.recurse', 'true')
        self.git('config', '--local', 'gc.auto', '1')
        self.git('config', '--local', 'maintenance.auto', 'true')
        path = self.create()
        self.remove(path)
        self.assertFalse(marker.exists())


if __name__ == '__main__':
    unittest.main()
