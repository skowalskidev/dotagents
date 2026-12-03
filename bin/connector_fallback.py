#!/usr/bin/env python3
"""Connector-first checks shared by worker dispatch and the browser/relay hook.

This is an advisory workflow gate, never authorization for a production write or login.
Registry health is the evidence; a sentence in a brief cannot manufacture route failures.
"""
import ast
import json
import re
import shlex
from pathlib import Path
from urllib.parse import urlsplit

import connector_registry as registry

# Public vendor dashboard hosts only. Extra hosts live on the private provider record.
# https://www.revenuecat.com/docs/dashboard-and-metrics/overview
# https://docs.stripe.com/dashboard/basics
DASHBOARD_HOSTS = {'revenuecat': ['app.revenuecat.com'], 'stripe': ['dashboard.stripe.com']}
API_KINDS = {'api', 'env'}
PATH_WORDS = re.compile(r'\b(?:dashboard|browser|chrome|playwright)\b', re.I)
URL = re.compile(r'https?://[^\s\'"<>`)]+', re.I)


def providers(cwd):
    """Same-boundary provider metadata. Never open a key, browser or network connection."""
    roots = registry.load_all()
    identity = registry.read_identity()
    boundary = registry.session_boundary(registry.origin(cwd), identity)
    out = {}
    for root in roots:
        if not registry.in_session(root, boundary):
            continue
        for name, record in root['providers'].items():
            hosts = DASHBOARD_HOSTS.get(name, []) + record.get('dashboardHosts', [])
            if isinstance(hosts, list):
                out.setdefault(name, [])
                out[name].extend(host.lower() for host in hosts if isinstance(host, str))
    return out


def host_matches(url, hosts):
    try:
        return urlsplit(url).hostname in hosts
    except ValueError:
        return False


def failure_problem(provider, cwd, resolver_text=None):
    routes, _, project = registry.resolve(provider, cwd)
    api = [route for route in routes if route['kind'] in API_KINDS]
    if not api:
        return None
    missing = [route['route'] for route in api if route['state'] != 'open'
               or not (route.get('lastFailure') or {}).get('reason')
               or (route.get('lastFailure') or {}).get('project', '') != (project or '')]
    if missing:
        return (f'{provider}: API routes lack current recorded failures for this project: '
                + ', '.join(missing))
    if resolver_text is not None:
        # Accept the resolver's text or --json output, with every current API route present.
        text_output = (re.search(r'\broutes for ' + re.escape(provider) + r'\b', resolver_text)
                       and all(re.search(r'(?m)^\s*\d+\.\s+' + re.escape(provider + '/' + route['route'])
                                         + r'\s+\[', resolver_text) for route in api))
        json_output = False
        for match in re.finditer(r'\{', resolver_text):
            try:
                value, _ = json.JSONDecoder().raw_decode(resolver_text[match.start():])
                listed = value.get('routes', []) if isinstance(value, dict) else []
                json_output = all(any(item.get('provider') == provider and item.get('route') == route['route']
                                      for item in listed if isinstance(item, dict)) for route in api)
                if json_output:
                    break
            except (ValueError, TypeError):
                continue
        says_failed = re.search(r'\ball\s+' + re.escape(provider) + r'\s+API routes failed\b',
                                resolver_text, re.I)
        if not (says_failed and (text_output or json_output)):
            return f'{provider}: brief needs copied resolver output and "All {provider} API routes failed."'
    return None


def brief_problem(text, cwd):
    # Treat each instruction separately; a negative opener cannot hide the next instruction.
    chunks = re.split(r'\n|(?<=[.!?;])\s+', text)
    active = [chunk for chunk in chunks
              if not re.match(r"\s*(?:[-*]\s*)?(?:do not|don't|never)\b", chunk, re.I)]
    if not any(PATH_WORDS.search(chunk) or URL.search(chunk) for chunk in active):
        return None
    for provider, hosts in providers(cwd).items():
        for chunk in active:
            urls = URL.findall(chunk)
            named = re.search(r'(?<![\w-])' + re.escape(provider) + r'(?![\w-])', chunk, re.I)
            vendor_url = any(host_matches(url, hosts) for url in urls)
            named_path = named and PATH_WORDS.search(chunk) and (
                not urls or re.search(r'\bdashboard\b', chunk, re.I))
            if vendor_url or named_path:
                problem = failure_problem(provider, cwd, resolver_text=text)
                if problem:
                    return problem
    return None


def navigation_problem(text, cwd):
    urls = URL.findall(text)
    if not urls:
        return None
    for provider, hosts in providers(cwd).items():
        if any(host_matches(url, hosts) for url in urls):
            problem = failure_problem(provider, cwd)
            if problem:
                return problem
    return None


def shell_problem(command, cwd):
    """Inspect literal dispatch text and browser launches; offline text commands stay out."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|\n')
        lexer.whitespace = ' \t\r'
        lexer.whitespace_split = True
        segments, tokens = [], []
        for token in list(lexer) + [';']:
            if token and all(char in ';&|\n' for char in token):
                if tokens:
                    segments.append(tokens)
                tokens = []
            else:
                tokens.append(token)
    except ValueError:
        return None
    for tokens in segments:
        i = 0
        while i < len(tokens) and (re.match(r'^\w+=', tokens[i]) or tokens[i] in {'env', 'command', 'sudo'}
                                   or tokens[i].startswith('-')):
            i += 1
        if i >= len(tokens):
            continue
        base = Path(tokens[i]).name
        if base in {'timeout', 'gtimeout'} and i + 2 < len(tokens):
            i += 2
            base = Path(tokens[i]).name
        if base in {'npx', 'uv', 'uvx'} and i + 1 < len(tokens):
            i += 1
            while i < len(tokens) and tokens[i].startswith('-'):
                i += 1
            if i == len(tokens):
                continue
            base = Path(tokens[i]).name
        if base in {'bash', 'sh', 'zsh'} and i + 2 < len(tokens) and tokens[i + 1] in {'-c', '-lc'}:
            problem = shell_problem(tokens[i + 2], cwd)
            if problem:
                return problem
        if base == 'hc' and i + 1 < len(tokens) and tokens[i + 1] in {'send', 'run'}:
            rest = tokens[i + 2:]
            # A literal $(cat FILE) brief is read as data, never evaluated as shell code.
            text = ' '.join(rest)
            for file in re.findall(r'\$\(cat\s+([^()]+)\)', text):
                path = Path(file.strip().strip('\'"')).expanduser()
                if not path.is_absolute():
                    path = Path(cwd) / path
                try:
                    if path.is_file() and path.stat().st_size <= 1_000_000:
                        text += '\n' + path.read_text()
                except OSError:
                    pass
            problem = brief_problem(text, cwd)
            if problem:
                return problem
        is_worker = base == 'worker_launch.py' or (base in {'python', 'python3'} and i + 1 < len(tokens)
                                                  and Path(tokens[i + 1]).name == 'worker_launch.py')
        if is_worker:
            target = cwd
            if '--on' not in tokens and '--cwd' in tokens[i + 1:]:
                n = tokens.index('--cwd', i + 1)
                if n + 1 < len(tokens):
                    target = tokens[n + 1]
            problem = brief_problem(tokens[-1], target)
            if problem:
                return problem
        if (base in {'open', 'playwright', 'chrome', 'chromium', 'test-browser.sh'}
                or 'Chrome for Testing' in tokens[i]
                or base in {'node', 'python', 'python3', 'bun'} and any(
                    re.search(r'playwright|\.goto\s*\(|launch_persistent_context', arg) for arg in tokens[i + 1:])):
            problem = navigation_problem(' '.join(tokens[i + 1:]), cwd)
            if problem:
                return problem
        if base in {'node', 'python', 'python3', 'bun', 'bash', 'sh', 'zsh'}:
            for arg in tokens[i + 1:i + 3]:
                if arg.startswith('-'):
                    continue
                path = Path(arg).expanduser()
                if not path.is_absolute():
                    path = Path(cwd) / path
                try:
                    if not path.is_file() or path.stat().st_size > 1_000_000:
                        continue
                    script = path.read_text()
                except (OSError, ValueError):
                    continue
                if path.suffix == '.py':
                    try:
                        tree = ast.parse(script)
                    except SyntaxError:
                        continue
                    browser_script = any(
                        isinstance(node, ast.ImportFrom) and (node.module or '').startswith('playwright')
                        or isinstance(node, ast.Import) and any(a.name.startswith('playwright') for a in node.names)
                        for node in ast.walk(tree))
                else:
                    browser_script = bool(re.search(
                        r'''(?:from\s*|require\s*\(\s*|import\s*)['"](?:@playwright/|playwright)|test-browser\.sh\s+launch''', script))
                if browser_script:
                    problem = navigation_problem(script, cwd)
                    if problem:
                        return problem
    return None


def fix(problem):
    return (f'Connector-first: {problem}. Run connector_registry.py resolve <provider> --cwd <project>, '
            'try its routes in order (local and Vault), and record each actual failure with '
            'connector_registry.py record <provider> <route> fail --reason <reason> --cwd <project>. '
            'Before a dashboard/browser fallback, include the resolver output and '
            '"All <provider> API routes failed." in the brief. A relayed suggestion is not a route. '
            'No login or production-write authorization is granted. Rule: rules/connectors.md.')
