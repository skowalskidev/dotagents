#!/usr/bin/env python3
"""Place agent tasks across machines: hard filters first, then capacity-weighted, load-aware scoring.

The registry of machines is LOCAL DATA outside this public repo: `machineRegistry` in
identity.local.json, default ~/.config/agents/machines.json (mode 600). Each machine:

  {"name": "mac", "local": true, "herdr": null, "ssh": null, "boundary": "personal",
   "subscriptions": [{"agent": "claude", "boundary": "work"}, {"agent": "codex", "boundary": "personal"}],
   "runs": null, "audit": {...host_platform --audit-json...}, "audited_at": "2026-12-01T10:00:00Z"}

Commands (all read-only on the machines; only the registry and the timing log are written):
  register --name N [--local | --ssh ALIAS] [--herdr NAME] --boundary work|personal|shared
           [--sub claude:work ...] [--runs work,personal]
  audit [--name N]            capability audit (platform + hardware) into the registry
  status [--json]             live load of every machine, busy or free, slots
  place --boundary B [--kind general|ios|android] [--stage all|code|native] [--size small|big] [--agent claude|codex]
        [--count N] [--json]  THE entry point for every caller (skills, orchestrators): which
                              machine(s) take the task, with the reason for every refused or busy
                              machine; exit 3 = refused, 75 = all busy
  record --mode whole|split --seconds S --load-per-core L --os OS [--kind K]
  recommend [--kind K]        whole-task-per-machine or split, from clean measured runs

Rules, in order (references/parallelization.md § Place tasks across machines):
1. Hard filters: reachable; platform capability (ios needs ios-simulator, android needs
   android-emulator); boundary (a personal task runs only on personal or shared machines, a work task
   on work, shared or personal machines unless `runs` narrows it); subscription (the machine holds a
   login of the task's agent whose boundary equals the task's: billing never crosses).
2. Busy: load per core at or over BUSY_LOAD_PER_CORE[os], CPU steal over BUSY_STEAL_PERCENT, or
   available RAM under SLOT_RAM_GIB. A busy machine takes no new task.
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
STRONG_STRENGTH = 0.5   # at least half the strongest eligible machine's cores-and-RAM score
KINDS = {'general': None, 'ios': 'ios-simulator', 'android': 'android-emulator'}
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


def reservations_path():
    return registry_path().with_name('reservations.json')


def _reserved(now_ts):
    try:
        rows = json.loads(reservations_path().read_text())
    except (OSError, ValueError):
        return []
    return [r for r in rows if r['expires'] > now_ts]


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


def reserve(placements, now_ts):
    path = reservations_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = _reserved(now_ts) + [{'name': p['name'], 'expires': now_ts + RESERVE_MINUTES * 60}
                                for p in placements]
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


def probe_audit(machine):
    value, fixed = _fixture(machine, 'audit')
    if fixed:
        return value
    if machine.get('local'):
        return dict(host_platform.probe(), hardware=host_platform.hardware())
    return _remote(machine, '--audit-json')


def probe_load(machine):
    value, fixed = _fixture(machine, 'load')
    if fixed:
        return value
    if machine.get('local'):
        return host_platform.load()
    return _remote(machine, '--load-json')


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


def busy_reason(machine, load):
    """Why a machine takes no new work now, or None. CPU idle now decides CPU when measured; the load average is
    only the fallback, because it lags on Linux and counts I/O-blocked threads on macOS."""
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
THRESHOLDS = {'running_min_remaining_s': 1800, 'running_min_saturated_s': 600, 'split_min_slice_s': 900,
              'busy_swap_mib_s': host_platform.SWAP_THRASH_MIB_S, 'busy_idle_percent': 15,
              'park_idle_min': 30, 'park_batch': 4, 'park_settle_s': 20, 'park_min_gain_gib': 0.1, 'busy_psi_memory': 20}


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


def place(machines, loads, task, count=1):
    """machines: registry entries; loads: name -> load dict or None (unreachable).

    Returns {"placements": [...], "refused": {name: reason}, "busy": {name: reason}, "fallback": bool}.
    """
    refused, busy, eligible = {}, {}, []
    for machine in machines:
        load = loads.get(machine['name'])
        if load is None:
            refused[machine['name']] = 'unreachable'
            continue
        reason = hard_filter(machine, task)
        if reason:
            refused[machine['name']] = reason
            continue
        eligible.append((machine, dict(load)))
    result = {'placements': [], 'refused': refused, 'busy': busy, 'fallback': False, 'saturated': False}
    if not eligible:
        return result
    max_cores = max(m['audit']['hardware']['cores'] for m, _ in eligible)
    max_ram = max(m['audit']['hardware']['ram_gib'] or 0 for m, _ in eligible) or 1
    # Objective (Simon, 2026-12-02): maximise completed work. Both machines maxed is fine; one saturated while the
    # other has headroom is not. So: a machine with headroom always wins (least-loaded placement); when EVERY
    # eligible machine is CPU-saturated and none thrashes, place on the least saturated rather than queue; a
    # thrashing machine never takes new work.
    for _ in range(count):
        free, weak_free, maxed = [], [], []
        for machine, load in eligible:
            hw = machine['audit']['hardware']
            reason = busy_reason(machine, load)
            strength = 0.5 * hw['cores'] / max_cores + 0.5 * (hw['ram_gib'] or 0) / max_ram
            limit = BUSY_LOAD_PER_CORE.get(machine['audit'].get('os'), 1.0)
            entry = (headroom(load, hw, limit), strength, machine, load)
            if reason:
                busy[machine['name']] = reason
                if not thrash_reason(load):
                    maxed.append(entry)
                continue
            busy.pop(machine['name'], None)
            (free if task['size'] == 'small' or strength >= STRONG_STRENGTH else weak_free).append(entry)
        pool = free or weak_free or maxed
        if not pool:
            break
        if not free and weak_free:
            result['fallback'] = True
        if not free and not weak_free:
            result['saturated'] = True
        score, strength, machine, load = max(pool, key=lambda e: (e[0], e[1], e[2]['name']))
        result['placements'].append({'name': machine['name'], 'herdr': machine.get('herdr'),
                                     'local': bool(machine.get('local')), 'score': round(score, 3),
                                     'strength': round(strength, 3),
                                     'load_per_core': load['load_per_core'],  # the live reading it was picked at
                                     'login': {'agent': task['agent'], 'boundary': task['boundary']}})
        charge(load, machine['audit']['hardware'])
    return result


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
                     or abs((hw.get('ram_gib') or 0) - (load.get('ram_gib') or 0)) > 1):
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
    audit(machine)
    data['machines'].append(machine)
    write_registry(data)
    print('registered %s (%s)%s' % (args.name, args.boundary, '' if machine.get('audit') else '; audit failed'))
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
    while True:
        data = read_registry()
        path = reservations_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + '.lock', 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # one placement at a time per registry
            loads, _ = live_loads(data)
            now_ts = time.time()
            apply_reservations(data, loads, now_ts)
            task = {'boundary': args.boundary, 'kind': args.kind, 'size': args.size, 'agent': args.agent,
                    'stage': getattr(args, 'stage', 'all')}
            result = place(data['machines'], loads, task, args.count)
            if not args.dry_run:
                reserve(result['placements'], now_ts)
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
                'stage': getattr(args, 'stage', 'all')}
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
    p.set_defaults(fn=cmd_register)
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
    p.add_argument('--checkpoint-clean', action='store_true', help='committed and pushed, no live stack, simulator or port')
    p.add_argument('--saturated-for-s', type=float, default=0, help='how long the source has been over its busy line')
    p.set_defaults(fn=cmd_should_move)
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
