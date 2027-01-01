#!/usr/bin/env python3
"""Soft stop before the plan usage limit, checkpoint, and resume every session once after the reset.

WHY: Simon, 2026-12-11: "ensure that the config is setup to recover gracefully from claude quota ends and all
of its workers too so that i can leave it over the weekend to deliberatly use up all quota till the reset but
then be able to pick up gracefully after the reset, so maybe it monitors and stops before it ends". The hourly
watchdog that resumed stopped sessions was removed on 2026-11-24 (8c90e814) because it was an always-on job
polling every hour; this replaces it with an event-driven soft stop and ONE one-shot timer per reset.

SIGNALS (no polling, zero model calls):
  - Claude Code hands every status-line command `rate_limits.five_hour|seven_day.used_percentage|resets_at`
    (code.claude.com/docs/en/statusline § rate-limit usage). `statusline` stores the newest reading per machine.
  - Codex writes `rate_limits.primary|secondary.used_percent|resets_at` into its session JSONL; read on demand.
  - Claude Code's StopFailure hook fires with error=rate_limit when a turn dies on the limit anyway
    (code.claude.com/docs/en/hooks § StopFailure); `hook` checkpoints that session too.

SOFT STOP at STOP_PCT, one number for every plan on every machine, of either window, until its reset:
  PostToolUse        schedules a notice for the next tool result or prompt: finish the step, commit, run `checkpoint`,
                     end the turn.
  PreToolUse         denies new heavy work: Agent/Task launches and worker, `claude -p`, `codex exec|review|resume`, `hc run`
                     and leased-build commands. An unread Codex meter starts nothing on Codex, here and in its launcher.
  UserPromptSubmit   one line naming the stop, so a prompt from Simon still runs knowingly.
  A running Codex chat   from CREDIT_GUARD on, every tool call, prompt, compaction and continued turn is refused (`credit_answer`,
                     called by bin/agent_runtime.py): past its limit Codex draws paid credits by itself.

RESUME (one-shot, self-removing, survives reboot):
  macOS   a LaunchAgent (LABEL) with one StartCalendarInterval at the reset plus RunAtLoad; launchd runs a calendar
          job missed during sleep at wake and RunAtLoad covers a powered-off reset. `resume` removes the plist
          and unloads it after the last pending checkpoint. With --fanout it also runs `resume` on every
          connected Herdr machine (`hc exec --on`), so the Mac is a second waker for the Linux boxes.
  Linux   a systemd user timer in a file, so it is there again after a reboot, and Persistent=true runs a reset missed
          while the box was off. Removed with the last pending checkpoint; user linger keeps it running logged out.
  Each due checkpoint resumes exactly once (fcntl lock + status): skipped when its transcript moved after the
  reset (Claude Code's own in-session auto-continue already took it), `hc send --if idle` to a live idle Herdr
  terminal, else a new Herdr terminal running the launcher with --resume <session> and the resume prompt.
  Child environments drop API-key variables, so a resume never falls back to API billing.

Commands:
  statusline                       status-line command: store the reading, print "5h 23% · 7d 41%"
  hook                             PreToolUse | PostToolUse | UserPromptSubmit | StopFailure | SessionStart
  checkpoint [--next TEXT] [--session ID] [--runtime claude|codex] [--resets-at EPOCH] [--cwd DIR]
                                   record the return point and arm the timer (refuses a dirty tracked tree)
  save-leads                       at this login's stop: a restart for every live lead that has none (starts by itself)
  arm | disarm                     (re)write or remove this machine's one-shot timer
  resume [--dry-run] [--fanout] [--timer]   (AGENT_QUOTA_DRY_RUN=1 in the arming env makes the timer a rehearsal)
  status | report                  readings, checkpoints, timer; one line per machine from the last resume
  read                             read both meters now with zero model calls: `claude -p /usage` (local command)
                                   and Codex app-server `account/rateLimits/read`; never a reset credit or a purchase

Standard library only; Python 3.9+. AGENT_HOME, QUOTA_NOW (epoch), QUOTA_CODEX_SESSIONS, QUOTA_CLAUDE_PROJECTS
and AGENT_QUOTA_NO_SCHEDULER=1 (record the timer, touch no scheduler and run no hc) are test seams.
Fails open: any error in `hook` or `statusline` prints nothing and exits 0.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import glob
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
import atomic_file  # noqa: E402
LABEL = 'com.agents.quota-resume'
UNIT = 'agents-quota-resume'
GRACE = 120                     # seconds after a stated reset before resuming
RETRY = 300                     # seconds until a prompt nobody received is tried again
THROTTLE_RETRY = 15 * 60        # a rate_limit stop with no known reset (server throttle) retries once after 15 min
DIRTY_OK = ('.context/',)       # workspace state, never committed
PAID_ENV = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'OPENAI_API_KEY', 'CODEX_API_KEY', 'CLAUDE_CODE_USE_BEDROCK',
            'CLAUDE_CODE_USE_VERTEX')
METER_READ = re.compile(r"""\bclaude\s+(?:-p|--print)\s+(?:'/usage'|"/usage"|/usage)(?=\s*(?:$|[;&|)]|2?>|--output-format\b))""")   # a local command, no model turn; the whole prompt, nothing after it
HEAVY = re.compile(r'(worker_launch\.py|superspeed-dispatch|local-capacity\.py\s+run|\bclaude(-launch\.py)?\s+(.*\s)?'
                   r'(-p|--print)\b|\bcodex(-launch\.py)?\s+exec\b|\bhc\s+run\b)')
CODEX_RUN = re.compile(r'\bcodex(-launch\.py)?\s+(exec|resume|review)\b|codex_print\.py|codex-launch\.py\s+-p\b')
WINDOW_NAMES = {'five_hour': '5h', 'seven_day': '7d', 'primary': 'codex', 'secondary': 'codex-2'}
SHARED = ('five_hour', 'seven_day', 'primary', 'secondary')   # the limits all work on a login draws from


# ------------------------------------------------------------------ every limit an account has

def window_label(key: str) -> str:
    """'7d Fable' for the week of one model, 'spend limit' for a limit this file has no short name for."""
    return WINDOW_NAMES.get(key) or ('7d ' + key[5:] if key.startswith('week:') else key.replace('_', ' '))


def limit_model(key: str) -> str:
    """What a named limit is for ('fable' for 'week:Fable'), '' for one that all work on the login draws from. No list of models: a
    new one matches by its name, and a name no model carries (another product's limit) stops nothing here."""
    words = re.findall(r'[a-z0-9][a-z0-9.-]*', key.split(':', 1)[1].lower()) if ':' in key else []
    return next((w for w in words if w not in ('claude', 'only')), '')


def counting(windows: dict, model: str = '') -> dict:
    """The limits that hold for work on `model`: every shared one, and its own. '' leaves the one-model limits out: a full week of
    one model stops only that model."""
    return {k: w for k, w in windows.items() if not limit_model(k) or limit_model(k) in (model or '').lower()}


def session_model(session: str = '') -> str:
    """The model a session last showed in its status line, '' when it showed none."""
    session = session or os.environ.get('CLAUDE_CODE_SESSION_ID') or ''
    rows = (read_json(reading_file(login_folder()), {}) or {}).get('sessions') or {}
    return str((rows.get(session) or {}).get('model') or '')


def launched_models(tool: str, tool_input: dict) -> list:
    """The models a launch names itself; [] when it names none and runs on the session's own."""
    if tool in ('Agent', 'Task'):
        return [m for m in [str(tool_input.get('model') or '').lower()] if m]
    return [m.lower() for m in re.findall(r'(?:--model[= ]|\s-m )[\'"]?([\w.:\[\]-]+)', tool_input.get('command') or '')]


def home() -> Path:
    return Path(os.environ.get('AGENT_HOME') or Path.home() / '.agents')


def state() -> Path:
    path = home() / 'state' / 'quota'
    path.mkdir(parents=True, exist_ok=True)
    return path


def now() -> float:
    return float(os.environ.get('QUOTA_NOW') or time.time())


def login_folder() -> str:
    """This session's own Claude login folder, '' for the default one. Each login has its own meter."""
    folder = os.environ.get('CLAUDE_CONFIG_DIR') or ''
    return '' if not folder or os.path.realpath(folder) == os.path.realpath(str(Path.home() / '.claude')) else folder


def log_login(kind: str, **fields) -> None:
    """One row of a login event for the later check in real use; side work that never stops its caller."""
    try:
        import orchestrator_log  # noqa: PLC0415
        orchestrator_log.LOCK_WAIT = min(0.3, orchestrator_log.LOCK_WAIT) if orchestrator_log.LOCK_WAIT is not None else 0.3
        orchestrator_log._append([dict(t=kind, at=now(), **fields)], orchestrator_log.log_path())
    except Exception:  # noqa: BLE001
        pass


def login_fields(account: dict) -> dict:
    """The public identity fields of native oauthAccount or `claude auth status`, never credentials."""
    fields = {key: str(next((account.get(n) for n in names if account.get(n)), '')).strip()
            for key, names in {
                'account': ('emailAddress', 'email', 'account'),
                'organization': ('organizationUuid', 'orgId', 'organization'),
                'organization_name': ('organizationName', 'orgName', 'organization_name'),
                'organization_type': ('organizationType', 'subscriptionType', 'organization_type'),
                'seat_tier': ('seatTier', 'planTier', 'seat_tier')}.items()}
    return {k: v.casefold() if k in ('account', 'organization') else v for k, v in fields.items()}


def login_key(folder: str | None = None) -> dict:
    """Address plus organization, read in-process from non-secret native account metadata."""
    folder = login_folder() if folder is None else folder
    path = Path(folder) / '.claude.json' if folder else Path(os.environ.get('QUOTA_LOGIN_FILE') or Path.home() / '.claude.json')
    data = read_json(path, {})
    account = data.get('oauthAccount') if isinstance(data, dict) else None
    return login_fields(account or {})


def login_address(folder: str | None = None) -> str:
    """Address alone remains the work/personal boundary; an unknown organization never widens it."""
    return login_key(folder)['account']


def organization_conflict(row: dict, key: dict) -> bool:
    """Partial subscription metadata never overrides two known, different organization ids."""
    org, wanted = row.get('organization') or '', key.get('organization') or ''
    return bool(org and wanted and org.casefold() != wanted.casefold())


def login_matches(row: dict, key: dict, rows=None) -> bool:
    """One owner for identity comparisons. A legacy row is usable only alone for its address."""
    if not key.get('account') or row.get('account', '').casefold() != key['account'].casefold():
        return False
    org, wanted = row.get('organization') or '', key.get('organization') or ''
    if org and wanted:
        return not organization_conflict(row, key)
    if rows is None:
        return not org and not wanted
    peers = [r for r in rows if r.get('account', '').casefold() == key['account'].casefold()]
    return not org and len(peers) <= 1


def login_rows(reading: dict) -> list:
    return [v for k, v in (reading.get('accounts') or {}).items()
            if isinstance(v, dict) and week_epoch(k) > now()]


def matching_rows(reading: dict, key: dict) -> list:
    rows = login_rows(reading)
    return [r for r in rows if login_matches(r, key, rows)]


def known_logins(address: str, folder: str = '', extra=()) -> list:
    """Metadata already known here, including optional subscription and identity selectors."""
    ident = read_json(Path(os.environ.get('AGENT_IDENTITY_FILE') or home() / 'identity.local.json'), {}) or {}
    configured = [login_fields(r) for r in ident.get('claudeLogins', []) if isinstance(r, dict)]
    subs = read_json(Path(os.environ.get('AGENT_SUBSCRIPTIONS_FILE') or Path.home() / '.config/agents/subscriptions.local.json'), {}) or {}
    # The setting holds an organization id; human selectors are resolved against native metadata by callers.
    declared = [login_fields(dict(r, seat_tier=r.get('plan') or '')) for r in subs.get('subscriptions', [])
                if r.get('provider') == 'anthropic' and r.get('organization')]
    rows = [login_key(folder), *login_rows(read_json(reading_file(folder), {}) or {}), *configured, *declared,
            *(login_fields(r) for r in extra)]
    rows = [r for r in rows if r.get('account', '').casefold() == address.casefold()]
    names = {r['organization_name'].casefold() for r in rows if r.get('organization_name')}
    return [r for r in rows if not (r.get('organization') in names and any(r is d for d in declared))]   # written by name, it is no second id


def profile_login_matches(identity: dict, profile: str, ident: dict) -> bool:
    """An optional organization narrows the existing address gate; it never grants a boundary."""
    wanted = ((ident.get('profiles') or {}).get(profile) or {}).get('claudeOrganization')
    if not wanted:
        return True
    try:
        key = wanted_login(identity.get('account') or '', str(wanted), extra=[*(ident.get('claudeLogins') or []), identity])
    except ValueError:
        return False
    return login_matches(identity, key)


def wanted_login(address: str, organization: str = '', folder: str = '', extra=()) -> dict:
    rows = known_logins(address, folder, extra)
    organizations = {r.get('organization') for r in rows if r.get('organization')}
    if organization:
        matches = [r for r in rows if organization.casefold() in {
            str(r.get(k) or '').casefold() for k in ('organization', 'organization_name', 'organization_type', 'seat_tier')}]
        ids = {r['organization'] for r in matches if r.get('organization')}
        if len(ids) != 1:
            raise ValueError('Name one known organization by id, name, type or tier.')
        return dict(next(r for r in matches if r.get('organization') in ids), account=address.casefold())
    if len(organizations) > 1:
        raise ValueError('Two organizations are known for this address; name one with --organization.')
    return dict(next((r for r in rows if r.get('organization')), {}), account=address.casefold())


def login_label(key: dict) -> str:
    return key.get('organization_type') or key.get('seat_tier') or key.get('organization_name') or 'unknown plan'


def split_login(address: str, folder: str = '') -> bool:
    return len({r.get('organization') for r in known_logins(address, folder) if r.get('organization')}) > 1


def week_epoch(key: str) -> int:
    return int(str(key).partition(':')[0])


def folder_name(stem: str, folder: str) -> str:
    """One state file per login folder: the default login keeps the plain name."""
    return '%s-%s' % (stem, hashlib.sha256(os.path.realpath(folder).encode()).hexdigest()[:8]) if folder else stem


def reading_file(folder: str) -> Path:
    return state() / (folder_name('reading', folder) + '.json')


# The one number: every plan, every machine, to start work and to stop it. A number per plan let one plan's stand in for another's
# (30 Dec 2026: a new plan got an older one's lower number and took no work); what is left pays for saving the work.
STOP_PCT = 95.0
OCCASION_S = 7 * 86400   # an order for an occasion counts this long at most: his plans' weeks are over by then
EXTRA_USAGE_MAX_AGE = 30 * 60   # same freshness window as the on-demand meter refresh


def claude_extra_usage_off(plan: dict, folder: str | None = None) -> bool:
    """Only explicit, fresh OFF metadata for the signed-in exact plan permits a stop above 98. No credentials."""
    folder = login_folder() if folder is None else folder
    path = Path(folder) / '.claude.json' if folder else Path(os.environ.get('QUOTA_LOGIN_FILE') or Path.home() / '.claude.json')
    data = read_json(path, {})
    if not isinstance(data, dict):
        return False
    account, cache = data.get('oauthAccount'), data.get('cachedUsageUtilization')
    if not isinstance(account, dict) or not isinstance(cache, dict):
        return False
    key = login_fields(account)
    if not all(plan.get(k) and plan.get(k) == key.get(k) for k in ('account', 'organization')):
        return False
    uuid = account.get('accountUuid')
    if not isinstance(uuid, str) or not uuid.strip() or cache.get('accountUuid') != uuid:
        return False
    fetched = cache.get('fetchedAtMs')
    if type(fetched) not in (int, float) or not 0 <= now() - fetched / 1000 <= EXTRA_USAGE_MAX_AGE:
        return False
    utilization = cache.get('utilization')
    extra = utilization.get('extra_usage') if isinstance(utilization, dict) else None
    return (account.get('hasExtraUsageEnabled') is False and isinstance(extra, dict)
            and extra.get('is_enabled') is False and extra.get('user_disabled') is True)


def plan_key(runtime: str, folder: str | None = None) -> dict:
    """Which plan the work runs on: Claude's own address and organization. Codex names none, so its one listed plan is it."""
    if runtime != 'codex':
        return login_key(folder)
    subs = read_json(Path(os.environ.get('AGENT_SUBSCRIPTIONS_FILE') or Path.home() / '.config/agents/subscriptions.local.json'), {}) or {}
    rows = [r for r in subs.get('subscriptions', []) if r.get('provider') == 'openai']
    return login_fields(rows[0] if len(rows) == 1 else {})


def said_stops() -> list:
    """The limits Simon typed for one plan each (`stop-at`) whose time is not over."""
    rows = read_json(state() / 'stop-at.json', [])
    number = lambda value: type(value) in (int, float) and -float('inf') < value < float('inf')  # noqa: E731
    return [r for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict) and number(r.get('until')) and number(r.get('pct'))
            and all(isinstance(r.get(k), str) for k in ('runtime', 'account', 'organization', 'words'))
            and r['until'] > now() and 0 < r['pct'] <= (100 if r['runtime'] == 'claude' else CREDIT_GUARD)]


def threshold(runtime: str = 'claude', folder: str | None = None, plan: dict | None = None) -> float:
    """STOP_PCT, or what he typed for this one plan while that lasts."""
    for row in said_stops():
        key = plan_key(runtime, folder) if plan is None else plan
        if row['runtime'] == runtime and row['account'] == key.get('account', '') and not organization_conflict(row, key):
            if row['pct'] > CREDIT_GUARD and not (row['organization'] == key.get('organization')
                    and claude_extra_usage_off(key, folder)):
                continue
            return float(row['pct'])
    return STOP_PCT


def cmd_stop_at(args) -> int:
    """His typed limit for ONE plan and occasion. Above 98 requires Claude's explicit extra-usage OFF metadata."""
    runtime = runtime_of(args.runtime)
    ceiling = 100 if runtime == 'claude' else CREDIT_GUARD
    if not (0 < args.pct <= ceiling and 0 < (args.hours or 1) * 3600 <= OCCASION_S and args.words.strip()):
        print('stop-at: a limit up to %d, at most %d hours and his words are needed' % (ceiling, OCCASION_S // 3600), file=sys.stderr)
        return 2
    import human_record, subscription_balance  # noqa: E401, PLC0415
    try:
        plan = login_fields(wanted_login(args.account, args.organization or '')) if args.account else plan_key(runtime)
    except ValueError as exc:
        print('stop-at: %s' % exc, file=sys.stderr)
        return 2
    if runtime == 'claude' and not plan['account']:
        print('stop-at: which plan? Name it with --account', file=sys.stderr)
        return 2
    if not re.search(r'(?<![\d.])%g(?![\d.]*\d)' % args.pct, args.words) or not human_record.typed_message(args.words, hours=24):
        print('stop-at: refused, he typed no message with these words and %g in the last 24 hours' % args.pct, file=sys.stderr)
        return 2
    if args.pct > CREDIT_GUARD and not claude_extra_usage_off(plan):
        print('stop-at: above 98 requires fresh explicit extra usage OFF for the exact signed-in Claude account and organization', file=sys.stderr)
        return 2
    until = min(now() + OCCASION_S, now() + args.hours * 3600 if args.hours else subscription_balance.week_end(runtime, plan) or float('inf'))
    row = {'runtime': runtime, 'account': plan['account'], 'organization': plan['organization'], 'pct': args.pct, 'at': int(now()),
           'until': int(until), 'words': args.words[:300]}
    others = [r for r in said_stops() if any(r[k] != row[k] for k in ('runtime', 'account', 'organization'))]
    atomic_file.write_text(state() / 'stop-at.json', json.dumps([*others, row]), mode=0o600)
    print('%s stops at %g %% until %s; every other plan at %g %%' % (' '.join(filter(None, (runtime, plan['account']))), args.pct, clock(until), STOP_PCT))
    return 0


CREDIT_GUARD = 98.0   # Codex draws purchased credits past its included limit (learn.chatgpt.com/docs/pricing)


def rebalance() -> None:
    """Take a new login into the balance, save the idle leads of one at its stop, flip workerProviderOrder when the decided order
    changed (bin/subscription_balance.py); quiet, fails open."""
    try:
        import subscription_balance  # noqa: PLC0415
        if subscription_balance.load_subs():
            subscription_balance.join_here()
            leads_in_background()
            import contextlib, io  # noqa: E401, PLC0415
            with contextlib.redirect_stdout(io.StringIO()):
                subscription_balance.cmd_apply(argparse.Namespace(dry_run=False, local=False))
    except Exception:  # noqa: BLE001
        pass


def machine() -> str:
    return 'mac' if sys.platform == 'darwin' else platform.node().split('.')[0]


def clock(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch).strftime('%a %H:%M')


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    atomic_file.write_text(path, json.dumps(data, indent=1, sort_keys=True))


# ------------------------------------------------------------------ readings

def claude_windows(folder: str | None = None) -> dict:
    """The meter of one login: this session's unless named ('' the default login)."""
    folder = login_folder() if folder is None else folder
    return signed_in_windows(read_json(reading_file(folder), {}) or {}, login_address(folder), login_key(folder))


def signed_in_windows(reading: dict, address: str, key: dict | None = None) -> dict:
    """The meter of the login signed in now. After a switch the sessions that made no request yet go on writing the old login's
    numbers: they are never this login's, and with no number of its own yet the answer is none (25 Dec 2026: idle sessions
    stayed on the old login's 95% stop)."""
    accounts = {k: v for k, v in (reading.get('accounts') or {}).items() if isinstance(v, dict) and week_epoch(k) > now()}
    mine = matching_rows(reading, key or {'account': address})
    windows = reading.get('windows') or {}
    if mine:
        windows = max(mine, key=lambda v: v.get('read_at') or 0).get('windows') or {}
    elif address and (accounts or (accounts.get(week_key(accounts, windows)) or {}).get('account')
                      or not windows.get('seven_day') and any(v.get('account') for v in accounts.values())):
        windows = {}   # another login's week, or a line that does not say whose it is
    return {k: v for k, v in windows.items() if isinstance(v, dict)}


def week_key(accounts: dict, windows: dict, identity: dict | None = None) -> str:
    """The key of these windows' week: its reset epoch, or the one on file that lies within two minutes of it."""
    reset = int((windows.get('seven_day') or {}).get('resets_at') or 0)
    if not reset:
        return ''
    candidates = [k for k in accounts if abs(week_epoch(k) - reset) <= 120]
    if identity and identity.get('organization'):
        exact = next((k for k in candidates if login_matches(accounts[k], identity, accounts.values())), None)
        return exact or (str(reset) + ':' + identity['organization'] if candidates else str(reset))
    return next(iter(candidates), str(reset))


def account_readings(old: dict, windows: dict, address: str = '', sure: bool = False, identity: dict | None = None) -> dict:
    """Each Claude account's last windows, keyed by its weekly reset epoch: sessions on two accounts write the same
    status-line file in turn, and without the key the balancer read whichever wrote last as both accounts
    (38% and 69% alternating, the worker order flipping every few minutes, 2026-12-20/21). Ended weeks drop.
    A new week belongs to the address signed in when it is first seen, and keeps it: a session gets a new number only from a
    request, and a request uses the login of that moment. A week on file with no address gets one only from a `sure` read (asked with
    that login just now): a session still on the old login writes higher numbers too.
    Use only rises until its reset, so a lower number for the same reset is a chat's older one: it changes neither the number nor
    its time, unless the read is `sure` (25 Dec 2026: 95% was written over with 79%, and shown as just read)."""
    kept = {k: v for k, v in (old.get('accounts') or {}).items()
            if isinstance(v, dict) and week_epoch(k) > now()}
    key = week_key(kept, windows, identity)
    if key:
        row = kept.get(key) or {}
        owner = address if sure or not row else row.get('account')
        on_file = {} if sure else row.get('windows') or {}
        older = {k: w for k, w in on_file.items() if k in windows and (w['resets_at'] - windows[k]['resets_at'] > 1800 or (
            abs(w['resets_at'] - windows[k]['resets_at']) <= 1800 and w['pct'] > windows[k]['pct']))}
        # The status line names the shared limits only: the others stay from the last `/usage` read until they reset.
        windows = {**{k: w for k, w in on_file.items() if k not in SHARED and k not in windows and w['resets_at'] > now()}, **windows}
        metadata = identity if sure or not row else row
        kept[key] = {**{k: metadata[k] for k in ('organization', 'organization_name', 'organization_type', 'seat_tier')
                       if metadata and metadata.get(k)},
                     'windows': {**windows, **older}, 'read_at': row['read_at'] if older and row.get('read_at') else int(now()),
                     **({'account': owner} if owner else {})}
    return kept


METER_GAP_PCT = 20  # a week moves less than this in an hour; more means the number came from another plan


def note_meter_gap(reading: dict, identity: dict, windows: dict) -> None:
    """One row per sure reading: how far the number every reader was given a moment ago stood from it. No row when that
    number was over an hour old or none was known, so an unknown never counts as right."""
    rows = matching_rows(reading, identity)
    given = max(rows, key=lambda r: r.get('read_at') or 0, default={})
    before = signed_in_windows(reading, identity['account'], identity).get('seven_day') or {}
    sure = windows.get('seven_day') or {}
    at = given.get('read_at') if rows else reading.get('read_at')
    if (None not in (before.get('pct'), sure.get('pct')) and at and now() - at <= 3600
            and (before.get('resets_at') or 0) > now() + 120):
        gap = round(abs(before['pct'] - sure['pct']), 1)
        log_login('meter-check', runtime='claude', gap=gap, wrong_plan=int(gap > METER_GAP_PCT))


def record_reading(folder: str, windows: dict, session: str, sure: bool = False, model: str = '', read_as: dict | None = None) -> bool:
    """Save one meter under the login it belongs to: `read_as` when the caller knows it. True when something changed."""
    target, identity = reading_file(folder), read_as or login_key(folder)
    key = identity
    address = identity['account']
    old = read_json(target, {}) or {}
    previous = (old.get('sessions') or {}).get(session) or {}
    # An idle chat remains bound to its last week and organization, including a same-address switch.
    incoming_week = int((windows.get('seven_day') or {}).get('resets_at') or 0)
    previous_week = previous.get('week')
    previous_row = (old.get('accounts') or {}).get(previous_week) or {}
    previous_reset = ((previous_row.get('windows') or {}).get('seven_day') or {}).get('resets_at')
    if not sure and previous_week and incoming_week and incoming_week == previous_reset:
        identity = {**previous_row,
                    **{k: v for k, v in previous.items() if k in login_fields({})}}
    elif not sure:
        accounts = old.get('accounts') or {}
        candidates = [k for k in accounts if incoming_week and abs(week_epoch(k) - incoming_week) <= 120]
        key = week_key(accounts, windows, identity if len(candidates) > 1 else None)
        existing = accounts.get(key)
        if existing:
            identity = existing   # an already known week cannot acquire the current organization from an idle write
    address = identity.get('account') or address
    new = {'windows': windows, 'accounts': account_readings(old, windows, address, sure, identity), 'session': session,
           'read_at': int(now())}
    week = week_key(new['accounts'], windows, identity)
    row = new['accounts'].get(week) or {}
    new['windows'] = {**windows, **{k: w for k, w in (row.get('windows') or {}).items() if k not in SHARED}}
    seen = {k: v for k, v in (old.get('sessions') or {}).items() if v.get('at', 0) > now() - 2 * 86400}
    if not sure and session:
        if (seen.get(session) or {}).get('week') != week or (seen.get(session) or {}).get('at', 0) < now() - 3600:
            seen[session] = {**(seen.get(session) or {}), **{k: row[k] for k in login_fields({}) if k in row},
                             'week': week, 'at': int(now()), 'terminal': os.environ.get('HC_TERMINAL_ID') or ''}
        if model and seen[session].get('model') != model:
            seen[session] = {**seen[session], 'model': model}
    new['sessions'] = seen
    new['windows'] = signed_in_windows(new, login_address(folder), login_key(folder))
    if all(old.get(k) == new[k] for k in ('windows', 'accounts', 'sessions')):
        return False
    write_json(target, new)
    if sure:
        note_meter_gap(old, key, windows)
    return True


def sessions_behind(folder: str) -> list:
    """[(session, terminal)] whose last number came from another login than the one signed in now."""
    reading, identity = read_json(reading_file(folder), {}) or {}, login_key(folder)
    accounts = reading.get('accounts') or {}
    return [(k, v.get('terminal') or '') for k, v in (reading.get('sessions') or {}).items()
            if (accounts.get(v.get('week')) or {}).get('account') and
            not login_matches(accounts[v['week']], identity, login_rows(reading))]


def claude_account_windows(weekly_reset_at: float | None, tolerance: float = 1800, folder: str = '', address: str = '', organization: str = '') -> dict:
    """One Claude account's windows, or {} when no session on it has reported yet: found by its address, or by its weekly reset
    where the number on file or the caller has none. 25 Dec 2026: with three hours of tolerance another profile's login that
    reset two hours earlier was read as the work login's room, and nobody was warned before 95%."""
    accounts = {k: v for k, v in ((read_json(reading_file(folder), {}) or {}).get('accounts') or {}).items() if isinstance(v, dict)}
    mine = matching_rows({'accounts': accounts}, {'account': address, 'organization': organization})
    if mine:
        return max(mine, key=lambda v: v.get('read_at') or 0).get('windows') or {}
    # A subscription's stated reset can identify one row when its metadata is incomplete. The signed-in
    # login has no stated reset and still gets no number when two rows share its address.
    candidates = [v for k, v in accounts.items()
                  if weekly_reset_at and abs(week_epoch(k) - weekly_reset_at) <= tolerance
                  and not organization_conflict(v, {'organization': organization})
                  and (not address or not v.get('account') or v['account'].casefold() == address.casefold())]
    if len(candidates) != 1:
        return {}
    return {k: v for k, v in (candidates[0].get('windows') or {}).items() if isinstance(v, dict)}


def codex_meter() -> dict:
    """The Codex number on file. One with a row nobody can judge (no number, no reset) counts as unread."""
    number = lambda value: isinstance(value, (int, float))
    meter = read_json(state() / 'codex-reading.json', {})
    meter = meter if isinstance(meter, dict) else {}
    windows = meter.get('windows')
    sound = isinstance(windows, dict) and number(meter.get('read_at')) and all(
        isinstance(w, dict) and number(w.get('pct')) and number(w.get('resets_at')) for w in windows.values())
    return meter if sound else {**meter, 'windows': {}, 'read_at': 0}


def codex_windows() -> dict:
    meter = codex_meter()
    return meter['windows'] if meter['windows'] and meter['read_at'] > now() - 6 * 3600 else codex_log_windows()


def codex_log_reading(record: str = '') -> dict:
    """The newest number in the records of Codex's chats, or in one chat's own `record`."""
    root = Path(os.environ.get('QUOTA_CODEX_SESSIONS') or Path.home() / '.codex' / 'sessions')
    for name in [record] if record else sorted(glob.glob(str(root / '**' / '*.jsonl'), recursive=True), key=os.path.getmtime, reverse=True)[:3]:
        try:
            with open(name, 'rb') as fh:
                fh.seek(max(0, os.path.getsize(name) - 256 * 1024))
                lines = fh.read().decode('utf-8', 'replace').splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            match = re.search(r'"rate_limits":(\{.*?"plan_type"[^}]*\})', line)
            try:
                limits = json.loads(match.group(1)) if match else {}
            except ValueError:
                continue
            if limits.get('limit_id') not in (None, 'codex'):
                continue   # the limit of one model is not the plan's
            out = {}
            for key in ('primary', 'secondary'):
                win = limits.get(key) or {}
                if isinstance(win.get('used_percent'), (int, float)) and win.get('resets_at'):
                    out[key] = {'pct': float(win['used_percent']), 'resets_at': int(win['resets_at']),
                                **({'window_minutes': win['window_minutes']} if win.get('window_minutes') else {})}
            try:
                stamp = json.loads(line).get('timestamp')
                read_at = dt.datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp() if stamp else 0
            except (ValueError, TypeError, AttributeError):
                read_at = 0
            return {'windows': out, 'read_at': read_at}
    return {}


def codex_log_windows() -> dict:
    return codex_log_reading().get('windows') or {}


# ------------------------------------------------------------------ meter readers (zero model calls)

MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec']


def parse_reset_text(text: str):
    """Epoch of a Claude Code reset phrase: '3:45pm', 'Mon 12:00am', 'Dec 12 at 6pm (Asia/Bangkok)'."""
    match = re.search(r'(?:(?P<mon>[A-Z][a-z]{2})\w*\s+(?P<day>\d{1,2})(?:,?\s+(?P<year>\d{4}))?,?(?:\s+at)?\s+)?(?:(?P<wd>Mon|Tue|Wed|Thu|Fri|Sat|Sun)'
                      r'\w*\s+)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]m)(?:\s*\((?P<tz>[^)]+)\))?', text or '')
    if not match:
        return None
    g = match.groupdict()
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(g['tz']) if g['tz'] else None
    except Exception:  # noqa: BLE001
        tz = None
    base = dt.datetime.fromtimestamp(now(), tz)
    hour = int(g['h']) % 12 + (12 if g['ap'].lower() == 'pm' else 0)
    when = base.replace(hour=hour, minute=int(g['m'] or 0), second=0, microsecond=0)
    if g['mon'] and g['mon'].lower() in MONTHS:
        when = when.replace(year=int(g['year'] or when.year), month=MONTHS.index(g['mon'].lower()) + 1, day=int(g['day']))
        if not g['year'] and when.timestamp() < now() - 86400:
            when = when.replace(year=when.year + 1)
        return when.timestamp()
    if g['wd']:
        when += dt.timedelta(days=(['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'].index(g['wd'].lower()) - when.weekday()) % 7)
    if when.timestamp() <= now():
        when += dt.timedelta(days=7 if g['wd'] else 1)
    return when.timestamp()


def parse_usage_text(text: str) -> dict:
    """Every limit in Claude Code's /usage text, which differ by account: 'Current session: 40% used · resets 3:45pm',
    'Current week (Fable): 2% used · resets …' as 'week:Fable', a line with a name of its own under that name,
    'Current week (all models): 85% used · resets Dec 12 at 6pm (Asia/Bangkok)'. Other parts may stand between the dots
    ('93% used · day 7 of 7 · resets …', Claude Code 2.1.358). Such a line nobody can read raises: no number is not zero."""
    windows = {}
    for line in (text or '').splitlines():
        match = re.match(r'\s*([A-Z][^:%·]{2,60}?)\s*:\s*(\d+(?:\.\d+)?)% used\s*·\s*(?:[^·]*·\s*)*?resets\s+(.+)$', line)
        if match:
            resets, name = parse_reset_text(match.group(3)), match.group(1)
            week = re.fullmatch(r'Current week \((.+?)(?: only)?\)', name)
            key = ('five_hour' if name == 'Current session' else 'seven_day' if week and week.group(1) == 'all models'
                   else 'week:' + week.group(1) if week else re.sub(r'\W+', '_', name.lower()).strip('_'))
            if resets:
                windows[key] = {'pct': float(match.group(2)), 'resets_at': int(resets)}
    if not windows and re.search(r'(?m)^\s*Current week \(all models\)\s*:\s*[\d.]+% used\s*·', text or ''):
        raise ValueError('the /usage line has a new wording')
    return windows


def unread_limits(text: str) -> list:
    """Lines of the /usage text that state a used share and gave no number here, so a new wording is named, not missed."""
    def read(line):
        try:
            return parse_usage_text(line)
        except ValueError:
            return {}
    return [line.strip() for line in (text or '').splitlines()
            if re.match(r'\s*[A-Z][^:%·]{2,60}?\s*:\s*(?!0% used\s*$)[\d.]+% used', line) and not read(line)]  # an unused window has no reset yet


def own_windows(folder: str, key: dict | None = None) -> dict:
    """What is on file for exactly the address signed in; nothing when no number there names it."""
    rows = matching_rows(read_json(reading_file(folder), {}) or {}, key or login_key(folder))
    own = max(rows, key=lambda v: v.get('read_at') or 0, default={})
    return own.get('windows') or {}


def read_claude_meter(folder: str | None = None, unused: bool = False, timeout: float = 90) -> dict:
    """Run Claude Code's local /usage command in print mode: no model turn (num_turns 0, total_cost_usd 0). A week nobody has
    used yet states 0 % and no reset time: with `unused` it is given as 0 % with reset 0, and it is not saved."""
    deadline = time.monotonic() + timeout
    folder = login_folder() if folder is None else folder
    env = dict(child_env(), AGENT_DELEGATED_WORKER='1')
    env.pop('CLAUDE_CONFIG_DIR', None)
    if folder:
        env['CLAUDE_CONFIG_DIR'] = folder
    identity = login_key(folder)
    budget = deadline - time.monotonic()
    if budget <= 0:
        raise TimeoutError('Claude meter deadline ended')
    out = subprocess.run(['claude', '-p', '/usage', '--output-format', 'json', '--no-session-persistence'],  # a reading is no chat to learn from
                         capture_output=True, text=True,
                         stdin=subprocess.DEVNULL,  # it reads what waits there: the rest of a caller's script was gone on 28 Dec 2026
                         timeout=budget, env=env, cwd=str(state()))
    if login_key(folder) != identity:
        return {}  # a result from another login cannot name, save or judge this one's meter
    data = json.loads(out.stdout)
    if data.get('num_turns') or data.get('total_cost_usd'):
        raise RuntimeError('/usage ran a model turn; not used as a meter')
    windows = parse_usage_text(data.get('result', ''))
    if time.monotonic() > deadline:
        raise TimeoutError('Claude meter ended late; not cached')
    if windows:
        shared = {k: w for k, w in own_windows(folder, identity).items() if k in SHARED}   # /usage names every other limit there is
        record_reading(folder, {**shared, **windows}, 'usage-command', sure=True, read_as=identity)
    for line in unread_limits(data.get('result', '')):
        print('claude: a limit nobody here can read: ' + line[:120])
    if unused and 'seven_day' not in windows and re.search(r'(?m)^\s*Current week \(all models\)\s*:\s*0% used\s*$', data.get('result', '')):
        windows = {**windows, 'seven_day': {'pct': 0.0, 'resets_at': 0}}
    return windows


def read_codex_meter(timeout: float = 30, binary: str = 'codex', home: str = '') -> dict:
    """Codex app-server `account/rateLimits/read` (codex app-server generate-json-schema): the same numbers as
    chatgpt.com/settings/usage. Sends only initialize and that read; never account/rateLimitResetCredit/consume."""
    import selectors
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen([binary, 'app-server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, env=dict(child_env(), **({'CODEX_HOME': home} if home else {})))
    try:
        for message in ({'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'quota-reader', 'version': '1'}}},
                        {'method': 'initialized'}, {'id': 2, 'method': 'account/rateLimits/read', 'params': None}):
            proc.stdin.write(json.dumps(message) + '\n')
        proc.stdin.flush()
        result = None
        pending = b''
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while time.monotonic() < deadline and result is None:
                if not selector.select(max(0, deadline - time.monotonic())):
                    break
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                pending += chunk
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    reply = json.loads(line)
                    if reply.get('id') == 2:
                        result = reply.get('result') or {}
                        break
    finally:
        proc.kill()
        proc.wait(timeout=2)
        proc.stdin.close()
        proc.stdout.close()
    if time.monotonic() > deadline:
        return {}  # the child is reaped; a late result must not become a fresh fallback cache
    limits = (result or {}).get('rateLimits') or {}
    windows = {}
    for key in ('primary', 'secondary'):
        win = limits.get(key) or {}
        if isinstance(win.get('usedPercent'), (int, float)) and win.get('resetsAt'):
            windows[key] = {'pct': float(win['usedPercent']), 'resets_at': int(win['resetsAt']),
                            **({'window_minutes': win['windowDurationMins']} if win.get('windowDurationMins') else {})}
    for limit_id, other in ((result or {}).get('rateLimitsByLimitId') or {}).items():   # a limit of one model or feature
        for key in ('primary', 'secondary'):
            win = (other or {}).get(key) or {}
            if limit_id != (limits.get('limitId') or 'codex') and isinstance(win.get('usedPercent'), (int, float)) and win.get('resetsAt'):
                windows['codex:%s%s' % (other.get('normalModelSlug') or other.get('limitName') or limit_id, ' 2' if key == 'secondary' else '')] = {
                    'pct': float(win['usedPercent']), 'resets_at': int(win['resetsAt'])}
    spend = limits.get('individualLimit') or {}
    if isinstance(spend.get('remainingPercent'), (int, float)) and spend.get('resetsAt'):
        windows['codex_spend_limit'] = {'pct': 100.0 - spend['remainingPercent'], 'resets_at': int(spend['resetsAt'])}
    resets = ((result or {}).get('rateLimitResetCredits') or {})
    if windows:
        write_json(state() / 'codex-reading.json', {
            'windows': windows, 'read_at': int(now()), 'plan': limits.get('planType'),
            'credits_balance': (limits.get('credits') or {}).get('balance'),
            'reset_credits_available': resets.get('availableCount', 0)})
    return windows


METER_MAX_AGE = 30 * 60   # a prompt or session start refreshes meters older than this, in a detached child


def refresh_meters_in_background() -> None:
    if no_scheduler():
        return
    stamp = state() / folder_name('meters-read-at', login_folder())
    try:
        if now() - stamp.stat().st_mtime < METER_MAX_AGE:
            return
    except OSError:
        pass
    stamp.write_text(str(int(now())))
    log = open(state() / 'resume.log', 'a')
    subprocess.Popen([sys.executable, str(HERE), 'read'], stdout=log, stderr=log, start_new_session=True,
                     env=child_env(), cwd=str(state()))


def cmd_read(args) -> int:
    """Read both meters now and print one line each. Never uses a reset credit, buys credits or turns on reload."""
    status = 0
    for name, reader in (('claude', read_claude_meter), ('codex', read_codex_meter)):
        try:
            windows = reader()
        except Exception as exc:  # noqa: BLE001
            windows, status = {}, 1
            print('%s: meter unreadable (%s); fall back to references/usage-limits.md § Read the meter'
                  % (name, type(exc).__name__))
            continue
        print('%s: %s' % (name, ', '.join('%s %d%% used, resets %s' % (window_label(k), round(v['pct']),
                                         clock(v['resets_at'])) for k, v in windows.items()) or 'no windows reported'))
    extra = read_json(state() / 'codex-reading.json', {}) or {}
    if extra.get('reset_credits_available'):
        print('codex: %d free reset(s) and %s credits on the account; agents never use or buy them'
              % (extra['reset_credits_available'], extra.get('credits_balance')))
    rebalance()
    return status


def runtime_of(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    return 'codex' if os.environ.get('AGENT_CODEX_BOUNDARY') is not None else 'claude'


def soft_stop(runtime: str, windows=None, folder: str | None = None, model: str | None = None):
    """(window, pct, resets_at) of the fullest window at or over the threshold that has not reset, else None. A Claude
    window is the named login's, this session's when none is named. A limit of one model counts for work on `model` only: this
    session's own when none is named."""
    if windows is None:
        windows = codex_windows() if runtime == 'codex' else claude_windows(folder)
    model = session_model() if model is None else model
    hits = [(name, w['pct'], w['resets_at']) for name, w in counting(windows, model).items()
            if w.get('pct', 0) >= threshold(runtime, folder) and w.get('resets_at', 0) > now()]
    return max(hits, key=lambda h: (h[2], h[0] in SHARED)) if hits else None


def codex_live() -> dict:
    return {k: w for k, w in codex_windows().items() if w.get('resets_at', 0) > now()}


CODEX_UNREAD = ('The Codex meter gives no number, so no Codex work starts: past its included limit Codex draws paid credits by itself '
                '(rules/spend-approval.md). Run `python3 ~/.agents/bin/quota_resume.py read`, then start it again.')


def codex_start_refusal(binary: str = 'codex', home: str = '') -> str:
    """Why no Codex work starts now, '' when it may. Asked by the launcher, which every start of an agent goes through. The meter is read
    at each start: another machine may have used the same login since the number on file. The read runs no model."""
    try:
        windows = {k: w for k, w in read_codex_meter(binary=binary, home=home).items() if w['resets_at'] > now()}
    except Exception:  # noqa: BLE001 - then it is unread, and no older number stands in for it
        windows = {}
    hit = soft_stop('codex', windows, model='')
    return CODEX_UNREAD if not windows else '' if not hit else (
        'Codex stands at %d%% (%s) and starts no work from %d%% on; it resets %s.' % (round(hit[1]), window_label(hit[0]), threshold('codex'), clock(hit[2])))


def credit_stop(payload: dict) -> str:
    """Why a running Codex chat does nothing more, '' below CREDIT_GUARD. Codex writes its number into the chat's own record with every
    answer, so a long run sees its own use here, and leaves it for the other readers of the meter."""
    meter, seen = codex_meter(), codex_log_reading(payload.get('transcript_path') or os.devnull)
    if seen.get('windows') and seen['read_at'] > meter['read_at']:
        others = {k: w for k, w in meter['windows'].items() if k not in SHARED}
        write_json(state() / 'codex-reading.json', dict(meter, windows={**others, **seen['windows']}, read_at=int(seen['read_at'])))
    elif meter['read_at'] < now() - 6 * 3600 and (read_json(state() / 'codex-asked.json', {}) or {}).get('at', 0) <= now() - 60:
        write_json(state() / 'codex-asked.json', {'at': now()})   # neither the chat nor the file knows: ask here, once a minute
        with contextlib.suppress(Exception):   # after a failed read the chat goes on
            read_codex_meter(timeout=5)
    full = [(k, w) for k, w in counting(codex_live(), str(payload.get('model') or '')).items() if w['pct'] >= CREDIT_GUARD]
    if not full:
        return ''
    name, w = max(full, key=lambda kw: kw[1]['resets_at'])
    return ('CODEX STOPS HERE: %s at %d%%, resets %s. Past the included limit Codex draws paid credits, which are never spent. End the turn now, '
            'with no further tool call. One command still runs, once and by itself: `python3 ~/.agents/bin/quota_resume.py checkpoint --runtime codex '
            '--session %s --resets-at %d --allow-dirty --next "<first action after the reset>"`.'
            % (window_label(name), round(w['pct']), clock(w['resets_at']), payload.get('session_id'), w['resets_at']))


def only_saves(command, session) -> bool:
    """Whether the command is the save of this chat and nothing beside it."""
    command = command[-1] if isinstance(command, list) and command else command
    if not session or not isinstance(command, str) or re.search(r'[`\n]|\$\(', command):
        return False
    words = shlex.shlex(command, posix=True, punctuation_chars=True)
    words.whitespace_split, words.commenters = True, ''
    try:
        words = list(words)
    except ValueError:
        return False
    return (words[0:1] == ['python3'] and words[1:2] and Path(words[1]).name == HERE.name and words[2:3] == ['checkpoint']
            and [w for w in words if w.startswith('--s')] == ['--session'] and words[-1] != '--session'
            and words[words.index('--session') + 1] == session and not any(set(w) <= set('();<>|&') for w in words if w))


def credit_answer(event: str, payload: dict) -> dict:
    """The stop in the words Codex obeys at each event (learn.chatgpt.com/docs/hooks). No hook can hold back a model request, so what is
    stopped is everything that leads to the next one: a tool call, a prompt, a compaction and a turn that would go on."""
    text = credit_stop(payload)
    if not text:
        return {}
    if event == 'PreToolUse':
        data = payload.get('tool_input')
        command, session = (data.get('command') or data.get('cmd')) if isinstance(data, dict) else '', payload.get('session_id')
        return {} if only_saves(command, session) and not has_checkpoint(session, 0) else deny(text)
    if event == 'UserPromptSubmit':
        return {'decision': 'block', 'reason': text}
    if event in ('Stop', 'SubagentStop', 'PreCompact') or event == 'SessionStart' and payload.get('source') == 'compact':
        return {'continue': False, 'stopReason': text}
    return context(event, text) if event == 'PostToolUse' else {}


def cmd_credit_hook(_args) -> int:
    said = credit_answer('UserPromptSubmit', json.load(sys.stdin))
    if said:
        print(json.dumps(said))
    return 0


def spent_runtimes(runtime: str, tool: str, command: str) -> set:
    """The subscriptions a heavy launch spends. A Codex run, review or resume spends Codex, so it is judged on the Codex meter;
    beside any other heavy launch in the same command the session's own meter still holds."""
    if tool != 'Bash' or not CODEX_RUN.search(command):
        return {runtime}
    return {'codex', runtime} if HEAVY.search(CODEX_RUN.sub(' ', command)) else {'codex'}


# ------------------------------------------------------------------ status line

def cmd_statusline(_args) -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    limits = payload.get('rate_limits') or {}
    windows = {}
    for key in limits:   # every limit this account reports: a spend limit behind a gateway, or one that is new
        win = limits[key] if isinstance(limits[key], dict) else {}
        if isinstance(win.get('used_percentage'), (int, float)) and win.get('resets_at'):
            windows[key] = {'pct': float(win['used_percentage']), 'resets_at': int(win['resets_at'])}
    if windows:
        target = reading_file(login_folder())
        if login_folder() and not target.exists():
            log_login('login-meter', apart=True)   # the first meter of a profile's own login is counted
        if record_reading(login_folder(), windows, payload.get('session_id') or '', model=str((payload.get('model') or {}).get('id') or '')):
            rebalance()
        windows = claude_windows()   # an unknown login has no number, never the idle chat's old number
    parts = ['%s %d%%' % (window_label(k), round(v['pct'])) for k, v in sorted(windows.items(), key=lambda kv: kv[0] not in SHARED)]
    identity = login_key()
    if split_login(identity['account'], login_folder()):
        parts.insert(0, login_label(identity))
    if parts and soft_stop('claude', model=str((payload.get('model') or {}).get('id') or '')):
        parts.append('soft stop')
    print(' · '.join(parts))
    return 0


# ------------------------------------------------------------------ checkpoints

def checkpoints() -> list:
    rows = []
    for path in sorted((state() / 'checkpoints').glob('*.json')):
        row = read_json(path)
        if isinstance(row, dict):
            row['_path'] = str(path)
            rows.append(row)
    return rows


def save_checkpoint(row: dict) -> Path:
    folder = state() / 'checkpoints'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ('%s.json' % re.sub(r'[^A-Za-z0-9_.-]', '_', row['id']))
    write_json(path, {k: v for k, v in row.items() if not k.startswith('_')})
    return path


def git(cwd: str, *args) -> str:
    out = subprocess.run(['git', '-C', cwd, *args], capture_output=True, text=True, timeout=20)
    return out.stdout.strip() if out.returncode == 0 else ''


def git_facts(cwd: str) -> dict:
    top = git(cwd, 'rev-parse', '--show-toplevel')
    if not top:
        return {}
    dirty = [line[3:] for line in git(cwd, 'status', '--porcelain', '--untracked-files=no').splitlines()
             if not line[3:].startswith(DIRTY_OK)]
    plans = sorted(glob.glob(os.path.join(top, '.context', '*-plan.md')), key=os.path.getmtime, reverse=True)
    return {'root': top, 'branch': git(cwd, 'rev-parse', '--abbrev-ref', 'HEAD'), 'head': git(cwd, 'rev-parse', 'HEAD'),
            'unpushed': git(cwd, 'rev-list', '--count', '@{u}..HEAD') or 'no upstream', 'dirty': dirty,
            'plan': plans[0] if plans else None}


def transcript_for(session: str | None, folder: str = ''):
    if not session:
        return None
    root = Path(os.environ.get('QUOTA_CLAUDE_PROJECTS') or Path(folder or Path.home() / '.claude') / 'projects')
    found = glob.glob(str(root / '*' / (session + '.jsonl')))
    return found[0] if found else None


def make_checkpoint(*, session, runtime, cwd, resets_at, window, reason, next_step, terminal) -> dict:
    facts = git_facts(cwd)
    row = {'id': session or 'cwd-' + re.sub(r'[^A-Za-z0-9]', '-', cwd)[-60:], 'session': session, 'runtime': runtime,
            'cwd': cwd, 'machine': machine(), 'terminal': terminal, 'reason': reason, 'window': window,
            'resets_at': int(resets_at), 'created_at': int(now()), 'next': next_step, 'status': 'pending',
            'transcript': transcript_for(session, login_folder()) if runtime == 'claude' else None, **{'git': facts}}
    if runtime == 'claude':
        row.update(login_key())
    if runtime == 'claude' and login_folder():
        row['login'] = login_folder()  # its meter, its records and its resume are all on this login
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        row['worker_environment'] = {key: os.environ[key] for key in (
            'AGENT_DELEGATED_WORKER', 'AGENT_WORKER_LAUNCH_ID') if os.environ.get(key)}
    return row


RUN_WEEK = 3       # points of a week kept free before a long run goes on: 42 saved cases cost 15 points of five hours and 2 of the week (28 Dec 2026)
WARN_BEFORE = 10   # points before the soft stop: about three hours at the pace of 25 Dec 2026 (88% to 89% in 18 minutes)


def follow_login(folder: str) -> list:
    """[(checkpoint, epoch)]: every pending checkpoint of this login folder that waits for another login's reset, moved to the login
    signed in now. With room it goes on at once; near its stop it waits for the reset of the window that is full."""
    identity, windows = login_key(folder), claude_windows(folder)
    address = identity['account']
    weekly = (windows.get('seven_day') or {}).get('resets_at')
    if not address or not weekly:
        return []
    moved = []
    for row in checkpoints():
        same = login_matches(row, identity, login_rows(read_json(reading_file(folder), {}) or {})) or not row.get('account') and abs((row.get('resets_at') or 0) - weekly) <= 600
        if (row.get('status') != 'pending' or row.get('runtime') != 'claude' or row.get('machine') != machine()
                or (row.get('login') or '') != folder or same):
            continue
        full = [w['resets_at'] for w in counting(windows, session_model(row.get('session') or '')).values()
                if w.get('resets_at') and w.get('pct', 0) >= threshold('claude', folder) - WARN_BEFORE]
        due = max(full, default=int(now()) - GRACE)
        row.update(**identity, waited_for=row.get('resets_at'), resets_at=int(due))
        save_checkpoint(row)
        moved.append((row, due))
    if moved:
        arm()
    return moved


def room_for_a_run(folder: str | None = None) -> bool:
    """False once this login stands where a chat would be warned. A program that asks the model many times checks here on its way: the chat
    that started it is idle meanwhile, so nobody reads the meter (27 Dec 2026: 42 saved cases took a login from 84 % to 100 %)."""
    folder = login_folder() if folder is None else folder
    try:
        read_claude_meter(folder)
    except Exception:  # noqa: BLE001 - the number on file is what is known then
        pass
    return not any(w['pct'] >= threshold('claude', folder) - (WARN_BEFORE if name == 'five_hour' else RUN_WEEK) and w.get('resets_at', 0) > now()
                   for name, w in counting(claude_windows(folder)).items())


def login_warning(folder: str | None = None) -> str:
    """One text per login and full window, WARN_BEFORE points before its soft stop: how full it is, and which login of the same profile
    has more room."""
    folder = login_folder() if folder is None else folder
    windows, stop = claude_windows(folder), threshold('claude', folder)
    address = login_address(folder)
    identity = login_key(folder)

    def told(key, w):
        owner = (address or folder) + (':' + identity['organization'] if identity.get('organization') else '')
        return notice_marker('login-' + hashlib.sha256(owner.encode()).hexdigest()[:8], w['resets_at'], key)
    near = [(k, w) for k, w in windows.items() if w.get('resets_at', 0) > now() and w['pct'] >= stop - WARN_BEFORE and not told(k, w).exists()]
    if not near:
        return ''
    name, full = max(near, key=lambda kw: (kw[0] in SHARED, kw[1]['pct']))
    marker = told(name, full)
    if limit_model(name):
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(int(now())))
        log_login('login-near-stop', pct=round(full['pct']), points_before=round(stop - full['pct'], 1), other=False, one_model=True)
        return ('MODEL NEAR ITS STOP: %s on %s is at %d%%, work on that model stops at %d%%, it resets %s. Other models go on. Tell Simon in one line.'
                % (window_label(name), address or 'this Claude login', round(full['pct']), stop, clock(full['resets_at'])))
    import boundaries, subscription_balance  # noqa: E401, PLC0415
    profile = next((n for n, p in boundaries.profiles().items() if address and address in p['emails']), '')
    rows = [r for r in subscription_balance.decide()['rows'] if r['account'] and not login_matches(r, identity) and r['used'] is not None
            and profile and r['account'] in boundaries.profiles()[profile]['emails'] and r['used'] < full['pct'] - 5]
    best = min(rows, key=lambda r: r['used'], default=None)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(int(now())))
    log_login('login-near-stop', pct=round(full['pct']), points_before=round(stop - full['pct'], 1), other=bool(best))
    text = 'LOGIN NEAR ITS STOP: %s is at %d%% (%s), work stops at %d%%, it resets %s.' % (
        address or 'this Claude login', round(full['pct']), window_label(name), stop, clock(full['resets_at']))
    if not best:
        return text + ' No other login of this profile is known to have more room. Tell Simon in one line.'
    plan_arg = ' --organization ' + shlex.quote(best['organization']) if best.get('organization') else ''
    return text + (' %s has more room: %d%% used, resets %s. Put it to Simon in one line with the reply `switch %s to %s`; on his '
                   'reply run `python3 ~/.agents/bin/claude_login.py switch %s --account %s%s` in the background: his browser opens '
                   'and he signs in there.' % (best['account'], round(best['used']), clock(best['resets_at']) if best['resets_at'] else '?',
                                               profile, best['account'], profile, best['account'], plan_arg))


def cmd_checkpoint(args) -> int:
    runtime = runtime_of(args.runtime)
    session = args.session or os.environ.get('CLAUDE_CODE_SESSION_ID' if runtime == 'claude' else 'CODEX_THREAD_ID')
    cwd = os.path.abspath(args.cwd or os.getcwd())
    hit = soft_stop(runtime)
    resets = args.resets_at or (hit[2] if hit else None)
    if not resets:
        print('checkpoint: no reading at or over %d%% and no --resets-at; nothing to wait for' % threshold(runtime))
        return 2
    facts = git_facts(cwd)
    if facts.get('dirty') and not args.allow_dirty:
        print('checkpoint refused: commit the finished step first (no half-written commits). Uncommitted: '
              + ', '.join(facts['dirty'][:8]))
        return 2
    row = make_checkpoint(session=session, runtime=runtime, cwd=cwd, resets_at=resets,
                          window=hit[0] if hit else 'given', reason='soft-stop', next_step=args.next,
                          terminal=os.environ.get('HC_TERMINAL_ID'))
    path = save_checkpoint(row)
    due = arm()
    print('checkpointed %s -> %s; resume armed for %s (%s)' % (row['id'][:8], path, clock(due), machine()))
    if facts.get('unpushed') not in ('0', 'no upstream', None):
        print('warning: %s commit(s) not pushed on %s; push them before ending the turn' % (facts['unpushed'],
                                                                                         facts.get('branch')))
    return 0


def leads_in_background(folder: str | None = None) -> None:
    """At a login's stop, look for leads without a saved restart: a chat saves itself only at its next tool call or prompt, and an idle
    lead has neither. Reading the terminals takes seconds, so no status line or prompt waits for it."""
    folder = login_folder() if folder is None else folder
    if no_scheduler() or not soft_stop('claude', folder=folder, model=''):
        return
    stamp = state() / folder_name('leads-looked-at', folder)
    if stamp.exists() and now() - stamp.stat().st_mtime < METER_MAX_AGE:
        return
    stamp.touch()
    env = {k: v for k, v in child_env().items() if k not in ('CLAUDE_CONFIG_DIR', 'AGENT_DELEGATED_WORKER', 'AGENT_WORKER_LAUNCH_ID')}
    log = open(state() / 'resume.log', 'a')
    subprocess.Popen([sys.executable, str(HERE), 'save-leads'], stdout=log, stderr=log, start_new_session=True, cwd=str(state()),
                     env=dict(env, **({'CLAUDE_CONFIG_DIR': folder} if folder else {})))


def folder_of(transcript) -> str:
    """The folder a chat last worked in, '' when its record does not say."""
    try:
        with open(transcript, 'rb') as fh:
            fh.seek(max(0, os.path.getsize(transcript) - 1_000_000))
            found = re.findall(rb'"cwd":\s*("(?:[^"\\]|\\.)*")', fh.read())
        return json.loads(found[-1]) if found else ''
    except (OSError, TypeError, ValueError):
        return ''


def cmd_save_leads(_args) -> int:
    """Save every idle lead on this login that has no restart yet, once the login stands at its stop. A working one saves itself: the
    stop notice at its next tool result has it commit first, with a return point of its own."""
    import agent_roles  # noqa: PLC0415
    seats = agent_roles.seats('') or {}
    chats = {}
    for session, row in sorted(((read_json(reading_file(login_folder()), {}) or {}).get('sessions') or {}).items(), key=lambda kv: kv[1].get('at', 0)):
        chats[row.get('terminal')] = (session, row.get('model') or '')   # the newest chat of a terminal is the one in it
    saved = []
    for terminal in sorted({*seats.get('tops', ()), *seats.get('subs', ())} & set(chats)):
        session, model = chats[terminal]
        hit = soft_stop('claude', model=model)
        cwd = folder_of(transcript_for(session, login_folder()))
        working = ((seats.get('terms') or {}).get(terminal) or {}).get('working')
        if hit and not working and os.path.isdir(cwd) and not has_checkpoint(session, 0):   # `resume` moves a saved one to a later reset
            save_checkpoint(make_checkpoint(session=session, runtime='claude', cwd=cwd, resets_at=hit[2], window=hit[0], reason='idle-lead',
                                            next_step=None, terminal=terminal))
            saved.append(terminal)
    if saved:
        arm()
    print('saved a restart for %d lead(s): %s' % (len(saved), ', '.join(saved) or 'each has one or its login has room'))
    return 0


def parse_reset(message: str):
    """Epoch of 'resets 3:45pm' / 'resets Mon 12:00am' in a limit message, else None (local time)."""
    match = re.search(r'resets\s+(?:(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)',
                      message or '', re.I)
    if not match:
        return None
    day, hour, minute, half = match.groups()
    hour = int(hour) % 12 + (12 if half.lower() == 'pm' else 0)
    base = dt.datetime.fromtimestamp(now())
    when = base.replace(hour=hour, minute=int(minute or 0), second=0, microsecond=0)
    if day:
        target = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'].index(day.lower()[:3])
        when += dt.timedelta(days=(target - when.weekday()) % 7)
    if when.timestamp() <= now():
        when += dt.timedelta(days=7 if day else 1)
    return when.timestamp()


def on_stop_failure(payload: dict) -> None:
    if payload.get('error') != 'rate_limit':
        return
    model = session_model(payload.get('session_id') or '')
    hit = soft_stop('claude', model=model)
    windows = counting(claude_windows(), model)
    full = [w['resets_at'] for w in windows.values() if w.get('pct', 0) >= 99 and w['resets_at'] > now()]
    resets = (parse_reset(payload.get('last_assistant_message') or '') or (max(full) if full else None)
              or (hit[2] if hit else None))
    reason = 'hard-limit'
    if not resets:
        resets, reason = now() + THROTTLE_RETRY, 'throttle'
    cwd = payload.get('cwd') or os.getcwd()
    row = make_checkpoint(session=payload.get('session_id'), runtime='claude', cwd=cwd, resets_at=resets,
                          window=hit[0] if hit else reason, reason=reason, next_step='the interrupted turn',
                          terminal=os.environ.get('HC_TERMINAL_ID'))
    row['transcript'] = payload.get('transcript_path') or row['transcript']
    save_checkpoint(row)
    arm()


# ------------------------------------------------------------------ one-shot timer

def python_bin() -> str:
    return '/usr/bin/env'


def plist_text(due: float) -> str:
    when = dt.datetime.fromtimestamp(due + 59 - (due + 59) % 60)   # launchd fires on whole minutes: round up
    log = state() / 'resume.log'
    extra = ''.join('<key>%s</key><string>%s</string>' % (k, os.environ[k]) for k in ('AGENT_QUOTA_DRY_RUN',)
                    if os.environ.get(k))
    keys = ''.join('<key>%s</key><integer>%d</integer>' % (k, v) for k, v in
                   (('Month', when.month), ('Day', when.day), ('Hour', when.hour), ('Minute', when.minute)))
    path = ':'.join([str(Path.home() / '.local/bin'), '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin',
                     '/usr/sbin', '/sbin'])
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array><string>{python_bin()}</string><string>python3</string><string>{HERE}</string><string>resume</string><string>--fanout</string><string>--timer</string></array>
  <key>StartCalendarInterval</key>
  <dict>{keys}</dict>
  <key>RunAtLoad</key><true/>
  <key>AbandonProcessGroup</key><true/>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>{path}</string><key>AGENT_HOME</key><string>{home()}</string>{extra}</dict>
  <key>WorkingDirectory</key><string>{home()}</string>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict>
</plist>
"""


def plist_path() -> Path:
    return Path.home() / 'Library' / 'LaunchAgents' / (LABEL + '.plist')


def no_scheduler() -> bool:
    return os.environ.get('AGENT_QUOTA_NO_SCHEDULER') == '1'


def unit_dir() -> Path:
    return Path(os.environ.get('AGENT_SYSTEMD_USER_DIR') or Path.home() / '.config' / 'systemd' / 'user')


def unit_texts(due: float) -> dict:
    """The Linux timer as files: a `systemd-run` one lives in memory, and a reboot took it while saved chats waited (30 Dec 2026)."""
    stamp = dt.datetime.fromtimestamp(due, dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    path = ':'.join([str(Path.home() / '.local/bin'), '/usr/local/bin', '/usr/bin', '/bin', '/usr/sbin', '/sbin'])
    return {UNIT + '.service': '[Unit]\nDescription=Resume the chats saved at a usage limit\n\n[Service]\nType=oneshot\nKillMode=process\n'
                               'Environment="PATH=%s" "AGENT_HOME=%s"\nExecStart="%s" "%s" resume --timer\n' % (path, home(), sys.executable, HERE),
            UNIT + '.timer': '[Unit]\nDescription=One start after the usage limit resets\n\n[Timer]\nOnCalendar=%s\nAccuracySec=30s\n'
                             'Persistent=true\n\n[Install]\nWantedBy=timers.target\n' % stamp}


def systemctl(*args) -> None:
    subprocess.run(['systemctl', '--user', *args], capture_output=True)


def arm() -> float:
    """Point this machine's one timer at the earliest pending reset (+GRACE). Returns that epoch, or 0."""
    pending = [max(c['resets_at'] + GRACE, c.get('retry_at') or 0) for c in checkpoints()
               if c.get('status') == 'pending' and c.get('machine') == machine()]
    if not pending:
        disarm()
        return 0
    due = max(min(pending), now() + 60)
    timer = {'due': int(due), 'machine': machine(), 'armed_at': int(now()),
             'mechanism': 'launchd one-shot ' + LABEL if sys.platform == 'darwin' else 'systemd user timer ' + UNIT}
    write_json(state() / 'timer.json', timer)
    if no_scheduler():
        return due
    if sys.platform == 'darwin':
        plist_path().parent.mkdir(parents=True, exist_ok=True)
        plist_path().write_text(plist_text(due))
        dom = 'gui/%d' % os.getuid()
        if os.environ.get('XPC_SERVICE_NAME') == LABEL:   # re-arming from inside the job: reload after it exits
            subprocess.Popen(['/bin/sh', '-c', 'sleep 3; launchctl bootout %s/%s; launchctl bootstrap %s %s'
                              % (dom, LABEL, dom, shlex.quote(str(plist_path())))], start_new_session=True)
        else:
            subprocess.run(['launchctl', 'bootout', '%s/%s' % (dom, LABEL)], capture_output=True)
            subprocess.run(['launchctl', 'bootstrap', dom, str(plist_path())], capture_output=True)
    elif shutil.which('systemctl'):
        systemctl('stop', UNIT + '.timer')
        unit_dir().mkdir(parents=True, exist_ok=True)
        for name, text in unit_texts(due).items():
            atomic_file.write_text(unit_dir() / name, text)
        systemctl('daemon-reload')
        systemctl('enable', '--now', UNIT + '.timer')
    return due


def disarm() -> None:
    (state() / 'timer.json').unlink(missing_ok=True)
    if no_scheduler():
        return
    if sys.platform == 'darwin':
        plist_path().unlink(missing_ok=True)
        target = 'gui/%d/%s' % (os.getuid(), LABEL)
        if os.environ.get('XPC_SERVICE_NAME') == LABEL:
            subprocess.Popen(['/bin/sh', '-c', 'sleep 3; launchctl bootout ' + target], start_new_session=True)
        else:
            subprocess.run(['launchctl', 'bootout', target], capture_output=True)
    elif shutil.which('systemctl'):
        systemctl('disable', '--now', UNIT + '.timer')
        for name in (UNIT + '.timer', UNIT + '.service'):
            (unit_dir() / name).unlink(missing_ok=True)
        systemctl('daemon-reload')


# ------------------------------------------------------------------ resume

def resume_prompt(row: dict) -> str:
    git_info = row.get('git') or {}
    return ('[from quota-resume] Resumed after the %s usage limit reset (quota checkpoint %s). Re-read the checkpoint, your living plan%s '
            'and `python3 ~/.agents/bin/obligations.py status`; re-check each PR head and CI with gh instead of '
            'trusting the checkpoint; then continue from the return point: %s. No paid fallback: never buy or turn '
            'on usage credits.' % (row.get('window'), row.get('_path') or row['id'],
                                   ' (%s)' % git_info['plan'] if git_info.get('plan') else '',
                                   row.get('next') or 'the next unfinished plan item'))


def child_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in PAID_ENV}
    env.pop('XPC_SERVICE_NAME', None)
    return env


def hc(*args, timeout=30):
    import herdr
    return herdr.run_process(['hc', *args], capture_output=True, text=True, timeout=timeout, env=child_env())


def live_terminal(row: dict):
    """The agent status hc reports for the row's live terminal ('idle', 'done', 'working', 'blocked', 'unknown'), or
    '' when no agent runs there."""
    if not row.get('terminal') or not shutil.which('hc'):
        return ''
    out = hc('get', row['terminal'], '--json')
    try:
        term = json.loads(out.stdout) if out.returncode == 0 else {}
    except ValueError:
        return ''
    argv = ' '.join((term.get('foreground') or {}).get('argv') or [])
    if term.get('state') != 'live' or not ('claude' in argv or 'codex' in argv):
        return ''
    status = term.get('status')
    return str((status.get('state') if isinstance(status, dict) else status) or 'unknown')


def answered_since(path, since: float) -> bool:
    """True when the model wrote a turn after `since`. The file's own time proves nothing: a notification or a title
    write touches it (23 Dec 2026: a chat with no turn after the reset was recorded as continued)."""
    try:
        with open(path, 'rb') as fh:
            fh.seek(max(0, os.path.getsize(path) - 4_000_000))
            lines = fh.read().splitlines()
    except (OSError, TypeError):
        return False
    for line in reversed(lines):
        try:
            row = json.loads(line)
            at = dt.datetime.fromisoformat(str(row['timestamp']).replace('Z', '+00:00')).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        if at <= since:
            return False
        said = row.get('payload') if isinstance(row.get('payload'), dict) else row.get('message') or {}
        if (row.get('type') == 'assistant' or said.get('role') == 'assistant') and not row.get('isApiErrorMessage'):
            return True
    return False


def resume_command(row: dict) -> list:
    launcher = home() / 'bin' / ('codex-launch.py' if row.get('runtime') == 'codex' else 'claude-launch.py')
    prompt = resume_prompt(row)
    prefix = []
    worker = row.get('worker_environment') or {}
    if worker.get('AGENT_DELEGATED_WORKER') == '1':
        prefix = ['env', 'AGENT_DELEGATED_WORKER=1']
        if isinstance(worker.get('AGENT_WORKER_LAUNCH_ID'), str) and worker['AGENT_WORKER_LAUNCH_ID']:
            prefix += ['AGENT_WORKER_LAUNCH_ID=' + worker['AGENT_WORKER_LAUNCH_ID'],
                       'AGENT_WORKER_BRIEF_SHA256=' + hashlib.sha256(' '.join(prompt.lower().split()).encode()).hexdigest()]
    if row.get('login') and row.get('runtime') != 'codex':
        import boundaries  # noqa: PLC0415
        drop = [arg for name in boundaries.KEY_ENV['claude'] for arg in ('-u', name)]
        prefix = ['env', *drop, 'CLAUDE_CONFIG_DIR=' + row['login'], *prefix[1:]]
    if row.get('runtime') == 'codex':
        return [*prefix, str(launcher), 'resume', *( [row['session']] if row.get('session') else ['--last']), prompt]
    return [*prefix, str(launcher), *(['--resume', row['session']] if row.get('session') else ['--continue']), prompt]


def resume_one(row: dict, dry: bool) -> str:
    import herdr_update
    with herdr_update.launch_admission() as allowed:
        if not allowed:
            return 'pending admission'
        return resume_admitted(row, dry)


def machine_started() -> float:
    """When this machine started; unknown counts as just now, so a saved lead is started again rather than lost."""
    try:
        if sys.platform == 'darwin':
            text = subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.boottime'], capture_output=True, text=True, timeout=5).stdout
        else:
            text = Path('/proc/stat').read_text()
        return float(re.search(r'(?m)(?:^btime |\bsec = )(\d+)', text)[1])
    except (OSError, TypeError, subprocess.SubprocessError):
        return now()


def closed_since(row: dict) -> str:
    """For the restart kept for an idle lead: 'closed' when its terminal went while the machine stayed up, so somebody closed it;
    'unread' when the terminals cannot be read; '' when it is there, or the machine restarted in between."""
    if row.get('reason') != 'idle-lead' or machine_started() > row['created_at']:
        return ''
    import agent_roles  # noqa: PLC0415
    terminals = (agent_roles.seats('') or {}).get('terms')
    return 'unread' if not terminals else '' if (terminals.get(row['terminal']) or {}).get('live') else 'closed'


def holds_terminal(row: dict) -> int:
    """2 for a lead, 1 for a worker with a launch of its own, 0 for a helper one of them ran inside its terminal."""
    worker = row.get('worker_environment')
    return 2 if not worker else 1 if worker.get('AGENT_WORKER_LAUNCH_ID') else 0


def one_per_terminal() -> None:
    """A cleared terminal holds a newer chat: the older saved ones hand it their return point, and one prompt goes out. A helper that
    saved itself in the terminal of a lead or a worker never stands in for it."""
    newest = {}
    for row in sorted(checkpoints(), key=lambda r: (holds_terminal(r), r.get('created_at', 0))):
        if row.get('status') != 'pending' or row.get('machine') != machine() or not row.get('terminal'):
            continue
        seat = (row['terminal'], row.get('runtime'))
        old, newest[seat] = newest.get(seat), row
        if old:
            save_checkpoint(dict(old, status='replaced', outcome='another chat goes on in terminal %s' % row['terminal']))
            if old.get('next') and not row.get('next') and holds_terminal(old) == holds_terminal(row):
                row['next'] = old['next']
                save_checkpoint(row)


def resume_admitted(row: dict, dry: bool) -> str:
    gone = closed_since(row)
    if gone:
        return 'not started again: its terminal was closed after it was saved' if gone == 'closed' else 'pending: the terminals are unread'
    transcript = row.get('transcript')
    status, answered = live_terminal(row), answered_since(transcript, row['resets_at'])
    if answered and status in ('', 'working'):
        return 'continued natively'
    if status in ('working', 'blocked'):
        return 'pending: terminal %s is %s' % (row['terminal'], status)
    if status:  # a finished chat reports `done`, never `idle`, so `--if idle` sent nothing (23 Dec 2026, three workers)
        if not dry and hc('send', row['terminal'], resume_prompt(row)).returncode != 0:
            return 'pending: terminal %s refused the prompt' % row['terminal']
        return 'sent resume prompt to %s' % row['terminal']
    command = resume_command(row)
    if shutil.which('hc') and not no_scheduler():
        if not dry:
            hc('run', '--bg', '--keep', '--outlive-parent', '--no-parent', '--cwd', row['cwd'],
               '--name', 'resume-' + row['id'][:8].lower(), '--', *command, timeout=60)
        return 'restarted in a new Herdr terminal'
    if not dry and not no_scheduler():
        log = open(state() / 'resume.log', 'a')
        subprocess.Popen(command, cwd=row['cwd'], stdout=log, stderr=log, start_new_session=True, env=child_env())
    return 'restarted detached'


def fanout(dry: bool) -> list:
    if no_scheduler() or not shutil.which('hc'):
        return []
    out = hc('machine', 'ls', '--json')
    try:
        machines = [m['name'] for m in json.loads(out.stdout).get('machines', []) if m.get('state') == 'connected']
    except (ValueError, AttributeError):
        return ['fan-out: hc machine ls unreadable']
    import machine_allocator
    lines, out_of_bounds = [], machine_allocator.left_alone()
    for name in machines:
        if name in out_of_bounds:
            lines.append('%s: %s, not reached' % (name, out_of_bounds[name]))
            continue
        cmd = ['python3', '.agents/bin/quota_resume.py', 'resume', '--summary'] + (['--dry-run'] if dry else [])
        try:
            res = hc('exec', '--on', name, '--', *cmd, timeout=120)
            lines.append('%s: %s' % (name, (res.stdout.strip().splitlines() or ['no output'])[-1]))
        except subprocess.TimeoutExpired:
            lines.append('%s: unreachable (timeout)' % name)
    return lines


def cmd_resume(args) -> int:
    args.dry_run = args.dry_run or os.environ.get('AGENT_QUOTA_DRY_RUN') == '1'
    lock = open(state() / 'resume.lock', 'w')
    fcntl.flock(lock, fcntl.LOCK_EX)
    if not no_scheduler():                 # decide on fresh meters, not the reading from before the reset
        logins = {r['login'] for r in checkpoints() if r.get('status') == 'pending' and r.get('login')}
        for reader, login in [(read_claude_meter, f) for f in ['', *sorted(logins)]] + [(read_codex_meter, None)]:
            try:
                reader(*([] if login is None else [login]))
            except Exception:  # noqa: BLE001
                pass
    timer = read_json(state() / 'timer.json', {}) or {}
    if args.timer and timer.get('due') and now() < timer['due'] - 60:
        print('%s: timer started early (login); waiting for %s' % (machine(), clock(timer['due'])))
        return 0
    done, waiting = [], []
    if not args.dry_run:
        one_per_terminal()
    for row in checkpoints():
        if row.get('status') != 'pending' or row.get('machine') != machine():
            continue
        if max(row['resets_at'] + GRACE, row.get('retry_at') or 0) > now():
            waiting.append(row)
            continue
        still = soft_stop(row.get('runtime') or 'claude', folder=row.get('login') or '', model=session_model(row.get('session') or ''))
        if still and still[2] > row['resets_at']:       # e.g. the 5h window reset but the weekly one did not
            row['resets_at'], row['window'] = still[2], still[0]
            if not args.dry_run:
                save_checkpoint(row)
            waiting.append(row)
            continue
        refusal = row.get('runtime') == 'codex' and codex_start_refusal()   # a prompt to a chat that is still open passes no launcher
        outcome = 'pending: ' + refusal if refusal else resume_one(row, args.dry_run)
        if outcome.startswith('pending'):  # nothing was delivered: the checkpoint stays open and is tried again
            row.update(outcome=outcome, retry_at=int(now()) + RETRY)
            if not args.dry_run:
                save_checkpoint(row)
            waiting.append(row)
            continue
        where = (row.get('git') or {}).get('branch') or row['cwd']
        done.append('%s %s from %s (%s)' % (row['id'][:8], outcome, where, row.get('next') or 'plan'))
        if not args.dry_run:
            row.update(status='closed' if outcome.startswith('not started') else 'resumed', resumed_at=int(now()), outcome=outcome)
            save_checkpoint(row)
    line = '%s: %s' % (machine(), '; '.join(done) if done else 'nothing due')
    if waiting:
        line += '; %d waiting for %s' % (len(waiting), clock(min(max(r['resets_at'] + GRACE, r.get('retry_at') or 0) for r in waiting)))
    lines = [line] + (fanout(args.dry_run) if args.fanout else [])
    if args.dry_run:
        lines[0] += ' (dry run)'
        if args.timer:              # a dry-run timer still removes itself, so a rehearsal leaves nothing behind
            disarm()
    else:
        arm()
        rebalance()
    with open(state() / 'resume-log.jsonl', 'a') as fh:
        fh.write(json.dumps({'at': int(now()), 'lines': lines, 'seen': args.dry_run and not args.timer}) + '\n')
    print('\n'.join(lines[-1:] if args.summary else lines))
    return 0


# ------------------------------------------------------------------ hooks

def deny(reason: str) -> dict:
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                   'permissionDecisionReason': reason}}


def context(event: str, text: str) -> dict:
    return {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': text}}


def is_orchestrator(payload: dict) -> bool:
    """The orchestrator mark bin/agent_roles.py keeps (one owner of that rule)."""
    try:
        import importlib.util  # noqa: PLC0415
        spec = importlib.util.spec_from_file_location('_fwg', str(HERE.parent.parent / 'bin' / 'agent_roles.py'))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return bool(mod.is_orchestrator(payload))
    except Exception:  # noqa: BLE001
        return False


SWITCH_REMIND_S = 30 * 60


def switch_due(pending) -> bool:
    """A pending switch shows at once, then every half hour until `subscription_switch.py migrate` removes it. An
    unreadable memory of the last time counts as never shown."""
    shown = read_json(state() / 'switch-shown.json', {})
    try:
        return shown['switch'] != pending or not 0 <= now() - shown['at'] < SWITCH_REMIND_S
    except (KeyError, TypeError):
        return True


def switch_wanted() -> bool:
    """False while Simon's local subscription list turns these orders off; a list nobody can read turns nothing off."""
    try:
        import subscription_balance  # noqa: PLC0415 - imports this module back
        return subscription_balance.switch_orders()
    except Exception:  # noqa: BLE001 - a reminder never stops a prompt
        return True


def switch_text(provider: str) -> str:
    return ('SUBSCRIPTION SWITCH PENDING to %s (bin/subscription_balance.py flipped every machine\'s worker order). '
            'Run it now in the background: `python3 ~/.agents/bin/subscription_switch.py migrate --to %s '
            '--include-orchestrator`. It checkpoints every running agent on every machine at once, relaunches them '
            'one at a time on %s from their resume notes, and closes each old one only after its successor confirms. '
            'Hand Simon one line per machine when it finishes.' % (provider, provider, provider))


def stop_text(hit, runtime: str) -> str:
    return ('QUOTA SOFT STOP: %s at %d%% (threshold %d%%), resets %s. Near the limit, save your place first and start only '
            'what will finish or can resume. Never buy credits. Your place: commit, the return point in the living plan, and '
            '`python3 ~/.agents/bin/quota_resume.py checkpoint --next "<first action after the reset>"`, which resumes this '
            'session by itself after the reset. New agents, workers and builds wait until then (references/usage-limits.md).'
            % (window_label(hit[0]), round(hit[1]), threshold(runtime), clock(hit[2])))


def has_checkpoint(session, resets_at, own: bool = False) -> bool:
    """`own`: one the chat wrote itself, not the restart `save-leads` kept for it while it was idle."""
    return any(c.get('session') == session and c.get('status') == 'pending' and c.get('resets_at', 0) >= resets_at
               and not (own and c.get('reason') == 'idle-lead') for c in checkpoints())


def unseen_report() -> str:
    path = state() / 'resume-log.jsonl'
    try:
        rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    except (OSError, ValueError):
        return ''
    fresh = [r for r in rows if not r.get('seen') and any('nothing due' not in line for line in r['lines'])]
    if not fresh:
        return ''
    for r in rows:
        r['seen'] = True
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows))
    return 'Quota resume (hand back one line per machine):\n' + '\n'.join(fresh[-1]['lines'])


def current_notice(ready):
    """Extract a deferred notice only while its original quota window remains active."""
    if not ready:
        return ''
    try:
        messages = json.loads(ready)['hookSpecificOutput']['additionalContext'].split('\n\n')
        for message in reversed(messages):
            expires, text = message.split('\n', 1)
            if float(expires) > now():
                return text
        return ''
    except (KeyError, TypeError, ValueError):
        return ''


def post_notice(payload):
    """Deliver any pending notice; schedule work only when the cached meters need attention."""
    from prompt_hook import deferred_context, take_ready
    identity = {key: payload.get(key) for key in ('session_id', 'cwd', 'hook_event_name')}
    runtime = runtime_of()
    folder = state()
    login = login_folder()
    reading = read_json(folder / 'codex-reading.json' if runtime == 'codex' else reading_file(login), {}) or {}
    cutoff = now() - METER_MAX_AGE
    try:
        stamp = folder / folder_name('meters-read-at', login)
        fresh = stamp.stat().st_mtime > cutoff and reading.get('read_at', 0) > cutoff
    except FileNotFoundError:
        fresh = False
    windows = reading.get('windows') or {}
    if fresh and any(w.get('resets_at', 0) > now() for w in windows.values()):
        hit = soft_stop(runtime, windows, model=session_model(payload.get('session_id') or ''))
        if not hit or notice_marker(payload.get('session_id') or '', hit[2], hit[0]).exists():
            return current_notice(take_ready('quota-post', identity))
    return current_notice(deferred_context('quota-post', identity, [sys.executable, str(HERE), 'post-notice']))


def notice_marker(session, reset, window=''):
    """One file per notice. A limit of one model has its own: it often resets with the shared week, whose notice must still come."""
    name = '%s-%d' % (re.sub(r'[^A-Za-z0-9_-]', '_', session), reset)
    return state() / 'noticed' / (name + ('-' + re.sub(r'\W', '_', window) if limit_model(window) else ''))


def cmd_hook(_args) -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    event = payload.get('hook_event_name')
    changed = ''
    if event in ('SessionStart', 'PostToolUse') and getattr(_args, 'cmd', None) != 'post-notice':
        import rules_reread  # a landed config change reaches a running session here, once
        changed = rules_reread.event(payload)
    if event == 'StopFailure':
        on_stop_failure(payload)
        return 0
    if event == 'SessionStart':
        notes = [unseen_report()]
        mine = [c for c in checkpoints() if c.get('session') == payload.get('session_id') and c.get('status') == 'resumed'
                and now() - c.get('resumed_at', 0) < 3600]
        if mine:
            notes.append(resume_prompt(mine[-1]))
        text = '\n'.join(n for n in notes if n)
        if text:
            print(json.dumps(context(event, text)))
        return 0
    if event == 'PostToolUse' and getattr(_args, 'cmd', None) != 'post-notice':
        notice = '\n\n'.join(filter(None, [changed, post_notice(payload)]))
        if notice:
            print(json.dumps(context(event, notice)))
        return 0
    if event in ('UserPromptSubmit', 'SessionStart', 'PostToolUse'):
        refresh_meters_in_background()
    if event in ('UserPromptSubmit', 'SessionStart'):
        rebalance()
        pending = read_json(state() / 'switch-pending.json')
        if pending and switch_due(pending) and is_orchestrator(payload) and switch_wanted():
            print(json.dumps(context(event, switch_text(pending['to']))))
            write_json(state() / 'switch-shown.json', {'switch': pending, 'at': now()})
            return 0
    runtime = runtime_of()
    if event == 'UserPromptSubmit' and runtime == 'claude':
        try:
            warning = is_orchestrator(payload) and login_warning()
        except Exception:  # noqa: BLE001 - a warning never stops a prompt
            warning = ''
        if warning:
            print(json.dumps(context(event, warning)))
            return 0
    if event == 'PreToolUse':
        tool = payload.get('tool_name')
        command = (payload.get('tool_input') or {}).get('command') or ''
        credit = tool == 'Bash' and CODEX_RUN.search(command)
        if not (credit or tool in ('Agent', 'Task')
                or tool == 'Bash' and HEAVY.search(METER_READ.sub(' ', command)) and 'quota_resume.py' not in command):
            return 0
        windows = None
        named = launched_models(tool, payload.get('tool_input') or {})
        if credit:
            windows = codex_windows()
            windows = {k: w for k, w in windows.items() if not named or not limit_model(k) or any(limit_model(k) in m for m in named)}
            codex = [w['pct'] for w in windows.values() if w.get('resets_at', 0) > now()]
            if not codex:
                print(json.dumps(deny(CODEX_UNREAD)))
                return 0
            if max(codex) >= CREDIT_GUARD:
                print(json.dumps(deny('Codex is at %d%% of its included limit; past it Codex draws paid credits '
                                      '(rules/spend-approval.md). Wait for its reset.' % round(max(codex)))))
                return 0
        hits = [(r, soft_stop(r, windows if r == 'codex' else None, model=m))
                for r in sorted(spent_runtimes(runtime, tool, command))
                for m in (named or [session_model(payload.get('session_id') or '')])]
        spent, hit = next((h for h in hits if h[1]), ('', None))
        if hit:
            print(json.dumps(deny(stop_text(hit, spent) + ' Denied: this launches new heavy work.')))
        return 0
    session = payload.get('session_id') or ''
    hit = soft_stop(runtime, model=session_model(session))
    if not hit:
        return 0
    if event == 'UserPromptSubmit':
        print(json.dumps(context(event, stop_text(hit, runtime))))
        return 0
    if event == 'PostToolUse' and not has_checkpoint(session, hit[2], own=True):
        marker = notice_marker(session, hit[2], hit[0])
        if not marker.exists():
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(str(int(now())))
            notice = f'{hit[2]}\n{stop_text(hit, runtime)}'
            print(json.dumps(context(event, notice)))
    return 0


# ------------------------------------------------------------------ status

def cmd_status(_args) -> int:
    for runtime in ('claude', 'codex'):
        wins = claude_windows() if runtime == 'claude' else codex_windows()
        shown = ', '.join('%s %d%% resets %s' % (window_label(k), round(v['pct']), clock(v['resets_at']))
                          for k, v in wins.items()) or 'no reading'
        print('%s: %s%s' % (runtime, shown, ' [SOFT STOP]' if soft_stop(runtime) else ''))
    timer = read_json(state() / 'timer.json')
    print('timer: %s' % ('%s at %s' % (timer['mechanism'], clock(timer['due'])) if timer else 'not armed'))
    for row in checkpoints():
        print('checkpoint %s %s %s %s resets %s next: %s' % (row['id'][:8], row.get('status'), row.get('machine'),
              row.get('runtime'), clock(row['resets_at']), row.get('next') or '-'))
    return 0


def cmd_report(_args) -> int:
    path = state() / 'resume-log.jsonl'
    rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []
    print('\n'.join(rows[-1]['lines']) if rows else 'no resume yet')
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('statusline').set_defaults(fn=cmd_statusline)
    sub.add_parser('hook').set_defaults(fn=cmd_hook)
    sub.add_parser('post-notice').set_defaults(fn=cmd_hook)
    sub.add_parser('credit-hook').set_defaults(fn=cmd_credit_hook)
    p = sub.add_parser('checkpoint')
    p.add_argument('--next')
    p.add_argument('--session')
    p.add_argument('--runtime', choices=('claude', 'codex'))
    p.add_argument('--resets-at', type=float)
    p.add_argument('--cwd')
    p.add_argument('--allow-dirty', action='store_true')
    p.set_defaults(fn=cmd_checkpoint)
    sub.add_parser('arm').set_defaults(fn=lambda a: print('armed for %s' % clock(arm())) or 0)
    sub.add_parser('save-leads').set_defaults(fn=cmd_save_leads)
    sub.add_parser('disarm').set_defaults(fn=lambda a: disarm() or 0)
    p = sub.add_parser('resume')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--fanout', action='store_true')
    p.add_argument('--timer', action='store_true')
    p.add_argument('--summary', action='store_true')
    p.set_defaults(fn=cmd_resume)
    p = sub.add_parser('stop-at', help='the limit Simon typed for one plan, until its week resets')
    p.add_argument('pct', type=float)
    p.add_argument('--runtime', choices=('claude', 'codex'), help="default: this chat's")
    p.add_argument('--account', help='the plan by its address, default the one signed in here')
    p.add_argument('--organization', help='when that address has two plans')
    p.add_argument('--hours', type=float, help='only when he named a time')
    p.add_argument('--words', required=True, help='what he typed')
    p.set_defaults(fn=cmd_stop_at)
    sub.add_parser('status').set_defaults(fn=cmd_status)
    sub.add_parser('read').set_defaults(fn=cmd_read)
    sub.add_parser('report').set_defaults(fn=cmd_report)
    args = parser.parse_args(argv)
    if args.cmd in ('hook', 'post-notice', 'credit-hook', 'statusline'):
        try:
            return args.fn(args)
        except Exception:  # noqa: BLE001 - a hook must never break the session
            return 0
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
