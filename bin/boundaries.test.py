#!/usr/bin/env python3
"""boundaries.py: profiles resolve a repo to exactly one company or client, with its own login homes."""
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import boundaries as b  # noqa: E402

FAILS = []


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


# Legacy overlay (no `profiles`): the two profiles derive from workOrgMatch, exactly as before.
legacy = {'workOrgMatch': 'AcmeCorp', 'workEmail': 'Me@Acme.test'}
check(set(b.profiles(legacy)) == {'personal', 'work'}, f'legacy: {b.profiles(legacy)}')
check(b.profile_of('git@github.com:AcmeCorp/app.git', '', legacy) == 'work', 'legacy: work origin')
check(b.profile_of('git@github.com:ClientLLC/app.git', '', legacy) == 'personal', 'legacy: other origin is personal')
check(b.profiles(legacy)['work']['emails'] == ['me@acme.test'], 'legacy: work emails lower-cased')
check(b.profiles({})['personal']['owner'] and set(b.profiles({})) == {'personal'}, 'empty overlay: one owner profile')

# N profiles: a client repo is its own profile with its own login homes; unmatched repos go to the owner.
ident = {'profiles': {
    'personal': {'label': 'Personal', 'class': 'personal', 'owner': True},
    'acme': {'label': 'Acme', 'class': 'work', 'match': ['AcmeCorp']},
    'client': {'label': 'Client', 'class': 'personal', 'match': ['ClientLLC', '~/clients/client'],
               'logins': {'claude': '~/.claude-client', 'codex': '~/.codex-client', 'bogus': '~/x'}}}}
check(b.profile_of('git@github.com:ClientLLC/app.git', '', ident) == 'client', 'client origin -> client')
check(b.profile_of('', str(Path.home() / 'clients/client/app'), ident) == 'client', 'client path prefix -> client')
check(b.profile_of('git@github.com:me/side.git', '/tmp', ident) == 'personal', 'unmatched -> owner profile')
check(b.profiles(ident)['acme']['class'] == 'work' and b.owner(ident) == 'personal', 'class and owner')
check(b.login_env('client', 'claude', ident) == ['CLAUDE_CONFIG_DIR=%s/.claude-client' % Path.home()],
      f'client claude home: {b.login_env("client", "claude", ident)}')
check(b.login_env('client', 'codex', ident) == ['CODEX_HOME=%s/.codex-client' % Path.home()], 'client codex home')
check(b.login_env('acme', 'claude', ident) == [] and 'bogus' not in b.profiles(ident)['client']['logins'],
      'no home declared -> default home; unknown agent dropped')
try:
    b.profile_of('git@github.com:AcmeCorp/ClientLLC.git', '', ident)
    check(False, 'two matching profiles must raise')
except ValueError as exc:
    check('acme' in str(exc) and 'client' in str(exc), f'ambiguity names both: {exc}')

# Keychain isolation: a non-default CLAUDE_CONFIG_DIR gets its own Keychain item (observed on macOS 2026-12-13).
check(b.keychain_service('/x/.claude-client') ==
      'Claude Code-credentials-' + hashlib.sha256(b'/x/.claude-client').hexdigest()[:8], 'keychain item name')

# doctor: a client profile with no claude login home is flagged; a signed-in wrong account is flagged.
rows = dict((c, ok) for c, ok, _ in b.doctor('acme', {'profiles': {'personal': {'owner': True}, 'acme': {'match': ['AcmeCorp']}}}))
check(rows == {'claude login': False, 'codex login': False}, f'doctor flags missing homes: {rows}')
import json, subprocess  # noqa: E401,E402
fake = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, json.dumps({'loggedIn': True, 'email': 'me@home.test'}), '')
ident['profiles']['client']['emails'] = ['me@client.test']
rows = dict((c, ok) for c, ok, _ in b.doctor('client', ident, run=fake))
check(rows['claude login'] is False, f'doctor flags a login on the wrong account: {rows}')

if FAILS:
    print('boundaries.test: FAIL\n  ' + '\n  '.join(FAILS))
    sys.exit(1)
print('boundaries.test: PASS')
