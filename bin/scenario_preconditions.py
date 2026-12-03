#!/usr/bin/env python3
"""Check freshly read scenario state before a walk step. No network calls or resets.

Table: {scenario: {tier, account_kind, switches, stripe_active, revenuecat_active?}}.
Observation: {account, step, revision, environment: "test", account_kind,
  mirror: "ok", switches: {...}, sources: {entitlement: {...}, stripe: {...}}}.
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
"""
import argparse
import datetime as dt
import json
from pathlib import Path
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
    for field in ('tier', 'account_kind', 'switches', 'stripe_active'):
        if field not in required:
            errors.append('table missing ' + field)
    if required.get('account_kind') not in ('fresh', 'existing'):
        errors.append('table account_kind must be fresh or existing')
    if required.get('tier') is not None and (not isinstance(required['tier'], str) or not required['tier']):
        errors.append('table tier must be a nonempty string or explicit null')
    if required.get('stripe_active') is not None and type(required['stripe_active']) is not bool:
        errors.append('table stripe_active must be boolean or explicit null')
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
    names = ['entitlement', 'stripe']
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('table', 'scenario', 'observation', 'account', 'step', 'revision', 'started-at'):
        parser.add_argument('--' + name, required=True)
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
    print('PASS: scenario preconditions match this step')
    return 0


if __name__ == '__main__':
    sys.exit(main())
