#!/usr/bin/env python3
"""Silent startup connector catalogs and route outcome recording.

One note only: a claude.ai connector that is not connected ('Server not found') gets its fresh start as the next step of a read.

Record actual outcomes, including the existing bounded Stop replay. This callback
grants no login, spend, retry or production-write approval.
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
                yield registry.route_words(words[1:])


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
            if Path(word).name == 'connector_registry.py' and len(words) > i + 2 and words[i + 1] in {'run', 'record'}:
                named = registry.route_words(words[i + 1:])
                if len(named) > 2:
                    explicit = (named[1], named[2])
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


def fresh_start(attempt, cwd):
    """The next step after a dead claude.ai connector: the ladder's fresh start of that route, '' when it has none."""
    routes, _, _ = registry.resolve(attempt['capability'], cwd, fresh=True)
    for route in routes:
        base = route['provider'] + '/' + route['route'][:-len(registry.FRESH)]
        if route['kind'] == 'claude-fresh' and base in attempt['candidates'] and not route['blocker']:
            return ('This chat\'s claude.ai connector does not answer (not connected). Next step, before any /mcp or '
                    '/login ask: a fresh start, because connectors load when a session starts.\n' + '\n'.join(route['recipe'])
                    + '\nRecord its outcome as ' + route['provider'] + '/' + route['route'] + '.')
    return ''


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
            if tool.startswith('mcp__claude_ai_') and failure == 'not-connected':  # the connection, not a missing item
                note = fresh_start(attempt, cwd)
            else:
                note = ''
        else:
            note = ''
    registry.connector_catalog(cwd)
    return note


def record_outcomes(payload):
    """Silently preserve actual pre-tool refusal receipts; never judge or continue a final reply."""
    cwd = payload.get('cwd') or str(Path.cwd())
    started = time.monotonic()
    receipts = session_receipts(payload.get('transcript_path'))
    if receipts is None:
        return None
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
    return None


















def hook(payload):
    """Silent connector records; shared with the pending removal of the frontend guard."""
    event = payload.get('hook_event_name')
    if event in {'SessionStart', 'SubagentStart'}:
        cwd = payload.get('cwd') or str(Path.cwd())
        context = registry.catalog_context(cwd)
        if context:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': context}}))
        return
    if event == 'Stop':
        record_outcomes(payload)
        return
    if event not in {'PostToolUse', 'PostToolUseFailure', 'PermissionDenied'}:
        return
    cwd = payload.get('cwd') or str(Path.cwd())
    registry.refresh_changed_catalogs(cwd)
    if payload.get('tool_name') not in {'Edit', 'Write', 'apply_patch'}:
        note = observe_outcome(payload)
        if note:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': note}}))


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['hook']:
        try:
            payload = json.load(sys.stdin)
            if isinstance(payload, dict):
                hook(payload)
        except Exception as error:
            try:
                from config_events import record_hook_error
                record_hook_error('bin/connector_fallback.py', error)
            except Exception:
                pass
