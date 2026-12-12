#!/usr/bin/env python3
"""Check freshly read scenario state before a walk step. No network calls or resets.

Table: {scenario: {tier, account_kind, switches, stripe_active, state, entry,
                  signed_in, onboarding_complete, steps: {step: {route, ...overrides}}, revenuecat_active?}}.
Observation: {account, step, revision, environment: "test", account_kind,
  mirror: "ok", switches: {...}, route, sources: {backend: {state: {...}},
  runtime: {signed_in: bool, onboarding_complete: bool}, entitlement: {...}, stripe: {...}}}.
Every source holds account, environment, observed_at (UTC ISO timestamp), revision,
complete: true and its tier (entitlement) or active (provider). Stripe also holds
test_mode: true. RevenueCat, when named by the scenario, has the same provider shape.
Read all subscription pages; active means any subscription the app treats as held,
including one scheduled to cancel. The project adapter owns that classification.
Use opaque local account aliases. Never put credentials or production records here.
For a project with no entitlement model or Stripe integration, set tier or
stripe_active to null and supply not_applicable: true plus absence_evidence on
that source. A guest without a customer in a billing project still needs a real
test-provider lookup, not N/A. For zero required switches only, mirror can be
not-applicable with runtime.mirror_absence_evidence; skipped/failed always stop.
--handoff-message DRAFT --session-id NATIVE_ID binds the exact draft to fresh
proof in cwd/.context/scenario-handoffs/. The Stop adapter revalidates it.

Observed rows: `observe --table T --scenario S --account A --step ST --revision R --out FILE`
runs the scenario's declared `reads` ({source: {argv: [...]}} or {source: {not_applicable: true,
absence_evidence: "..."}}) itself, with no shell, and writes the observation. Each read prints one JSON
object (environment, complete, and the source's own fields; runtime also route, switches, mirror,
account_kind). observe stamps account, revision, observed_at, the sha256 of the output and of the declared
read; checks accept only rows so stamped, so an agent-typed or stale row stops. Not-applicable comes only
from the table. A read must be read-only: argv[0] is not a shell, interpreter or wrapper, no token is a
write verb or write flag, and the first two arguments hold a read verb (get, list, read, show, status,
retrieve, view, describe), or the program is curl or `gh api` with no write flag. There is no
registry-level verb check to reuse (connector_registry.py only flags whole routes readOnly), so this
allowlist is the guard; extend it by test, never by agent flag.
"""
import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

READ_VERBS = {'get', 'list', 'read', 'show', 'status', 'retrieve', 'view', 'describe'}
NOT_A_READER = {'sh', 'bash', 'zsh', 'dash', 'fish', 'env', 'sudo', 'xargs', 'eval', 'exec', 'nohup', 'time',
                'python', 'python3', 'node', 'ruby', 'perl', 'php', 'osascript', 'ssh', 'rm', 'mv', 'cp',
                'touch', 'tee', 'dd', 'kill', 'open'}
WRITE_TOKENS = {'create', 'update', 'delete', 'remove', 'rm', 'put', 'post', 'patch', 'cancel', 'reset',
                'set', 'write', 'insert', 'drop', 'apply', 'push', 'run', 'exec', 'confirm', 'capture',
                'refund', 'void', 'pay', 'send', 'upload', 'merge', 'close', 'archive', 'revoke', 'resume'}
WRITE_FLAGS = ('-x', '--request', '-d', '--data', '--data-raw', '--data-binary', '--data-urlencode', '-f', '--field',
               '--raw-field', '-t', '--upload-file', '--form', '--input', '--method', '-o', '--output', '-k')
STAMPED = {'account', 'revision', 'observed_at', 'observe'}


def stamp(value):
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp needs a timezone')
    return parsed


def assert_preconditions(table, scenario, observed, *, account, step, revision, started_at, now=None,
                         require_observe=True):
    """Return reasons to STOP; missing, stale and unknown evidence fails closed."""
    errors = []
    now = now or dt.datetime.now(dt.timezone.utc)
    required = table.get(scenario)
    if not isinstance(required, dict):
        return ['scenario missing from precondition table']
    steps = required.get('steps')
    if not isinstance(steps, dict) or not isinstance(steps.get(step), dict):
        return ['step missing from the scenario precondition table']
    current = steps[step]
    permitted = {'route', 'signed_in', 'onboarding_complete', 'entry_auth', 'state', 'tier',
                 'stripe_active', 'revenuecat_active', 'switches'}
    if set(current) - permitted:
        return ['scenario step contains unsupported expectation fields']
    required = {**required, **{k: v for k, v in current.items() if k not in ('state', 'switches')}}
    for field in ('state', 'switches'):
        if field in current:
            if not isinstance(current[field], dict) or not isinstance(required.get(field), dict):
                return ['scenario step ' + field + ' must be a map']
            required[field] = {**required[field], **current[field]}
    for field in ('tier', 'account_kind', 'switches', 'stripe_active', 'state', 'entry', 'signed_in', 'onboarding_complete'):
        if field not in required:
            errors.append('table missing ' + field)
    if required.get('account_kind') not in ('fresh', 'existing'):
        errors.append('table account_kind must be fresh or existing')
    if required.get('tier') is not None and (not isinstance(required['tier'], str) or not required['tier']):
        errors.append('table tier must be a nonempty string or explicit null')
    if required.get('stripe_active') is not None and type(required['stripe_active']) is not bool:
        errors.append('table stripe_active must be boolean or explicit null')
    state = required.get('state')
    if not isinstance(state, dict):
        errors.append('table state must contain the exact backend preconditions')
        state = {}
    entry_auth = required.get('entry_auth') is True
    if entry_auth and (required.get('signed_in') is not False or required.get('account_kind') != 'existing' or not state):
        errors.append('entry authentication needs a prepared existing account and signed-out client')
    if not isinstance(required.get('entry'), str) or not required['entry'].strip():
        errors.append('table must name the scenario entry')
    if not isinstance(current.get('route'), str) or not current['route'].strip():
        errors.append('scenario step must name its current route')
    if step == next(iter(steps)) and current.get('route') != required.get('entry'):
        errors.append('first step must start at the scenario entry')
    if observed.get('route') != current.get('route'):
        errors.append('runtime is not at the expected step route')
    if type(required.get('signed_in')) is not bool:
        errors.append('table signed_in must be boolean')
    switches = required.get('switches')
    if not isinstance(switches, dict):
        errors.append('table switches must be a map')
        switches = {}
    for field, value in (('account', account), ('step', step), ('revision', revision),
                         ('environment', 'test'), ('account_kind', required.get('account_kind'))):
        if observed.get(field) != value:
            errors.append('observation mismatch: ' + field)
    # The mirror itself is evidence, not an optional seed convenience.
    sources = observed.get('sources', {})
    runtime = sources.get('runtime', {})
    absence = runtime.get('onboarding_absence_evidence')
    no_onboarding = (runtime.get('onboarding_not_applicable') is True and
                     isinstance(absence, str) and bool(absence.strip()))
    if (type(required.get('onboarding_complete')) is not bool and
            not (required.get('onboarding_complete') is None and (entry_auth or no_onboarding))):
        errors.append('onboarding completion or explicit absence is unproved')
    mirror_absence = sources.get('runtime', {}).get('mirror_absence_evidence')
    no_mirror = (not switches and observed.get('mirror') == 'not-applicable' and
                 isinstance(mirror_absence, str) and bool(mirror_absence.strip()))
    if observed.get('mirror') != 'ok' and not no_mirror:
        errors.append('production switch mirror failed or skipped')
    for name, value in switches.items():
        if value is None:
            errors.append('table required switch cannot be unset: ' + name)
        actual = observed.get('switches', {}).get(name)
        if type(actual) is not type(value) or actual != value:
            errors.append('required switch missing or wrong: ' + name)
    if sources.get('runtime', {}).get('signed_in') is not required.get('signed_in'):
        errors.append('runtime signed-in state mismatch')
    if entry_auth and sources.get('runtime', {}).get('auth_gate') is not True:
        errors.append('runtime is not at the scenario entry authentication gate')
    if sources.get('runtime', {}).get('onboarding_complete') is not required.get('onboarding_complete'):
        errors.append('runtime onboarding state mismatch')
    for name, value in state.items():
        actual = sources.get('backend', {}).get('state', {}).get(name)
        if value is None or type(actual) is not type(value) or actual != value:
            errors.append('backend scenario state mismatch: ' + name)
    names = ['backend', 'entitlement', 'stripe']
    if 'revenuecat_active' in required:
        if required['revenuecat_active'] is not None and type(required['revenuecat_active']) is not bool:
            errors.append('table revenuecat_active must be boolean or explicit null')
        names.append('revenuecat')
    try:
        start = stamp(started_at)
        if not dt.timedelta(0) <= now - start <= dt.timedelta(minutes=5):
            errors.append('step preflight is future-dated or older than five minutes')
    except (ValueError, TypeError, AttributeError):
        return errors + ['invalid step preflight timestamp']
    for name in ['runtime'] + names:
        source = sources.get(name, {})
        if not isinstance(source, dict):
            source = {}
        for field, value in (('account', account), ('environment', 'test'),
                             ('revision', revision), ('complete', True)):
            if type(source.get(field)) is not type(value) or source.get(field) != value:
                errors.append(name + ' missing or mismatched ' + field)
        try:
            if not start <= stamp(source.get('observed_at')) <= now:
                errors.append(name + ' was not re-read for this step')
        except (ValueError, TypeError, AttributeError):
            errors.append(name + ' has no valid read timestamp')
        expectation = required.get('tier' if name == 'entitlement' else name + '_active')
        if name == 'backend':
            continue
        if name != 'runtime' and expectation is None:
            evidence = source.get('absence_evidence')
            if (source.get('not_applicable') is not True or not isinstance(evidence, str) or
                    not evidence.strip()):
                errors.append(name + ' absence from this project unproved')
            continue
        if name == 'entitlement':
            if not required.get('tier') or source.get('tier') != required['tier']:
                errors.append('entitlement tier mismatch')
        elif name in ('stripe', 'revenuecat'):
            if source.get('test_mode') is not True:
                errors.append(name + ' test environment unproved')
            if type(source.get('active')) is not bool or source.get('active') != required.get(name + '_active'):
                errors.append(name + ' subscription mismatch')
    if require_observe:
        errors += observed_errors(required, observed, names)
    return errors


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def read_is_safe(read):
    """True only for an argv list that cannot write: see the module docstring."""
    argv = read.get('argv') if isinstance(read, dict) else None
    if not isinstance(argv, list) or len(argv) < 2 or not all(isinstance(a, str) and a for a in argv):
        return False
    program = Path(argv[0]).name.lower()
    if program in NOT_A_READER:
        return False
    words = [a.lower() for a in argv[1:]]
    if any(w in WRITE_TOKENS for w in words) or any(w == f or w.startswith(f + '=') for w in words for f in WRITE_FLAGS):
        return False
    if any(w.startswith('-') and not w.startswith('--') and len(w) > 2 and w[:2] in ('-x', '-d', '-f') for w in words):
        return False
    return bool(READ_VERBS & set(words[:2])) or program == 'curl' or (program == 'gh' and words[0] == 'api')


def observe(table, scenario, *, account, step, revision, now=None):
    """Run the table's declared reads and return a stamped observation; raise ValueError on any refusal."""
    row = table.get(scenario) if isinstance(table, dict) else None
    reads = row.get('reads') if isinstance(row, dict) else None
    if not isinstance(reads, dict) or not reads:
        raise ValueError('scenario declares no reads: add a reads map {source: argv of a read-only command} to the table')
    names = ['runtime', 'backend', 'entitlement', 'stripe'] + (['revenuecat'] if 'revenuecat_active' in row else [])
    sources = {}
    for name in names:
        read = reads.get(name)
        if not isinstance(read, dict):
            raise ValueError('no declared read for ' + name)
        if read.get('not_applicable') is True:
            evidence = read.get('absence_evidence')
            if name in ('runtime', 'backend') or not isinstance(evidence, str) or not evidence.strip():
                raise ValueError('invalid not-applicable declaration for ' + name)
            body = dict(not_applicable=True, absence_evidence=evidence, environment='test', complete=True)
            mark = dict(declared_sha256=digest(read), read_sha256=digest(body), not_applicable=True)
        else:
            if not read_is_safe(read):
                raise ValueError('declared read for ' + name + ' is not a read-only command')
            try:
                run = subprocess.run(read['argv'], capture_output=True, text=True, timeout=60, shell=False)
                body = json.loads(run.stdout) if run.returncode == 0 else None
            except (OSError, ValueError, subprocess.SubprocessError):
                body = None
            if not isinstance(body, dict) or STAMPED & set(body):
                raise ValueError('read for ' + name + ' failed or did not print one JSON object')
            mark = dict(declared_sha256=digest(read), read_sha256=digest(body))
        stamped_at = (now or dt.datetime.now(dt.timezone.utc)).isoformat()
        sources[name] = dict(body, account=account, revision=revision, observed_at=stamped_at, observe=mark)
    runtime = sources['runtime']
    observation = dict(account=account, step=step, revision=revision, environment=runtime.get('environment'))
    for key in ('route', 'switches', 'mirror', 'account_kind'):
        if key in runtime:
            observation[key] = runtime[key]
    observation['sources'] = sources
    return observation


def observed_errors(required, observed, names):
    """Accept only rows stamped by observe, bound to the table's declared reads and to the output hash."""
    errors, reads = [], required.get('reads')
    reads = reads if isinstance(reads, dict) else {}
    sources = observed.get('sources', {})
    for name in ['runtime'] + names:
        source, declared = sources.get(name), reads.get(name)
        mark = source.get('observe') if isinstance(source, dict) else None
        if not isinstance(mark, dict) or not isinstance(declared, dict):
            errors.append(name + ' was not stamped by observe: run scenario_preconditions.py observe (references/testing-strategy.md § Scenario preconditions)')
            continue
        body = {k: v for k, v in source.items() if k not in STAMPED}
        if mark.get('declared_sha256') != digest(declared):
            errors.append(name + ' read is not the one the table declares')
        if mark.get('read_sha256') != digest(body):
            errors.append(name + ' read hash does not match its stamped output')
        if (declared.get('not_applicable') is True) != (mark.get('not_applicable') is True) or (
                source.get('not_applicable') is True and not declared.get('not_applicable') is True):
            errors.append(name + ' not-applicable must come from the table')
    runtime = sources.get('runtime')
    if isinstance(runtime, dict):
        for key in ('route', 'switches', 'mirror', 'account_kind'):
            if observed.get(key) != runtime.get(key):
                errors.append('observation ' + key + ' differs from the stamped runtime read')
    return errors


def message_digest(message):
    return hashlib.sha256(message.strip().encode()).hexdigest()


def handoff_packet_path(cwd, session_id):
    return Path(cwd) / '.context/scenario-handoffs' / (message_digest(session_id) + '.json')


def walk_context_path(cwd, session_id):
    return Path(cwd) / '.context/scenario-walks' / (message_digest(session_id) + '.json')


def begin_walk(cwd, session_id, table, scenario):
    """Activate only this native session's walk; no state assertion is implied."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError('native session identity is required')
    table = Path(table).resolve()
    rows = json.loads(table.read_text())
    if not isinstance(rows, dict) or not isinstance(rows.get(scenario), dict):
        raise ValueError('scenario is missing from the table')
    context = dict(version=1, session_id=session_id, table=str(table), scenario=scenario)
    destination = walk_context_path(cwd, session_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    handoff_packet_path(cwd, session_id).unlink(missing_ok=True)
    destination.write_text(json.dumps(context))


def end_walk(cwd, session_id):
    """Retire this session's context and proof without changing another session."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError('native session identity is required')
    walk_context_path(cwd, session_id).unlink(missing_ok=True)
    handoff_packet_path(cwd, session_id).unlink(missing_ok=True)


def reviewer_has_active_item(cwd):
    """A Reviewer serving a named belt item cannot omit begin-walk to escape the gate."""
    for path in (Path(cwd) / '.context').glob('*-plan.md'):
        try:
            text = path.read_text()
        except OSError:
            continue
        reviewer = bool(re.search(r'(?im)^\s*(?:[-*]\s*)?role:\s*reviewer\b', text))
        for block in re.findall(r'^```dashboard-state\s*\n(.*?)^```\s*$', text, re.M | re.S):
            try:
                state = json.loads(block)
                reviewer = reviewer or (isinstance(state, dict) and state.get('role') == 'reviewer')
            except ValueError:
                continue
        belt = re.search(r'(?ims)^##\s+Review belt\s*$\n(.*?)(?=^##\s|\Z)', text)
        current = re.search(r'(?im)^[ \t]*(?:\*\*)?Current:[ \t]*(.*)$', belt[1]) if belt else None
        if reviewer and current:
            item = current[1].strip().strip('*` ').split('·', 1)[0].strip()
            if item and not re.match(r'(?i)^(?:none|idle|done|held)\b', item):
                return True
    return False


def is_walk_step(message):
    # Examples in code/quotes are task data, not a handed step.
    message = re.sub(r'```.*?```', '', message, flags=re.S)
    message = '\n'.join(line for line in message.splitlines() if not line.lstrip().startswith('>'))
    plain = message.replace('**', '')
    return bool(re.search(r'(?im)^\s*(?:[-*]\s*)?Do\s*:', plain) and
                re.search(r'(?im)^\s*(?:[-*]\s*)?Expect\s*:', plain))


def handoff_errors(payload):
    """Check a scoped walk at Stop; ordinary manual setup does not activate a test walk."""
    message = payload.get('last_assistant_message') or ''
    if not isinstance(message, str) or not is_walk_step(message):
        return []
    cwd = Path(payload.get('cwd') or '.')
    session_id = payload.get('session_id')
    known_session = isinstance(session_id, str) and bool(session_id.strip())
    context_path = walk_context_path(cwd, session_id) if known_session else None
    has_context = bool(context_path and (context_path.exists() or context_path.is_symlink()))
    if not has_context and not reviewer_has_active_item(cwd):
        return []
    try:
        if not known_session:
            return ['walk proof needs the native host session identity']
        context = None
        if has_context:
            context = json.loads(context_path.read_text())
            if (not isinstance(context, dict) or type(context.get('version')) is not int or
                    context['version'] != 1 or context.get('session_id') != session_id or
                    not isinstance(context.get('table'), str) or not context['table'].strip() or
                    not isinstance(context.get('scenario'), str) or not context['scenario'].strip()):
                return ['active walk context is malformed; repair it before handing a step']
        packet = json.loads(handoff_packet_path(cwd, session_id).read_text())
        if (packet.get('version') != 1 or packet.get('session_id') != session_id or
                packet.get('message_sha256') != message_digest(message)):
            return ['walk message has no matching scenario handoff proof']
        table_path, observed_path = Path(packet['table']), Path(packet['observation'])
        if context and (table_path.resolve() != Path(context['table']).resolve() or
                        packet.get('scenario') != context['scenario']):
            return ['walk proof belongs to another active scenario or table']
        table_bytes, observed_bytes = table_path.read_bytes(), observed_path.read_bytes()
        if (hashlib.sha256(table_bytes).hexdigest() != packet['table_sha256'] or
                hashlib.sha256(observed_bytes).hexdigest() != packet['observation_sha256']):
            return ['scenario requirements or observations changed after the handoff check']
        return assert_preconditions(json.loads(table_bytes), packet['scenario'], json.loads(observed_bytes),
                    account=packet['account'], step=packet['step'], revision=packet['revision'],
                    started_at=packet['started_at'])
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return ['walk step needs fresh scenario_preconditions.py --handoff-message proof before sending']


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ('begin-walk', 'end-walk'):
        lifecycle = argparse.ArgumentParser(description='Activate or retire this native session\'s scenario walk')
        lifecycle.add_argument('--session-id', required=True)
        if argv[0] == 'begin-walk':
            lifecycle.add_argument('--table', required=True)
            lifecycle.add_argument('--scenario', required=True)
        command = argv.pop(0)
        args = lifecycle.parse_args(argv)
        try:
            if command == 'begin-walk':
                begin_walk(Path.cwd(), args.session_id, args.table, args.scenario)
            else:
                end_walk(Path.cwd(), args.session_id)
        except (OSError, ValueError, TypeError):
            print('STOP: could not update this native session\'s walk context', file=sys.stderr)
            return 1
        print('PASS: walk context ' + ('active' if command == 'begin-walk' else 'retired'))
        return 0
    if argv and argv[0] == 'observe':
        argv.pop(0)
        run = argparse.ArgumentParser(description='Run the scenario\'s declared reads and stamp the observation')
        for name in ('table', 'scenario', 'account', 'step', 'revision', 'out'):
            run.add_argument('--' + name, required=True)
        args = run.parse_args(argv)
        try:
            observation = observe(json.loads(Path(args.table).read_text()), args.scenario,
                                  account=args.account, step=args.step, revision=args.revision)
            Path(args.out).write_text(json.dumps(observation))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            print('STOP: observe refused or failed: ' + (str(exc) if isinstance(exc, ValueError) else 'unreadable evidence'),
                  file=sys.stderr)
            return 1
        print('PASS: observed ' + ', '.join(sorted(observation['sources'])) + ' and stamped the rows')
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('table', 'scenario', 'observation', 'account', 'step', 'revision', 'started-at'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--handoff-message', help='exact drafted Do/Expect message to bind to this check')
    parser.add_argument('--session-id', help='native host session identity for a handed walk message')
    args = parser.parse_args(argv)
    try:
        errors = assert_preconditions(json.loads(Path(args.table).read_text()), args.scenario,
                                      json.loads(Path(args.observation).read_text()),
                                      account=args.account, step=args.step, revision=args.revision,
                                      started_at=args.started_at)
    except (OSError, ValueError, TypeError, AttributeError):
        errors = ['unreadable or malformed precondition evidence']
    if errors:
        print('STOP: scenario preconditions failed', file=sys.stderr)
        for error in errors:
            print('- ' + error, file=sys.stderr)
        return 1
    if args.handoff_message:
        try:
            message = Path(args.handoff_message).read_text()
            if not is_walk_step(message) or not args.session_id:
                raise ValueError('not a Do/Expect walk message')
            packet = {key: getattr(args, key) for key in ('scenario', 'account', 'step', 'revision', 'started_at')}
            packet.update(version=1, session_id=args.session_id, message_sha256=message_digest(message))
            for key in ('table', 'observation'):
                path = Path(getattr(args, key)).resolve()
                packet[key] = str(path)
                packet[key + '_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
            destination = handoff_packet_path(Path.cwd(), args.session_id)
            destination.parent.mkdir(parents=True, exist_ok=True)
            begin_walk(Path.cwd(), args.session_id, args.table, args.scenario)
            destination.write_text(json.dumps(packet))
        except (OSError, ValueError):
            print('STOP: could not bind the exact walk message to its scenario proof', file=sys.stderr)
            return 1
    print('PASS: scenario preconditions match this step')
    return 0


if __name__ == '__main__':
    sys.exit(main())
