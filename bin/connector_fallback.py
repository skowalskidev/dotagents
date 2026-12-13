#!/usr/bin/env python3
"""Connector-first checks shared by worker dispatch and the browser/relay hook.

This is an advisory workflow gate, never authorization for a production write or login.
Registry health is the evidence; a sentence in a brief cannot manufacture route failures.
"""
import ast
import json
import re
import shlex
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import connector_registry as registry

# Public vendor dashboard hosts only. Extra hosts live on the private provider record.
# https://www.revenuecat.com/docs/dashboard-and-metrics/overview
# https://docs.stripe.com/dashboard/basics
DASHBOARD_HOSTS = {'revenuecat': ['app.revenuecat.com'], 'stripe': ['dashboard.stripe.com']}
API_KINDS = {'api', 'env', 'cli', 'mcp', 'mcp-http', 'mcp-stdio', 'codex-app', 'claude-connector'}
PATH_WORDS = re.compile(r'\b(?:dashboard|browser|chrome|playwright)\b', re.I)
URL = re.compile(r'https?://[^\s\'"<>`)]+', re.I)

BROWSER_TOOL = re.compile(r'(?:chrome[-_]devtools|claude[-_]in[-_]chrome|playwright|cua_repl)', re.I)
LOGIN = re.compile(r'\b(?:sign[ -]?in|log[ -]?in|reconnect|re-?auth(?:enticate)?)\b|/(?:login|mcp)\b', re.I)
ASK = re.compile(r'^\s*(?:(?:[-*]|\d+[.)])\s*)?(?:\*\*)?(?:Action needed:|Please\b|You (?:need|must|can)\b|(?:run|open|visit|sign[ -]?in|log[ -]?in|reconnect)\b)', re.I)
SERVICE_NAMES = {'github', 'slack', 'stripe', 'supabase', 'linear', 'hostinger', 'firebase', 'revenuecat'}


def registry_commands(command):
    """Literal registry invocations only; echo, comments and quoted briefs are not receipts."""
    for segment in re.split(r'&&|\|\||[;\n]', command or ''):
        try:
            words = shlex.split(segment, comments=True)
        except ValueError:
            continue
        while words and re.match(r'^\w+=', words[0]):
            words.pop(0)
        if words and Path(words[0]).name in {'python', 'python3'}:
            words.pop(0)
        if len(words) >= 3 and Path(words[0]).name == 'connector_registry.py':
            if words[1] in {'resolve', 'record'}:
                yield words[1:]


def _receipt_init():
    return {'pending': {}, 'resolved': {}, 'outcomes': {}, 'reply': '', 'browserSeen': False}


def _receipt_step(state, entry, _streams):
    """Fold tool results, not intentions. Keep receipts across user turns within this session."""
    content = (entry.get('message') or {}).get('content') or []
    blocks = content if isinstance(content, list) else []
    # Native Codex transcripts use response_item envelopes rather than Claude message blocks.
    payload = entry.get('payload') or {}
    if (entry.get('type') == 'user' and isinstance(content, str) or
            entry.get('type') == 'event_msg' and payload.get('type') == 'user_message'):
        state['reply'] = ''
    if entry.get('type') == 'response_item':
        if payload.get('type') == 'function_call':
            try:
                args = json.loads(payload.get('arguments') or '{}')
            except ValueError:
                args = {}
            blocks = [{'type': 'tool_use', 'name': payload.get('name'),
                       'id': payload.get('call_id'), 'input': args}]
        elif payload.get('type') == 'function_call_output':
            blocks = [{'type': 'tool_result', 'tool_use_id': payload.get('call_id'),
                       'content': payload.get('output')}]
        elif payload.get('type') == 'message' and payload.get('role') == 'assistant':
            blocks = [{'type': 'text', 'text': b.get('text', '')} for b in payload.get('content', [])]
    assistant = entry.get('type') == 'assistant' or (entry.get('message') or {}).get('role') == 'assistant' or payload.get('role') == 'assistant'
    for block in blocks:
        if not isinstance(block, dict):
            continue
        kind = block.get('type')
        if kind == 'text' and assistant:
            state['reply'] += block.get('text', '') + '\n'
        elif kind == 'tool_use':
            state['reply'] = ''
            name, data = block.get('name') or '', block.get('input') or {}
            state['browserSeen'] |= bool(BROWSER_TOOL.search(name))
            if name in {'Bash', 'exec_command', 'functions.exec_command'}:
                commands = list(registry_commands(data.get('command', data.get('cmd', ''))))
                if commands:
                    state['pending'][block.get('id')] = commands
        elif kind == 'tool_result':
            commands = state['pending'].pop(block.get('tool_use_id'), [])
            body = block.get('content')
            if isinstance(body, list):
                body = '\n'.join(b.get('text', '') for b in body if isinstance(b, dict))
            body = str(body or '')
            # exec_command returns JSON on some native hosts and plain output on others.
            try:
                value = json.loads(body)
            except ValueError:
                value = None
            if isinstance(value, dict) and 'output' in value:
                if value.get('exit_code') not in (None, 0, 1):
                    continue
                body = value['output']
                try:
                    value = json.loads(body)
                except ValueError:
                    value = None
            for words in commands:
                if words[0] == 'resolve':
                    capability = words[1].lower()
                    routes = None
                    if isinstance(value, dict) and isinstance(value.get('routes'), list):
                        routes = [r['provider'] + '/' + r['route'] for r in value['routes']]
                    elif re.search(r'\broutes for ' + re.escape(capability) + r'(?:\s|,|$)', body):
                        routes = re.findall(r'^\s*\d+\.\s+([\w.-]+/[\w.-]+)\s+\[', body, re.M)
                    elif re.search(r'\bno [\w-]+ route declares ' + re.escape(capability) + r'(?:;|\s|$)', body):
                        routes = []
                    # The resolver deliberately exits 1 for a valid empty lookup.
                    if routes is not None and (not block.get('is_error') or not routes):
                        state['resolved'].pop(capability, None)
                        state['resolved'][capability] = routes
                elif len(words) >= 4 and not block.get('is_error'):
                    _, provider, route, outcome = words[:4]
                    if outcome in {'ok', 'fail'} and re.search(
                            r'\brecorded ' + outcome + ' for ' + re.escape(provider + '/' + route) + r'\b', body):
                        state['outcomes'][provider + '/' + route] = outcome
    return state


def session_receipts(path):
    import transcript_index
    if not path:
        return _receipt_init()
    try:
        return transcript_index.fold(path, 'connector-receipts', 1, _receipt_init, _receipt_step)[0]
    except Exception:
        return transcript_index.fold_memory(path, _receipt_init, _receipt_step)[0]


def auth_problems(path):
    """Check actual human login/dashboard requests regardless of the prompt's skill match."""
    return auth_state_problems(session_receipts(path))


def auth_state_problems(state):
    """One verdict owner for Stop checks and per-request adherence metrics."""
    lines = [line for line in state['reply'].splitlines() if ASK.search(line) and (
        LOGIN.search(line) or re.search(r'\bopen\b.{0,80}\b(?:dashboard|hpanel)\b', line, re.I))
        and not re.search(r'\b(?:tap|click|press)\b.{0,30}\bsign[ -]?in\b.{0,60}\b(?:localhost|preview|app)\b', line, re.I)
        and not re.search(r"\b(?:no |don't |do not |never |already |without |not asking).*?(?:sign|log|open|reconnect)", line, re.I)]
    if not lines:
        return []
    text = '\n'.join(lines).lower()
    names = SERVICE_NAMES | {cap.split('.')[0] for cap in state['resolved']}
    named = {name for name in names if re.search(r'(?<![\w-])' + re.escape(name) + r'(?![\w-])', text)}
    # Unknown vendors still require a resolve; a bare login ask cannot borrow unrelated receipts.
    explicit = re.search(r'(?:sign[ -]?in|log[ -]?in)\s+(?:to|into)\s+(?:the\s+)?([a-z][\w-]*)', text)
    if explicit and not named and explicit[1] not in {'your', 'my', 'our', 'this', 'that', 'account', 'browser'}:
        named.add(explicit[1])
    if not named:
        return ['connector ladder: login/dashboard ask needs a capability-specific connector_registry.py resolve in this session']
    problems = []
    for provider in sorted(named):
        candidates = [(cap, routes) for cap, routes in state['resolved'].items()
                      if cap.split('.')[0] == provider or any(r.startswith(provider + '/') for r in routes)]
        if not candidates:
            problems.append(f'connector ladder: resolve {provider}.<capability> in this session before asking Simon to sign in or open a dashboard')
            continue
        explicit_caps = [(cap, routes) for cap, routes in candidates if cap in text]
        # A capability-specific lookup supersedes an earlier broad lookup for the same provider.
        for cap, routes in explicit_caps or candidates[-1:]:
            missing = [route for route in routes if route not in state['outcomes']]
            successful = [route for route in routes if state['outcomes'].get(route) == 'ok']
            if missing:
                problems.append('connector ladder: ' + cap + ' route(s) ' + ', '.join(missing) + ' hold no recorded outcome')
            if successful:
                problems.append('connector ladder: use successful route(s) ' + ', '.join(successful) + ' before a human login ask; resolve the missing capability separately')
    return problems


def browser_advice(tool, data, cwd, transcript=None):
    """Context only, never a browser ban. UI walks remain available."""
    if not BROWSER_TOOL.search(tool):
        return None
    known = providers(cwd)
    urls = URL.findall(json.dumps(data))
    matched = {provider for provider, hosts in known.items() if any(host_matches(url, hosts) for url in urls)}
    if any(host_matches(url, ['github.com', 'api.github.com', 'private-user-images.githubusercontent.com']) for url in urls) and shutil.which('gh'):
        matched.add('github')
    state = session_receipts(transcript)
    if not matched and (state['browserSeen'] or not known):
        return None
    target = ', '.join(sorted(matched)) or 'the service capability'
    return (f'Connector-first: resolve {target} first; use API/CLI/MCP routes before browser service reads, '
            'and record failures before a browser fallback; UI walks stay available (rules/connectors.md).')


def providers(cwd):
    """Same-boundary provider metadata (the session profile's own root, else its class root, plus common).
    Never open a key, browser or network connection."""
    identity = registry.read_identity()
    roots = registry.load_all(identity)
    boundary = registry.session_boundary(registry.origin(cwd), identity, cwd, roots)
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
