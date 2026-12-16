#!/usr/bin/env python3
"""Claude WorktreeCreate/Remove adapter for the existing external task-worktree root.

mainstream: native Claude WorktreeCreate/WorktreeRemove hooks and Git worktree,
https://code.claude.com/docs/en/hooks#worktreecreate and https://git-scm.com/docs/git-worktree.
The hook adds no permission grant and never forces removal or resets an existing checkout.
"""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from atomic_file import write_text


def git(cwd, *args, data=None, check=True):
    result = subprocess.run(['git', '-C', str(cwd), *args], input=data, text=True,
                            capture_output=True, timeout=60)
    if check and result.returncode:
        raise ValueError(result.stderr.strip() or 'Git operation failed')
    return result


def common(cwd):
    return Path(git(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()).resolve()


def under(path, root):
    return path == root or root in path.parents


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextlib.contextmanager
def receipt(home, path):
    root = home / '.agents/state/native-worktrees'
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(str(path).encode()).hexdigest()
    record = root / (key + '.json')
    with (root / (key + '.lock')).open('a+') as lock:
        os.chmod(lock.name, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        row = json.loads(record.read_text()) if record.exists() else None
        def save(value):
            write_text(record, json.dumps(value) + '\n', mode=0o600)
        yield row, save


def includes(source, target):
    """Use Git's own gitignore matcher; only ignored, explicitly included regular files copy."""
    include = source / '.worktreeinclude'
    if not include.exists():
        return {}
    if include.is_symlink():
        raise ValueError('retain worktree: .worktreeinclude is a symlink')
    matches = git(source, 'ls-files', '--others', '--ignored', '-z', '--exclude-from=' + str(include)).stdout
    ignored = git(source, 'check-ignore', '--stdin', '-z', data=matches, check=False)
    if ignored.returncode not in (0, 1):
        raise ValueError('cannot verify ignored worktreeinclude files')
    copied = {}
    for relative in filter(None, ignored.stdout.split('\0')):
        src, dst = source / relative, target / relative
        if (src.is_symlink() or not src.is_file() or not under(src.resolve(), source)
                or not under(dst.resolve(), target)):
            raise ValueError('retain worktree: include path is not a project-local regular file')
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied[relative] = fingerprint(dst)
    return copied


def session(payload):
    value = payload.get('session_id')
    if not isinstance(value, str) or not value:
        raise ValueError('native worktree event requires its session_id')
    return value


def create(payload, home=None):
    home = Path(home or Path.home()).resolve()
    owner = session(payload)
    name = payload.get('name', '')
    if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}', name):
        raise ValueError('native worktree name must be one path-safe slug')
    source = Path(git(payload['cwd'], 'rev-parse', '--show-toplevel').stdout.strip()).resolve()
    shared = common(source)
    rows = git(source, 'worktree', 'list', '--porcelain', '-z').stdout.split('\0')
    main = Path(next(row[9:] for row in rows if row.startswith('worktree '))).resolve()
    repo = re.sub(r'[^a-zA-Z0-9._-]', '-', main.name)
    suffix = hashlib.sha256((str(shared) + '\0' + owner).encode()).hexdigest()[:10]
    branch = name.lower() + '-' + suffix
    git(source, 'check-ref-format', '--branch', branch)
    requested_root = home / '.herdr/worktrees' / repo
    root = requested_root.resolve()
    target = root / branch
    if root != requested_root or under(root, main) or '.claude' in root.parts:
        raise ValueError('external worktree root resolves inside the source repo or a protected .claude directory')
    with receipt(home, target) as (old, save):
        if target.exists() or target.is_symlink() or old:
            if (old and old.get('status') == 'ready' and old.get('owner') == owner
                    and old.get('common') == str(shared) and target.is_dir() and not target.is_symlink()
                    and common(target) == shared
                    and git(target, 'symbolic-ref', '--short', 'HEAD').stdout.strip() == branch):
                return target
            raise ValueError('existing worktree or receipt retained; inspect its owner before reuse')
        start = git(source, 'rev-parse', 'HEAD').stdout.strip()
        root.mkdir(parents=True, exist_ok=True)
        git(source, 'worktree', 'add', '--no-track', '-b', branch, str(target), start)
        row = {'owner': owner, 'path': str(target), 'common': str(shared), 'source': str(source),
               'branch': branch, 'start': start, 'status': 'setup-pending'}
        save(row)
        row['copied'] = includes(source, target)
        row['status'] = 'ready'
        save(row)
        return target


def remove(payload, home=None):
    home = Path(home or Path.home()).resolve()
    owner = session(payload)
    raw = payload.get('worktree_path')
    if not isinstance(raw, str) or not Path(raw).is_absolute():
        raise ValueError('native removal requires its exact absolute worktree_path')
    target = Path(raw)
    root = (home / '.herdr/worktrees').resolve()
    if target.is_symlink() or target.resolve() != target or not under(target, root):
        raise ValueError('retain worktree: path is outside the canonical root or is a symlink')
    with receipt(home, target) as (row, save):
        if not row or row.get('owner') != owner or row.get('path') != str(target) or row.get('status') != 'ready':
            raise ValueError('retain worktree: no matching completed creation receipt')
        source = Path(row['source'])
        shared = Path(row['common'])
        if common(source) != shared or common(target) != shared:
            raise ValueError('retain worktree: repository identity changed')
        branch, start = row['branch'], row['start']
        if (git(target, 'symbolic-ref', '--short', 'HEAD').stdout.strip() != branch
                or git(target, 'rev-parse', 'HEAD').stdout.strip() != start
                or git(target, 'status', '--porcelain', '--untracked-files=all').stdout.strip()):
            raise ValueError('retain worktree: branch, tip or workspace has changed; use the normal cleanup gate')
        ignored = set(filter(None, git(target, 'ls-files', '--others', '--ignored', '--exclude-standard', '-z').stdout.split('\0')))
        copied = row.get('copied', {})
        if ignored != set(copied) or any((target / path).is_symlink() or
                                        fingerprint(target / path) != digest for path, digest in copied.items()):
            raise ValueError('retain worktree: ignored files differ from creation copies')
        # Never force: Git rechecks dirty/submodule/lock state at the destructive operation.
        git(source, 'worktree', 'remove', str(target))
        # Expected-old deletion protects a branch that moved during/after worktree removal.
        deleted = git(source, 'update-ref', '--no-deref', '-d', 'refs/heads/' + branch, start, check=False)
        row['status'] = 'removed' if deleted.returncode == 0 else 'removed-branch-retained'
        save(row)
        if deleted.returncode:
            raise ValueError('worktree removed; moved or locked branch retained for exact-ref cleanup')


def main():
    try:
        payload = json.load(sys.stdin)
        event = payload.get('hook_event_name')
        if event == 'WorktreeCreate':
            print(create(payload))
        elif event == 'WorktreeRemove':
            remove(payload)
        else:
            raise ValueError('unsupported native worktree event')
        return 0
    except (KeyError, OSError, ValueError, StopIteration, subprocess.SubprocessError) as error:
        print('native worktree: ' + str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
