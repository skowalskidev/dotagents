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
  which [--cwd DIR]        the profile of the repo at DIR (default: here), then its label and class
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
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

IDENTITY = Path.home() / '.agents' / 'identity.local.json'
LOGIN_ENV = {'claude': 'CLAUDE_CONFIG_DIR', 'codex': 'CODEX_HOME'}
DEFAULT_HOME = {'claude': '~/.claude', 'codex': '~/.codex'}
# The Claude config every home shares: a non-default CLAUDE_CONFIG_DIR starts with none of it, so an agent there would
# run without the rules, hooks and skills (seen 2026-12-13: ~/.claude-personal held only a May settings.json).
SHARED_CONFIG = ('CLAUDE.md', 'rules', 'settings.json', 'skills', 'plugins')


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
    try:
        r = subprocess.run(['git', '-C', str(cwd), 'remote', 'get-url', 'origin'], capture_output=True, text=True,
                           timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return r.stdout.strip() if r.returncode == 0 else ''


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
    Two profiles matching one repo is a data error: raise, never guess a billing account."""
    hits = matching(remote, path, ident)
    if len(hits) > 1:
        raise ValueError('profiles %s all match %s; give each repo exactly one profile' % (', '.join(hits),
                                                                                         remote or path))
    return hits[0] if hits else owner(ident)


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
