#!/usr/bin/env python3
"""Balance work across Simon's AI subscriptions: spend the quota that would expire unused first, keep each sub's
reserve, and flip the worker provider order as subs cross their floors or reset.

WHY: Simon, 2026-12-11: "add this subscription load balancing as a skill to my config so that i can just tell you
which subs i have and their reset times and you can verify online schedules and just go to the limits back off then
wait for resets and or tell me to switch to different subs that i told you i have". Skill:
/sk:meta-subscription-load-balance. Soft stop and resume per session: bin/quota_resume.py.

SUBSCRIPTIONS (local, never committed): ~/.config/agents/subscriptions.local.json (AGENT_SUBSCRIPTIONS_FILE)
  {"subscriptions": [{"provider": "anthropic"|"openai", "plan": "Max", "role": "workers",
                      "reserve_role": "orchestrator"|"reviews", "floor_pct_left": 5,
                      "weekly_reset": {"weekday": "Sat", "time": "18:00", "tz": "Asia/Bangkok"} | null,
                      "workers_floor_pct_left": <kept from new workers only, optional; the soft stop keeps floor_pct_left>,
                      "resets_at": <epoch Simon stated, optional>, "stated": {"used_pct": 82, "at": <epoch>},
                      "needs": "what Simon must do to use it, e.g. a login, when it is not usable yet"}],
   "switch_orders": "off" | absent (off: no order to move the running agents is written or shown),
   "prefer": {"provider": "openai", "until": <epoch>, "words": "what he said"} | absent}

POLICY (one decision, recomputed on every reading):
  usable headroom = 100 - weekly used% - floor_pct_left (identified week first, else an explicitly stated figure)
  loss score      = usable headroom squared / hours to reset; weak dates use at most a three-day risk horizon
  worker order    = available subs with usable headroom, largest loss score first; a sub at its floor drops out of the worker order
                    and keeps only its reserve role (Codex: reviews); every sub at its floor -> order unchanged,
                    soft stop and resume take over (quota_resume.py) and the report names the next reset.
                    Short limits restrict admission only. Unknown weeks have no score. A near-tie hold ends after five minutes,
                    and never applies when spare quota can be used while another available plan is over 80 percent.
  preference      = the provider the owner asked to use first (`prefer`), with his words and an end: it leads the worker
                    order while it has usable headroom, and the numbers decide again at its end or at its floor. A start past
                    the end asks them itself, whatever order is still on file.
  `apply` writes the order to identity.local.json `workerProviderOrder` (agent_setup.worker_provider_order reads it)
  only when it changes, and records the switch in state/quota/balance-log.jsonl.

Commands:
  status [--json] [--refresh]  (--refresh reads both meters first)
                       every sub: used%, source of the figure, floor, reset, urgency; then the decided order
  apply [--dry-run] [--local]
                       write workerProviderOrder when the decided order differs; when the LEADING provider changes
                       on the Mac hub, flip every machine's overlay and queue the agent migration for the orchestrator
  prefer <provider> --until <ISO time with zone> --words "<his words>"   |   prefer none
                       put that provider first until then, at most 14 days ahead, on this machine; then apply --local
  stop-pct <provider>  the soft-stop percent quota_resume.py uses for that provider (100 - floor)

Standard library only; Python 3.9+. QUOTA_NOW, AGENT_HOME, AGENT_IDENTITY_FILE, AGENT_SUBSCRIPTIONS_FILE are seams.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_resume  # noqa: E402

RUNTIME = {'anthropic': 'claude', 'openai': 'codex'}
WEEKDAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']


def subs_path() -> Path:
    return Path(os.environ.get('AGENT_SUBSCRIPTIONS_FILE')
                or Path.home() / '.config' / 'agents' / 'subscriptions.local.json')

PREFER_AHEAD_S = 14 * 86400   # a standing word of his holds two weeks at most
LEAD_HOLD_S = 300  # a near tie may defer a change for five minutes after a real order change, never for hours
WEAK_RESET_HOURS = 72  # a three-day risk horizon protects spare quota without outranking a sure deadline tomorrow
ASSUMED = 'assumed: reset since Simon stated it'


def identity_path() -> Path:
    return Path(os.environ.get('AGENT_IDENTITY_FILE') or quota_resume.home() / 'identity.local.json')


def load_subs() -> list:
    data = quota_resume.read_json(subs_path(), {}) or {}
    return [s for s in data.get('subscriptions', []) if s.get('provider') in RUNTIME]


def sub_folder(sub: dict) -> str:
    """The login folder the sub's meter is read in: its `profile`'s own Claude folder, '' for the default login."""
    if sub.get('provider') != 'anthropic' or not sub.get('profile'):
        return ''
    import boundaries  # noqa: PLC0415
    return boundaries.login_home(sub['profile'], 'claude')


def sub_address(sub: dict) -> str:
    """The sub's login address, '' when the list holds only a label for it."""
    account = str(sub.get('account') or '').casefold()
    return account if '@' in account else ''


def sub_key(sub: dict) -> dict:
    """Optional organization in settings is resolved by the same identity owner as native login checks."""
    address = sub_address(sub)
    try:
        return quota_resume.wanted_login(address, str(sub.get('organization') or ''), sub_folder(sub))
    except ValueError:
        return {'account': address, 'organization': sub.get('organization') or '?'}


def subs_of(provider: str, folder: str = '') -> list:
    """The subs that share one login folder. Another login's use never counts here."""
    real = lambda path: os.path.realpath(path) if path else ''  # noqa: E731
    return [s for s in load_subs() if s['provider'] == provider and real(sub_folder(s)) == real(folder)]


def stop_pct(provider: str, folder: str = '') -> float | None:
    for sub in subs_of(provider, folder):
        if provider == 'anthropic' and sub.get('organization') and not signed_in_here(sub):
            continue
        if isinstance(sub.get('floor_pct_left'), (int, float)):
            return 100.0 - float(sub['floor_pct_left'])
    return None


def next_weekly(spec: dict, after: float | None = None) -> float | None:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(spec.get('tz') or 'UTC')
        hour, minute = (int(x) for x in spec['time'].split(':'))
        day = WEEKDAYS.index(spec['weekday'].lower()[:3])
    except Exception:  # noqa: BLE001
        return None
    after = quota_resume.now() if after is None else after
    base = dt.datetime.fromtimestamp(after, tz)
    when = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    when += dt.timedelta(days=(day - when.weekday()) % 7)
    if when.timestamp() <= after:
        when += dt.timedelta(days=7)
    return when.timestamp()


def weekly_window(provider: str, windows: dict) -> dict:
    """Only an identified plan week supplies weekly usage. Short and model-specific limits cannot stand in for it."""
    if provider == 'anthropic':
        return windows.get('seven_day') or {}
    return next((windows[k] for k in ('primary', 'secondary') if isinstance(windows.get(k), dict)
                 and windows[k].get('window_minutes') == 10080), {})


def reading(sub: dict) -> dict:
    """used%, reset epoch and where each came from: the live reading beats Simon's stated figures."""
    runtime = RUNTIME[sub['provider']]
    if runtime == 'codex':
        windows = quota_resume.codex_windows()
    elif sub_address(sub) or len(subs_of(sub['provider'], sub_folder(sub))) > 1:
        # Several Claude accounts share one status-line file: read only this account, by its address or its weekly reset.
        weekly = next_weekly(sub.get('weekly_reset') or {}) or sub.get('resets_at')
        windows = quota_resume.claude_account_windows(weekly, folder=sub_folder(sub), address=sub_address(sub),
                                                     organization=sub_key(sub).get('organization') or '')
    else:
        windows = quota_resume.claude_windows(sub_folder(sub))
    windows = quota_resume.counting(windows)   # a full week of one model is not a full account
    live = [w for w in windows.values() if w.get('resets_at', 0) > quota_resume.now()]
    weekly = weekly_window(sub['provider'], windows)
    held = any(w['pct'] >= 100 - workers_floor(sub) for w in live)
    if weekly and weekly.get('resets_at', 0) > quota_resume.now():
        # An unused period's moving now-plus-a-week date is an estimate, not an observed deadline.
        placeholder = weekly['pct'] == 0 and abs(weekly['resets_at'] - quota_resume.now() - 7 * 86400) <= 120
        return {'used': weekly['pct'], 'resets_at': None if placeholder else weekly['resets_at'],
                'weekly_resets_at': None if placeholder else weekly['resets_at'], 'blocked': held,
                'reset_quality': 'weak' if sub['provider'] == 'openai' or placeholder else 'observed',
                'source': 'live %s reading' % runtime, 'windows': [(w['pct'], w['resets_at']) for w in live]}
    if live:
        return {'used': None, 'resets_at': None, 'weekly_resets_at': None, 'blocked': held,
                'reset_quality': 'unknown', 'source': 'weekly usage unknown (short or unidentified limits only)'}
    stated = sub.get('stated') or {}
    resets = sub.get('resets_at') or next_weekly(sub.get('weekly_reset') or {}, stated.get('at'))
    if resets and resets <= quota_resume.now():           # a stated week has ended: its usage reset with it
        return {'used': 0.0, 'resets_at': next_weekly(sub.get('weekly_reset') or {}) or resets + 7 * 86400,
                'weekly_resets_at': None, 'source': ASSUMED, 'reset_quality': 'weak'}
    return {'used': float(stated['used_pct']) if 'used_pct' in stated else None, 'resets_at': resets,
            'weekly_resets_at': None, 'reset_quality': 'weak' if sub['provider'] == 'openai' else 'stated',
            'source': 'stated by Simon' if 'used_pct' in stated else 'no reading'}


def eligible_rows(rows: list) -> list:
    return [r for r in rows if r.get('headroom') and r.get('loss_score') is not None
            and not r.get('needs') and not r.get('own_login') and not r.get('blocked')]


def allocation_rank(row: dict) -> tuple:
    return (bool(row.get('away')), bool(row.get('assumed')), not row.get('loss_before_full'), -row['loss_score'],
            row.get('reset_quality') == 'weak', -row['headroom'], row['provider'])


def order_rows(rows: list, lead: str = '', since: float = 0, at: float | None = None) -> list:
    """Strict fallback order: risk weights spare weekly quota twice; no distribution or model call is involved."""
    at = quota_resume.now() if at is None else at
    for row in rows:
        headroom = row.get('headroom')
        hours = max((row['resets_at'] - at) / 3600, 0.25) if row.get('resets_at') else None
        if row.get('reset_quality') == 'weak':
            hours = min(hours or WEAK_RESET_HOURS, WEAK_RESET_HOURS)
        row['urgency'] = headroom / hours if headroom is not None and hours else None
        row['loss_score'] = headroom * row['urgency'] if row['urgency'] is not None else None
    usable = eligible_rows(rows)
    for row in usable:
        row['loss_before_full'] = row.get('used') is not None and row['used'] < 80 and any(
            other is not row and other.get('used') is not None and other['used'] > 80 for other in usable)
    usable.sort(key=allocation_rank)
    order = list(dict.fromkeys(r['provider'] for r in usable))
    best = {provider: next(r for r in usable if r['provider'] == provider) for provider in order}
    if lead in order[1:] and since and 0 <= at - since < LEAD_HOLD_S:
        first, current = best[order[0]], best[lead]
        same_access = (bool(first.get('away')), bool(first.get('assumed'))) == (bool(current.get('away')), bool(current.get('assumed')))
        sure_before_weak = first.get('reset_quality') != 'weak' and current.get('reset_quality') == 'weak'
        if same_access and not first['loss_before_full'] and not sure_before_weak and first['loss_score'] <= current['loss_score'] * 1.02:
            order.remove(lead)
            order.insert(0, lead)
    return order


def workers_floor(sub: dict) -> float:
    """The percent no new worker may spend: the sub's floor, or more where it is kept for what already runs. The soft stop reads
    `floor_pct_left` alone, so what runs on that account goes on."""
    kept = sub.get('workers_floor_pct_left')
    return max(float(sub.get('floor_pct_left', 5)), float(kept) if isinstance(kept, (int, float)) and not isinstance(kept, bool) else 0.0)


def machine_stop(provider: str, windows: dict, role: str | None = None) -> str | None:
    """Why the account a machine is signed in to takes no more agents, or None. `windows` is that machine's own live
    reading; two accounts of one provider are told apart by their weekly reset. Below its floor an account serves only
    its reserve role. The worker order is one answer for the whole fleet, so it cannot say this: 22 Dec 2026, "Claude
    first" was right for the servers' account (35% used) and put workers on the Mac's (94% used, floor 50). No reading
    or no matching account answers None."""
    live = [w for w in quota_resume.counting(windows or {}).values() if isinstance(w, dict) and isinstance(w.get('pct'), (int, float))
            and (w.get('resets_at') or 0) > quota_resume.now()]
    subs = subs_of(provider)  # the windows a machine reports are its default login's
    if not live or not subs:
        return None
    sub = subs[0]
    if len(subs) > 1:
        weekly = max(w['resets_at'] for w in live)
        week = 7 * 86400
        def apart(s):
            reset = next_weekly(s.get('weekly_reset') or {}) or s.get('resets_at')
            return min((reset - weekly) % week, (weekly - reset) % week) if reset else week
        sub = min(subs, key=apart)
        if apart(sub) > 1800:
            return None
    used, floor = max(w['pct'] for w in live), workers_floor(sub)
    if used < 100 - floor or (role and role == sub.get('reserve_role') and used < 95):
        return None
    return '%s account here is %d%% used and keeps %d%%%s' % (
        RUNTIME[provider], round(used), floor, ' for the %s only' % sub['reserve_role'] if sub.get('reserve_role') else '')


def preferred() -> dict:
    """The provider the owner asked to use first, {} when none is asked for or its time is over. 29 Dec 2026: he was low on
    Claude and asked for Codex first; a second Claude account with a fresh week led the order, and every start went against his word."""
    asked = (quota_resume.read_json(subs_path(), {}) or {}).get('prefer')
    if (not isinstance(asked, dict) or not isinstance(asked.get('provider'), str) or asked['provider'] not in RUNTIME
            or not str(asked.get('words') or '').strip()):
        return {}
    until = asked.get('until')
    return asked if type(until) in (int, float) and 0 < until - quota_resume.now() <= PREFER_AHEAD_S else {}


def preference_over() -> bool:
    """Whether the list still holds a word of his that no longer counts: the order on file may still follow it."""
    return bool((quota_resume.read_json(subs_path(), {}) or {}).get('prefer')) and not preferred()


def decide() -> dict:
    rows = []
    for sub in load_subs():
        r = reading(sub)
        floor = workers_floor(sub)
        headroom = None if r['used'] is None else max(0.0, 100.0 - r['used'] - floor)
        drift = (abs(r['weekly_resets_at'] - sub['resets_at']) > 3600 if r.get('weekly_resets_at') and sub.get('resets_at')
                 else False)
        # Claude names the address a login folder is signed in to. No address on file, or none it names, counts as before.
        signed = quota_resume.login_address(sub_folder(sub)) if sub_address(sub) else ''
        here = signed_in_here(sub) if signed else False
        rows.append({'provider': sub['provider'], 'plan': sub.get('plan'), 'used': r['used'], 'source': r['source'],
                     'floor_pct_left': floor, 'resets_at': r['resets_at'], 'headroom': headroom,
                     'reset_quality': r.get('reset_quality'), 'blocked': r.get('blocked', False),
                     'reserve_role': sub.get('reserve_role'), 'needs': sub.get('needs'), 'reset_drift': drift,
                     'own_login': bool(sub_folder(sub)), 'profile': sub.get('profile') or '', 'account': sub_address(sub),
                     'organization': sub_key(sub).get('organization') if sub['provider'] == 'anthropic' else '',
                     'organization_label': quota_resume.login_label(sub_key(sub)) if sub['provider'] == 'anthropic' else '',
                     'signed_in': here,
                     'away': sub['provider'] == 'anthropic' and bool(signed) and not here,
                     'assumed': r['source'] == ASSUMED})
    # The worker order is the fleet's, on default logins: a profile's own login is shown and never decides it.
    # An account this machine is not signed in to never leads its order, though it stays in it, so nothing is held for that
    # reason; and a use only assumed never beats one that was read (29 Dec 2026: a second account nobody had signed in to on
    # the servers read 0% there and put Claude first).
    lead = ((quota_resume.read_json(identity_path(), {}) or {}).get('workerProviderOrder') or [''])[0]
    order = order_rows(rows, lead, first_since(lead) if lead else 0)
    asked = preferred()
    if asked.get('provider') in order:  # one at its floor is not in the order: no word of his spends the reserve
        order.sort(key=lambda provider: provider != asked['provider'])
    asks = ['%s: %s' % (r['provider'], r['needs']) for r in rows if r['needs'] and r['headroom']]
    if not order and rows and all(r['used'] is not None for r in rows):
        soonest = min((r['resets_at'] for r in rows if r['resets_at']), default=None)
        asks.append('every sub is at its floor; soft stop until %s' % (quota_resume.clock(soonest) if soonest else '?'))
    elif not order and rows:
        asks.append('weekly usage unknown; no measured order (the last order stays in place)')
    return {'rows': rows, 'order': order, 'asks': asks, 'prefer': asked}


def leading_row(provider: str) -> dict:
    """The plan represented by this provider's ordering decision, with its source beside its usage."""
    rows = [r for r in eligible_rows(decide()['rows']) if r['provider'] == provider and r.get('used') is not None]
    return min(rows, key=allocation_rank, default={})


def used_percent(provider: str) -> int | None:
    """How much of the account that leads this provider here is used, None when no figure is known."""
    row = leading_row(provider)
    return round(row['used']) if row else None


def chosen_by_balance(why: str) -> bool:
    """A launch record's provider_why that the balance decided, a pass-over included; not a role, his words or a session."""
    return why.startswith('first in the balance') or ' passed over:' in why or ' skipped: ' in why


def started_workers(log: str | None = None, by_balance: bool = False) -> dict:
    """{provider: {'3h', '24h', 'today'}}: the workers started from this machine (worker_launch.py's placement rows);
    by_balance: only those the balance decided."""
    import orchestrator_log  # noqa: PLC0415
    now = quota_resume.now()
    midnight = dt.datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    since = {'3h': now - 3 * 3600, '24h': now - 86400, 'today': midnight}
    out = {provider: dict.fromkeys(since, 0) for provider in RUNTIME}
    for row in orchestrator_log._rows(log or orchestrator_log.log_path(), kinds=('placement',)):
        if (row.get('phase') == 'started' and row.get('provider') in out
                and (not by_balance or chosen_by_balance(str(row.get('provider_why') or '')))):
            for name, start in since.items():
                out[row['provider']][name] += start <= float(row.get('epoch') or 0) <= now
    return out


def meter_read_at(sub: dict) -> float:
    """When this machine last read the sub's meter, 0 when never."""
    if sub['provider'] == 'openai':
        at = (quota_resume.read_json(quota_resume.state() / 'codex-reading.json', {}) or {}).get('read_at') or 0
        root = Path(os.environ.get('QUOTA_CODEX_SESSIONS') or Path.home() / '.codex' / 'sessions')
        logs = [p.stat().st_mtime for p in root.glob('**/*.jsonl')] if quota_resume.codex_log_windows() else []
        return max([at, *logs])
    data = quota_resume.read_json(quota_resume.reading_file(sub_folder(sub)), {}) or {}
    if not sub_address(sub):
        return data.get('read_at') or 0
    return max((v.get('read_at') or 0 for v in quota_resume.matching_rows(data, sub_key(sub))),
               default=0)


def signed_in_here(sub: dict) -> bool:
    """Whether this machine is signed in to the sub's account. Claude names the address; Codex keeps a login file."""
    if sub['provider'] == 'openai':
        return (Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'auth.json').exists()
    signed = quota_resume.login_key(sub_folder(sub))
    return bool(signed['account']) and (not sub_address(sub) or quota_resume.login_matches(signed, sub_key(sub)))


def unread_meters(older_than: float = 86400) -> list:
    """The subscriptions of the worker order this machine is signed in to and has not read for this long."""
    return ['%s %s' % (s['provider'], s.get('plan')) for s in load_subs()
            if not sub_folder(s) and signed_in_here(s) and quota_resume.now() - meter_read_at(s) > older_than]


def live_rows() -> list:
    """The rows of the default logins whose meter this machine reads, away accounts left out."""
    return [r for r in decide()['rows'] if r['source'].startswith('live') and not r['away'] and not r['own_login']]


def readable_accounts() -> list:
    """The accounts whose live meter this machine reads: two machines are compared only when these are the same."""
    return sorted('%s %s' % (r['provider'], r['plan']) for r in live_rows())


def open_providers() -> list:
    """The providers this machine could start work on: signed in, its meter read and under its stop."""
    signed = {s['provider'] for s in load_subs() if not sub_folder(s) and signed_in_here(s)}
    return sorted(signed & {r['provider'] for r in live_rows() if r['headroom'] and not r['needs']})


def first_since(provider: str) -> float:
    """Since when the provider has been first in this machine's order, 0 when no change to that is on file."""
    since = 0.0
    try:
        lines = (quota_resume.state() / 'balance-log.jsonl').read_text().splitlines()
    except OSError:
        return since
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('to', [])[:1] == [provider] and row.get('from', [])[:1] != [provider]:
            since = float(row.get('at') or 0)
    return since


def cmd_status(args) -> int:
    if args.refresh:
        quota_resume.cmd_read(argparse.Namespace())
    decision = decide()
    if args.json:
        print(json.dumps(decision, indent=1))
        return 0
    if not decision['rows']:
        print('no subscriptions recorded in %s' % subs_path())
        return 1
    for r in decision['rows']:
        print('%-9s %-5s used %s (%s), floor %d%% left, resets %s, urgency %s%s%s' % (
            r['provider'], (r['plan'] or '') + (' [' + r['organization_label'] + ']'
                if r['provider'] == 'anthropic' and quota_resume.split_login(r['account']) else ''),
            '?' if r['used'] is None else '%d%%' % round(r['used']), r['source'],
            r['floor_pct_left'], quota_resume.clock(r['resets_at']) if r['resets_at'] else '?',
            '-' if r['urgency'] is None else '%.2f%%/h' % r['urgency'],
            '; below floor: %s only' % r['reserve_role'] if r['headroom'] == 0 and r['reserve_role'] else '',
            '; reset differs from the stated one' if r['reset_drift'] else '')
            + ('; %s\'s own login, never room for others' % r['profile'] if r['own_login'] else '')
            + ('; signed in here' if r['signed_in'] else '; not signed in on this machine' if r['account'] else '')
            + ('; weak reset estimate' if r.get('reset_quality') == 'weak' else '')
            + ('; at a window floor' if r.get('blocked') else ''))
    print('worker order: %s' % (' > '.join(decision['order']) or 'unchanged (all at floor)'))
    if decision['prefer']:
        asked = decision['prefer']
        print('asked for first until %s: %s%s' % (quota_resume.clock(asked['until']), asked['provider'],
                                                  '' if asked['provider'] in decision['order'] else ' (no room left: the others work)'))
    for provider, got in sorted(started_workers().items()):
        print('workers started from this machine on %s: %d today, %d in the last 24 h' % (provider, got['today'], got['24h']))
    for ask in decision['asks']:
        print('needs Simon: ' + ask if 'soft stop' not in ask else 'note: ' + ask)
    return 0


def cmd_prefer(args) -> int:
    data = quota_resume.read_json(subs_path(), None)
    if not isinstance(data, dict) or not data.get('subscriptions'):
        print('no subscriptions recorded in %s' % subs_path(), file=sys.stderr)
        return 1
    if args.provider == 'none':
        data.pop('prefer', None)
    else:
        try:
            until = dt.datetime.fromisoformat((args.until or '').replace('Z', '+00:00'))
        except ValueError:
            until = None
        ahead = until.timestamp() - quota_resume.now() if until and until.tzinfo else 0
        if not 0 < ahead <= PREFER_AHEAD_S or not (args.words or '').strip():
            print('prefer needs --until (an ISO time with its zone, at most 14 days ahead) and --words (what he said)', file=sys.stderr)
            return 2
        data['prefer'] = {'provider': args.provider, 'until': int(until.timestamp()), 'words': args.words.strip()}
    quota_resume.atomic_file.write_text(subs_path(), json.dumps(data, indent=1, ensure_ascii=False) + '\n',
                                        mode=subs_path().stat().st_mode & 0o777)  # who may read the list stays as it is
    return cmd_apply(argparse.Namespace(dry_run=False, local=True))


def cmd_apply(args) -> int:
    decision = decide()
    order = decision['order']
    path = identity_path()
    identity = quota_resume.read_json(path, {}) or {}
    current = identity.get('workerProviderOrder') or []
    if not args.dry_run:
        record_order(bool(order) and order != current)
    if not order or order == current:
        print('worker order unchanged: %s' % (' > '.join(current) or 'chat provider'))
        return 0
    line = 'worker order %s -> %s' % (' > '.join(current) or 'chat provider', ' > '.join(order))
    if not args.dry_run:
        identity['workerProviderOrder'] = order
        quota_resume.write_json(path, identity)
        with open(quota_resume.state() / 'balance-log.jsonl', 'a') as fh:
            fh.write(json.dumps({'at': int(quota_resume.now()), 'from': current, 'to': order,
                                 'rows': decision['rows']}) + '\n')
    print(line + (' (dry run)' if args.dry_run else ''))
    if not args.dry_run and not getattr(args, 'local', False) and current[:1] != order[:1]:
        announce_switch(order[0])
    return 0


def record_order(changed: bool) -> None:
    """How often the order changed in the last day, for the real-use reader (orchestrator-log.jsonl, t=worker-order)."""
    try:
        import orchestrator_log
        since, log = quota_resume.now() - 86400, quota_resume.state() / 'balance-log.jsonl'
        told = quota_resume.state() / 'worker-order-told'  # every reading and prompt comes by here: 45,000 lines said "not changed"
        if not changed and told.exists() and 0 <= quota_resume.now() - float(told.read_text() or 0) < 3600:
            return
        told.write_text(str(quota_resume.now()))
        day = sum(json.loads(line).get('at', 0) > since for line in log.read_text().splitlines()) if log.exists() else 0
        orchestrator_log._append([{'t': 'worker-order', 'epoch': quota_resume.now(), 'changed': changed, 'changes_24h': day + changed}],
                                 os.environ.get('AGENT_ORCHESTRATOR_LOG') or str(quota_resume.state().parent / 'orchestrator-log.jsonl'))
    except (OSError, ValueError):
        pass  # side work never stops the order


def switch_orders() -> bool:
    """False while the local subscription list says `"switch_orders": "off"`: no order to move the agents is written or shown.
    The order of the workers still follows the limits; that word stops only the message and the move."""
    return (quota_resume.read_json(subs_path(), {}) or {}).get('switch_orders', 'on') != 'off'


def announce_switch(provider: str) -> None:
    """The leading provider changed: flip every machine's overlay now and hand the agent migration to the
    orchestrator as a queued switch it runs with `subscription_switch.py migrate` (state/quota/switch-pending.json,
    shown at its next prompt). The migration closes terminals, so an agent starts it, never a meter by itself."""
    if quota_resume.no_scheduler() or quota_resume.machine() != 'mac':
        return
    if switch_orders():
        quota_resume.write_json(quota_resume.state() / 'switch-pending.json',
                                {'to': provider, 'at': int(quota_resume.now())})
    script = str(Path(__file__).resolve().parent / 'subscription_switch.py')
    subprocess.run([sys.executable, script, 'overlays'], capture_output=True, timeout=600,
                   env=quota_resume.child_env())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('status')
    p.add_argument('--json', action='store_true')
    p.add_argument('--refresh', action='store_true', help='read both meters first (quota_resume.py read)')
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser('apply')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--local', action='store_true', help='this machine only: no overlay fan-out, no switch notice')
    p.set_defaults(fn=cmd_apply)
    p = sub.add_parser('prefer')
    p.add_argument('provider', choices=[*RUNTIME, 'none'])
    p.add_argument('--until', help='ISO time with its zone, at most 14 days ahead')
    p.add_argument('--words', help='what he said')
    p.set_defaults(fn=cmd_prefer)
    p = sub.add_parser('stop-pct')
    p.add_argument('provider')
    p.set_defaults(fn=lambda a: print(stop_pct(a.provider) or 'unset') or 0)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
