#!/usr/bin/env python3
"""boundaries.py: profiles resolve a repo to exactly one company or client, with its own login homes."""
import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

HOME = tempfile.mkdtemp()
os.environ['HOME'] = HOME  # login homes and ~/.claude resolve inside the fixture, never the real ones
os.environ.update(GIT_CONFIG_SYSTEM=os.devnull, XDG_CONFIG_HOME=HOME + '/xdg')  # nor this machine's git settings

sys.path.insert(0, str(Path(__file__).resolve().parent))
import boundaries as b  # noqa: E402

FAILS = []


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


# Legacy overlay (no `profiles`): the two profiles derive from workOrgMatch, exactly as before.
legacy = {'workOrgMatch': 'AcmeCorp', 'workEmail': 'Me@Acme.test'}
check(set(b.profiles(legacy)) == {'personal', 'work'}, f'legacy: {b.profiles(legacy)}')
check(b.profile_of('git@github.com:AcmeCorp/app.git', '', legacy) == 'work', 'legacy: work origin')
check(b.profile_of('git@github.com:ClientLLC/app.git', '', legacy) == 'personal', 'legacy: other origin is personal')
check(b.profiles(legacy)['work']['emails'] == ['me@acme.test'], 'legacy: work emails lower-cased')
check(b.profiles({})['personal']['owner'] and set(b.profiles({})) == {'personal'}, 'empty overlay: one owner profile')

# N profiles: a client repo is its own profile with its own login homes; unmatched repos go to the owner.
ident = {'profiles': {
    'personal': {'label': 'Personal', 'class': 'personal', 'owner': True},
    'acme': {'label': 'Acme', 'class': 'work', 'match': ['AcmeCorp']},
    'client': {'label': 'Client', 'class': 'personal', 'match': ['ClientLLC', '~/clients/client'],
               'logins': {'claude': '~/.claude-client', 'codex': '~/.codex-client', 'bogus': '~/x'}}}}
check(b.profile_of('git@github.com:ClientLLC/app.git', '', ident) == 'client', 'client origin -> client')
check(b.profile_of('', str(Path.home() / 'clients/client/app'), ident) == 'client', 'client path prefix -> client')
check(b.profile_of('git@github.com:clientllc/app.git', '', ident) == 'client', 'the billing profile ignores letter case')
check(b.profile_of('git@github.com:me/side.git', '/tmp', ident) == 'personal', 'unmatched -> owner profile')
check(b.profiles(ident)['acme']['class'] == 'work' and b.owner(ident) == 'personal', 'class and owner')
check(b.login_env('client', 'claude', ident) == ['CLAUDE_CONFIG_DIR=%s/.claude-client' % Path.home()],
      f'client claude home: {b.login_env("client", "claude", ident)}')
check(b.login_env('client', 'codex', ident) == ['CODEX_HOME=%s/.codex-client' % Path.home()], 'client codex home')
check(b.login_env('acme', 'claude', ident) == [] and 'bogus' not in b.profiles(ident)['client']['logins'],
      'no home declared -> default home; unknown agent dropped')
try:
    b.profile_of('git@github.com:AcmeCorp/ClientLLC.git', '', ident)
    check(False, 'two matching profiles must raise')
except ValueError as exc:
    check('acme' in str(exc) and 'client' in str(exc), f'ambiguity names both: {exc}')

# matching(): every profile a repo hits; `fold` is the case-insensitive origin test the folder-trust writer uses.
check(b.matching('git@github.com:clientllc/app.git', '', ident) == [], 'matching is case-sensitive by default')
check(b.matching('git@github.com:clientllc/app.git', '', ident, fold=True) == ['client'], 'fold matches any case')
check(b.matching('git@github.com:AcmeCorp/ClientLLC.git', '', ident) == ['acme', 'client'], 'matching lists every hit')
check(b.matching('git@github.com:acmecorp/x.git', '', legacy, fold=True) == ['work'], 'legacy: fold hits workOrgMatch')

# cloudProjects: each profile's own projects are foreign to every other profile, never to itself.
clouds = {'profiles': {'personal': {'owner': True, 'cloudProjects': ['ownerproj', '', 7]},
                       'client': {'match': ['ClientLLC'], 'cloudProjects': ['clientproj', 'shared']},
                       'other': {'match': ['OtherLLC'], 'cloudProjects': ['shared']}}}
check(b.profiles(clouds)['personal']['cloudProjects'] == ['ownerproj'], 'cloudProjects keeps non-empty strings only')
check(b.foreign_projects('personal', clouds) == [('clientproj', 'client'), ('shared', 'client'), ('shared', 'other')],
      f'owner sees every client project as foreign: {b.foreign_projects("personal", clouds)}')
check(b.foreign_projects('client', clouds) == [('ownerproj', 'personal')],
      f'a project two profiles declare is foreign to neither: {b.foreign_projects("client", clouds)}')
check(b.foreign_projects('personal', legacy) == [], 'legacy overlay declares no profile cloud projects')

# Keychain isolation: a non-default CLAUDE_CONFIG_DIR gets its own Keychain item (observed on macOS 2026-12-13).
check(b.keychain_service('/x/.claude-client') ==
      'Claude Code-credentials-' + hashlib.sha256(b'/x/.claude-client').hexdigest()[:8], 'keychain item name')

# doctor: a profile with no home of its own shares the default one, and its login there must be one of its accounts.
import json, subprocess  # noqa: E401,E402
login = lambda email: (lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, json.dumps({'loggedIn': True, 'email': email}), ''))
shared = {'profiles': {'personal': {'owner': True, 'emails': ['me@home.test']},
                       'acme': {'match': ['AcmeCorp'], 'emails': ['me@acme.test']}}}
rows = {c: (ok, d) for c, ok, d in b.doctor('personal', shared, run=login('me@acme.test'))}
check(rows['claude login'][0] is False and 'add logins.claude for personal' in rows['claude login'][1],
      f'doctor flags a default home signed in to another profile: {rows}')
rows = {c: ok for c, ok, _ in b.doctor('acme', shared, run=login('me@acme.test'))}
check(rows['claude login'] is True, f'doctor passes the profile that owns the default login: {rows}')
ident['profiles']['client']['emails'] = ['me@client.test']
rows = dict((c, ok) for c, ok, _ in b.doctor('client', ident, run=login('me@home.test')))
check(rows['claude login'] is False, f'doctor flags a login on the wrong account: {rows}')

# prepare: a declared Claude home starts with none of the shared config; prepare links it and keeps a real file aside.
claude = Path(HOME, '.claude')
(claude / 'rules').mkdir(parents=True)
(claude / 'skills').mkdir()
Path(HOME, 'CLAUDE-src.md').write_text('rules')
(claude / 'CLAUDE.md').symlink_to(Path(HOME, 'CLAUDE-src.md'))
(claude / 'settings.json').write_text('{}')
client_home = Path(HOME, '.claude-client')
client_home.mkdir()
(client_home / 'settings.json').write_text('{"old": true}')
check(sorted(b.unwired('client', ident)) == ['CLAUDE.md', 'rules', 'settings.json', 'skills'],
      f'unwired lists the shared entries present in ~/.claude: {b.unwired("client", ident)}')
rows = {c: ok for c, ok, _ in b.doctor('client', ident, run=login('me@client.test'))}
check(rows['claude config'] is False, f'doctor flags an unwired Claude home: {rows}')
b.prepare('client', ident)
check(b.unwired('client', ident) == [] and (client_home / 'CLAUDE.md').read_text() == 'rules',
      'prepare links every shared entry, through to the real file')
check((client_home / 'settings.json.pre-profile').read_text() == '{"old": true}', 'prepare keeps the real file aside')
check(b.prepare('client', ident) == [], 'prepare is idempotent')
rows = {c: ok for c, ok, _ in b.doctor('client', ident, run=login('me@client.test'))}
check(rows['claude login'] and rows['claude config'], f'doctor passes a signed-in, linked home: {rows}')

# A start on a profile's login and on no other: keys and tokens would replace the folder's login, so they are dropped.
keys = [a for v in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_USE_BEDROCK',
                    'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY') for a in ('-u', v)]
check(b.start_env('client', 'claude', ident) == keys + ['CLAUDE_CONFIG_DIR=%s' % client_home],
      f'a declared home is named and no key passes: {b.start_env("client", "claude", ident)}')
check(b.start_env(b.owner(ident), 'claude', ident) == keys + ['-u', 'CLAUDE_CONFIG_DIR'],
      'a profile with no home drops an inherited one, so it lands on the default login')
check(b.own_login_here('client', ident) and not b.own_login_here(b.owner(ident), ident),
      'only a profile with a folder of its own has a login of its own here')
check(b.own_login_classes(ident) == [b.profiles(ident)['client']['class']],
      f'the classes with a login of their own here: {b.own_login_classes(ident)}')
check(b.claude_homes(ident) == ['~/' + client_home.name], f'every declared Claude home: {b.claude_homes(ident)}')
_far = {'profiles': {'far': {'logins': {'claude': '/elsewhere/claude'}}}}
check(b.claude_homes(_far) == ['/elsewhere/claude'], f'a home outside this user keeps its path: {b.claude_homes(_far)}')
_under = {'profiles': {'side': {'logins': {'claude': '~/.claude-side'}}, 'same': {'logins': {'claude': '~/.claude-side'}},
                       'plain': {}}}
check(b.claude_homes(_under) == ['~/.claude-side'],
      f'a home under this user is written from ~ once, for another machine to expand: {b.claude_homes(_under)}')

# add and edit: one owner of profile names and labels; a rename carries to the role spaces in Herdr.
from unittest import mock as _mock
_home = os.path.expanduser('~')
for _own, _want in (('', '.claude'), (_home + '/.claude-client', '.claude-client'), ('/elsewhere/.claude-client', '.claude')):
    with _mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=_own):
        check(str(b.own_chats()) == f'{_home}/{_want}/projects', f'chats of login folder {_own!r}: {b.own_chats()}')
import json as _json, tempfile as _tf
with _tf.TemporaryDirectory() as td:
    idf = Path(td) / 'identity.local.json'
    idf.write_text(_json.dumps({'profiles': {'personal': {'label': 'Personal', 'owner': True},
                                             'acme': {'label': 'Acme', 'class': 'work', 'match': ['AcmeOrg/']}}}))
    b.add('client2', 'Client Two', 'ClientTwoOrg/', path=str(idf))
    ps = b.profiles(b.identity(str(idf)))
    check(ps['client2']['match'] == ['ClientTwoOrg/'] and ps['client2']['label'] == 'Client Two',
          f'add writes a matched profile: {ps.get("client2")}')
    for bad in (('Bad Name', 'x', 'Org/'), ('acme', 'x', 'Org/'), ('ok', 'x', '')):
        try:
            b.add(*bad, path=str(idf)); check(False, f'add accepted {bad}')
        except ValueError:
            pass
    calls = []
    spaces = [{'id': 's1', 'name': 'Acme'}, {'id': 's2', 'name': 'Acme', 'machine': 'box'},
              {'id': 's3', 'name': 'Personal'}, {'id': 's4', 'name': 'Orchestrator'}]
    renamed = b.edit('acme', label='Acme Corp', path=str(idf),
                     rename_space=lambda i, n: calls.append((i, n)), spaces=spaces)
    check(calls == [('s1', 'Acme Corp')], f"a rename renames that profile's local space only: {calls}")
    ps = b.profiles(b.identity(str(idf)))
    check(ps['acme']['label'] == 'Acme Corp', f'edit stores the label: {ps["acme"]}')
    calls.clear()
    b.edit('personal', label='Me', path=str(idf), rename_space=lambda i, n: calls.append((i, n)), spaces=spaces)
    check(calls == [('s3', 'Me')], "the owner's profile space follows his rename too")
    for kw in ({'label': ' '}, {'label': 'a\tb'}):
        try:
            b.edit('acme', path=str(idf), spaces=[], **kw); check(False, f'edit accepted {kw}')
        except ValueError:
            pass

# origin(): git is asked once for all worktrees of one repository, and again as soon as its config changed.
import subprocess  # noqa: E402
import unittest.mock  # noqa: E402

repo = Path(HOME) / 'shop'
git = lambda *a, at=repo: subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t.test', '-C', str(at), *a], check=True, capture_output=True)  # noqa: E731
repo.mkdir()
git('init', '-q')
git('remote', 'add', 'origin', 'https://example.test/acme/shop.git')
git('commit', '-q', '--allow-empty', '-m', 'x')
trees = [Path(HOME) / f'tree{i}' for i in range(4)]
for tree in trees:
    git('worktree', 'add', '-q', '--detach', str(tree))
(repo / 'src').mkdir()
with unittest.mock.patch.object(b, '_ask_origin', side_effect=b._ask_origin) as asked:
    check({b.origin(p) for p in [repo, *trees]} == {'https://example.test/acme/shop.git'}, 'each worktree has the origin of its repository')
    check(asked.call_count == 1, f'git is asked once for one repository, not {asked.call_count} times')
    check(b.origin(repo / 'src') == 'https://example.test/acme/shop.git', 'a folder inside a checkout is asked for itself')
    git('remote', 'set-url', 'origin', 'https://example.test/other/shop.git')
    check(b.origin(trees[0]) == 'https://example.test/other/shop.git', 'a changed origin counts at once')
    git('config', 'extensions.worktreeConfig', 'true')
    git('config', '--worktree', 'remote.origin.url', 'https://example.test/own/shop.git', at=trees[1])
    by_git = [b._ask_origin(tree) for tree in trees[1:3]]
    check([b.origin(tree) for tree in trees[1:3]] == by_git, 'a worktree with a config of its own is asked for itself')
    check(b.origin(Path(HOME) / 'nowhere') == '' and b.origin(HOME) == '', 'no repository has no origin')
slow = Path(HOME) / 'slow'
slow.mkdir()
(slow / 'git').write_text('#!/bin/sh\nexec sleep 5\n')
(slow / 'git').chmod(0o755)
with unittest.mock.patch.dict(os.environ, PATH=str(slow) + ':' + os.environ['PATH']), unittest.mock.patch.object(b, 'ORIGIN_S', 0.2):
    b._origin_of.cache_clear()
    for where in (repo, repo / 'src', trees[3]):
        check(b.origin(where) == 'https://example.test/other/shop.git', f'git gives no answer in time: {where.name} lost its origin, and with it its profile')
    check(b.origin(HOME) == '', 'no repository has no origin, also without git')
    read = [b.origin(tree) for tree in trees[1:3]]
    check(read == by_git, f'a worktree with a config of its own: {read}, git said {by_git}')
    inner, kept = repo / 'inner', Path(HOME) / 'kept-elsewhere'  # as a submodule: its git folder lies elsewhere, and another repository is around it
    inner.mkdir()
    kept.mkdir()
    (inner / '.git').write_text(f'gitdir: {kept}\n')
    (kept / 'config').write_text('[remote "origin"]\n\turl = https://example.test/inner/part.git\n')
    check(b.origin(inner) == 'https://example.test/inner/part.git', f'a repository inside another took the origin around it: {b.origin(inner)}')

# folder_profile(): a row of the work queue names its folder on the machine that works on it (28 Dec 2026: the running rows of a server never reached
# the database). That folder is judged as the same one below this home, and by the origin the row was placed with. It never guesses.
with _tf.TemporaryDirectory() as td:
    top = Path(td).resolve()
    (top / 'far/real').mkdir(parents=True)
    (top / 'far/ann').symlink_to(top / 'far/real')  # as macOS does with /home: a resolved path carries another name
    for name, remote in (('shop', 'AcmeCorp/shop'), ('mine', 'me/mine'), ('both', 'AcmeCorp/ClientLLC')):
        (Path(HOME) / 'dev' / name).mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(Path(HOME) / 'dev' / name)], check=True)
        subprocess.run(['git', '-C', str(Path(HOME) / 'dev' / name), 'remote', 'add', 'origin', f'git@example.test:{remote}.git'], check=True)
    for name, at in (('link', 'shop'), ('alias', 'mine')):
        (Path(HOME) / 'dev' / name).symlink_to(Path(HOME) / 'dev' / at)
    (top / 'identity.json').write_text(_json.dumps(ident))
    (top / 'machines.json').write_text(_json.dumps({'machines': [
        {'name': 'here', 'local': True, 'audit': {'home': HOME}}, {'name': 'box', 'audit': {'home': '/home/ann'}},
        {'name': 'linked', 'audit': {'home': str(top / 'far/ann')}}, {'name': 'unread'}, {'name': 'root', 'audit': {'home': '/'}}]}))
    work, own = 'git@example.test:AcmeCorp/shop.git', 'git@example.test:me/mine.git'
    with _mock.patch.dict(os.environ, AGENT_IDENTITY_FILE=str(top / 'identity.json'), AGENT_MACHINE_REGISTRY=str(top / 'machines.json')):
        for part in (b.folder_profile, b._other_homes, b.foreign_names):
            part.cache_clear()
        for want, why, args in (
                ('acme', 'the same folder of another home', ('/home/ann/dev/shop', work)),
                ('acme', 'and its removed worktree', ('/home/ann/dev/shop/.claude/worktrees/gone', work)),
                ('acme', 'the name a resolved path has', (str(top / 'far/real/dev/shop'), work)),
                ('personal', 'a personal folder on a server is personal', ('/home/ann/dev/mine', own, 'personal')),
                ('acme', 'a folder only that machine has, by the origin it was placed with', ('/home/ann/dev/worktrees/x-1', work, 'work')),
                ('client', 'a `match` that is a path holds where the folder is not here', ('/home/ann/clients/client/x', own)),
                (None, 'a path and an origin that name two profiles', ('/home/ann/clients/client/x', work)),
                (None, 'no origin recorded, though the same folder here is a checkout', ('/home/ann/dev/shop',)),
                (None, 'and a personal one', ('/home/ann/dev/mine', '', 'personal')),
                (None, 'no folder here and no origin', ('/home/ann/dev/worktrees/x-2',)),
                (None, 'no folder here and an origin that no profile names', ('/home/ann/dev/worktrees/x-3', own)),
                (None, 'a home that only looks alike', ('/home/annex/dev/shop', work)),
                (None, 'a machine that is not in the list', ('/home/bob/dev/shop', work)),
                (None, 'a way back up', ('/home/ann/dev/mine/../shop', work)),
                (None, 'a way back up behind a worktree', ('/home/ann/dev/shop/.claude/worktrees/../../mine', work)),
                (None, 'and the same in a folder of this machine', (HOME + '/dev/shop/.claude/worktrees/../../mine',)),
                (None, 'a link here is not read as the folder there', ('/home/ann/dev/alias', own)),
                (None, 'two profiles for one folder', ('/home/ann/dev/both', work)),
                (None, 'the folder here says one, the row another', ('/home/ann/dev/mine', work)),
                (None, 'and the other way round', ('/home/ann/dev/shop', own)),
                (None, 'a folder of this home that is gone stays unclear', (HOME + '/dev/gone', work))):
            check(b.folder_profile(*args) == want, f'{why}: {args} gave {b.folder_profile(*args)}, not {want}')
        check(b.side('build it', '/home/ann/dev/mine', own) == 'personal' and b.side('like the AcmeCorp one', '/home/ann/dev/mine', own) is None,
              'a name of another profile still takes a folder of a server back')
        check(b.side('build it', '/home/ann/dev/mine') is None, 'a row of a server with no recorded origin goes nowhere')
        b.folder_profile.cache_clear()
        with _mock.patch.object(b, '_other_homes', return_value=('/home/ann', '/home/ann/vm')):  # the shorter one first
            got = b.folder_profile('/home/ann/vm/dev/mine', own)
        check(got == 'personal', f'of two homes the one nearest the folder counts: {got}')
        named = _json.loads(_json.dumps(ident))  # a `match` written as the server's own path, of a folder this machine has not
        held = named['profiles']['client']['match']
        named['profiles']['client']['match'] = [*([held] if isinstance(held, str) else held), '/home/ann/abs/gx']
        (top / 'identity.json').write_text(_json.dumps(named))
        b.folder_profile.cache_clear()
        got = (b.folder_profile('/home/ann/abs/gx/site', own), b.folder_profile('/home/ann/abs/gx/site', work),
               b.folder_profile('/System/Volumes/Data/home/ann/abs/gx/site', own))
        mac = 'client' if os.path.realpath('/home/ann') != '/home/ann' else None  # only macOS gives /home the longer name
        check(got == ('client', None, mac), f'a path of the other machine in a `match` counts, and beside another origin it is two profiles: {got}')
    for part in (b.folder_profile, b._other_homes, b.foreign_names):
        part.cache_clear()

# _other_clones(): a slow git is asked for all clones side by side. One after the other they took the merge guard's time (30 Dec 2026).
import signal  # noqa: E402
import time  # noqa: E402

busy = Path(HOME) / 'busy'
for n in range(12):
    clone = busy / f'dev/c{n}'
    clone.mkdir(parents=True)
    git('init', '-q', at=clone)
    git('remote', 'add', 'origin', f"https://example.test/{'ClientLLC' if n % 3 else 'AcmeCorp'}/c{n}.git", at=clone)
git('commit', '-q', '--allow-empty', '-m', 'x', at=busy / 'dev/c1')
for n in range(6):
    git('worktree', 'add', '-q', '--detach', str(busy / f'dev/trees/t{n}'), at=busy / 'dev/c1')
real, slow, log = shutil.which('git'), busy / 'bin/git', busy / 'asked'
slow.parent.mkdir()
slow.write_text(f'#!/bin/sh\necho x >> "{log}"\nsleep 0.4\nexec "{real}" "$@"\n')
slow.chmod(0o755)


class Stopped(BaseException):
    pass


def stop(*_):
    raise Stopped


def clones():
    return sorted((place.name, remote) for place, remote in b._other_clones('acme', ident))


with unittest.mock.patch.dict(os.environ, HOME=str(busy)):
    b._origin_of.cache_clear()
    right = [(f'c{n}', f'https://example.test/ClientLLC/c{n}.git') for n in range(12) if n % 3] + [(f't{n}', 'https://example.test/ClientLLC/c1.git') for n in range(6)]
    check(clones() == sorted(right), f'the clones of another profile, each with its own origin: {clones()}')
    with unittest.mock.patch.dict(os.environ, PATH=f"{slow.parent}:{os.environ['PATH']}"):
        b.origin(Path(b.__file__).resolve().parent.parent)  # asked before the clones, and not one of them
        b._origin_of.cache_clear()
        b.origin(Path(b.__file__).resolve().parent.parent)
        log.write_text('')
        check(clones() == sorted(right), 'the clones as their own config says it')
        times = len(log.read_text().split())
        check(times == 2, f'git is asked for its settings and for the clone that has worktrees, not {times} times for 12')
        (busy / '.gitconfig').write_text('[url "https://example.test/"]\n\tinsteadOf = short:\n')  # from here each clone needs git
        b._origin_of.cache_clear()
        b.origin(Path(b.__file__).resolve().parent.parent)
        log.write_text('')
        began = time.monotonic()
        check(clones() == sorted(right), 'a slow git gives the same clones')
        took, times = time.monotonic() - began, len(log.read_text().split())
        check(took < 0.4 * 12 * 0.7, f'12 slow answers of git are waited for one after the other: {took:.1f} s')
        check(times == 13, f'git is asked once for its settings and once for each repository, worktrees included, not {times} times for 12')
        b._origin_of.cache_clear()
        b.origin(Path(b.__file__).resolve().parent.parent)
        slow.write_text(slow.read_text().replace('sleep 0.4', f'case "$*" in *c1/*|*c11/*) sleep 3;; esac'))
        signal.signal(signal.SIGALRM, stop)
        signal.setitimer(signal.ITIMER_REAL, 1.5)
        began = time.monotonic()
        try:
            clones()
            check(False, 'the caller was to be stopped')
        except Stopped:
            took = time.monotonic() - began
            check(took < 2.5, f'a stopped caller waits for git all the same: {took:.1f} s')
        log.write_text('')
        check(clones() == sorted(right), 'the second try has all of them')
        times = len(log.read_text().split())
        check(times <= 4, f'the second try asks again only for what had no answer yet, not {times} times')
b._origin_of.cache_clear()

# _origins(): the clone's config file speaks only where git would say the same, else git is asked as before (31 Dec 2026: up to 550 git starts a minute).
with _tf.TemporaryDirectory() as td, unittest.mock.patch.dict(os.environ, HOME=td, XDG_CONFIG_HOME=td + '/xdg'):
    top, url = Path(td).resolve(), 'https://example.test/acme/{}.git'

    def clone(name, *settings, said=url):
        at = top / name
        subprocess.run(['git', 'init', '-q', str(at)], check=True)
        for key, value in [('remote.origin.url', said.format(name))] * bool(said) + [setting for setting in settings]:
            subprocess.run(['git', '-C', str(at), 'config', '--add', key, value], check=True)
        return at

    def written(name, change):
        at = clone(name)
        (at / '.git/config').write_text(change((at / '.git/config').read_text()))
        return at
    (top / 'more').write_text('[url "ssh://git@example.test/"]\n\tinsteadOf = https://example.test/\n')
    by_file = [clone('https'), clone('ssh', said='git@example.test:acme/{}.git'), clone('ssh-long', said='ssh://git@example.test:22/acme/{}.git'),
               clone('branches', ('branch.main.remote', 'origin'), ('remote.upstream.url', 'https://example.test/up/x.git'), ('extensions.worktreeConfig', 'true'))]
    main = by_file[0]
    subprocess.run(['git', '-C', str(main), '-c', 'user.name=t', '-c', 'user.email=t@t.test', 'commit', '-q', '--allow-empty', '-m', 'x'], check=True)
    subprocess.run(['git', '-C', str(main), 'worktree', 'add', '-q', '--detach', str(top / 'tree')], check=True)
    own = clone('own-worktree-config', ('extensions.worktreeConfig', 'true'))
    subprocess.run(['git', '-C', str(own), 'config', '--worktree', 'remote.origin.url', 'https://example.test/other/own.git'], check=True)
    headless = clone('headless')
    (headless / '.git/HEAD').unlink()
    by_git = [top / 'tree', own, headless, clone('no-remote', said=''), clone('two-urls', ('remote.origin.url', 'https://example.test/other/two.git')),
              clone('emptied', ('remote.origin.url', '')), clone('fork', ('remote.origin-fork.url', 'https://example.test/other/fork.git')),
              clone('include', ('include.path', str(top / 'more'))), clone('include-if', ('includeIf.gitdir:/.path', str(top / 'more'))),
              clone('own-instead', ('url.ssh://git@example.test/.insteadOf', 'https://example.test/')), clone('format', ('core.repositoryformatversion', '9')),
              clone('extension', ('extensions.unheard', 'true')),
              written('broken', lambda text: text + '[remote "origin\n'), written('broken-line', lambda text: text + '\t= x\n'),
              written('comment', lambda text: text.replace('comment.git', 'comment.git # old')), written('quoted', lambda text: text.replace('https', '"https').replace('quoted.git', 'quoted.git"')),
              written('one-line', lambda text: text.replace('[remote "origin"]\n', '[remote "origin"] ')), written('cut', lambda text: text.replace('acme/', 'acme/\\\n')),
              written('capitals', lambda text: text.replace('[remote ', '[ReMote ').replace('url =', 'URL='))]
    places, truth = by_file + by_git, lambda places: [b._ask_origin(place) for place in places]  # noqa: E731

    def looked_up(places):
        b._origin_of.cache_clear()
        with unittest.mock.patch.object(b, '_ask_origin', side_effect=b._ask_origin) as asked:
            return b._origins(places), {Path(str(call.args[0]).removesuffix('/.git')).name for call in asked.call_args_list}
    said, asked = looked_up(places)
    check(said == truth(places), f'the same answers as git: {[(p.name, a, g) for p, a, g in zip(places, said, truth(places)) if a != g]}')
    check(asked == {p.name for p in by_git} - {'tree'} | {'https'}, f'git is asked for what is not plain, and once for a worktree: {sorted(asked ^ {p.name for p in by_git})}')
    check(said[0] == url.format('https') and '' in said and 'ssh://git@example.test/acme/include.git' in said, f'and the kinds are what they say: {said}')
    few, everywhere = by_file[:2] + [headless], {'https', 'ssh', 'headless'}
    for kind, home in (('global', top / '.gitconfig'), ('xdg', top / 'xdg/git/config')):
        for text in ('[url "ssh://git@example.test/"]\n\tinsteadOf = https://example.test/\n', f'[include]\n\tpath = {top}/more\n', f'[includeIf "gitdir:{top}/https/"]\n\tpath = {top}/more\n', '[broken\n'):
            home.parent.mkdir(parents=True, exist_ok=True)
            home.write_text(text)
            said, asked = looked_up(few)
            check(said == truth(few) and asked == everywhere, f'{kind} settings with {text.split()[0]}: git is asked for every clone, and answers')
            home.unlink()
    for name, value in (('GIT_DIR', str(by_file[1] / '.git')), ('GIT_CONFIG_GLOBAL', str(top / 'more')), ('GIT_CONFIG_SYSTEM', str(top / 'more')), ('GIT_CONFIG', str(top / 'nothing'))):
        with unittest.mock.patch.dict(os.environ, {name: value}):
            said, asked = looked_up(few)
            check(said == truth(few) and asked == everywhere, f'with {name} set git is asked for every clone, and answers')
    with unittest.mock.patch.object(b.os, 'geteuid', return_value=os.geteuid() + 1):
        check(looked_up(few)[1] == everywhere, "another user's folder is left to git, which may refuse it")
b._origin_of.cache_clear()

if FAILS:
    print('boundaries.test: FAIL\n  ' + '\n  '.join(FAILS))
    sys.exit(1)
print('boundaries.test: PASS')
