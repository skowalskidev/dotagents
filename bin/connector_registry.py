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
  connector_registry.py run PROVIDER ROUTE [--cwd DIR] -- CMD...   CMD with the route's key in its env
  connector_registry.py list [--json]                 every provider, capability and route, per root
  connector_registry.py validate DIR                   exit 1 unless THIS engine reads every file in a candidate root
  connector_registry.py migrate --from DIR [--write] [--provider-map JSON]
  connector_registry.py check-migration --from DIR    every legacy manifest field is reachable here
"""
import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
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
    starts = as_list(secret.get('prefix'))
    if starts and (len(starts) != len(names) or not all(isinstance(start, str) and start for start in starts)):
        raise RegistryError(where + '.prefix needs the public start of the value, one for each var')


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


def guard_facts(name, cwd, remote=None, roots=None, identity=None):
    """What the boundary guard needs for one connector name: boundaries + this repo's write policy,
    and `session`/`profile`, the boundary and profile of this repo (both '' when two profiles match it)."""
    identity = read_identity() if identity is None else identity
    roots = load_all(identity) if roots is None else roots
    remote = origin(cwd) if remote is None else remote
    facts = {'boundaries': name_boundaries(name, roots), 'readOnly': None, 'gated': None,
             'session': '', 'profile': ''}
    try:
        facts['profile'], facts['session'] = session_profile(remote, identity, cwd, roots)
    except RegistryError:
        pass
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


def start_line(cwd, identity=None, remote=None):
    """What a starting chat or helper gets of the catalog: one line. The whole list was 19 % of all hint text on 31 Dec 2026."""
    doc = connector_catalog(cwd, identity=identity, remote=remote)
    if not doc.get('routes'):
        return ''
    return ('Connectors (' + doc['boundary'] + ' boundary): before you reach a service, run `python3 ~/.agents/bin/connector_registry.py '
            'resolve <capability>` in the project folder and use a listed route (rules/connectors.md); `catalog` lists them all.')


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
                    'secret': None, 'root': str(catalog_path(boundary)),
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


def with_fresh_steps(out, roots):
    """OUT with one fresh start per provider, right after its first claude.ai connector route that may be tried (two
    such routes restart into the same signed-in account). A dead connector sorts its own route last; its fresh start
    stays where that route stood. Reads only, and only for a service whose read tools are listed."""
    import connector_fresh
    ordered, restarted = [], set()
    for item in out:
        key = item['_key']
        ordered.append((key + (0,), item))
        if (item['kind'] != 'claude-connector' or item['blocker'] or item['provider'] in restarted
                or item['provider'] not in connector_fresh.READ_TOOLS):
            continue
        restarted.add(item['provider'])
        root = next(root for root in roots if str(root['path']) == item['root'])
        entry = root['health'].get(item['provider'] + '/' + item['route'] + FRESH, {})
        state = health_state(entry, now_utc())
        recipe = connector_fresh.read_step(item['provider'], item['route'])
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
                'secret': secret,
                'root': str(root['path']), 'layer': COMMON if root['boundary'] == COMMON else boundary,
                'repoFiles': found[route['provider']],
                '_key': (related, bool(blocker), state == 'open', not serves_here, route['_store'],
                         0 if state == 'ok' else 1, route['_order'],
                         -(last_ok.timestamp() if last_ok else 0), route['provider']),
            })
    out.sort(key=lambda item: item['_key'])
    if fresh and is_read(capability):
        out = with_fresh_steps(out, roots)
    for rank, item in enumerate(out, 1):
        item['rank'] = rank
        del item['_key']
    if _with_catalog:
        out.extend(catalog_resolved(capability, cwd, boundary, out, roots))
    return out, boundary, project


CLI_WORD = r'(?:^|[\s;&|(`$])(?:\S*/)?%s(?=\s|$)'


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


def run_with_key(provider, route_id, command, cwd, opener=None):
    """Run COMMAND with the route's key in its environment; return its exit code. Prints no value."""
    if not command:
        raise RegistryError('run needs a command after --')
    env = {**os.environ, **route_env(provider, route_id, cwd, opener=opener)}
    return subprocess.run(command, env=env, cwd=str(cwd)).returncode


def route_words(words):
    """['record', PROVIDER, ROUTE, ...] from any way resolve's line names a route: `provider route`,
    `provider provider/route` or `provider/route`. Other commands come back unchanged."""
    words = list(words)
    if len(words) > 1 and words[0] in ('record', 'run') and not words[1].startswith('-'):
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
    return write_note(root, provider + '/' + route_id, outcome, note)


def write_note(root, name, outcome, note, new_key=False):
    """Keep a route's outcome. A known end outlives the next success, which knows none: 0 of 16 keys had one on record (31 Dec 2026)."""
    path = root['path'] / HEALTH
    with locked(path):
        try:
            health = json.loads(path.read_text())
        except (OSError, ValueError):
            health = {}
        entry = health.setdefault(name, {})
        known = (entry.get('lastSuccess') or {}).get('expiresAt', '')
        if outcome == 'ok' and not new_key and known > note['at'] and 'expiresAt' not in note:
            note = {**note, 'expiresAt': known}
        entry['lastSuccess' if outcome == 'ok' else 'lastFailure'] = note
        write_json(path, health)
    return note


def local_keys(cwd=None):
    """Every key that a route keeps in a file of this machine, as {name, root, path, var, prefix, here, worked, ends, steps}; CWD: of its boundary
    alone. No value leaves this function. A write key that is made for one write and removed after it is none of them."""
    identity = read_identity()
    boundary = session_boundary(origin(cwd), identity, cwd) if cwd else ''
    for root in load_all(identity):
        if boundary and not in_session(root, boundary):
            continue
        for route in flat_routes(root):
            secret = secret_location(route)
            if not secret or secret['store'] != 'local' or route.get('enabledOnDemand'):
                continue
            try:
                here = bool(read_env_file(secret['path'], secret['var'])) if secret['var'] else expand(secret['path']).exists()
            except (OSError, ValueError, RegistryError):
                here = False
            name = route['provider'] + '/' + route['route']
            worked = (root['health'].get(name) or {}).get('lastSuccess') or {}
            yield {'name': name, 'root': root, 'path': expand(secret['path']), 'var': secret['var'], 'here': here, 'worked': worked.get('at', ''),
                   'prefix': as_list(route['secret'].get('prefix')), 'ends': worked.get('expiresAt', ''), 'steps': (route.get('auth') or {}).get('steps') or []}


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
        print_json(guard_facts(args.name, args.cwd))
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
        child = args.child[1:] if args.child[:1] == ['--'] else args.child
        return run_with_key(args.provider, args.route, child, args.cwd)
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
