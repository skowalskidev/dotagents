#!/usr/bin/env python3
"""Connector-first checks shared by worker dispatch and the browser/relay hook.

This is an advisory workflow gate, never authorization for a production write or login.
Registry health is the evidence; a sentence in a brief cannot manufacture route failures.
"""
import ast
import datetime
import json
import os
import re
import shlex
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import connector_registry as registry

# Public vendor dashboard hosts only. Extra hosts live on the private provider record.
# https://www.revenuecat.com/docs/dashboard-and-metrics/overview
# https://docs.stripe.com/dashboard/basics
DASHBOARD_HOSTS = {'revenuecat': ['app.revenuecat.com'], 'stripe': ['dashboard.stripe.com']}
API_KINDS = {'api', 'env', 'cli', 'mcp', 'mcp-http', 'mcp-stdio', 'codex-app', 'claude-connector'}
PATH_WORDS = re.compile(r'\b(?:dashboard|browser|chrome|playwright)\b', re.I)
# A browser word is a way into a provider only beside getting in or looking there: a test in Chrome on a local stack that
# pays with Stripe's test card, a table of browsers, or a closed browser is none (17 of 24 refused messages, 10 days).
INTO = re.compile(r'\b(?:sign(?:ed|ing)?|log(?:ged|ging)?)[ -]?(?:in|out)\b|\b(?:re-?connect|re-?auth\w*|consoles?|settings|account|'
                  r'set ?up|webhooks?|toggles?|(?:open|visit|use|using|via|through|read|check|look|click|go to|navigate)\b(?! (?:test|e2e)))', re.I)
URL = re.compile(r'https?://[^\s\'"<>`)]+', re.I)

BROWSER_TOOL = re.compile(r'(?:chrome[-_]devtools|claude[-_]in[-_]chrome|playwright|cua_repl)', re.I)
LOGIN = re.compile(r'\b(?:sign[ -]?in|log[ -]?in|reconnect|re-?auth(?:enticate)?)\b|/(?:login|mcp)\b', re.I)
ASK = re.compile(r'^\s*(?:(?:[-*]|\d+[.)])\s*)?(?:\*\*)?(?:Action needed:|Your part[^:\n]{0,30}:|Please\b|You (?:need|must|can)\b|(?:run|open|visit|sign[ -]?in|log[ -]?in|reconnect)\b)', re.I)
# The hooks have 10 s; both budgets together leave room for startup on a loaded machine.
RECEIPT_BUDGET_S = 4.0
REPLAY_BUDGET_S = 6.0
MEMORY_FOLD_MAX = 32 << 20  # a larger transcript is never read whole inside a hook
OUTCOME_MAX_AGE_S = 6 * 3600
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
            if words[1] in {'resolve', 'record', 'run'}:
                yield words[1:]


def _receipt_init():
    return {'pending': {}, 'resolved': {}, 'catalogOnly': {}, 'outcomes': {}, 'reply': '',
            'browserSeen': False, 'toolPending': {}, 'toolEvents': {}}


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
            if name.startswith('mcp__'):
                state['toolPending'][block.get('id')] = {'tool_name': name, 'tool_input': {}}
            elif name in {'Bash', 'exec_command', 'functions.exec_command'}:
                for words in registry_commands(data.get('command', data.get('cmd', ''))):
                    if words[0] in {'run', 'record'} and len(words) >= 3:
                        # Keep only routing identifiers. Never keep a shell recipe, arguments or query.
                        command = shlex.join(['python3', 'connector_registry.py', *words[:3]])
                        if words[0] == 'record' and len(words) > 3:
                            command += ' ' + words[3]
                        state['toolPending'][block.get('id')] = {'tool_name': 'Bash', 'tool_input': {'command': command}}
                        break
            state['browserSeen'] |= bool(BROWSER_TOOL.search(name))
            if name in {'Bash', 'exec_command', 'functions.exec_command'}:
                commands = [words for words in registry_commands(data.get('command', data.get('cmd', '')))
                            if words[0] in {'resolve', 'record'}]
                if commands:
                    state['pending'][block.get('id')] = commands
        elif kind == 'tool_result':
            commands = state['pending'].pop(block.get('tool_use_id'), [])
            body = block.get('content')
            if isinstance(body, list):
                body = '\n'.join(b.get('text', '') for b in body if isinstance(b, dict))
            body = str(body or '')
            pending = state['toolPending'].pop(block.get('tool_use_id'), None)
            if pending:
                code = failure_code(block.get('content'), bool(block.get('is_error')))
                state['toolEvents'][block.get('tool_use_id')] = dict(pending, at=entry.get('timestamp') or '',
                    tool_use_id=block.get('tool_use_id'), tool_response={'isError': bool(code), 'error': code})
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
                    catalog_only = []
                    if isinstance(value, dict) and isinstance(value.get('routes'), list):
                        routes = [r['provider'] + '/' + r['route'] for r in value['routes']
                                  if r.get('state') != 'catalog-only']
                        catalog_only = [r['provider'] + '/' + r['route'] for r in value['routes']
                                        if r.get('state') == 'catalog-only']
                    elif re.search(r'\broutes for ' + re.escape(capability) + r'(?:\s|,|$)', body):
                        listed = list(re.finditer(
                            r'^\s*\d+\.\s+([\w.-]+/[\w.-]+)\s+\[[^\n]*$', body, re.M))
                        catalog_only = [match[1] for match in listed
                                        if re.search(r'\]\s+catalog-only(?:;|\s|$)', match[0])]
                        routes = [match[1] for match in listed if match[1] not in catalog_only]
                    elif re.search(r'\bno [\w-]+ route declares ' + re.escape(capability) + r'(?:;|\s|$)', body):
                        routes = []
                    # The resolver deliberately exits 1 for a valid empty lookup.
                    if routes is not None and (not block.get('is_error') or not routes):
                        state['resolved'].pop(capability, None)
                        state['resolved'][capability] = routes
                        state['catalogOnly'][capability] = catalog_only
                elif len(words) >= 4 and not block.get('is_error'):
                    _, provider, route, outcome = words[:4]
                    if outcome in {'ok', 'fail'} and re.search(
                            r'\brecorded ' + outcome + ' for ' + re.escape(provider + '/' + route) + r'\b', body):
                        state['outcomes'][provider + '/' + route] = outcome
    return state


def session_receipts(path):
    """This session's receipts, or None while the index is still catching up on a long transcript. A 397 MB one takes
    19 s to read against the hook's 10 s limit; read whole, the Stop hook was killed 1,627 times in a week
    (15-22 Dec 2026) and never got past byte 0. Each call now saves its progress and the next one continues."""
    import transcript_index
    if not path:
        return _receipt_init()
    try:
        return transcript_index.fold(path, 'connector-receipts', 5, _receipt_init, _receipt_step,
                                     budget_s=RECEIPT_BUDGET_S)[0]
    except transcript_index.Deferred:
        return None
    except Exception:
        try:
            if os.path.getsize(path) > MEMORY_FOLD_MAX:
                return None
        except OSError:
            pass
        return transcript_index.fold_memory(path, _receipt_init, _receipt_step)[0]


def _recent(recorded):
    """False for an outcome older than OUTCOME_MAX_AGE_S: replaying it would record a stale failure as today's."""
    try:
        at = datetime.datetime.fromisoformat(str(recorded.get('at') or '').replace('Z', '+00:00')).timestamp()
    except ValueError:
        return True
    return time.time() - at <= OUTCOME_MAX_AGE_S


def auth_problems(path):
    """Check actual human login/dashboard requests regardless of the prompt's skill match."""
    receipts = session_receipts(path)
    return [] if receipts is None else auth_state_problems(receipts)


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
            home = state.get('catalogOnly', {}).get(cap, [])
            if home:
                problems.append('connector ladder: ' + cap + ' home-only route(s) ' + ', '.join(home) +
                                ' require the approved home broker for reads. Report a missing exact '
                                'capability to your parent; the home owner diagnoses its declared routes '
                                'and owns any human login ask. Keep this worker keyless. '
                                'Do not demand a local record for home metadata.')
            missing = [route for route in routes if route not in state['outcomes']]
            successful = [route for route in routes if state['outcomes'].get(route) == 'ok']
            if missing:
                problems.append('connector ladder: ' + cap + ' route(s) ' + ', '.join(missing) + ' hold no recorded outcome')
            if successful:
                problems.append('connector ladder: use successful route(s) ' + ', '.join(successful) + ' before a human login ask; resolve the missing capability separately')
    return problems


# Outcome tracking stores route ids and error classes only, never tool arguments or returned data.
FAILURE = re.compile(r"(?im)^\s*(?:error[: ]|mcp (?:tool )?error\b|exit code [1-9]\d*\b|"
                     r"HTTP\s+[45]\d\d\b|(?:401|403|404)\b|not connected\b|server not found\b|"
                     r"(?:auto.mode|classifier).*deni|permission denied\b|unauthori[sz]ed\b|forbidden\b|"
                     r"auth(?:entication)? failed\b|(?:connector registry|route\b).*(?:quiet.window|refus|denied))")


def failure_code(response, failed=False):
    if isinstance(response, str):
        try:
            parsed = json.loads(response)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            return failure_code(parsed, failed)
        text = response[:4000]
    elif isinstance(response, list):
        codes = [failure_code(part, failed) for part in response if isinstance(part, (dict, str))]
        return next((code for code in codes if code), 'tool-failure' if failed else '')
    elif isinstance(response, dict):
        failed = failed or bool(response.get('isError') or response.get('is_error') or response.get('error'))
        if response.get('exit_code') not in (None, 0):
            failed = True
        status = response.get('status_code', response.get('statusCode'))
        if status in (401, 403, 404):
            return 'http-' + str(status)
        if not failed and ('isError' in response or 'is_error' in response):
            return ''
        return failure_code(response.get('error') or response.get('content') or response.get('output')
                            or response.get('text') or response.get('message') or '', failed)
    else:
        text = ''
    if not failed and not FAILURE.search(text):
        return ''
    for code, pattern in (('quiet-window', r'quiet.window'), ('classifier-denial', r'classifier|permission denied'),
                           ('not-connected', r'not connected|server not found'),
                           ('http-404', r'\b404\b'), ('http-401', r'\b401\b'), ('http-403', r'\b403\b'),
                           ('authentication', r'auth|forbidden')):
        if re.search(pattern, text, re.I):
            return code
    return 'tool-failure'


def declared_routes(cwd):
    identity = registry.read_identity()
    roots = registry.load_all(identity)
    boundary = registry.session_boundary(registry.origin(cwd), identity, cwd, roots)
    return [route for root in roots if registry.in_session(root, boundary) for route in registry.flat_routes(root)]


def tool_attempt(tool, data, cwd, declared=None):
    """Map an actual tool/explicit registry invocation to a capability and a unique route if known."""
    declared = declared_routes(cwd) if declared is None else declared
    explicit = None
    if tool in {'Bash', 'exec_command', 'functions.exec_command'}:
        command = str(data.get('command', data.get('cmd', '')))
        try:
            words = shlex.split(command)
        except ValueError:
            return None
        for i, word in enumerate(words):
            if Path(word).name == 'connector_registry.py' and len(words) > i + 3 and words[i + 1] in {'run', 'record'}:
                explicit = (words[i + 2], words[i + 3])
                break
        if explicit:
            matches = [route for route in declared if (route['provider'], route['route']) == explicit]
        else:
            program = Path(words[0]).name if words else ''
            matches = [route for route in declared if route.get('kind') == 'cli' and program in
                       {str((route.get('cli') or {}).get('name') or ''), route['name']}]

    elif tool.startswith('mcp__'):
        low = tool.lower()
        matches = []
        for route in declared:
            provider = route['provider'].lower()
            server = 'mcp__' + route['name'].lower() + '__'
            named = low.startswith(server)
            app = 'codex' in low and route.get('kind') == 'codex-app'
            hosted = 'codex' not in low and route.get('kind') == 'claude-connector'
            provider_match = bool(re.search(r'(?:^|[_-])' + re.escape(provider) + r'(?:[_-]|$)', low))
            if named or provider_match and (app or hosted):
                matches.append(route)
    else:
        return None
    if not matches:
        return None
    provider = matches[0]['provider']
    if len({route['provider'] for route in matches}) != 1:
        return None
    caps = sorted({cap for route in matches for cap in route['capabilities'] + route['alsoServes']})
    send = bool(re.search(r'(?:^|[_-])(?:send|post|reply|forward|upload|complete_file_upload)(?:[_-]|$)', tool, re.I))
    action = 'send' if send else 'read' if re.search(r'(?:^|[_-])(?:read|get|list|search|query|fetch)(?:[_-]|$)', tool, re.I) else ''
    relevant = [cap for cap in caps if action and action in cap.split('.')[1:]]
    cap = relevant[0] if len(relevant) == 1 else caps[0] if len(caps) == 1 else provider
    ordered, _, _ = registry.resolve(cap, cwd)
    ids = {route['provider'] + '/' + route['route'] for route in matches}
    # Account aliases may share a server name. Only a unique unblocked candidate can be auto-recorded.
    eligible = [route for route in ordered if route['provider'] + '/' + route['route'] in ids and not route['blocker']]
    route = eligible[0] if len(eligible) == 1 else matches[0] if len(matches) == 1 else None
    return {'capability': cap, 'provider': provider, 'route': route['route'] if route else '',
            'candidates': sorted(ids)}


def ladder_path(payload):
    import hashlib
    sid = str(payload.get('session_id') or '')
    if not sid:
        return None
    cwd = payload.get('cwd') or str(Path.cwd())
    ident = registry.read_identity()
    boundary = registry.session_boundary(registry.origin(cwd), ident, cwd)
    # Hash the opaque session id only; never an argument, result, key or credential value.
    name = hashlib.sha256(sid.encode()).hexdigest()[:24]
    return registry.identity_file().parent / 'state' / 'connector-ladders' / (boundary + '-' + name + '.json')


def ladder_state(payload):
    path = ladder_path(payload)
    try:
        events = json.loads(path.read_text()).get('events', {}) if path else {}
    except (OSError, ValueError):
        events = {}
    attempts, waits = {}, {}
    for event in events.values():
        cap = event['capability']
        if event['outcome'] == 'wait':
            waits[cap] = event
            continue
        waits.pop(cap, None)
        if event['route']:
            current = attempts.setdefault(event['capability'], {})
            if event['outcome'] == 'fail' and 'ok' in current.values():
                current.clear()  # a later action failure starts a fresh ladder, even after an earlier success
            current[event['provider'] + '/' + event['route']] = event['outcome']
    return {'events': events, 'attempts': attempts, 'waits': waits}


def next_route(capability, cwd, attempts, local_only=False):
    routes, _, project = registry.resolve(capability, cwd)
    for route in routes:
        key = route['provider'] + '/' + route['route']
        if key in attempts or route['blocker'] or local_only and route['state'] == 'catalog-only':
            continue
        if route.get('quietWindow') and registry.quiet_resume(route['quietWindow'], registry.quiet_now(), project):
            continue
        return route
    return None


def next_step(cap, route):
    key = route['provider'] + '/' + route['route']
    execution = route.get('execution', '')
    return ('Connector ladder REQUIRED NEXT STEP: resolve ' + cap + ', then use ' + key + ' [' + route['kind'] + ']'
            + (' via ' + execution if execution else '') + '. Record its actual outcome. '
            'Keep the same identity, requested action and approval scope; confirmed policy denials and quiet windows '
            'still apply. For a send, verify delivery before retrying to prevent duplicates. '
            'No hook grants access, approval or permission to bypass a denial.')


def quiet_step(attempt):
    target = (attempt['provider'] + ' ' + attempt['route']) if attempt['route'] else '<provider> <route>'
    return ('Connector wait: ' + attempt['capability'] + ' is in its quiet window; nothing was sent or recorded '
            'as a route failure. Use connector_registry.py run --wait ' + target + ' -- <same command>, or wait '
            'for the window to end; keep the same route, identity and approval scope.')


def observe_outcome(payload, declared=None):
    if payload.get('is_interrupt'):
        return ''
    cwd = payload.get('cwd') or str(Path.cwd())
    tool = str(payload.get('tool_name') or '')
    attempt = tool_attempt(tool, payload.get('tool_input') or {}, cwd, declared)
    if not attempt:
        return ''
    if attempt['capability'] == attempt['provider']:
        receipts = session_receipts(payload.get('transcript_path'))
        if receipts is None:
            return ''  # the action is unknown until the index catches up; the next Stop replays this result with it
        active = [cap for cap in receipts.get('resolved', {}) if cap.split('.')[0] == attempt['provider']]
        if active:
            attempt['capability'] = active[-1]
    event = payload.get('hook_event_name')
    failure = failure_code(payload.get('error') or payload.get('reason') or payload.get('tool_response'),
                           event in {'PostToolUseFailure', 'PermissionDenied'} or bool(payload.get('is_error')))
    outcome = 'wait' if failure == 'quiet-window' else 'fail' if failure else 'ok'
    path = ladder_path(payload)
    if not path:
        return ''
    path.parent.mkdir(parents=True, exist_ok=True)
    event_id = str(payload.get('tool_use_id') or payload.get('call_id') or
                   uuid.uuid4().hex)
    with registry.locked(path):
        state = ladder_state(payload)
        if event_id not in state['events']:
            if attempt['route']:
                key = attempt['provider'] + '/' + attempt['route']
                # Explicit record commands carry their own outcome; infer it only from a completed command.
                commands = list(registry_commands(str((payload.get('tool_input') or {}).get('command',
                                                     (payload.get('tool_input') or {}).get('cmd', '')))))
                manual = next((words for words in commands if words[0] == 'record' and len(words) >= 4), None)
                if manual and not failure:
                    outcome = manual[3]
                    if outcome == 'fail':
                        failure = 'recorded-failure'
                elif not manual and outcome != 'wait':
                    registry.record(attempt['provider'], attempt['route'], outcome, cwd,
                                    reason='automatic connector outcome: ' + (failure or 'successful tool result'),
                                    by='connector-hook')
                if outcome != 'wait':
                    state['attempts'].setdefault(attempt['capability'], {})[key] = outcome
            state['events'][event_id] = {**attempt, 'outcome': outcome, 'errorClass': failure}
            registry.write_json(path, {'events': state['events']})
    state = ladder_state(payload)
    if outcome == 'wait':
        return quiet_step(attempt)
    registry.connector_catalog(cwd)
    if not failure:
        return ''
    attempts = state['attempts'].get(attempt['capability'], {})
    route = next_route(attempt['capability'], cwd, attempts)
    detail = '' if attempt['route'] else ' Route identity is ambiguous; record the exact attempted route explicitly. '
    return detail + (next_step(attempt['capability'], route) if route else
                     'Connector ladder: no untried currently usable route remains for ' + attempt['capability'] +
                     '. Report the recorded outcomes and the exact human-only or policy blocker.')


def blocked_problems(payload):
    cwd = payload.get('cwd') or str(Path.cwd())
    text = str(payload.get('last_assistant_message') or '')
    started = time.monotonic()
    receipts = session_receipts(payload.get('transcript_path'))
    if receipts is None:
        return []
    # Pre-tool hook rejections fire no PostToolUseFailure. Fold their actual transcript results too.
    known = ladder_state(payload)['events']
    declared = None  # read once per Stop: a result that is no connector call is never saved, so each Stop replays it
    for uid, recorded in receipts.get('toolEvents', {}).items():
        if uid in known or not _recent(recorded):
            continue
        if time.monotonic() - started > REPLAY_BUDGET_S:
            break  # each replayed outcome is saved, so the next Stop continues from here
        declared = declared_routes(cwd) if declared is None else declared
        observe_outcome(dict(recorded, cwd=cwd, session_id=payload.get('session_id'),
                             transcript_path=payload.get('transcript_path'), hook_event_name='PostToolUse'), declared)
    if not text:
        text = receipts.get('reply', '')
    # By sentence: a "can't" about a layout says nothing of the service that the next sentence names.
    lines = [line for line in re.split(r"\n|(?<=[.!?;])\s+", text) if re.search(
        r"\b(?:blocked|unavailable|cannot|can't|not connected)\b|\bno (?:production |prod )?routes\b", line, re.I)
        and not re.search(r"\b(?:not blocked|no longer blocked|unblocked)\b", line, re.I)]
    if not lines:
        return []
    state = ladder_state(payload)
    catalog = registry.connector_catalog(cwd)
    providers_known = {item['provider'] for item in catalog.get('routes', {}).values()}
    problems = []
    for line in lines:
        named = {name for name in providers_known if re.search(r'(?<![\w-])' + re.escape(name) + r'(?![\w-])', line, re.I)}
        caps = {cap for cap in set(state['attempts']) | set(state['waits']) if cap.split('.')[0] in named}
        if named:
            action = 'send' if re.search(r'\b(?:send|post|reply)\b', line, re.I) else 'read' if re.search(r'\bread\b', line, re.I) else ''
            exact = {name + '.' + action for name in named if action and name + '.' + action in catalog.get('capabilities', {})}
            caps = exact or caps or named
        elif re.search(r'\b(?:send|read|connector|route)\b', line, re.I):
            caps = set(state['attempts']) | set(state['waits'])
        for cap in sorted(caps):
            if cap in state['waits']:
                problems.append(quiet_step(state['waits'][cap]))
                continue
            attempts = state['attempts'].get(cap, {})
            if 'ok' in attempts.values():
                continue
            # Imported metadata is not an executable local provider record. A worker cannot
            # satisfy `record` for it; the approved home-broker path remains advisory guidance.
            route = next_route(cap, cwd, attempts, local_only=True)
            if route:
                problems.append(next_step(cap, route))
    return list(dict.fromkeys(problems))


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
    if not matched and (state is None or state['browserSeen'] or not known):
        return None
    target = ', '.join(sorted(matched)) or 'the service capability'
    return (f'Connector-first: resolve {target} first; use API/CLI/MCP routes before browser service reads, '
            'and record failures before a browser fallback; UI walks stay available (rules/connectors.md).')


def providers(cwd, remote=None):
    """Same-boundary provider metadata (the session profile's own root, else its class root, plus common).
    Never open a key, browser or network connection."""
    identity = registry.read_identity()
    roots = registry.load_all(identity)
    boundary = registry.session_boundary(registry.origin(cwd) if remote is None else remote, identity, cwd, roots)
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


def failure_problem(provider, cwd, resolver_text=None, remote=None):
    routes, _, project = registry.resolve(provider, cwd, remote=remote, _with_repo_files=remote is None)
    api = [route for route in routes if route['kind'] in API_KINDS]
    if not api:
        return None
    if remote is not None and not project:
        return f'{provider}: cannot bind API route failures to the verified destination project'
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


def brief_problem(text, cwd, remote=None):
    # Treat each instruction separately; a negative opener cannot hide the next instruction.
    chunks = re.split(r'\n|(?<=[.!?;])\s+', text)
    active = [chunk for chunk in chunks
              if not re.match(r"\s*(?:[-*]\s*)?(?:do not|don't|never)\b", chunk, re.I)]
    if not any(PATH_WORDS.search(chunk) or URL.search(chunk) for chunk in active):
        return None
    for provider, hosts in providers(cwd, remote).items():
        for chunk in active:
            urls = URL.findall(chunk)
            named = re.search(r'(?<![\w-])' + re.escape(provider) + r'(?![\w-])', chunk, re.I)
            vendor_url = any(host_matches(url, hosts) for url in urls)
            dashboard = re.search(r'\bdashboard\b', chunk, re.I)
            named_path = named and (dashboard or PATH_WORDS.search(chunk) and INTO.search(chunk) and not urls)
            if vendor_url or named_path:
                problem = failure_problem(provider, cwd, resolver_text=text, remote=remote)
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
            options = tokens[i + 1:-1]
            def option(flag):
                for pos, value in enumerate(options):
                    if value.startswith(flag+'='):
                        return value[len(flag)+1:]
                    if value == flag:
                        return options[pos+1] if pos+1 < len(options) else ''
                return None
            from worker_launch import foreign_checkout, registered_origin
            name, path, on = option('--repo'), option('--cwd'), option('--on')
            target = str(Path(cwd) / Path(path or '.').expanduser())
            foreign = foreign_checkout(target) if not on else None
            if name is not None or foreign:
                try:
                    origin = registered_origin(name if name is not None else foreign[2])
                except ValueError as exc:
                    return str(exc)
                problem = brief_problem(tokens[-1], '', remote=origin)
            elif on and on != 'here' and path and Path(path).expanduser().is_absolute():
                # Only the launcher can inspect this explicit destination checkout.
                problem = None
            else:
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
