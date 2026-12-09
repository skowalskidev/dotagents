#!/usr/bin/env python3
"""Place agent tasks across machines: hard filters first, then capacity-weighted, load-aware scoring.

The registry of machines is LOCAL DATA outside this public repo: `machineRegistry` in
identity.local.json, default ~/.config/agents/machines.json (mode 600). Each machine:

  {"name": "mac", "local": true, "herdr": null, "ssh": null, "boundary": "personal",
   "subscriptions": [{"agent": "claude", "boundary": "work"}, {"agent": "codex", "boundary": "personal"}],
   "runs": null, "audit": {...host_platform --audit-json...}, "audited_at": "2026-12-01T10:00:00Z"}

Commands (all read-only on the machines; only the registry and the timing log are written):
  register --name N [--local | --ssh ALIAS] [--herdr NAME] --boundary work|personal|shared
           [--sub claude:work ...] [--runs work,personal] [--cpu-budget 0.5]
  audit [--name N]            capability audit (platform + hardware) into the registry
  status [--json]             live load of every machine, busy or free, slots
  place --boundary B [--kind general|ios|android] [--stage all|code|native] [--size small|big] [--agent claude|codex]
        [--prefer MACHINE] [--priority high|normal|low] [--measure] [--count N] [--json]  THE entry point for every caller (skills, orchestrators): which
                              machine(s) take the task, with the reason for every refused or busy
                              machine; exit 3 = refused, 75 = all busy
  release --label L           end the priority hold of a finished high or low task
  park --label L --state paused|queued [--priority P] [--machine M] [--worker ADDR]
                              record a paused or queued heavy task for `fill`
  unpark --label L            drop it (finished, cancelled, resumed by hand)
                              park also takes --brief, --owner and --where mac|any: the same rows are the one work
                              queue bin/work_queue.py pops when a worker finishes (next, report, check)
  fill [--json] [--dry-run]   at every orchestrator turn boundary: at most one parked task per machine to resume or
                              place, highest priority first, only on a machine free with fill_reserve_slots to spare
                              on two reads fill_window_min_s apart (hysteresis); exit 1 when none
  record --mode whole|split --seconds S --load-per-core L --os OS [--kind K]
  recommend [--kind K]        whole-task-per-machine or split, from clean measured runs
  cpu-slice [--apply]         this machine's user-slice CPUQuota from its cpu_budget (burstable VPS credits)

Rules, in order (references/parallelization.md § Place tasks across machines):
1. Hard filters: reachable; platform capability (ios needs ios-simulator, android needs
   android-emulator); boundary (a personal task runs only on personal or shared machines, a work task
   on work, shared or personal machines unless `runs` narrows it); subscription (the machine holds a
   login of the task's agent whose boundary equals the task's: billing never crosses).
2. Busy: load per core at or over BUSY_LOAD_PER_CORE[os], CPU steal over BUSY_STEAL_PERCENT, or
   available RAM under SLOT_RAM_GIB. A busy machine takes no new task. A machine with a provider CPU budget
   (`cpu_budget`) takes nothing once its 15-minute load per core reaches the budget (budget_reason).
3. Score = the smaller of the CPU free share (1 - load_per_core / busy line) and the RAM free share
   (available / total, CPU only on macOS) (Kubernetes LeastAllocated: the least relatively loaded
   machine wins), ties to the stronger machine. Each placement adds its expected
   load (SLOT_CORES / cores), so a 16-core machine absorbs 4x the placements of a 4-core one before
   their free shares meet. Strength comes from HARDWARE (cores and RAM, equal weights, the
   NodeResourcesFit default), never from how slow the machine is right now.
4. Big tasks go to a strong machine (strength >= STRONG_STRENGTH). A weak machine gets a big task only
   when every strong eligible machine is busy, and the answer says so.
5. --count N places one at a time, adding each placement's expected load before the next, so N tasks
   spread in proportion to capacity. Each placement is reserved for RESERVE_MINUTES under a file lock,
   so two concurrent `place` calls never claim the same last slot (--dry-run reserves nothing).
6. Each placement names the login to start the agent with (agent + boundary), so billing matches.
7. Default placement: the always-on worker takes every task or stage this filter lets it run, not only on a
   pause; the orchestrator keeps Mac-only stages and work Simon drives. Overflow waits in the remote
   machine's own queue (references/parallelization.md § Place tasks across machines). worker_launch.py
   re-checks the login boundary live on the chosen machine before it starts the session.
"""
import argparse
import datetime
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host_platform  # noqa: E402

BUSY = 75
REFUSED = 3
# One agent session running a test suite uses about 2 cores and 4 GiB. Evidence (2026-12-01): a
# 4-core 16 GiB Linux server ran 3 full web vitest suites at once with one 5 s test timeout, so
# 2 concurrent sessions is its clean ceiling = cores / 2 = ram / 8 rounded down, floor 1.
SLOT_CORES = 1  # expected CPU per placed agent session: the server ran ~11 claude sessions at 92-98% idle on 4 cores (2026-12-02)
SLOT_RAM_GIB = 4
# macOS counts I/O-blocked threads in its load average (bin/local-capacity.py LOAD_PER_CORE = 1.5);
# Linux load tracks runnable work, so 1.0 per core already means a full machine.
BUSY_LOAD_PER_CORE = {'macos': 1.5, 'linux': 1.0}
BUSY_STEAL_PERCENT = 15  # the same line the server benchmark used for "refund the VPS"
# A provider CPU-credit budget: `cpu_budget` on a registry entry is the share of the machine's vCPUs it may use
# SUSTAINED (0..1). A burstable VPS earns credits under a baseline and is throttled to a floor once they run out
# (Hostinger KVM 2-8: earns under 60% of allocated CPU, a full balance is ~3 h at 100%, throttled to 30%;
# https://www.hostinger.com/support/how-cpu-credits-work-on-hostinger-vps/). The box enforces the same number as a
# systemd CPUQuota on its user slice (cmd_cpu_slice); the allocator stops placing there once the 15-minute load per
# core reaches it, or once steal shows a throttle in force. Evidence (2026-12-07): ~85% for 5 h, then steal ~60% and
# usable CPU ~28% from 22:30 to 03:30. This overrides "max out the server" for a budgeted machine only.
CPU_BUDGET_SLICE = 'user-%d.slice'
# The orchestrator takes Linux-capable work only while its load is under its core count (Simon 2026-12-08: "my
# MacBook is getting tapped out ... push as much as you can to the remote server"; evidence: the Mac at load 524 on
# 8 cores while web stacks and merge-prep runs sat on it). Past it, such work waits for a worker; work only the Mac
# can run (iOS simulator, the test browser session, a local Docker or Stripe stack, the Mac's logins: no worker
# passes the hard filters) still lands there under its own lease.
ORCHESTRATOR_MAX_LOAD_PER_CORE = 1.0
STRONG_STRENGTH = 0.5   # at least half the strongest eligible machine's cores-and-RAM score
KINDS = {'general': None, 'ios': 'ios-simulator', 'android': 'android-emulator', 'web-e2e': 'headless-browser'}
# A need the orchestrator can answer as a one-off read never pins a task to it: the worker runs the task and asks
# through the one request channel (bin/data_broker.py DATA REQUEST), read-only, inside every existing gate.
# Only a READ is brokered: connector:<capability>.read, login:<cli>:read, browser-session:read. A plain login:<cli> or
# browser-session (the task must act with it: push, open a PR, click) and every capability need stay hard filters.


def brokerable(need):
    return ((need.startswith('connector:') and need.endswith('.read'))
            or (need.startswith(('login:', 'browser-session')) and need.endswith(':read')))
AUDIT_MAX_AGE_S = 24 * 3600  # re-audit a machine at least daily; a stale audit_version re-audits after STALE_RETRY_S
STALE_RETRY_S = 3600
# Seed for recommend before 3 clean runs of each mode exist; MEASURED 2026-12-01, see
# references/parallelization.md § Split or whole: the seed measurement.
SEED_DEFAULT = 'whole'
MIN_SAMPLES = 3


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def agents_home():
    return Path(os.environ.get('AGENT_HOME', str(Path.home() / '.agents')))


def registry_path():
    if os.environ.get('AGENT_MACHINE_REGISTRY'):
        return Path(os.environ['AGENT_MACHINE_REGISTRY'])
    identity = Path(os.environ.get('AGENT_IDENTITY_FILE', str(agents_home() / 'identity.local.json')))
    try:
        value = json.loads(identity.read_text()).get('machineRegistry')
    except (OSError, ValueError):
        value = None
    return Path(os.path.expanduser(value or '~/.config/agents/machines.json'))


RESERVE_MINUTES = 10  # a just-started session shows in the 1-minute load average within this
# How long a high or low placement stays visible to later placements (the load charge still ends at RESERVE_MINUTES):
# long enough to cover a typical agent task; `release --label` ends it when the task finishes earlier.
PRIORITY_HOLD_MINUTES = 120
PRIORITIES = ('high', 'normal', 'low')
# Priority at dispatch (references/parallelization.md § Place tasks across machines, the classification table).
# `place` takes --priority from the orchestrator's judgement; with none it reads the --label against these words.
HIGH_WORDS = ('p0', 'p1', 'urgent', 'tonight', 'asap', 'blocking', 'blocks merge', 'hotfix', 'incident')
LOW_WORDS = ('sre', 'upkeep', 'maintenance', 'bot', 'cleanup', 'backlog', 'config learning', 'config-learning',
             'nightly', 'reaper', 'green pr', 'already green', 'verify green', 'recheck', 'housekeeping')


def classify_priority(label):
    """(priority, reason) from a task label when the caller passed no --priority: high words win, then low words,
    else normal. A word matches on whole-word boundaries, so 'bot' never matches 'robot'."""
    import re
    text = (label or '').lower()
    for level, words in (('high', HIGH_WORDS), ('low', LOW_WORDS)):
        hit = next((w for w in words if re.search(r'(?<![a-z0-9])%s(?![a-z0-9])' % re.escape(w), text)), None)
        if hit:
            return level, 'label names "%s"' % hit
    return 'normal', 'no priority word in the label' if text else 'no label and no --priority'


def reservations_path():
    return registry_path().with_name('reservations.json')


def _rows(now_ts):
    """Every live reservation row: its load charge unexpired, or its priority hold (high or low work) still on."""
    try:
        rows = json.loads(reservations_path().read_text())
    except (OSError, ValueError):
        return []
    return [r for r in rows if max(r.get('expires', 0), r.get('hold', 0)) > now_ts]


def _reserved(now_ts):
    """Rows whose load charge is unexpired (RESERVE_MINUTES): these are added to the live load."""
    return [r for r in _rows(now_ts) if r.get('expires', 0) > now_ts]


def _held(now_ts):
    """Rows of high or low work placed within PRIORITY_HOLD_MINUTES and not released: where each priority runs.
    place() reads them so low work yields to high work and never takes the fast machine while high work waits."""
    return [r for r in _rows(now_ts) if r.get('hold', 0) > now_ts]


def apply_reservations(data, loads, now_ts):
    """Add each unexpired placement's expected load, so two `place` calls never claim one slot."""
    for row in _reserved(now_ts):
        load = loads.get(row['name'])
        try:
            hw = find(data, row['name'])['audit']['hardware']
        except (SystemExit, KeyError, TypeError):
            continue
        if load:
            charge(load, hw)


def charge(load, hw):
    """Book one placed session's expected use on a live reading: SLOT_CORES of CPU (load per core up, idle down)
    and SLOT_RAM_GIB of memory, so the next decision sees it before the probe does."""
    load['load_per_core'] = round(load['load_per_core'] + SLOT_CORES / hw['cores'], 3)
    if load.get('cpu_idle_percent') is not None:
        load['cpu_idle_percent'] = round(max(0.0, load['cpu_idle_percent'] - 100.0 * SLOT_CORES / hw['cores']), 1)
    if load.get('mem_available_gib') is not None:
        load['mem_available_gib'] = round(load['mem_available_gib'] - SLOT_RAM_GIB, 1)


def reserve(placements, now_ts, task=None, label=None):
    path = reservations_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    hold = {}
    if task and task.get('priority') in ('high', 'low'):
        hold = {'hold': now_ts + PRIORITY_HOLD_MINUTES * 60}
    rows = _rows(now_ts) + [dict({'name': p['name'], 'expires': now_ts + RESERVE_MINUTES * 60,
                                  'task': task, 'label': label}, **hold) for p in placements]
    _write_rows(path, rows)


def _write_rows(path, rows):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(rows))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def timing_path():
    return Path(os.environ.get('AGENT_ALLOCATOR_TIMINGS',
                               os.path.expanduser('~/.local/state/agents/split-timings.jsonl')))


def read_registry():
    try:
        return json.loads(registry_path().read_text())
    except FileNotFoundError:
        return {'machines': []}


def write_registry(data):
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n')
    os.chmod(tmp, 0o600)
    tmp.replace(path)


# Each machine's role lives in this registry (one untracked 0600 file per machine, like chezmoi's machine data):
# exactly one `orchestrator` (the machine the orchestrator skill runs on and dispatches from) and any number of
# `worker`s that take dispatch. Ansible keeps roles as inventory groups; Kubernetes renamed master to
# control-plane (KEP 2067), so the names here are orchestrator and worker, never master or slave.
ROLES = ('orchestrator', 'worker')


def validate_roles(data):
    """'' when every machine has a known role and exactly one is the orchestrator, else the problem."""
    machines = data.get('machines', [])
    if not machines:
        return ''
    unknown = [m['name'] for m in machines if m.get('role') not in ROLES]
    if unknown:
        return 'no role (orchestrator or worker) for: ' + ', '.join(unknown)
    leads = [m['name'] for m in machines if m.get('role') == 'orchestrator']
    if len(leads) != 1:
        return 'exactly one orchestrator is allowed; found %d (%s)' % (len(leads), ', '.join(leads) or 'none')
    return ''


def this_role(data=None):
    """This machine's role: its `local` registry entry's, or '' when it is not registered here."""
    data = data or read_registry()
    return next((m.get('role', '') for m in data.get('machines', []) if m.get('local')), '')


def find(data, name):
    for machine in data['machines']:
        if machine['name'] == name:
            return machine
    raise SystemExit('unknown machine %r; register it first' % name)


# ---------- probes: local import, remote over ssh, fixtures in tests ----------

def _fixture(machine, key):
    path = os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE')
    if not path:
        return None, False
    entry = json.loads(Path(path).read_text()).get(machine['name'], {})
    return entry.get(key), True


def _remote(machine, flag):
    try:
        out = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6', machine['ssh'],
                              'python3 ~/.agents/bin/host_platform.py ' + flag],
                             capture_output=True, text=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    try:
        return json.loads(out.stdout)
    except ValueError:
        return None


def herdr_machines(run=subprocess.run):
    """Herdr's own machine list (`hc machine ls --json`): [{name, host, ...}], or None when Herdr cannot answer.
    AGENT_ALLOCATOR_HERDR_FIXTURE (a JSON file of that list) replaces it in tests."""
    fixture = os.environ.get('AGENT_ALLOCATOR_HERDR_FIXTURE')
    if fixture:
        return json.loads(Path(fixture).read_text())
    try:
        out = run(['hc', 'machine', 'ls', '--json'], capture_output=True, text=True, timeout=15)
        return json.loads(out.stdout or '').get('machines') if out.returncode == 0 else None
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return None


def herdr_name(machine, listing):
    """(name, problem): the name Herdr knows this machine by, and why the registry's `herdr` is wrong (or None).
    Herdr's name wins; a registry name missing from Herdr resolves through the ssh host when exactly one Herdr
    machine has it (the fix for a box registered as its ssh alias while Herdr named it otherwise, so every
    `worker_launch --on` failed machine_unknown). The local machine and an unreadable listing resolve to itself."""
    want = machine.get('herdr')
    if machine.get('local') or listing is None:
        return want, None
    names = [m.get('name') for m in listing]
    if want in names:
        return want, None
    keys = {k for k in (want, machine.get('ssh'), machine.get('name')) if k}
    hits = [m.get('name') for m in listing if m.get('host') in keys]
    if len(hits) == 1:
        return hits[0], 'herdr name %s is not in Herdr\'s machine list; Herdr calls host %s %s' % (
            want, machine.get('ssh') or want, hits[0])
    return want, 'herdr name %s is not in Herdr\'s machine list (%s); run hc machine ls and register --herdr <name>' % (
        want, ', '.join(n for n in names if n) or 'empty')


def sync_herdr_names(data, listing=None):
    """Correct each registry `herdr` name to the one Herdr knows (one unique host match); return the problem lines.
    Runs at status, place and register, so a renamed or mis-registered Herdr machine never fails a dispatch."""
    listing = herdr_machines() if listing is None else listing
    lines, changed = [], False
    for machine in data.get('machines', []):
        name, problem = herdr_name(machine, listing)
        if not problem:
            continue
        if name != machine.get('herdr'):
            machine['herdr'], changed = name, True
            lines.append('%s: %s; registry corrected' % (machine['name'], problem))
        else:
            lines.append('%s: %s' % (machine['name'], problem))
    if changed:
        write_registry(data)
    return lines


def probe_audit(machine):
    value, fixed = _fixture(machine, 'audit')
    if fixed:
        return value
    if machine.get('local'):
        return dict(host_platform.probe(), hardware=host_platform.hardware(), inventory=host_platform.inventory(),
                    audit_version=host_platform.AUDIT_VERSION)
    return _remote(machine, '--audit-json')


def probe_load(machine):
    value, fixed = _fixture(machine, 'load')
    if fixed:
        return value
    if machine.get('local'):
        return host_platform.load()
    return _remote(machine, '--load-json')


def audit_stale(machine, now_ts=None):
    """Re-audit on an event, never a timer: the audit predates the current AUDIT_VERSION (a config pull added a
    field; retried at most every STALE_RETRY_S while the machine still runs the old config) or is over a day old."""
    import time
    now_ts = now_ts or time.time()
    try:
        at = datetime.datetime.strptime(machine.get('audited_at', ''), '%Y-%m-%dT%H:%M:%SZ').replace(
            tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return True
    age = now_ts - at
    old = (machine.get('audit') or {}).get('audit_version', 0) < host_platform.AUDIT_VERSION
    return age > AUDIT_MAX_AGE_S or (old and age > STALE_RETRY_S)


def audit(machine):
    result = probe_audit(machine)
    if result is None:
        return False
    machine['audit'] = result
    machine['audited_at'] = now()
    return True


# ---------- the placement engine (pure functions over machine dicts) ----------

def slots(hw):
    return max(1, min(int(hw['cores'] // SLOT_CORES), int((hw['ram_gib'] or SLOT_RAM_GIB) // SLOT_RAM_GIB)))


def allowed_boundaries(machine):
    default = {'work': {'work'}, 'personal': {'personal', 'work'},
               'shared': {'personal', 'work'}}[machine['boundary']]
    # `runs` only narrows: a work machine can never be widened to personal tasks.
    return default & set(machine['runs']) if machine.get('runs') else default


def hard_filter(machine, task):
    """Return None when the machine may run the task, else the refusal reason."""
    audit_data = machine.get('audit')
    if not audit_data:
        return 'no capability audit; run machine_allocator.py audit --name %s' % machine['name']
    # Only an iOS or Android task's native stage (simulator, emulator, Xcode build) needs the native machine;
    # its code stage (edits, unit and web tests, review, CI waits, PR work) places like general work.
    cap = None if task.get('stage') == 'code' else KINDS[task['kind']]
    if cap and not host_platform.has(cap, audit_data):
        return host_platform.reason(cap, audit_data)
    if task['boundary'] not in allowed_boundaries(machine):
        return '%s machine does not run %s tasks' % (machine['boundary'], task['boundary'])
    logins = [s for s in machine.get('subscriptions', []) if s['agent'] == task['agent']]
    if not any(s['boundary'] == task['boundary'] for s in logins):
        return 'no %s %s login here; %s logins never bill %s work' % (
            task['boundary'], task['agent'],
            '/'.join(sorted({s['boundary'] for s in logins})) or 'no', task['boundary'])
    return None


def has_need(machine, need, boundary):
    """True when the machine's audit shows the need: a capability, connector:<cap>, login:<cli> or browser-session."""
    audit_data = machine.get('audit') or {}
    inv = audit_data.get('inventory') or {}
    if need.startswith('connector:'):
        cap = need.split(':', 1)[1]
        return any(c in ('%s:%s' % (boundary, cap), 'common:%s' % cap) for c in inv.get('connectors', []))
    if need.startswith('login:'):
        return need.split(':')[1] in inv.get('logins', [])
    if need.split(':')[0] == 'browser-session':
        profiles = inv.get('browser_profiles')
        return bool(profiles) or (profiles is None and audit_data.get('os') == 'macos' and 'inventory' in audit_data)
    return bool((audit_data.get('capabilities') or {}).get(need))


def need_reason(need):
    if need in host_platform.REASONS:
        return host_platform.REASONS[need]
    return 'lacks %s' % need


def needs_filter(machine, task, machines, loads=None):
    """(refusal or None, [needs brokered to the orchestrator]). A brokerable need the machine lacks but a REACHABLE
    orchestrator has is answered by a data request, so it never refuses the machine."""
    lead = next((m for m in machines if is_orchestrator(m, machines)), None)
    if lead is not None and loads is not None and loads.get(lead['name']) is None:
        lead = None  # the orchestrator is unreachable now: it cannot answer a read
    brokered = []
    for need in task.get('needs') or []:
        if has_need(machine, need, task['boundary']):
            continue
        if brokerable(need) and lead is not None and lead is not machine \
                and has_need(lead, need, task['boundary']):
            brokered.append(need)
            continue
        return '%s (%s)' % (need_reason(need), need), []
    return None, brokered


def budget_reason(machine, load):
    """Why a machine with a provider CPU budget (`cpu_budget`) takes no new work, or None: the 15-minute load per
    core at or over the budget (sustained use the credits cannot pay for), or steal over BUSY_STEAL_PERCENT (the
    provider throttle is already in force). A hard no like thrash: new work goes elsewhere or waits."""
    budget = machine.get('cpu_budget')
    if not budget:
        return None
    fifteen = load.get('load15_per_core')
    if fifteen is not None and fifteen >= budget:
        return 'provider CPU budget: 15-min load %.2f per core at or over %.2f' % (fifteen, budget)
    if load.get('steal_percent') is not None and load['steal_percent'] > BUSY_STEAL_PERCENT:
        return 'provider CPU throttle: steal %.0f%% over %d%%' % (load['steal_percent'], BUSY_STEAL_PERCENT)
    return None


def busy_reason(machine, load):
    """Why a machine takes no new work now, or None. CPU idle now decides CPU when measured; the load average is
    only the fallback, because it lags on Linux and counts I/O-blocked threads on macOS."""
    budget = budget_reason(machine, load)
    if budget:
        return budget
    os_name = machine['audit'].get('os', 'linux')
    limit = BUSY_LOAD_PER_CORE.get(os_name, 1.0)
    if load.get('cpu_idle_percent') is None and load['load_per_core'] >= limit:
        return 'load %.2f per core over %.1f' % (load['load_per_core'], limit)
    if load.get('steal_percent') is not None and load['steal_percent'] > BUSY_STEAL_PERCENT:
        return 'CPU steal %.0f%% over %d%%' % (load['steal_percent'], BUSY_STEAL_PERCENT)
    t = thresholds()
    idle = load.get('cpu_idle_percent')
    if idle is not None and idle < t['busy_idle_percent']:
        return 'CPU idle %.0f%% under %d%%' % (idle, t['busy_idle_percent'])
    return thrash_reason(load)


def thrash_reason(load):
    """Past the throughput peak: memory thrash (swap paging, Linux PSI memory, available RAM under a slot).
    CPU near 100% is saturated but productive; thrash is where completed work collapses (Denning, working-set
    thrashing), so it is the one HARD no for new work. None when the machine is not thrashing."""
    t = thresholds()
    swap = load.get('swap_io_mib_s')
    if swap is not None and swap >= t['busy_swap_mib_s']:
        return 'swap paging %.1f MiB/s, at or over %s (memory thrash)' % (swap, t['busy_swap_mib_s'])
    psi = load.get('psi_memory_some10')
    if psi is not None and psi >= t['busy_psi_memory']:
        return 'memory stall (PSI some) %.0f%% over %d%%' % (psi, t['busy_psi_memory'])
    if load.get('mem_available_gib') is not None and load['mem_available_gib'] < SLOT_RAM_GIB:
        return 'available RAM %.1f GiB under %d' % (load['mem_available_gib'], SLOT_RAM_GIB)
    return None


def is_orchestrator(machine, machines=()):
    """The orchestrator: role 'orchestrator', or the local machine when no machine in the registry has a role."""
    if machine.get('role'):
        return machine['role'] == 'orchestrator'
    return bool(machine.get('local')) and not any(m.get('role') for m in machines)


def _cpu_used_share(machine, load):
    """0..1 CPU in use: from idle now when measured, else load per core against the busy line."""
    if load.get('cpu_idle_percent') is not None:
        return 1.0 - load['cpu_idle_percent'] / 100.0
    limit = BUSY_LOAD_PER_CORE.get(machine['audit'].get('os', 'linux'), 1.0)
    return load['load_per_core'] / limit


OVERLOAD_FACTOR = 1.5   # a run queue this far past the busy line adds waiting, not throughput
OVERLOAD_IDLE_PERCENT = 5


def overload_reason(machine, load):
    """Why a machine past every line takes nothing more, or None: its run queue is OVERLOAD_FACTOR past its busy
    line and its measured idle CPU is under OVERLOAD_IDLE_PERCENT (unmeasured never counts: macOS inflates load). A new job there only waits behind the others (Little's law), so it queues
    for the next free machine instead (2026-12-03: the server at 1.98 load per core kept taking work while the Mac
    thrashed). A machine at 100% CPU with its queue near its cores still fills: "fine for both to be maxed out"."""
    line = BUSY_LOAD_PER_CORE.get(machine['audit'].get('os'), 1.0) * OVERLOAD_FACTOR
    idle = load.get('cpu_idle_percent')
    if load.get('load_per_core', 0) >= line and idle is not None and idle < OVERLOAD_IDLE_PERCENT:
        return 'load %.2f per core at or over %.2f with no idle CPU (overloaded)' % (load['load_per_core'], line)
    return None


def worker_full_reason(machine, load):
    """Why a worker takes no more work before the orchestrator does, or None: thrash, steal, or CPU idle under
    worker_full_idle_percent (about 100% busy). A worker over the ordinary busy line but under this still fills."""
    t = thresholds()
    budget = budget_reason(machine, load)
    if budget:
        return budget
    if load.get('steal_percent') is not None and load['steal_percent'] > BUSY_STEAL_PERCENT:
        return 'CPU steal %.0f%% over %d%%' % (load['steal_percent'], BUSY_STEAL_PERCENT)
    used = _cpu_used_share(machine, load)
    if used >= 1.0 - t['worker_full_idle_percent'] / 100.0:
        return 'worker full: CPU %.0f%% used, at or over %d%%' % (100 * used, 100 - t['worker_full_idle_percent'])
    return thrash_reason(load)


HANDOFF_SEED_S = 300  # commit + push a clean START, open the target space, pick up; replaced by the measured median


def headroom(load, hw, limit):
    """One 0..1 headroom score from every live signal the host reports, the scarcest resource deciding:
    CPU from idle now (load per core only when idle is unmeasured) and Linux PSI cpu; memory from available RAM,
    swap paging against the thrash line and Linux PSI memory. An unmeasured signal (None) is skipped, never read
    as zero."""
    if load.get('cpu_idle_percent') is not None:
        cpu = [load['cpu_idle_percent'] / 100.0]
    else:
        cpu = [max(0.0, 1.0 - load['load_per_core'] / limit)]
    if load.get('psi_cpu_some10') is not None:
        cpu.append(max(0.0, 1.0 - load['psi_cpu_some10'] / 100.0))
    ram = []
    if load.get('mem_available_gib') is not None and hw.get('ram_gib'):
        ram.append(load['mem_available_gib'] / hw['ram_gib'])
    if load.get('swap_io_mib_s') is not None:
        ram.append(max(0.0, 1.0 - load['swap_io_mib_s'] / (2.0 * thresholds()['busy_swap_mib_s'])))
    if load.get('psi_memory_some10') is not None:
        ram.append(max(0.0, 1.0 - load['psi_memory_some10'] / 100.0))
    return min(min(cpu), min(ram) if ram else 1.0)


def saturated(machine, load):
    """Busy now (busy_reason) AND the 5-minute average over the busy line: a sustained squeeze, not a burst."""
    limit = BUSY_LOAD_PER_CORE.get(machine['audit'].get('os', 'linux'), 1.0)
    five = load.get('load5_per_core')
    return five is not None and five >= limit and busy_reason(machine, load) is not None


def stretch(machine, load):
    """How much longer work takes there than on an unsaturated machine: 1 under the busy line, load / line over it."""
    limit = BUSY_LOAD_PER_CORE.get(machine['audit'].get('os', 'linux'), 1.0)
    return max(1.0, load['load_per_core'] / limit)


# Load balancing (Simon 2026-12-02: tasks "fluid across machines ... when e.g. this machine becomes overloaded,
# tasks automatically spread to available machines and vice versa, and even ones in progress"). Practice:
# balance at dispatch (place()), steal QUEUED work from an overloaded machine, let RUNNING work finish (Dask
# work stealing moves only tasks that have not started and skips a steal costing more than the compute,
# https://distributed.dask.org/en/latest/work-stealing.html; the Kubernetes descheduler never live-migrates,
# https://sigs.k8s.io/descheduler). A running task moves only when long, at a clean checkpoint, and the source
# has been saturated a while; then through the handoff skill (commit, push, brief), never a live-session copy.
# The defaults below are tuned by evidence (orchestrator_log.py set-threshold), read from THRESHOLDS_FILE.
# busy_swap_mib_s: swap paging at or over this marks a machine busy (memory thrash; host_platform.SWAP_THRASH_MIB_S).
# Load average lags and swap I/O inflates it, so a thrashing Mac read 27.7 per core while three more iOS workers
# were placed on it (2026-12-03: swap 11.75 of 13.3 GB, 39M swapouts). Swap IN USE was tried first and dropped:
# swap files persist after a squeeze, so it would keep an idle machine busy for hours.
# busy_idle_percent: CPU idle now (macOS iostat second sample, Linux /proc/stat delta) under this marks a machine
# busy; the 1-minute load average lags (a 4-core server at 2x cores for 30 s read 1.45 per core while idle was
# already 0%). busy_psi_memory: Linux PSI memory "some" avg10 at or over this is memory stall
# (https://docs.kernel.org/accounting/psi.html); a 9.5 GiB hog on the 15 GiB server read 41.
# park_*: bin/session_park.py under memory pressure parks up to park_batch done/idle sessions idle at least
# park_idle_min, measures after park_settle_s and keeps the policy when it freed park_min_gain_gib per session or
# halved swap paging (2026-12-02: 12 parked sessions freed 2.5 GB free+inactive and 2.2 GB swap in 20 s);
# otherwise it doubles park_idle_min.
# Remote-first placement (Simon 2026-12-02: "max out the remote server so that it works at 100% utilization ...
# before we delegate to local ... local always remains nimble"; evidence: the Mac orchestrator hit load 586 with swap
# thrash while the server sat near 1 per core, and a web Playwright e2e ran on the Mac). The orchestrator is a soft
# control-plane node: Kubernetes keeps workloads off it by default (node-role.kubernetes.io/control-plane taint,
# https://kubernetes.io/docs/reference/labels-annotations-taints/ ; PreferNoSchedule "try to avoid",
# https://kubernetes.io/docs/concepts/scheduling-eviction/taint-and-toleration/) and fills busy nodes first
# (NodeResourcesFit MostAllocated, https://kubernetes.io/docs/concepts/scheduling-eviction/resource-bin-packing/ ;
# Nomad binpack, https://developer.hashicorp.com/nomad/api-docs/operator/scheduler).
# worker_full_idle_percent: a worker takes new work until CPU idle drops under this (about 95% busy) or it thrashes;
# CPU near 100% with no memory stall is saturated but productive.
# The orchestrator has no CPU-percent cap (Simon 2026-12-02: "There shouldn't be a cap ... still allow it to be to
# 100"): once workers are full it takes work under its busy line, and past it while not thrashing, but never work a
# worker could run once its load reaches its core count (ORCHESTRATOR_MAX_LOAD_PER_CORE).
# fill_*: `fill` resumes a parked (paused or queued) task only when its machine stays free with headroom to spare
# (Simon 2026-12-09: "ensure the remote server is not wasting time if it's got free capacity at any moment ... within
# reason to keep things moving but don't overoptimise"; evidence: the 4-core box at 67% idle, 0.36 per core for hours
# while five paused workers waited on a manual "resume heavy"). fill_reserve_slots: slots kept free beyond the one
# the resumed task takes, so a running priority worker is never slowed. fill_window_min_s / fill_window_max_s:
# hysteresis, free on two reads at least min apart with no read gap over max, so a passing dip never starts work.
THRESHOLDS = {'running_min_remaining_s': 1800, 'running_min_saturated_s': 600, 'split_min_slice_s': 900,
              'busy_swap_mib_s': host_platform.SWAP_THRASH_MIB_S, 'busy_idle_percent': 15,
              'park_idle_min': 30, 'park_batch': 4, 'park_settle_s': 20, 'park_min_gain_gib': 0.1, 'busy_psi_memory': 20,
              'worker_full_idle_percent': 5, 'fill_reserve_slots': 1, 'fill_window_min_s': 120,
              'fill_window_max_s': 1800}


def thresholds():
    try:
        tuned = json.loads((agents_home() / 'state' / 'allocator-thresholds.json').read_text()).get('values', {})
    except (OSError, ValueError):
        tuned = {}
    return {k: tuned.get(k, v) for k, v in THRESHOLDS.items()}


def balance_decision(machines, loads, task, source, state, remaining_s=0, checkpoint_clean=False,
                     saturated_for_s=0, pinned=None, handoff_s=HANDOFF_SEED_S):
    """Move a task off `source`? state 'queued': steal it whenever the source is saturated and another eligible
    machine has headroom (work stealing). state 'running': let it finish unless ALL hold: at least
    running_min_remaining_s left, a clean checkpoint (committed and pushed, no live stack, simulator or port),
    the source saturated for at least running_min_saturated_s, and moving beats staying (move_decision)."""
    t = thresholds()
    moved = priority_decision(machines, loads, task, source, state, checkpoint_clean, pinned)
    if moved:
        return moved
    if state == 'running':
        blockers = [why for bad, why in (
            (remaining_s < t['running_min_remaining_s'], 'under %d s left' % t['running_min_remaining_s']),
            (not checkpoint_clean, 'no clean checkpoint (commit, push, no live stack)'),
            (saturated_for_s < t['running_min_saturated_s'], 'source saturated under %d s' % t['running_min_saturated_s']))
            if bad]
        if blockers:
            return {'move': False, 'from': source, 'to': None, 'reason': 'let it finish: ' + '; '.join(blockers)}
        return move_decision(machines, loads, task, source, remaining_s, pinned, handoff_s)
    decision = move_decision(machines, loads, task, source, max(remaining_s, 1), pinned, 0)
    if decision.get('to') and not pinned and 'not saturated' not in decision.get('reason', ''):
        decision.update(move=True, reason='steal queued work: %s is saturated, %s has headroom' % (source, decision['to']))
    return decision


def priority_decision(machines, loads, task, source, state, checkpoint_clean=False, pinned=None):
    """The priority half of should-move, or None to fall through to the load rules. A low task on the orchestrator
    moves to a worker that can take it; a high task on a machine past its busy line moves to one under its own line.
    Neither waits for saturation or a long remaining time; a running one still needs a clean checkpoint."""
    level = task.get('priority')
    by_name = {m['name']: m for m in machines}
    here, load = by_name.get(source), loads.get(source)
    if level not in ('high', 'low') or pinned or not here or not load or not here.get('audit'):
        return None
    if state == 'running' and not checkpoint_clean:
        return None
    if level == 'low':
        if not is_orchestrator(here, machines):
            return None
        others = [m for m in machines if m['name'] != source and not is_orchestrator(m, machines)]
    else:
        if not busy_reason(here, load):
            return None
        others = [m for m in machines if m['name'] != source]
    picked = place(others, {m['name']: loads.get(m['name']) for m in others}, task)['placements']
    if not picked:
        return None
    target = by_name[picked[0]['name']]
    if level == 'high' and busy_reason(target, loads[target['name']]):
        return None
    why = ('low priority leaves the orchestrator for a worker' if level == 'low' else
           'high priority leaves %s (%s) for a machine under its busy line' % (source, busy_reason(here, load)))
    return {'move': True, 'from': source, 'to': target['name'], 'reason': why}


def split_decision(slices):
    """Split a task across machines only when every slice owns its own files and each runs at least
    split_min_slice_s; otherwise one machine, one session (coordination costs more than it saves)."""
    t = thresholds()
    if len(slices) < 2:
        return {'split': False, 'reason': 'one slice'}
    seen, shared = set(), set()
    for s in slices:
        files = set(s.get('files', []))
        shared |= seen & files
        seen |= files
    short = [s.get('name', '?') for s in slices if s.get('est_s', 0) < t['split_min_slice_s']]
    if shared:
        return {'split': False, 'reason': 'slices share files: ' + ', '.join(sorted(shared)[:5])}
    if short:
        return {'split': False, 'reason': 'slices under %d s: %s' % (t['split_min_slice_s'], ', '.join(short))}
    return {'split': True, 'reason': '%d independent slices of %d s or more' % (len(slices), t['split_min_slice_s'])}


def move_decision(machines, loads, task, source, remaining_s, pinned=None, handoff_s=HANDOFF_SEED_S):
    """Should a task on `source` move? Move only when handoff + remaining at the target's pace beats remaining at
    the source's pace, the source is saturated, and nothing pins the task (Kubernetes descheduler
    LowNodeUtilization: evict from over-used nodes so the scheduler re-places on under-used ones)."""
    by_name = {m['name']: m for m in machines}
    here, load = by_name.get(source), loads.get(source)
    out = {'move': False, 'from': source, 'to': None, 'handoff_s': handoff_s}
    if pinned:
        return dict(out, reason='pinned: %s' % pinned)
    if not here or not load or not here.get('audit'):
        return dict(out, reason='source %s unreadable' % source)
    if not saturated(here, load):
        return dict(out, reason='%s not saturated (1-min %.2f, 5-min %s per core)' % (
            source, load['load_per_core'], load.get('load5_per_core')))
    others = [m for m in machines if m['name'] != source]
    picked = place(others, {m['name']: loads.get(m['name']) for m in others}, task)['placements']
    if not picked:
        return dict(out, reason='no other eligible machine has headroom')
    target = by_name[picked[0]['name']]
    stay_s = remaining_s * stretch(here, load)
    move_s = handoff_s + remaining_s * stretch(target, dict(loads[target['name']], load_per_core=picked[0]['load_per_core']))
    out.update(to=target['name'], stay_s=round(stay_s), move_s=round(move_s), move=move_s < stay_s)
    out['reason'] = '%s %s: stay %d s vs move %d s' % ('move to' if out['move'] else 'stay; would move to',
                                                       target['name'], stay_s, move_s)
    return out


def place(machines, loads, task, count=1, held=()):
    """machines: registry entries; loads: name -> load dict or None (unreachable); held: the _held() rows (where
    high and low work runs now).

    Returns {"placements": [...], "refused": {name: reason}, "busy": {name: reason}, "fallback": bool,
    "yield": [low work on the machine a high task took, with where it moves]}.
    """
    refused, busy, eligible, broker = {}, {}, [], {}
    for machine in machines:
        load = loads.get(machine['name'])
        if load is None:
            refused[machine['name']] = 'unreachable'
            continue
        reason = hard_filter(machine, task)
        if not reason:
            reason, brokered = needs_filter(machine, task, machines, loads)
        if reason:
            refused[machine['name']] = reason
            continue
        eligible.append((machine, dict(load)))
        broker[machine['name']] = brokered
    result = {'placements': [], 'refused': refused, 'busy': busy, 'fallback': False, 'saturated': False,
              'spill': False, 'spilled_from': None, 'yield': []}
    if not eligible:
        return result
    max_cores = max(m['audit']['hardware']['cores'] for m, _ in eligible)
    max_ram = max(m['audit']['hardware']['ram_gib'] or 0 for m, _ in eligible) or 1
    # Objective (Simon, 2026-12-02): maximise completed work AND keep the orchestrator nimble. Tiers, first match wins:
    # 0 a strong worker under worker_full_idle_percent; 1 a weak worker for a big task (fallback); 2 the orchestrator
    # under its busy line (spill); 3 a weak orchestrator for a big task; 4 every machine past its line and not
    # thrashing, most headroom first (a full worker at 100% loses to a Mac at 86%: the Mac may go to 100%).
    # Workers come first while any has room.
    # Inside a tier the most headroom wins (spreads across workers), ties to the stronger machine. A thrashing machine
    # never takes new work. Mac-only work (iOS native) has only the orchestrator eligible, so it always lands there.
    # Three task fields bend this (references/parallelization.md § Place tasks across machines):
    # prefer: Simon's placement word ("on remote", "on this machine") names the first choice, never a cap: it wins
    #   while under its busy line and spills to a machine under its own line once it is not (spilled_from).
    # priority 'high': first claim on the least-loaded machine, orchestrator included; the worker-first tiers apply
    #   to ordinary work only. ORCHESTRATOR_MAX_LOAD_PER_CORE, thrash and budget still hold.
    # measure: a timing or performance run places only on a machine under its busy line (never saturated), so the
    #   number it records is not the load's; its placement carries the load it ran at.
    # priority 'low' (upkeep, SRE and bot work, re-checks of green PRs, backlog, config learning): workers only while
    #   any worker passes the hard filters, a full one before the orchestrator. It takes the orchestrator last, only
    #   under its busy line, and never while high work is held there or held past its line on any machine (that high
    #   work gets the orchestrator first: priority_moves). High work treats low work held on a machine as yielding:
    #   the orchestrator core cap does not stop it there, and the placement lists that low work under 'yield'.
    names = [m for m, _ in eligible]
    any_worker = any(not is_orchestrator(m, names) for m in names)
    prefer, high, measure = task.get('prefer'), task.get('priority') == 'high', bool(task.get('measure'))
    low = task.get('priority') == 'low'
    rows_of = lambda level: [r for r in held if (r.get('task') or {}).get('priority') == level]  # noqa: E731
    high_rows, low_rows = rows_of('high'), rows_of('low')
    by_name = {m['name']: (m, l) for m, l in eligible}
    high_waiting = sorted({r['name'] for r in high_rows if r['name'] in by_name
                           and busy_reason(*by_name[r['name']])})
    for _ in range(count):
        ranked = []
        for machine, load in eligible:
            hw = machine['audit']['hardware']
            lead = is_orchestrator(machine, names)
            if thrash_reason(load) or budget_reason(machine, load):
                busy[machine['name']] = busy_reason(machine, load) or thrash_reason(load)
                continue
            yields = high and any(r['name'] == machine['name'] for r in low_rows)
            if lead and any_worker and load['load_per_core'] >= ORCHESTRATOR_MAX_LOAD_PER_CORE and not yields:
                busy[machine['name']] = ('orchestrator load %.2f per core at or over its core count; work a worker '
                                         'can run waits for one' % load['load_per_core'])
                continue
            if low and lead and any_worker:
                gate = ('it holds high work' if any(r['name'] == machine['name'] for r in high_rows) else
                        'high work on %s waits past its busy line' % ', '.join(high_waiting) if high_waiting else
                        busy_reason(machine, load))
                if gate:
                    busy[machine['name']] = 'low priority stays off the orchestrator: ' + gate
                    continue
            full = busy_reason(machine, load) if (lead or high or measure) else worker_full_reason(machine, load)
            if full and measure:
                busy[machine['name']] = full + '; a timing run waits for a machine under its busy line'
                continue
            strength = 0.5 * hw['cores'] / max_cores + 0.5 * (hw['ram_gib'] or 0) / max_ram
            strong = task['size'] == 'small' or strength >= STRONG_STRENGTH
            if full:
                busy[machine['name']] = full
                over = overload_reason(machine, load) if task.get('stage') != 'native' else None
                if over:  # Mac-only native work keeps the Mac's room; its own lease gates it
                    busy[machine['name']] = full + '; ' + over
                    continue  # past every line with no CPU left: queue for headroom, never pile on
                tier = 4  # past every line: the one with the most headroom left, worker or orchestrator
            else:
                busy.pop(machine['name'], None)
                tier = (0 if strong else 1) if high else (2 if strong else 3) if lead else (0 if strong else 1)
            if low and lead and any_worker:
                tier = 5  # after every worker, full ones included
            limit = BUSY_LOAD_PER_CORE.get(machine['audit'].get('os'), 1.0)
            ranked.append((tier, headroom(load, hw, limit), strength, machine, load))
        if not ranked:
            break
        order = lambda e: (e[0], -e[1], -e[2], e[3]['name'])  # noqa: E731
        under = [e for e in ranked if busy_reason(e[3], e[4]) is None]
        pick = ([e for e in under if e[3]['name'] == prefer] or under or ranked) if prefer else ranked
        tier, score, strength, machine, load = min(pick, key=order)
        if prefer and machine['name'] != prefer:
            mine = [e for e in ranked if e[3]['name'] == prefer]
            result['spilled_from'] = prefer
            result['spill_reason'] = (busy_reason(mine[0][3], mine[0][4]) if mine else
                                      busy.get(prefer) or refused.get(prefer) or 'not registered')
        if tier in (1, 3):
            result['fallback'] = True
        if tier >= 4:
            result['saturated'] = True
        if is_orchestrator(machine, names) and any_worker and tier in (2, 3) and not high:
            result['spill'] = True
        result['placements'].append({'name': machine['name'], 'herdr': machine.get('herdr'),
                                     'local': bool(machine.get('local')), 'score': round(score, 3),
                                     'strength': round(strength, 3),
                                     'load_per_core': load['load_per_core'],  # the live reading it was picked at
                                     'cpu_idle_percent': load.get('cpu_idle_percent'),
                                     'orchestrator': is_orchestrator(machine, names), 'tier': tier,
                                     'broker': broker.get(machine['name'], []),
                                     'login': {'agent': task['agent'], 'boundary': task['boundary']}})
        if high:
            result['yield'] += [{'label': r.get('label'), 'from': machine['name']}
                                for r in low_rows if r['name'] == machine['name']]
        charge(load, machine['audit']['hardware'])
    return result


def priority_moves(machines, loads, held):
    """Re-placements the held priorities call for now, each {priority, label, from, to}:
    - high work held on a machine past its busy line moves to a machine under its own line (the orchestrator
      included), so high work never waits behind other work;
    - low work held on the orchestrator moves to a worker that can take it, so the fast machine stays free for
      high work. Both run through `should-move --priority` (a running task moves at a clean checkpoint) or a
      relaunch on the target with the same brief."""
    by_name = {m['name']: m for m in machines}
    moves = []
    for r in held:
        level, here = (r.get('task') or {}).get('priority'), by_name.get(r['name'])
        if level not in ('high', 'low') or not here or not here.get('audit') or not loads.get(r['name']):
            continue
        others = [m for m in machines if m['name'] != r['name']]
        if level == 'high':
            if not busy_reason(here, loads[r['name']]):
                continue
            candidates = others
        else:
            if not is_orchestrator(here, machines):
                continue
            candidates = [m for m in others if not is_orchestrator(m, machines)]
        picked = place(candidates, {m['name']: loads.get(m['name']) for m in candidates},
                       dict(r['task'], prefer=None), held=())['placements']
        if not picked:
            continue
        target = by_name[picked[0]['name']]
        if level == 'high' and busy_reason(target, loads[target['name']]):
            continue  # nowhere under its line: moving buys nothing
        moves.append({'priority': level, 'label': r.get('label'), 'from': r['name'], 'to': target['name']})
    return moves


LEVEL_ORDER = {'high': 0, 'normal': 1, 'low': 2}
# parked.json is the ONE work queue (references/parallelization.md § Keep every machine fed from one queue): fill
# resumes or places only paused and queued rows; bin/work_queue.py moves a row to running when it hands it out and to
# waiting-human when a worker reports it ready for Simon or blocked on a step only he can do.
FILLABLE = ('paused', 'queued')
WHERE = ('any', 'mac')  # mac: iOS/Xcode, phone walks, the Mac's prod or Stripe-test logins; any: code, tests, review


def queue_fits(row, machine):
    """None when this machine may take the queue row, else why not: a pin to another machine, a Mac-only row on a
    machine whose audit is not macOS, or a boundary the machine does not run. fill and work_queue.py both use it."""
    if row.get('machine') not in (None, machine.get('name')):
        return 'pinned to %s' % row['machine']
    if row.get('where') == 'mac' and (machine.get('audit') or {}).get('os') != 'macos':
        return 'Mac-only (iOS/Xcode, phone walk or a Mac-held login)'
    if row.get('boundary') and machine.get('boundary') and row['boundary'] not in allowed_boundaries(machine):
        return '%s machine does not run %s tasks' % (machine['boundary'], row['boundary'])
    return None


def parked_path():
    return registry_path().with_name('parked.json')


def read_parked():
    try:
        return json.loads(parked_path().read_text())
    except (OSError, ValueError):
        return []


def fill_window_path():
    return registry_path().with_name('fill-window.json')


def fill_reason(machine, load, machines):
    """Why a machine cannot take one more parked task now, or None: it must stay under every busy line (budget,
    steal, idle, thrash, overload) after charging the resumed task AND fill_reserve_slots more, so priority work
    already running there keeps its room; the orchestrator also stays under its core cap."""
    if not load or not machine.get('audit'):
        return 'unreachable'
    hw = machine['audit'].get('hardware') or {}
    if not hw.get('cores'):
        return 'no hardware audit'
    after = dict(load)
    for _ in range(1 + int(thresholds()['fill_reserve_slots'])):
        charge(after, hw)
    why = busy_reason(machine, after) or overload_reason(machine, after)
    if why:
        return 'no headroom with %d reserve slot(s): %s' % (thresholds()['fill_reserve_slots'], why)
    if is_orchestrator(machine, machines) and after['load_per_core'] >= ORCHESTRATOR_MAX_LOAD_PER_CORE:
        return 'orchestrator would reach %.2f per core (cap %.1f)' % (after['load_per_core'],
                                                                     ORCHESTRATOR_MAX_LOAD_PER_CORE)
    return None


def fill_decision(machines, loads, parked, held, window, now_ts):
    """(picks, notes, window): at most ONE parked task per machine whose free window held, highest priority first,
    then oldest. A machine is in its window when fill_reason is None on this read and on a read at least
    fill_window_min_s earlier, with no gap over fill_window_max_s between reads; a pick restarts its window, so the
    next start waits for a fresh sustained-free reading that includes the task just resumed (no thrash). Low work
    never resumes on a machine holding high work (it yields, as in place). A queued task with no machine goes to
    the first machine in its window, through `place`, which keeps every hard filter."""
    t = thresholds()
    window, notes, picks, ready = dict(window), {}, [], []
    for m in machines:
        name = m['name']
        why = fill_reason(m, loads.get(name), machines)
        prev = window.get(name)
        if why:
            window.pop(name, None)
            notes[name] = why
            continue
        if not prev or now_ts - prev['last'] > t['fill_window_max_s']:
            prev = {'free_since': now_ts}
        window[name] = {'free_since': prev['free_since'], 'last': now_ts}
        waited = now_ts - prev['free_since']
        if waited < t['fill_window_min_s']:
            notes[name] = 'free, window opening: re-check after %ds' % (t['fill_window_min_s'] - waited)
            continue
        ready.append(name)
    queue = sorted(parked, key=lambda r: (LEVEL_ORDER.get(r.get('priority'), 1), r.get('at', 0)))
    high_on = {r['name'] for r in held if (r.get('task') or {}).get('priority') == 'high'}
    taken = set()
    by_name = {m['name']: m for m in machines}
    for name in ready:
        for row in queue:
            if id(row) in taken or row.get('state', 'queued') not in FILLABLE or queue_fits(row, by_name[name]):
                continue
            if row.get('priority') == 'low' and name in high_on:
                continue
            taken.add(id(row))
            picks.append(dict(row, to=name))
            window.pop(name, None)  # restart the window: the next start needs a fresh sustained-free reading
            break
        else:
            notes[name] = 'free, nothing parked for it'
    return picks, notes, window


# ---------- self-learning: whole vs split ----------

def normalized(sample):
    """CPU-bound wall time scales with run-queue share: divide by max(1, load per core)."""
    return sample['seconds'] / max(1.0, sample['load_per_core'])


def clean(sample):
    return (sample['load_per_core'] < BUSY_LOAD_PER_CORE.get(sample.get('os'), 1.0)
            and (sample.get('steal_percent') or 0) <= BUSY_STEAL_PERCENT)


def recommend(samples, kind='general'):
    use = [s for s in samples if s.get('kind', 'general') == kind and clean(s)]
    whole = [normalized(s) for s in use if s['mode'] == 'whole']
    split = [normalized(s) for s in use if s['mode'] == 'split']
    if len(whole) < MIN_SAMPLES or len(split) < MIN_SAMPLES:
        return {'mode': SEED_DEFAULT, 'source': 'seed', 'whole_n': len(whole), 'split_n': len(split)}
    w, s = statistics.median(whole), statistics.median(split)
    return {'mode': 'split' if s < w else 'whole', 'source': 'measured', 'whole_median_s': round(w, 1),
            'split_median_s': round(s, 1), 'whole_n': len(whole), 'split_n': len(split)}


def read_samples():
    try:
        return [json.loads(line) for line in timing_path().read_text().splitlines() if line.strip()]
    except FileNotFoundError:
        return []


# ---------- CLI ----------

def live_loads(data):
    loads, changed = {}, []
    for machine in data['machines']:
        load = probe_load(machine)
        loads[machine['name']] = load
        hw = (machine.get('audit') or {}).get('hardware')
        if load and (not hw or hw.get('cores') != load.get('cores')
                     or abs((hw.get('ram_gib') or 0) - (load.get('ram_gib') or 0)) > 1 or audit_stale(machine)):
            if audit(machine):
                changed.append(machine['name'])
    if changed:
        write_registry(data)
    return loads, changed


def cmd_register(args):
    data = read_registry()
    data['machines'] = [m for m in data['machines'] if m['name'] != args.name]
    subs = []
    for item in args.sub or []:
        agent, _, boundary = item.partition(':')
        if boundary not in ('work', 'personal'):
            raise SystemExit('--sub takes agent:work or agent:personal')
        subs.append({'agent': agent, 'boundary': boundary})
    machine = {'name': args.name, 'local': args.local, 'ssh': args.ssh, 'herdr': args.herdr,
               'boundary': args.boundary, 'subscriptions': subs,
               'runs': args.runs.split(',') if args.runs else None, 'role': args.role}
    if args.cpu_budget:
        machine['cpu_budget'] = args.cpu_budget
    name, problem = herdr_name(machine, herdr_machines())
    if problem and name == machine['herdr']:
        raise SystemExit('register: ' + problem)
    if problem:
        print('register: %s; using %s' % (problem, name))
        machine['herdr'] = name
    audit(machine)
    data['machines'].append(machine)
    write_registry(data)
    print('registered %s (%s)%s' % (args.name, args.boundary, '' if machine.get('audit') else '; audit failed'))
    return 0


def cpu_slice_quota(machine):
    """The systemd CPUQuota for a budgeted machine: cpu_budget x its vCPUs, in percent of one CPU (100% = one CPU,
    https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html), or None."""
    budget = machine.get('cpu_budget')
    cores = ((machine.get('audit') or {}).get('hardware') or {}).get('cores')
    if not budget or not cores:
        return None
    return '%d%%' % round(100 * budget * cores)


def cmd_cpu_slice(args):
    """Print (or with --apply, set) the CPUQuota on this user's slice from this machine's own registry entry, so the
    box's cap and the allocator's line are one number. Covers Herdr's units, ssh-started stacks and Chromium alike.
    `systemctl set-property` persists the value under /etc/systemd/system.control and applies it live."""
    data = read_registry()
    machine = next((m for m in data['machines'] if m.get('local')), None)
    if not machine:
        raise SystemExit('this machine is not registered here; run register --local first')
    quota = cpu_slice_quota(machine)
    unit = CPU_BUDGET_SLICE % os.getuid()
    if not quota:
        print('%s: no cpu_budget; no quota' % machine['name'])
        return 0
    cmd = ['sudo', '-n', 'systemctl', 'set-property', unit, 'CPUQuota=' + quota]
    print(' '.join(cmd))
    if not args.apply:
        return 0
    subprocess.run(cmd, check=True)
    shown = subprocess.run(['systemctl', 'show', unit, '-p', 'CPUQuotaPerSecUSec'], capture_output=True, text=True,
                           check=True).stdout.strip()
    print(shown)
    return 0


def cmd_audit(args):
    data = read_registry()
    targets = [find(data, args.name)] if args.name else data['machines']
    rc = 0
    for machine in targets:
        ok = audit(machine)
        rc |= 0 if ok else 1
        print('%s: %s' % (machine['name'], 'audited' if ok else 'unreachable'))
    write_registry(data)
    return rc


def cmd_show(args):
    data = read_registry()
    for m in data['machines']:
        print('%-16s %-12s %-9s %s' % (m['name'], m.get('role') or '-', m.get('boundary'), 'this machine' if m.get('local') else m.get('ssh') or ''))
    problem = validate_roles(data)
    if problem:
        print('roles: ' + problem, file=sys.stderr)
        return 1
    return 0


def cmd_role(args):
    role = this_role()
    print(role or 'unregistered')
    return 0 if role else 1


def cmd_set_role(args):
    data = read_registry()
    machine = find(data, args.name)
    if not machine:
        raise SystemExit('no machine named %s; register it first' % args.name)
    if args.role == 'orchestrator':
        for m in data['machines']:
            if m is not machine and m.get('role') == 'orchestrator':
                m['role'] = 'worker'
    machine['role'] = args.role
    problem = validate_roles(data)
    if problem:
        raise SystemExit('roles: ' + problem)
    write_registry(data)
    print('%s is now %s' % (args.name, args.role))
    return 0


def cmd_status(args):
    data = read_registry()
    for line in sync_herdr_names(data):
        print('herdr: ' + line, file=sys.stderr)
    loads, changed = live_loads(data)
    rows = []
    for machine in data['machines']:
        load = loads[machine['name']]
        hw = (machine.get('audit') or {}).get('hardware') or {}
        rows.append({'name': machine['name'], 'boundary': machine['boundary'], 'load': load,
                     'slots': slots(hw) if hw else None,
                     'busy': (busy_reason(machine, load) if load and machine.get('audit') else 'unreachable'),
                     'reaudited': machine['name'] in changed})
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            load = row['load'] or {}
            print('%-16s %-8s slots=%s idle=%s%% swap-io=%sMiB/s load/core=%s steal=%s agents=%s %s' % (
                row['name'], row['boundary'], row['slots'], load.get('cpu_idle_percent'), load.get('swap_io_mib_s'),
                load.get('load_per_core'), load.get('steal_percent'), load.get('agents'), row['busy'] or 'free'))
    return 0


PLACE_RETRY_S = float(os.environ.get('AGENT_ALLOCATOR_PLACE_RETRY_S', 30))  # a waiting placement re-reads every machine's live load this often


def cmd_place(args):
    """Place now; with --wait-min, a busy answer (every eligible machine busy) re-reads live load every
    PLACE_RETRY_S until a machine has headroom or the wait ends: queued work starts the moment headroom returns,
    held by the waiting caller (a session-bound wait), never a daemon. A refusal never waits."""
    import fcntl
    import time
    deadline = time.monotonic() + 60 * (getattr(args, 'wait_min', 0) or 0)
    priority, priority_why = getattr(args, 'priority', None), 'given'
    if not priority:
        priority, priority_why = classify_priority(getattr(args, 'label', None))
    first = True
    while True:
        data = read_registry()
        if first:
            for line in sync_herdr_names(data):
                print('herdr: ' + line, file=sys.stderr)
            first = False
        path = reservations_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + '.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # one placement at a time per registry
            loads, _ = live_loads(data)
            now_ts = time.time()
            apply_reservations(data, loads, now_ts)
            task = {'boundary': args.boundary, 'kind': args.kind, 'size': args.size, 'agent': args.agent,
                    'stage': getattr(args, 'stage', 'all'), 'needs': parse_needs(getattr(args, 'needs', None)),
                    'prefer': getattr(args, 'prefer', None), 'priority': priority,
                    'measure': getattr(args, 'measure', False)}
            held = _held(now_ts)
            result = place(data['machines'], loads, task, args.count, held)
            result['priority'], result['priority_reason'] = priority, priority_why
            result['moves'] = priority_moves(data['machines'], loads, held)
            if not args.dry_run:
                reserve(result['placements'], now_ts, task, getattr(args, 'label', None))
        remaining = deadline - time.monotonic()
        if result['placements'] or not result['busy'] or remaining <= 0:
            break
        print('waiting for headroom: %s' % '; '.join('%s %s' % kv for kv in sorted(result['busy'].items())),
              file=sys.stderr)
        time.sleep(min(PLACE_RETRY_S, remaining))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for p in result['placements']:
            print('place on %s%s' % (p['name'], ' (Herdr machine %s)' % p['herdr'] if p['herdr'] else ' (this machine)'))
            if p.get('broker'):
                print('  ask the orchestrator for: %s (one DATA REQUEST block, bin/data_broker.py; read-only)'
                      % ', '.join(p['broker']))
        if result.get('spilled_from'):
            print('spilled: %s (the named machine) cannot take it now (%s), so this runs on %s' % (
                result['spilled_from'], result.get('spill_reason'),
                result['placements'][0]['name']))
        print('priority: %s (%s)' % (result['priority'], result['priority_reason']))
        for y in result.get('yield', []):
            print('yield: low work %s on %s pauses its heavy steps or moves (should-move --priority low)' % (
                y['label'] or '(unlabelled)', y['from']))
        for mv in result.get('moves', []):
            print('move: %s work %s from %s to %s (should-move --priority %s, or relaunch there with its brief)' % (
                mv['priority'], mv['label'] or '(unlabelled)', mv['from'], mv['to'], mv['priority']))
        if result.get('spill'):
            print('spill: every worker is full or thrashing, so this runs on the orchestrator')
        if result.get('saturated'):
            print('saturated: every eligible machine is CPU-saturated and none thrashes, so this runs on the least '
                  'saturated (both maxed is fine; a thrashing machine takes nothing)')
        if result['fallback']:
            print('fallback: every strong eligible machine is busy, so a weak machine takes this big task')
        for name, reason in sorted(result['refused'].items()):
            print('refused %s: %s' % (name, reason))
        for name, reason in sorted(result['busy'].items()):
            print('busy %s: %s' % (name, reason))
    if not result['placements']:
        return BUSY if result['busy'] else REFUSED
    return 0


def parse_needs(value):
    return [n.strip() for n in (value or '').split(',') if n.strip()]


# Work any Linux worker can run (browser e2e, JS/TS builds and test runners, Python/Rust/Go builds). Process NAMES
# only (ps comm), never arguments: references/dev-server-hygiene.md § Private process inspection.
LINUX_CAPABLE_COMM = ('chrome-headless-shell', 'headless_shell', 'Google Chrome for Testing', 'Chromium',
                      'playwright', 'vitest', 'jest', 'esbuild', 'webpack', 'tsc', 'next-server', 'turbo', 'pytest',
                      'cargo', 'rustc', 'go')
MISPLACED_MIN_CPU = 20  # summed %CPU of one process name before the audit names it


def local_processes():
    """[(comm, %cpu)] on this machine from ps names only; AGENT_ALLOCATOR_PS_FIXTURE replaces it in tests."""
    fixture = os.environ.get('AGENT_ALLOCATOR_PS_FIXTURE')
    if fixture:
        return [tuple(row) for row in json.loads(Path(fixture).read_text())]
    try:
        out = subprocess.run(['ps', '-Ao', 'pcpu=,comm='], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = []
    for line in out.stdout.splitlines():
        cpu, _, comm = line.strip().partition(' ')
        try:
            rows.append((os.path.basename(comm.strip()), float(cpu)))
        except ValueError:
            continue
    return rows


def balance_audit(machines, loads, processes, reservations=()):
    """Per machine: role, what it can run, live state; then every Linux-capable process on the orchestrator while a
    worker has room (misplaced), and each queued reservation on the orchestrator a worker could take now."""
    rows, flags = [], []
    worker_room = [m['name'] for m in machines if not is_orchestrator(m, machines) and m.get('audit')
                   and loads.get(m['name']) and not worker_full_reason(m, loads[m['name']])]
    for m in machines:
        a, load = m.get('audit') or {}, loads.get(m['name'])
        lead = is_orchestrator(m, machines)
        if not load or not a:
            state = 'unreachable'
        elif thrash_reason(load):
            state = 'thrashing: ' + thrash_reason(load)
        else:
            full = busy_reason(m, load) if lead else worker_full_reason(m, load)
            state = ('full: ' + full) if full else 'has room'
        caps = sorted(c for c, ok in (a.get('capabilities') or {}).items() if ok)
        inv = a.get('inventory') or {}
        rows.append({'name': m['name'], 'role': 'orchestrator' if lead else 'worker', 'os': a.get('os'),
                     'capabilities': caps, 'logins': inv.get('logins', []), 'connectors': len(inv.get('connectors', [])),
                     'browser_profiles': inv.get('browser_profiles', 'not audited yet') if inv else 'not audited yet',
                     'cpu_idle_percent': (load or {}).get('cpu_idle_percent'),
                     'state': state, 'audited_at': m.get('audited_at')})
        if lead and m.get('local') and worker_room:
            used = {}
            for comm, cpu in processes:
                if any(comm == name or comm.startswith(name + ' ') for name in LINUX_CAPABLE_COMM):
                    used[comm] = used.get(comm, 0.0) + cpu
            for comm, cpu in sorted(used.items(), key=lambda kv: -kv[1]):
                if cpu >= MISPLACED_MIN_CPU:
                    flags.append('MISPLACED: %s at %.0f%% CPU runs on orchestrator %s while %s has room; place the next '
                                 'run with machine_allocator.py place (it goes to the worker)' % (
                                     comm, cpu, m['name'], ', '.join(worker_room)))
            if load and busy_reason(m, load) and not any(f.startswith('MISPLACED') for f in flags):
                top = sorted(processes, key=lambda pc: -pc[1])[:3]
                flags.append('IMBALANCED: orchestrator %s is full (%s) while %s has room; top processes: %s; place new '
                             'Linux-capable work with machine_allocator.py place' % (
                                 m['name'], busy_reason(m, load), ', '.join(worker_room),
                                 ', '.join('%s %.0f%%' % pc for pc in top) or 'none read'))
            for r in reservations:
                task = r.get('task')
                if r.get('name') != m['name'] or not task:
                    continue
                moved = place([x for x in machines if x['name'] != m['name']],
                              {x['name']: loads.get(x['name']) for x in machines if x['name'] != m['name']}, task)
                if moved['placements']:
                    flags.append('MOVE QUEUED: %s from %s to %s (worker has room)' % (
                        r.get('label') or task.get('kind'), m['name'], moved['placements'][0]['name']))
    return rows, flags


def cmd_balance_audit(args):
    import time
    data = read_registry()
    loads, _ = live_loads(data)
    rows, flags = balance_audit(data['machines'], loads, local_processes(), _reserved(time.time()))
    flags += ['PRIORITY MOVE: %s work %s from %s to %s (should-move --priority %s)' % (
        mv['priority'], mv['label'] or '(unlabelled)', mv['from'], mv['to'], mv['priority'])
        for mv in priority_moves(data['machines'], loads, _held(time.time()))]
    if args.json:
        print(json.dumps({'machines': rows, 'flags': flags}, indent=2))
    else:
        for r in rows:
            print('%-12s %-12s %-6s idle=%s%% %s' % (r['name'], r['role'], r['os'], r['cpu_idle_percent'], r['state']))
            print('  can run: %s' % ' '.join(r['capabilities']))
            print('  logins: %s; connectors: %d; signed-in browser profiles: %s; audited %s' % (
                ' '.join(r['logins']) or 'none', r['connectors'],
                'unknown (macOS privacy)' if r['browser_profiles'] is None else r['browser_profiles'], r['audited_at']))
            if r['browser_profiles'] == 'not audited yet':
                print('  audit predates this config: it refreshes on the next place or status after the machine pulls')
        for line in flags:
            print(line)
        if not flags:
            print('balanced: no Linux-capable work on the orchestrator while a worker has room')
    return 1 if flags else 0


def cmd_release(args):
    """End the priority hold of a finished task (by its --label), so it stops steering later placements."""
    import time
    path = reservations_path()
    rows = _rows(time.time())
    kept = [r for r in rows if r.get('label') != args.label]
    if len(kept) != len(rows):
        _write_rows(path, kept)
    print('released %d row(s) labelled %s' % (len(rows) - len(kept), args.label))
    return 0 if len(kept) != len(rows) else 1


def cmd_park(args):
    """Record a paused or queued heavy task so `fill` resumes it when capacity frees, never prose memory."""
    import time
    if args.state == 'paused' and not args.machine:
        raise SystemExit('park --state paused needs --machine: the machine the paused worker runs on')
    rows = [r for r in read_parked() if r.get('label') != args.label]
    rows.append({'label': args.label, 'state': args.state, 'priority': args.priority, 'machine': args.machine,
                 'worker': args.worker, 'boundary': args.boundary, 'kind': args.kind, 'at': time.time(),
                 'brief': args.brief, 'owner': args.owner, 'where': args.where})
    path = parked_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_rows(path, rows)
    print('parked %s (%s, %s) on %s' % (args.label, args.state, args.priority, args.machine or 'any machine'))
    return 0


def cmd_unpark(args):
    rows = read_parked()
    kept = [r for r in rows if r.get('label') != args.label]
    _write_rows(parked_path(), kept)
    print('unparked %d row(s) labelled %s' % (len(rows) - len(kept), args.label))
    return 0 if len(kept) != len(rows) else 1


def cmd_fill(args):
    """Which parked task to resume or place now. Run at every orchestrator turn boundary and status check; it
    reads live load once and decides, it never waits or polls (no daemon)."""
    import fcntl
    import time
    data = read_registry()
    path = reservations_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        loads, _ = live_loads(data)
        now_ts = time.time()
        apply_reservations(data, loads, now_ts)
        try:
            window = json.loads(fill_window_path().read_text())
        except (OSError, ValueError):
            window = {}
        parked = read_parked()
        picks, notes, window = fill_decision(data['machines'], loads, parked, _held(now_ts), window, now_ts)
        if not args.dry_run:
            _write_rows(fill_window_path(), window)
            done = {p['label'] for p in picks}
            _write_rows(parked_path(), [r for r in parked if r.get('label') not in done])
            for p in picks:
                if p['state'] == 'paused':  # a queued pick is charged by its own `place`
                    reserve([{'name': p['to']}], now_ts, {'priority': p['priority']}, p['label'])
    if args.json:
        print(json.dumps({'picks': picks, 'notes': notes}, indent=2))
    else:
        for p in picks:
            if p['state'] == 'paused':
                print('resume: %s on %s (%s): hc send %s "resume heavy"' % (
                    p['label'], p['to'], p['priority'], p.get('worker') or '<its worker address>'))
            else:
                print('place: %s (%s): machine_allocator.py place --prefer %s --priority %s --label "%s"%s%s --json'
                      % (p['label'], p['priority'], p['to'], p['priority'], p['label'],
                         ' --boundary %s' % p['boundary'] if p.get('boundary') else '',
                         ' --kind %s' % p['kind'] if p.get('kind') else ''))
        for name, why in sorted(notes.items()):
            print('hold %s: %s' % (name, why))
    return 0 if picks else 1


def cmd_record(args):
    sample = {'at': now(), 'mode': args.mode, 'kind': args.kind, 'seconds': args.seconds,
              'load_per_core': args.load_per_core, 'os': args.os, 'steal_percent': args.steal}
    sample['clean'] = clean(sample)
    path = timing_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as handle:
        handle.write(json.dumps(sample) + '\n')
    print('recorded %s %.1fs%s' % (args.mode, args.seconds, '' if sample['clean'] else ' (busy: excluded)'))
    return 0


def cmd_recommend(args):
    print(json.dumps(recommend(read_samples(), args.kind)))
    return 0


def cmd_should_move(args):
    data = read_registry()
    loads, _ = live_loads(data)
    task = {'boundary': args.boundary, 'kind': args.kind, 'size': args.size, 'agent': args.agent,
            'stage': getattr(args, 'stage', 'all'), 'needs': parse_needs(getattr(args, 'needs', None)),
            'priority': getattr(args, 'priority', 'normal')}
    handoff = args.handoff_s
    if handoff is None:
        import orchestrator_log
        handoff = orchestrator_log.handoff_median() or HANDOFF_SEED_S
    result = balance_decision(data['machines'], loads, task, args.source, args.state, args.remaining_s,
                              args.checkpoint_clean, args.saturated_for_s, args.pinned, handoff)
    print(json.dumps(result, indent=2))
    return 0 if result['move'] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('register')
    p.add_argument('--name', required=True)
    p.add_argument('--local', action='store_true')
    p.add_argument('--ssh')
    p.add_argument('--herdr')
    p.add_argument('--boundary', required=True, choices=('work', 'personal', 'shared'))
    p.add_argument('--sub', action='append')
    p.add_argument('--runs')
    p.add_argument('--role', choices=ROLES, default='worker', help='orchestrator (one per fleet) or worker')
    p.add_argument('--cpu-budget', type=float, help='sustained share of vCPUs a burstable VPS may use (0..1), '
                   'e.g. 0.5 for Hostinger KVM 2-8; see references/remote-machine-setup.md § CPU budget')
    p.set_defaults(fn=cmd_register)
    p = sub.add_parser('cpu-slice', help="print, or with --apply set, this machine's user-slice CPUQuota from its cpu_budget")
    p.add_argument('--apply', action='store_true')
    p.set_defaults(fn=cmd_cpu_slice)
    p = sub.add_parser('audit')
    p.add_argument('--name')
    p.set_defaults(fn=cmd_audit)
    p = sub.add_parser('show', help='every machine with its role; exit 1 unless exactly one is the orchestrator')
    p.set_defaults(fn=cmd_show)
    p = sub.add_parser('role', help="this machine's role (orchestrator or worker)")
    p.set_defaults(fn=cmd_role)
    p = sub.add_parser('set-role', help='set a machine\'s role; setting a new orchestrator makes the old one a worker')
    p.add_argument('--name', required=True)
    p.add_argument('--role', required=True, choices=ROLES)
    p.set_defaults(fn=cmd_set_role)
    p = sub.add_parser('status')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser('place')
    p.add_argument('--boundary', required=True, choices=('work', 'personal'))
    p.add_argument('--kind', default='general', choices=sorted(KINDS))
    p.add_argument('--size', default='small', choices=('small', 'big'))
    p.add_argument('--agent', default='claude', choices=('claude', 'codex'))
    p.add_argument('--count', type=int, default=1)
    p.add_argument('--stage', default='all', choices=('all', 'code', 'native'),
                   help='code: the non-native stages of an ios/android task (edits, tests, review, CI, PR) place '
                        'anywhere; native: the simulator/emulator step only')
    p.add_argument('--json', action='store_true')
    p.add_argument('--dry-run', action='store_true', help='answer without reserving the slots')
    p.add_argument('--needs', help='comma list: a capability (headless-browser, docker, ...), connector:<cap>, '
                   'login:<cli> or browser-session; connector:<cap>.read, login:<cli>:read and browser-session:read '
                   'are brokered to the orchestrator when a worker lacks them')
    p.add_argument('--label', help='what the task is, shown by balance-audit')
    p.add_argument('--prefer', help="the machine Simon named (\"on remote\", \"on this machine\"): first choice while "
                   'under its busy line, never a cap; spills to a machine under its own line once it is not')
    p.add_argument('--priority', choices=PRIORITIES,
                   help='high: first claim on the least-loaded eligible machine, orchestrator included; low: workers '
                        'first, the orchestrator last and never while high work waits; default: from --label')
    p.add_argument('--measure', action='store_true',
                   help='a timing or performance run: only a machine under its busy line; never a saturated one')
    p.add_argument('--wait-min', type=float, default=0,
                   help='when every eligible machine is busy, re-read live load every %ds for up to this many '
                        'minutes and place as soon as one has headroom (exit 75 if none did)' % PLACE_RETRY_S)
    p.set_defaults(fn=cmd_place)
    p = sub.add_parser('should-move', help='exit 0 and name the target when moving a task off a saturated machine '
                       'beats staying; exit 1 to stay')
    p.add_argument('--from', dest='source', required=True)
    p.add_argument('--boundary', required=True, choices=('work', 'personal'))
    p.add_argument('--kind', default='general', choices=sorted(KINDS))
    p.add_argument('--size', default='small', choices=('small', 'big'))
    p.add_argument('--agent', default='claude', choices=('claude', 'codex'))
    p.add_argument('--remaining-s', type=float, required=True, help='estimated seconds of work left')
    p.add_argument('--pinned', help='why it may not move: a held lease or simulator, mid-push, mid-merge')
    p.add_argument('--handoff-s', type=float, help='default: the measured median, else %d' % HANDOFF_SEED_S)
    p.add_argument('--state', default='running', choices=('queued', 'running'),
                   help='queued: steal it off a saturated machine; running: let it finish unless long, checkpointed '
                        'and the source saturated a while')
    p.add_argument('--needs')
    p.add_argument('--checkpoint-clean', action='store_true', help='committed and pushed, no live stack, simulator or port')
    p.add_argument('--saturated-for-s', type=float, default=0, help='how long the source has been over its busy line')
    p.add_argument('--priority', default='normal', choices=PRIORITIES,
                   help='low: leave the orchestrator for a worker that can take it; high: leave a machine past its '
                        'busy line for one under its line (a running task needs --checkpoint-clean)')
    p.set_defaults(fn=cmd_should_move)
    p = sub.add_parser('release', help='end the priority hold of a finished task placed with --label; exit 1 if none')
    p.add_argument('--label', required=True)
    p.set_defaults(fn=cmd_release)
    p = sub.add_parser('park', help='record a paused or queued heavy task for `fill` to resume when capacity frees')
    p.add_argument('--label', required=True)
    p.add_argument('--state', required=True, choices=('paused', 'queued'))
    p.add_argument('--priority', default='normal', choices=PRIORITIES)
    p.add_argument('--machine', help='where a paused task runs (required for paused); omit for a queued task')
    p.add_argument('--worker', help='the paused worker\'s hc address, for the resume line')
    p.add_argument('--boundary', choices=('work', 'personal'))
    p.add_argument('--kind', choices=sorted(KINDS))
    p.add_argument('--brief', help='the self-contained brief a worker starts from (bin/work_queue.py next prints it)')
    p.add_argument('--owner', help='who owns the deliverable: the hc address of the worker whose follow-up it is')
    p.add_argument('--where', default='any', choices=WHERE,
                   help='mac: iOS/Xcode, phone walks, prod or Stripe-test logins only the Mac holds; any: server-ok')
    p.set_defaults(fn=cmd_park)
    p = sub.add_parser('unpark', help='drop a parked task (finished, cancelled or resumed by hand)')
    p.add_argument('--label', required=True)
    p.set_defaults(fn=cmd_unpark)
    p = sub.add_parser('fill', help='name at most one parked task per machine to resume or place now: the machine '
                       'free with a reserve slot on two reads a window apart; exit 0 with picks, 1 with none')
    p.add_argument('--json', action='store_true')
    p.add_argument('--dry-run', action='store_true', help='decide without recording the window or the picks')
    p.set_defaults(fn=cmd_fill)
    p = sub.add_parser('balance-audit', help='per machine: role, capabilities, logins, live state; flags Linux-capable '
                       'work on the orchestrator while a worker has room (exit 1 when any is flagged)')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=cmd_balance_audit)
    p = sub.add_parser('split', help='exit 0 when the slices should run split across machines, else 1')
    p.add_argument('--slices', required=True, help='JSON list of {name, files, est_s}')
    p.set_defaults(fn=lambda a: (lambda r: (print(json.dumps(r, indent=2)), 0 if r['split'] else 1)[1])(
        split_decision(json.loads(a.slices))))
    p = sub.add_parser('record')
    p.add_argument('--mode', required=True, choices=('whole', 'split'))
    p.add_argument('--kind', default='general')
    p.add_argument('--seconds', type=float, required=True)
    p.add_argument('--load-per-core', type=float, required=True)
    p.add_argument('--os', required=True)
    p.add_argument('--steal', type=float, default=None)
    p.set_defaults(fn=cmd_record)
    p = sub.add_parser('recommend')
    p.add_argument('--kind', default='general')
    p.set_defaults(fn=cmd_recommend)
    args = parser.parse_args(argv)
    if args.cmd == 'register' and not args.local and not args.ssh:
        parser.error('register needs --local or --ssh')
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
