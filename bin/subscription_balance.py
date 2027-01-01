#!/usr/bin/env python3
"""Balance work across Simon's AI subscriptions: spend the quota that would expire unused first, and flip the worker
provider order as subs reach their stop or reset.

WHY: Simon, 2026-12-11: "add this subscription load balancing as a skill to my config so that i can just tell you
which subs i have and their reset times and you can verify online schedules and just go to the limits back off then
wait for resets and or tell me to switch to different subs that i told you i have". Skill:
/sk:meta-subscription-load-balance. Soft stop and resume per session: bin/quota_resume.py.

SUBSCRIPTIONS (local, never committed): ~/.config/agents/subscriptions.local.json (AGENT_SUBSCRIPTIONS_FILE)
  {"subscriptions": [{"provider": "anthropic"|"openai", "plan": "Max", "account": "<address>", "organization": "<id>",
                      "weekly_reset": {"weekday": "Sat", "time": "18:00", "tz": "Asia/Bangkok"} | null,
                      "resets_at": <epoch Simon stated, optional>, "stated": {"used_pct": 82, "at": <epoch>},
                      "needs": "what Simon must do to use it, e.g. a login, when it is not usable yet",
                      "services": ["what runs by itself on this plan's login, e.g. a bot in CI"]}],
   "switch_orders": "off" | absent (off: no order to move the running agents is written or shown),
   "prefer": {"provider": "openai", "until": <epoch>, "words": "what he said"} | absent}

POLICY (one decision, recomputed on every reading):
  usable headroom = quota_resume.threshold, the one stop of every plan, - weekly used% (identified week first, else an
                    explicitly stated figure)
  loss score      = usable headroom squared / hours to reset; weak dates use at most a three-day risk horizon
  worker order    = available subs with usable headroom, largest loss score first; a sub at its stop drops out of the worker order;
                    every sub at its stop -> order unchanged, soft stop and resume take over (quota_resume.py) and the
                    report names the next reset.
                    Short limits restrict admission only. Unknown weeks have no score. A near-tie hold ends after five minutes,
                    and never applies when spare quota can be used while another available plan is over 80 percent.
  preference      = the provider the owner asked to use first (`prefer`), with his words and an end: it leads the worker
                    order while it has usable headroom, and the numbers decide again at its end or at its stop. A start past
                    the end asks them itself, whatever order is still on file.
  services        = a plan that also carries a service comes last for new work: a place in the order, no lower stop. Its key lives
                    where the service runs and no machine may read it, so the list says which plan it is (`service`).
  `apply` writes the order to identity.local.json `workerProviderOrder` (agent_setup.worker_provider_order reads it)
  only when it changes, and records the switch in state/quota/balance-log.jsonl.

Commands:
  status [--json] [--refresh]  (--refresh reads both meters first)
                       every sub: used%, source of the figure, stop, reset, urgency; then the decided order
  apply [--dry-run] [--local]
                       write workerProviderOrder when the decided order differs; when the LEADING provider changes
                       on the Mac hub, flip every machine's overlay and queue the agent migration for the orchestrator
  prefer <provider> --until <ISO time with zone> --words "<his words>"   |   prefer none
                       put that provider first until then, at most 7 days ahead, on this machine; then apply --local
  service <name> <plan|none> [--dry-run]
                       say which plan a service runs on now, by its label, organization or address in the list on this machine

Standard library only; Python 3.9+. QUOTA_NOW, AGENT_HOME, AGENT_IDENTITY_FILE, AGENT_SUBSCRIPTIONS_FILE are seams.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_resume  # noqa: E402

RUNTIME = {'anthropic': 'claude', 'openai': 'codex'}
WEEKDAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']


def subs_path() -> Path:
    return Path(os.environ.get('AGENT_SUBSCRIPTIONS_FILE')
                or Path.home() / '.config' / 'agents' / 'subscriptions.local.json')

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


def stop_of(sub: dict) -> float:
    """The percent this plan takes no work from on: the one number, or what he typed for this very plan."""
    return quota_resume.threshold(RUNTIME[sub['provider']], plan=sub_key(sub) if sub['provider'] == 'anthropic' else quota_resume.login_fields(sub))


def week_end(runtime: str, plan: dict) -> float | None:
    """When the week of this plan resets, None when no reading says so."""
    subs = [s for s in load_subs() if RUNTIME[s['provider']] == runtime and (
        quota_resume.login_matches(plan, sub_key(s)) if runtime == 'claude' else quota_resume.login_fields(s) == plan)]
    return next(filter(None, (reading(s)['resets_at'] for s in subs)), None)


def login_folders() -> list:
    """The default login and each profile's own Claude folder, as this machine has them."""
    import boundaries  # noqa: PLC0415
    return ['', *(str(Path(home).expanduser()) for home in boundaries.claude_homes())]


def sides() -> dict:
    """The logins the identity overlay names per profile, {} when it is missing, half-written or names none."""
    import boundaries  # noqa: PLC0415
    lower = lambda *found: {str(e).casefold() for e in found if e}  # noqa: E731
    ident = quota_resume.read_json(identity_path(), {}) or {}
    named = {name: lower(*p['emails'], *([ident.get('workEmail'), *(ident.get('workClaudeLogins') or [])] if p['class'] == 'work'
                                         else [ident.get('personalEmail')])) for name, p in boundaries.profiles(ident).items()}
    return named if any(named.values()) else {}


def fits(key: dict, folder: str | None = None) -> bool:
    """Whether the identity overlay names this login for the work or the personal side. Asked for one folder, a profile's own takes
    only that profile's logins and the default one no login whose own folder is on this machine."""
    import boundaries  # noqa: PLC0415
    ident = quota_resume.read_json(identity_path(), {}) or {}
    own = lambda name: os.path.realpath(boundaries.login_home(name, 'claude', ident)) if boundaries.own_login_here(name, ident) else ''  # noqa: E731
    return any(key['account'] in emails and (folder is None or own(name) == (os.path.realpath(folder) if folder else ''))
               for name, emails in sides().items())


def change_list(edit) -> bool:
    """Change the private list under a lock, its rights kept. `edit` gets the data and answers whether it changed it."""
    with open(quota_resume.state() / 'subscriptions.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = quota_resume.read_json(subs_path(), None)
        if not isinstance(data, dict) or not data.get('subscriptions') or not edit(data):
            return False
        quota_resume.atomic_file.write_text(subs_path(), json.dumps(data, indent=1, ensure_ascii=False) + '\n',
                                            mode=subs_path().stat().st_mode & 0o777)
        return True


def is_id(organization: str) -> bool:
    try:
        return bool(uuid.UUID(organization))
    except ValueError:
        return False


def listed(key: dict, folder: str = '') -> bool | None:
    """Whether the list holds this very plan: its address with its organization, by id or by name. None when the list cannot say: two
    entries match, or one of this address names no organization, or a name while the login's own is unknown."""
    names = {str(key.get(k) or '').casefold() for k in ('organization', 'organization_name')} - {''}
    own = [(s, str(s.get('organization') or '').casefold()) for s in subs_of('anthropic', folder) if sub_address(s) == (key.get('account') or '').casefold()]
    sure = [s for s, org in own if org in names] or [s for s, _ in own if quota_resume.login_matches(key, sub_key(s))]
    unsure = [s for s, org in own if not org or not key.get('organization_name') and not is_id(org)]
    return None if len(sure) > 1 or unsure and not sure else bool(sure)


def left_out(key: dict, folder: str = '') -> list:
    """Why this login stays out of the balance and what ends that; [] when it is listed or joins."""
    known = listed(key, folder)
    if known is None:
        return ['%s is signed in to a plan the list does not tell apart: it did not join.' % key['account'],
                "give each entry of that address its organization's id in subscriptions.local.json, one entry per plan"]
    if known or fits(key):
        return []
    if not sides():
        return ['identity.local.json is missing, broken or names no login: no new login joins the balance.', 'restore identity.local.json']
    return ['%s is signed in and is on neither the work nor the personal list: no work starts on it.' % key['account'],
            'put its address on its side in identity.local.json, or sign out there']


def join(key: dict, folder: str = '', profile: str = '', where: str = '') -> bool:
    """Take a Claude login that fits a side and is not on the list into the balance. Its own meter brings its use and its reset.
    30 Dec 2026: a new plan stood outside until an agent wrote it down by hand, with another plan's stop."""
    if not (key.get('account') and key.get('organization')) or listed(key, folder) is not False or not fits(key, folder):
        return False

    def add(data):
        if listed(key, folder) is not False:  # another chat was first
            return False
        data['subscriptions'].append({'provider': 'anthropic', 'plan': quota_resume.login_label(key), 'account': key['account'],
                                      'organization': key['organization'], 'added': int(quota_resume.now()),
                                      'added_on': where or quota_resume.machine(), **({'profile': profile} if profile else {})})
        return True
    return change_list(add)


def join_here() -> None:
    """Every login this machine is signed in to."""
    import boundaries  # noqa: PLC0415
    owners = {boundaries.login_home(name, 'claude'): name for name in boundaries.profiles()}
    for folder in login_folders():
        join(quota_resume.login_key(folder), folder, owners.get(folder, '') if folder else '')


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


def last_read(sub: dict) -> float:
    """When a number of this plan was last read or stated, as far as this machine knows, 0 when never."""
    kept = quota_resume.read_json(quota_resume.state() / 'subscription-daily.json', {}) or {}
    return max(meter_read_at(sub), (sub.get('stated') or {}).get('at') or 0, (plan_readings().get(plan_id(sub), {}).get('reading') or {}).get('read_at') or 0,
               ((kept.get(plan_id(sub)) or {}).get('last') or {}).get('read_at') or 0)


def reading(sub: dict) -> dict:
    """used%, reset epoch and where each came from: the live reading beats Simon's stated figures."""
    saved = plan_readings().get(plan_id(sub), {}).get('reading') or {}
    aggregate = quota_resume.read_json(quota_resume.state() / 'subscription-aggregate.json', {}) or {}
    candidates = [saved, aggregate.get(plan_id(sub)) or {}, cached_reading(sub)]
    valid = [row for row in candidates if fresh_reading(row) and usable_week(sub, row)]
    if valid:
        newest = max(valid, key=lambda row: row['read_at'])
        return dict(window_reading(sub, newest['windows'], newest['source']),
                    read_at=newest['read_at'], origin=newest.get('origin') or '',
                    available_remote=bool(aggregate.get(plan_id(sub), {}).get('available')) and
                    0 <= quota_resume.now() - (aggregate.get(plan_id(sub), {}).get('available_at') or 0) <= READING_AGE_S)
    return {'used': None, 'resets_at': None, 'weekly_resets_at': None, 'reset_quality': 'unknown',
            'source': 'not known since ' + dt.datetime.fromtimestamp(last).strftime('%d %b %H:%M') if (last := last_read(sub)) else 'not known, never read here'}


def window_reading(sub: dict, windows: dict, source: str = '') -> dict:
    runtime = RUNTIME[sub['provider']]
    windows = quota_resume.counting(windows)   # a full week of one model is not a full account
    live = [w for w in windows.values() if w.get('resets_at', 0) > quota_resume.now()]
    weekly = weekly_window(sub['provider'], windows)
    held = any(w['pct'] >= stop_of(sub) for w in live)
    if weekly and (weekly.get('resets_at', 0) > quota_resume.now() or weekly.get('pct') == 0 and not weekly.get('resets_at') and source):
        # An unused period's moving now-plus-a-week date is an estimate, not an observed deadline.
        placeholder = weekly['pct'] == 0 and (not weekly.get('resets_at') or abs(weekly['resets_at'] - quota_resume.now() - 7 * 86400) <= 120)
        return {'used': weekly['pct'], 'resets_at': None if placeholder else weekly['resets_at'],
                'weekly_resets_at': None if placeholder else weekly['resets_at'], 'blocked': held,
                'reset_quality': 'weak' if sub['provider'] == 'openai' or placeholder else 'observed',
                'source': source or 'live %s reading' % runtime, 'windows': [(w['pct'], w['resets_at']) for w in live]}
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


READING_AGE_S = 75 * 60
READ_ATTEMPT_S = 3000  # the existing clock may run every 55 minutes; do not skip alternate hourly passes
NATIVE_READ_S = 40
NATIVE_PASS_S = 45


def plan_id(sub: dict) -> str:
    """Report identity is stable across moving reset estimates; authorization still uses sub_key."""
    identity = [sub['provider'], sub_address(sub), str(sub.get('organization') or '').casefold(),
                str(sub.get('plan') or '').casefold(), sub.get('profile') or '']
    if identity[1] and identity[2] and identity[2] != '?':
        identity = identity[:3]  # the subscription is address plus organization, not its editable display label
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]


def plan_readings() -> dict:
    return quota_resume.read_json(quota_resume.state() / 'subscription-readings.json', {}) or {}


def fresh_reading(row: dict, at: float | None = None) -> bool:
    at = quota_resume.now() if at is None else at
    return bool(row.get('windows')) and 0 <= at - (row.get('read_at') or 0) <= READING_AGE_S


def usable_week(sub: dict, row: dict, at: float | None = None) -> bool:
    at = quota_resume.now() if at is None else at
    week = weekly_window(sub['provider'], row.get('windows') or {})
    return bool(week) and type(week.get('pct')) in (int, float) and 0 <= week['pct'] <= 100 and (
        (week.get('resets_at') or 0) > at or week['pct'] == 0 and not week.get('resets_at'))


def cached_reading(sub: dict) -> dict:
    """Existing status-line or session-log fallback. File modification is never the meter event's time."""
    if sub['provider'] == 'openai':
        rows = [quota_resume.read_json(quota_resume.state() / 'codex-reading.json', {}) or {},
                quota_resume.codex_log_reading()]
    else:
        data = quota_resume.read_json(quota_resume.reading_file(sub_folder(sub)), {}) or {}
        rows = quota_resume.matching_rows(data, sub_key(sub))
        if not rows:
            reset = next_weekly(sub.get('weekly_reset') or {}) or sub.get('resets_at')
            windows = quota_resume.claude_account_windows(reset, folder=sub_folder(sub), address=sub_address(sub),
                                                         organization=sub_key(sub).get('organization') or '')
            rows = [r for r in (data.get('accounts') or {}).values() if windows and r.get('windows') == windows]
        if not rows and not sub_address(sub) and not sub.get('organization') and len(subs_of('anthropic', sub_folder(sub))) <= 1:
            rows = [data]
    good = [r for r in rows if fresh_reading(r) and usable_week(sub, r)]
    if good:
        row = max(good, key=lambda r: r['read_at'])
        return {'windows': row['windows'], 'read_at': row['read_at'], 'source': 'live %s reading (cached)' % RUNTIME[sub['provider']]}
    stated = sub.get('stated') or {}
    if type(stated.get('used_pct')) in (int, float) and 0 <= quota_resume.now() - (stated.get('at') or 0) <= READING_AGE_S:
        reset = sub.get('resets_at') or next_weekly(sub.get('weekly_reset') or {}, stated['at']) or 0
        if reset > quota_resume.now() or stated['used_pct'] == 0 and not reset:
            key = 'seven_day' if sub['provider'] == 'anthropic' else 'primary'
            return {'windows': {key: {'pct': stated['used_pct'], 'resets_at': reset, 'window_minutes': 10080}},
                    'read_at': stated['at'], 'source': 'stated by Simon (manual reading)'}
    return {}


def read_on_clock() -> list:
    """Existing hourly check, one bounded native read per signed-in folder, then the cached ways. A plan nobody is signed in to here
    is not tried: reading() and reading_snapshot() find what a chat still says of it."""
    import concurrent.futures
    import time
    join_here()
    saved, reads, at = plan_readings(), {}, quota_resume.now()
    deadline = time.monotonic() + NATIVE_PASS_S
    due, groups = [], {}
    for sub in load_subs():
        ident, folder = plan_id(sub), sub_folder(sub)
        identified = sub['provider'] != 'anthropic' or bool(sub_address(sub)) or (
            not sub.get('organization') and len(subs_of('anthropic', folder)) == 1)
        old = saved.get(ident) or {}
        if not identified or not signed_in_here(sub) or 0 <= at - (old.get('attempted_at') or 0) < READ_ATTEMPT_S:
            continue
        group = (sub['provider'], folder)
        due.append((sub, group))
        groups.setdefault(group, sub)

    def native(group):
        provider, folder = group
        started = time.monotonic()
        try:
            budget = min(NATIVE_READ_S, deadline - started - 2)  # leave time for the owned child to terminate and reap
            if budget <= 0:
                raise TimeoutError('hourly read budget ended')
            before = quota_resume.login_key(folder) if provider == 'anthropic' else None
            windows = (quota_resume.read_claude_meter(folder, unused=True, timeout=budget) if provider == 'anthropic'
                       else quota_resume.read_codex_meter(timeout=budget))
            ended = quota_resume.now()
            if time.monotonic() - started > budget or time.monotonic() > deadline:
                raise TimeoutError('native reading ended late')
            after = quota_resume.login_key(folder) if before else None
            if before != after:
                raise ValueError('native login changed while reading')
            return {'windows': windows, 'read_at': ended, 'source': 'live native %s reading' % RUNTIME[provider]}, before, ''
        except Exception as exc:
            return {}, None, 'native: ' + type(exc).__name__

    # A native reader saves its own cache before returning. Freeze fallbacks first so a rejected late result
    # cannot re-enter this pass through that cache; their original event time is checked again at completion.
    fallbacks = {plan_id(sub): cached_reading(sub) for sub, _ in due}
    if groups:
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(groups))
        jobs = {pool.submit(native, group): group for group in groups}
        done, late = concurrent.futures.wait(jobs, timeout=max(0, deadline-time.monotonic()))
        for job, group in jobs.items():
            reads[group] = job.result() if job in done else ({}, None, 'native: pass timeout')
            if job in late:
                job.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
    for sub, group in due:
        ident = plan_id(sub)
        reading, key, error = reads[group]
        if sub['provider'] == 'anthropic' and (sub_address(sub) or sub.get('organization')) and not quota_resume.login_matches(key or {}, sub_key(sub)):
            reading = {}
        if reading and not usable_week(sub, reading):
            reading = {}
        attempts = [error] if error else []
        if not fresh_reading(reading):
            attempts.append('existing status line/session log/manual reading')
            candidate = fallbacks.get(ident) or {}
            reading = candidate if fresh_reading(candidate) and usable_week(sub, candidate) else {}
        saved[ident] = {'attempted_at': quota_resume.now(), 'reading': reading or {'read_at': 0, 'windows': {}, 'source': 'unknown'},
                        'attempts': attempts}
    quota_resume.write_json(quota_resume.state() / 'subscription-readings.json', saved)
    return []  # an unread plan is shown as not known, never a repair job on every machine


def reading_snapshot() -> dict:
    out = {}
    for sub in load_subs():
        saved = plan_readings().get(plan_id(sub)) or {}
        candidates = [saved.get('reading') or {}, cached_reading(sub)]
        row = max((r for r in candidates if fresh_reading(r) and usable_week(sub, r)), key=lambda r:r['read_at'], default={})
        current = quota_resume.login_key(sub_folder(sub)) if sub['provider'] == 'anthropic' else {}
        out[plan_id(sub)] = dict(row, plan=sub.get('plan'), profile=sub.get('profile') or '', current_login={k: current.get(k) or '' for k in ('account','organization','organization_name')},
                                access_at=quota_resume.now(), signed_in=signed_in_here(sub))
    for folder in login_folders():
        key = quota_resume.login_key(folder)
        said = left_out(key, folder) if key['account'] else []
        if said:
            out['no side ' + (plan_id(dict(key, provider='anthropic')) if sides() else 'overlay')] = {'said': said}
    return out


def placement_snapshot(identity: dict | None = None) -> dict:
    """Fresh default-login readings with the actual signed-in key, for the existing machine-load probe."""
    out = {}
    subs = load_subs()
    identity = quota_resume.login_key('') if identity is None else identity
    for sub in subs:
        if sub_folder(sub) or (not quota_resume.login_matches(identity, sub_key(sub)) if sub['provider'] == 'anthropic' else not signed_in_here(sub)):
            continue
        row = cached_reading(sub)
        saved = (plan_readings().get(plan_id(sub)) or {}).get('reading') or {}
        aggregate = quota_resume.read_json(quota_resume.state() / 'subscription-aggregate.json', {}) or {}
        for candidate in (saved, aggregate.get(plan_id(sub)) or {}):
            if fresh_reading(candidate) and usable_week(sub, candidate) and candidate.get('read_at', 0) > row.get('read_at', 0):
                row = candidate
        if not fresh_reading(row) or not usable_week(sub, row):
            continue
        if sub['provider'] == 'anthropic':
            if not quota_resume.login_matches(identity, sub_key(sub)):
                continue
            key = identity
        else:
            # Codex's current meter protocol here does not name an account; several Codex plans cannot be inferred.
            if sum(s['provider'] == 'openai' and not sub_folder(s) for s in subs) != 1:
                continue
            key = dict(account=sub_address(sub), organization=sub.get('organization') or '')
        out[plan_id(sub)] = dict(row, provider=sub['provider'], **{k: key.get(k) or '' for k in ('account', 'organization')})
    return out


def placement_plan(provider: str, offers: list) -> dict:
    """Choose among the plans on machines with room, without the caller's local/away preference."""
    rows = []
    for sub in load_subs():
        if sub['provider'] != provider or sub_folder(sub) or sub.get('needs'):
            continue
        candidates = [offer[plan_id(sub)] for offer in offers if plan_id(sub) in offer]
        candidates = [r for r in candidates if r.get('provider') == provider and fresh_reading(r) and usable_week(sub, r)
                      and (provider != 'anthropic' or quota_resume.login_matches(r, sub_key(sub)))]
        if not candidates:
            continue
        sample = max(candidates, key=lambda r: r['read_at'])
        value = window_reading(sub, sample['windows'], sample.get('source') or 'live placement reading')
        used = value['used']
        rows.append(dict(value, provider=provider, plan=sub.get('plan'), plan_id=plan_id(sub),
                         account=sample.get('account') or '', organization=sample.get('organization') or '',
                         stop=stop_of(sub), headroom=None if used is None else max(0, stop_of(sub) - used),
                         services=services_of(sub), away=False, own_login=False, assumed=False, needs=None))
    order_rows(rows)
    return min(eligible_rows(rows), key=allocation_rank, default={})


def order_offers(order: list, plans: dict) -> list:
    """`order`, judged by the plan each provider would start on now (`plans`: provider -> its placement_plan). The plan that puts a provider
    first may be signed in only where there is no room: on 31 Dec 2026 Claude led by a plan on a full machine, so the start went to one
    whose own Claude plan was close to its stop, while Codex had more left. A word of his for a provider stays first, and a near tie changes nothing."""
    if preferred() or not plans.get(order[0]):
        return order
    judged = order_rows([dict(plans[p]) for p in order if plans.get(p)], order[0], quota_resume.now())
    return judged + [p for p in order if p not in judged]


def placement_matches(selected: dict, offer: dict) -> bool:
    row = offer.get(selected.get('plan_id')) or {}
    if not row or row.get('provider') != selected.get('provider') or not fresh_reading(row) or not usable_week(selected, row):
        return False
    if selected['provider'] == 'anthropic' and not quota_resume.login_matches(row, selected):
        return False
    live = [w for w in quota_resume.counting(row.get('windows') or {}).values() if w.get('resets_at', 0) > quota_resume.now()]
    return not any(w['pct'] >= selected['stop'] for w in live)


def collect_readings(snapshots: list, at: float | None = None) -> dict:
    at = quota_resume.now() if at is None else at
    out = {}
    for sub in load_subs():
        ident = plan_id(sub)
        candidates = [snapshot.get(ident) or {} for snapshot in snapshots]
        good = [r for r in candidates if fresh_reading(r, at) and usable_week(sub, r, at)]
        best = max(good, key=lambda r: r['read_at'], default={})
        proof = [r.get('access_at') or 0 for r in candidates if sub['provider'] == 'anthropic'
                 and 0 <= at - (r.get('access_at') or 0) <= READING_AGE_S
                 and quota_resume.login_matches(r.get('current_login') or {}, sub_key(sub))]
        out[ident] = dict(best, available=bool(proof), available_at=max(proof,default=0)) if best else {}
    return out


def in_use(sub: dict, snapshots: list) -> bool:
    """Whether a machine that answered is signed in to this plan."""
    rows = [snapshot.get(plan_id(sub)) or {} for snapshot in snapshots]
    return any(r.get('signed_in', quota_resume.login_matches(r.get('current_login') or {}, sub_key(sub))) for r in rows)


def record_daily(readings: dict, at: float) -> list:
    """Keep each actual reading and reset transition. Unknown intervals never become a passing loss measurement."""
    path = quota_resume.state() / 'subscription-daily.json'
    history = quota_resume.read_json(path, {}) or {}
    day = dt.datetime.fromtimestamp(at).strftime('%Y-%m-%d')
    report_day = (dt.datetime.fromtimestamp(at).date() - dt.timedelta(days=1)).isoformat()
    lines, subs = [], load_subs()
    used = {plan_id(s): (weekly_window(s['provider'], (readings.get(plan_id(s)) or {}).get('windows') or {}) or {}).get('pct') for s in subs}
    for sub in subs:
        ident, row = plan_id(sub), readings.get(plan_id(sub)) or {}
        prior = history.get(ident) or {}
        old = prior.get('last') or {}
        current = weekly_window(sub['provider'], row.get('windows') or {})
        prior['resets'] = [r for r in prior.get('resets', []) if r['at'] >= at - 8 * 86400]
        if current and row.get('read_at', 0) > old.get('read_at', 0):
            reset_changed = old.get('reset') and current.get('resets_at') != old['reset']
            dropped = old.get('used') is not None and current['pct'] < old['used']
            elapsed = old.get('reset') and old['read_at'] < old['reset'] <= row['read_at']
            if old and (dropped or elapsed or reset_changed):
                # A date moving alone is not proof of a reset. The last unused share is an estimate, not exact loss.
                other_full = bool(old.get('other_over_80'))
                prior['resets'].append({'at': row['read_at'], 'old_reset': old.get('reset'),
                    'new_reset': current.get('resets_at'), 'unused_last_seen': 100 - old['used'],
                    'gap_s': row['read_at'] - old['read_at'], 'other_over_80': other_full,
                    'kind': 'reset observed' if dropped else 'date moved or interval unobserved',
                    'coverage_unknown': row['read_at'] - old['read_at'] > 6 * 3600,
                    'verdict': 'pass (unused upper bound <=20%)' if dropped and old['used'] >= 80 and row['read_at'] - old['read_at'] <= 6 * 3600 else 'unknown',
                    'estimated_miss': bool(dropped and 100 - old['used'] > 20 and other_full and row['read_at'] - old['read_at'] <= 6 * 3600)})
                if row['read_at'] - old['read_at'] > 6 * 3600:
                    prior.setdefault('gaps', []).append({'from': old['read_at'], 'to': row['read_at'],
                        'coverage': 'unknown: more than 6 hours between readings can hide additional resets'})
            prior['last'] = {'read_at': row['read_at'], 'used': current['pct'], 'reset': current.get('resets_at'),
                             'other_over_80': any(v is not None and v > 80 for k, v in used.items() if k != ident)}
        prior.setdefault('days', {})[day] = {'used': current.get('pct'), 'source': row.get('source'), 'read_at': row.get('read_at')}
        prior['days'] = {k: v for k, v in prior['days'].items() if k >= (dt.datetime.fromtimestamp(at).date() - dt.timedelta(days=8)).isoformat()}
        end = prior['days'].get(report_day) or {}
        gaps = [g for g in prior.get('gaps', []) if dt.datetime.fromtimestamp(g['from']).date().isoformat() <= report_day <= dt.datetime.fromtimestamp(g['to']).date().isoformat()]
        events = [r for r in prior['resets'] if dt.datetime.fromtimestamp(r['at']).strftime('%Y-%m-%d') == report_day]
        loss = '; '.join('%s: last unused %.0f%%, gap %.0f min, loss unknown%s' % (
            r['kind'], r['unused_last_seen'], r['gap_s'] / 60, ', estimated miss (another >80%)' if r['estimated_miss'] else '') for r in events)
        label = '%s %s [%s]' % (sub['provider'], sub.get('plan') or '', sub.get('organization') or 'organization unstated')
        verdict = 'pass (each observed reset unused upper bound <=20%)' if not gaps and events and all(r['verdict'].startswith('pass') for r in events) else 'unknown'
        if gaps:
            loss += '; unobserved interval over 6 hours, intervening periods unknown'
        lines.append((ident, '%s, %s: used %s; %s; reset-loss SLI %s' % (report_day, label,
            'unknown' if end.get('used') is None else '%.0f%% (%s)' % (end['used'], end.get('source') or 'reading'),
            loss or 'no reset observed; lost unknown', verdict)))
        history[ident] = prior
    quota_resume.write_json(path, history)
    return lines


def report_logins(snapshots: list, root: Path, at: float) -> None:
    """One line to the leads per login that joined the balance, and per login that is left out, wherever it is signed in. A plan
    another machine took in is taken in here too: this machine places the work."""
    import obligations
    said = {}
    for snapshot in snapshots:
        for ident, row in snapshot.items():
            key, where = row.get('current_login') or {}, row.get('origin') or quota_resume.machine()
            out = row.get('said') or []
            if key.get('organization') and plan_id(dict(key, provider='anthropic')) == ident:
                folder = sub_folder({'provider': 'anthropic', 'profile': row.get('profile')})
                join(dict(key, seat_tier=row.get('plan')), folder, row.get('profile') or '', where)
                out, ident = left_out(key, folder), 'no side ' + (ident if sides() else 'overlay')
            if out:
                said['subscription-' + ident.replace(' ', '-') + '-' + where] = ('On %s: %s' % (where, out[0]), out[1])
    for sub in load_subs():
        if at - (sub.get('added') or 0) < 86400:
            said['subscription-joined-' + plan_id(sub)] = (
                'New plan in the balance: %s, %s, first seen on %s. Work starts and stops at %d%%, like on every plan.' % (
                    sub.get('plan'), sub_address(sub), sub.get('added_on'), stop_of(sub)), 'know it; the line ends by itself after a day')
    items = obligations.store_state(root)[0]
    for ident, (item, then) in said.items():
        if (items.get(ident) or {}).get('state') not in ('open', 'blocked'):
            obligations.store_add(root, {'t': 'open', 'id': ident, 'source': 'subscription-login', 'owner': 'orchestrator', 'item': item, 'next': then},
                                  blocking=False)
    for ident, old in items.items():
        if old.get('source') == 'subscription-login' and old.get('state') in ('open', 'blocked') and ident not in said:
            obligations.store_add(root, {'t': 'close', 'id': ident, 'evidence': 'no longer so at the hourly check'}, blocking=False)


def services_of(sub: dict) -> str:
    """The services that run on this plan's login, '' for none."""
    return ', '.join(sub.get('services') or [])


def report_services(readings: dict, root: Path, at: float) -> None:
    """One line to the leads per plan with a service and window, once until that window resets, while there is time to move the login."""
    import obligations
    items, open_now = obligations.store_state(root)[0], set()
    for sub in filter(services_of, load_subs()):
        ident, windows = plan_id(sub), quota_resume.counting((readings.get(plan_id(sub)) or {}).get('windows') or {})
        open_now.add(ident)
        for name, w in windows.items():
            if w['pct'] < quota_resume.STOP_PCT - quota_resume.WARN_BEFORE or (w.get('resets_at') or 0) <= at:
                continue
            said = [old for old in items.values() if (old.get('source'), old.get('plan_id'), old.get('window')) == ('subscription-service', ident, name)
                    and abs(old['resets_at'] - w['resets_at']) < 3600]   # a meter words the same reset some seconds apart
            if said:
                continue
            others = [r for r in eligible_rows(decide()['rows']) if r['provider'] == sub['provider'] and not r['services']]
            best = min(others, key=allocation_rank, default=None)
            obligations.store_add(root, {
                't': 'open', 'id': 'subscription-service-%s-%s-%d' % (ident, name, w['resets_at']), 'source': 'subscription-service', 'owner': 'orchestrator',
                'scope': 'project',   # to the one who talks to him, as the daily report
                'plan_id': ident, 'window': name, 'resets_at': w['resets_at'],
                'item': '%s runs on %s, %s: %d%% of its %s is used, it resets %s. Nothing stops for this line; %s.' % (
                    services_of(sub), sub.get('plan'), sub_address(sub) or 'address unstated', round(w['pct']), quota_resume.window_label(name),
                    quota_resume.clock(w['resets_at']), 'room is on %s, %s (%d%% used)' % (best['plan'], best['account'] or 'address unstated', round(best['used']))
                    if best else 'no other plan of this provider is known to have room'),
                'next': 'tell him in one line that he can move its login to another plan; once moved: python3 ~/.agents/bin/subscription_balance.py '
                        'service "<name>" "<plan>"'}, blocking=False)
    for ident, old in items.items():
        if old.get('source') == 'subscription-service' and old.get('state') in ('open', 'blocked') and (old['resets_at'] <= at or old['plan_id'] not in open_now):
            obligations.store_add(root, {'t': 'close', 'id': ident, 'evidence': 'that window has reset, or the service runs on another plan'}, blocking=False)


NO_QUESTION = ('nobody is asked for a usage number: a plan without a reading shows "not known" in subscription_balance.py status, '
               'and the daily numbers stand in subscription-daily.json')


def report_readings(snapshots: list, root: Path, at: float) -> dict:
    """Bring the machines' readings together and keep the daily numbers, on the home machine only. An unread plan asks nobody: until
    30 Dec 2026 it told him to type its use by hand, also for a login no machine was signed in to any more."""
    import obligations
    report_logins(snapshots, root, at)
    readings = collect_readings(snapshots, at)
    quota_resume.write_json(quota_resume.state() / 'subscription-aggregate.json', readings)
    report_services(readings, root, at)
    for ident, old in obligations.store_state(root)[0].items():   # the rows of that time
        if old.get('source') in ('subscription-reading', 'subscription-daily') and old.get('state') in ('open', 'blocked'):
            obligations.store_add(root, {'t': 'close', 'id': ident, 'evidence': NO_QUESTION}, blocking=False)
    lines = record_daily(readings, at)
    return {'readings': readings, 'daily': [line for _, line in lines],
            'unknown': sum(not readings[plan_id(sub)] and in_use(sub, snapshots) for sub in load_subs())}


def eligible_rows(rows: list) -> list:
    return [r for r in rows if r.get('headroom') and r.get('loss_score') is not None
            and not r.get('needs') and not r.get('own_login') and not r.get('blocked')]


def access_rank(row: dict) -> tuple:
    """What comes before any number: a plan signed in here, then one without a service on it, then one whose use was read."""
    return bool(row.get('away')), bool(row.get('services')), bool(row.get('assumed'))


def allocation_rank(row: dict) -> tuple:
    return (*access_rank(row), not row.get('loss_before_full'), -row['loss_score'],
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
        same_access = access_rank(first) == access_rank(current)
        sure_before_weak = first.get('reset_quality') != 'weak' and current.get('reset_quality') == 'weak'
        if same_access and not first['loss_before_full'] and not sure_before_weak and first['loss_score'] <= current['loss_score'] * 1.02:
            order.remove(lead)
            order.insert(0, lead)
    return order


def profile_stop(profile: str) -> str | None:
    """Judge only the existing reading of the plan signed in to this profile's own folder."""
    import boundaries
    folder = boundaries.login_home(profile, 'claude')
    if not folder or not boundaries.own_login_here(profile):
        return None
    key = quota_resume.login_key(folder)
    for sub in subs_of('anthropic', folder):
        if not quota_resume.login_matches(key, sub_key(sub)):
            continue
        saved = (plan_readings().get(plan_id(sub)) or {}).get('reading') or {}
        aggregate = quota_resume.read_json(quota_resume.state() / 'subscription-aggregate.json', {}) or {}
        native = quota_resume.read_json(quota_resume.reading_file(folder), {}) or {}
        candidates = [cached_reading(sub), saved, aggregate.get(plan_id(sub)) or {},
                      *quota_resume.matching_rows(native, key)]
        windows = {}
        # A short-only event must not erase a still-valid weekly limit. Each window
        # keeps its newest existing event, all from this very plan and folder.
        for row in sorted((r for r in candidates if fresh_reading(r)), key=lambda r: r['read_at']):
            windows.update(row['windows'])
        if window_reading(sub, windows).get('blocked'):
            return 'claude profile %s is at its stop of %d%%' % (profile, stop_of(sub))
    return None


def machine_stop(provider: str, windows: dict, identity: dict | None = None) -> str | None:
    """Why the account a machine is signed in to takes no more agents, or None. `windows` is that machine's own live reading,
    `identity` its login. The worker order is one answer for the whole fleet, so it cannot say this. No reading answers None."""
    if provider == 'anthropic' and (identity or {}).get('account') and not listed(identity) and not fits(identity):
        return 'the claude login here is on neither the work nor the personal list'
    used = max((w['pct'] for w in quota_resume.counting(windows or {}).values() if isinstance(w, dict) and isinstance(w.get('pct'), (int, float))
                and (w.get('resets_at') or 0) > quota_resume.now()), default=None)
    runtime = RUNTIME[provider]
    stop = quota_resume.threshold(runtime, plan=identity or quota_resume.plan_key('codex') if provider == 'openai' else identity or {})
    return None if used is None or used < stop else '%s account here is %d%% used, work stops at %d%%' % (runtime, round(used), stop)


def preferred() -> dict:
    """The provider the owner asked to use first, {} when none is asked for or its time is over. 29 Dec 2026: he was low on
    Claude and asked for Codex first; a second Claude account with a fresh week led the order, and every start went against his word."""
    asked = (quota_resume.read_json(subs_path(), {}) or {}).get('prefer')
    if (not isinstance(asked, dict) or not isinstance(asked.get('provider'), str) or asked['provider'] not in RUNTIME
            or not str(asked.get('words') or '').strip()):
        return {}
    until = asked.get('until')
    return asked if type(until) in (int, float) and 0 < until - quota_resume.now() <= quota_resume.OCCASION_S else {}


def preference_over() -> bool:
    """Whether the list still holds a word of his that no longer counts: the order on file may still follow it."""
    return bool((quota_resume.read_json(subs_path(), {}) or {}).get('prefer')) and not preferred()


def decide() -> dict:
    rows = []
    for sub in load_subs():
        r = reading(sub)
        stop = stop_of(sub)
        headroom = None if r['used'] is None else max(0.0, stop - r['used'])
        drift = (abs(r['weekly_resets_at'] - sub['resets_at']) > 3600 if r.get('weekly_resets_at') and sub.get('resets_at')
                 else False)
        # Claude names the address a login folder is signed in to. No address on file, or none it names, counts as before.
        signed = quota_resume.login_address(sub_folder(sub)) if sub_address(sub) else ''
        here = signed_in_here(sub) if signed else False
        rows.append({'provider': sub['provider'], 'plan': sub.get('plan'), 'used': r['used'], 'source': r['source'],
                     'stop': stop, 'resets_at': r['resets_at'], 'headroom': headroom,
                     'reset_quality': r.get('reset_quality'), 'blocked': r.get('blocked', False),
                     'needs': sub.get('needs'), 'services': services_of(sub), 'reset_drift': drift,
                     'own_login': bool(sub_folder(sub)), 'profile': sub.get('profile') or '', 'account': sub_address(sub),
                     'organization': sub_key(sub).get('organization') if sub['provider'] == 'anthropic' else '',
                     'organization_label': quota_resume.login_label(sub_key(sub)) if sub['provider'] == 'anthropic' else '',
                     'signed_in': here,
                     'away': sub['provider'] == 'anthropic' and bool(signed) and not here and not r.get('available_remote'),
                     'assumed': r['source'] == ASSUMED})
    # The worker order is the fleet's, on default logins: a profile's own login is shown and never decides it.
    # An account this machine is not signed in to never leads its order, though it stays in it, so nothing is held for that
    # reason; and a use only assumed never beats one that was read (29 Dec 2026: a second account nobody had signed in to on
    # the servers read 0% there and put Claude first).
    lead = ((quota_resume.read_json(identity_path(), {}) or {}).get('workerProviderOrder') or [''])[0]
    order = order_rows(rows, lead, first_since(lead) if lead else 0)
    asked = preferred()
    if asked.get('provider') in order:  # one at its stop is not in the order
        order.sort(key=lambda provider: provider != asked['provider'])
    asks = ['%s: %s' % (r['provider'], r['needs']) for r in rows if r['needs'] and r['headroom']]
    if not order and rows and all(r['used'] is not None for r in rows):
        soonest = min((r['resets_at'] for r in rows if r['resets_at']), default=None)
        asks.append('every sub is at its stop; soft stop until %s' % (quota_resume.clock(soonest) if soonest else '?'))
    elif not order and rows:
        asks.append('no plan has a known week; the last order stays in place')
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
        return max(at, quota_resume.codex_log_reading().get('read_at') or 0)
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


def unread_meters(older_than: float = READING_AGE_S) -> list:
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
        print('%-9s %-5s used %s (%s), stops at %d%%, resets %s, urgency %s%s' % (
            r['provider'], (r['plan'] or '') + (' [' + r['organization_label'] + ']'
                if r['provider'] == 'anthropic' and quota_resume.split_login(r['account']) else ''),
            '?' if r['used'] is None else '%d%%' % round(r['used']), r['source'],
            r['stop'], quota_resume.clock(r['resets_at']) if r['resets_at'] else '?',
            '-' if r['urgency'] is None else '%.2f%%/h' % r['urgency'],
            '; reset differs from the stated one' if r['reset_drift'] else '')
            + ('; %s\'s own login, never room for others' % r['profile'] if r['own_login'] else '')
            + ('; signed in here' if r['signed_in'] else '; not signed in on this machine' if r['account'] else '')
            + ('; weak reset estimate' if r.get('reset_quality') == 'weak' else '')
            + ('; at its stop' if r.get('blocked') else '')
            + ('; carries %s, last for new work' % r['services'] if r['services'] else ''))
    print('worker order: %s' % (' > '.join(decision['order']) or 'unchanged (all at their stop)'))
    if decision['prefer']:
        asked = decision['prefer']
        print('asked for first until %s: %s%s' % (quota_resume.clock(asked['until']), asked['provider'],
                                                  '' if asked['provider'] in decision['order'] else ' (no room left: the others work)'))
    for provider, got in sorted(started_workers().items()):
        print('workers started from this machine on %s: %d today, %d in the last 24 h' % (provider, got['today'], got['24h']))
    for ask in decision['asks']:
        print('note: ' + ask if 'soft stop' in ask or 'last order stays' in ask else 'needs Simon: ' + ask)
    return 0


def cmd_prefer(args) -> int:
    asked = None
    if args.provider != 'none':
        try:
            until = dt.datetime.fromisoformat((args.until or '').replace('Z', '+00:00'))
        except ValueError:
            until = None
        ahead = until.timestamp() - quota_resume.now() if until and until.tzinfo else 0
        if not 0 < ahead <= quota_resume.OCCASION_S or not (args.words or '').strip():
            print('prefer needs --until (an ISO time with its zone, at most 7 days ahead) and --words (what he said)', file=sys.stderr)
            return 2
        asked = {'provider': args.provider, 'until': int(until.timestamp()), 'words': args.words.strip()}

    def write(data):
        data.pop('prefer', None)
        return data.update({'prefer': asked} if asked else {}) or True
    if not change_list(write):
        print('no subscriptions recorded in %s' % subs_path(), file=sys.stderr)
        return 1
    return cmd_apply(argparse.Namespace(dry_run=False, local=True))


def cmd_service(args) -> int:
    """A move is one command: the name leaves the plan it was on."""
    same = lambda text: str(text or '').casefold() == args.plan.strip().casefold()  # noqa: E731
    found = [s for s in load_subs() if any(map(same, (s.get('plan'), s.get('organization'), sub_address(s))))]
    if args.plan != 'none' and len(found) != 1:
        print('%r names %d plans of the list; use one label or organization of: %s' % (
            args.plan, len(found), '; '.join('%s [%s]' % (s.get('plan'), s.get('organization') or '?') for s in load_subs())), file=sys.stderr)
        return 2
    target = '' if args.plan == 'none' else plan_id(found[0])

    def write(data):
        for sub in data['subscriptions']:
            kept = [n for n in sub.pop('services', []) if n.casefold() != args.name.casefold()] + [args.name] * (
                sub.get('provider') in RUNTIME and plan_id(sub) == target)
            sub.update({'services': kept} if kept else {})
        return True
    print('%s%s runs on: %s' % ('dry run, nothing written: ' if args.dry_run else '', args.name, found[0].get('plan') if target else 'no plan of the list'))
    if args.dry_run:
        return 0
    if not change_list(write):
        print('no subscriptions recorded in %s' % subs_path(), file=sys.stderr)
        return 1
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
    p.add_argument('--until', help='ISO time with its zone, at most 7 days ahead')
    p.add_argument('--words', help='what he said')
    p.set_defaults(fn=cmd_prefer)
    p = sub.add_parser('service')
    p.add_argument('name', help='what runs by itself, in a word or two')
    p.add_argument('plan', help='label, organization or address of the plan in the list, or none')
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(fn=cmd_service)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
