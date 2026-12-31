#!/usr/bin/env python3
"""Profiles: one per company or client Simon works for, plus his own. The one owner of which profile a repo belongs
to, which subscription logins its agents start with, and what a profile still lacks.

WHY: the boundary was binary (git origin contains workOrgMatch => work, else personal) and re-derived in several
places, so a CLIENT repo resolved as "personal" and its agents ran on the personal logins and routes. A profile is
the identity unit the widest-adopted tools use for this (Arc, VS Code, AWS CLI and iTerm2 all call it a profile;
Arc scopes logins and cookies to the Spaces that use a profile). Herdr shows a profile as a labelled group of spaces.

mainstream: the vendors' own per-account homes CLAUDE_CONFIG_DIR and CODEX_HOME, which this only sets, https://code.claude.com/docs/en/claude-directory
(direnv, direnv.net, ~13k GitHub stars, sets env per directory but not for agents Herdr starts on other machines.)

DATA: the untracked identity overlay (identity.local.json) holds the real names under `profiles`:
  "profiles": {
    "personal": {"label": "Personal", "class": "personal", "owner": true},
    "acme":     {"label": "Acme", "class": "work", "match": ["Acme-Inc"], "emails": ["you@acme.example"],
                 "logins": {"claude": "~/.claude-acme", "codex": "~/.codex-acme"}},
    "client":   {"label": "Client", "class": "personal", "match": ["Client-LLC"],
                 "logins": {"claude": "~/.claude-client", "codex": "~/.codex-client"},
                 "cloudProjects": ["client-prod"]}
  }
`class` is the work|personal side the resource guard's account rules enforce; `match` lists git-origin
substrings (or absolute path prefixes); `logins` names each agent's login home (CLAUDE_CONFIG_DIR, CODEX_HOME), a
profile with none uses the default home; `owner` marks Simon's own profile, which owns config, machines and Herdr.
`cloudProjects` lists the profile's own Firebase/GCP project ids: hooks/work-resource-guard.sh denies them in every
other profile's repos. A profile may also own a connector registry root, `connectorRoots.<profile>` (index.json
boundary = the profile name): its sessions then resolve that root plus common, never the class root
(bin/connector_registry.py), and the guard denies its MCP servers everywhere else.
With no `profiles` key the two legacy profiles are derived from workOrgMatch, so nothing changes until he adds it.

CLI:
  which [--cwd DIR]        the profile of the repo at DIR (default: here), then its label and class,
                           tab-separated: the Herdr sidebar groups by it
  add <name> --label L --match ORG [--class work|personal]
                           a new company or client profile (lowercase name), matched by a git-origin substring
  edit <name> --label L
                           rename a profile; the new label also renames its Orchestrator and Reviewer
                           profile's space in Herdr, where its Orchestrator and Reviewer tabs live
  foreign-projects [--cwd DIR]
                           the cloud projects other profiles own, one "<project>\t<profile>" per line: the repo at
                           DIR must not use them
  env <profile> [--agent claude|codex]
                           shell exports that start an agent on that profile's login (empty: default home)
  list                     every profile: label, class, match, login homes
  doctor <profile>         what the profile still lacks: each agent's login signed in to one of its accounts, and
                           a declared Claude home linked to the shared config
  prepare <profile>        link the shared Claude config (CLAUDE.md, rules, settings.json, skills, plugins) from
                           ~/.claude into the profile's Claude home; a real file there moves to <name>.pre-profile
                           (Codex homes are prepared by agent_runtime at launch)
"""
import functools
import hashlib
import json
import re
import os
import subprocess
import sys
from pathlib import Path

IDENTITY = Path.home() / '.agents' / 'identity.local.json'
LOGIN_ENV = {'claude': 'CLAUDE_CONFIG_DIR', 'codex': 'CODEX_HOME'}
# A key, token or cloud switch in the environment outranks the folder's own login, so a start on a profile's login drops
# them (https://code.claude.com/docs/en/authentication § Authentication precedence).
KEY_ENV = {'claude': ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_USE_BEDROCK',
                      'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY'), 'codex': ()}
DEFAULT_HOME = {'claude': '~/.claude', 'codex': '~/.codex'}
# The Claude config every home shares: a non-default CLAUDE_CONFIG_DIR starts with none of it, so an agent there would
# run without the rules, hooks and skills (seen 2026-12-13: ~/.claude-personal held only a May settings.json).
SHARED_CONFIG = ('CLAUDE.md', 'rules', 'settings.json', 'skills', 'plugins')


NAME = re.compile(r'^[a-z][a-z0-9-]{0,31}$')


def identity(path=None):
    try:
        return json.loads(Path(path or os.environ.get('AGENT_IDENTITY_FILE') or IDENTITY).read_text())
    except (OSError, ValueError):
        return {}


def profiles(ident=None):
    """{name: profile} with label, class, match, emails, logins and owner filled in."""
    ident = identity() if ident is None else ident
    raw = ident.get('profiles')
    if not isinstance(raw, dict) or not raw:
        raw = {'personal': {'label': 'Personal', 'class': 'personal', 'owner': True}}
        if ident.get('workOrgMatch'):
            raw['work'] = {'label': 'Work', 'class': 'work', 'match': [ident['workOrgMatch']],
                           'emails': [ident.get('workEmail')] + list(ident.get('workClaudeLogins') or [])}
    out = {}
    for name, p in raw.items():
        p = dict(p or {})
        p.setdefault('label', name.title())
        p['class'] = p.get('class') if p.get('class') in ('work', 'personal') else 'personal'
        p['match'] = [m for m in p.get('match') or [] if m]
        p['emails'] = sorted({e.lower() for e in p.get('emails') or [] if e})
        p['logins'] = {a: h for a, h in (p.get('logins') or {}).items() if a in LOGIN_ENV and h}
        p['owner'] = bool(p.get('owner'))
        p['cloudProjects'] = sorted({c for c in p.get('cloudProjects') or [] if isinstance(c, str) and c})
        out[name] = p
    if not any(p['owner'] for p in out.values()):
        out[next(iter(out))]['owner'] = True
    return out


def owner(ident=None):
    return next(n for n, p in profiles(ident).items() if p['owner'])


def origin(cwd):
    """The git origin of a folder, or ''. All worktrees of one repository share its config, so git is asked once for all of them: a pass over the
    records asked 151 times, one process each, and held a core of a busy machine for 13 minutes (28 Dec 2026)."""
    shared = _shared_config(Path(cwd))
    return _origin_of(str(shared[0]), shared[1]) if shared else _ask_origin(cwd)


def _origins(places):
    """origin() of each folder, in their order. Each repository is asked once, and all side by side: one after the other, 20 questions took 1 to
    5 s of what a hook has on a busy machine (30 Dec 2026). A caller that is stopped waits for none of them, and what git
    answered by then stays known."""
    from concurrent.futures import ThreadPoolExecutor
    named = [_shared_config(Path(place)) or str(place) for place in places]
    asked, pool = dict(zip(named, places)), ThreadPoolExecutor(8)
    plain = bool(asked) and not _rewritten()
    try:
        got = dict(zip(asked, pool.map(lambda place: plain and _plain_origin(Path(place)) or origin(place), asked.values())))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return [got[name] for name in named]


def _rewritten():
    """Whether a setting of this user, system or environment can make git name another origin than a clone's own config does. git says it."""
    if {'GIT_DIR', 'GIT_COMMON_DIR', 'GIT_CONFIG'} & os.environ.keys():
        return True
    try:
        r = subprocess.run(['git', '-C', '/', 'config', '--get-regexp', r'^(url|include|includeif|remote)\.'], capture_output=True, timeout=ORIGIN_S)
    except (OSError, subprocess.TimeoutExpired):
        return True
    return r.returncode != 1 or bool(r.stdout)  # 1 and no word: there is none


def _plain_origin(place):
    """The origin as this clone's config says it, or '' where git has to be asked: no remote, a worktree, another user's folder, anything that is
    broken, changes an address or is not written the plain way. About 30 programs a minute each started git for 19 clones (31 Dec 2026)."""
    git = place / '.git'
    try:
        if not git.is_dir() or (git / 'config.worktree').exists() or {p.stat().st_uid for p in (place, git, git / 'config')} != {os.geteuid()}:
            return ''
        if not ((git / 'objects').is_dir() and (git / 'refs').is_dir() and re.match(r'ref: refs/|[0-9a-f]{40}', (git / 'HEAD').read_text())):
            return ''
        text = (git / 'config').read_text()
    except (OSError, ValueError):
        return ''
    line = re.compile(r'\s*(?:[#;].*|\[[\w.-]+(?: "[^"\\]*")?\]|[A-Za-z][\w-]*(?:\s*=[^"\\\[]*)?)?\s*')
    changes = r'insteadof|include|repositoryformatversion\s*=\s*[^0\s]|extensions(?!\]\s*worktreeConfig = (?:true|false)\s*(?:\[|\Z))'
    if (re.search(changes, text, re.I) or not all(map(line.fullmatch, text.split('\n')))
            or len(re.findall(r'^\s*\[\s*remote\b.*origin', text, re.I | re.M)) != 1):
        return ''
    part = re.search(r'^\s*\[remote "origin"\]\s*\n([^\[]*)', text, re.M)
    urls = part and re.findall(r'^\s*url\b\s*(.*?)\s*$', part[1], re.I | re.M)
    url = urls and len(urls) == 1 and re.fullmatch(r'=\s*([^\s"\\;#]+)', urls[0])
    return url[1] if url else ''


def _shared_config(folder):
    """(the main git folder, its config as it is now) of a checkout or a worktree; None where only git can say it."""
    try:
        git = folder / '.git'
        if git.is_file():
            own = folder / git.read_text().partition('gitdir:')[2].strip()
            if (own / 'config.worktree').exists():
                return None
            git = own / (own / 'commondir').read_text().strip()
        now = (git / 'config').stat()
        return git.resolve(), (now.st_mtime_ns, now.st_size)
    except (OSError, ValueError):
        return None


@functools.lru_cache(maxsize=None)
def _origin_of(git, _now):
    return _ask_origin(git)


ORIGIN_S = 10


def _ask_origin(cwd):
    try:
        r = subprocess.run(['git', '-C', str(cwd), 'remote', 'get-url', 'origin'], capture_output=True, text=True,
                           timeout=ORIGIN_S)
    except (OSError, subprocess.TimeoutExpired):
        return _written_origin(Path(cwd))
    return r.stdout.strip() if r.returncode == 0 else ''


def _written_origin(folder):
    """The origin as the git config file says it, for when git gives no answer in time: no origin means the owner's profile, so on a busy
    machine a work checkout would count as a personal one, and its rows would go to that database."""
    try:
        # The first folder with a .git decides, as for git itself: a submodule never takes the origin of the repository around it.
        at = next(at for at in (folder, *folder.parents) if (at / '.git').exists() or (at / 'HEAD').is_file())
        shared, link = _shared_config(at), at / '.git'
        git = shared[0] if shared else at / link.read_text().partition('gitdir:')[2].strip() if link.is_file() else at
        own, common = git / 'config.worktree', git / 'commondir'  # git gives the first url: the shared config's, then the worktree's own
        text = ((git / common.read_text().strip() if common.is_file() else git) / 'config').read_text()
        text += '\n' + own.read_text() if own.is_file() else ''
    except (StopIteration, OSError, ValueError):
        return ''
    part = re.search(r'^\s*\[remote "origin"\][^\[]*', text, re.M)
    url = part and re.search(r'^\s*url\s*=\s*"?([^"\n]+)', part.group(), re.M)
    return url.group(1).strip() if url else ''


def matching(remote='', path='', ident=None, fold=False):
    """Every profile whose `match` hits the git origin (or the path prefix); `fold` compares the origin
    case-insensitively (the folder-trust test in agent_runtime always has)."""
    path = str(Path(path).expanduser()) if path else ''
    remote = (remote or '').lower() if fold else (remote or '')
    return [n for n, p in profiles(ident).items() if any(
        (remote and (m.lower() if fold else m) in remote)
        or (m.startswith(('/', '~')) and path.startswith(str(Path(m).expanduser())))
        for m in p['match'])]


def profile_of(remote='', path='', ident=None):
    """The profile whose `match` hits the git origin (or the path prefix); the owner profile when none does.
    The origin is compared without letter case: one repository cloned as Acme-Inc or acme-inc bills one profile.
    Two profiles matching one repo is a data error: raise, never guess a billing account."""
    hits = matching(remote, path, ident, fold=True)
    if len(hits) > 1:
        raise ValueError('profiles %s all match %s; give each repo exactly one profile' % (', '.join(hits),
                                                                                         remote or path))
    return hits[0] if hits else owner(ident)


@functools.lru_cache(maxsize=None)
def foreign_names(profile):
    """What only another profile's work holds, as one pattern: their repositories, addresses, cloud projects, ticket numbers and, for a personal
    profile, the private names. A text it finds never goes to this profile's database. None when nothing is set up."""
    ident = identity()
    mine, words = profiles(ident)[profile], set()
    for name, p in profiles(ident).items():
        if name != profile:
            words |= {name, p['label'], *p['match'], *p['emails'], *p['cloudProjects']}
    if mine['class'] == 'personal':
        words |= {*(ident.get('privateNames') or [])}
    words |= _other_repos(profile, ident)
    words = {w for w in words if len(w) > 2} - {mine['label'], *mine['match'], *mine['emails']}
    tickets = '|'.join(map(re.escape, ident.get('ticketUrls') or {})) if mine['class'] == 'personal' else ''
    parts = [r'(?<![A-Za-z0-9])(?:%s)(?![A-Za-z0-9])' % '|'.join(sorted(map(re.escape, words), key=len, reverse=True))] if words else []
    parts += [r'(?<![A-Za-z0-9])(?:%s)-?\d+' % tickets] if tickets else []
    return re.compile('|'.join(parts), re.I) if parts else None


def _other_clones(profile, ident):
    """(folder, origin) of each clone under ~/dev that belongs to another profile. For a work profile that is also what stands under the
    owner's own account, which no profile has to name; a stranger's public code is nobody's secret."""
    own = re.search(r'[:/]([^/:]+)/[^/]+$', origin(Path(__file__).resolve().parent.parent) or '')
    places = [place for place in [*Path.home().glob('dev/*'), *Path.home().glob('dev/*/*')] if (place / '.git').exists()]
    for place, remote in zip(places, _origins(places)):
        hits = matching(remote, str(place), ident, fold=True)
        his = not hits and own and profiles(ident)[profile]['class'] == 'work' and re.search(r'[:/]%s/' % re.escape(own[1]), remote, re.I)
        if profile not in hits and (hits or his):
            yield place, remote


def _other_repos(profile, ident):
    """The folder and repository names of those clones."""
    return {name for place, remote in _other_clones(profile, ident) for name in (place.name, re.sub(r'\.git$', '', remote.rsplit('/', 1)[-1]))}


@functools.lru_cache(maxsize=None)
def other_places(profile):
    """Where another profile's work stands: those clones, and the folders its `match` names."""
    ident = identity()
    named = [str(Path(m).expanduser()) for name, p in profiles(ident).items() if name != profile
             for m in p['match'] if m.startswith(('/', '~'))]
    return tuple(named) + tuple(str(place) for place, _ in _other_clones(profile, ident))


@functools.lru_cache(maxsize=None)
def folder_profile(folder, placed_origin='', placed_class=''):
    """The profile a folder belongs to, or None when that is not certain: no folder, no git origin, or two profiles. A worktree that is gone
    counts as the checkout it stood in; a path with `..` is never certain. `placed_origin` and `placed_class`, the git origin and the
    work|personal side a row was placed with, speak only for a folder of another machine's home, and without the origin none does."""
    if not folder or '..' in Path(str(folder)).parts:  # tested before the worktree part is cut off, which would drop it
        return None
    path = Path(str(folder).split('/.claude/worktrees/')[0]).expanduser()
    if not path.is_absolute():
        return None
    if not path.is_dir():
        return _elsewhere(path, placed_origin, placed_class)
    remote = origin(path)
    try:
        return profile_of(remote, str(path)) if remote else None
    except ValueError:
        return None


@functools.lru_cache(maxsize=None)
def _other_homes():
    """The home folders of the registry's other machines, as each one's audit read its own (bin/host_platform.py). macOS keeps /home on a
    volume of its own, so a path that was resolved here carries that longer name: both count."""
    try:
        import machine_allocator
        homes = {(m.get('audit') or {}).get('home') for m in machine_allocator.read_registry().get('machines', []) if not m.get('local')}
        here = {str(Path.home()), os.path.realpath(Path.home())}
        return tuple({name for home in homes if home and len(Path(home).parts) > 1 for name in (home, os.path.realpath(home))} - here)
    except Exception:  # noqa: BLE001 - without the list no folder is another machine's, and the row stays here
        return ()


def _elsewhere(path, placed_origin, placed_class):
    """The profile of a folder that lies on another machine. The row must have been placed with its git origin: the same-named folder
    here may be another repository (29 Dec 2026). That origin and the same folder below this home are both asked; one that fits two
    profiles, or two that differ, or a class that is not the row's, leave it unclear."""
    fits = [home for home in _other_homes() if Path(home) in path.parents]
    if not placed_origin or not fits:
        return None
    below = path.relative_to(max(fits, key=len))  # the home nearest the folder
    said, known, same = set(), False, Path.home() / below
    if same.is_dir() and os.path.realpath(same) == os.path.join(os.path.realpath(Path.home()), str(below)):  # a link here need not be one there
        if remote := origin(same):
            said.update(matching(remote, str(same), fold=True) or [owner()])
            known = True
    # a `match` that is a path holds there too, also one written as that machine's own path
    hits = [*matching(placed_origin, str(same), fold=True), *matching(placed_origin, re.sub(r'^/System/Volumes/Data(?=/home/)', '', str(path)), fold=True)]
    said.update(hits or [owner()])
    if not (known or hits) or len(said) != 1:  # an origin that no profile names does not say on its own whose it is
        return None
    found = said.pop()
    return found if not placed_class or profiles()[found]['class'] == placed_class else None


PULL = re.compile(r'(?<![\w&])#\d{3,}\b|(?<!/)\bpull/\d+|\bPR ?#?\d{3,}\b')  # a whole link names its repository: that name decides


@functools.lru_cache(maxsize=None)
def _as_config():
    """A machine named as a machine, and a profile named as one in a command of this config: that is config, not the work itself."""
    try:
        import machine_allocator
        machines = {str(word).rpartition('@')[2] for m in machine_allocator.read_registry().get('machines', [])
                    for word in (m.get('name'), m.get('ssh'), (m.get('audit') or {}).get('hostname')) if word}
        ssh = Path.home() / '.ssh/config'  # the other names a machine of the list has there
        for line in ssh.read_text().splitlines() if ssh.exists() else ():
            words = line.split()
            if words[:1] == ['Host'] and machines & set(words):
                machines |= {w for w in words[1:] if '*' not in w}
    except Exception:  # noqa: BLE001 - without the list a machine's name counts as a name of the work, and the row stays here
        machines = set()
    names = '|'.join(map(re.escape, profiles()))
    parts = [r'(?<![A-Za-z0-9])(?:%s)(?![A-Za-z0-9])' % '|'.join(sorted(map(re.escape, machines), key=len, reverse=True))] if machines else []
    return re.compile('|'.join(parts + [r'\b(?:profile|service=?|(?:config_db_setup|config_db|item_sync)\.py \w+) ?(?:%s)\b' % names]))


ESCAPED = re.compile(r'\\(?:u([0-9a-fA-F]{4})|(.))')


def with_plain(text):
    """The text, and under it what it says once its JSON signs are read: in `x\\nname` the sign for a new line hides where the name starts."""
    out = [text]
    while '\\' in out[-1] and len(out) < 5:  # JSON inside JSON escapes again
        out.append(ESCAPED.sub(lambda m: chr(int(m[1], 16)) if m[1] else ' ' if m[2] in 'nrtbf' else m[2], out[-1]))
        if out[-1] == out[-2]:
            break
    return '\n'.join(out)


def names_other(text, profile):
    """True when a text names another profile's project, folder, login, ticket, person or pull request."""
    found = foreign_names(profile)
    text = with_plain(text)
    text = _as_config().sub(' ', text)
    return bool(found and found.search(text) or profiles()[profile]['class'] == 'personal' and PULL.search(text))


def without_other(text, profile):
    """The text with each name of another profile's work taken out, so the rest may go where all of this profile reads it."""
    found = foreign_names(profile)
    text = found.sub('[other work]', text) if found else text
    return PULL.sub('[other work]', text) if profiles()[profile]['class'] == 'personal' else text


@functools.lru_cache(maxsize=None)
def _work_signs():
    """{work profile: pattern of what only its work names}: its origin, its cloned repositories and, while it is the only work profile, the
    ticket numbers. A report without a folder said only "ticket 12 in the shop" and stayed on its machine (28 Dec 2026)."""
    ident = identity()
    work = {n: p for n, p in profiles(ident).items() if p['class'] == 'work' and p['match']}
    tickets = [re.escape(t) + r'-\d+' for t in ident.get('ticketUrls') or {}] if len(work) == 1 else []
    clones = [(place.name, origin(place)) for at in ('dev/*', 'dev/*/*') for place in Path.home().glob(at) if (place / '.git').exists()]
    out = {}
    for name, p in work.items():
        repos = {n for folder, remote in clones if matching(remote, '', ident, fold=True) == [name] for n in (folder, re.sub(r'\.git$', '', remote.rsplit('/', 1)[-1]))}
        words = [r'(?<![A-Za-z0-9])%s(?![A-Za-z0-9])' % w for w in [*(re.escape(r) for r in sorted(repos) if len(r) > 5), *tickets]]
        out[name] = re.compile('|'.join([*map(re.escape, p['match']), *words]), re.I)
    return out


def side(text, folder, placed_origin='', placed_class=''):
    """The profile a row of state belongs to, or None when it is not clear: such a row stays in its file. The folder says where it belongs, and
    a name of another profile in the text takes that back. Without a folder only a sign of exactly one work profile decides."""
    home = folder_profile(folder, placed_origin, placed_class)
    if home:
        return None if names_other(text, home) else home
    if folder:
        return None
    hits = [n for n, signs in _work_signs().items() if signs.search(text)]
    return hits[0] if len(hits) == 1 and not names_other(text, hits[0]) else None


def foreign_projects(name, ident=None):
    """[(cloud project, owning profile)] declared by every profile except `name`. A project two profiles both
    declare is shared, so it is never foreign to either of them."""
    ps = profiles(ident)
    own = set(ps.get(name, {}).get('cloudProjects', []))
    return sorted((c, n) for n, p in ps.items() if n != name for c in p['cloudProjects'] if c not in own)


def login_home(name, agent, ident=None):
    """The expanded login home of `agent` for profile `name`, or '' for the default home."""
    home = profiles(ident).get(name, {}).get('logins', {}).get(agent, '')
    return str(Path(home).expanduser()) if home else ''


def login_env(name, agent, ident=None):
    """['VAR=home'] for an `env` prefix, [] when the profile uses the default home."""
    home = login_home(name, agent, ident)
    return ['%s=%s' % (LOGIN_ENV[agent], home)] if home else []


def own_login_classes(ident=None):
    """The work|personal classes with a profile's own Claude login folder on this machine."""
    return sorted({p['class'] for name, p in profiles(ident).items() if own_login_here(name, ident)})


def own_chats():
    """The folder with the chats of the login this process runs on. A profile with its own login folder keeps them there; a folder
    outside this home is another home's (a test's caller) and does not count."""
    home, own = Path(os.path.expanduser("~")), os.environ.get("CLAUDE_CONFIG_DIR", "")
    return (Path(own) if own and home in Path(own).parents else home / ".claude") / "projects"


def login_profiles(ident=None):
    """The profiles whose Claude login this process runs on."""
    place = lambda home: os.path.realpath(os.path.expanduser(home or '~/.claude'))  # noqa: E731
    return {p for p in profiles(ident) if place(login_home(p, 'claude', ident)) == place(os.environ.get('CLAUDE_CONFIG_DIR'))}


def pass_profiles(ident=None):
    """The profiles a background pass may write for: those of the chat that started it, as its terminal is the sender. Claude Code sets
    CLAUDECODE for each hook (https://code.claude.com/docs/en/env-vars). Anything else, such as a Codex chat, whose login the profiles
    share, or a timer, acts for the folder it stands in."""
    if os.environ.get('CLAUDECODE') == '1' and not (os.environ.get('CODEX_THREAD_ID') or os.environ.get('CODEX_SESSION_ID')):
        return login_profiles(ident)
    return {profile_of(origin(os.getcwd()), os.getcwd(), ident)}


def claude_homes(ident=None):
    """Every profile's own Claude login folder, written from '~' when under this home, so another machine expands its
    own. A session's records live only in the folder of the login it runs on."""
    homes = [login_home(name, 'claude', ident) for name in profiles(ident)]
    base = str(Path.home()) + os.sep
    return list(dict.fromkeys('~/' + h[len(base):] if h.startswith(base) else h for h in homes if h))


def start_env(name, agent, ident=None):
    """The `env` arguments that start `agent` on profile `name`'s login and on no other: its own home, else the default
    home with any inherited one removed, and no key or token that would replace either."""
    pairs = login_env(name, agent, ident)
    drop = KEY_ENV[agent] + (() if pairs else (LOGIN_ENV[agent],))
    return [arg for variable in drop for arg in ('-u', variable)] + pairs


def own_login_here(name, ident=None):
    """True when the profile has its own Claude login folder on this machine. The machine's registry entry need not list
    that login: worker_launch.login_problem reads its account before every start."""
    home = login_home(name, 'claude', ident)
    return bool(home) and os.path.isdir(home)


def keychain_service(home):
    """Claude Code's macOS Keychain item for a non-default CLAUDE_CONFIG_DIR, observed on this machine 2026-12-13:
    'Claude Code-credentials-' + the first 8 hex of sha256(absolute path). Separate homes, separate logins."""
    return 'Claude Code-credentials-' + hashlib.sha256(str(Path(home).expanduser()).encode()).hexdigest()[:8]


def _source(entry):
    return os.path.realpath(os.path.join(os.path.expanduser(DEFAULT_HOME['claude']), entry))


def unwired(name, ident=None):
    """The shared Claude config entries the profile's declared Claude home does not link; [] with no declared home."""
    home = login_home(name, 'claude', ident)
    if not home:
        return []
    return [e for e in SHARED_CONFIG if os.path.exists(_source(e))
            and os.path.realpath(os.path.join(home, e)) != _source(e)]


def prepare(name, ident=None):
    """Link the shared Claude config into the profile's Claude home; returns one line per change."""
    home = login_home(name, 'claude', ident)
    if not home:
        return []
    os.makedirs(home, exist_ok=True)
    done = []
    for entry in unwired(name, ident):
        dst = os.path.join(home, entry)
        if os.path.lexists(dst):
            aside = dst + '.pre-profile'
            if os.path.lexists(aside):
                raise FileExistsError('%s already exists; move it before preparing %s' % (aside, name))
            os.rename(dst, aside)
            done.append('moved %s -> %s' % (dst, aside))
        os.symlink(_source(entry), dst)
        done.append('linked %s -> %s' % (dst, _source(entry)))
    return done


def doctor(name, ident=None, run=subprocess.run):
    """[(check, ok, detail)] for one profile; reads only, prints no secret. A profile with no declared home shares the
    default one, and its login there must still be one of the profile's accounts."""
    p = profiles(ident).get(name)
    if p is None:
        return [('profile', False, 'no profile %s in identity.local.json' % name)]
    rows = []
    for agent in LOGIN_ENV:
        home = login_home(name, agent, ident)
        shown = home or DEFAULT_HOME[agent]
        if agent == 'claude':
            env = {k: v for k, v in os.environ.items() if k != 'CLAUDE_CONFIG_DIR'}
            if home:
                env['CLAUDE_CONFIG_DIR'] = home
            try:
                r = run(['claude', 'auth', 'status'], capture_output=True, text=True, timeout=20, env=env)
                status = json.loads(r.stdout) if r.returncode == 0 else {}
            except (OSError, ValueError, subprocess.TimeoutExpired):
                status = {}
            email = (status.get('email') or '').lower()
            good = bool(status.get('loggedIn')) and (not p['emails'] or email in p['emails'])
            fix = ('sign in: CLAUDE_CONFIG_DIR=%s claude auth login' % home if home else
                   'the default home is signed in to another profile: add logins.claude for %s, then '
                   '`boundaries.py prepare %s` and sign in there' % (name, name))
            rows.append(('claude login', good, ('%s signed in to a %s account' % (shown, name)) if good else fix))
            if home:
                missing = unwired(name, ident)
                rows.append(('claude config', not missing, 'linked to ~/.claude' if not missing else
                             'missing %s: run `boundaries.py prepare %s`' % (', '.join(missing), name)))
        else:
            good = (Path(os.path.expanduser(shown)) / 'auth.json').exists()
            rows.append(('codex login', good, '%s signed in' % shown if good else
                         'sign in: CODEX_HOME=%s codex login' % shown))
    return rows


def _write_identity(raw, path=None):
    target = Path(path or os.environ.get('AGENT_IDENTITY_FILE') or IDENTITY)
    tmp = target.with_name(target.name + '.tmp')
    tmp.write_text(json.dumps(raw, indent=2) + '\n')
    os.replace(tmp, target)


def add(name, label, match, cls='personal', path=None):
    """A new profile in identity.local.json; refuses a bad name, an existing one or an empty match."""
    raw = identity(path)
    if not NAME.match(name or ''):
        raise ValueError('profile name must be lowercase letters, digits or dashes: %r' % name)
    if not match:
        raise ValueError('a new profile needs --match <git-origin substring>, else no repo resolves to it')
    if cls not in ('work', 'personal'):
        raise ValueError('class must be work or personal')
    current = raw.get('profiles') or {n: {k: v for k, v in p.items() if k in ('label', 'class', 'owner', 'match')}
                                      for n, p in profiles(raw).items()}
    if name in current:
        raise ValueError('profile %r already exists: use edit' % name)
    current[name] = {'label': label or name.title(), 'class': cls, 'match': [match]}
    raw['profiles'] = current
    _write_identity(raw, path)
    return current[name]


def edit(name, label=None, path=None, rename_space=None, spaces=None):
    """Rename a profile. A new label also renames the profile's space in Herdr (named by its label), where its
    Orchestrator and Reviewer tabs live. Returns the renamed spaces as (old, new)."""
    raw = identity(path)
    current = raw.get('profiles')
    if not isinstance(current, dict) or name not in current:
        raise ValueError('no profile %r in identity.local.json' % name)
    entry = current[name]
    old_label = profiles(raw)[name]['label']
    owner = profiles(raw)[name]['owner']
    if label is not None:
        label = label.strip()
        if not label or '\t' in label or '\n' in label:
            raise ValueError('label must be one line of text')
        entry['label'] = label
    _write_identity(raw, path)
    renamed = []
    if label and label != old_label:  # the profile's space is named by its label (bin/agent_roles.space_for)
        spaces = _herdr_spaces() if spaces is None else spaces
        rename_space = rename_space or _rename_space
        for s in spaces:
            if s.get('name') == old_label and not s.get('machine'):
                rename_space(s['id'], label)
                renamed.append((old_label, label))
    return renamed


def _herdr_spaces():
    try:
        p = subprocess.run(['herdr-app', 'ls'], capture_output=True, text=True, timeout=30)
        return json.loads(p.stdout or '{}').get('spaces', []) if p.returncode == 0 else []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def _rename_space(space_id, name):
    subprocess.run(['herdr-app', 'do', 'space.rename', json.dumps({'id': space_id, 'name': name})],
                   capture_output=True, text=True, timeout=30, check=True)


def _flag(rest, flag):
    return rest[rest.index(flag) + 1] if flag in rest and rest.index(flag) + 1 < len(rest) else None


def main(argv):
    if not argv or argv[0] in ('-h', '--help'):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == 'which':
        cwd = rest[rest.index('--cwd') + 1] if '--cwd' in rest else os.getcwd()
        name = profile_of(origin(cwd), cwd)
        p = profiles()[name]
        print('%s\t%s\t%s' % (name, p['label'], p['class']))
        return 0
    if cmd == 'add' and rest:
        try:
            add(rest[0], _flag(rest, '--label'), _flag(rest, '--match'), _flag(rest, '--class') or 'personal')
        except ValueError as exc:
            print('boundaries: %s' % exc, file=sys.stderr)
            return 2
        print('added %s: sign in with `boundaries.py env %s`, then run `boundaries.py doctor %s`' % ((rest[0],) * 3))
        return 0
    if cmd == 'edit' and rest:
        try:
            for old, new in edit(rest[0], _flag(rest, '--label')):
                print('renamed space %s -> %s' % (old, new))
        except (ValueError, subprocess.CalledProcessError) as exc:
            print('boundaries: %s' % exc, file=sys.stderr)
            return 2
        return 0
    if cmd == 'foreign-projects':
        cwd = rest[rest.index('--cwd') + 1] if '--cwd' in rest else os.getcwd()
        try:
            pairs = foreign_projects(profile_of(origin(cwd), cwd))
        except ValueError as exc:
            # Two profiles match this repo: fail closed, like the MCP rule. Every declared project is foreign until
            # identity.local.json says which profile the repo is.
            pairs = sorted({(c, '%s (%s)' % (n, exc)) for n, p in profiles().items() for c in p['cloudProjects']})
        for project, holder in pairs:
            print('%s\t%s' % (project, holder))
        return 0
    if cmd == 'env' and rest:
        agents = [rest[rest.index('--agent') + 1]] if '--agent' in rest else list(LOGIN_ENV)
        for agent in agents:
            for pair in login_env(rest[0], agent):
                print('export %s' % pair)
        return 0
    if cmd == 'list':
        for name, p in profiles().items():
            logins = ','.join('%s:%s' % kv for kv in p['logins'].items()) or 'default'
            print('%s\t%s\t%s%s\tmatch=%s\tlogins=%s' % (name, p['label'], p['class'], ' owner' if p['owner'] else '',
                                                        ','.join(p['match']) or '-', logins))
        return 0
    if cmd == 'prepare' and rest:
        for line in prepare(rest[0]) or ['%s: nothing to link' % rest[0]]:
            print(line)
        return 0
    if cmd == 'doctor' and rest:
        rows = doctor(rest[0])
        for check, ok, detail in rows:
            print('%s\t%s\t%s' % ('ok' if ok else 'MISSING', check, detail))
        return 0 if all(ok for _, ok, _ in rows) else 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
