#!/usr/bin/env python3
"""connector_registry.py: the ONE loader for Simon's connector registry, plus the route resolver.

The registry is local data, never in ~/.agents. One root per boundary, declared in the identity
overlay (`connectorRoots` in identity.local.json), e.g. a work root under the work-projects folder
and a personal root under the personal-projects folder, plus an optional `common` root for
boundary-neutral, account-free tooling (a local container runtime's MCP gateway) that every session
of either boundary layers in. A common route holds no key, account or project list.
A profile (bin/boundaries.py: one per company or client, plus the owner's) may own a root of its own,
`connectorRoots.<profile>` with index.json boundary = the profile name. A session in that profile then
resolves that root plus common and never its class root, and no other session reaches it; a profile
without one keeps its class (work|personal) root. Each root holds:

  index.json         {"boundary", "match": [...]}: the root itself and the repos its shared routes reach
  projects/<p>.json  {"match": [...], "ignoreProjectInstructions"?, "monitor"?, "monitoringOnly"?, "installedBuilds"?}: one file per project
  <provider>.json    {"provider", "capabilities", "scope", "routes": [route, ...], "repoFiles"?}: one file per provider
  health.json        route outcomes, written only by `record` (state, kept apart from the records)

A provider's optional `repoFiles` lists repo-relative globs holding the repo's own setup for it
(a compose file, an exported MCP profile, a committed .mcp.json). `resolve` reports each one found in
the current checkout (committed) and in the main checkout (local only), so the registry says HOW a
provider works and the repo says WHAT this repo needs.

A route is a connector record (the fields references/connectors-setup.md documents) plus `id`,
optional `capabilities`, `alsoServes` (capabilities this route also answers, listed by `resolve` as a related route after the direct ones), `scope` (shared-account | per-project), `serves` (projects it is known to
serve) and optional `requires` ({"claudeAccount": <email or identity-overlay key>}).

A route's optional `quietWindow` ({"minutes": [start, end], "reason", "projects"?, "tools"?, "hosts"?,
"clis"?, "scripts"?}) names minutes of every hour, UTC, both inclusive, when the route must not be used: e.g. a
project's own monitor sweeps then and shares the provider's rate limit. `run` refuses with exit 75 inside
it (or sleeps it out with --wait), and hooks/work-resource-guard.sh denies the route's MCP tools through
`guard-facts` and network-capable shell invocations through `quiet-command`: calls naming one of
`hosts`, invoking one of `clis`, running one of the package `scripts`, or consuming the route's key variable. Proven offline text commands
pass, a local git commit and text it takes from an offline substitution included; unknown scripts and
every other substitution retain the check. `projects` limits it to sessions in those
projects; `tools` to those MCP tools.
No window, no change.

A route's `secret` is hybrid: `store: local` (the default) names a key file and variable names,
`store: vault` names a Supabase Vault secret, the local-key route that reads it (`via`), the
project and the variable the consumer expects. A provider's `storeOrder` ranks the two (local
first by default). The value is never in a record, and `run` hands it only to the child process.

Readers (connectors-provision.sh, work-resource-guard.sh, session-connectors.sh, agent_runtime.py,
health-pulse.py) all go through this module, so there is one parser and one boundary rule.

Usage:
  connector_registry.py roots                         list the configured roots and their state
  connector_registry.py manifest [--cwd DIR]          effective manifest for DIR (project + shared routes)
  connector_registry.py project NAME                  one project's manifest by name
  connector_registry.py guard-facts NAME [--cwd DIR]  boundaries, readOnly, gated for one connector name
  connector_registry.py cli-profile CLI [--cwd DIR]   the profile this project pins for a CLI
  connector_registry.py resolve CAPABILITY [--cwd DIR] [--claude-account EMAIL] [--json]
  connector_registry.py record PROVIDER ROUTE ok|fail [--reason TEXT] [--by WHO] [--cwd DIR]
  connector_registry.py run PROVIDER ROUTE [--cwd DIR] [--wait] -- CMD...   CMD with the route's key in its env;
                                                      exit 75 inside the route's quietWindow (--wait sleeps it out)
  connector_registry.py quiet-check MCP_TOOL [--cwd DIR]   exit 75 naming the resume minute while the MCP
                                                      tool's route is in its quietWindow, else exit 0
  connector_registry.py quiet-command [--cwd DIR] < CMD   exit 75 naming the resume minute while a shell
                                                      command reaches a route in its quietWindow (its hosts,
                                                      clis or key variable), else exit 0
  connector_registry.py list [--json]                 every provider, capability and route, per root
  connector_registry.py validate DIR                   exit 1 unless THIS engine reads every file in a candidate root
  connector_registry.py migrate --from DIR [--write] [--provider-map JSON]
  connector_registry.py check-migration --from DIR    every legacy manifest field is reachable here
"""
import argparse
import ast
import builtins
import contextlib
import datetime
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import boundaries  # noqa: E402  the one owner of which profile a repo belongs to

AGENT_HOME = Path(os.environ.get('AGENT_HOME', str(Path.home() / '.agents')))
BOUNDARIES = ('work', 'personal')
COMMON = 'common'  # the boundary-neutral root: account-free routes every session layers in
ROOT_KINDS = BOUNDARIES + (COMMON,)
COMMON_FORBIDS = ('secret', 'requires', 'serves', 'cli')  # anything tied to an account or a project
SCOPES = ('shared-account', 'per-project')
ROUTE_KEYS = ('id', 'capabilities', 'alsoServes', 'scope', 'serves', 'requires')  # registry-only route fields
INDEX = 'index.json'
HEALTH = 'health.json'
COOLDOWN_HOURS = 24  # a failed route is skipped for this long unless every other route fails
VAR_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')  # a secret.var entry is a variable NAME, never a value
STORES = ('local', 'vault')  # where a route's key lives: a local key file, or a Supabase Vault pointer
VIA = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.@-]+$')  # provider/route of the route that reads the vault
VAULT_API = os.environ.get('AGENT_VAULT_API', 'https://api.supabase.com/v1/projects/')
QUIET_NOW_ENV = 'AGENT_QUIET_NOW'  # an ISO time standing in for now: tests and dry checks of a window
QUIET_EXIT = 75  # EX_TEMPFAIL: retry later, the same code bin/local-capacity.py uses for "wait and resume"
QUIET_KEYS = ('minutes', 'reason', 'projects', 'tools', 'hosts', 'clis', 'scripts', '_comment')


class RegistryError(ValueError):
    pass


# ---------------------------------------------------------------------------- loading

def identity_file():
    return Path(os.environ.get('AGENT_IDENTITY_FILE', str(AGENT_HOME / 'identity.local.json')))


def read_identity():
    path = identity_file()
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        return {}


def expand(path):
    return Path(os.path.expanduser(str(path)))


def root_kinds(identity=None):
    """work, personal, common and every profile name the overlay declares: the keys a root may have."""
    identity = read_identity() if identity is None else identity
    return ROOT_KINDS + tuple(name for name in boundaries.profiles(identity) if name not in ROOT_KINDS)


def configured_roots(identity=None):
    """[(boundary, Path)] from AGENT_CONNECTOR_ROOTS ("work=/a,personal=/b") or the overlay. A key may be a
    profile name (a profile's own root); any other key is ignored."""
    identity = read_identity() if identity is None else identity
    raw = os.environ.get('AGENT_CONNECTOR_ROOTS')
    pairs = {}
    if raw is not None:
        for part in filter(None, raw.split(',')):
            key, _, value = part.partition('=')
            pairs[key.strip()] = value.strip()
    else:
        pairs = identity.get('connectorRoots') or {}
    kinds = root_kinds(identity)
    roots = []
    for boundary, value in pairs.items():
        if boundary not in kinds or not value:
            continue
        roots.append((boundary, expand(value)))
    return roots


def in_session(root, boundary):
    """Whether a root's routes are usable in a session of BOUNDARY: its own root, or the common root."""
    return root['boundary'] in (boundary, COMMON)


def load_root(boundary, path):
    """One root: its index, provider records and health. Unreadable files land in `errors`."""
    root = {'boundary': boundary, 'path': path, 'index': None, 'providers': {}, 'health': {},
            'projectPaths': {}, 'errors': []}
    index_path = path / INDEX
    try:
        index = json.loads(index_path.read_text())
    except FileNotFoundError:
        root['errors'].append(str(index_path) + ': missing')
        return root
    except (OSError, ValueError) as exc:
        root['errors'].append(str(index_path) + ': ' + str(exc))
        return root
    if index.get('boundary') != boundary:
        root['errors'].append(str(index_path) + ': boundary must be ' + boundary)
        return root
    if 'ignoreProjectInstructions' in index:
        raise RegistryError('ignoreProjectInstructions belongs only in a project connector manifest '
                            '(a project entry), not in ' + str(index_path))
    if 'projects' in index:
        root['errors'].append(str(index_path) + ': projects live in projects/<name>.json')
    index = {**index, 'projects': {}}
    root['index'] = index
    root['projectPaths'] = {}
    for file in sorted((path / 'projects').glob('*.json')):
        try:
            entry = json.loads(file.read_text())
            if not isinstance(entry, dict) or 'connectors' in entry or 'boundary' in entry:
                raise RegistryError('a project file holds match/ignoreProjectInstructions/monitor/monitoringOnly/installedBuilds only')
        except (OSError, ValueError) as exc:
            root['errors'].append(str(file) + ': ' + str(exc))
            continue
        if boundary == COMMON:
            root['errors'].append(str(file) + ': projects belong to a work or personal root, not common')
            continue
        index['projects'][file.stem] = entry
        root['projectPaths'][file.stem] = file
    for file in sorted(path.glob('*.json')):
        if file.name in (INDEX, HEALTH):
            continue
        try:
            record = json.loads(file.read_text())
            validate_provider(record, boundary, file)
        except (OSError, ValueError) as exc:
            root['errors'].append(str(file) + ': ' + str(exc))
            continue
        root['providers'][record['provider']] = record
    try:
        root['health'] = json.loads((path / HEALTH).read_text())
    except (OSError, ValueError):
        root['health'] = {}
    return root


def validate_provider(record, boundary, file):
    if not isinstance(record, dict) or not record.get('provider'):
        raise RegistryError('needs a "provider" name')
    if record.get('boundary', boundary) != boundary:
        raise RegistryError('boundary differs from its root (' + boundary + ')')
    if record.get('scope', 'per-project') not in SCOPES:
        raise RegistryError('scope must be one of ' + ', '.join(SCOPES))
    validate_repo_files(record.get('repoFiles'))
    hosts = record.get('dashboardHosts', [])
    if not isinstance(hosts, list) or any(not isinstance(host, str) or not re.fullmatch(
            r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', host) or '.' not in host for host in hosts):
        raise RegistryError('dashboardHosts must list exact lowercase hostnames, without URLs or wildcards')
    if boundary == COMMON and record.get('scope', 'shared-account') != 'shared-account':
        raise RegistryError('a common provider is shared-account: it reaches every repo of both boundaries')
    seen = set()
    for route in record.get('routes', []):
        if not route.get('id') or not route.get('name'):
            raise RegistryError('every route needs an "id" and a connector "name"')
        if route['id'] in seen:
            raise RegistryError('duplicate route id ' + route['id'])
        seen.add(route['id'])
        if route.get('boundary', boundary) != boundary:
            raise RegistryError('route ' + route['id'] + ' boundary differs from its root')
        if boundary == COMMON:
            held = [key for key in COMMON_FORBIDS if key in route]
            if held or route.get('scope', 'shared-account') != 'shared-account':
                raise RegistryError('common route ' + route['id'] + ' must be account-free and shared-account; '
                                    'move it to a work or personal root (holds ' + ', '.join(held or ['scope']) + ')')
            continue
        scope = route.get('scope', record.get('scope', 'per-project'))
        if scope not in SCOPES:
            raise RegistryError('route ' + route['id'] + ' has an unknown scope')
        if scope == 'per-project' and not route.get('serves'):
            raise RegistryError('per-project route ' + route['id'] + ' must list the projects it serves')
        also = route.get('alsoServes', [])
        if not isinstance(also, list) or not all(isinstance(item, str) and item.strip() for item in also):
            raise RegistryError('route ' + route['id'] + ' alsoServes must list capability names')
        validate_secret(route)
        validate_quiet_window(route)
        validate_read_recipe(record, route)
    order = record.get('storeOrder', list(STORES))
    if not isinstance(order, list) or sorted(order) != sorted(STORES):
        raise RegistryError('storeOrder must list ' + ' and '.join(STORES) + ' once each')


# An app-wide approve flag (codex-app `default_tools_approval_mode="approve"`) clears every app tool, writes
# included; the auto-mode classifier denies it, so a read never carries it.
APPROVE_ALL = re.compile(r'approval_mode\s*=\s*\\?["\']?approve\b')


def route_reads(record, route):
    """Whether ROUTE serves a read capability."""
    caps = route.get('capabilities') or record.get('capabilities') or []
    return any(cap.endswith('.read') or '.read.' in cap for cap in caps)


def validate_read_recipe(record, route):
    """A read route whose recipe approves every app tool carries a readRecipe without that flag."""
    read_recipe = route.get('readRecipe')
    if read_recipe is not None and (not isinstance(read_recipe, list)
                                    or not all(isinstance(step, str) for step in read_recipe)):
        raise RegistryError('route ' + route['id'] + ' readRecipe must be a list of strings')
    if any(APPROVE_ALL.search(step) for step in read_recipe or []):
        raise RegistryError('route ' + route['id'] + ' readRecipe approves every app tool; reads run without it')
    recipe = route.get('recipe') or []
    if route_reads(record, route) and any(APPROVE_ALL.search(str(step)) for step in recipe) and not read_recipe:
        raise RegistryError('route ' + route['id'] + ' serves reads with an approve-all recipe; add a readRecipe '
                            'without the flag (the classifier denies approve-all)')


def validate_repo_files(value):
    """`repoFiles`: repo-relative globs, never absolute and never leaving the repo."""
    if value is None:
        return
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise RegistryError('repoFiles must be a list of repo-relative globs')
    for item in value:
        if item.startswith(('/', '~')) or '..' in Path(item).parts:
            raise RegistryError('repoFiles entry ' + item + ' must stay inside the repo')


def validate_secret(route):
    """`secret` is local {path, var?} (the key file and the variable names in it) or a vault pointer
    {store: vault, via, project, name, env}. Both hold names and paths only, never a value."""
    if 'secret' not in route:
        return
    secret = route['secret']
    where = 'route ' + route['id'] + ' secret'
    if not isinstance(secret, dict) or secret.get('store', 'local') not in STORES:
        raise RegistryError(where + ' store must be one of ' + ', '.join(STORES))
    if secret.get('store') == 'vault':
        if not isinstance(secret.get('via'), str) or not VIA.match(secret['via']):
            raise RegistryError(where + ' needs "via": the provider/route that reads the vault')
        if not isinstance(secret.get('project'), str) or not secret['project'].strip():
            raise RegistryError(where + ' needs a vault "project" string')
        names, envs = as_list(secret.get('name')), as_list(secret.get('env'))
        if not names or not all(isinstance(n, str) and n.strip() for n in names):
            raise RegistryError(where + ' needs a vault "name" string (or a list of them)')
        if len(envs) != len(names) or not all(isinstance(e, str) and VAR_NAME.match(e) for e in envs):
            raise RegistryError(where + ' needs "env": one variable name the consumer reads per vault name')
        if 'path' in secret or 'var' in secret:
            raise RegistryError(where + ' is a vault pointer; a local path or var belongs on its own route')
        return
    if not isinstance(secret.get('path'), str) or not secret['path']:
        raise RegistryError(where + ' needs a "path" string')
    names = secret.get('var', [])
    names = [names] if isinstance(names, str) else names
    if not isinstance(names, list) or not all(isinstance(n, str) and VAR_NAME.match(n) for n in names):
        raise RegistryError(where + '.var must be variable names, never a value')


def validate_quiet_window(route):
    """`quietWindow` is {minutes: [start, end] (0-59, UTC, both inclusive; end < start wraps the hour),
    reason?, projects?, tools?}; it never covers the whole hour."""
    if 'quietWindow' not in route:
        return
    window = route['quietWindow']
    where = 'route ' + route['id'] + ' quietWindow'
    if not isinstance(window, dict):
        raise RegistryError(where + ' must be an object')
    unknown = sorted(set(window) - set(QUIET_KEYS))
    if unknown:
        raise RegistryError(where + ' has unknown keys: ' + ', '.join(unknown))
    minutes = window.get('minutes')
    if (not isinstance(minutes, list) or len(minutes) != 2
            or not all(type(m) is int and 0 <= m <= 59 for m in minutes)):
        raise RegistryError(where + '.minutes must be [start, end]: minutes of the hour 0-59, UTC, both inclusive')
    if (minutes[1] + 1) % 60 == minutes[0]:
        raise RegistryError(where + ' covers the whole hour, so the route could never run')
    if not isinstance(window.get('reason', ''), str):
        raise RegistryError(where + '.reason must be text')
    for key in ('projects', 'tools', 'hosts', 'clis', 'scripts'):
        values = window.get(key)
        if values is not None and not (isinstance(values, list) and values
                                       and all(isinstance(v, str) and v.strip() for v in values)):
            raise RegistryError(where + '.' + key + ' must be a non-empty list of names')


def as_list(value):
    return value if isinstance(value, list) else ([] if value is None else [value])


def vault_pairs(secret):
    """[(vault name, variable)] of a vault pointer; `name` and `env` are one string or equal lists."""
    return list(zip(as_list(secret['name']), as_list(secret['env'])))


def secret_location(route):
    """Where a route's key lives, or None. Never reads the file, the vault or a value.

    local: {store, path, var: [names]}; vault: {store, via, project, name, env}.
    """
    secret = route.get('secret')
    if not isinstance(secret, dict):
        return None
    if secret.get('store') == 'vault':
        return {key: secret[key] for key in ('store', 'via', 'project', 'name', 'env')}
    if not secret.get('path'):
        return None
    names = secret.get('var', [])
    return {'store': 'local', 'path': secret['path'], 'var': [names] if isinstance(names, str) else list(names)}


def store_rank(route, record):
    """0 for the provider's first store in `storeOrder` (local unless it says otherwise)."""
    store = (secret_location(route) or {}).get('store', 'local')
    return list(record.get('storeOrder', STORES)).index(store)


def validate_root(path):
    """Errors (empty = pass) this engine raises on a candidate root: staged copy before the live one."""
    path = expand(path)
    try:
        boundary = json.loads((path / INDEX).read_text()).get('boundary')
    except (OSError, ValueError) as exc:
        return [str(path / INDEX) + ': ' + str(exc)]
    kinds = root_kinds()
    if boundary not in kinds:
        return [str(path / INDEX) + ': boundary must be one of ' + ', '.join(kinds)]
    try:
        root = load_root(boundary, path)
    except RegistryError as exc:
        return [str(exc)]
    errors = list(root['errors'])
    others = [item for item in load_all() if item['boundary'] != boundary and item['path'] != path]
    errors += [message for *_, message in name_clashes([root] + others, only=root)]
    for provider, record in root['providers'].items():
        for route in record.get('routes', []):
            secret = secret_location(route)
            if secret and secret['store'] == 'vault' and vault_reader(root, secret) is None:
                errors.append(provider + '/' + route['id'] + ': vault pointer via ' + secret['via'] +
                              ' names no local-key route in this root')
    return errors


def load_all(identity=None):
    roots = [load_root(boundary, path) for boundary, path in configured_roots(identity)]
    drop_clashing_common_routes(roots)
    for root in roots:
        apply_home_settings(root)
    return roots


# The settings of a private project file that must read the same on every machine. The home machine's file owns them; they
# travel in its catalog with every config landing, worker start and home session start (Simon, 2026-12-24: the flag he had set
# once was missing on both workers for 17 days, so every worker there loaded the repository's instructions).
CARRIED_SETTINGS = ('ignoreProjectInstructions',)


def carried_settings(root):
    """{project: {match, <each carried setting it states>}} of one root."""
    return {name: {key: entry[key] for key in ('match',) + CARRIED_SETTINGS if key in entry}
            for name, entry in sorted(((root['index'] or {}).get('projects') or {}).items()) if entry.get('match')}


def apply_home_settings(root):
    """On another machine than home: the home value of each carried setting wins over this machine's own file, and a project
    with no file here is known by its home entry. `homeOverrides` names each project whose own file says otherwise."""
    if not root['index'] or root['boundary'] == COMMON:
        return
    doc = read_catalog(root['boundary'])
    if not isinstance(doc.get('projects'), dict) or doc.get('sourceHost') == socket.gethostname().split('.')[0]:
        return
    projects = root['index']['projects']
    for project, home in doc['projects'].items():
        # A local file under another name for the same repository is the same project, never a second match.
        name = project if project in projects else next(
            (own for own, entry in projects.items() if set(entry.get('match', [])) & set(home['match'])), project)
        if name not in projects:
            projects[name] = dict(home)
            root['projectPaths'][name] = catalog_path(root['boundary'])
            continue
        for key in CARRIED_SETTINGS:
            if projects[name].get(key, False) != home.get(key, False):
                root.setdefault('homeOverrides', []).append(name)
            projects[name].pop(key, None)
            if key in home:
                projects[name][key] = home[key]


def name_clashes(roots, only=None):
    """[(root, provider, route id, message)] for each common connector name a work, personal or profile
    root also declares: the guard could not tell which policy applies to that name."""
    common = [root for root in roots if root['boundary'] == COMMON]
    if not common or (only is not None and only['boundary'] != COMMON):
        return []
    bound = {route['name'] for root in roots if root['boundary'] != COMMON for route in flat_routes(root)}
    out = []
    for root in common if only is None else [only]:
        for route in flat_routes(root):
            if route['name'] in bound:
                out.append((root, route['provider'], route['route'],
                            str(root['path']) + ': common connector name ' + route['name'] +
                            ' is also declared in a work or personal root; the common route is ignored until one is renamed'))
    return out


def drop_clashing_common_routes(roots):
    """Fail closed on the ambiguous route only: the common route leaves the effective set, so its
    name keeps the boundary root's policy and every other route stays readable."""
    for root, provider, route_id, message in name_clashes(roots):
        record = root['providers'][provider]
        record['routes'] = [route for route in record['routes'] if route['id'] != route_id]
        root.setdefault('warnings', []).append(message)


def flat_routes(root):
    """Every route of a root as a connector record, with provider, boundary and scope filled in."""
    out = []
    for provider, record in root['providers'].items():
        for order, route in enumerate(record.get('routes', [])):
            item = {key: value for key, value in route.items() if key not in ('boundary',)}
            item['provider'] = provider
            item['route'] = route['id']
            item['boundary'] = root['boundary']
            default = 'shared-account' if root['boundary'] == COMMON else 'per-project'
            item['scope'] = route.get('scope', record.get('scope', default))
            item['capabilities'] = list(route.get('capabilities') or record.get('capabilities') or [provider])
            item['serves'] = list(route.get('serves', []))
            item['alsoServes'] = list(route.get('alsoServes') or [])
            item['_order'] = order
            item['_store'] = store_rank(route, record)
            item['_repoFiles'] = list(record.get('repoFiles') or [])
            out.append(item)
    return out


def provisioned_for(route, project):
    """Whether a route is part of a project's provisioned set (registered, guarded, launched).

    A shared-account route with an empty `serves` reaches every repo of its root; one that lists
    projects is provisioned only there, so a migration never registers a server somewhere new.
    The resolver still ranks every shared-account route as serving any project of the boundary.
    """
    if route['scope'] == 'shared-account':
        return not route['serves'] or project in route['serves']
    return bool(project) and project in route['serves']


def connector_view(route, project=None):
    """A route as the plain connector record the engines consume (registry bookkeeping removed),
    with the project's own `auth` text when the route keeps one per project."""
    view = {key: value for key, value in route.items() if not key.startswith('_')}
    if isinstance(view.get('auth'), dict) and 'byProject' in view['auth']:
        view['auth'] = route_auth(view, project)
    return view


# ---------------------------------------------------------------------------- project selection

def origin(cwd):
    result = subprocess.run(['git', '-C', str(cwd), 'remote', 'get-url', 'origin'],
                            capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ''


def session_profile(remote, identity, cwd='', roots=None):
    """(profile, boundary) of a session: the profile bin/boundaries.py resolves from the git origin (or the
    path), and the boundary whose roots it uses. The boundary is the profile's own name when it has a root
    of its own (in ROOTS, else in the overlay's connectorRoots), otherwise its class, work or personal.
    Two profiles matching one repo raise: never guess whose routes to hand out."""
    where = os.path.abspath(os.path.expanduser(str(cwd))) if cwd else ''  # as given, like `boundaries.py which`
    try:
        name = boundaries.profile_of(remote or '', where, identity)
    except ValueError as exc:
        raise RegistryError(str(exc))
    own = ({root['boundary'] for root in roots} if roots is not None
           else {boundary for boundary, _ in configured_roots(identity)})
    if name in own and name not in ROOT_KINDS:
        return name, name
    return name, boundaries.profiles(identity)[name]['class']


def session_boundary(remote, identity, cwd='', roots=None):
    return session_profile(remote, identity, cwd, roots)[1]


def select(cwd, remote=None, identity=None, roots=None, strict=True):
    """(project file | None, manifest, boundary) for a workspace.

    Projects match on the git remote first and on the path only when there is no remote; two
    matching projects fail. A root's shared-account routes layer under the project's routes when
    the root's `match` hits the remote or path, or the matched project lives in that root, and only
    when the root's boundary equals the session's (session_profile: a profile's own root, else its
    class root). A project route wins a name clash.
    """
    identity = read_identity() if identity is None else identity
    roots = load_all(identity) if roots is None else roots
    if strict:
        errors = [error for root in roots for error in root['errors']
                  if not error.endswith(': missing')]
        if errors:
            raise RegistryError('Unreadable connector registry file: ' + '; '.join(errors))
    remote = origin(cwd) if remote is None else remote
    where = str(Path(cwd).resolve())
    target = remote or where
    boundary = session_boundary(remote, identity, cwd, roots)
    matches = []
    for root in roots:
        if not root['index']:
            continue
        for name, entry in (root['index'].get('projects') or {}).items():
            if any(value and value in target for value in entry.get('match', [])):
                matches.append((root, name, entry))
    if len(matches) > 1:
        raise RegistryError('Multiple connector manifests match this project: ' +
                            ', '.join(root['boundary'] + '/' + name for root, name, _ in matches))
    for _, name, entry in matches:
        if 'ignoreProjectInstructions' in entry and not isinstance(entry['ignoreProjectInstructions'], bool):
            raise RegistryError('ignoreProjectInstructions must be a boolean in project ' + name)
    manifest, path, project_root, project = {}, None, None, None
    if matches:
        project_root, project, entry = matches[0]
        if project_root['boundary'] != boundary:
            raise RegistryError('Connector manifest and identity.local.json disagree about the project boundary')
        path = project_root['projectPaths'][project]
        manifest = {'project': project, 'boundary': project_root['boundary'],
                    **{key: value for key, value in entry.items()}}
        if project in project_root.get('homeOverrides', ()):
            manifest['homeOverride'] = True
    connectors, names, shared_from = [], set(), []
    if project_root is not None:
        for route in flat_routes(project_root):
            if route['scope'] == 'per-project' and provisioned_for(route, project) and route['name'] not in names:
                names.add(route['name'])
                connectors.append(connector_view(route, project))
    for root in sorted(roots, key=lambda item: item['boundary'] == COMMON):  # common layers last
        if not root['index'] or not in_session(root, boundary):
            continue
        hits = any(value and value in remote + where for value in root['index'].get('match', []))
        if not (hits or root is project_root or root['boundary'] == COMMON):
            continue
        layered = [route for route in flat_routes(root) if provisioned_for(route, project)]
        if not layered:
            continue
        shared_from.append(str(root['path']))
        for route in layered:
            if route['name'] not in names:
                names.add(route['name'])
                view = connector_view(route, project)
                if root['boundary'] == COMMON:  # consumers see it as this session's route
                    view.update(boundary=boundary, layer=COMMON)
                connectors.append(view)
    manifest['connectors'] = connectors
    if shared_from:
        manifest['sharedFrom'] = shared_from
    return path, manifest, boundary


def project_manifest(name, roots=None):
    """A project's manifest by name, for tools that take --project (health-pulse)."""
    roots = load_all() if roots is None else roots
    for root in roots:
        if root['index'] and name in (root['index'].get('projects') or {}):
            entry = root['index']['projects'][name]
            connectors = [connector_view(route, name) for route in flat_routes(root) if provisioned_for(route, name)]
            return {'project': name, 'boundary': root['boundary'], **entry, 'connectors': connectors}
    raise RegistryError('no connector project named ' + name)


def name_boundaries(name, roots=None):
    """Every boundary under which a connector name is declared, across all roots. A common name counts
    under every boundary: work, personal and each profile root."""
    roots = load_all() if roots is None else roots
    every = set(BOUNDARIES) | {root['boundary'] for root in roots if root['boundary'] != COMMON}
    found = set()
    for root in roots:
        if any(route['name'] == name for route in flat_routes(root)):
            found.update(every if root['boundary'] == COMMON else (root['boundary'],))
    return sorted(found)


def guard_facts(name, cwd, remote=None, roots=None, identity=None, tool=None, at=None):
    """What the boundary guard needs for one connector name: boundaries + this repo's write policy,
    plus `quiet`, the deny message while TOOL (mcp__<name>__<tool>) is inside its route's quietWindow,
    and `session`/`profile`, the boundary and profile of this repo (both '' when two profiles match it)."""
    identity = read_identity() if identity is None else identity
    roots = load_all(identity) if roots is None else roots
    remote = origin(cwd) if remote is None else remote
    facts = {'boundaries': name_boundaries(name, roots), 'readOnly': None, 'gated': None, 'quiet': '',
             'session': '', 'profile': ''}
    try:
        facts['profile'], facts['session'] = session_profile(remote, identity, cwd, roots)
    except RegistryError:
        pass
    if tool:
        facts['quiet'] = mcp_quiet('mcp__' + name + '__' + tool, cwd, remote=remote, roots=roots,
                                   identity=identity, at=at)
    try:
        _, manifest, boundary = select(cwd, remote=remote, identity=identity, roots=roots, strict=False)
    except RegistryError:
        return facts
    record = next((item for item in manifest.get('connectors', []) if item['name'] == name), None)
    if record is None:  # a same-boundary route for another project still carries its write policy
        record = next((connector_view(route) for root in roots if in_session(root, boundary)
                       for route in flat_routes(root) if route['name'] == name), None)
    if record is not None:
        facts['readOnly'] = record.get('readOnly')
        facts['gated'] = record.get('gated')
    return facts


def cli_profile(cli, cwd, remote=None, roots=None, identity=None):
    try:
        _, manifest, _ = select(cwd, remote=remote, identity=identity, roots=roots, strict=False)
    except RegistryError:
        return ''
    for item in manifest.get('connectors', []):
        if item.get('kind') == 'cli' and (item.get('cli') or {}).get('name') == cli:
            return (item.get('cli') or {}).get('profile') or ''
    return ''


# ---------------------------------------------------------------------------- resolver + health

def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def parse_time(value):
    try:
        stamp = datetime.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=datetime.timezone.utc)


def current_claude_account():
    """The email the Claude CLI is signed in as (account field only; no token is read)."""
    import quota_resume
    return quota_resume.login_address('')


def capability_matches(query, route, names=None):
    query = query.strip().lower()
    if query == route['provider'].lower():
        return True
    for capability in route['capabilities'] if names is None else names:
        capability = capability.lower()
        if capability == query or capability.startswith(query + '.'):
            return True
    return False


def related_match(query, route):
    """Whether the route is registered under another capability but declares it also answers QUERY."""
    return capability_matches(query, route, route.get('alsoServes') or [])


NOTE_LIMIT = 160
TOKENISH = re.compile(r'[A-Za-z0-9+/_=-]{32,}')
LIFETIME = re.compile(r'^(\d+)([mhd])$')


def clean_note(text):
    """One short line for a recorded note: whitespace collapsed, long token-like runs masked, capped."""
    text = TOKENISH.sub('[redacted]', ' '.join(str(text).split()))
    return text if len(text) <= NOTE_LIMIT else text[:NOTE_LIMIT - 1] + '...'


def expiry_stamp(at, expires='', lifetime=''):
    """The ISO time a human login lapses, from an absolute --expires or a --lifetime (30m, 8h, 7d) after AT."""
    if expires and lifetime:
        raise RegistryError('give --expires or --lifetime, not both')
    if lifetime:
        match = LIFETIME.match(lifetime.strip().lower())
        if not match or int(match.group(1)) < 1:
            raise RegistryError('--lifetime must look like 30m, 8h or 7d')
        unit = {'m': 'minutes', 'h': 'hours', 'd': 'days'}[match.group(2)]
        stop = at + datetime.timedelta(**{unit: int(match.group(1))})
    elif expires:
        stop = parse_time(expires)
        if stop is None:
            raise RegistryError('--expires must be an ISO time, e.g. 2026-11-20T21:25:00Z')
    else:
        return ''
    return stop.astimezone(datetime.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def success_line(last, at):
    """How the route last worked: date, sanitized note, and the recorded lapse; unknown is not never."""
    if not last:
        return 'never succeeded here'
    text = 'ok ' + last.get('at', '')[:10]
    if last.get('note'):
        text += ' (' + clean_note(last['note']) + ')'
    stop = parse_time(last.get('expiresAt', '')) if last.get('expiresAt') else None
    if stop is None:
        return text + '; lifetime unknown'
    return text + '; ' + ('EXPIRED ' if stop <= at else 'expires ') + last['expiresAt']


def health_state(entry, at):
    """ok | untested | half-open | open, from a route's last success and last failure."""
    success = parse_time((entry.get('lastSuccess') or {}).get('at', '')) if entry.get('lastSuccess') else None
    failure = parse_time((entry.get('lastFailure') or {}).get('at', '')) if entry.get('lastFailure') else None
    if failure and (not success or failure > success):
        hours = (at - failure).total_seconds() / 3600
        return 'open' if hours < COOLDOWN_HOURS else 'half-open'
    return 'ok' if success else 'untested'


def git_out(cwd, *args):
    result = subprocess.run(['git', '-C', str(cwd)] + list(args), capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ''


def repo_files(patterns, cwd):
    """The repo's own setup files for a provider: [{path, where}] with where `committed` (tracked in
    this checkout), `local` (present here, untracked) or `main checkout` (untracked, only in the main
    checkout, the home of gitignored per-machine files a fresh worktree lacks)."""
    if not patterns:
        return []
    top = git_out(cwd, 'rev-parse', '--show-toplevel')
    if not top:
        return []
    common = git_out(cwd, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    main = str(Path(common).parent) if common else top
    tracked = set(git_out(top, 'ls-files', '--', *patterns).splitlines())
    out, seen = [], set()
    for base, where in ((top, None), (main, 'main checkout')):
        if where and Path(main).resolve() == Path(top).resolve():
            continue
        for pattern in patterns:
            for file in sorted(Path(base).glob(pattern)):
                rel = str(file.relative_to(base))
                if rel in seen or not file.is_file():
                    continue
                if where and rel in tracked:
                    continue
                seen.add(rel)
                out.append({'path': str(file), 'where': where or ('committed' if rel in tracked else 'local')})
    return out


# The catalog is private metadata, never an executable manifest or credential replica.
CATALOG_VERSION = 1


def catalog_path(boundary):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', boundary):
        raise RegistryError('invalid catalog boundary')
    return identity_file().parent / 'state' / 'connector-catalog' / (boundary + '.json')


def catalog_auth(route):
    # Derive a note from known mechanisms; arbitrary auth text may contain account names or values.
    if route.get('secret'):
        return 'credential stays on source host; use the approved home read broker remotely'
    if route.get('enabledOnDemand'):
        return 'disabled until its existing human-only enablement and per-write approval'
    if route.get('requires'):
        return 'requires the declared account; verify active host identity'
    if route.get('kind') in {'codex-app', 'claude-connector', 'mcp-http'}:
        return 'existing hosted login; verify tools, identity and action on this host'
    return 'verify local installation and existing authentication before use'


def catalog_document(boundary, cwd, identity=None, roots=None, remote=None):
    identity = read_identity() if identity is None else identity
    roots = load_all(identity) if roots is None else roots
    selected = [root for root in roots if in_session(root, boundary)]
    routes = {}
    capabilities = set()
    for root in selected:
        if not root['index']:
            continue
        for route in flat_routes(root):
            key = route['provider'] + '/' + route['route']
            routes[key] = {'provider': route['provider'], 'route': route['route'],
                           'name': route['name'], 'kind': route.get('kind', ''),
                           'scope': route['scope'], 'environment': route.get('env', 'unspecified'),
                           'capabilities': route['capabilities'],
                           'alsoServes': route['alsoServes'], 'readOnly': route.get('readOnly'),
                           'gated': route.get('gated'), 'disabled': bool(route.get('enabledOnDemand')),
                           'authNote': catalog_auth(route)}
            capabilities.update(route['capabilities'] + route['alsoServes'])
    chains = {}
    account = current_claude_account()
    for capability in sorted(capabilities):
        ordered, _, _ = resolve(capability, cwd, identity=identity, roots=roots, remote=remote,
                                claude_account=account, _with_catalog=False, _with_repo_files=False)
        chains[capability] = [item['provider'] + '/' + item['route'] for item in ordered
                              if item['provider'] + '/' + item['route'] in routes]
    return {'version': CATALOG_VERSION, 'boundary': boundary,
            'sourceHost': socket.gethostname().split('.')[0],
            'routes': routes, 'capabilities': chains,
            'projects': next((carried_settings(root) for root in selected if root['boundary'] == boundary), {})}


def read_catalog(boundary):
    try:
        doc = json.loads(catalog_path(boundary).read_text())
        if (doc.get('version') == CATALOG_VERSION and doc.get('boundary') == boundary
                and isinstance(doc.get('routes'), dict) and isinstance(doc.get('capabilities'), dict)):
            return doc
    except (OSError, ValueError, TypeError):
        pass
    return {}


def connector_catalog(cwd, boundary=None, identity=None, roots=None, remote=None, persist=True):
    """Refresh on every consumption; a remote home snapshot never becomes a local credential route."""
    identity = read_identity() if identity is None else identity
    roots = load_all(identity) if roots is None else roots
    remote = origin(cwd) if remote is None else remote
    actual = session_boundary(remote, identity, cwd, roots)
    boundary = boundary or actual
    # Explicit boundary is internal to the verified worker dispatcher and home export operation.
    own = next((root for root in roots if root['boundary'] == boundary and root['index']), None)
    prior = read_catalog(boundary)
    if own:
        if boundary != actual:
            remote = next(iter(own['index'].get('match') or []), '')
        doc = catalog_document(boundary, cwd, identity, roots, remote)
        if prior and prior.get('sourceHost') != doc['sourceHost']:
            # Home owns the complete snapshot. Local route definitions remain visible as an overlay.
            merged = dict(prior, routes={**prior['routes'], **doc['routes']})  # `projects` stays the home's
            merged['capabilities'] = dict(prior['capabilities'])
            for cap, chain in doc['capabilities'].items():
                merged['capabilities'][cap] = list(dict.fromkeys(chain + merged['capabilities'].get(cap, [])))
            return merged
        if persist:
            path = catalog_path(boundary)
            if doc != prior:
                write_json(path, doc)
        return doc
    return prior


def refresh_changed_catalogs(cwd):
    """Event-driven refresh for registry edits from any checkout, with no watcher or network."""
    identity = read_identity()
    roots = load_all(identity)
    host = socket.gethostname().split('.')[0]
    for root in roots:
        if root['boundary'] == COMMON or not root['index']:
            continue
        prior = read_catalog(root['boundary'])
        if prior and prior['sourceHost'] != host:
            continue  # the home sync owns an imported snapshot; local definitions stay an overlay
        path = catalog_path(root['boundary'])
        stamp = path.stat().st_mtime_ns if path.exists() else 0
        sources = [file for layer in roots if in_session(layer, root['boundary'])
                   for file in layer['path'].rglob('*.json') if file.is_file()]
        ids = {route['provider'] + '/' + route['route'] for layer in roots if in_session(layer, root['boundary'])
               for route in flat_routes(layer)}
        if ids != set(prior.get('routes', {})) or any(file.stat().st_mtime_ns > stamp for file in sources):
            connector_catalog(cwd, boundary=root['boundary'], identity=identity, roots=roots)


def catalog_execution(item, capability, local_ids):
    if item.get('disabled'):
        return 'human-enabled only'
    if item['provider'] + '/' + item['route'] in local_ids:
        return 'local-declared (verify live action)'
    return 'home-broker (approved read template)' if is_read(capability) else 'home host (existing action approval required)'


def catalog_context(cwd, boundary=None, remote_target=False, identity=None, remote=None):
    identity = read_identity() if identity is None else identity
    doc = connector_catalog(cwd, boundary=boundary, identity=identity, remote=remote)
    if not doc.get('routes'):
        return ''
    local_ids = set() if remote_target else {
        route['provider'] + '/' + route['route'] for root in load_all(identity)
        if in_session(root, doc['boundary']) and root['index'] for route in flat_routes(root)}
    lines = ['CONNECTOR CATALOG (' + doc['boundary'] + ', source ' + doc['sourceHost'] + ')',
             'Private index: ' + str(catalog_path(doc['boundary'])) +
             '. Resolve the exact capability before use; this metadata grants no new access.',
             'Ordered capabilities:']
    for cap, chain in doc['capabilities'].items():
        lines.append(cap + ': ' + ' -> '.join(chain))
    lines.append('Routes (installation is not authenticated action capability):')
    for key, item in doc['routes'].items():
        cap = next((cap for cap in item['capabilities'] if is_read(cap)), item['capabilities'][0])
        lines.append(key + ' | ' + item['kind'] + ' | env=' + item['environment'] +
                     ' | readOnly=' + str(item['readOnly']) + ' | gated=' + str(item['gated']) +
                     ' | ' + catalog_execution(item, cap, local_ids)
                     + ' | ' + item['authNote'])
    lines.append('Remote: resolve locally first. Home-only reads use the existing task-approved data_broker.py '
                 'template pathway; sends require their existing exact action approval on the home host. '
                 'Never copy keys or treat a home route as locally authenticated. Record every route outcome.')
    return '\n'.join(lines)


def export_catalogs(cwd=None):
    """Only work metadata goes to keyless worker hosts; no personal catalog or credential field."""
    identity = read_identity()
    roots = load_all(identity)
    if not any(root['boundary'] == 'work' and root['index'] for root in roots):
        return []
    return [connector_catalog(cwd or str(AGENT_HOME), boundary='work', identity=identity, roots=roots)]


def import_catalogs(documents):
    # The home sync sends an allowlisted projection. Reject arbitrary manifest/credential fields.
    for doc in documents:
        if doc.get('version') != CATALOG_VERSION or doc.get('boundary') != 'work':
            raise RegistryError('only the work metadata catalog can be imported onto a worker host')
        allowed = {'provider', 'route', 'name', 'kind', 'scope', 'environment', 'capabilities', 'alsoServes',
                   'readOnly', 'gated', 'disabled', 'authNote'}
        if set(doc) - {'projects'} != {'version', 'boundary', 'sourceHost', 'routes', 'capabilities'} or any(
                set(item) - allowed for item in doc['routes'].values()):
            raise RegistryError('catalog contains fields outside the metadata projection')
        for name, item in doc.get('projects', {}).items():
            if set(item) - {'match', *CARRIED_SETTINGS} or not all(isinstance(item.get(key, False), bool) for key in CARRIED_SETTINGS):
                raise RegistryError('catalog holds more than the carried settings of project ' + name)
        write_json(catalog_path(doc['boundary']), doc)


def delivery_path():
    return identity_file().parent / 'state' / 'connector-catalog' / 'delivered.json'


def settings_digest(documents):
    """A new or changed route counts as well as a project's settings: 28 Dec 2026, a route added at home reached the servers only by luck."""
    settings = json.dumps([[doc['boundary'], doc.get('projects', {}), doc.get('routes', {}), doc.get('capabilities', {})] for doc in documents], sort_keys=True)
    return hashlib.sha256(settings.encode()).hexdigest()


def read_deliveries():
    try:
        rows = json.loads(delivery_path().read_text())
        return rows if isinstance(rows, dict) else {}
    except (OSError, ValueError):
        return {}


def record_delivery(machine, documents):
    """Which project settings a machine confirmed last. Only the digest is kept; a failed write costs one more send."""
    try:
        write_json(delivery_path(), {**read_deliveries(), machine: settings_digest(documents)})
    except OSError:
        pass


def catalog_resolved(capability, cwd, boundary, local, roots):
    doc = read_catalog(boundary)
    existing = {r['provider'] + '/' + r['route'] for r in local}
    # Outcome evidence is local metadata, even when an imported route has no local credentials.
    # Keep it in the existing boundary health file, never in the exported catalog or an auth record.
    health = {}
    own = next((root for root in roots if root['boundary'] == boundary), None)
    if own:
        try:
            data = json.loads((own['path'] / HEALTH).read_text())
            health = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            pass
    out = []
    chain = doc.get('capabilities', {}).get(capability, [])
    if not chain:
        chain = list(dict.fromkeys(key for cap, ids in doc.get('capabilities', {}).items()
                                   if cap == capability or cap.startswith(capability + '.') for key in ids))
    for key in chain:
        if key in existing or key not in doc.get('routes', {}):
            continue
        item = doc['routes'][key]
        execution = catalog_execution(item, capability, set())
        out.append({'provider': item['provider'], 'route': item['route'], 'name': item['name'],
                    'kind': item['kind'], 'scope': item['scope'], 'servesHere': False,
                    'state': 'catalog-only', 'blocker': 'human enablement required' if item['disabled'] else '',
                    'readOnly': item['readOnly'], 'gated': item['gated'], 'related': False,
                    'registeredUnder': [], 'lastSuccess': health.get(key, {}).get('lastSuccess'),
                    'lastFailure': health.get(key, {}).get('lastFailure'), 'recipe': None,
                    'secret': None, 'quietWindow': None, 'root': str(catalog_path(boundary)),
                    'layer': boundary, 'repoFiles': [], 'execution': execution,
                    'rank': len(local) + len(out) + 1})
    return out


def is_read(capability):
    """Whether a capability query asks for a read (`slack.read`, `db.read.rows`)."""
    parts = capability.lower().split('.')
    return 'read' in parts[1:]


def work_logins(identity, boundary):
    """The Claude accounts of a work boundary, empty for a personal one: a claude.ai connector on any of them may
    serve this session's work (references/connectors-setup.md § Official account connectors)."""
    try:
        profiles = boundaries.profiles(identity)
    except (ValueError, KeyError):
        return set()
    own = profiles.get(boundary)
    if own:
        return set(own['emails']) if own['class'] == 'work' else set()
    return {email for item in profiles.values() if boundary == 'work' and item['class'] == 'work' for email in item['emails']}


FRESH = '-fresh'  # the ladder step that restarts a claude.ai connector in a new process (bin/connector_fresh.py)


def with_fresh_steps(out, capability, identity, roots, boundary):
    """OUT with one fresh start per provider, right after its first claude.ai connector route that may be tried (two
    such routes restart into the same signed-in account). A dead connector sorts its own route last; its fresh start
    stays where that route stood."""
    import connector_fresh
    ordered, restarted = [], set()
    for item in out:
        key = item['_key']
        ordered.append((key + (0,), item))
        if item['kind'] != 'claude-connector' or item['blocker'] or item['provider'] in restarted:
            continue
        restarted.add(item['provider'])
        root = next(root for root in roots if str(root['path']) == item['root'])
        record = next((route for route in flat_routes(root) if (route['provider'], route['route']) ==
                       (item['provider'], item['route'])), None)
        entry = root['health'].get(item['provider'] + '/' + item['route'] + FRESH, {})
        state = health_state(entry, now_utc())
        recipe = (connector_fresh.read_step(item['provider'], item['route']) if is_read(capability) else
                  connector_fresh.send_command(item['provider'], record, connector_fresh.login_home(boundary)))
        step = dict(item, route=item['route'] + FRESH, kind='claude-fresh', state=state, recipe=recipe, secret=None,
                    lastSuccess=entry.get('lastSuccess'), lastFailure=entry.get('lastFailure'))
        proven = item['lastSuccess'] or entry.get('lastSuccess')
        fresh_key = key[:2] + (state == 'open', key[3], key[4], 0 if proven and state != 'open' else 1) + key[6:]
        ordered.append((fresh_key + (1,), step))
    ordered.sort(key=lambda pair: pair[0])
    return [item for _, item in ordered]


def resolve(capability, cwd, remote=None, identity=None, roots=None, claude_account=None, at=None, _with_catalog=True, _with_repo_files=True,
            fresh=False):
    """Routes for a capability inside the session boundary, in the order to try them.

    Order: available before needs-a-human-step, closed circuit before open, routes that serve this
    project (shared-account, listed in `serves`, or with a recorded success here) before the rest of
    the boundary, proven routes before untested ones, then the record's declared preference, then
    the most recent success. A route of the other boundary is never returned.
    """
    identity = read_identity() if identity is None else identity
    roots = load_all(identity) if roots is None else roots
    at = at or now_utc()
    remote = origin(cwd) if remote is None else remote
    try:
        _, manifest, boundary = select(cwd, remote=remote, identity=identity, roots=roots, strict=False)
    except RegistryError:
        manifest, boundary = {}, session_boundary(remote, identity, cwd, roots)
    project = manifest.get('project')
    layered = {item['name'] for item in manifest.get('connectors', [])}
    account = current_claude_account() if claude_account is None else claude_account
    logins = work_logins(identity, session_profile(remote, identity, cwd, roots)[0]) if account else set()

    def wants(route):
        named = (route.get('requires') or {}).get('claudeAccount', '')
        return (identity.get(named, '') if named and '@' not in named else named).lower()

    own_route = {route['provider'] for root in roots if in_session(root, boundary) for route in flat_routes(root)
                 if route.get('kind') == 'claude-connector' and account and wants(route) == account.lower()}
    out, found = [], {}
    for root in roots:
        if not in_session(root, boundary):
            continue
        for route in flat_routes(root):
            related = not capability_matches(capability, route)
            if related and not related_match(capability, route):
                continue
            if route['provider'] not in found:
                found[route['provider']] = repo_files(route['_repoFiles'], cwd) if _with_repo_files else []
            entry = root['health'].get(route['provider'] + '/' + route['route'], {})
            state = health_state(entry, at)
            success = entry.get('lastSuccess') or {}
            serves_here = (route['scope'] == 'shared-account' or route['name'] in layered
                           or (project and project in route['serves'])
                           or (project and success.get('project') == project))
            blocker = ''
            wanted = wants(route)
            # another work login's claude.ai connector: the account signed in now holds its own, unless it has its own route
            other_login = (route.get('kind') == 'claude-connector' and route['provider'] not in own_route
                           and account.lower() in logins and wanted in logins)
            if wanted and account and wanted != account.lower() and not other_login:
                blocker = 'needs the Claude CLI signed in as ' + wanted + ' (human step: /login)'
            elif route.get('enabledOnDemand'):
                blocker = 'on-demand pathway: enable it and get the per-write yes first'
            secret = secret_location(route)
            if not blocker and secret and secret['store'] == 'vault' and vault_reader(root, secret) is None:
                blocker = 'vault pointer via ' + secret['via'] + ' names no local-key route in this boundary'
            last_ok = parse_time(success.get('at', '')) if success else None
            out.append({
                'provider': route['provider'], 'route': route['route'], 'name': route['name'],
                'kind': route.get('kind', ''), 'scope': route['scope'], 'servesHere': bool(serves_here),
                'state': state, 'blocker': blocker, 'readOnly': route.get('readOnly'),
                'gated': route.get('gated'), 'related': related,
                'registeredUnder': list(route['capabilities']) if related else [], 'lastSuccess': entry.get('lastSuccess'),
                'lastFailure': entry.get('lastFailure'),
                'recipe': route.get('readRecipe') if is_read(capability) and route.get('readRecipe')
                else route.get('recipe'),
                'secret': secret, 'quietWindow': route.get('quietWindow'),
                'root': str(root['path']), 'layer': COMMON if root['boundary'] == COMMON else boundary,
                'repoFiles': found[route['provider']],
                '_key': (related, bool(blocker), state == 'open', not serves_here, route['_store'],
                         0 if state == 'ok' else 1, route['_order'],
                         -(last_ok.timestamp() if last_ok else 0), route['provider']),
            })
    out.sort(key=lambda item: item['_key'])
    if fresh:
        out = with_fresh_steps(out, capability, identity, roots, session_profile(remote, identity, cwd, roots)[0])
    for rank, item in enumerate(out, 1):
        item['rank'] = rank
        del item['_key']
    if _with_catalog:
        out.extend(catalog_resolved(capability, cwd, boundary, out, roots))
    return out, boundary, project


# ---------------------------------------------------------------------------- quiet windows

class QuietWindow(RegistryError):
    """A route's quietWindow is in effect; `resume` is the UTC time it ends."""

    def __init__(self, message, resume):
        super().__init__(message)
        self.resume = resume


def quiet_now():
    """Now, UTC, or the AGENT_QUIET_NOW stand-in (tests and dry checks)."""
    raw = os.environ.get(QUIET_NOW_ENV, '').strip()
    if raw:
        stamp = parse_time(raw)
        if stamp is None:
            raise RegistryError(QUIET_NOW_ENV + ' must be an ISO time, e.g. 2026-11-20T21:25:00Z')
        return stamp.astimezone(datetime.timezone.utc)
    return now_utc()


def window_label(window):
    start, end = window['minutes']
    return ':%02d-:%02d UTC' % (start, end)


def quiet_resume(window, at, project=None, tool=None):
    """The UTC time WINDOW ends when AT falls inside it and it applies to PROJECT and TOOL, else None."""
    if not window:
        return None
    if window.get('projects') and project not in window['projects']:
        return None
    if tool is not None and window.get('tools') and tool not in window['tools']:
        return None
    start, end = window['minutes']
    minute = at.minute
    inside = start <= minute <= end if start <= end else (minute >= start or minute <= end)
    if not inside:
        return None
    ahead = (end - minute) % 60 + 1
    return at.replace(second=0, microsecond=0) + datetime.timedelta(minutes=ahead)


def quiet_message(label, window, resume, at, hint='connector_registry.py run --wait sleeps it out.'):
    wait = max(1, int(round((resume - at).total_seconds() / 60.0)))
    reason = window.get('reason') or 'declared in the connector registry'
    return ('%s is in its quiet window %s (%s). Wait until :%02d UTC (about %d min), then run it; '
            'nothing ran. %s' % (label, window_label(window), reason, resume.minute, wait, hint))


def route_windows(root, route):
    """[(label, window)] a run of ROUTE honours: its own and, for a vault pointer, its reader's."""
    out = [(route.get('_label') or route['id'], route.get('quietWindow'))]
    secret = secret_location(route)
    if secret and secret['store'] == 'vault':
        reader = vault_reader(root, secret)
        if reader is not None:
            out.append((secret['via'] + ' (its vault reader)', reader.get('quietWindow')))
    return [(label, window) for label, window in out if window]


def quiet_block(windows, at, project=None):
    """(message, resume) for the first window in effect at AT, else None."""
    for label, window in windows:
        resume = quiet_resume(window, at, project)
        if resume is not None:
            return quiet_message(label, window, resume, at), resume
    return None


def quiet_wait_until(windows, at, project=None):
    """The time every window has ended, following back-to-back windows on a virtual clock."""
    for _ in range(len(windows) + 1):
        hit = quiet_block(windows, at, project)
        if hit is None:
            return at
        at = hit[1]
    return at


def mcp_quiet(tool_name, cwd, remote=None, roots=None, identity=None, at=None):
    """The deny message for an mcp__<server>__<tool> call while its route's window is in effect, else ''.

    The route is this project's connector named <server>, else a same-boundary route of that name
    (as guard_facts finds the write policy)."""
    if not tool_name.startswith('mcp__') or '__' not in tool_name[5:]:
        return ''
    server, tool = tool_name[5:].split('__', 1)
    roots = load_all(identity) if roots is None else roots
    try:
        _, manifest, boundary = select(cwd, remote=remote, identity=identity, roots=roots, strict=False)
    except RegistryError:
        return ''
    project = manifest.get('project')
    record = next((item for item in manifest.get('connectors', []) if item['name'] == server), None)
    if record is None:
        record = next((connector_view(route) for root in roots if in_session(root, boundary)
                       for route in flat_routes(root) if route['name'] == server), None)
    window = (record or {}).get('quietWindow')
    at = at or quiet_now()
    resume = quiet_resume(window, at, project, tool)
    if resume is None:
        return ''
    return quiet_message(tool_name + ' (route ' + record['provider'] + '/' + record['route'] + ')',
                         window, resume, at, hint='Do other work meanwhile; never reach the same data another way.')


OFFLINE_COMMANDS = {'rg', 'grep', 'cat', 'head', 'tail', 'wc', 'echo', 'printf', 'true', 'false', 'ls', 'pwd', 'cut', 'tr',
                    'date', 'sort'}
OFFLINE_GIT = {'diff', 'show', 'log', 'status', 'blame', 'grep', 'rev-parse', 'ls-files', 'add', 'commit'}
REGISTRY_READS = {'show', 'resolve', 'record'}  # they read or write the local registry files and reach nothing
# Programs that stay under the check but never run a file another part of the command wrote.
RUNS_NO_FILE = {'mkdir', 'rm', 'touch', 'chmod'}
SUBSTITUTED = 'SUBSTITUTED_TEXT'  # stands for the output of a substitution that reaches nothing
CLI_WORD = r'(?:^|[\s;&|(`$])(?:\S*/)?%s(?=\s|$)'


def offline_python(words):
    """Prove a small text-only Python -c program offline; unknown code keeps the quiet gate."""
    if len(words) != 3 or words[1] != '-c':
        return False
    try:
        tree = ast.parse(words[2])
    except SyntaxError:
        return False
    nodes = (ast.Module, ast.Expr, ast.Assign, ast.Name, ast.Load, ast.Store, ast.Constant,
             ast.Call, ast.Attribute, ast.keyword, ast.ImportFrom, ast.alias, ast.List, ast.Tuple,
             ast.Dict, ast.BinOp, ast.Add, ast.Subscript, ast.Slice, ast.For, ast.With, ast.withitem,
             ast.Assert, ast.Compare, ast.Eq, ast.NotEq, ast.In, ast.NotIn, ast.Gt, ast.GtE)
    assigned = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    safe_names = {'print', 'Path', 'str', 'len', 'open'}
    if assigned & (set(vars(builtins)) | safe_names):
        return False
    for node in ast.walk(tree):
        if not isinstance(node, nodes):
            return False
        if isinstance(node, ast.ImportFrom) and (node.module != 'pathlib' or
                any(alias.name != 'Path' or alias.asname for alias in node.names)):
            return False
        if isinstance(node, ast.Name) and node.id not in assigned | safe_names:
            return False
        if isinstance(node, ast.Attribute) and node.attr.startswith('__'):
            return False
        if isinstance(node, ast.Call):
            call = node.func
            if isinstance(call, ast.Name) and call.id in safe_names:
                continue
            if isinstance(call, ast.Attribute) and call.attr in {'read_text', 'write_text', 'replace', 'split', 'join',
                                                                 'read', 'write', 'count'}:
                continue
            return False
    return True


HEREDOC_START = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1")


def strip_data_heredocs(command):
    """(COMMAND without the heredoc bodies that are only data, True when a file edit was left out).

    Data: what `cat` writes, and Python on stdin that offline_python proves only edits files. Only a quoted
    delimiter, or a `cat` body with no command substitution, is literal; any other consumer (an interpreter, a
    shell) keeps its body, since that body is the code that runs.
    """
    lines, out, i, edited = command.split('\n'), [], 0, False
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        start = HEREDOC_START.search(line)
        if not start or (start.start() and line[start.start() - 1] == '<'):
            continue
        end = next((j for j in range(i, len(lines)) if lines[j].strip() == start[2]), None)
        if end is None:
            continue
        body = '\n'.join(lines[i:end])
        head = re.split(r'[;&|(]', line[:start.start()])[-1]
        consumer = head.split()
        while consumer and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', consumer[0]):
            consumer.pop(0)
        if not consumer:
            continue
        name = Path(consumer[0]).name
        if name == 'cat' and (start[1] or not any(mark in body for mark in ('$(', '`'))):
            out[-1] = line[:start.start()] + '<<.' + line[start.end():]  # a second pass must not pair it again
            i = end + 1
        elif (name in {'python', 'python3'} and start[1] and set(consumer[1:]) <= {'-', '-I'}
              and offline_python([name, '-c', body])):
            out[-1] = line[:start.start() - len(head)] + ' true ' + line[start.end():]
            i, edited = end + 1, True
    return '\n'.join(out), edited


def sed_executes(words):
    """True when a sed call can run a command: GNU's `e` command or `s///e` flag, or an unseen -f script."""
    for word in words[1:]:
        if word in {'-f', '--file'} or word.startswith('--file='):
            return True
        if re.search(r'(?:^|[;{}\n])\s*e(?:\s|;|$)', word) or re.search(r's(.).*?\1.*?\1[gpIiMm0-9]*e', word, re.S):
            return True
    return False


def registry_wait(words):
    """Prove one registry run --wait invocation, with only the observed timeout/loop prefixes."""
    words=list(words)
    if words[:1]==['do']:
        words=words[1:]
    if words and Path(words[0]).name=='timeout':
        if len(words)<3 or not re.fullmatch(r'[1-9][0-9]*(?:[smhd])?',words[1]):
            return False
        words=words[2:]
    if not words:
        return False
    if Path(words[0]).name in {'python','python3'}:
        words=words[1:]
    if len(words)<2 or Path(words[0]).name!='connector_registry.py' or words[1]!='run' or '--' not in words[2:]:
        return False
    prefix=words[2:words.index('--',2)]
    if (len(prefix)==3 and prefix.count('--wait')==1 and
            all(re.fullmatch(r'[A-Za-z0-9_.-]+',word) and not word.startswith('-')
                for word in prefix if word!='--wait')):
        return ('registry-wait', *(word for word in prefix if word!='--wait'))
    return False


def offline_substitutions(text):
    """TEXT with each `$(...)` that is proven offline replaced by a word, else None.

    From the inside out; one that holds a bracket or a backtick is not read."""
    while True:
        found = re.search(r'\$\(([^()`]*)\)', text)
        if not found:
            return None if '$(' in text else text
        if quiet_commands(found[1]):
            return None
        text = text[:found.start()] + SUBSTITUTED + text[found.end():]


def takes_text(words):
    """True when substituted text is only data to WORDS: a print, or a git commit (its message)."""
    return Path(words[0]).name in {'echo', 'printf'} or (Path(words[0]).name == 'git' and words[1:2] == ['commit'])


def unwrapped(words):
    """WORDS without a leading `timeout <time>` or `nice`, which only run what follows them."""
    while words:
        name = Path(words[0]).name
        if name == 'timeout' and len(words) > 2 and re.fullmatch(r'\d+[smhd]?', words[1]):
            words = words[2:]
        elif name == 'nice' and len(words) > 1:
            words = words[3:] if words[1] == '-n' else words[1:]
        else:
            break
    return words


def offline_filter(words):
    """True when an OFFLINE_COMMANDS call only reads and prints: `rg --pre` runs a program, `sort -o` writes a file."""
    name = Path(words[0]).name
    if name == 'rg':
        return not any(word.startswith('--pre') for word in words[1:])
    if name == 'sort':
        return not any(word.startswith(('--output', '--compress-program')) or re.match(r'-[A-Za-z]*o', word)
                       for word in words[1:])
    return name in OFFLINE_COMMANDS


def runs_no_file(words):
    """True when this call cannot execute what the command wrote: a syntax check, a file chore or a GitHub read."""
    name, rest = Path(words[0]).name, words[1:]
    return (name in RUNS_NO_FILE
            or ((name in {'bash', 'sh', 'zsh'} and rest[:1] == ['-n'] or name == 'node' and rest[:1] == ['--check'])
                and not any(word.startswith(('-', '+')) for word in rest[1:]))  # `--require` would run a file
            or (name in {'python', 'python3'} and [w for w in rest if w != '-I'][:2] == ['-m', 'py_compile'])
            or (name == 'gh' and rest[:1] in (['pr'], ['run'], ['issue']) and rest[1:2] in (['view'], ['list'], ['checks'])))


def writes_a_file(tokens):
    """True when an output or input redirection can carry one command's text to a file another runs."""
    for i, token in enumerate(tokens):
        if not token or not set(token) <= set('<>&|') or not set(token) & set('<>'):
            continue
        following = tokens[i + 1] if i + 1 < len(tokens) else ''
        if following == '/dev/null' or (token.endswith('&') and re.fullmatch(r'\d+|-', following)):
            continue
        return True
    return False


def quiet_commands(command, edited=False):
    """Return executable segments; substitutions or an unparsed shell retain conservative checking."""
    # A quoted delimiter proves the shell does not evaluate the Python text. Match the WHOLE command
    # so a suffix cannot borrow this exception; the AST proof rejects imports/calls that reach a network.
    heredoc = re.fullmatch(r"\s*(?:\S*/)?(python3?)\s+-\s*<<\s*(['\"])([A-Za-z_]\w*)\2\s*\n(.*?)\n\3\s*",
                           command, re.S)
    if heredoc and offline_python([heredoc[1], '-c', heredoc[4]]):
        return []
    # A notes or file write through `cat <<EOF` is data; every fallback below still returns the
    # ORIGINAL command, so a later `bash written.sh` sees the written text.
    text, left_out = strip_data_heredocs(command)
    edited = edited or left_out  # carried into the pass over the text without substitutions
    if '$(' in text:
        plain = offline_substitutions(text)
        left = [(command, None)] if plain is None else quiet_commands(plain, edited)
        # A command that is left and saw the text, or may run a file with it, is judged on the whole command.
        return [(command, None)] if any(kind is None or SUBSTITUTED in said for said, kind in left) else left
    if any(mark in text for mark in ('$(', '`', '<(', '>(', '/dev/tcp/', '/dev/udp/')):
        return [(command, None)]
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=';&|()<>\n')
        lexer.whitespace = ' \t\r'
        tokens = list(lexer)
    except ValueError:
        return [(command, None)]
    pipelines, segments, words = [], [], []
    pending_pipe = False
    for token in tokens + [';']:
        if token and all(char in ';&|()\n' for char in token):
            if not token.strip('\n') and pending_pipe and not words:
                continue
            if words:
                segments.append(words)
                words = []
            pending_pipe = token.strip('\n') in {'|', '|&'}
            if not pending_pipe:
                if segments:
                    pipelines.append(segments)
                segments = []
        else:
            words.append(token)
            pending_pipe = False
    assignments = []
    result = []
    runs_a_file = False
    for segments in pipelines:
        pipeline_text = ' | '.join(' '.join(words) for words in segments)
        for words in segments:
            while words and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', words[0]):
                assignments.append(words.pop(0))
            if not words:
                continue
            executable = Path(words[0]).name
            if any(SUBSTITUTED in word for word in words) and not takes_text(words):
                result.append((' '.join(assignments + [pipeline_text]), None))
                runs_a_file = True
                continue
            # Only the guarded invocation delegates its window check. Unknown pipeline consumers
            # keep the producer text, so a pipe cannot move a second service call outside the wait.
            guarded = registry_wait(words)
            offline_pipe = all(other is words or
                               (other and offline_filter(other))
                               for other in segments)
            if guarded and segments[0] is words and offline_pipe:
                result.append((' '.join(assignments+[pipeline_text]),guarded))
                continue
            if words[:1]==['do']:
                words=words[1:]
            words = unwrapped(words)
            executable = Path(words[0]).name if words else ''
            if executable=='cd' and len(words)==2 and not any(c in words[1] for c in '<>'):
                continue
            if words==['done']:
                continue
            if words and offline_filter(words):
                continue
            git_hook = any(word in {'--ext-diff', '--textconv'} for word in words[1:]) or any(
                assignment.startswith(('GIT_EXTERNAL_DIFF=', 'GIT_CONFIG', 'GIT_PAGER=', 'PAGER=', 'GIT_EDITOR=', 'EDITOR=', 'VISUAL='))
                for assignment in assignments)
            if executable == 'git' and len(words) > 1 and words[1] in OFFLINE_GIT and not git_hook:
                continue
            if executable == 'sed' and not sed_executes(words):
                continue
            if executable in {'python', 'python3'} and offline_python(words):
                continue
            call = words[1:] if executable in {'python', 'python3'} else words
            if len(call) > 1 and Path(call[0]).name == 'connector_registry.py' and (
                    call[1] in REGISTRY_READS or ('--help' in call[2:] and '--' not in call)):
                continue
            # A consumer can execute a producer's text (bash, xargs, node, etc.). Never discard that
            # marker merely because its producer is offline; entirely offline pipelines still pass.
            result.append((' '.join(assignments + [pipeline_text]), executable))
            if executable != 'for' and not (words and runs_no_file(words)):
                runs_a_file = True
    if runs_a_file and (edited or writes_a_file(tokens)):
        # Redirections can write an offline producer's text to a script a later command executes.
        # Without a shell dataflow proof, preserve the whole command when it has an unknown consumer.
        return [(command, None)]
    return result


def shell_strings(command):
    """What each `sh -c '...'` statement of COMMAND runs, judged as a command of its own.

    A whole command that is judged as typed hides the first word of such a string behind its quote, so this only adds
    to what is checked."""
    try:
        lexer = shlex.shlex(strip_data_heredocs(command)[0], posix=True, punctuation_chars=';&|()<>\n')
        lexer.whitespace = ' \t\r'
        tokens = list(lexer)
    except ValueError:
        return []
    found, words = [], []
    for token in tokens + [';']:
        if not (token and all(char in ';&|()\n' for char in token)):
            words.append(token)
            continue
        while words and (words[0] in {'do', 'then', 'else'} or re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', words[0])):
            words = words[1:]
        words = unwrapped(words)
        if len(words) > 2 and Path(words[0]).name in {'bash', 'sh', 'zsh'} and words[1] in {'-c', '-lc'}:
            found += quiet_commands(words[2])
        words = []
    return found


def command_marks(route):
    """[(kind, text)] a shell command names to reach ROUTE: its window's hosts and clis, its key variables."""
    window = route.get('quietWindow') or {}
    marks = [('host', h) for h in window.get('hosts') or []] + [('cli', c) for c in window.get('clis') or []]
    marks += [('script', s) for s in window.get('scripts') or []]
    secret = secret_location(route) or {}
    if secret.get('store') == 'local':  # the variable, never the file: one key file often serves many routes
        marks += [('key variable', v) for v in secret.get('var') or []]
    return marks


# A quiet window guards the PRODUCTION project, so a command aimed only at a local stack never reaches it.
LOCAL_TARGET = re.compile(r'(?:\blocalhost\b|\b127\.0\.0\.1\b|\b0\.0\.0\.0\b|\[::1\]|\bhost\.docker\.internal\b)')
# Each CLI's subcommands that act on the local stack by default; a remote flag sends any of them out.
LOCAL_CLI = {'supabase': {
    'subcommands': {('start',), ('stop',), ('status',), ('init',), ('help',), ('migration', 'new'),
                    ('migration', 'up'), ('functions', 'serve'), ('functions', 'new'), ('db', 'reset'),
                    ('db', 'diff'), ('db', 'lint'), ('db', 'start'), ('test', 'db')},
    'remote_flags': ('--linked', '--project-ref', '--project-id'),
    'value_flags': ('--workdir', '--network-id', '--profile', '--dns-resolver', '--output', '-o', '--output-format',
                    '--agent')}}


def cli_stays_local(cli, rest):
    """True when the CLI call whose arguments start REST acts only on the local stack (LOCAL_CLI)."""
    local = LOCAL_CLI.get(cli)
    if not local:
        return False
    plain = re.sub(r'(?:(?<=\s)\d ?)?[<>]+&? ?[^\s;&|()<>]*', ' ', rest)  # a redirection is no argument
    words = re.split(r'[;&|)\n]', plain, maxsplit=1)[0].split()
    if any(word.split('=')[0] in local['remote_flags'] for word in words):
        return False
    for i, word in enumerate(words):
        if word.split('=')[0] == '--db-url':
            value = word.partition('=')[2] or (words[i + 1] if i + 1 < len(words) else '')
            if not LOCAL_TARGET.search(value):
                return False
    path, value = [], False
    for word in words:
        if word.startswith('-'):
            if path:
                break
            value = word in local['value_flags']  # a global flag before the subcommand
        elif value:
            value = False
        else:
            path.append(word)
    return not path or '--local' in words or any(tuple(path[:len(sub)]) == sub for sub in local['subcommands'])


# `docker exec [options] CONTAINER` with nothing between it and the program.
IN_CONTAINER = re.compile(r'(?:^|[;&|({\n]|\b(?:do|then|else)\s)\s*(?:\S*/)?docker\s+exec'
                          r'(?:\s+(?:-[it]+|(?:-u|--user|-w|--workdir)[ =]\S+))*\s+(?!-)[^\s;&|<>]+$')


# One shell word or separator; a quoted string is one unit, so its `;` or newline separates nothing.
QUOTED = r"""'[^']*'|"(?:\\.|[^"\\])*\""""
# libpq connects by URI only with these two schemes; an app's own `name://` link is not a database.
REMOTE_DATABASE = re.compile(r'''postgres(?:ql)?://(?!(?:[^/\s"'@]*@)?(?:localhost|127\.0\.0\.1|\[::1\])'''
                             r'''(?::(?:\d+|\$\{?\w+\}?))?(?=[/"'\s?;)]|$))''')
REMOTE_HOST_FLAG = re.compile(r'''(?:^|\s)(?:-h|--host)(?:\s+|=)?(?!["']?(?:localhost|127\.0\.0\.1|::1)\b)["']?[A-Za-z0-9$]'''
                              r'''|(?:host|hostaddr|service)\s*=\s*(?!["']?(?:localhost|127\.0\.0\.1|::1)\b)''')
# What can move a loopback address or a session to another server.
REDIRECTS_PSQL = re.compile(r'PGHOSTADDR|PGSERVICE|\\c(?:onnect)?\s|\bssh\b[^\n;|&]*\s-\w*L|port-forward|sql[-_]proxy')


def call_words(rest):
    """The words of the call whose arguments start REST, quotes kept, up to the next separator; redirections left out."""
    rest = re.sub(r'\\\n', ' ', rest)
    words, word = [], ''
    for token in re.findall(QUOTED + r"""|\d?>&\d|\d?[<>]+|[;&|\n)]|\s|[^'"\s;&|<>)]+|.""", rest):
        if token in {';', '&', '|', '\n', ')'}:
            break
        if token.isspace() or re.fullmatch(r'\d?[<>]+|\d?>&\d', token):
            words.append(word)
            word = ''
            if re.fullmatch(r'\d?[<>]+', token):
                words.append('>')
        else:
            word += token
    words = [w for w in words + [word] if w]
    return [w for i, w in enumerate(words) if w != '>' and (not i or words[i - 1] != '>')]


def psql_names_loopback(command, rest):
    """True when the psql call whose arguments start REST names a loopback server itself and nothing can move it."""
    if REDIRECTS_PSQL.search(command):
        return False
    words, proven, i = call_words(rest), False, 0
    loopback = {'localhost', '127.0.0.1', '::1'}
    while i < len(words):
        word = words[i]
        flag, equals, value = word.partition('=')
        i += 1
        if re.fullmatch(r'-[AXtqbaeEHxwW1ln]+[cfovpUFRP]', word):  # `-Atc`: the last letter takes the next word
            flag, equals = '-' + word[-1], ''
        text_flag = flag in {'-f', '--file', '-c', '--command', '-o', '--output', '-v', '--set', '--variable',
                             '-p', '--port', '-U', '--username', '-F', '-R', '-P'}
        if text_flag:  # one quoted or plain word that never names the server
            if not equals:
                value, i = words[i] if i < len(words) else '', i + 1
            if (re.search(r"""(?<!\\)[$`]""", re.sub(QUOTED, '', value)) or REMOTE_DATABASE.search(value)
                    or REMOTE_HOST_FLAG.search(value)):
                return False
            continue
        if flag in {'-h', '--host'} or re.match(r'-h.', word):
            if flag in {'-h', '--host'} and not equals:
                value, i = words[i] if i < len(words) else '', i + 1
            elif not equals:
                value = word[2:]
            if value.strip('"\'') not in loopback:
                return False
            proven = True
            continue
        if re.fullmatch(r'-[AXtqbaeEHxwW1ln]+|--[a-z-]+', word):
            continue
        if flag in {'-d', '--dbname'}:
            if not equals:
                value, i = words[i] if i < len(words) else '', i + 1
            word = value
        elif word.startswith('-'):
            return False
        word = word.strip('"\'')
        if re.match(r'postgres(?:ql)?://', word):
            if re.search(r'[$`]', word) or REMOTE_DATABASE.search(word) or re.search(r'host\w*=|service=', word):
                return False
            proven = True
        elif not re.fullmatch(r'[A-Za-z0-9_.-]+', word):
            return False
    return proven


def without_local_psql(command):
    """COMMAND with each psql proven to stay on this machine renamed: in a local container against its own database,
    or naming a loopback server itself.

    Judged on the command as typed, its quotes included. A host, a URL, a service or a value that cannot be read here
    makes it a possible production read, and it stays."""
    elsewhere = re.compile(r'(?:^|\s)(?:-\w*h|--host)|host\w*\s*=|service\s*=|://')
    containers = not re.search(r'DOCKER_(?:HOST|CONTEXT)|docker\s+context', command)

    def in_container(match):
        args = re.sub(QUOTED, lambda q: q[0] if elsewhere.search(q[0]) or (q[0][0] == '"' and re.search(r'[$`]', q[0]))
                      else "''", command[match.end():])
        args = re.split(r'[;&|\n]', args, maxsplit=1)[0]
        args = re.sub(r'\d?[<>]+\s*(?:"[^"]*"|\S+)', ' ', args)
        if '"$@"' in args and ('://' not in command or not (
                REMOTE_DATABASE.search(command) or REMOTE_HOST_FLAG.search(command)
                or re.search(r'\$\{?\w*(?:DATABASE|POSTGRES|PGRO|PG_)\w*', command))):
            args = args.replace('"$@"', '')
        return (containers and bool(IN_CONTAINER.search(command[:match.start()]))
                and not elsewhere.search(args) and not re.search(r'[$`]', args))

    def local(match):
        return in_container(match) or psql_names_loopback(command, command[match.end():])

    return re.sub(CLI_WORD % 'psql', lambda m: m[0].replace('psql', 'local-sql') if local(m) else m[0], command)


# A folder that shares the program's name, as an argument of a program that only takes paths and prints none of them
# (24 Dec 2026: `git add supabase ...` was refused as a call to the service in three commits of one day).
PATH_ONLY = re.compile(r'(?:^|[;&|(\n])\s*(?:git(?:\s+-C\s+[\w./~-]+)?\s+(?:add|commit|mv|rm|restore)|cd|mkdir|cp|mv|rm)\s(?:[^;&|\n`$<>()]|\$\w+)*')


# What follows `--` of a git read is a path, also inside `bash -c '...'`.
GIT_PATHS = re.compile(r"""((?:^|[;&|(\n]|\b(?:bash|sh)\s+-l?c\s+['"])\s*(?:(?:timeout|nice)\s+(?:-n\s*)?\d+[smh]?\s+)?"""
                       r"""git(?:\s+-C\s+[\w./~-]+)?\s+(?:grep|log|diff|show|ls-files)\s"""
                       r"""(?:'[^'\n]*'|"[^"$`\n]*"|\$\w+|[^;&|\n`$<>()'"])*?\s--)((?:[ \t]+(?:'[^'\n]*'|[\w./:!*^-]+))+)""")
JS_IMPORT = re.compile(r'\bimport\s*\{[^{}]*\}\s*from\b')


def without_paths(cli, text):
    """TEXT with CLI blanked where it can only be a path or an imported name."""
    bare = r'(?<=[\s{,])%s(?=[\s,}]|$)' % re.escape(cli)
    text = JS_IMPORT.sub(lambda m: re.sub(bare, 'a-name', m[0]), text)
    text = GIT_PATHS.sub(lambda m: m[1] + re.sub(r"'[^']*'|" + bare, lambda w: w[0] if w[0][0] == "'" else 'a-folder', m[2]),
                         text)
    return PATH_ONLY.sub(lambda m: re.sub(r'(?<=\s)%s(?=\s|$)' % re.escape(cli), 'a-folder', m[0]), text)


def names_host(host, text):
    """True when TEXT names HOST or a host below it; a longer name that only starts the same (.co, .com) is another host."""
    return bool(re.search(re.escape(host) + r'(?!\.?[A-Za-z0-9-])', text))


def key_consumed(var, candidate, hosts):
    """True when a statement of CANDIDATE hands VAR to a process that is not aimed only at a local stack.

    Consumption is an expansion ($VAR), an assignment (VAR=) or an environment read in inline code
    (process.env.VAR, os.environ['VAR'], Deno.env.get('VAR')); a bare name is text.
    """
    name = re.escape(var)
    used = re.compile(r'\$\{?%s\b|(?:^|[\s(])%s=|env[A-Za-z]*\W{0,3}(?:get\W{1,3})?%s\b' % (name, name, name))
    for statement in re.split(r';|&&|\|\||\n', candidate):
        if not used.search(statement):
            continue
        if LOCAL_TARGET.search(statement) and not any(names_host(host, statement) for host in hosts):
            continue
        return True
    return False


# A package manager running one script by its whole name; `run` may be left out except with npm, whose own words it would be.
PACKAGE_SCRIPT = (r'(?:^|[\s/;&|(])(?:npm\s+(?:-\S+\s+|--prefix\s+\S+\s+)*(?:run|run-script)|(?:pnpm|yarn|bun)(?:\s+-\S+)*(?:\s+run)?)'
                  r'(?:\s+-\S+)*\s+%s(?=$|[\s;&|)])')


def mark_reaches(kind, text, candidate, hosts):
    """True when CANDIDATE reaches a route through one of its command marks (host, CLI or key variable)."""
    if not text:
        return False
    if kind == 'cli':
        candidate = without_paths(text, candidate)
        return any(not cli_stays_local(text, candidate[match.end():])
                   for match in re.finditer(CLI_WORD % re.escape(text), candidate))
    if kind == 'script':  # `npm run local:up` reads production through a file nobody sees in the command
        return bool(re.search(PACKAGE_SCRIPT % re.escape(text), re.sub(r' : ', ':', candidate)))
    if kind == 'key variable':
        return key_consumed(text, candidate, hosts)
    return names_host(text, candidate)


def way_on(route):
    """One line naming the shortest allowed way, so nobody tries variants."""
    real = ('`python3 ~/.agents/bin/connector_registry.py run --wait %s %s -- <command>` as its own command'
            % (route['provider'], route['route'])
            if secret_location(route) else 'the same command after that minute')
    return ('Allowed way: for the real call, %s; for a local stack, write the target out (`psql -h 127.0.0.1`, '
            '`docker exec <container> psql`, `supabase ... --local`); for text only, the Edit tool. '
            'Never reach the same data another way.' % real)


def command_quiet(command, cwd, remote=None, roots=None, identity=None, at=None):
    """The deny message for a shell COMMAND that reaches a route inside its quietWindow, else ''.

    The routes are this session's boundary's (the project's own and same-boundary shared ones). A
    A proved `connector_registry.py run --wait` call for this exact route delegates to `run`;
    other service calls and unknown consumers keep the quiet-window check.
    """
    if not command:
        return ''
    masked = without_local_psql(command)
    commands = quiet_commands(masked) + shell_strings(masked)
    if not commands:
        return ''
    roots = load_all(identity) if roots is None else roots
    try:
        _, manifest, boundary = select(cwd, remote=remote, identity=identity, roots=roots, strict=False)
    except RegistryError:
        return ''
    project = manifest.get('project')
    at = at or quiet_now()
    for root in roots:
        if not in_session(root, boundary):
            continue
        for route in flat_routes(root):
            window = route.get('quietWindow')
            resume = quiet_resume(window, at, project)
            if resume is None:
                continue
            hosts = window.get('hosts') or []
            for kind, text in command_marks(route):
                hit = any(mark_reaches(kind, text, candidate, hosts) for candidate, wrapper in commands
                          if wrapper != ('registry-wait',route['provider'],route['route']))
                if hit:
                    return quiet_message('This command reaches %s (its %s %s)' % (
                        route.get('_label') or route['id'], kind, text), window, resume, at, hint=way_on(route))
    return ''


# ---------------------------------------------------------------------------- key loading (run)

def vault_reader(root, secret):
    """The local-key route a vault pointer reads through, from the same root, or None."""
    provider, _, route_id = secret['via'].partition('/')
    record = root['providers'].get(provider) or {}
    route = next((item for item in record.get('routes', []) if item['id'] == route_id), None)
    location = secret_location(route) if route else None
    return route if location and location['store'] == 'local' and location['var'] else None


def read_env_file(path, names):
    """{name: value} for the named KEY=VALUE lines of a key file. Values stay in memory only."""
    values = {}
    for line in expand(path).read_text().splitlines():
        line = line.strip()
        if line.startswith('export '):
            line = line[len('export '):].lstrip()
        key, sep, value = line.partition('=')
        if sep and key.strip() in names:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
                value = value[1:-1]
            values[key.strip()] = value.strip()
    missing = [name for name in names if not values.get(name)]
    if missing:
        raise RegistryError('key file ' + str(path) + ' has no value for ' + ', '.join(missing))
    return values


def sql_literal(text):
    return "'" + text.replace("'", "''") + "'"


def read_vault(secret, token, opener=None):
    """{variable: value} for a vault pointer, through the Supabase management API query endpoint.
    Raises with the status only: neither the token nor a value ever reaches an error message."""
    pairs = vault_pairs(secret)
    label = ', '.join(json.dumps(name) for name, _ in pairs)
    query = ('select name, decrypted_secret from vault.decrypted_secrets where name in (' +
             ', '.join(sql_literal(name) for name, _ in pairs) + ')')
    import urllib.error  # only here: it loads ssl, over half of what a hook waited for this module on every command (2026-12-26)
    import urllib.request
    request = urllib.request.Request(
        VAULT_API + secret['project'] + '/database/query', method='POST',
        data=json.dumps({'query': query}).encode(),
        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
    try:
        with (opener or urllib.request.urlopen)(request, timeout=30) as response:
            rows = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise RegistryError('vault read for ' + label + ' failed: HTTP ' + str(exc.code)) from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RegistryError('vault read for ' + label + ' failed: ' + type(exc).__name__) from None
    # A stored value ending in a newline breaks the child's HTTP header, and its error can echo the key.
    found = {row.get('name'): row['decrypted_secret'].strip() for row in rows
             if isinstance(row, dict) and isinstance(row.get('decrypted_secret'), str)} \
        if isinstance(rows, list) else {}
    missing = [name for name, _ in pairs if not isinstance(found.get(name), str) or not found[name]]
    if missing:
        raise RegistryError('no Vault secret named ' + ', '.join(json.dumps(n) for n in missing) +
                            ' in project ' + secret['project'])
    return {env: found[name] for name, env in pairs}


def locate(provider, route_id, cwd, remote=None, identity=None):
    """(root, route record, session project) of PROVIDER/ROUTE_ID in the session boundary for CWD."""
    identity = read_identity() if identity is None else identity
    roots = load_all(identity)
    remote = origin(cwd) if remote is None else remote
    project = None
    try:
        _, manifest, boundary = select(cwd, remote=remote, identity=identity, roots=roots, strict=False)
        project = manifest.get('project')
    except RegistryError:
        boundary = session_boundary(remote, identity, cwd, roots)
    root = next((item for item in roots if in_session(item, boundary) and provider in item['providers']), None)
    if root is None:
        raise RegistryError('no ' + boundary + ' provider named ' + provider)
    route = next((item for item in root['providers'][provider].get('routes', []) if item['id'] == route_id), None)
    if route is None:
        raise RegistryError('provider ' + provider + ' has no route ' + route_id + ' in the ' + boundary +
                            ' boundary resolved from ' + str(cwd) + '; run from the project checkout or pass --cwd')
    return root, {**route, '_label': provider + '/' + route_id}, project


def route_env(provider, route_id, cwd, remote=None, identity=None, opener=None, located=None):
    """{variable: value} a route's consumer needs, from its key file or its vault pointer."""
    root, route, _ = located or locate(provider, route_id, cwd, remote=remote, identity=identity)
    secret = secret_location(route)
    if secret is None:
        raise RegistryError('route ' + provider + '/' + route_id + ' declares no key')
    if secret['store'] == 'local':
        if not secret['var']:
            raise RegistryError('route ' + provider + '/' + route_id + ' names a key file but no variable; '
                                'pass its path to the tool instead')
        return read_env_file(secret['path'], secret['var'])
    reader = vault_reader(root, secret)
    if reader is None:
        raise RegistryError('vault pointer via ' + secret['via'] + ' names no local-key route in this boundary')
    location = secret_location(reader)
    token = read_env_file(location['path'], location['var'][:1])[location['var'][0]]
    return read_vault(secret, token, opener=opener)


def run_with_key(provider, route_id, command, cwd, opener=None, wait=False, sleep=None):
    """Run COMMAND with the route's key in its environment; return its exit code. Prints no value.

    Inside the route's quietWindow (or its vault reader's) it raises QuietWindow before any key is
    read; with WAIT it sleeps until every window has ended, then runs."""
    if not command:
        raise RegistryError('run needs a command after --')
    located = locate(provider, route_id, cwd)
    root, route, project = located
    windows = route_windows(root, route)
    at = quiet_now()
    hit = quiet_block(windows, at, project)
    if hit is not None:
        if not wait:
            raise QuietWindow(*hit)
        until = quiet_wait_until(windows, at, project)
        print('connector registry: ' + hit[0].split(' Wait until')[0] + ' Waiting until :%02d UTC.' % until.minute,
              file=sys.stderr)
        (sleep or time.sleep)(max(0.0, (until - at).total_seconds()))
    env = {**os.environ, **route_env(provider, route_id, cwd, opener=opener, located=located)}
    return subprocess.run(command, env=env, cwd=str(cwd)).returncode


def route_words(words):
    """['record', PROVIDER, ROUTE, ...] from any way resolve's line names a route: `provider route`,
    `provider provider/route` or `provider/route`. Other commands come back unchanged."""
    words = list(words)
    if len(words) > 1 and words[0] in ('record', 'run'):
        if '/' in words[1]:
            words[1:2] = words[1].split('/', 1)
        elif len(words) > 2 and words[2].startswith(words[1] + '/'):
            words[2] = words[2][len(words[1]) + 1:]
    return words


def declared_route(root, provider, name):
    """The id ROOT records NAME under: a route id, its connector name when only one route has it, or the fresh start of
    a claude.ai connector route. '' when none."""
    routes = root['providers'][provider].get('routes', [])
    name = name[len(provider) + 1:] if name.startswith(provider + '/') else name
    base = name[:-len(FRESH)] if name.endswith(FRESH) else None
    for route in routes:
        if route['id'] == name or route['id'] == base and route.get('kind') == 'claude-connector':
            return name
    named = [route['id'] for route in routes if route.get('name') == name]
    return named[0] if len(named) == 1 else ''


def record(provider, route_id, outcome, cwd, reason='', by='', remote=None, identity=None, at=None,
           expires='', lifetime=''):
    """Write a route's outcome to its root's health.json (locked, atomic). Same boundary only."""
    identity = read_identity() if identity is None else identity
    roots = load_all(identity)
    remote = origin(cwd) if remote is None else remote
    try:
        _, manifest, boundary = select(cwd, remote=remote, identity=identity, roots=roots, strict=False)
    except RegistryError:
        manifest, boundary = {}, session_boundary(remote, identity, cwd, roots)
    root = next((item for item in roots if in_session(item, boundary)
                 and provider in item['providers']), None)
    local = declared_route(root, provider, route_id) if root is not None else ''
    route_id = local or (route_id[len(provider) + 1:] if route_id.startswith(provider + '/') else route_id)
    if not local:
        # A route resolve exposes from the same-boundary catalog can record its observed outcome.
        # This does not install it, provide a recipe/key, or change its catalog-only execution state.
        doc = read_catalog(boundary)
        key = provider + '/' + route_id
        item = doc.get('routes', {}).get(key, {})
        exposed = any(key in chain for chain in doc.get('capabilities', {}).values())
        if not (exposed and item.get('provider') == provider and item.get('route') == route_id):
            if root is None:
                raise RegistryError('no ' + boundary + ' provider named ' + provider)
            raise RegistryError('provider ' + provider + ' has no route ' + route_id)
        root = next((candidate for candidate in roots if candidate['boundary'] == boundary), None)
        if root is None:
            raise RegistryError('no configured ' + boundary + ' root for route outcome metadata')
    if outcome not in ('ok', 'fail'):
        raise RegistryError('outcome must be ok or fail')
    if (expires or lifetime) and outcome != 'ok':
        raise RegistryError('--expires and --lifetime record how long a success lasts; use them with ok')
    stamp = (at or now_utc()).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    stop = expiry_stamp(at or now_utc(), expires, lifetime)
    note = {'at': stamp, 'by': by or 'agent',
            'project': manifest.get('project') or ''}
    if outcome == 'fail':
        note['reason'] = reason or 'unspecified'
    elif reason:
        note['note'] = clean_note(reason)
    if stop:
        note['expiresAt'] = stop
    path = root['path'] / HEALTH
    with locked(path):
        try:
            health = json.loads(path.read_text())
        except (OSError, ValueError):
            health = {}
        entry = health.setdefault(provider + '/' + route_id, {})
        entry['lastSuccess' if outcome == 'ok' else 'lastFailure'] = note
        write_json(path, health)
    return note


@contextlib.contextmanager
def locked(path):
    import fcntl
    lock = os.fdopen(os.open(str(path.parent / ('.' + path.name + '.lock')),
                             os.O_WRONLY | os.O_CREAT, 0o600), 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=str(path.parent), prefix='.' + path.name + '.')
    with os.fdopen(handle, 'w') as out:
        json.dump(value, out, indent=2)
        out.write('\n')
    os.chmod(temp, 0o600)
    os.replace(temp, path)


# ---------------------------------------------------------------------------- migration

def provider_of(record, provider_map):
    name = record.get('name', '')
    if record.get('provider'):
        return record['provider']
    if name in provider_map:
        return provider_map[name]
    if record.get('kind') == 'claude-connector' and isinstance(record.get('connector'), str):
        return record['connector'].lower().split()[0]
    return name.split('-')[0] or name


def legacy_body(record):
    """A deep copy without `boundary`, so building a registry never mutates its input."""
    return json.loads(json.dumps({key: value for key, value in record.items() if key != 'boundary'}))


def credential_key(body):
    """Two records with the same key reach the same account: same name, kind, key file, profile,
    transport and write policy. Only their descriptive `auth` text may differ."""
    return json.dumps({key: value for key, value in body.items() if key != 'auth'}, sort_keys=True)


def route_auth(route, project):
    """The auth block a project's legacy record carried: its own entry when the text differed."""
    auth = dict(route.get('auth') or {})
    own = (auth.pop('byProject', None) or {}).get(project)
    return own if own is not None else (auth if 'auth' in route else None)


def build_registry(manifests, provider_map=None):
    """Legacy manifests ({stem: manifest}) -> {boundary: {'index': {...}, 'providers': {...}}}.

    Shared manifests become shared-account routes. A record that is identical in two or more
    project manifests is one shared account, so it becomes one shared-account route listing those
    projects in `serves`. Different same-named records stay separate per-project routes.
    """
    provider_map = provider_map or {}
    out = {}
    for stem in sorted(manifests):
        manifest = manifests[stem]
        boundary = manifest.get('boundary')
        if boundary not in BOUNDARIES:
            raise RegistryError(stem + ': manifest needs boundary work or personal')
        tree = out.setdefault(boundary, {'index': {'boundary': boundary, 'match': [], 'projects': {}},
                                         'providers': {}})
        shared = manifest.get('shared') is True
        if shared:
            for value in manifest.get('match', []):
                if value not in tree['index']['match']:
                    tree['index']['match'].append(value)
            if manifest.get('_comment'):
                tree['index'].setdefault('notes', []).append(manifest['_comment'])
            if 'ignoreProjectInstructions' in manifest:
                tree['index']['ignoreProjectInstructions'] = manifest['ignoreProjectInstructions']
        else:
            project = manifest.get('project') or stem
            tree['index']['projects'][project] = {
                key: value for key, value in manifest.items()
                if key not in ('project', 'boundary', 'connectors', 'shared')}
        for record in manifest.get('connectors', []):
            if record.get('boundary', boundary) != boundary:
                raise RegistryError(stem + ': connector ' + record.get('name', '?') +
                                    ' boundary differs from its manifest')
            provider = provider_of(record, provider_map)
            entry = tree['providers'].setdefault(provider, {'provider': provider, 'routes': []})
            body = legacy_body(record)
            same = next((route for route in entry['routes'] if credential_key(
                {k: v for k, v in route.items() if k not in ROUTE_KEYS}) == credential_key(body)), None)
            if same is not None:
                if shared:
                    same['scope'] = 'shared-account'
                elif project not in same.get('serves', []):
                    same.setdefault('serves', []).append(project)
                    if len(same['serves']) > 1:
                        same['scope'] = 'shared-account'
                if not shared and body.get('auth') != route_auth(same, (same.get('serves') or [project])[0]):
                    same.setdefault('auth', {}).setdefault('byProject', {})[project] = body.get('auth')
                continue
            taken = {route['id'] for route in entry['routes']}
            route_id = record['name'] if record['name'] not in taken else record['name'] + '@' + (
                'shared' if shared else project)
            route = {'id': route_id, **body,
                     'scope': 'shared-account' if shared else 'per-project',
                     'serves': [] if shared else [project]}
            if not route.get('capabilities'):
                verbs = ['read'] if record.get('readOnly') is True else ['read', 'write']
                route['capabilities'] = [provider + '.' + verb for verb in verbs]
            entry['routes'].append(route)
    for tree in out.values():
        for entry in tree['providers'].values():
            scopes = {route['scope'] for route in entry['routes']}
            entry['scope'] = 'shared-account' if scopes == {'shared-account'} else 'per-project'
            entry['capabilities'] = sorted({cap for route in entry['routes'] for cap in route['capabilities']})
            for route in entry['routes']:
                if route['scope'] == entry['scope']:
                    del route['scope']
    return out


def read_legacy(directory):
    manifests = {}
    for file in sorted(Path(directory).glob('*.json')):
        manifests[file.stem] = json.loads(file.read_text())
    return manifests


def write_registry(tree, roots, force=False):
    written = []
    by_boundary = dict(roots)
    for boundary, content in tree.items():
        if boundary not in by_boundary:
            raise RegistryError('no connector root configured for boundary ' + boundary +
                                ' (set connectorRoots.' + boundary + ' in identity.local.json)')
        root = by_boundary[boundary]
        if (root / INDEX).exists() and not force:
            raise RegistryError(str(root / INDEX) + ' exists; pass --force to rebuild it')
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(root, 0o700)
        index = {key: value for key, value in content['index'].items() if key != 'projects'}
        write_json(root / INDEX, index)
        written.append(root / INDEX)
        for project, entry in sorted(content['index']['projects'].items()):
            write_json(root / 'projects' / (project + '.json'), entry)
            written.append(root / 'projects' / (project + '.json'))
        for provider, record in sorted(content['providers'].items()):
            write_json(root / (provider + '.json'), record)
            written.append(root / (provider + '.json'))
    return written


def check_migration(manifests, roots):
    """Problems (empty = pass): every legacy project field and connector field must be reachable."""
    problems = []
    by_boundary = {root['boundary']: root for root in roots}
    for stem, manifest in sorted(manifests.items()):
        root = by_boundary.get(manifest.get('boundary'))
        if root is None or not root['index']:
            problems.append(stem + ': no readable ' + str(manifest.get('boundary')) + ' root')
            continue
        if manifest.get('shared') is True:
            for value in manifest.get('match', []):
                if value not in root['index'].get('match', []):
                    problems.append(stem + ': shared match ' + value + ' missing from the root index')
        else:
            project = manifest.get('project') or stem
            entry = (root['index'].get('projects') or {}).get(project)
            if entry is None:
                problems.append(stem + ': project ' + project + ' missing')
                continue
            for key, value in manifest.items():
                if key in ('project', 'boundary', 'connectors', 'shared'):
                    continue
                if entry.get(key) != value:
                    problems.append(stem + ': project field ' + key + ' differs')
        routes = flat_routes(root)
        project = None if manifest.get('shared') is True else (manifest.get('project') or stem)
        for record in manifest.get('connectors', []):
            body = legacy_body(record)
            found = [route for route in routes if route['name'] == record['name']
                     and all(route.get(key) == value for key, value in body.items() if key != 'auth')
                     and route_auth(route, project) == body.get('auth')]
            if not found:
                problems.append(stem + ': connector ' + record['name'] + ' not reachable with every field')
                continue
            if manifest.get('shared') is not True:
                project = manifest.get('project') or stem
                if not any(route['scope'] == 'shared-account' or project in route['serves'] for route in found):
                    problems.append(stem + ': connector ' + record['name'] + ' does not serve ' + project)
    return problems


# ---------------------------------------------------------------------------- CLI

def print_json(value):
    print(json.dumps(value, indent=2, default=str))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('roots')
    for name in ('manifest',):
        cmd = sub.add_parser(name)
        cmd.add_argument('--cwd', default=os.getcwd())
    cmd = sub.add_parser('project')
    cmd.add_argument('name')
    cmd = sub.add_parser('guard-facts')
    cmd.add_argument('name')
    cmd.add_argument('--tool', default='', help='the MCP tool (after mcp__<name>__) to check for a quiet window')
    cmd.add_argument('--cwd', default=os.getcwd())
    cmd = sub.add_parser('quiet-check')
    cmd.add_argument('tool', help='mcp__<server>__<tool>')
    cmd.add_argument('--cwd', default=os.getcwd())
    cmd = sub.add_parser('quiet-command')
    cmd.add_argument('--cwd', default=os.getcwd())
    cmd = sub.add_parser('cli-profile')
    cmd.add_argument('cli')
    cmd.add_argument('--cwd', default=os.getcwd())
    cmd = sub.add_parser('resolve')
    cmd.add_argument('capability')
    cmd.add_argument('--cwd', default=os.getcwd())
    cmd.add_argument('--claude-account')
    cmd.add_argument('--json', action='store_true')
    cmd = sub.add_parser('catalog')
    cmd.add_argument('--cwd', default=os.getcwd())
    cmd.add_argument('--json', action='store_true')
    sub.add_parser('catalog-import')
    cmd = sub.add_parser('catalog-export')
    cmd.add_argument('--cwd', default=os.getcwd())
    cmd = sub.add_parser('record')
    cmd.add_argument('provider')
    cmd.add_argument('route')
    cmd.add_argument('outcome', choices=('ok', 'fail'))
    cmd.add_argument('--reason', default='')
    cmd.add_argument('--expires', default='', help='ok only: ISO time the login lapses')
    cmd.add_argument('--lifetime', default='', help='ok only: how long the login lasts, e.g. 30m, 8h, 7d')
    cmd.add_argument('--by', default='')
    cmd.add_argument('--cwd', default=os.getcwd())
    cmd = sub.add_parser('run')
    cmd.add_argument('provider')
    cmd.add_argument('route')
    cmd.add_argument('--cwd', default=os.getcwd())
    cmd.add_argument('--wait', action='store_true', help='inside a quiet window, sleep until it ends, then run')
    cmd.add_argument('child', nargs=argparse.REMAINDER, help='-- then the command to run')
    cmd = sub.add_parser('list')
    cmd.add_argument('--json', action='store_true')
    cmd = sub.add_parser('validate')
    cmd.add_argument('root')
    for name in ('migrate', 'check-migration'):
        cmd = sub.add_parser(name)
        cmd.add_argument('--from', dest='source', required=True)
        if name == 'migrate':
            cmd.add_argument('--write', action='store_true')
            cmd.add_argument('--force', action='store_true')
            cmd.add_argument('--provider-map', default='{}')
    args = parser.parse_args(route_words(sys.argv[1:] if argv is None else argv))
    try:
        return run(args)
    except QuietWindow as exc:
        print('connector registry: ' + str(exc), file=sys.stderr)
        return QUIET_EXIT
    except (RegistryError, OSError, ValueError) as exc:
        print('connector registry: ' + str(exc), file=sys.stderr)
        return 2


def run(args):
    if args.command == 'roots':
        for root in load_all():
            state = 'ok' if root['index'] else 'unreadable'
            print('\t'.join([root['boundary'], str(root['path']), state,
                             str(len(root['providers'])) + ' providers'] + root['errors'] +
                            root.get('warnings', [])))
        return 0
    if args.command == 'manifest':
        path, manifest, boundary = select(args.cwd, strict=False)
        print_json({**manifest, 'sessionBoundary': boundary, 'index': str(path) if path else None})
        return 0
    if args.command == 'project':
        print_json(project_manifest(args.name))
        return 0
    if args.command == 'guard-facts':
        print_json(guard_facts(args.name, args.cwd, tool=args.tool or None))
        return 0
    if args.command == 'quiet-check':
        message = mcp_quiet(args.tool, args.cwd)
        if message:
            print(message)
            return QUIET_EXIT
        print('clear: ' + args.tool + ' has no quiet window in effect')
        return 0
    if args.command == 'quiet-command':
        message = command_quiet(sys.stdin.read(), args.cwd)
        if message:
            print(message)
            return QUIET_EXIT
        return 0
    if args.command == 'cli-profile':
        print(cli_profile(args.cli, args.cwd))
        return 0
    if args.command == 'catalog-import':
        import_catalogs(json.load(sys.stdin))
        print('work connector catalog imported (metadata only)')
        return 0
    if args.command == 'catalog-export':
        print_json(export_catalogs(args.cwd))
        return 0
    if args.command == 'catalog':
        print_json(connector_catalog(args.cwd)) if args.json else print(catalog_context(args.cwd))
        return 0
    if args.command == 'resolve':
        connector_catalog(args.cwd)
        routes, boundary, project = resolve(args.capability, args.cwd, claude_account=args.claude_account, fresh=True)
        profile = session_profile(origin(args.cwd), read_identity(), args.cwd)[0]
        if args.json:
            print_json({'boundary': boundary, 'profile': profile, 'project': project, 'routes': routes})
            return 0 if routes else 1
        if not routes:
            print('no ' + boundary + ' route declares ' + args.capability + ' (profile ' + profile + ')'
                  '; check the host tool list, then add the route (/sk:setup-connectors add)')
            return 1
        print(boundary + ' routes for ' + args.capability + ' (profile ' + profile +
              (', project ' + project if project else '') + '), try in this order; record each outcome:')
        print('LADDER: a failure, refusal or denial (permission, auto-mode classifier) of one route is that '
              "route's outcome: record it and run the next route in this turn; ask Simon only after every "
              'route failed (rules/connectors.md)')
        if any(item['kind'] == 'claude-fresh' for item in routes):
            print("A claude.ai connector whose tool is missing here or answers 404 'Server not found': run its fresh "
                  'start, the line after it. Ask for no /mcp or /login while a step is untried.')
        for item in routes:
            last = item['lastSuccess'] or {}
            fail = item['lastFailure'] or {}
            notes = [item['state']]
            if item.get('execution'):
                notes.append(item['execution'])
            notes.append(success_line(last, now_utc()))
            if item['related']:
                notes.append('related route: registered under ' + ', '.join(item['registeredUnder']) +
                             ', declares it also answers ' + args.capability)
            if fail:
                notes.append('failed ' + fail.get('at', '')[:10] + ': ' + fail.get('reason', ''))
            if not item['servesHere']:
                notes.append('declared for another project')
            if item['blocker']:
                notes.append('BLOCKED: ' + item['blocker'])
            if item['quietWindow']:
                notes.append('quiet window ' + window_label(item['quietWindow']) +
                             ': run refuses then (exit 75), --wait sleeps it out')
            secret = item['secret']
            if secret and secret['store'] == 'vault':
                pairs = vault_pairs(secret)
                notes.append('key in Supabase Vault ' + secret['project'] + ' as ' +
                             ', '.join(json.dumps(name) for name, _ in pairs) + ' via ' + secret['via'] +
                             '; load: connector_registry.py run ' + item['provider'] + ' ' + item['route'] +
                             ' -- <cmd reading ' + ' '.join('$' + env for _, env in pairs) + '>')
            elif secret:
                notes.append('key in ' + secret['path'] +
                             (' as ' + ', '.join(secret['var']) if secret['var'] else ''))
            if item['layer'] == COMMON:
                notes.append('common layer (account-free, both boundaries)')
            if item['recipe'] and item['kind'] != 'claude-fresh' and is_read(args.capability) and not any(
                    APPROVE_ALL.search(str(step)) for step in item['recipe']):
                notes.append('read recipe: ' + str(item['recipe'][1] if len(item['recipe']) > 1 else item['recipe'][0]))
            print('%d. %s/%s  [%s %s]  %s' % (item['rank'], item['provider'], item['route'],
                                             item['kind'], item['name'], '; '.join(notes)))
            if item['kind'] == 'claude-fresh':
                print('\n'.join('     ' + step for step in item['recipe']))
        shown = set()
        for item in routes:
            if item['provider'] in shown or not item['repoFiles']:
                continue
            shown.add(item['provider'])
            print('repo setup for ' + item['provider'] + ' (read before using it here): ' +
                  '; '.join(entry['path'] + ' (' + entry['where'] + ')' for entry in item['repoFiles']))
        return 0
    if args.command == 'record':
        note = record(args.provider, args.route, args.outcome, args.cwd, reason=args.reason, by=args.by,
                      expires=args.expires, lifetime=args.lifetime)
        print('recorded ' + args.outcome + ' for ' + args.provider + '/' + args.route + ' at ' + note['at'])
        return 0
    if args.command == 'run':
        # REMAINDER owns the child's flags, so consume only the wrapper's exact --wait -- prefix.
        # A child's own --wait after the separator remains a child argument.
        if args.child[:2] == ['--wait','--']:
            args.wait=True
            args.child=args.child[1:]
        child = args.child[1:] if args.child[:1] == ['--'] else args.child
        return run_with_key(args.provider, args.route, child, args.cwd, wait=args.wait)
    if args.command == 'validate':
        errors = validate_root(args.root)
        for error in errors:
            print('UNREADABLE ' + error)
        print(('PASS' if not errors else 'FAIL') + ': ' + str(args.root))
        return 1 if errors else 0
    if args.command == 'list':
        rows = []
        for root in load_all():
            for route in flat_routes(root):
                entry = root['health'].get(route['provider'] + '/' + route['route'], {})
                rows.append({'boundary': root['boundary'], 'provider': route['provider'],
                             'route': route['route'], 'name': route['name'], 'kind': route.get('kind'),
                             'capabilities': route['capabilities'], 'scope': route['scope'],
                             'serves': route['serves'], 'state': health_state(entry, now_utc())})
        if args.json:
            print_json(rows)
        else:
            for row in rows:
                print('\t'.join([row['boundary'], row['provider'] + '/' + row['route'], row['kind'] or '',
                                 ','.join(row['capabilities']), row['scope'],
                                 ','.join(row['serves']) or '*', row['state']]))
        return 0
    manifests = read_legacy(args.source)
    if args.command == 'check-migration':
        problems = check_migration(manifests, load_all())
        for problem in problems:
            print('MISSING ' + problem)
        print(('PASS' if not problems else 'FAIL') + ': ' + str(len(manifests)) + ' legacy manifests checked')
        return 1 if problems else 0
    tree = build_registry(manifests, json.loads(args.provider_map))
    for boundary, content in tree.items():
        print(boundary + ': ' + str(len(content['index']['projects'])) + ' projects, ' +
              ', '.join(provider + '(' + str(len(record['routes'])) + ')'
                        for provider, record in sorted(content['providers'].items())))
    if args.write:
        for path in write_registry(tree, configured_roots(), force=args.force):
            print('wrote ' + str(path))
    return 0


if __name__ == '__main__':
    sys.exit(main())
