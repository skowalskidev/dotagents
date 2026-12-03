#!/usr/bin/env python3
"""Check freshly read scenario state before a walk step. No network calls or resets.

Table: {scenario: {tier, account_kind, switches, stripe_active, state, entry,
                  signed_in, onboarding_complete, revenuecat_active?}}.
Observation: {account, step, revision, environment: "test", account_kind,
  mirror: "ok", switches: {...}, entry, sources: {backend: {state: {...}},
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
"""
import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import sys


def stamp(value):
    parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timestamp needs a timezone')
    return parsed


def assert_preconditions(table, scenario, observed, *, account, step, revision, started_at, now=None):
    """Return reasons to STOP; missing, stale and unknown evidence fails closed."""
    errors = []
    now = now or dt.datetime.now(dt.timezone.utc)
    required = table.get(scenario)
    if not isinstance(required, dict):
        return ['scenario missing from precondition table']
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
    if (required.get('tier') is not None and type(required.get('onboarding_complete')) is not bool and
            not (entry_auth and required.get('onboarding_complete') is None)):
        errors.append('table must specify onboarding_complete')
    if not isinstance(required.get('entry'), str) or not required['entry'].strip():
        errors.append('table must name the scenario entry')
    if observed.get('entry') != required.get('entry'):
        errors.append('runtime is not at the scenario entry')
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
    if (required.get('onboarding_complete') is not None and
            sources.get('runtime', {}).get('onboarding_complete') is not required['onboarding_complete']):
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
    return errors


def message_digest(message):
    return hashlib.sha256(message.strip().encode()).hexdigest()


def handoff_packet_path(cwd, session_id):
    return Path(cwd) / '.context/scenario-handoffs' / (message_digest(session_id) + '.json')


def is_walk_step(message):
    # Examples in code/quotes are task data, not a handed step.
    message = re.sub(r'```.*?```', '', message, flags=re.S)
    message = '\n'.join(line for line in message.splitlines() if not line.lstrip().startswith('>'))
    plain = message.replace('**', '')
    return bool(re.search(r'(?im)^\s*(?:[-*]\s*)?Do\s*:', plain) and
                re.search(r'(?im)^\s*(?:[-*]\s*)?Expect\s*:', plain))


def handoff_errors(payload):
    """Re-run the actual checker at Stop; a claimed PASS or old packet never substitutes."""
    message = payload.get('last_assistant_message') or ''
    if not isinstance(message, str) or not is_walk_step(message):
        return []
    try:
        session_id = payload.get('session_id')
        if not isinstance(session_id, str) or not session_id:
            return ['walk proof needs the native host session identity']
        packet = json.loads(handoff_packet_path(payload.get('cwd') or '.', session_id).read_text())
        if (packet.get('version') != 1 or packet.get('session_id') != session_id or
                packet.get('message_sha256') != message_digest(message)):
            return ['walk message has no matching scenario handoff proof']
        table_path, observed_path = Path(packet['table']), Path(packet['observation'])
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
            destination.write_text(json.dumps(packet))
        except (OSError, ValueError):
            print('STOP: could not bind the exact walk message to its scenario proof', file=sys.stderr)
            return 1
    print('PASS: scenario preconditions match this step')
    return 0


if __name__ == '__main__':
    sys.exit(main())
