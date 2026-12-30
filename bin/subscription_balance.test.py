#!/usr/bin/env python3
"""Pins bin/subscription_balance.py on Simon's 2026-12-11 numbers: Claude 82% used, soft stop at 95%, weekly reset
Saturday 18:00 Bangkok; Codex 12% used, resets Wednesday 16 Dec 18:06. One stop, 95%, for every plan.
Workers go to Codex first (its headroom expires fastest per hour), Codex drops out at its stop, the order comes
back after a reset, and a sub that needs a login is named for Simon instead of used."""
from __future__ import annotations

import json
import datetime as dt
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ENGINE = Path(__file__).resolve().parent / 'subscription_balance.py'
FAILURES: list = []
os.environ.pop('CLAUDE_CONFIG_DIR', None)   # the cases name their own login: the suite passes whoever runs it
NOW = 1796927400             # Fri 11 Dec 2026 01:30 +07
CODEX_RESET = 1797419199     # Wed 16 Dec 2026 18:06 +07 (5 d 16 h later)


def check(ok, msg):
    if not ok:
        FAILURES.append(msg)
        print('FAIL:', msg)


def setup(codex_used=None, claude_used=None, extra_sub=None):
    tmp = Path(tempfile.mkdtemp(prefix='subs-test-'))
    subs = {'subscriptions': [
        {'provider': 'anthropic', 'plan': 'Max',
         'weekly_reset': {'weekday': 'Sat', 'time': '18:00', 'tz': 'Asia/Bangkok'},
         'stated': {'used_pct': 82, 'at': NOW}},
        {'provider': 'openai', 'plan': 'Pro',
         'resets_at': CODEX_RESET, 'stated': {'used_pct': 12, 'at': NOW}}] + ([extra_sub] if extra_sub else [])}
    (tmp / 'subs.json').write_text(json.dumps(subs))
    (tmp / 'agents').mkdir()
    (tmp / 'agents' / 'identity.local.json').write_text(json.dumps({'workerProviderOrder': ['anthropic', 'openai'],
                                                                     'other': 'kept'}))
    if codex_used is not None:
        (tmp / 'codex').mkdir()
        (tmp / 'codex' / 'r.jsonl').write_text(json.dumps({'timestamp': dt.datetime.fromtimestamp(NOW, dt.timezone.utc).isoformat(), 'payload': {'rate_limits': {
            'primary': {'used_percent': codex_used, 'window_minutes': 10080, 'resets_at': CODEX_RESET},
            'secondary': None, 'plan_type': 'pro', 'rate_limit_reached_type': None}}}, separators=(',', ':')) + '\n')
    if claude_used is not None:
        (tmp / 'agents' / 'state' / 'quota').mkdir(parents=True)
        (tmp / 'agents' / 'state' / 'quota' / 'reading.json').write_text(json.dumps({'windows': {
            'seven_day': {'pct': claude_used, 'resets_at': NOW + 2 * 86400}}}))
    return tmp


def run(tmp, *args, now=NOW):
    # Fixtures model a freshly delivered native reading; preserve every original usage/reset value.
    for meter in (tmp / 'agents' / 'state' / 'quota').glob('reading*.json'):
        data=json.loads(meter.read_text())
        if data.get('windows') and not data.get('read_at'):
            data['read_at']=NOW
            meter.write_text(json.dumps(data))
    env = dict(os.environ, TZ='Asia/Bangkok', QUOTA_NOW=str(now), AGENT_HOME=str(tmp / 'agents'),
               AGENT_SUBSCRIPTIONS_FILE=str(tmp / 'subs.json'), QUOTA_CODEX_SESSIONS=str(tmp / 'codex'),
               AGENT_IDENTITY_FILE=str(tmp / 'agents' / 'identity.local.json'))
    env['AGENT_QUOTA_NO_SCHEDULER'] = '1'  # a changed order on the hub would otherwise run `apply` on the live machines
    env.pop('AGENT_ORCHESTRATOR_LOG', None)
    r = subprocess.run([sys.executable, str(ENGINE), *args], capture_output=True, text=True, env=env, timeout=30)
    check(r.returncode in (0, 1), 'exit code: ' + r.stderr[-300:])
    return r.stdout


def order(tmp):
    return json.loads((tmp / 'agents' / 'identity.local.json').read_text())['workerProviderOrder']


def test_simons_numbers():
    tmp = setup()
    out = run(tmp, 'status')
    check('worker order: openai > anthropic' in out, 'Codex first: 78%% over 5d16h beats 13%% over 1.7 d:\n' + out)
    check('stated by Simon' in out and 'Sat 18:00' in out, 'stated figures and the Saturday 18:00 reset show')
    check('-> openai > anthropic' in run(tmp, 'apply'), 'apply flips the order')
    data = json.loads((tmp / 'agents' / 'identity.local.json').read_text())
    check(data['workerProviderOrder'] == ['openai', 'anthropic'] and data['other'] == 'kept',
          'apply writes only workerProviderOrder')
    check('unchanged' in run(tmp, 'apply'), 'a second apply changes nothing')


def test_the_provider_he_asked_for_leads_until_its_end_or_its_stop():
    """29 Dec 2026: he asked for Codex first and every start went to a second Claude account with a fresh week."""
    tmp = setup(codex_used=70.0, claude_used=1.0)
    check('worker order: anthropic > openai' in run(tmp, 'status'), 'without a word of his the numbers decide')
    kept = json.loads((tmp / 'subs.json').read_text())['subscriptions']
    os.chmod(tmp / 'subs.json', 0o600)
    run(tmp, 'prefer', 'openai', '--until', '2026-12-13T18:00+07:00', '--words', 'use codex primarily')
    data = json.loads((tmp / 'subs.json').read_text())
    check(order(tmp) == ['openai', 'anthropic'] and data['subscriptions'] == kept and data['prefer']['words'] == 'use codex primarily'
          and (tmp / 'subs.json').stat().st_mode & 0o777 == 0o600, 'his word leads at once, the list and its rights stay: %s' % data)
    out = run(tmp, 'status')
    check('worker order: openai > anthropic' in out and 'asked for first until' in out and 'openai' in out.split('asked for first')[1],
          'status names the word:\n' + out)
    end = 1797159600   # Sun 13 Dec 2026 18:00 +07
    check('asked for first' in run(tmp, 'status', now=end - 60) and 'asked for first' not in run(tmp, 'status', now=end + 60),
          'the word ends at its time')
    tmp2 = setup(codex_used=96.0, claude_used=1.0)
    run(tmp2, 'prefer', 'openai', '--until', '2026-12-13T18:00+07:00', '--words', 'use codex primarily')
    out = run(tmp2, 'status')
    check(order(tmp2) == ['anthropic'] and 'no room left' in out, 'at its stop the other one works and status says so:\n' + out)
    run(tmp, 'prefer', 'none')
    check('prefer' not in json.loads((tmp / 'subs.json').read_text()) and 'asked for first' not in run(tmp, 'status'), 'lifted')
    env = dict(os.environ, QUOTA_NOW=str(NOW), AGENT_HOME=str(tmp / 'agents'), AGENT_SUBSCRIPTIONS_FILE=str(tmp / 'subs.json'),
               AGENT_IDENTITY_FILE=str(tmp / 'agents' / 'identity.local.json'), AGENT_QUOTA_NO_SCHEDULER='1')
    for wrong in (['openai'], ['openai', '--until', '2026-12-13T18:00', '--words', 'x'], ['openai', '--until', '2026-12-13T18:00+07:00'],
                  ['openai', '--until', '2027-01-13T18:00+07:00', '--words', 'x'], ['openai', '--until', '2026-12-01T18:00+07:00', '--words', 'x']):
        r = subprocess.run([sys.executable, str(ENGINE), 'prefer', *wrong], capture_output=True, text=True, env=env, timeout=30)
        check(r.returncode == 2 and 'prefer' not in json.loads((tmp / 'subs.json').read_text()), 'refused: %s -> %s' % (wrong, r.returncode))
    for broken in ('openai', {'provider': 'openai'}, {'provider': 'openai', 'until': 'soon', 'words': 'x'}, {'provider': 'openai', 'until': end, 'words': ' '},
                   {'provider': 'other', 'until': end, 'words': 'x'}, {'provider': 'openai', 'until': True, 'words': 'x'},
                   {'provider': ['openai'], 'until': end, 'words': 'x'}, {'provider': {}, 'until': end, 'words': 'x'},
                   {'provider': 'openai', 'until': float('inf'), 'words': 'x'}, {'provider': 'openai', 'until': NOW + 8 * 86400, 'words': 'x'}):
        data['prefer'] = broken
        (tmp / 'subs.json').write_text(json.dumps(data))
        check('worker order: anthropic > openai' in run(tmp, 'status'), 'a broken word changes nothing: %r' % (broken,))


def test_a_start_after_his_word_ended_asks_the_numbers():
    """The order on file is written by a reading or a prompt; a start in between must not follow a word that is over."""
    tmp = setup(codex_used=70.0, claude_used=1.0)
    run(tmp, 'prefer', 'openai', '--until', '2026-12-12T12:00+07:00', '--words', 'use codex primarily')
    code = 'import sys; sys.path.insert(0, %r); import worker_launch as w; print(w.choose("Fix it.")[:2])' % str(ENGINE.parent)
    got = []
    for now in (1797051600 - 60, 1797051600 + 60):   # a minute before and after Sat 12 Dec 2026 12:00 +07
        meter=tmp/'agents/state/quota/reading.json'
        fresh=json.loads(meter.read_text());fresh['read_at']=now;meter.write_text(json.dumps(fresh))
        event=tmp/'codex/r.jsonl'
        fresh=json.loads(event.read_text());fresh['timestamp']=dt.datetime.fromtimestamp(now,dt.timezone.utc).isoformat();event.write_text(json.dumps(fresh,separators=(',',':'))+'\n')
        env = dict(os.environ, TZ='Asia/Bangkok', QUOTA_NOW=str(now), AGENT_HOME=str(tmp / 'agents'), QUOTA_CODEX_SESSIONS=str(tmp / 'codex'),
                   AGENT_SUBSCRIPTIONS_FILE=str(tmp / 'subs.json'), AGENT_IDENTITY_FILE=str(tmp / 'agents' / 'identity.local.json'))
        r = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env, timeout=30)
        got.append(r.stdout.strip() or r.stderr[-300:])
    check(got[0].startswith("(['openai', 'anthropic']") and 'asked for first' in got[0] and "'anthropic'" in got[1][:14] and 'asked for' not in got[1],
          'a start before and after the end: %s' % got)
    check(order(tmp) == ['openai', 'anthropic'], 'the file itself is left to the next reading')


def balancer(tmp, **env):
    """The engine with this case's own files."""
    from unittest import mock
    sys.path.insert(0, str(ENGINE.parent))
    import subscription_balance as sb
    return sb, mock.patch.dict(os.environ, dict(dict(
        QUOTA_NOW=str(NOW), TZ='Asia/Bangkok', AGENT_HOME=str(tmp / 'agents'), AGENT_SUBSCRIPTIONS_FILE=str(tmp / 'subs.json'),
        AGENT_IDENTITY_FILE=str(tmp / 'agents' / 'identity.local.json'), QUOTA_CODEX_SESSIONS=str(tmp / 'codex'),
        QUOTA_LOGIN_FILE=str(tmp / 'login.json'), CODEX_HOME=str(tmp / 'codex'), AGENT_QUOTA_NO_SCHEDULER='1'), **env))


def test_one_number_for_every_plan_to_start_and_to_stop():
    """30 Dec 2026: one plan's lower number answered for a new plan, and a reserve meant for one week still held."""
    tmp = setup(codex_used=93.0, claude_used=94.0)
    data = json.loads((tmp / 'subs.json').read_text())
    data['subscriptions'][0].update(floor_pct_left=50, workers_floor_pct_left=100, reserve_role='orchestrator')
    data['subscriptions'][1].update(floor_pct_left=10, reserve_role='reviews')
    (tmp / 'subs.json').write_text(json.dumps(data))
    out = run(tmp, 'status')
    check(out.count('stops at 95%') == 2 and 'anthropic' in out.split('worker order:')[1] and 'openai' in out.split('worker order:')[1],
          'both plans take work under 95, whatever an old list says:\n' + out)
    sb, env = balancer(tmp)
    with env:
        week = lambda pct: {'seven_day': {'pct': pct, 'resets_at': NOW + 86400}}
        check([sb.machine_stop(p, week(94)) for p in sb.RUNTIME] == [None, None], 'a start under 95 is refused')
        check(all('%s account here is 95%% used' % r in (sb.machine_stop(p, week(95)) or '') for p, r in sb.RUNTIME.items()), 'a start at 95 passes')


def signed(tmp, address, organization, kind='max', name='Some team'):
    (tmp / 'login.json').write_text(json.dumps({'oauthAccount': {
        'emailAddress': address, 'organizationUuid': organization, 'organizationType': kind, 'organizationName': name}}))


def test_a_new_login_joins_the_balance_by_itself_or_starts_nothing():
    import obligations
    tmp = setup()
    ident = tmp / 'agents' / 'identity.local.json'
    ident.write_text(json.dumps({'profiles': {'shop': {'class': 'work', 'emails': ['one@shop.test', 'new@shop.test']},
                                              'mine': {'class': 'personal', 'emails': ['me@home.test'], 'logins': {'claude': str(tmp / 'mine')}}}}))
    (tmp / 'mine').mkdir()
    data = json.loads((tmp / 'subs.json').read_text())
    data['subscriptions'].insert(0, {'provider': 'anthropic', 'plan': 'Old', 'account': 'new@shop.test', 'organization': 'org-a'})
    (tmp / 'subs.json').write_text(json.dumps(data))
    os.chmod(tmp / 'subs.json', 0o600)
    sb, env = balancer(tmp)
    names = lambda: [(s.get('account'), s.get('organization')) for s in sb.load_subs() if s.get('added')]
    items = {}

    def add(_, row, **kw):
        items[row['id']] = dict(items.get(row['id']) or {}, **row, state='closed' if row['t'] == 'close' else 'open')

    from unittest import mock
    with env, mock.patch.object(obligations, 'store_state', side_effect=lambda _: (dict(items), {})), \
            mock.patch.object(obligations, 'store_add', side_effect=add), mock.patch.object(sb.quota_resume, 'machine', return_value='box'):
        signed(tmp, 'new@shop.test', 'org-a')
        sb.quota_resume.rebalance()
        check(names() == [], 'a listed plan is not taken in twice')
        signed(tmp, 'New@shop.test', 'org-b')
        sb.quota_resume.rebalance()
        sb.quota_resume.rebalance()
        check(names() == [('new@shop.test', 'org-b')] and (tmp / 'subs.json').stat().st_mode & 0o777 == 0o600, 'joined once: %s' % names())
        new = next(s for s in sb.load_subs() if s.get('added'))
        check(sb.stop_of(new) == 95 and sb.quota_resume.threshold('claude') == 95 and sb.signed_in_here(new), 'it stops at 95: %s' % new)
        snapshot = sb.reading_snapshot()
        for _ in range(2):
            sb.report_logins([snapshot], tmp, NOW)
        lines = [r['item'] for r in items.values() if r['state'] == 'open']
        check(len(lines) == 1 and all(w in lines[0] for w in ('new@shop.test', 'box', '95%')), 'one line names plan, machine and stop: %s' % lines)
        sb.report_logins([snapshot], tmp, NOW + 2 * 86400)
        check(all(r['state'] == 'closed' for r in items.values()), 'the line ends by itself')

        for address in ('me@home.test', 'who@else.test'):   # the other side's login in the default folder, and a stranger's
            signed(tmp, address, 'org-c')
            sb.quota_resume.rebalance()
        check(len(names()) == 1, 'a login that fits no side is not taken in: %s' % names())
        week = {'seven_day': {'pct': 1.0, 'resets_at': NOW + 86400}}
        key = sb.quota_resume.login_key('')
        check('neither the work nor the personal' in (sb.machine_stop('anthropic', week, key) or '')
              and sb.machine_stop('anthropic', week, dict(account='one@shop.test', organization='org-z')) is None, 'no work starts on it, on a known one it does')
        items.clear()
        sb.report_logins([sb.reading_snapshot()], tmp, NOW + 2 * 86400)
        check(['who@else.test' in r['item'] and 'no work starts' in r['item'] for r in items.values()] == [True], 'one line says so: %s' % items)
        items.clear()
        elsewhere = {'account': 'one@shop.test', 'organization': 'org-d'}
        far = {sb.plan_id(dict(elsewhere, provider='anthropic')): dict(current_login=elsewhere, plan='team', origin='far-box')}
        sb.report_logins([far], tmp, NOW)
        check(names()[-1:] == [('one@shop.test', 'org-d')] and any('far-box' in r['item'] for r in items.values()),
              'a plan another machine took in is known at home: %s %s' % (names(), items))


def test_a_login_joins_only_when_the_list_and_the_overlay_are_sure():
    """30 Dec 2026: a plan listed by its organization's name joined a second time, and a broken overlay let every login in."""
    import obligations
    from unittest import mock
    ids = ['%08d-0000-4000-8000-000000000000' % n for n in range(3)]
    entry = lambda **more: dict({'provider': 'anthropic', 'plan': 'Max', 'account': 'you@shop.test'}, **more)
    names = lambda sb: [s.get('organization') for s in sb.load_subs() if s.get('added')]

    def case(entries, overlay='{"profiles": {"shop": {"class": "work", "emails": ["you@shop.test"]}}}', **login):
        tmp = setup()
        (tmp / 'subs.json').write_text(json.dumps({'subscriptions': entries}))
        path = tmp / 'agents' / 'identity.local.json'
        path.unlink() if overlay is None else path.write_text(overlay)
        signed(tmp, 'you@shop.test', ids[0], **login)
        sb, env = balancer(tmp)
        lines = []
        with env, mock.patch.object(obligations, 'store_state', return_value=({}, {})), mock.patch.object(sb.quota_resume, 'machine', return_value='box'), \
                mock.patch.object(obligations, 'store_add', side_effect=lambda _, row, **kw: lines.append(row['item'])):
            sb.join_here()
            joined, row = names(sb), sb.reading_snapshot()
            sb.report_logins([row], tmp, NOW + 2 * 86400)
            return joined, lines, sb.sub_key(sb.load_subs()[0]).get('organization') == ids[0]

    for organization in ('Shop Team', 'shop team', ids[0]):
        joined, lines, known = case([entry(organization=organization, services=['bot'])], name='Shop Team')
        check((joined, lines, known) == ([], [], True), 'the plan listed as %s is this login: %s %s' % (organization, joined, lines))
    check(case([entry(organization=ids[1])], name='')[0] == [ids[0]], 'another organization of the address joins')
    for why, entries, login in (('no organization', [entry(organization=ids[1]), entry()], {}),
                                ('a name, and the login does not say its own', [entry(organization='Shop Team')], {'name': ''}),
                                ('two entries', [entry(organization=ids[0]), entry(organization='Shop Team')], {'name': 'Shop Team'})):
        joined, lines, _ = case(entries, **login)
        check(joined == [] and len(lines) == 1 and 'does not tell apart' in lines[0] and 'box' in lines[0], '%s: nothing joins, one line: %s %s' % (why, joined, lines))
    for overlay in (None, '', '{"profiles": {"shop": {"cla', '{}', '{"profiles": {"shop": {"class": "work"}}}'):
        joined, lines, _ = case([entry(organization=ids[1])], overlay)
        check(joined == [] and len(lines) == 1 and 'identity.local.json' in lines[0], 'overlay %r: nothing joins, one line: %s %s' % (overlay, joined, lines))


def test_a_plan_with_a_service_on_it_comes_last_and_is_never_refused():
    """27 Dec 2026: his bot shared a plan with the workers, who took the most urgent week first and left it nothing."""
    tmp = setup(codex_used=70.0, claude_used=1.0)
    os.chmod(tmp / 'subs.json', 0o600)
    before = (tmp / 'subs.json').read_text()
    check('worker order: anthropic > openai' in run(tmp, 'status'), 'the numbers put Claude first')
    check('dry run' in run(tmp, 'service', 'bot', 'max', '--dry-run') and (tmp / 'subs.json').read_text() == before, 'a dry run writes nothing')
    run(tmp, 'service', 'bot', 'max')
    out = run(tmp, 'status')
    check(order(tmp) == ['openai', 'anthropic'] and 'carries bot, last for new work' in out and (tmp / 'subs.json').stat().st_mode & 0o777 == 0o600,
          'the plan with the bot comes last at once:\n' + out)
    run(tmp, 'service', 'Bot', 'Pro')
    check([s.get('services') for s in json.loads((tmp / 'subs.json').read_text())['subscriptions']] == [None, ['Bot']]
          and order(tmp) == ['anthropic', 'openai'], 'one command moves it, the old plan is free again')
    run(tmp, 'service', 'bot', 'none')
    check((tmp / 'subs.json').read_text() == json.dumps(json.loads(before), indent=1) + '\n', 'and one takes it off')
    full = setup(codex_used=96.0, claude_used=94.0)
    run(full, 'service', 'bot', 'max')
    check(order(full) == ['anthropic'], 'with no room elsewhere workers use it up to the one stop')

    sb, env = balancer(tmp)
    subs = [dict(provider='anthropic', plan=p, account='one@shop.test', organization=o, **more)
            for p, o, more in (('Bots', 'org-a', {'services': ['bot']}), ('Free', 'org-b', {}))]
    (tmp / 'subs.json').write_text(json.dumps({'subscriptions': subs}))
    with env:
        even = lambda provider, services: dict(provider=provider, services=services, used=50, headroom=45, resets_at=NOW + 86400)  # noqa: E731
        check(sb.order_rows([even('anthropic', 'bot'), even('openai', '')], 'anthropic', NOW - 60, NOW) == ['openai', 'anthropic'],
              'a near tie never holds the plan of the bot in front')

        def offer(sub, pct, days):
            return {sb.plan_id(sub): dict(provider='anthropic', account=sub['account'], organization=sub['organization'], read_at=NOW - 60,
                                          windows={'seven_day': {'pct': pct, 'resets_at': NOW + days * 86400}})}
        pick = lambda *offers: sb.placement_plan('anthropic', list(offers)).get('plan')  # noqa: E731
        check(pick(offer(subs[0], 5, 1), offer(subs[1], 90, 6)) == 'Free', 'another plan with room goes first, however urgent the week of the bot is')
        check(pick(offer(subs[0], 94, 1), offer(subs[1], 96, 6)) == 'Bots' == pick(offer(subs[0], 94, 1)), 'alone with room it takes work')
        r = subprocess.run([sys.executable, str(ENGINE), 'service', 'bot', 'one@shop.test'], capture_output=True, text=True, timeout=30)
        check(r.returncode == 2 and 'Free [org-b]' in r.stderr, 'an address with two plans asks which: ' + r.stderr)


def test_the_plan_of_a_service_near_its_stop_is_said_once_per_reset():
    import obligations
    from unittest import mock
    tmp = setup()
    subs = [dict(provider='anthropic', plan=p, account='one@shop.test', organization=o, **more)
            for p, o, more in (('Bots', 'org-a', {'services': ['bot']}), ('Free', 'org-b', {}))]
    (tmp / 'subs.json').write_text(json.dumps({'subscriptions': subs}))
    sb, env = balancer(tmp)
    items, opened = {}, []

    def add(_, row, **kw):
        items[row['id']] = dict(items.get(row['id']) or {}, **row, state='closed' if row['t'] == 'close' else 'open')
        opened.extend([row] if row['t'] == 'open' and row['source'] == 'subscription-service' else [])

    def hour(week, five, other=10, at=NOW, reset=NOW + 3 * 86400, short=NOW + 7200):
        with mock.patch.dict(os.environ, QUOTA_NOW=str(at)):
            rows = [{sb.plan_id(s): dict(read_at=at - 60, source='live', windows={
                'seven_day': {'pct': w, 'resets_at': reset}, 'five_hour': {'pct': f, 'resets_at': short}})} for s, w, f in ((subs[0], week, five), (subs[1], other, 1))]
            sb.report_readings(rows, tmp, at)
        return len(opened)
    with env, mock.patch.object(obligations, 'store_state', side_effect=lambda _: (dict(items), {})), mock.patch.object(obligations, 'store_add', side_effect=add):
        check(hour(84.9, 84, other=90) == 0, 'under 85 nothing is said, and never about a plan without a service')
        check(hour(85, 20) == 1, 'at 85 of the week, one line')
        line = opened[0]
        check(all(w in line['item'] for w in ('bot', 'Bots', '85%', '7d', sb.quota_resume.clock(NOW + 3 * 86400), 'Free')) and 'move its login' in line['next']
              and (line['owner'], line['scope']) == ('orchestrator', 'project'), 'use, reset, the plan with room and what to do: %s' % line)
        items[line['id']]['state'] = 'closed'   # the lead has told him
        check(hour(88, 20, at=NOW + 3600, reset=NOW + 3 * 86400 + 30) == 1, 'not again before the reset, also when the meter words it seconds later')
        check(hour(88, 86, at=NOW + 3600) == 2 and '5h' in opened[1]['item'], 'the 5 hours have their own line')
        check(hour(88, 3, at=NOW + 7300, short=NOW + 25300) == 2 and items[opened[1]['id']]['state'] == 'closed', 'it ends with its reset')
        check(hour(91, 3, at=NOW + 4 * 86400, reset=NOW + 10 * 86400, short=NOW + 5 * 86400) == 3, 'a new week may say it again')
        subs[0].pop('services')
        (tmp / 'subs.json').write_text(json.dumps({'subscriptions': subs}))
        check(hour(92, 90, at=NOW + 4 * 86400 + 60, reset=NOW + 10 * 86400, short=NOW + 5 * 86400) == 3
              and items[opened[2]['id']]['state'] == 'closed', 'a moved bot ends the line')


def test_codex_at_its_stop_leaves_the_order():
    tmp = setup(codex_used=96.0)
    out = run(tmp, 'status')
    check('worker order: anthropic\n' in out and 'live codex reading' in out, 'Codex past its stop leaves the worker order:\n' + out)
    run(tmp, 'apply')
    check(order(tmp) == ['anthropic'], 'workers move back to Claude')


def test_all_at_their_stop_then_reset():
    tmp = setup(codex_used=95.0, claude_used=96.0)
    out = run(tmp, 'status')
    check('all at their stop' in out and 'soft stop until' in out, 'all subs at their stop: order kept, soft stop named')
    run(tmp, 'apply')
    check(order(tmp) == ['anthropic', 'openai'], 'the order is left alone while everything waits')
    tmp = setup()
    out = run(tmp, 'status', now=1797073200 + 3600)     # Sat 12 Dec 19:00 +07, after Claude's weekly reset
    check('weekly usage unknown' in out and 'used ?' in out,
          'after an unobserved reset an old stated figure stays unknown:\n' + out)


def test_each_real_run_records_how_often_the_order_changed_in_a_day():
    tmp = setup()
    log = tmp / 'agents' / 'state' / 'orchestrator-log.jsonl'
    run(tmp, 'apply', '--dry-run')
    check(not log.exists(), 'a dry run was recorded')
    run(tmp, 'apply'); run(tmp, 'apply', now=NOW + 60); run(tmp, 'apply', now=NOW + 3700)  # an unchanged order is said once an hour
    rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    check([(r['t'], r['changed'], r['changes_24h']) for r in rows][-1:] == [('worker-order', False, sum(r['changed'] for r in rows))] and len(rows) == 2,
          'each run records the changes of the last day: %s' % rows)


def test_a_short_window_never_moves_the_order_and_a_near_tie_stays():
    tmp = setup(codex_used=1)
    folder = tmp / 'agents' / 'state' / 'quota'
    folder.mkdir(parents=True)
    said = []
    for five_hours in (0, 6, 8, 7, 9, 4):  # around the 7% of its week, as on 26 and 27 Dec 2026
        (folder / 'reading.json').write_text(json.dumps({'windows': {'five_hour': {'pct': five_hours, 'resets_at': NOW + 4 * 3600},
                                                                     'seven_day': {'pct': 7, 'resets_at': NOW + 6.5 * 86400}}}))
        run(tmp, 'apply')
        said.append(order(tmp)[0])
    check(len(set(said)) == 1, f'the lead stays while only the 5-hour window moves: {said}')
    (folder / 'reading.json').write_text(json.dumps({'windows': {'five_hour': {'pct': 5, 'resets_at': NOW + 4 * 3600},
                                                                 'seven_day': {'pct': 7, 'resets_at': NOW + 86400}}}))
    run(tmp, 'apply')
    check(order(tmp)[0] == 'anthropic', 'a week that ends tomorrow with 88% left leads')


def test_the_off_switch_stops_the_order_to_move_and_not_the_worker_order():
    """Simon's chats were told to move to ChatGPT on 25 Dec although he had not asked for it."""
    from unittest import mock
    sys.path.insert(0, str(ENGINE.parent))
    import subscription_balance as sb
    tmp = setup()
    subs, pending = tmp / 'subs.json', tmp / 'agents' / 'state' / 'quota' / 'switch-pending.json'
    with mock.patch.dict(os.environ, AGENT_HOME=str(tmp / 'agents'), AGENT_SUBSCRIPTIONS_FILE=str(subs)), \
            mock.patch.object(sb.quota_resume, 'no_scheduler', return_value=False), \
            mock.patch.object(sb.quota_resume, 'machine', return_value='mac'), mock.patch.object(sb.subprocess, 'run') as overlays:
        subs.write_text(json.dumps({**json.loads(subs.read_text()), 'switch_orders': 'off'}))
        sb.announce_switch('openai')
        check(not pending.exists() and overlays.call_count == 1, 'off: no order, and the other machines still get the worker order')
        subs.write_text(json.dumps({**json.loads(subs.read_text()), 'switch_orders': 'on'}))
        sb.announce_switch('openai')
        check(pending.exists(), 'on: the order is written as before')


def test_sub_needing_simon():
    tmp = setup(extra_sub={'provider': 'openai', 'plan': 'Plus (second account)',
                           'resets_at': NOW + 86400, 'stated': {'used_pct': 0, 'at': NOW},
                           'needs': 'sign in to the second ChatGPT account with codex login'})
    out = run(tmp, 'status')
    check('needs Simon: openai: sign in to the second ChatGPT account' in out, 'a sub needing a login is named:\n' + out)


def test_a_machine_is_judged_by_its_own_account():
    # 22 Dec 2026: "Claude first" was right for the servers' account and put workers on the Mac's.
    tmp = setup()
    sb, env = balancer(tmp)
    week = lambda pct, at=NOW + 86400: {'seven_day': {'pct': pct, 'resets_at': at}}
    with env:
        check(sb.machine_stop('anthropic', {**week(20), 'week:Fable': {'pct': 100.0, 'resets_at': NOW + 86400}}) is None,
              'a full week of one model closed the whole account')
        check(sb.machine_stop('anthropic', {**week(20), 'spend_limit': {'pct': 97.0, 'resets_at': NOW + 86400}}), 'a shared limit of another name was not seen')
        check(sb.machine_stop('anthropic', week(96)) and sb.machine_stop('anthropic', week(35)) is None, 'its own number decides')
        for unknown in ({}, None, week(99, NOW - 60)):
            check(sb.machine_stop('anthropic', unknown) is None, 'an unknown or ended reading refused work: %s' % unknown)


def test_two_claude_accounts_read_their_own_meter():
    # Sessions on two Claude accounts write one status-line file in turn (2026-12-21: 38% and 69%). Each sub reads
    # the account whose weekly reset matches, so the order holds still and never lists a provider twice.
    second = {'provider': 'anthropic', 'plan': 'second',
              'weekly_reset': {'weekday': 'Wed', 'time': '06:00', 'tz': 'Asia/Bangkok'}}
    tmp = setup(codex_used=12, extra_sub=second)
    engine = Path(__file__).resolve().parent / 'quota_resume.py'
    env = dict(os.environ, TZ='Asia/Bangkok', QUOTA_NOW=str(NOW), AGENT_HOME=str(tmp / 'agents'),
               AGENT_SUBSCRIPTIONS_FILE=str(tmp / 'subs.json'), QUOTA_CODEX_SESSIONS=str(tmp / 'codex'),
               AGENT_IDENTITY_FILE=str(tmp / 'agents' / 'identity.local.json'), AGENT_QUOTA_NO_SCHEDULER='1')
    sat = 1797073200   # Sat 12 Dec 2026 18:00 +07, first account
    wed = 1797375600   # Wed 16 Dec 2026 06:00 +07, second account
    orders = []
    for step, (pct, reset) in enumerate(((38, sat), (69, wed), (38, sat), (69, wed))):
        payload = {'rate_limits': {'seven_day': {'used_percentage': pct, 'resets_at': reset}}}
        subprocess.run([sys.executable, str(engine), 'statusline'], input=json.dumps(payload), text=True,
                       capture_output=True, env=env, timeout=30)
        decision = json.loads(run(tmp, 'status', '--json'))
        used = {r['plan']: r['used'] for r in decision['rows']}
        if step == 0:   # only the first account has reported: the second reads nothing, never the first's meter
            check(used.get('Max') == 38 and used.get('second') is None, 'unreported account reads nothing: %s' % used)
            continue
        check(used.get('Max') == 38 and used.get('second') == 69, 'each account keeps its own reading: %s' % used)
        orders.append(decision['order'])
    check(all(o == orders[0] for o in orders), 'worker order holds still: %s' % orders)
    check(len(orders[0]) == len(set(orders[0])), 'no provider listed twice: %s' % orders[0])


def test_a_profiles_own_login_is_read_apart_and_never_moves_the_worker_order():
    own_sub = {'provider': 'anthropic', 'plan': 'own', 'profile': 'side'}
    tmp = setup(codex_used=12, claude_used=99, extra_sub=own_sub)
    folder = str(tmp / 'own-login')
    (tmp / 'agents' / 'identity.local.json').write_text(json.dumps({
        'workerProviderOrder': ['anthropic', 'openai'], 'profiles': {'side': {'logins': {'claude': folder}}}}))
    env = dict(os.environ, TZ='Asia/Bangkok', QUOTA_NOW=str(NOW), AGENT_HOME=str(tmp / 'agents'),
               CLAUDE_CONFIG_DIR=folder, AGENT_QUOTA_NO_SCHEDULER='1')
    payload = {'rate_limits': {'seven_day': {'used_percentage': 10, 'resets_at': NOW + 2 * 86400}}}
    engine = Path(__file__).resolve().parent / 'quota_resume.py'
    subprocess.run([sys.executable, str(engine), 'statusline'], input=json.dumps(payload), text=True,
                   capture_output=True, env=env, timeout=30)
    decision = json.loads(run(tmp, 'status', '--json'))
    used = {r['plan']: r['used'] for r in decision['rows']}
    check(used.get('Max') == 99 and used.get('own') == 10, 'each login keeps its own reading: %s' % used)
    check(decision['order'][0] == 'openai', 'room on a profile login never sends workers there: %s' % decision['order'])


def signed_in(tmp, address, second):
    """A server's view: live windows of the signed-in account, a second account on file that only its stated figure describes."""
    (tmp / 'login.json').write_text(json.dumps({'oauthAccount': {'emailAddress': address}} if address else {}))
    data = json.loads((tmp / 'subs.json').read_text())
    data['subscriptions'][0]['account'] = 'one@example.test'
    data['subscriptions'].append(dict({'provider': 'anthropic', 'plan': 'second',
                                       'weekly_reset': {'weekday': 'Sun', 'time': '18:00', 'tz': 'Asia/Bangkok'},
                                       'stated': {'used_pct': 80, 'at': NOW - 8 * 86400}}, **second))
    (tmp / 'subs.json').write_text(json.dumps(data))
    quota = tmp / 'agents' / 'state' / 'quota'
    quota.mkdir(parents=True, exist_ok=True)
    (quota / 'reading.json').write_text(json.dumps({'accounts': {str(NOW + 6 * 86400): {
        'account': 'one@example.test', 'read_at': NOW, 'windows': {'seven_day': {'pct': 47, 'resets_at': NOW + 6 * 86400}}}}}))


def decided(tmp):
    with patched_login(tmp):
        return json.loads(run(tmp, 'status', '--json'))


def patched_login(tmp):
    from unittest import mock
    return mock.patch.dict(os.environ, QUOTA_LOGIN_FILE=str(tmp / 'login.json'))


def test_an_account_not_signed_in_here_never_leads_the_order_of_this_machine():
    # 29 Dec 2026: a second account nobody had signed in to on the servers read 0% used there and put Claude first.
    for second, address, want, why in (
            ({'account': 'two@example.test'}, 'one@example.test', ['openai', 'anthropic'], 'signed out account left out'),
            ({}, 'one@example.test', ['openai', 'anthropic'], 'an assumed use never beats a read one'),
            ({'account': 'two@example.test'}, '', ['openai', 'anthropic'], 'sign-in unreadable: nothing is emptied'),
            ({'account': 'two@example.test'}, 'other@example.test', ['openai', 'anthropic'], 'all signed out: kept, but last')):
        tmp = setup(codex_used=3)
        signed_in(tmp, address, second)
        got = decided(tmp)
        check(got['order'] == want, '%s: %s' % (why, got['order']))
        away = [r['plan'] for r in got['rows'] if r['away']]
        check(away == ([] if not (second and address) else ['second'] if address.startswith('one') else ['Max', 'second']),
              '%s: signed out %s' % (why, away))
        check(len(got['rows']) == 3, 'every account stays in the list')
    tmp = setup(codex_used=3)
    signed_in(tmp, 'one@example.test', {'account': 'two@example.test'})
    (tmp / 'codex' / 'auth.json').write_text('{}')
    from unittest import mock
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import subscription_balance as sb
    env = dict(QUOTA_NOW=str(NOW), TZ='Asia/Bangkok', AGENT_HOME=str(tmp / 'agents'), AGENT_SUBSCRIPTIONS_FILE=str(tmp / 'subs.json'),
               QUOTA_LOGIN_FILE=str(tmp / 'login.json'), QUOTA_CODEX_SESSIONS=str(tmp / 'codex'), CODEX_HOME=str(tmp / 'codex'))
    for address, want in (('one@example.test', ['anthropic', 'openai']), ('other@example.test', ['openai'])):
        (tmp / 'login.json').write_text(json.dumps({'oauthAccount': {'emailAddress': address}}))
        with mock.patch.dict(os.environ, env):
            check(sb.open_providers() == want, 'open: signed in, read and under its stop: %s %s' % (address, sb.open_providers()))
    tmp = setup(codex_used=99)
    signed_in(tmp, 'other@example.test', {'account': 'two@example.test'})
    check(decided(tmp)['order'] == ['anthropic'], 'with nothing else left a signed-out account still holds no work')


def test_the_alarm_reads_balance_starts_unread_meters_and_since_when_one_is_first():
    tmp = setup()
    rows = (('first in the balance: 3% used', 'openai'), ('openai skipped: not signed in', 'anthropic'),
            ('openai passed over: no room or quota for it now', 'anthropic'), ('his words', 'anthropic'),
            ('the role needs it', 'anthropic'), ('it continues a session on that provider', 'anthropic'))
    (tmp / 'log.jsonl').write_text(''.join(json.dumps({'t': 'placement', 'phase': 'started', 'provider': who, 'epoch': NOW - 60,
                                                       'provider_why': why}) + '\n' for why, who in rows))
    (tmp / 'login.json').write_text(json.dumps({'oauthAccount': {'emailAddress': 'one@example.test'}}))
    (tmp / 'codex').mkdir()
    quota = tmp / 'agents' / 'state' / 'quota'
    quota.mkdir(parents=True)
    (quota / 'reading.json').write_text(json.dumps({'read_at': NOW - 3600}))
    (quota / 'codex-reading.json').write_text(json.dumps({'read_at': NOW - 2 * 86400}))
    (quota / 'balance-log.jsonl').write_text(''.join(json.dumps({'at': at, 'from': old, 'to': new}) + '\n' for at, old, new in (
        (100, ['anthropic'], ['openai', 'anthropic']), (200, ['openai', 'anthropic'], ['openai']))))
    from unittest import mock
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import subscription_balance as sb
    with mock.patch.dict(os.environ, QUOTA_NOW=str(NOW), TZ='Asia/Bangkok', AGENT_HOME=str(tmp / 'agents'),
                         AGENT_SUBSCRIPTIONS_FILE=str(tmp / 'subs.json'), QUOTA_LOGIN_FILE=str(tmp / 'login.json'),
                         QUOTA_CODEX_SESSIONS=str(tmp / 'codex'), CODEX_HOME=str(tmp / 'codex')):
        got = sb.started_workers(str(tmp / 'log.jsonl'), by_balance=True)
        check((got['openai']['3h'], got['anthropic']['3h']) == (1, 2), 'only what the balance decided counts: %s' % got)
        check(sb.unread_meters() == [], 'a meter is read only where one is signed in: %s' % sb.unread_meters())
        (tmp / 'codex' / 'auth.json').write_text('{}')
        check(sb.unread_meters() == ['openai Pro'], 'a meter not read for 24 h: %s' % sb.unread_meters())
        check((sb.first_since('openai'), sb.first_since('anthropic')) == (100, 0), 'first since the change that made it first')


def test_status_counts_the_workers_started_from_this_machine():
    tmp = setup()
    (tmp / 'log.jsonl').write_text(''.join(json.dumps({'t': 'placement', 'phase': phase, 'provider': who, 'epoch': NOW - hours * 3600}) + '\n'
                                           for phase, who, hours in (('started', 'anthropic', 1), ('started', 'anthropic', 30),
                                                                     ('started', 'openai', 5), ('queued', 'openai', 1))))
    from unittest import mock
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import subscription_balance as sb
    with mock.patch.dict(os.environ, QUOTA_NOW=str(NOW), TZ='Asia/Bangkok'):
        got = sb.started_workers(str(tmp / 'log.jsonl'))
    check(got['anthropic']['3h'] == 1 and got['anthropic']['24h'] == 1 and got['openai']['3h'] == 0 and got['openai']['24h'] == 1,
          'launches per provider: %s' % got)


def test_weekly_loss_risk_has_no_multi_hour_leader_margin():
    import copy
    from unittest import mock
    sys.path.insert(0, str(ENGINE.parent))
    import subscription_balance as sb
    def row(provider, used, hours, **extra):
        return dict(provider=provider, used=used, headroom=95 - used, resets_at=NOW + hours * 3600,
                    reset_quality='observed', assumed=False, away=False, **extra)
    # Near equal spend rates must still favor the much larger amount at risk.
    rows = [row('anthropic', 38, 102), row('openai', 6, 162)]
    check(sb.order_rows(copy.deepcopy(rows), 'anthropic', NOW - 7200, NOW)[0] == 'openai',
          'a near rate tie cannot hold the fuller plan in front for hours')
    # A small numerical crossover gets only a bounded hold, not a multiplicative margin.
    rows = [row('anthropic', 35, 80), row('openai', 35, 79)]
    check(sb.order_rows(copy.deepcopy(rows), 'anthropic', NOW - 60, NOW)[0] == 'anthropic' and
          sb.order_rows(copy.deepcopy(rows), 'anthropic', NOW - 301, NOW)[0] == 'openai',
          'a near-tie hold expires after five minutes')
    rows = [row('anthropic', 84, 0.02), row('openai', 12, 48)]
    check(sb.order_rows(rows, 'anthropic', NOW - 1, NOW)[0] == 'openai' and rows[1]['loss_before_full'],
          'spare quota leads immediately when the alternative is over 80, with no hold')
    rows = [row('anthropic', 18, 100), row('openai', 0, 168)]
    rows[1]['reset_quality'], rows[1]['resets_at'] = 'weak', None
    check(sb.order_rows(rows, at=NOW)[0] == 'openai' and rows[1]['urgency'] == 95 / 72,
          'an unused weak-date week retains headroom without inventing a deadline')
    tied = [row('anthropic', 35, 72), row('openai', 35, 168)]
    tied[1]['reset_quality'] = 'weak'
    check(sb.order_rows(tied, 'openai', NOW - 1, NOW)[0] == 'anthropic',
          'a sure deadline beats a weak date at equal score without a tie hold')
    with mock.patch.object(sb, 'decide', return_value=dict(rows=[dict(rows[1], own_login=False, assumed=True)])):
        import worker_launch
        with mock.patch.object(sb, 'preferred', return_value={}):
            check('assumed' in worker_launch.balance_why('openai'), 'a launch never prints an assumed number as a measured one')


def test_a_short_window_never_supplies_weekly_usage_or_urgency():
    from unittest import mock
    sys.path.insert(0, str(ENGINE.parent))
    import subscription_balance as sb
    sub = dict(provider='anthropic')
    short = {'five_hour': dict(pct=0, resets_at=NOW + 3 * 3600)}
    with mock.patch.object(sb.quota_resume, 'now', return_value=NOW), \
            mock.patch.object(sb, 'subs_of', return_value=[sub]), \
            mock.patch.object(sb, 'cached_reading', return_value=dict(windows=short, read_at=NOW, source='live claude reading')):
        check(sb.reading(sub)['used'] is None and sb.reading(sub)['resets_at'] is None,
              'a short-only Claude reading says its week is unknown')
        short['seven_day'] = dict(pct=14, resets_at=NOW + 4 * 86400)
        short['five_hour']['pct'] = 96
        result = sb.reading(sub)
        check(result['used'] == 14 and result['blocked'], 'a short window can hold admission while the week remains its own number')
    codex = dict(provider='openai')
    for duration, used in ((300, None), (10080, 0)):
        with mock.patch.object(sb.quota_resume, 'now', return_value=NOW), \
                mock.patch.object(sb, 'cached_reading', return_value=dict(windows={
                    'primary': dict(pct=0, resets_at=NOW + 7 * 86400, window_minutes=duration)},read_at=NOW,source='live codex reading')):
            result = sb.reading(codex)
        check(result['used'] == used and result['resets_at'] is None, 'duration identifies a week; an unused moving date is unknown')


def test_launch_explanation_never_borrows_a_blocked_local_plans_number():
    from unittest import mock
    sys.path.insert(0, str(ENGINE.parent))
    import subscription_balance as sb
    import worker_launch
    common = dict(provider='anthropic', resets_at=NOW + 86400, reset_quality='observed',
                  own_login=False, needs=None, assumed=False, account='you@acme.example')
    rows = [dict(common, used=1, headroom=94, away=False, blocked=True, organization='0000-a'),
            dict(common, used=30, headroom=65, away=True, blocked=False, organization='0000-b')]
    providers = sb.order_rows(rows, at=NOW)
    with mock.patch.object(sb, 'decide', return_value=dict(rows=rows, order=providers)), \
            mock.patch.object(sb, 'preferred', return_value={}):
        check(sb.leading_row('anthropic')['organization'] == '0000-b' and sb.used_percent('anthropic') == 30,
              'the selected remote eligible plan supplies the explanation instead of a blocked local plan')
        check('30% used' in worker_launch.balance_why('anthropic'), 'launch evidence uses the eligible selected plan')
        rows[1]['needs'] = 'a manual reading'
        check(sb.leading_row('anthropic') == {} and '% used' not in worker_launch.balance_why('anthropic'),
              'no eligible plan gives no usage figure, never another plan\'s number')


def test_hourly_readings_try_each_plan_then_fallback_and_ask_once():
    from unittest import mock
    import contextlib
    sys.path.insert(0, str(ENGINE.parent))
    import subscription_balance as sb
    import obligations
    with tempfile.TemporaryDirectory() as temp, contextlib.ExitStack() as stack:
        root = Path(temp)
        subs = [dict(provider='anthropic', account='you@acme.example', organization='org-a', plan='Max'),
                dict(provider='anthropic', account='you@acme.example', organization='org-b', plan='Team'),
                dict(provider='openai', plan='Pro')]
        identity = dict(account='you@acme.example', organization='org-a')
        stack.enter_context(mock.patch.object(sb, 'load_subs', return_value=subs))
        stack.enter_context(mock.patch.object(sb, 'sub_folder', return_value=''))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'state', return_value=root))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'now', return_value=NOW))
        stack.enter_context(mock.patch.object(sb.quota_resume, 'login_key', return_value=identity))
        stack.enter_context(mock.patch.object(sb, 'signed_in_here', side_effect=lambda sub: sub.get('organization') != 'org-b'))
        native = stack.enter_context(mock.patch.object(sb.quota_resume, 'read_claude_meter', return_value={'seven_day': dict(pct=0, resets_at=0)}))
        codex = stack.enter_context(mock.patch.object(sb.quota_resume, 'read_codex_meter', side_effect=TimeoutError()))
        cached = {'windows': {'primary': dict(pct=22, resets_at=NOW+86400, window_minutes=10080)}, 'read_at': NOW-60, 'source': 'live cached codex reading'}
        fallback = stack.enter_context(mock.patch.object(sb, 'cached_reading', side_effect=lambda sub: cached if sub['provider']=='openai' else {}))
        sb.read_on_clock()
        sb.read_on_clock()
        check(native.call_count == codex.call_count == 1, 'the existing clock attempts each native login once an hour')
        check(fallback.call_count == 3, 'each plan captures its existing fallback before native reads can replace the cache')
        check(sb.reading(subs[0])['used'] == 0 and sb.reading(subs[0])['resets_at'] is None, 'a native unused week is measured zero with a weak unknown deadline')
        check(sb.reading(subs[1])['used'] is None and sb.reading(subs[2])['used'] == 22, 'two organizations never share the successful native number')
        snapshot = sb.reading_snapshot()
        items, events = {}, []
        stack.enter_context(mock.patch.object(obligations, 'store_state', side_effect=lambda _: (items, {})))
        def add(_, row, **kw):
            events.append(row)
            items[row['id']] = dict(items.get(row['id']) or {}, **row, state='closed' if row['t']=='close' else 'open')
        stack.enter_context(mock.patch.object(obligations, 'store_add', side_effect=add))
        sb.report_readings([snapshot], root, NOW)
        sb.report_readings([snapshot], root, NOW+30)
        check(not [r for r in events if r.get('source')=='subscription-reading'], 'one failed hourly attempt opens no question')
        snapshot[sb.plan_id(subs[1])]['attempted_at']=NOW+3600
        sb.report_readings([snapshot], root, NOW+3600)
        questions = [r for r in events if r.get('source')=='subscription-reading']
        daily = [r for r in events if r.get('source')=='subscription-daily']
        check(len(questions)==1 and len(daily)==1 and len(daily[0]['item'].splitlines())==4 and 'org-b' in questions[0]['item'],
              'one open question per unknown plan and one daily row with a line per plan, with exact organization')
        check('weekly used percent' in questions[0]['item'] and '/usage' in questions[0]['item'], 'a question names the screen and the number to send')
        import agent_roles
        live={'subs':{'t2':dict(scope='config',profile='personal',area='config',blocked=False)},
              'terms':{'t1':dict(live=True,name='orchestrator'),'t2':dict(live=True,name='config')}, 'tops':{'t1'},
              'me':dict(address='t1',role='orchestrator',scope='project',profile='personal')}
        delivered=agent_roles.handed(questions+daily,live,config_root=True)
        check({r['id'] for r in delivered}=={r['id'] for r in questions+daily},
              'the existing role router hands both the question and each daily line to the Orchestrator, including in the config root')
        remote = {sb.plan_id(subs[1]): {'read_at': NOW, 'windows': {'seven_day': dict(pct=37, resets_at=NOW+86400)}, 'source': 'live remote reading'}}
        sb.report_readings([snapshot, remote], root, NOW+3660)
        check(items['subscription-reading-'+sb.plan_id(subs[1])]['state']=='closed', 'the other machine existing hourly transport closes the exact plan question')
        check(not sb.collect_readings([snapshot, remote], NOW+sb.READING_AGE_S+1)[sb.plan_id(subs[1])], 'a reading past 75 minutes is unknown, including remote readings')


def test_daily_quota_keeps_each_reset_and_never_passes_unknown_loss():
    from unittest import mock
    sys.path.insert(0, str(ENGINE.parent))
    import subscription_balance as sb
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume, 'state', return_value=Path(temp)), \
            mock.patch.object(sb, 'load_subs', return_value=[dict(provider='openai', plan='Pro'), dict(provider='anthropic', plan='Max')]):
        a, b = sb.load_subs()
        def snap(sub, used, at, reset):
            key='primary' if sub['provider']=='openai' else 'seven_day'
            return {sb.plan_id(sub): dict(read_at=at, source='live native reading', windows={key: dict(pct=used,resets_at=reset,window_minutes=10080)})}
        sb.record_daily({**snap(a,15,NOW,NOW+60),**snap(b,89,NOW,NOW+86400)},NOW)
        sb.record_daily({**snap(a,0,NOW+120,NOW+7*86400),**snap(b,90,NOW+120,NOW+86400)},NOW+120)
        lines=sb.record_daily({},NOW+86400)
        check('last unused 85%' in lines[0][1] and 'estimated miss' in lines[0][1] and 'loss unknown' in lines[0][1], 'daily completed-day line preserves the reset estimate and names a miss while another plan was over 80')
        saved=sb.quota_resume.read_json(Path(temp)/'subscription-daily.json',{})
        check(saved[sb.plan_id(a)]['resets'][0]['verdict']=='unknown', 'an hourly bracket never pretends exact reset loss was measured')
        sb.record_daily(snap(a,0,NOW+86460,NOW+8*86400),NOW+86460)
        saved=sb.quota_resume.read_json(Path(temp)/'subscription-daily.json',{})
        check(saved[sb.plan_id(a)]['resets'][-1]['kind']=='date moved or interval unobserved', 'a moving unused reset date alone never proves a refresh')


def test_codex_reading_age_is_the_rate_event_not_an_idle_files_mtime():
    from unittest import mock
    sys.path.insert(0, str(ENGINE.parent))
    import subscription_balance as sb
    with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ,QUOTA_CODEX_SESSIONS=temp), \
            mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), mock.patch.object(sb.quota_resume,'now',return_value=NOW):
        import datetime as dt
        row={'timestamp':dt.datetime.fromtimestamp(NOW-7200,dt.timezone.utc).isoformat(),'payload':{'rate_limits':{
            'primary':dict(used_percent=13,resets_at=NOW+86400,window_minutes=10080),'plan_type':'pro'}}}
        path=Path(temp)/'reading.jsonl'
        path.write_text(json.dumps(row,separators=(',',':'))+'\n')
        os.utime(path,(NOW,NOW))
        check(sb.meter_read_at(dict(provider='openai'))==NOW-7200, 'touching an idle transcript never refreshes the rate-limit reading')
        check(sb.cached_reading(dict(provider='openai'))=={}, 'stale session event cannot pass the one-hour fallback freshness check')


def test_review_cold_start_does_not_trust_a_three_hour_meter():
    from unittest import mock
    import subscription_balance as sb
    named=dict(provider='anthropic',account='you@acme.example',organization='org-a',plan='Max')
    check(sb.plan_id(named)==sb.plan_id(dict(named,plan='Renamed')) and sb.plan_id(named)!=sb.plan_id(dict(named,organization='org-b')),
          'known plan identity is address plus organization, stable across display-label changes')
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb.quota_resume,'now',return_value=NOW), mock.patch.object(sb.quota_resume,'codex_log_reading',return_value={}):
        Path(temp,'codex-reading.json').write_text(json.dumps(dict(read_at=NOW-10800,windows={
            'primary':dict(pct=5,resets_at=NOW+86400,window_minutes=10080)})))
        check(sb.reading(dict(provider='openai',plan='Pro'))['used'] is None, 'review 1: cold start rejects the three-hour-old identified week')


def test_review_expired_manual_zero_is_unknown_for_every_consumer():
    from unittest import mock
    import subscription_balance as sb
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb.quota_resume,'now',return_value=NOW), mock.patch.object(sb.quota_resume,'codex_log_reading',return_value={}):
        sub=dict(provider='openai',plan='Pro',resets_at=NOW-600,stated=dict(used_pct=0,at=NOW-1200))
        cached=sb.cached_reading(sub)
        sb.quota_resume.write_json(Path(temp)/'subscription-readings.json',{sb.plan_id(sub):{'reading':cached}})
        check(sb.reading(sub)['used'] is None, 'review 2: a fresh manual zero with an expired reset never supplies ordering')
        with mock.patch.object(sb,'load_subs',return_value=[sub]):
            check(not sb.usable_week(sub,cached) and not sb.collect_readings([{sb.plan_id(sub):cached}])[sb.plan_id(sub)],
                  'review 2: expired manual zero fails the common validity rule')
        sub.pop('resets_at')
        valid=sb.cached_reading(sub)
        check(sb.usable_week(sub,valid), 'a measured manual unused week with no reset is valid')


def test_review_remote_aggregate_feeds_the_order_and_keeps_event_provenance():
    from unittest import mock
    import subscription_balance as sb
    import obligations
    sub=dict(provider='anthropic',plan='Team',account='you@acme.example',organization='org-b')
    other=dict(provider='openai',plan='Pro')
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb.quota_resume,'now',return_value=NOW), mock.patch.object(sb,'load_subs',return_value=[sub,other]), \
            mock.patch.object(sb,'sub_folder',return_value=''), mock.patch.object(sb,'sub_key',return_value=dict(account=sub['account'],organization='org-b')), \
            mock.patch.object(sb,'cached_reading',return_value={}), mock.patch.object(obligations,'store_state',return_value=({},{})), \
            mock.patch.object(obligations,'store_add'), mock.patch.object(sb.quota_resume,'login_address',return_value='other@acme.example'), \
            mock.patch.object(sb,'preferred',return_value={}), mock.patch.object(sb,'identity_path',return_value=Path(temp)/'identity.json'):
        sb.quota_resume.write_json(Path(temp)/'subscription-readings.json',{sb.plan_id(sub):{'reading':{'windows':{},'read_at':0}}})
        remote={sb.plan_id(sub):dict(read_at=NOW-60,origin='box-b',source='live remote claude reading',windows={
            'seven_day':dict(pct=11,resets_at=NOW+86400)})}
        remote[sb.plan_id(sub)].update(current_login=dict(account=sub['account'],organization='org-b'),access_at=NOW)
        remote[sb.plan_id(other)]=dict(read_at=NOW,origin='home',source='live native codex reading',windows={
            'primary':dict(pct=85,resets_at=NOW+86400,window_minutes=10080)})
        result=sb.report_readings([remote],Path(temp),NOW)
        check(result['unknown']==0 and sb.reading(sub)['used']==11, 'review 3: the exact remote plan feeds ordering as well as closing its question')
        check(sb.decide()['order'][:1]==['anthropic'], 'review 3: an available remote spare plan can lead a fuller local provider')
        saved=sb.quota_resume.read_json(Path(temp)/'subscription-aggregate.json',{}).get(sb.plan_id(sub),{})
        check(saved.get('origin')=='box-b' and saved.get('read_at')==NOW-60, 'review 3: aggregate retains event time and machine provenance')


def test_review_a_multi_week_gap_never_passes_the_daily_loss_measure():
    from unittest import mock
    import subscription_balance as sb
    sub=dict(provider='openai',plan='Pro')
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb,'load_subs',return_value=[sub]):
        def row(used,at,reset):
            return {sb.plan_id(sub):dict(read_at=at,source='live native codex reading',windows={'primary':dict(pct=used,resets_at=reset,window_minutes=10080)})}
        sb.record_daily(row(90,NOW,NOW+86400),NOW)
        late=NOW+8*86400
        sb.record_daily(row(0,late,late+7*86400),late)
        lines=sb.record_daily({},late+86400)
        check('SLI pass' not in lines[0][1] and 'unknown' in lines[0][1], 'review 4: an eight-day unread gap cannot pass any intervening week')
        saved=sb.quota_resume.read_json(Path(temp)/'subscription-daily.json',{})[sb.plan_id(sub)]
        check(saved.get('gaps') and saved['resets'][-1].get('coverage_unknown'), 'review 4: the multi-week interval is durably recorded unknown')


def test_placement_snapshot_names_only_the_actual_signed_in_plan():
    from unittest import mock
    import subscription_balance as sb
    subs=[dict(provider='anthropic',account='you@acme.example',organization='org-a',plan='Max'),
          dict(provider='anthropic',account='you@acme.example',organization='org-b',plan='Team')]
    signed=dict(account='you@acme.example',organization='org-b')
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb.quota_resume,'now',return_value=NOW), mock.patch.object(sb,'load_subs',return_value=subs), \
            mock.patch.object(sb,'sub_folder',return_value=''), mock.patch.object(sb,'sub_key',side_effect=lambda s:dict(account=s['account'],organization=s['organization'])), \
            mock.patch.object(sb,'signed_in_here',side_effect=lambda s:s['organization']==signed['organization']), \
            mock.patch.object(sb.quota_resume,'login_key',return_value=signed), mock.patch.object(sb,'plan_readings',return_value={}), \
            mock.patch.object(sb,'cached_reading',return_value=dict(read_at=NOW,source='live claude reading',windows={'seven_day':dict(pct=10,resets_at=NOW+86400)})), \
            mock.patch.object(sb.quota_resume,'read_claude_meter') as native:
        rows=sb.placement_snapshot()
        check(list(rows)==[sb.plan_id(subs[1])] and rows[sb.plan_id(subs[1])]['organization']=='org-b',
              'the machine probe offers only its actual signed-in plan, never another organization sharing the address')
        check(not native.called, 'placement reads saved metadata and performs no native meter request')



def test_review_origin_does_not_make_a_departed_plan_available():
    from unittest import mock
    import subscription_balance as sb
    import obligations
    sub=dict(provider='anthropic',plan='Team',account='you@acme.example',organization='org-b')
    other=dict(provider='openai',plan='Pro')
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb.quota_resume,'now',return_value=NOW), mock.patch.object(sb,'load_subs',return_value=[sub,other]), \
            mock.patch.object(sb,'sub_folder',return_value=''), mock.patch.object(sb,'sub_key',return_value=dict(account=sub['account'],organization='org-b')), \
            mock.patch.object(sb,'cached_reading',return_value={}), mock.patch.object(obligations,'store_state',return_value=({},{})), \
            mock.patch.object(obligations,'store_add'), mock.patch.object(sb.quota_resume,'login_address',return_value='you@acme.example'), \
            mock.patch.object(sb.quota_resume,'login_key',return_value=dict(account=sub['account'],organization='org-a')), \
            mock.patch.object(sb,'preferred',return_value={}), mock.patch.object(sb,'identity_path',return_value=Path(temp)/'identity.json'):
        rows={sb.plan_id(sub):dict(read_at=NOW-2100,origin='box-r',source='live cached claude reading',
                    current_login=dict(account=sub['account'],organization='org-a'),access_at=NOW,
                    windows={'seven_day':dict(pct=1,resets_at=NOW+86400)}),
              sb.plan_id(other):dict(read_at=NOW,source='live codex reading',windows={
                    'primary':dict(pct=55,resets_at=NOW+86400,window_minutes=10080)})}
        sb.report_readings([rows],Path(temp),NOW)
        decision=sb.decide()
        check(sb.reading(sub)['used']==1 and decision['rows'][0]['away'] and decision['order'][:1]==['openai'],
              'review 5: provenance keeps usage known but cannot promote a departed plan as available')
        rows[sb.plan_id(sub)]['current_login']['organization']='org-b'
        sb.report_readings([rows],Path(temp),NOW)
        check(not sb.decide()['rows'][0]['away'] and sb.decide()['order'][:1]==['anthropic'],
              'the exact current login in the same snapshot can promote the remote plan')


def test_review_a_48_hour_gap_is_unknown_even_inside_a_regular_week():
    from unittest import mock
    import subscription_balance as sb
    sub=dict(provider='openai',plan='Pro')
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb,'load_subs',return_value=[sub]):
        def row(used,at,reset):
            return {sb.plan_id(sub):dict(read_at=at,source='live native codex reading',windows={'primary':dict(pct=used,resets_at=reset,window_minutes=10080)})}
        sb.record_daily(row(90,NOW,NOW+3600),NOW)
        late=NOW+48*3600
        sb.record_daily(row(0,late,late+7*86400),late)
        lines=sb.record_daily({},late+86400)
        check('SLI pass' not in lines[0][1] and 'unknown' in lines[0][1], 'review 6: a scheduled and an early reset hidden in 48 hours never pass')
        event=sb.quota_resume.read_json(Path(temp)/'subscription-daily.json',{})[sb.plan_id(sub)]['resets'][-1]
        check(event['coverage_unknown'] and not event['estimated_miss'], 'over six hours supplies neither a pass nor a miss')


def test_one_plan_is_asked_at_most_once_in_24_hours_even_after_a_fresh_reading():
    from unittest import mock
    import subscription_balance as sb
    import obligations
    sub=dict(provider='openai',plan='Pro')
    items,events={},[]
    def add(_,row,**kw):
        events.append(row)
        items[row['id']]=dict(items.get(row['id']) or {},**row,state='closed' if row['t']=='close' else 'open')
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb.quota_resume,'now',return_value=NOW), mock.patch.object(sb,'load_subs',return_value=[sub]), \
            mock.patch.object(obligations,'store_state',side_effect=lambda _:(dict(items),{})), \
            mock.patch.object(obligations,'store_add',side_effect=add):
        first={sb.plan_id(sub):dict(attempted_at=NOW-3600)}
        second={sb.plan_id(sub):dict(attempted_at=NOW)}
        sb.report_readings([first],Path(temp),NOW-3600)
        sb.report_readings([second],Path(temp),NOW)
        fresh={sb.plan_id(sub):dict(read_at=NOW+60,source='live reading',windows={'primary':dict(pct=12,resets_at=NOW+86400,window_minutes=10080)})}
        sb.report_readings([fresh],Path(temp),NOW+60)
        for at in (NOW+4801,NOW+12*3600,NOW+86400-1):
            result=sb.report_readings([{sb.plan_id(sub):dict(attempted_at=at)}],Path(temp),at)
            check(result['unknown']==1,'suppressed questions leave the plan explicitly unknown')
        questions=[r for r in events if r.get('source')=='subscription-reading']
        check(len(questions)==1 and items['subscription-reading-'+sb.plan_id(sub)]['state']=='closed',
              'a closed question does not reopen at the next failed hour')
        sb.report_readings([{sb.plan_id(sub):dict(attempted_at=NOW+86400)}],Path(temp),NOW+86400)
        check(len([r for r in events if r.get('source')=='subscription-reading'])==2,
              'one question may open again after a full 24 hours from its last opening')


def test_one_daily_row_holds_all_plans_and_closes_the_previous_day():
    from unittest import mock
    import subscription_balance as sb
    import obligations
    subs=[dict(provider='openai',plan='Pro'),dict(provider='anthropic',plan='Max')]
    items,events={},[]
    def add(_,row,**kw):
        events.append(row)
        items[row['id']]=dict(items.get(row['id']) or {},**row,state='closed' if row['t']=='close' else 'open')
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb.quota_resume,'now',return_value=NOW), mock.patch.object(sb,'load_subs',return_value=subs), \
            mock.patch.object(sb,'sub_folder',return_value=''), \
            mock.patch.object(obligations,'store_state',side_effect=lambda _:(dict(items),{})), \
            mock.patch.object(obligations,'store_add',side_effect=add):
        sb.report_readings([],Path(temp),NOW)
        sb.report_readings([],Path(temp),NOW+60)
        daily=[r for r in items.values() if r.get('source')=='subscription-daily']
        check(len(daily)==1 and len(daily[0]['item'].splitlines())==3 and 'Pro' in daily[0]['item'] and 'Max' in daily[0]['item'],
              'one row per completed day contains one line for each plan and does not repeat hourly')
        sb.report_readings([],Path(temp),NOW+86400)
        daily=[r for r in items.values() if r.get('source')=='subscription-daily']
        check(len(daily)==2 and sum(r['state']=='open' for r in daily)==1 and sum(r['state']=='closed' for r in daily)==1,
              'the next daily row closes the previous row automatically without deleting its evidence')


def hourly_native_fixture(reader, folders=('a',)):
    """Only temporary state and fake native readers; no meter, login or wall-clock wait."""
    import contextlib
    from unittest import mock
    import subscription_balance as sb
    stack = contextlib.ExitStack()
    root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    subs = [dict(provider='anthropic', account='you@acme.example', organization=folder, folder=folder) for folder in folders]
    stack.enter_context(mock.patch.object(sb.quota_resume, 'state', return_value=root))
    stack.enter_context(mock.patch.object(sb, 'load_subs', return_value=subs))
    stack.enter_context(mock.patch.object(sb, 'sub_folder', side_effect=lambda s:s['folder']))
    stack.enter_context(mock.patch.object(sb, 'signed_in_here', return_value=True))
    stack.enter_context(mock.patch.object(sb.quota_resume, 'login_key', side_effect=lambda folder:dict(account='you@acme.example', organization=folder)))
    stack.enter_context(mock.patch.object(sb, 'cached_reading', return_value={}))
    stack.enter_context(mock.patch.object(sb.quota_resume, 'read_claude_meter', side_effect=reader))
    return stack, root, subs


def test_hourly_accepts_a_30_second_read_and_dates_it_at_completion():
    from unittest import mock
    import time
    import subscription_balance as sb
    elapsed = [0]
    def native(folder, *, unused, timeout):
        elapsed[0] = 30
        if timeout < 30:
            raise TimeoutError('a valid Mac read needs 30 seconds')
        return {'seven_day':dict(pct=20, resets_at=NOW+86400)}
    stack, root, subs = hourly_native_fixture(native)
    with stack, mock.patch.object(time, 'monotonic', side_effect=lambda:elapsed[0]), \
            mock.patch.object(sb.quota_resume, 'now', side_effect=lambda:NOW+elapsed[0]):
        sb.read_on_clock()
        row=sb.plan_readings()[sb.plan_id(subs[0])]['reading']
        check(row.get('windows',{}).get('seven_day',{}).get('pct')==20 and row.get('read_at')==NOW+30,
              'a 30-second native reading is accepted and its event time is its completion')
    elapsed[0] = 0
    def late(folder, *, unused, timeout):
        elapsed[0] = 41
        return {'seven_day':dict(pct=20, resets_at=NOW+86400)}
    stack, root, subs=hourly_native_fixture(late)
    with stack, mock.patch.object(time,'monotonic',side_effect=lambda:elapsed[0]), \
            mock.patch.object(sb.quota_resume,'now',side_effect=lambda:NOW+elapsed[0]), \
            mock.patch.object(sb,'cached_reading',side_effect=lambda _:dict(read_at=NOW+41,windows={'seven_day':dict(pct=20,resets_at=NOW+86400)}) if elapsed[0] else {}):
        sb.read_on_clock()
        check(not sb.plan_readings()[sb.plan_id(subs[0])]['reading'].get('windows'),
              'a native reader returning beyond 40 seconds is failed even if it saved its cache before returning')


def test_hourly_reads_two_signed_in_folders_side_by_side():
    import threading
    from unittest import mock
    import subscription_balance as sb
    barrier=threading.Barrier(2)
    entered=[]
    def native(folder, *, unused, timeout):
        entered.append(folder)
        barrier.wait(timeout=0.4)
        return {'seven_day':dict(pct=20, resets_at=NOW+86400)}
    stack, root, subs=hourly_native_fixture(native, ('a','b'))
    with stack, mock.patch.object(sb.quota_resume,'now',return_value=NOW):
        sb.read_on_clock()
        check(set(entered)=={'a','b'} and all(sb.plan_readings()[sb.plan_id(s)]['reading'].get('windows') for s in subs),
              'both native folders must enter before either finishes, rather than read serially')


def test_only_two_distinct_failed_hourly_attempts_open_a_question():
    from unittest import mock
    import subscription_balance as sb
    import obligations
    sub=dict(provider='openai',plan='Pro')
    items,events={},[]
    def add(_,row,**kw):
        events.append(row)
        items[row['id']]=dict(items.get(row['id']) or {},**row,state='closed' if row['t']=='close' else 'open')
    with tempfile.TemporaryDirectory() as temp, mock.patch.object(sb.quota_resume,'state',return_value=Path(temp)), \
            mock.patch.object(sb,'load_subs',return_value=[sub]), \
            mock.patch.object(obligations,'store_state',side_effect=lambda _:(dict(items),{})), \
            mock.patch.object(obligations,'store_add',side_effect=add):
        snap={sb.plan_id(sub):dict(attempted_at=NOW)}
        sb.report_readings([snap],Path(temp),NOW)
        sb.report_readings([snap],Path(temp),NOW+30)
        check(not [r for r in events if r.get('source')=='subscription-reading'],
              'first failed hour and repeated delivery open no question')
        snap[sb.plan_id(sub)]['attempted_at']=NOW+3600
        sb.report_readings([snap],Path(temp),NOW+3600)
        check(len([r for r in events if r.get('source')=='subscription-reading'])==1,
              'the second distinct failed hourly attempt opens exactly one question')


def test_hourly_freshness_accepts_70_minutes_but_rejects_80():
    from unittest import mock
    import subscription_balance as sb
    sub=dict(provider='openai',plan='Pro')
    row=dict(read_at=NOW-70*60,source='live cached reading',windows={'primary':dict(pct=20,resets_at=NOW+86400,window_minutes=10080)})
    with mock.patch.object(sb.quota_resume,'now',return_value=NOW), mock.patch.object(sb,'load_subs',return_value=[sub]):
        check(sb.fresh_reading(row) and sb.collect_readings([{sb.plan_id(sub):row}],NOW)[sb.plan_id(sub)],
              'a 70-minute weekly event is fresh for both local and aggregate consumers')
        row['read_at']=NOW-80*60
        check(not sb.fresh_reading(row) and not sb.collect_readings([{sb.plan_id(sub):row}],NOW)[sb.plan_id(sub)],
              'an 80-minute weekly event is unknown for both consumers')


def main():
    test_hourly_accepts_a_30_second_read_and_dates_it_at_completion()
    test_hourly_reads_two_signed_in_folders_side_by_side()
    test_only_two_distinct_failed_hourly_attempts_open_a_question()
    test_hourly_freshness_accepts_70_minutes_but_rejects_80()
    test_one_plan_is_asked_at_most_once_in_24_hours_even_after_a_fresh_reading()
    test_one_daily_row_holds_all_plans_and_closes_the_previous_day()
    test_review_origin_does_not_make_a_departed_plan_available()
    test_review_a_48_hour_gap_is_unknown_even_inside_a_regular_week()
    for fn in (test_placement_snapshot_names_only_the_actual_signed_in_plan, test_review_cold_start_does_not_trust_a_three_hour_meter, test_review_expired_manual_zero_is_unknown_for_every_consumer,
               test_review_remote_aggregate_feeds_the_order_and_keeps_event_provenance, test_review_a_multi_week_gap_never_passes_the_daily_loss_measure,
               test_hourly_readings_try_each_plan_then_fallback_and_ask_once, test_daily_quota_keeps_each_reset_and_never_passes_unknown_loss,
               test_codex_reading_age_is_the_rate_event_not_an_idle_files_mtime, test_launch_explanation_never_borrows_a_blocked_local_plans_number,
               test_weekly_loss_risk_has_no_multi_hour_leader_margin, test_a_short_window_never_supplies_weekly_usage_or_urgency,
               test_the_provider_he_asked_for_leads_until_its_end_or_its_stop, test_a_start_after_his_word_ended_asks_the_numbers, test_one_number_for_every_plan_to_start_and_to_stop,
               test_a_new_login_joins_the_balance_by_itself_or_starts_nothing,
               test_a_login_joins_only_when_the_list_and_the_overlay_are_sure, test_a_plan_with_a_service_on_it_comes_last_and_is_never_refused,
               test_the_plan_of_a_service_near_its_stop_is_said_once_per_reset,
               test_simons_numbers, test_codex_at_its_stop_leaves_the_order, test_all_at_their_stop_then_reset,
               test_sub_needing_simon, test_two_claude_accounts_read_their_own_meter,
               test_a_machine_is_judged_by_its_own_account, test_each_real_run_records_how_often_the_order_changed_in_a_day,
               test_a_profiles_own_login_is_read_apart_and_never_moves_the_worker_order,
               test_a_short_window_never_moves_the_order_and_a_near_tie_stays,
               test_the_off_switch_stops_the_order_to_move_and_not_the_worker_order,
               test_an_account_not_signed_in_here_never_leads_the_order_of_this_machine,
               test_status_counts_the_workers_started_from_this_machine,
               test_the_alarm_reads_balance_starts_unread_meters_and_since_when_one_is_first):
        fn()
    print('subscription_balance.test.py: %s' % ('FAIL (%d)' % len(FAILURES) if FAILURES else 'ok'))
    sys.exit(1 if FAILURES else 0)


if __name__ == '__main__':
    main()
