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
  set-state --name N --state setup|ready [--pass-table FILE]
                              a registered machine starts in setup and takes only place --setup jobs; ready needs
                              the verify pass table with every row PASS
  audit [--name N] [--suspect-speed REASON]  read-only hardware audit; suspect remote only: bounded CPU-duty probe
  cpu-score --model MODEL --single-core-score N --source-url GB6_URL  cache a published GB6 model score
  status [--json]             live load of every machine, busy or free, slots
  place --boundary B [--kind general|ios|android] [--stage all|code|native] [--size small|big] [--agent claude|codex]
        [--prefer MACHINE] [--priority live|high|normal|low] [--measure [--quiet]] [--count N] [--json]  THE entry point for every caller (skills, orchestrators): which
                              machine(s) take the task, with the reason for every refused or busy
                              machine; exit 3 = refused, 75 = all busy
  release --label L           end the priority hold of a finished high or low task
  route --label L [--workers FILE] [--holder ADDR] [--json]
                              where a live item (Simon waiting on it now) goes: the stack holder or an idle agent,
                              never one inside a long step, else the orchestrator itself; records the send
  ack --label L               the agent acknowledged the live item (records its queued seconds)
  live-check [--json]         live items sent LIVE_ACK_S ago with no ack: re-route each to the orchestrator; exit 1
  ab-plan --runs N [--seed S] interleaved A/B order for a timing comparison on a loaded machine (ABBA blocks)
  ab-verdict --a FILE --b FILE [--tolerance 0.02]
                              paired comparison of interleaved runs: median B/A ratio, B-faster share, no-slower
  priority-job --machine M --label L [--hours 2] [--clear]
                              a priority job of the Orchestrator runs there: full for every other queue row until then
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
  set-priority --worker ADDR --machine M [--priority P | --label L] [--cwd PATH] [--clear]
                              a running worker's priority (Simon's word, a merge order, the dispatch class)
  hold-sync [--dry-run]       on each capped machine (over its CPU budget, overloaded or thrashing) write a hold:
                              heavy steps below the top priority in flight wait; lift it under the line; print
                              offload lines for top-priority workers there (fill runs it every turn boundary)
  hold-wait [--priority P] [--what W] [--max-min 60]
                              local-capacity.py run calls it before each heavy step: wait with a wait beacon while
                              the hold applies; exit 0 to go, 75 after --max-min
  profile --name N [--dedicated on|off] [--cpu-budget SHARE]   update an existing machine without resetting readiness

Rules, in order (references/parallelization.md § Place tasks across machines):
1. Hard filters: reachable; platform capability (ios needs ios-simulator, android needs
   android-emulator); boundary (a personal task runs only on personal or shared machines, a work task
   on work, shared or personal machines unless `runs` narrows it); subscription (the machine holds a
   login of the task's agent whose boundary equals the task's: billing never crosses).
2. Busy (a `dedicated` machine skips the CPU lines: memory, steal and its budget only): on Linux, load per core at or over
   BUSY_LOAD_PER_CORE, CPU steal over BUSY_STEAL_PERCENT, or available RAM under SLOT_RAM_GIB. A Mac is busy only at
   critical kernel pressure; past a line or count of ours it starts one at a time (next_start_reason). A busy machine
   takes no new task. A machine with a provider CPU budget
   (`cpu_budget` below 1) takes nothing once its 15-minute load per core reaches the budget. A Linux worker with
   budget 1 uses full CPU capacity and backs off on measured steal over 10% or memory/swap pressure.
3. Score inside a tier = scarcest live headroom x normalized CPU capacity (LeastAllocated with
   heterogeneous CPU bandwidth). Capacity = physical cores x published Geekbench 6 single-core score;
   clock is the last fallback. Strength weighs capacity and RAM equally. Unknown speed is explicit.
   High/live work takes the fastest per-core CPU with headroom, aggregate capacity breaking ties;
   the weakest worker fills last (rule 4). Placements still book logical CPU threads and RAM.
4. Agent cap (agent_cap): a server takes one more agent, at any priority, while its measured memory holds one more heavy
   job beside what the starts of the last minutes, and at its size two of the agents already there, may grow to, one start at a time and
   never past twice its size at work (agent_ceiling); the orchestrator machine holds a fixed number. The next job waits in
   the queue. A weak machine (strength < STRONG_STRENGTH) fills after the strong workers and takes small jobs only (job_size); a big one waits unless no strong machine can ever take it.
5. --count N places one at a time, adding each placement's expected load before the next. A server takes one of them per
   call (rule 4) and the orchestrator machine what its slots hold; the rest waits in the queue. Each placement is
   reserved for RESERVE_MINUTES under a file lock, so two concurrent `place` calls never claim the same last slot (--dry-run reserves nothing).
6. Each placement names the login to start the agent with (agent + boundary), so billing matches.
7. Default placement: the always-on worker takes every task or stage this filter lets it run, not only on a
   pause; the orchestrator keeps Mac-only stages and work Simon drives. Overflow waits in the remote
   machine's own queue (references/parallelization.md § Place tasks across machines). worker_launch.py
   re-checks the login boundary live on the chosen machine before it starts the session.
"""
import argparse
import datetime
import json
import fcntl
import hashlib
import itertools
import time
import uuid
from contextlib import contextmanager, suppress
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import admission_pacing  # noqa: E402
import finish_time  # noqa: E402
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
BUSY_STEAL_PERCENT = 15  # clean timing samples only; admission uses sustained unusable contention
UNUSABLE_STEAL_PERCENT = 60
UNUSABLE_STEAL_WINDOW_S = 300  # sustained contention, not a transient sample
FULL_BUDGET_STEAL_PERCENT = UNUSABLE_STEAL_PERCENT
# A local sustained CPU budget: `cpu_budget` is the allowed share of the machine's vCPUs (0..1).
# The same value sets the user's systemd CPUQuota. Below 1 the existing load/core budget still applies;
# at 1 a Linux worker uses measured steal and memory/swap backoff instead of a guessed load entitlement.
# Steal may also be shared-host contention, so it does not by itself prove a provider throttle. What a provider's machine knows about its own limits
# is that machine's answer (`room` in its reading), never a figure here.
CPU_BUDGET_SLICE = 'user-%d.slice'
# A DEDICATED machine (`dedicated: true` on its registry entry) is an agent/build box nobody works at: it runs flat
# out the way CI runners and build farms do, sized by CPU AND memory. Gradle defaults workers to the CPU count
# (https://docs.gradle.org/current/userguide/build_environment.html) and Bazel limits concurrent actions by the
# CPU and RAM each needs against --local_resources (https://bazel.build/reference/command-line-reference), so the
# slot count is min(cores, (RAM - reserve) / DEDICATED_HEAVY_JOB_GIB): jobs = cores only while RAM covers them.
# Evidence (2026-12-11): asus, 4 cores and 7.1 GiB, ran three heavy suites at once and the kernel OOM-killed npm ci
# (swap-out 26 MB/s, 106 MB free, load 16); PSI and free RAM read at admission missed it because each job's memory
# grows after it starts. Measured on asus the same day (Pss + SwapPss per job): next build 1.5-2.0 GiB, site/web
# vitest 1.1 GiB, a deno test matrix 4.4 GiB; npm ci about 2-2.5 GiB. So 2.5 GiB per heavy job: asus gets 2.
# The back-off signal stays memory, not CPU: Linux PSI memory stall (https://docs.kernel.org/accounting/psi.html;
# systemd-oomd acts at 60% for 30 s, https://www.freedesktop.org/software/systemd/man/latest/oomd.conf.html), swap
# paging and available RAM, as a second guard behind the slot count. So a dedicated machine is never busy for CPU
# idle alone. It takes work within its backlog ceiling, slots and thrash_reason (swap paging, PSI memory some avg10 at busy_psi_memory, available RAM under
# DEDICATED_MIN_AVAILABLE_GIB or DEDICATED_MIN_AVAILABLE_SHARE of RAM), plus overload_reason (run queue 1.5x cores
# regardless of idle CPU). A provider cpu_budget still binds first (credits are the provider's throttle, not ours).
# Simon 2026-12-11: "this is a laptop in my house that I have dedicated to doing this ... just max it out"; evidence:
# asus (4 cores, 7 GiB) read slots=1 and deferred every heavy step at CPU idle under 20% while PSI memory was 0.
# Simon's daily Mac stays on the conservative profile (no `dedicated`).
DEDICATED_MIN_AVAILABLE_GIB = 1.0
DEDICATED_MIN_AVAILABLE_SHARE = 0.10
DEDICATED_HEAVY_JOB_GIB = 2.5
# A Linux orchestrator takes Linux-capable work only while its load is under its core count, and a Mac past it only
# what no free server can, one start at a time (30 Dec). The line began on the Mac (Simon 2026-12-08: "my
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
PRIORITY_JOB_MAX_HOURS = 24  # a written-down priority job always ends by itself
# ONE priority model for placement, preemption and resume (references/parallelization.md § Place tasks across machines).
# live: Simon is waiting on it in real time (a live walk, a preview he is looking at, a fix he just reported); it
# ranks above high, places like high, never queues behind a long step (route_live) and is acknowledged within
# LIVE_ACK_S or re-routed to the orchestrator itself (live_overdue).
PRIORITIES = ('live', 'high', 'normal', 'low')
LEVEL_ORDER = {'live': -1, 'high': 0, 'normal': 1, 'low': 2}
URGENT = ('live', 'high')  # the levels that take the fastest eligible machine first and make held low work yield
LIVE_ACK_S = 120  # Simon 2026-12-09: a live fix sat 68 min behind a worker's 9-minute build loop


def urgent(level):
    return level in URGENT


# Priority at dispatch (references/parallelization.md § Place tasks across machines, the classification table).
# `place` takes --priority from the orchestrator's judgement; with none it reads the --label against these words.
LIVE_WORDS = ('live walk', 'live preview', 'simon is waiting', 'simon waiting', 'walking now', 'on the call')
HIGH_WORDS = ('p0', 'p1', 'urgent', 'tonight', 'asap', 'blocking', 'blocks merge', 'hotfix', 'incident')
LOW_WORDS = ('sre', 'upkeep', 'maintenance', 'bot', 'cleanup', 'backlog', 'config learning', 'config-learning',
             'nightly', 'reaper', 'green pr', 'already green', 'verify green', 'recheck', 'housekeeping')


# Work that starts a local stack, a browser, an emulator or a whole suite, read from the brief. On the 226 jobs of
# 22 Dec 2026 the jobs without these words ran 1.6 min at the median, the ones with them 23 to 33 min.
BIG_JOB = re.compile(
    r"local stack|dev stack|supabase start|next dev|npm run local|\bplaywright\b|\be2e\b|end.to.end|"
    r"browser (?:walk|proof|run)|\bwalk(?:s|ed|through)?\b|screenshots?|\bvideos?\b|preview|full (?:test )?suite|"
    r"android|emulator|automated-full-matrix|full-detailed-workflow|"
    r"sk:ship-(?:finish-line|screenshot|preview|pr\b|report)", re.I)


def job_size(brief):
    """'big' when the brief asks for a local stack, a browser or a whole suite, else 'small'. A brief may be its
    file's path."""
    text = str(brief or '')
    if text and len(text) < 1024 and '\n' not in text:
        try:
            text = Path(text).expanduser().read_text(errors='replace')
        except (OSError, ValueError):
            pass
    return 'big' if BIG_JOB.search(text.split('<!-- connector-catalog -->')[0]) else 'small'



def placement_wait(result, elapsed):
    """A bounded wait says how long it has lasted; it never changes admission or invents a split."""
    reasons = '; '.join('%s %s' % kv for kv in sorted(result['busy'].items()))
    return 'waiting for headroom (%ds elapsed): %s' % (max(0, int(elapsed)), reasons)


def classify_priority(label, merge_prs=()):
    """(priority, reason) from a task label when the caller passed no --priority: live words, then a PR number with
    a live merge order of Simon's (merge_order_prs: "#123", "PR 123", "pull/123"), then high words, then low words,
    else normal. A word matches on whole-word boundaries, so 'bot' never matches 'robot'."""
    import re
    text = (label or '').lower()

    def word(words):
        return next((w for w in words if re.search(r'(?<![a-z0-9])%s(?![a-z0-9])' % re.escape(w), text)), None)
    hit = word(LIVE_WORDS)
    if hit:
        return 'live', 'label names "%s"' % hit
    pr = next((n for n in sorted(merge_prs) if re.search(r'(?:#|pr ?|pull/)%s(?![0-9])' % re.escape(n), text)), None)
    if pr:
        return 'high', 'live merge order on #%s' % pr
    for level, words in (('high', HIGH_WORDS), ('low', LOW_WORDS)):
        hit = word(words)
        if hit:
            return level, 'label names "%s"' % hit
    return 'normal', 'no priority word in the label' if text else 'no label and no --priority'


def reservations_path():
    return registry_path().with_name('reservations.json')


def _rows(now_ts):
    """Every live reservation row: its load charge unexpired, its priority hold (high or low work) or its growth (young) still on."""
    try:
        rows = json.loads(reservations_path().read_text())
    except (OSError, ValueError):
        return []
    return [r for r in rows if max(r.get('expires', 0), r.get('hold', 0), r.get('young', 0)) > now_ts]


def _reserved(now_ts):
    """Rows whose load charge is unexpired (RESERVE_MINUTES): these are added to the live load."""
    return [r for r in _rows(now_ts) if r.get('expires', 0) > now_ts]


def _held(now_ts):
    """Rows of high or low work placed within PRIORITY_HOLD_MINUTES and not released: where each priority runs.
    place() reads them so low work yields to high work and never takes the fast machine while high work waits."""
    return [r for r in _rows(now_ts) if r.get('hold', 0) > now_ts]


def apply_reservations(data, loads, now_ts):
    """Add each unexpired placement's expected load, so two `place` calls never claim one slot. A booking stands in
    for memory the probe cannot see yet: once its worker has started, working or idle at its prompt, the live
    reading holds its real use and charging it again counts it twice (2026-12-22: 12.0 GiB booked for idle watchers
    refused a server with 13.4 of 15.6 GiB available). What that worker may still grow to is no use yet: it counts as a
    young one until YOUNG_MINUTES after its placement, for the agent cap alone (agent_room_gib)."""
    def seen(row, load):
        """'working', 'idle' or '' for the worker a booking names."""
        worker = (row.get('task') or {}).get('worker_name')
        return worker and ('working' if worker in load.get('active_worker_names', []) else
                           'idle' if worker in load.get('idle_worker_names', []) else '')

    for row in _rows(now_ts):
        load = loads.get(row['name'])
        if load and row.get('young', 0) > now_ts and (seen(row, load) or row.get('expires', 0) <= now_ts):
            load['young_workers'] = load.get('young_workers', 0) + 1   # at work, at its prompt, or never seen: 15 minutes for each
            load['young_unseen'] = load.get('young_unseen', 0) + (not seen(row, load))
            load['young_idle'] = load.get('young_idle', 0) + (seen(row, load) == 'idle')
    for row in _reserved(now_ts):
        load = loads.get(row['name'])
        try:
            hw = find(data, row['name'])['audit']['hardware']
        except (SystemExit, KeyError, TypeError):
            continue
        if load and not seen(row, load):
            charge(load, hw)


def refusal_reading(memory, load_1m, cores, swap_io_mib_s):
    """What a refused heavy step on this machine was judged on, for its telemetry row: measured available RAM and
    paging, the GiB still booked for placements, and the working/idle agent split. Unreadable parts are None."""
    data = read_registry()
    machine = next((m for m in data.get('machines', []) if m.get('local')), None)
    load = dict(memory, load_per_core=load_1m / cores, cores=cores)
    census = worker_census(data) if machine else None
    if census:
        note_workers(load, machine['name'], census)
        apply_reservations(data, {machine['name']: load}, time.time())
    available = memory.get('mem_available_gib')
    known = census is not None and available is not None
    return dict(available_gib=None if available is None else round(available, 1),
                committed_gib=round(load.get('reserved_workers', 0) * SLOT_RAM_GIB, 1) if known else None,
                paging_mib_s=None if swap_io_mib_s is None else round(swap_io_mib_s, 2),
                working_agents=load.get('active_workers'), idle_agents=load.get('idle_workers'))


def charge(load, hw, *, reserve_ram=True, ram_gib=SLOT_RAM_GIB):
    """Book one placed session's expected use on a live reading: SLOT_CORES of CPU (load per core up, idle down)
    and `ram_gib` of memory, so the next decision sees it before the probe does."""
    load['reserved_workers'] = load.get('reserved_workers', 0) + 1
    load['load_per_core'] = round(load['load_per_core'] + SLOT_CORES / hw['cores'], 12)
    if load.get('cpu_idle_percent') is not None:
        load['cpu_idle_percent'] = round(max(0.0, load['cpu_idle_percent'] - 100.0 * SLOT_CORES / hw['cores']), 1)
    if reserve_ram and type(load.get('mem_available_gib')) in (int,float):
        load.setdefault('measured_mem_available_gib',load['mem_available_gib'])
        load['mem_available_gib'] = round(load['mem_available_gib'] - ram_gib, 1)


# ---------- admission pacing: a bounded ramp toward the target CPU band (bin/admission_pacing.py) ----------
def pacing_path():
    return registry_path().with_name('admission-pacing.json')


def read_pacing():
    try:
        value = json.loads(pacing_path().read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_pacing(state):
    try:
        pacing_path().parent.mkdir(parents=True, exist_ok=True)
        atomic_file.write_text(pacing_path(), json.dumps(state), mode=0o600)
    except OSError:
        pass  # pacing is advisory state: a write failure leaves the hard lines in charge, never blocks a placement


def pacing_on():
    return os.environ.get('AGENT_ADMISSION_PACING', 'on') != 'off'


def pace_allowance(machine, row, now_ts, t):
    """(starts left, why none); a Mac has no band: past a line of ours it goes one start at a time (next_start_reason)."""
    return (None, None) if on_mac(machine) else admission_pacing.allowance(row, now_ts, t)


def apply_pacing(machines, loads, now_ts):
    """Fold each fresh native reading into its machine's pacing state and mark the reading with pace_left (slots
    this window) and pace_reason (why none). Runs on the RAW reading, before reservations are charged."""
    if not pacing_on():
        return loads
    t = thresholds()
    state = read_pacing()
    for machine in machines:
        load = loads.get(machine['name'])
        if not load or not machine.get('audit'):
            continue
        limit = BUSY_LOAD_PER_CORE.get(machine['audit'].get('os', 'linux'), 1.0)
        row = admission_pacing.observe(state.get(machine['name']), admission_pacing.used_share(load, limit),
                                       None if load_counts_io(machine, load) else load.get('load_per_core'), now_ts, t)
        state[machine['name']] = row
        load['pace_left'], load['pace_reason'] = pace_allowance(machine, row, now_ts, t)
        load['pace_util'], load['pace_zone'] = row.get('ewma'), admission_pacing.zone(row, t)
    _write_pacing(state)
    return loads


def record_admits(names, now_ts):
    if not names or not pacing_on():
        return
    state = read_pacing()
    for name in names:
        state[name] = admission_pacing.admit(state.get(name), now_ts)
    _write_pacing(state)


def reserve(placements, now_ts, task=None, label=None):
    path = reservations_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    hold = {}
    if task and task.get('priority') in ('live', 'high', 'low'):
        hold = {'hold': now_ts + PRIORITY_HOLD_MINUTES * 60}
    rows = _rows(now_ts) + [dict({'name': p['name'], 'expires': now_ts + RESERVE_MINUTES * 60, 'young': now_ts + YOUNG_MINUTES * 60,
                                  'task': task, 'label': label}, **hold) for p in placements]
    _write_rows(path, rows)
    record_admits([p['name'] for p in placements], now_ts)
    log_rows([{'t': 'placement', 'at': now(), 'epoch': now_ts, 'machine': p['name'],
               'os': p.get('os'), 'expected_throughput': p.get('expected_throughput'),
               'effective_capacity': p.get('effective_capacity'), 'free_cores': p.get('free_cores'),
               'priority': (task or {}).get('priority'), 'boundary': (task or {}).get('boundary')}
              for p in placements if p.get('os')])
    schedule_outcome_scan()


def schedule_outcome_scan():
    """Coalesce native placement evidence reads off the reservation and worker-start paths."""
    if os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE') or os.environ.get('AGENT_ALLOCATOR_HERDR_FIXTURE'):
        return
    folder = Path(__file__).resolve().parent
    try:
        # Start through exec: the one-shot collector must never inherit a launch/reservation
        # lock into its forked monitor. prompt_hook owns the worker limit and 30s timeout.
        proc = subprocess.Popen([sys.executable,str(folder/'prompt_hook.py'),'--defer','--',
                                 sys.executable,str(folder/'outcome_verification.py'),'scan'],
                                cwd=folder.parent, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
        with proc.stdin as stream:
            stream.write(b'{}')
    except (OSError,subprocess.SubprocessError):
        pass  # The placement event remains available to the next scheduled scan.


def _write_rows(path, rows):
    atomic_file.write_text(path, json.dumps(rows), mode=0o600)
    if Path(path).name == 'parked.json':
        import config_db
        config_db.share_items()


def timing_path():
    return Path(os.environ.get('AGENT_ALLOCATOR_TIMINGS',
                               os.path.expanduser('~/.local/state/agents/split-timings.jsonl')))


def sentence_sleep_intent(text, at, zone=None):
    """Recognize a complete present-tense order. Configuration, citations and relays do not match."""
    words = " ".join(text.strip().lower().replace("’", "'").split())
    words = words.rstrip(".!")
    if re.fullmatch(r"i(?:'m|m| am) (?:awake(?: now)?|up now)", words):
        return {"quiet": False}
    match = re.fullmatch(r"(?:good ?night|(?:i(?:'m|m| am) )?(?:going to sleep|(?:going|heading|off) to bed)(?: now)?)"
                         r"(?:[, ]+until (?:tomorrow (?:at )?)?(\d{1,2})(?::(\d{2}))?\s*(am)?)?", words)
    if not match:
        return None
    until = None
    if match[1]:
        h, minute = int(match[1]), int(match[2] or 0)
        if minute > 59 or h > 12 or (match[3] and not h) or (h == 12 and not match[3]):
            return None
        # Only the hub resolves this wall clock, using the user's configured IANA zone.
        from zoneinfo import ZoneInfo
        wall = datetime.datetime.fromtimestamp(at, ZoneInfo(zone) if zone else datetime.timezone.utc)
        wake = wall.replace(hour=h % 12, minute=minute, second=0, microsecond=0)
        if wake <= wall or "tomorrow" in words:
            wake += datetime.timedelta(days=1)
        until = wake.timestamp()
    return {"quiet": True, "until": until}


# Admission cues only; naming the configured quiet source also admits paraphrases.
SLEEP_CUE = re.compile(r"\b(?:sleep\w*|bed|night|tonight|goodnight|silent|fans?|loud\w*|nois\w*|quiet\w*|awake|woke|wake|morning|"
                       r"work\s*day|i(?:'m|m| am) up)\b", re.I)


def sleep_machine_aliases(data=None, source=None):
    """Cheap local identity/registry reads only; the existing private source remains authoritative."""
    try:
        if source is None:
            identity = Path(os.environ.get('AGENT_IDENTITY_FILE') or agents_home() / 'identity.local.json')
            source = (json.loads(identity.read_text()).get('sleepPlacement') or {}).get('source')
        if not isinstance(source,str) or not source.strip():
            return []
        machine = machine_alias(read_registry() if data is None else data,source) or {}
        return list(dict.fromkeys(v for v in (source,machine.get('name'),machine.get('herdr'),machine.get('ssh')) if v))
    except (OSError,ValueError,TypeError,AttributeError):
        return []


def sleep_cue(text, machines=None):
    import typed_messages
    words = typed_messages.own_text(text) if isinstance(text,str) else ''
    words = words.replace("’", "'")
    if SLEEP_CUE.search(words):
        return True
    names = sleep_machine_aliases() if machines is None else machines
    return any(re.search(r'(?<![\w.-])'+re.escape(name)+r'(?![\w.-])',words,re.I) for name in names)


def sleep_until(value, message, at, zone=None):
    """Resolve only an explicit quoted end time. Invalid or absent times keep quiet indefinite."""
    from zoneinfo import ZoneInfo
    flat = lambda t: " ".join(t.lower().replace("’", "'").split())
    if not isinstance(value, str) or not value or flat(value) not in flat(message):
        return None
    wall = datetime.datetime.fromtimestamp(at, ZoneInfo(zone) if zone else datetime.timezone.utc)
    duration = re.fullmatch(r"(?:in |for )?(\d+(?:\.\d+)?)\s*(minutes?|mins?|hours?|hrs?)", flat(value))
    if duration:
        amount = float(duration[1]) * (60 if duration[2].startswith('m') else 3600)
        return at + amount if amount > 0 else None
    clock = re.fullmatch(r"(?:until |till |at )?(tomorrow(?: at)? )?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", flat(value))
    if not clock:
        try:
            wake = datetime.datetime.fromisoformat(value.replace('Z','+00:00'))
            if wake.tzinfo is None:
                wake = wake.replace(tzinfo=wall.tzinfo)
            return wake.timestamp() if wake.timestamp() > at else None
        except ValueError:
            return None
    hour, minute = int(clock[2]), int(clock[3] or 0)
    if minute > 59 or (clock[4] and not 1 <= hour <= 12) or (not clock[4] and hour > 23):
        return None
    hour = hour % 12 + (12 if clock[4] == 'pm' else 0) if clock[4] else hour
    wake = wall.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if wake <= wall or clock[1]:
        wake += datetime.timedelta(days=1)
    return wake.timestamp()


def sleep_verdict_intent(verdict):
    data = verdict.get('data') or {}
    intent = data.get('intent') if isinstance(data,dict) else None
    if verdict.get('ok') is True and intent in ('sleep','wake','none'):
        return intent
    if verdict.get('ok') is False and intent in (None,'none'):
        return 'none'
    return None


def sleep_judge(words, machines, budget=None):
    """Ask at zero, one and five minutes per message; cache only definite verdicts."""
    import haiku_judge
    def ask():
        return haiku_judge.judge('sleep-words', {'message':words,'machines':list(machines)},timeout=15)
    if budget is None:
        return ask()
    directory, generation = budget
    with (directory/'sleep-judge.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        path = directory/f'sleep-judge-{generation}.json'
        state = read_quiet(path)
        if not state:
            state = dict(generation=generation,calls=0,first_at=time.time())
        if 'verdict' in state:
            return state['verdict']
        if state['calls'] >= 3:
            return dict(ok=None,source='budget',exhausted=True,reason='message model-call budget exhausted')
        if time.time() < state['first_at'] + (0,60,300)[state['calls']]:
            return dict(ok=None,source='budget',reason='waiting for the next message reading')
        state['calls'] += 1
        _write_rows(path,state)
        verdict = ask()
        if sleep_verdict_intent(verdict) is not None:
            state['verdict'] = verdict
            _write_rows(path,state)
        return dict(verdict,exhausted=state['calls'] == 3)


def sleep_intent(text, at, zone=None, machines=None, budget=None):
    """Judge native own words; keep unanswered paraphrases pending for the drainer."""
    import typed_messages
    words = typed_messages.own_text(text)
    machines = sleep_machine_aliases() if machines is None else machines
    if not sleep_cue(words,machines):
        return None
    verdict = sleep_judge(words,machines,budget)
    data = verdict.get('data') or {}
    intent = sleep_verdict_intent(verdict)
    if intent is not None:
        if intent == 'wake':
            return {'quiet': False}
        if intent == 'sleep':
            return {'quiet': True, 'until': sleep_until(data.get('until'), words, at, zone)}
        return None
    log_rows([dict(t='sleep-intent-fallback', at=now(), source=verdict.get('source','error'),
                   reason='shared reader gave no valid verdict; using sentence list')])
    return sentence_sleep_intent(words, at, zone) or ({'unread':True} if verdict.get('exhausted') else {'pending':True})


def native_sleep_words(frame, transcript):
    """Use the shared typed-message reader after the existing native origin/turn proof."""
    import human_record
    import typed_messages
    import agent_sends
    own = frame.get('own_message',typed_messages.own_text(frame['message']))
    if not own or agent_sends.not_his(own, str(transcript), at=datetime.datetime.fromisoformat(
            frame['ts'].replace('Z','+00:00')).timestamp()):
        return ''
    # The host reader carries timestamps; choose only this proven source event, never another turn.
    matches = [text for text, stamp in human_record._typed_stamped(str(transcript))
               if stamp == frame.get('typed_ts',frame['ts']) and typed_messages.own_text(text) == own]
    return matches[0] if len(matches) == 1 else ''


def quiet_active(order, at=None):
    return bool(order and order.get('quiet') and
                (order.get('until') is None or order['until'] > (time.time() if at is None else at)))


def quiet_order_path():
    return registry_path().with_name('sleep-order.json')


def read_quiet(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def codex_sleep_homes():
    import boundaries
    import pwd
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    identity = boundaries.identity(home / '.agents/identity.local.json')
    homes = {home / '.codex'}
    for profile in boundaries.profiles(identity):
        declared = boundaries.login_home(profile,'codex',identity)
        if declared:
            homes.add(Path(declared))
    return homes


def submit_matches(frame, reference):
    import hashlib
    if reference is None:
        return True
    at = datetime.datetime.fromisoformat(frame['ts'].replace('Z','+00:00')).timestamp()
    return (reference['submitted'] - 10 <= at <= reference['submitted'] + 60
            and hashlib.sha256(frame['message'].encode()).hexdigest() == reference['digest']
            and (not reference.get('turn_id') or frame.get('turn_id') == reference['turn_id']))


PROOF_TAIL = 64 << 20   # the end of a chat that is read first for a message just typed
PROOF_S = 600           # his own message is in the chat's file at once; one that is still not there after this long is not his


def native_sleep_frame(session, path, cwd, reference=None):
    """Find the submitted native event in its original turn, including after a later unrelated turn."""
    import hashlib
    import human_record
    if str(uuid.UUID(session)) != session:
        raise ValueError('invalid native session')
    path = Path(path)
    if path.name.startswith('rollout-'):
        homes = codex_sleep_homes()
        if (path.resolve(strict=True) != path or not path.name.endswith(session + '.jsonl')
                or all(path not in (home / 'sessions').glob('*/*/*/rollout-*' + session + '.jsonl') for home in homes)):
            raise ValueError('unexpected native subscription transcript')
        turn, messages, event, offset, user_count = '', [], None, 0, 0
        matches, said, rejected = [], [], False
        import typed_messages

        def finish_turn():
            candidate = event
            # Current native Codex may persist just a response-item user message. The
            # foreground digest/birth/turn receipt is required for that admitted input.
            if candidate is None and not rejected and reference is not None and turn and messages:
                candidate = messages[-1]
            if (candidate and not rejected and turn and messages and messages[-1]['message'] == candidate['message']
                    and submit_matches(candidate, reference)):
                candidate['typed_ts'] = messages[-1]['ts']
                candidate['own_message'] = messages[-1]['own_message']
                matches.append(candidate)
        with path.open('rb') as stream:
            meta = json.loads(stream.readline())
            m = meta.get('payload', {})
            if (meta.get('type') != 'session_meta' or m.get('id') != session or m.get('parent_thread_id')
                    or m.get('source') not in ('cli', 'vscode') or m.get('originator') == 'codex_exec'
                    or m.get('cwd') != str(Path(cwd).resolve())):
                return None
            for raw in stream:
                offset += len(raw)
                if not raw.endswith(b'\n'):
                    return None
                row = json.loads(raw)
                p = row.get('payload') or {}
                if row.get('type') == 'turn_context' or (row.get('type') == 'event_msg' and p.get('type') == 'task_started'):
                    new_turn = p.get('turn_id') or ''
                    if new_turn != turn:
                        finish_turn()
                        turn, messages, event, rejected = new_turn, [], None, False
                    if p.get('cwd') and p['cwd'] != str(Path(cwd).resolve()):
                        turn = ''
                if row.get('type') == 'event_msg' and p.get('type') == 'user_message':
                    text = p.get('message')
                    user_count += 1
                    if (not isinstance(text, str) or p.get('images') or p.get('local_images')
                            or any(p.get(k) for k in ('isMeta','is_meta','queued','isSidechain','via','sender','from','relayed'))
                            or any(row.get(k) for k in ('via','sender','from','relayed'))
                            or p.get('turnOrigin') not in (None,'human') or p.get('promptSource') not in (None,'typed')
                            or p.get('origin') not in (None,{'kind':'human'}) or p.get('source') not in (None,'user','human')
                            or p.get('turn_id') and p['turn_id'] != turn):
                        event, rejected = None, True
                        continue
                    event = dict(message=text, ts=row.get('timestamp'), first_frame=user_count==1, turn_id=p.get('turn_id') or turn,
                                 event_id=hashlib.sha256(f'{session}/{turn}/{offset}'.encode()).hexdigest())
                if row.get('type') == 'response_item' and p.get('type') == 'message' and p.get('role') == 'user':
                    content = p.get('content') or []
                    text = ''.join(c.get('text','') for c in content if c.get('type') == 'input_text')
                    if (any(p.get(k) or row.get(k) for k in ('via','sender','from','relayed','isMeta','is_meta','queued',
                                                                 'isSidechain','isCompactSummary'))
                            or p.get('origin') not in (None,{'kind':'human'})
                            or p.get('promptSource') not in (None,'typed')
                            or p.get('turnOrigin') not in (None,'human')
                            or p.get('source') not in (None,'user','human')
                            or any(c.get('type') != 'input_text' for c in content)):
                        text, rejected = '', True
                    messages.append(dict(message=text,ts=row.get('timestamp'),turn_id=turn,
                        own_message=typed_messages.strip_echoes(typed_messages.own_text(text),said),
                        event_id=hashlib.sha256(f'{session}/{turn}/{offset}'.encode()).hexdigest()))
                if row.get('type') == 'response_item' and p.get('type') == 'message' and p.get('role') == 'assistant':
                    said.append(''.join(c.get('text','') for c in p.get('content') or [] if isinstance(c,dict)))
        finish_turn()
        if reference is None:
            return event if matches and matches[-1] is event else None
        return matches[0] if len(matches) == 1 else None
    if reference is not None:
        # A message of the last minutes stands at the end: 25 Dec 2026 each try read a chat of 1.2 GB from its start.
        rows = [r for r in human_record.standing_page(str(path), session, cwd, limit=PROOF_TAIL, tail=True, native_text=True)[0]
                if submit_matches(r, reference)]
        if len(rows) != 1:
            rows = [r for r in human_record.standing_events(str(path), session, cwd, native_text=True) if submit_matches(r, reference)]
        if len(rows) != 1:
            return None
    else:
        rows = human_record.standing_events(str(path), session, cwd, native_text=True)
    if not rows or not human_record.verify_standing_event(rows[-1], cwd, allow_first=True,native_text=True):
        return None
    row = rows[-1]
    with path.open('rb') as stream:
        stream.seek(row['source_offset'])
        native = json.loads(stream.read(row['source_length']))
    # What he types while an agent works is stored as a queued command with his own origin (24 Dec 2026: "asus is ok too" lifted nothing).
    queued = native.get('attachment') or {}
    typed = (native.get('type') == 'user' and native.get('promptSource') == 'typed'
             or native.get('type') == 'attachment' and queued.get('type') == 'queued_command'
             and queued.get('origin') == {'kind': 'human'} and queued.get('humanTurn') is True)
    if not typed or native.get('cwd') != str(Path(cwd).resolve()):
        return None
    return row


def sleep_order(session, transcript, cwd, reference=None, zone=None, machines=(), acknowledge=False):
    frame = native_sleep_frame(session, transcript, cwd, reference)
    if not frame:
        # A scheduled text that names a night or a morning is captured too and never proven. Two of 24 Dec 2026 stood in front of his
        # next order for a day and were read again every half minute.
        return {'unproven': True} if reference and time.time() - reference.get('submitted', time.time()) > PROOF_S else None
    at = datetime.datetime.fromisoformat(frame['ts'].replace('Z','+00:00')).timestamp()
    if reference is not None:
        root, directory = event_session(cwd,session)
        sleep_references(directory)  # Migrate a pending pre-queue receipt before checking its exact proof.
        if (reference != read_quiet(sleep_reference_path(directory,reference)) or reference.get('session') != session
                or reference.get('cwd') != str(root) or not reference.get('terminal')
                or not reference.get('terminal_birth') or at * 1000 < reference['terminal_birth']
                or reference.get('transcript') and reference['transcript'] != str(transcript)):
            return None
    elif not 0 <= time.time() - at <= 600:
        return None
    words = native_sleep_words(frame, transcript)
    budget = (directory,reference.get('generation') or frame['event_id']) if reference is not None else None
    intent = sleep_intent(words, at, zone, machines, budget) if words else None
    if intent:
        return dict(intent, ordered_at=at, event_id=frame['event_id'])
    return {'ignored': True} if acknowledge else None


def woken(record):
    """A sleep order just ended where it was in force: run the fleet cleanup pass now. Its tick on that machine starts
    again the enabled cleanup timer the order left stopped (session-reaper.py heal_timer)."""
    if not record.get('quiet') and not record.get('delivery_pending'):
        kick_cleanup('Wake')


def apply_sleep_order(order, data, aliases, push=None):
    if not isinstance(aliases, dict) or not all(isinstance(aliases.get(k), str) and aliases[k]
                                               for k in ('source', 'destination')):
        raise ValueError('set sleepPlacement.source and destination in the orchestrator private identity')
    source = machine_alias(data, aliases['source'])
    target = machine_alias(data, aliases['destination'])
    if (not source or source.get('role') != 'worker' or not aliases.get('destination') or source is target
            or (target and target.get('role') != 'worker')):
        raise ValueError('configure distinct registered sleep source and destination workers')
    path = quiet_order_path()
    with open(str(path) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prior = read_quiet(path)
        if prior and prior.get('event_id') == order['event_id']:
            return prior, not prior.get('delivery_pending')
        if prior.get('ordered_at', 0) >= order['ordered_at']:
            raise ValueError('a newer native order is active')
        record = dict(order, machine=source['name'], destination=target['name'] if target else aliases['destination'],
                      delivery_pending=True,
                      handover_pending=order['quiet'])
        _write_rows(path, record)
        delivered = (push or push_hold)(source, record, quiet=True)
        log_rows([dict(t='sleep-gate-delivery',at=now(),order=order['event_id'],quiet=order['quiet'],
                       delivered=delivered, reason=record.get('delivery_reason'))])
        if delivered:
            record['delivery_pending'] = False
            record.pop('delivery_reason',None)
        _write_rows(path, record)
    woken(record)
    return record, delivered


def retry_quiet_delivery(data):
    path = quiet_order_path()
    if not read_quiet(path).get('delivery_pending'):
        return []
    with open(str(path) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        order = read_quiet(path)
        if not order.get('delivery_pending'):
            return []
        if order.get('quiet') and now() < (order.get('delivery_again_at') or 0):   # a machine that says no is not asked on every pass
            return ['sleep admission pending: '+order.get('delivery_reason','source unavailable')]
        source = machine_alias(data, order['machine'])
        if not source or not push_hold(source, order, quiet=True):
            order['delivery_tries'] = order.get('delivery_tries', 0) + 1
            order['delivery_again_at'] = now() + (60, 300, 1800)[min(order['delivery_tries'], 3) - 1]
            _write_rows(path,order)
            return ['sleep admission pending: '+order.get('delivery_reason','source unavailable')]
        order.pop('delivery_reason',None)
        order['delivery_pending'] = False
        _write_rows(path, order)
        log_rows([dict(t='sleep-gate-delivery',at=now(),order=order['event_id'],quiet=order['quiet'],delivered=True)])
        woken(order)
        return ['sleep admission delivered to ' + source['name']]


def cmd_sleep_evidence(args):
    """Verify only on the source host. Give the fleet leader the decision and native timestamp."""
    reference = getattr(args,'reference',None) or next_sleep_reference(event_session(args.cwd,args.session)[1])
    order = sleep_order(args.session,args.transcript,args.cwd,reference,args.zone,
                        getattr(args,'quiet_sources',()),acknowledge=True) if reference else None
    print(json.dumps(order))
    return 0 if order is not None else REFUSED


def read_sleep_source(args, data):
    source = machine_alias(data, args.source_machine) if args.source_machine else None
    if args.source_machine and source is None:
        raise ValueError('unknown native input machine')
    if not source or source.get('local'):
        reference = getattr(args,'reference',None) or next_sleep_reference(event_session(args.cwd,args.session)[1])
        return sleep_order(args.session,args.transcript,args.cwd,reference,args.zone,
                        getattr(args,'quiet_sources',()),acknowledge=True) if reference else None
    argv = ['sleep-evidence', '--session', args.session, '--transcript', args.transcript, '--cwd', args.cwd]
    argv.extend(['--zone', args.zone, '--quiet-sources', json.dumps(getattr(args,'quiet_sources',()))])
    if getattr(args, 'reference', None):
        argv.extend(['--reference', json.dumps(args.reference)])
    with for_his_order(math.inf):   # he typed there just now; only that machine can prove it
        probe = run_hc(['hc','exec','--on',source.get('herdr') or source['name'],'--',
                        'python3','.agents/bin/machine_allocator.py',*argv],
                       capture_output=True, text=True, timeout=45)
    if probe.returncode:
        return None
    return json.loads(probe.stdout)


def cmd_sleep_reread(args):
    """Read the message behind the standing quiet order once more, with today's question. Words that are no sleep order lift
    it, under the same event: 2026-12-24 a complaint about a talkative agent ("noisy") had closed a machine."""
    import human_record
    if this_role() != 'orchestrator':
        print('Run sleep-reread on the registered orchestrator.')
        return REFUSED
    standing = read_quiet(quiet_order_path())
    if not quiet_active(standing):
        print('No quiet order stands.')
        return 0
    rows = [r for r in human_record.standing_events(args.transcript, args.session, args.cwd, native_text=True)
            if r.get('event_id') == standing.get('event_id')]
    if len(rows) != 1 or not human_record.verify_standing_event(rows[0], args.cwd, allow_first=True, native_text=True):
        print('The standing order does not come from this session; nothing changed.')
        return BUSY
    data = read_registry()
    words = native_sleep_words(rows[0], args.transcript)
    verdict = sleep_judge(words, sleep_machine_aliases(data)) if words else {}
    intent = sleep_verdict_intent(verdict)
    if intent not in ('none', 'wake'):
        print('The order stands: ' + ('his words still read as a sleep order.' if intent else 'the reader gave no answer.'))
        return 0 if intent else BUSY
    path = quiet_order_path()
    with open(str(path) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if read_quiet(path).get('event_id') != standing['event_id']:
            print('A newer order replaced it meanwhile; nothing changed.')
            return BUSY
        record = dict(standing, quiet=False, until=None, reread=str(verdict.get('reason') or '')[:200],
                      delivery_pending=True, handover_pending=False)
        source = machine_alias(data, record['machine'])
        if source and push_hold(source, record, quiet=True):
            record['delivery_pending'] = False
        _write_rows(path, record)
    woken(record)
    log_rows([dict(t='sleep-reread', at=now(), order=record['event_id'], quiet=False, delivered=not record['delivery_pending'],
                   reason=record['reread'])])
    print('Lifted on %s: read again, those words are no sleep order. %s' % (
        record['machine'], 'pending delivery; the next fleet pass repeats it' if record['delivery_pending'] else 'Confirmed there.'))
    return BUSY if record['delivery_pending'] else 0


def cmd_sleep_order(args):
    if this_role() != 'orchestrator':
        print('Run sleep-order on the registered orchestrator with the original native source.')
        return REFUSED
    data = read_registry()
    identity = Path(os.environ.get('AGENT_IDENTITY_FILE') or agents_home() / 'identity.local.json')
    try:
        aliases = json.loads(identity.read_text()).get('sleepPlacement') or {}
    except FileNotFoundError:
        aliases = {}
    if not isinstance(aliases, dict) or not all(isinstance(aliases.get(k), str) and aliases[k].strip()
            for k in ('timeZone', 'source', 'destination')):
        print('Configure sleepPlacement source, destination and timeZone in the orchestrator private identity.')
        return REFUSED
    args.zone = aliases['timeZone']
    args.quiet_sources = sleep_machine_aliases(data,aliases['source'])
    order = read_sleep_source(args, data)
    prior = read_quiet(quiet_order_path())
    if order and prior.get('ordered_at',0) > order.get('ordered_at',float('inf')):
        print('A newer native placement order already superseded this input.')
        return 0
    if order and order.get('unread'):
        print(SLEEP_UNREAD_NOTICE)
        return 0
    if order and order.get('ignored'):
        print('Native input needs no sleep placement change.')
        return 0
    if order and order.get('unproven'):
        log_rows([dict(t='sleep-reference-dropped', at=now(), session=args.session, reason='no message of his with these words')])
        print('Dropped: no message he typed carries these words.')
        return 0
    if not order and not getattr(args, 'reference', None) and args.expect == 'sleep' and quiet_active(prior):
        print('The sleep order of %s stands on %s.' % (
            time.strftime('%d %b %H:%M %z', time.localtime(prior.get('ordered_at', 0))), prior.get('machine')))
        return 0
    if not order or order.get('pending') or args.expect and order['quiet'] != (args.expect == 'sleep'):
        print('Awaiting the matching native input on its source machine.')
        return BUSY
    if read_quiet(quiet_order_path()).get('event_id') == order['event_id']:
        retry_quiet_delivery(data)
    record, delivered = apply_sleep_order(order, data, aliases)
    print('Sleep admission %s on %s. Destination %s. Heavy gate %s.' % (
        'closed' if order['quiet'] else 'released', record['machine'], record['destination'],
        'confirmed' if delivered else record.get('delivery_reason','pending delivery; retry from the orchestrator')))
    if record['quiet'] and record.get('handover_pending'):
        import subscription_switch
        pending = subscription_switch.cmd_sleep_handover(args)
        if pending:
            print('Resume from the migration receipts with subscription_switch.py sleep-handover.')
            return pending
    return 0 if delivered else BUSY


def read_registry():
    try:
        data=json.loads(registry_path().read_text())
        order = read_quiet(quiet_order_path())
        for machine in data.get('machines',[]):
            if machine.get('name') == order.get('machine'):
                machine['_quiet_order'] = order
            if machine.get('local'):
                remote_order = read_quiet(heavy_hold_file().with_name('sleep-order.json'))
                if remote_order.get('ordered_at', 0) > machine.get('_quiet_order', {}).get('ordered_at', 0):
                    machine['_quiet_order'] = remote_order
            machine['_cpu_models']=data.get('cpu_models',{})
        return data
    except FileNotFoundError:
        return {'machines': []}


def write_registry(data):
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(dict(data,machines=[{k:v for k,v in m.items() if k not in ('_cpu_models', '_quiet_order')}
                                               for m in data.get('machines',[])]), indent=2, sort_keys=True) + '\n', mode=0o600)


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

def machine_alias(data, target):
    hits = [m for m in data.get('machines', []) if
            (m.get('local') if target == 'here' else target in (m.get('name'), m.get('herdr'), m.get('ssh')))]
    if len(hits) > 1:
        raise ValueError('ambiguous registered machine alias')
    return hits[0] if hits else None


def list_terminals():
    """Every terminal `hc ls` knows, this machine's and the others', or None when it cannot be read."""
    fixture = os.environ.get('AGENT_ALLOCATOR_WORKERS_FIXTURE')
    if fixture:
        return json.loads(Path(fixture).read_text()).get('terminals', [])
    if os.environ.get('AGENT_ALLOCATOR_HERDR_FIXTURE') or os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE'):
        return None
    try:
        r = run_hc(['hc', 'ls'], capture_output=True, text=True, timeout=5)
        return None if r.returncode else json.loads(r.stdout).get('terminals', [])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def worker_census(data, terminals=None):
    """(working, idle) agent names per machine from `hc ls`, or None when it cannot be read. Idle means started
    (a completed turn) and now waiting; an agent still at its first prompt is in neither list, so its booking stays."""
    if terminals is None:
        terminals = list_terminals()
        if terminals is None:
            return None
    rows, idle = ({m['name']: [] for m in data.get('machines', [])} for _ in range(2))
    local = next((m for m in data.get('machines', []) if m.get('local')), None)
    for terminal in terminals:
        status = terminal.get('status')
        status = status.get('state') if isinstance(status, dict) else status
        if terminal.get('state') != 'live' or terminal.get('agent') not in {'claude', 'claude-code', 'codex'}:
            continue
        turn = terminal.get('turn')
        if status != 'working' and not (status and type(turn) is int and turn > 0):
            continue
        address = terminal.get('address') or ''
        machine = machine_alias(data, address.split('/')[0]) if '/' in address else local
        if machine:
            (rows if status == 'working' else idle)[machine['name']].append(terminal.get('name') or address)
    return rows, idle


def active_worker_counts(data, terminals=None):
    census = worker_census(data, terminals)
    return census and census[0]


def listed_as(address, terminals=None):
    """The name worker_census shows for a worker that is there already, by its address; the address when it has none. A resume
    books with it: without a name nothing ever sees the worker at work, and its booking shut the server for ten minutes."""
    if not address:
        return None
    found = next((t for t in (list_terminals() if terminals is None else terminals) or () if t.get('address') == address), {})
    return found.get('name') or address


def note_workers(load, name, census):
    """Put one machine's working and idle agents on its live reading. A list that could not be read (None) is no empty machine:
    a server then has no room (agent_room_gib). The fixtures of the tests never read one."""
    if census is None:
        if not (os.environ.get('AGENT_ALLOCATOR_HERDR_FIXTURE') or os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE')):
            load['agents_unread'] = True
        return
    active, idle = census[0][name], census[1][name]
    load.update(active_workers=len(active), active_worker_names=active, idle_workers=len(idle), idle_worker_names=idle)


def _fixture(machine, key):
    path = os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE')
    if not path:
        return None, False
    entry = json.loads(Path(path).read_text()).get(machine['name'], {})
    return entry.get(key), True


SKIPPED = 'skipped: ruled out'
ASLEEP = 'skipped: quiet on his order'
ORDER_REACH_S = 2 * 3600  # how long after his sleep order the order itself and the move it asks for may still reach that machine


class RuledOut(ValueError):
    """No command, copy, job or cleanup goes to a machine Simon ruled out or put to sleep. A ValueError, which every ssh caller already handles."""


_FOR_HIS_ORDER = 0


@contextmanager
def for_his_order(for_s=None):
    """The one pass to a machine under his sleep order, for so many seconds after it (default two hours): the move of work it asks for.
    Its delivery, and reading there the words he typed there, have no end: "I'm awake" typed beside the sleeping machine has to lift the
    order. Nothing else may use it (bin/machine_allocator.test.py names the three places)."""
    global _FOR_HIS_ORDER
    before, _FOR_HIS_ORDER = _FOR_HIS_ORDER, ORDER_REACH_S if for_s is None else for_s
    try:
        yield
    finally:
        _FOR_HIS_ORDER = before


def closed(machine):
    """Why nothing may go to this machine now, or ''. The one rule behind both ways out, ssh_argv and run_hc: he ruled it out, or it is
    quiet on his order. 25 Dec 2026: every landing logged in to the machine he slept beside, the third caller that did not ask."""
    if is_ruled_out(machine):
        return SKIPPED
    order = machine.get('_quiet_order')
    if order is None and not machine.get('local'):   # a row read straight from the file
        order = read_quiet(quiet_order_path())
        order = order if order and order.get('machine') in (machine.get('name'), machine.get('herdr')) else None
    if machine.get('local') or not quiet_active(order):
        return ''
    since = time.time() - (order.get('ordered_at') or 0)
    passes = since < _FOR_HIS_ORDER
    note_door(machine.get('name') or machine.get('ssh'), passes, since)
    return '' if passes else ASLEEP


_AT_THE_DOOR = set()


def note_door(name, passed, since):
    """One `asleep-door` row per program run and outcome: what tried to reach a sleeping machine, and what went through."""
    who = Path(sys.argv[0] or 'python').name
    if (name, who, passed) not in _AT_THE_DOOR:
        _AT_THE_DOOR.add((name, who, passed))
        with suppress(Exception):   # a note never stops the refusal it describes
            log_rows([dict(t='asleep-door', at=now(), machine=name, program=who, passed=passed, since_order_s=round(since))])


def ssh_argv(machine, timeout=6):
    """Build strict OpenSSH argv from private registry metadata, never a shell fragment.

    A string destination resolves its registry row so every caller shares the same trusted route.
    Options are deliberately limited to host-key identity, a private known-hosts file, identity and port.
    Every ssh step of this config gets its command here, so a machine Simon ruled out or put to sleep is refused in this one place.
    """
    if isinstance(machine, str):
        target = machine
        matches = [m for m in read_registry().get('machines', [])
                   if target in (m.get('name'), m.get('herdr'), m.get('ssh'))]
        if len(matches) > 1:
            raise ValueError('ambiguous registry SSH route')
        if not matches:   # the same host under another user or letter case
            host = lambda ssh: str(ssh or '').rpartition('@')[2].lower()
            matches = [m for m in read_registry().get('machines', []) if m.get('ssh') and host(m['ssh']) == host(target) and closed(m)][:1]
        machine = matches[0] if matches else {'ssh': target}
        machine = dict(machine, ssh=machine.get('ssh') or target)
    if why := closed(machine):
        raise RuledOut(why)
    target = machine.get('ssh')
    if not isinstance(target, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@:\[\]-]*', target):
        raise ValueError('invalid registry SSH destination')
    options = machine.get('ssh_options', {})
    if not isinstance(options, dict):
        raise ValueError('ssh_options must be an object of supported OpenSSH settings')
    argv = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=%d' % timeout,
            '-o', 'StrictHostKeyChecking=yes']
    for key, value in options.items():
        if key not in ('HostKeyAlias', 'UserKnownHostsFile', 'IdentityFile', 'Port') or not isinstance(value, str):
            raise ValueError('unsupported registry SSH option: %s' % key)
        if key == 'HostKeyAlias':
            valid = bool(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.:-]*', value))
        elif key == 'Port':
            valid = value.isdecimal() and 1 <= int(value) <= 65535
        else:
            path = Path(value)
            valid = (path.is_absolute() and bool(re.fullmatch(r'/[A-Za-z0-9_./-]+', value))
                     and path.is_file() and path.stat().st_uid == os.getuid()
                     and not path.stat().st_mode & 0o022)
        if not valid:
            raise ValueError('invalid registry SSH option: %s' % key)
        argv += ['-o', key + '=' + value]
    return argv + [target]


def _remote(machine, flag):
    if quiet_active(machine.get('_quiet_order')):
        return None  # he sleeps beside it: no reading, as for a machine he ruled out (it was read 353 times in an hour, 25 Dec 2026)
    try:
        out = subprocess.run(ssh_argv(machine) + ['python3 ~/.agents/bin/host_platform.py ' + flag],
                             capture_output=True, text=True, timeout=45 if flag == '--audit-suspect-json' else 20, check=False)
    except (OSError, ValueError, subprocess.TimeoutExpired):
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


# Fixed argv on each endpoint. Herdr executes its registered transport itself.
# Only the nonsecret server identity and effective user are returned to this caller.
ROUTE_PROBE = ['python3','-c', (
    "import json,os,shutil,subprocess; "
    "hc=shutil.which('hc') or os.path.expanduser('~/.local/bin/hc'); "
    "core=json.loads(subprocess.check_output([hc,'server','status','--json'],timeout=3))['core']['id']; "
    "uid=int(subprocess.check_output(['id','-u'],timeout=1)); print(json.dumps([core,uid]))"
)]


def route_identity(machine, native, run, deadline):
    """Return an independently observed (core ID, effective UID) on one transport, or unknown."""
    import shlex
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        return None
    try:
        if native is None:
            argv = ROUTE_PROBE if machine.get('local') else ssh_argv(machine) + [shlex.join(ROUTE_PROBE)]
        else:
            argv = ['hc','exec','--on',native,'--timeout','5','--',*ROUTE_PROBE]
        result = run_hc(argv,run,capture_output=True,text=True,timeout=min(remaining,6))
        pair = json.loads(result.stdout) if result.returncode==0 else None
        if (isinstance(pair,list) and len(pair)==2 and isinstance(pair[0],str)
                and pair[0].strip() and type(pair[1]) is int and pair[1]>=0):
            return tuple(pair)
    except (OSError,ValueError,TypeError,subprocess.SubprocessError):
        pass
    return None


def herdr_name(machine, listing, run=None, identities=None):
    """Match the selected SSH endpoint to one native transport by server identity and effective UID."""
    from concurrent.futures import ThreadPoolExecutor
    want = machine.get('herdr')
    if machine.get('local'):
        return want,None
    failure = 'no unique verified Herdr server and user for selected SSH route; run hc machine ls'
    if not isinstance(listing,list) or not listing:
        return None,failure
    names = [row.get('name') if isinstance(row,dict) else None for row in listing]
    if any(not isinstance(n,str) or not n for n in names) or len(set(names))!=len(names):
        return None,failure
    # One invocation (or registry sync transaction) owns this cache. A later placement
    # must observe fresh identity, including registered --via transports with opaque labels.
    cache = {} if identities is None else identities
    deadline = time.monotonic()+7
    asleep = set(left_alone()) - {machine.get('herdr'), machine.get('name')}   # placing work elsewhere asks it nothing
    missing = [n for n in names if n not in cache and n not in asleep]
    with ThreadPoolExecutor(max_workers=min(8,1+len(missing))) as pool:
        read = lambda native: route_identity(machine,native,run or subprocess.run,deadline)
        ssh = pool.submit(read,None)
        cache.update(zip(missing,pool.map(read,missing)))
        expected = ssh.result()
    if expected is None:
        return None,failure
    hits = [n for n in names if cache.get(n)==expected]
    if len(hits)!=1:
        return None,failure
    return hits[0],None if hits[0]==want else 'native server and user verified as '+hits[0]


def sync_herdr_names(data, listing=None):
    """Correct each registry `herdr` name to the one Herdr knows (one unique host match); return the problem lines.
    Runs at status, place and register, so a renamed or mis-registered Herdr machine never fails a dispatch."""
    listing = herdr_machines() if listing is None else listing
    lines, changed = [], False
    identities = {}
    for machine in data.get('machines', []):
        if quiet_active(machine.get('_quiet_order')):
            continue   # its name is checked with the first pass after he is awake
        name, problem = herdr_name(machine, listing, identities=identities)
        if not problem:
            continue
        if name is not None and name != machine.get('herdr'):
            machine['herdr'], changed = name, True
            lines.append('%s: %s; registry corrected' % (machine['name'], problem))
        else:
            lines.append('%s: %s' % (machine['name'], problem))
    if changed:
        write_registry(data)
    return lines


def probe_audit(machine, suspect=False):
    value, fixed = _fixture(machine, 'audit')
    if fixed:
        return value
    if machine.get('local'):
        result = dict(host_platform.probe(), hardware=host_platform.hardware(), inventory=host_platform.inventory(),
                      audit_version=host_platform.AUDIT_VERSION)
        return result
    return _remote(machine, '--audit-suspect-json' if suspect else '--audit-json')


def probe_load(machine):
    value, fixed = _fixture(machine, 'load')
    if fixed:
        return value
    started = time.time()
    if machine.get('local'):
        reading = host_platform.load()
    else:
        reading = _remote(machine, '--load-json')
    if reading:
        # Older hosts also execute a fresh native read in this request.
        reading.setdefault('ram_sampled_at',started)
    return reading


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


def audit(machine, suspect=None):
    result=probe_audit(machine,suspect=True) if suspect else probe_audit(machine)
    if result is None:
        return False
    if suspect:
        observation=result.pop('cpu_observation',{'error':'remote config lacks suspect probe'})
        if not observation.get('error'):
            machine['speed_override']=dict(observation,reason=suspect,
                cpu_model=result.get('hardware',{}).get('cpu_model'),measured_at=now())
        else:
            result['speed_audit_error']=observation['error']
    machine['audit']=result
    machine['audited_at']=now()
    return True


# ---------- the placement engine (pure functions over machine dicts) ----------

# Geekbench 6 only: per-model published score, never a mixture of benchmark versions.
CPU_SPEED_UNIT = 1000.0


def cpu_model_key(model):
    text=(model or '').lower().replace('(r)','').replace('(tm)','')
    text=re.sub(r'\s+(?:cpu\s*)?@.*$', '', text)
    text=re.sub(r'\s+\d+-core processor$', '', text)
    return ' '.join(text.split())


def valid_cpu_score(row):
    score=row.get('single_core_score')
    url=row.get('source_url','')
    return (row.get('suite') == 'geekbench6' and isinstance(score,(int,float)) and not isinstance(score,bool)
            and math.isfinite(score) and score > 0 and isinstance(url,str)
            and bool(re.fullmatch(r'https://browser\.geekbench\.com/(?:v6/cpu/\d+|processors/[a-z0-9-]+|macs/[a-z0-9-]+)/?',url)))


def cpu_speed(machine):
    """Published GB6 single-core x guest-visible physical cores; clock is a labelled last fallback.

    Similar GHz do not mean similar IPC across generations (i7-7500U versus EPYC 9355P).
    Clock estimates use the cached models' median GB6 points/MHz. Raw MHz units apply only
    when the cache contains no GB6 score; a mixed fleet without a clock reference stays unknown.
    A suspect-only CPU duty observation discounts the score; it never claims to be a GB6 run.
    """
    hw=(machine.get('audit') or {}).get('hardware') or {}
    model=cpu_model_key(hw.get('cpu_model'))
    models=machine.get('_cpu_models',{})
    row=models.get(model,{})
    physical=hw.get('physical_cores')
    if not isinstance(physical,(int,float)) or physical <= 0:
        return None
    physical=min(physical,hw.get('cores') or physical)
    estimated=not valid_cpu_score(row)
    if not estimated:
        single=row['single_core_score']
        source=row['source_url']
        method='geekbench6-published'
    else:
        mhz=hw.get('max_mhz')
        if not isinstance(mhz,(int,float)) or not math.isfinite(mhz) or mhz <= 0:
            return None
        rates=[r['single_core_score']/r['max_mhz'] for r in models.values()
               if valid_cpu_score(r) and isinstance(r.get('max_mhz'),(int,float)) and r['max_mhz'] > 0]
        if not rates and any(valid_cpu_score(r) for r in models.values()):
            return None  # GHz and GB6 are different units without a cached conversion reference.
        single=mhz*(statistics.median(rates) if rates else 1)
        source='OS clock; median cached GB6 points/MHz' if rates else 'OS clock; 1 point/MHz fallback'
        method='clock-estimate'
    override=machine.get('speed_override') or {}
    factor=override.get('cpu_fraction')
    if (not machine.get('local') and override.get('method') == 'python-cpu-duty-v1'
            and override.get('reason') and cpu_model_key(override.get('cpu_model')) == model
            and isinstance(factor,(int,float)) and math.isfinite(factor) and 0 < factor <= 1):
        try:
            age=(datetime.datetime.now(datetime.timezone.utc)-datetime.datetime.fromisoformat(
                override['measured_at'].replace('Z','+00:00'))).total_seconds()
        except (KeyError,ValueError,TypeError):
            age=-1
        if 0 <= age <= AUDIT_MAX_AGE_S:
            single*=factor
            method+=' + observed CPU duty'
    return dict(single=single/CPU_SPEED_UNIT,per_core=single/CPU_SPEED_UNIT,
                capacity=single*physical/CPU_SPEED_UNIT,physical_cores=physical,
                source=source,method=method,estimated=estimated)


def slots(hw, machine=None):
    """Agent sessions a machine takes at once: one per SLOT_CORES and per SLOT_RAM_GIB; a dedicated machine
    dedicated_slots (cores, capped by RAM per heavy job)."""
    if is_dedicated(machine):
        return dedicated_slots(hw['cores'], hw.get('ram_gib'))
    return max(1, min(int(hw['cores'] // SLOT_CORES), int((hw['ram_gib'] or SLOT_RAM_GIB) // SLOT_RAM_GIB)))


AGENT_IDLE_GIB = 0.3   # what an agent at its prompt really holds: 0.2 to 0.3 GiB each, measured on both servers on 28 Dec 2026
AGENT_GROWTH_GIB = DEDICATED_HEAVY_JOB_GIB - AGENT_IDLE_GIB   # what one that has started may still grow to: its heavy job
KEPT_AT_SIZE = 2   # how many of those already there may still grow beside a new start, once the server holds its size
CEILING_PER_SIZE = 2   # agents at work on a server, as a multiple of its size, whatever its memory reads now
YOUNG_MINUTES = 15   # a start keeps its growth booked this long: its stack and tests come minutes after it first shows


def capped_by_memory(machine):
    """A server's agent cap follows its measured memory. The orchestrator machine, where Simon works, keeps its fixed slots()."""
    return is_dedicated(machine) or machine.get('role') == 'worker'


def agents_held(machine, load):
    """Agents that work on this machine now or are about to: working, or launched and not seen working yet (their booking).
    One that waits at its prompt is none: it costs the memory it holds, which the reading of the machine has already."""
    return (load.get('active_workers') or 0) + load.get('reserved_workers', 0)


def agent_room_gib(machine, load, successor=False):
    """GiB of a server's RAM that no agent there may still need, or None when its memory or its agents were not read: available
    now, less the reserve, less a heavy job for each booked start and what each young one may still grow to. Beside one at
    work, a server that holds its size in agents, at work or at their prompt, keeps that growth for KEPT_AT_SIZE of them too:
    they may start a heavy job, or wake, without a placement. So on the server of size 2 a third never comes beside two, and
    one at work with one at its prompt stays refused on purpose: that one wakes, and three would grow by 6.9 GiB of 7.1.
    With nobody at work, chats at their prompt cost the memory they hold and no more: one new start and one that wakes are
    two. More awake at once meet the heavy-step gate (local-capacity.py), which reads the same memory before each stack,
    build or suite. A `successor` takes over the place and the growth of the one it replaces."""
    free = load.get('measured_mem_available_gib', load.get('mem_available_gib'))
    if type(free) not in (int, float) or not math.isfinite(free) or load.get('agents_unread'):
        return None
    ram = load.get('ram_gib') or machine['audit']['hardware'].get('ram_gib')
    young, unseen = load.get('young_workers') or 0, load.get('young_unseen') or 0
    active, idle = (load.get('active_workers') or 0) + unseen, load.get('idle_workers') or 0
    kept = min(KEPT_AT_SIZE, max(0, active + idle - young)) if active and active + idle >= agent_cap(machine) else 0
    grow = max(0, young - 1) if successor else young + kept
    return round(free - dedicated_reserve_gib(ram) - load.get('reserved_workers', 0) * DEDICATED_HEAVY_JOB_GIB
                 - grow * AGENT_GROWTH_GIB, 2)


def agent_ceiling(machine):
    """Most agents at work on a server at once, however much memory reads free: 4 on the one of size 2, where the memory hold comes
    first, 8 on the one of size 4. Memory measured now says nothing about 13 agents that grow at once, and light ones on a calm
    server of 15.6 GiB would have reached that number and more. Over six days of readings to 28 Dec 2026, with 7 at work
    at most on that one, it changes no verdict, so it costs nothing seen. Chats at their prompt do not count, young starts do."""
    return CEILING_PER_SIZE * agent_cap(machine)


def agent_cap(machine, load=None):
    """Most agents a machine holds at once, for every priority. A server with a reading: the ones there plus the heavy jobs that
    fit in agent_room_gib, up to agent_ceiling; under the ones there when their memory is short. Without a reading its size, by physical cores and
    RAM (2 cores / 7.1 GiB -> 2; 4 / 15.6 -> 4), and the orchestrator its slots() (8 cores, 24 GiB -> 6).
    That size was the cap until 28 Dec 2026, with idle agents in the count: "4 of 4" and "2 of 2" at 7 and 1 percent CPU beside
    named work. It was set on 22 Dec, when 7 agents placed on 2 cores and 7.1 GiB while the box looked calm grew to load 22 and
    7 kernel OOM kills. What stands for it now: a start is booked with a heavy job until YOUNG_MINUTES after it, the next one
    waits until the last is seen at work, at that size two of those there may grow beside it (agent_room_gib), and memory or
    agents that were not read are no room."""
    if not capped_by_memory(machine):
        return slots(machine['audit']['hardware'], machine)
    if load is None:
        hw = machine['audit']['hardware']
        return dedicated_slots(hw.get('physical_cores') or hw['cores'], hw.get('ram_gib'))
    room = agent_room_gib(machine, load)
    return max(0, min(agent_ceiling(machine), agents_held(machine, load) + int((room or 0) / DEDICATED_HEAVY_JOB_GIB)))


def crowd_reason(machine, load, task=None):
    """Why a machine at its agent cap takes no more, or None. A worker that replaces one on the same machine
    (`succeeds_on`) takes over its place, and with it the growth kept for that one."""
    held, successor = agents_held(machine, load), (task or {}).get('succeeds_on') == machine['name']
    if not capped_by_memory(machine):
        cap = agent_cap(machine)
        if held - successor < cap:
            return None
        # a count of ours: the Mac goes on past it one start at a time
        waits = (next_start_reason(load.get('reserved_workers'), load) if on_mac(machine)
                 else 'the job waits for one to finish')
        return waits and 'agent cap: %d of %d agents here; %s' % (held, cap, waits)
    room = agent_room_gib(machine, load, successor)
    if room is None:
        return 'agent cap: its %s not read' % ('agents were' if load.get('agents_unread') else 'memory was')
    at_work = held + (load.get('young_unseen') or 0) + (load.get('young_idle') or 0)
    if at_work - successor >= agent_ceiling(machine):
        return 'agent cap: %d at work, the ceiling here is %d; the job waits for one to finish' % (at_work, agent_ceiling(machine))
    if load.get('reserved_workers'):
        return 'agent cap: the last start is not seen at work yet, one start at a time'
    if room < (0 if successor else DEDICATED_HEAVY_JOB_GIB):
        return 'agent cap: %.1f GiB left for one more beside %d at work and %d at their prompt, a job needs %g' % (
            max(0, room), held, load.get('idle_workers') or 0, DEDICATED_HEAVY_JOB_GIB)
    return None


def account_login(load, task, machine=None):
    """Identity paired with this probe's windows; None when the task uses another local login folder."""
    if task.get('agent') == 'claude' and (machine or {}).get('local'):
        import boundaries
        if task.get('boundary') in boundaries.own_login_classes():
            return None
    return (load.get('account_logins') or {}).get(task.get('agent')) or {}


def account_reason(load, task, machine=None):
    """Why the login this machine would use has no quota for the task, or None (also when nothing is known)."""
    provider = {'claude': 'anthropic', 'codex': 'openai'}.get(task.get('agent'))
    windows = (load.get('accounts') or {}).get(task.get('agent'))
    if not provider or not windows:
        return None
    identity = account_login(load, task, machine)
    if identity is None:
        return None
    try:
        import subscription_balance
        return (subscription_balance.machine_stop(provider, windows, task.get('role'), identity=identity) if identity else
                subscription_balance.machine_stop(provider, windows, task.get('role')))
    except Exception:  # noqa: BLE001 - the session's own soft stop still applies
        return None


def dedicated_reserve_gib(ram_gib):
    """RAM a dedicated box keeps free: the larger of DEDICATED_MIN_AVAILABLE_GIB and DEDICATED_MIN_AVAILABLE_SHARE."""
    return max(DEDICATED_MIN_AVAILABLE_GIB, round(DEDICATED_MIN_AVAILABLE_SHARE * (ram_gib or 0), 1))


def dedicated_slots(cores, ram_gib):
    """Heavy jobs a dedicated box runs at once: min(cores, floor((RAM - reserve) / DEDICATED_HEAVY_JOB_GIB)), at
    least 1. 4 cores and 7.1 GiB -> 2; 8 cores and 32 GiB -> 8."""
    by_ram = int(max(0.0, (ram_gib or 0) - dedicated_reserve_gib(ram_gib)) // DEDICATED_HEAVY_JOB_GIB)
    return max(1, min(int(cores // SLOT_CORES), by_ram))


JOB_SWAP_MAX_GIB = 1.0
JOB_HIGH_SHARE = 0.85


def job_memory_limits(ram_gib, cap):
    """cgroup v2 memory limits for ONE admitted heavy job on a Linux box of ram_gib running up to cap heavy jobs:
    MemoryMax = what is left after the reserve and the other cap-1 jobs' DEDICATED_HEAVY_JOB_GIB each (at least one
    job's worth), MemoryHigh = JOB_HIGH_SHARE of it, MemorySwapMax = JOB_SWAP_MAX_GIB. systemd: "use MemoryHigh= as
    the main control mechanism and use MemoryMax= as the last line of defense"
    (https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html). A runaway job is
    throttled, then OOM-killed inside its own scope, never a neighbour. 7.1 GiB, cap 2 -> max 3.6, high 3.0 GiB."""
    budget = (ram_gib or 0) - dedicated_reserve_gib(ram_gib) - (max(1, cap) - 1) * DEDICATED_HEAVY_JOB_GIB
    most = round(max(DEDICATED_HEAVY_JOB_GIB, budget), 1)
    return {'MemoryMax': most, 'MemoryHigh': round(JOB_HIGH_SHARE * most, 1), 'MemorySwapMax': JOB_SWAP_MAX_GIB}


def is_dedicated(machine):
    """True for a registry entry marked `dedicated: true` (an agent/build box nobody works at)."""
    return bool((machine or {}).get('dedicated'))


def this_dedicated(data=None):
    """This machine's own profile: its `local` registry entry's `dedicated`, False when unregistered or unreadable."""
    try:
        data = data or read_registry()
    except (OSError, ValueError, SystemExit):
        return False
    return any(m.get('local') and is_dedicated(m) for m in data.get('machines', []))


def memory_floor_gib(machine, load):
    """Available RAM under which a machine takes no new work: SLOT_RAM_GIB, or on a dedicated machine the larger of
    DEDICATED_MIN_AVAILABLE_GIB and DEDICATED_MIN_AVAILABLE_SHARE of its RAM (kept free so it never OOMs)."""
    if not is_dedicated(machine):
        return SLOT_RAM_GIB
    ram = load.get('ram_gib') or ((machine.get('audit') or {}).get('hardware') or {}).get('ram_gib') or 0
    return dedicated_reserve_gib(ram)


def is_ruled_out(machine):
    return 'none' in (machine.get('runs') or [])


def ruled_out(registry=None):
    """Every name (`hc`'s and the registry's) of a machine Simon ruled out: `runs` is ["none"]. The one switch: no task
    is placed there, no agent command or background job reaches it, and it gets no cleanup pass."""
    rows = (read_registry() if registry is None else registry).get('machines', [])
    return {str(n) for m in rows if is_ruled_out(m) for n in (m.get('herdr'), m.get('name')) if n}


def left_alone(registry=None):
    """{name: why} of the machines no background pass may contact now: ruled out, or under his sleep order. 25 Dec 2026: the health
    pass read a machine half an hour after "nothing may run there until I'm awake", because it asked only for the first."""
    rows = (read_registry() if registry is None else registry).get('machines', [])
    return {str(n): why for m in rows for why in ['ruled out in the registry' if is_ruled_out(m) else
                                                  'quiet on his order' if quiet_active(m.get('_quiet_order')) else ''] if why
            for n in (m.get('herdr'), m.get('name')) if n}


# Commands about no single terminal: they read what hc's core on this machine already holds.
HC_LOCAL = {'ls', 'machine', 'events', 'templates', 'server', 'schema', 'update'}


def hc_named(words):
    """The machines the words after `hc` name: each --on value, and the machine of each terminal address."""
    if words[:1] in (['exec'], ['run']):  # what follows `--` is the command's own
        words = list(itertools.takewhile(lambda w: w != '--', words))
    named = {w.split('=', 1)[1] for w in words if w.startswith('--on=')} | {b for a, b in zip(words, words[1:]) if a == '--on'}
    if named or words[:1] and words[0] not in HC_LOCAL:
        named |= {m[1] for m in (re.fullmatch(r'(?:--[a-z-]+=)?([^/\s=]+)/t[0-9a-z]+', w) for w in words[1:]) if m}
    return named


def closed_among(named):
    """(machine, why) for the first of these names, hosts included, that nothing may go to now (closed()), else ('', '')."""
    if not named:
        return '', ''
    wanted = {str(n).lower() for n in named}
    for m in read_registry().get('machines', []):
        own = [str(m[k]).lower() for k in ('name', 'herdr', 'ssh') if m.get(k)]
        if wanted & set(own + [o.rpartition('@')[2] for o in own]) and (why := closed(m)):
            return m.get('name') or m.get('ssh'), why
    return '', ''


def run_hc(argv, run=None, **kw):
    """Run one `hc` command, unless it names a machine Simon ruled out or put to sleep, or a terminal there: that one comes back as a failed
    result (exit 125, as a container that never started) and nothing is sent. hc's own core keeps a standing line to every
    added machine, so its reports still arrive here. A registry that cannot be read refuses every machine but this one."""
    words = [str(w) for w in argv[1:]]
    try:
        refused = closed_among(hc_named(words))[1]
    except (OSError, ValueError, SystemExit):
        refused = SKIPPED
    if refused and kw.get('check'):
        raise subprocess.CalledProcessError(125, argv, '', refused)
    if refused:
        return subprocess.CompletedProcess(argv, 125, '', refused)
    if words[:1] in (['send'], ['keys']) and not (kw.get('env') or os.environ).get('AGENT_RESTART_TYPES'):
        held = restart_holds(words[1:])
        if held:
            if kw.get('check'):
                raise subprocess.CalledProcessError(75, argv, '', held)
            return subprocess.CompletedProcess(argv, 75, '', held)
    import herdr
    return herdr._execute(argv, run=run, **kw)


def restart_holds(words) -> str:
    """'' when this send may go now, else why not: a restart still holds that terminal at its shell, after the sender
    waited at the door (session_rotate.restart_door)."""
    rest = words[words.index('--') + 1:] if '--' in words else [
        w for i, w in enumerate(words) if not w.startswith('-') and (not i or words[i - 1] not in ('--if', '--timeout'))]
    try:
        import session_rotate
        return session_rotate.restart_door(rest[0] if rest else '')
    except (Exception, SystemExit):  # noqa: BLE001 - a door that cannot be read never stops a message
        return ''


def allowed_boundaries(machine):
    default = {'work': {'work'}, 'personal': {'personal', 'work'},
               'shared': {'personal', 'work'}}[machine['boundary']]
    # `runs` only narrows: a work machine can never be widened to personal tasks.
    return default & set(machine['runs']) if machine.get('runs') else default


# A machine is either being set up or ready for regular work. Only `set-state --state ready --pass-table FILE`
# makes it ready, and only when that verify pass table has no failing row (Simon, 2026-12-11: setup first, then
# normal tasks). A registry entry with no state predates the field and is treated as setup until marked.
MACHINE_STATES = ('setup', 'ready')
FAILING_ROW_WORDS = ('FAIL', 'PARTIAL', 'BLOCKED', 'PENDING', 'TODO', 'NOT RUN', 'SKIPPED')


def state_reason(machine, task):
    """None when the machine's setup state lets it take the task: a ready machine takes any task, a machine in setup
    takes only its own setup jobs (task setup: true)."""
    if quiet_active(machine.get('_quiet_order')):
        return 'machine quiet by verified sleep order'
    state = machine.get('state') or 'setup'
    if state == 'ready' or task.get('setup'):
        return None
    return ('machine in setup: regular work waits until every setup verify row passes '
            '(machine_allocator.py set-state --name %s --state ready --pass-table FILE)' % machine['name'])


SETUP_STALL_S = 2 * 3600


def setup_stall(machine, queued, at=None):
    """The loud line for a machine held out of regular work while work waits, or None. A machine sits in setup only
    while its setup runs; past SETUP_STALL_S beside queued work it is idle capacity (asus sat in setup four days
    after a sleep hold reused setup state, 2026-12-17..21). The orchestrator resumes the setup run, which ends in
    `set-state ready`; only a human-only row in that run is Simon's."""
    if (machine.get('state') or 'setup') == 'ready' or not queued or quiet_active(machine.get('_quiet_order')):
        return None
    at = time.time() if at is None else at
    since = machine.get('setup_since')
    if since is not None and at - since < SETUP_STALL_S:
        return None
    age = '%.1f h' % ((at - since) / 3600) if since is not None else 'since before setup_since was recorded'
    name = machine['name']
    return ('SETUP HOLDS IDLE MACHINE: %s in setup %s (%s) beside %d queued item(s); resume its setup now: '
            'python3 ~/.agents/bin/worker_launch.py --on %s --setup with /sk:setup-remote-machine-copilot '
            '(rerun the § 7 verify rows), then machine_allocator.py set-state --name %s --state ready '
            '--pass-table <table>; report only a human-only row to Simon'
            % (name, age, machine.get('setup_reason') or 'no reason recorded', queued, name, name))


def failing_rows(table_text):
    """Rows of a markdown pass table whose verdict cell is not a pass (FAIL, PARTIAL, ...), as stripped lines."""
    bad = []
    for line in table_text.splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if len(cells) < 2 or set(cells[0]) <= set('-: ') or cells[1].lower() == 'verdict':
            continue
        verdict = cells[1].upper()
        if not verdict.startswith('PASS') or any(w in verdict for w in FAILING_ROW_WORDS):
            bad.append(line.strip())
    return bad


def hard_filter(machine, task):
    """Return None when the machine may run the task, else the refusal reason."""
    reason = state_reason(machine, task)
    if reason:
        return reason
    audit_data = machine.get('audit')
    if not audit_data:
        return 'no capability audit; run machine_allocator.py audit --name %s' % machine['name']
    # Only an iOS or Android task's native stage (simulator, emulator, Xcode build) needs the native machine;
    # its code stage (edits, unit and web tests, review, CI waits, PR work) places like general work.
    cap = None if task.get('stage') == 'code' else KINDS[task.get('kind') or 'general']  # held rows may carry kind None
    if cap and not host_platform.has(cap, audit_data):
        return host_platform.reason(cap, audit_data)
    if task['boundary'] not in allowed_boundaries(machine):
        return '%s machine does not run %s tasks' % (machine['boundary'], task['boundary'])
    import login_ends
    if task['agent'] in login_ends.signed_out().get('local' if machine.get('local') else machine['name'], ()):
        return 'its %s login ended; `agent_runtime.py subscriptions` there names the sign-in' % task['agent']
    logins = [s for s in machine.get('subscriptions', []) if s['agent'] == task['agent']]
    if machine.get('local') and task['agent'] == 'claude':  # a profile's own login folder here, beside the entry's
        import boundaries
        logins += [{'agent': 'claude', 'boundary': c} for c in boundaries.own_login_classes()]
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


def full_cpu_budget(machine):
    """An explicitly full-budget Linux worker. Other hosts and partial budgets retain their existing limits."""
    return (machine.get('cpu_budget') == 1.0 and (machine.get('audit') or {}).get('os') == 'linux'
            and machine.get('role') != 'orchestrator' and (not machine.get('local') or machine.get('role') == 'worker'))


def room(load):
    """The machine's own answer in its live reading (bin/host_platform.py room): how much of it our work may use, and why no heavy job starts there now."""
    got = (load or {}).get('room')
    return got if isinstance(got, dict) else {}


def turns_away(load):
    """The machine's own no to new work, for everybody who hands work out, or None. One that has its own rules and could not say is a no too: the
    work goes elsewhere, and nobody guesses a yes. Work that is there already asks the machine itself (bin/local-capacity.py)."""
    said = room(load)
    return said.get('no') or ('gave no answer about its room: %s' % said['error'] if said.get('error') else None)


def unasked(load):
    """The reading without the machine's own answer, for work that is there already: it adds nothing new, and no answer may hold it for ever."""
    return dict(load, room=None) if load else load


def cpu_steal_fraction(load):
    value = load.get('cpu_instant_steal_percent', load.get('steal_percent'))
    return max(0.0, min(1.0, value / 100.0)) if isinstance(value, (int, float)) and math.isfinite(value) else 0.0


def cpu_contention_reason(machine, load):
    """CPU steal discounts throughput; only a sustained unusable Linux sample refuses work."""
    if (machine.get('audit') or {}).get('os') != 'linux':
        return None
    average = load.get('steal_percent')
    window = load.get('cpu_average_window_s', 0) or 0
    age = ((load.get('sampled_at') or load.get('cpu_average_at') or 0) -
           (load.get('cpu_average_at') or load.get('sampled_at') or 0))
    if (cpu_steal_fraction(load) > UNUSABLE_STEAL_PERCENT / 100 and
            isinstance(average, (int, float)) and average > UNUSABLE_STEAL_PERCENT and
            window >= UNUSABLE_STEAL_WINDOW_S and 0 <= age <= window):
        return 'CPU steal %.1f%% sustained for at least %d seconds (unusable)' % (average, UNUSABLE_STEAL_WINDOW_S)
    return None


def budget_reason(machine, load):
    """Honor a declared partial CPU share; a full worker uses measured health, never an invented credit cap."""
    contention = cpu_contention_reason(machine, load)
    if contention:
        return contention
    budget = machine.get('cpu_budget')
    if not budget:
        return None
    if full_cpu_budget(machine):
        if 'cpu_instant_percent' in load and load.get('cpu_instant_percent') is None:
            return 'full CPU budget: current CPU sample unavailable'
        steal = load.get('steal_percent')
        if not isinstance(steal, (int, float)) or not math.isfinite(steal) or not 0 <= steal <= 100:
            return 'full CPU budget: CPU steal sample unavailable; wait for a measured sample'
        if load.get('mem_available_gib') is None or load.get('swap_io_mib_s') is None:
            return 'full CPU budget: memory/swap sample unavailable; wait for a measured sample'
        return thrash_reason(load, machine) or cpu_backlog_reason(machine, load)
    fifteen = load.get('load15_per_core')
    if fifteen is not None and fifteen >= budget:
        return 'provider CPU budget: 15-min load %.2f per core at or over %.2f' % (fifteen, budget)
    return None


def load_counts_io(machine, load):
    """True when a macOS load average is no CPU signal: macOS counts disk-wait threads in it, so a measured CPU idle
    at or over busy_idle_percent clears it (Simon 2026-12-18: load 22-224 at 53% idle refused his priority stack
    for 25 minutes). A macOS host idle under that line keeps the load ceiling: the two agree it is saturated."""
    idle = load.get('cpu_idle_percent')
    return ((machine.get('audit') or {}).get('os') == 'macos' and isinstance(idle, (int, float))
            and math.isfinite(idle) and idle >= thresholds()['busy_idle_percent'])


def on_mac(machine):
    """A processor line or pacing band of ours refuses no start on a Mac: macOS shares a busy processor itself and its
    load counts disk wait (Simon 30 Dec 2026, "the MacBook already self regulates"). Linux servers keep theirs."""
    return (machine.get('audit') or {}).get('os') == 'macos'


def next_start_reason(unseen, load):
    """'Start one, read, then the next', the one meaning of it: past a line or count of ours the next start goes when
    the last one is seen at work and the kernel level is not critical. `unseen`: started, not seen at work yet."""
    if (load.get('memory_pressure_level') or 0) >= 4:
        return 'macOS memory pressure is critical'
    if unseen:
        return 'the last start is not seen at work yet, one start at a time'
    return None


def cpu_backlog_reason(machine, load):
    """Every new dispatch on a Linux machine observes the latest one-minute run queue; a Mac has no such line."""
    if on_mac(machine):
        return None
    if load.get('load_per_core', 0) > 1.5:
        return 'load backlog %.2f per vCPU exceeds 1.5 (overloaded); queue new work' % load['load_per_core']
    return None


def busy_reason(machine, load):
    """Why a machine takes no new work now, or None. CPU idle now decides CPU when measured; the load average is
    only the fallback, because it lags on Linux and counts I/O-blocked threads on macOS."""
    budget = turns_away(load) or budget_reason(machine, load) or cpu_contention_reason(machine, load) or cpu_backlog_reason(machine, load)
    if budget:
        return budget
    if full_cpu_budget(machine):
        return None  # budget_reason already checked measured steal, memory and swap
    if is_dedicated(machine):  # CPU at 100% is the point of a dedicated box; steal and memory still stop it
        return thrash_reason(load, machine)
    os_name = machine['audit'].get('os', 'linux')
    limit = BUSY_LOAD_PER_CORE.get(os_name, 1.0)
    if load.get('cpu_idle_percent') is None and load['load_per_core'] >= limit:
        return 'load %.2f per core over %.1f' % (load['load_per_core'], limit)
    t = thresholds()
    idle = load.get('cpu_idle_percent')
    if idle is not None and idle < t['busy_idle_percent']:
        return 'CPU idle %.0f%% under %d%%' % (idle, t['busy_idle_percent'])
    return thrash_reason(load, machine)


def start_refusal(machine, load):
    """busy_reason where its answer would refuse a start: a Mac's processor and load readings only rank it, never refuse."""
    if on_mac(machine):
        return turns_away(load) or budget_reason(machine, load) or thrash_reason(load, machine)
    return busy_reason(machine, load)


def thrash_reason(load, machine=None):
    """Memory's no to new work, or None. A Mac that states its pressure level refuses at critical only: warn, little
    available RAM and swap paging are lines of ours there and refuse nothing (Simon 30 Dec 2026; past the paging line
    placement goes one start at a time). Without a level (Linux, or a Mac level unread) the measured lines apply: PSI
    memory, swap paging, available RAM under the floor. Swap IN USE is never a reason on its own: both kernels leave
    old pages in swap for hours after a squeeze ends (2026-12-16: a 24 GiB Mac at 9.6/11 GiB swap, pressure normal,
    6.5 GiB available and 54% free was deferred for over 2 hours by a swap-percent line)."""
    t = thresholds()
    sampled = load.get('ram_sampled_at')
    if sampled is not None and (type(sampled) not in (float,int) or not math.isfinite(sampled)
                                or not -5 <= time.time()-sampled <= 60):
        return 'available RAM sample is stale or invalid; refresh native load'
    physical = load.get('measured_mem_available_gib',load.get('mem_available_gib'))
    if sampled is not None and physical is None:
        return 'native available RAM sample unavailable; refresh native load'
    if physical is not None and (type(physical) not in (float,int) or not math.isfinite(physical) or physical < 0):
        return 'invalid native available RAM sample; refresh native load'
    level = load.get('memory_pressure_level')
    if (level or 0) >= 4:
        return 'macOS memory pressure critical; queue heavy work'
    return None if level is not None else _memory_line_reason(load, machine, physical, t)


def _memory_line_reason(load, machine, physical, t):
    """The measured memory lines of a machine that states no pressure level: Linux PSI memory, swap paging at the
    thrash line, available RAM under the machine's floor. None when every measured line is clear."""
    psi = load.get('psi_memory_some10')
    if psi is not None and psi >= t['busy_psi_memory']:
        return 'memory stall (PSI some) %.0f%% over %d%%' % (psi, t['busy_psi_memory'])
    swap = load.get('swap_io_mib_s')
    if swap is not None and swap >= t['busy_swap_mib_s']:
        return 'swap paging %.1f MiB/s, at or over %s (memory thrash)' % (swap, t['busy_swap_mib_s'])
    floor = memory_floor_gib(machine, load)
    if load.get('mem_available_gib') is not None and load['mem_available_gib'] < floor:
        projected = load['mem_available_gib']
        if physical != projected:
            return ('available RAM %.1f GiB measured; %.1f GiB committed plus %g GiB floor exceeds it'
                    % (physical,physical-projected,floor))
        return 'available RAM %.1f GiB under %g' % (projected, floor)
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


def overload_reason(machine, load):
    return cpu_backlog_reason(machine, load) or (budget_reason(machine, load) if full_cpu_budget(machine) else None)


def worker_full_reason(machine, load):
    """Why a worker takes no more work before the orchestrator does, or None: thrash, steal, or CPU idle under
    worker_full_idle_percent (about 100% busy). A worker over the ordinary busy line but under this still fills."""
    t = thresholds()
    budget = turns_away(load) or budget_reason(machine, load) or cpu_contention_reason(machine, load) or cpu_backlog_reason(machine, load)
    if budget:
        return budget
    if full_cpu_budget(machine):
        return None  # a short steal spike is not sustained contention; budget_reason owns this profile
    used = _cpu_used_share(machine, load)
    if not (is_dedicated(machine) or full_cpu_budget(machine)) and used >= 1.0 - t['worker_full_idle_percent'] / 100.0:
        return 'worker full: CPU %.0f%% used, at or over %d%%' % (100 * used, 100 - t['worker_full_idle_percent'])
    return thrash_reason(load, machine)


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


def expected_throughput(machine, load, fallback_single=1.0):
    hw = machine['audit']['hardware']
    cores = max(1, hw.get('cores') or 1)
    steal, share = cpu_steal_fraction(load), room(load).get('share') or 1.0
    busy = load.get('cpu_busy_percent')
    if not isinstance(busy, (int, float)):
        idle = load.get('cpu_idle_percent')
        busy = max(0.0, 100 - idle - 100 * steal) if isinstance(idle, (int, float)) else None
    used = (cores * min(1.0, busy / max(1, 100 * (1 - steal))) if busy is not None else
            cores * max(0.0, load.get('load_per_core', 0)))
    workers = load.get('active_workers')
    reserved = load.get('reserved_workers', 0)
    worker_load = (workers if workers is not None else 0) + reserved
    free = max(0.0, cores * share - max(used, worker_load * SLOT_CORES))
    if load.get('mem_available_gib') is not None:
        free = min(free, max(0, load['mem_available_gib'] / SLOT_RAM_GIB))
    speed = cpu_speed(machine)
    single = speed['single'] if speed else fallback_single
    return {'expected_throughput': single * free * (1 - steal),
            'effective_capacity': single * cores * share * (1 - steal), 'free_cores': free,
            'steal_discount': 1 - steal, 'active_workers': workers, 'reserved_workers': reserved,
            'logical_cores': cores}


def priority_busy_reason(machine, load):
    """Dedicated CPU admission may fill the box; urgent speed preference still needs actual CPU room."""
    reason = busy_reason(machine, load)
    if reason:
        return reason
    idle = load.get('cpu_idle_percent')
    if idle is not None and idle < thresholds()['busy_idle_percent']:
        return 'priority needs CPU headroom (idle %.1f%%)' % idle
    if headroom(load, machine['audit']['hardware'], BUSY_LOAD_PER_CORE.get(machine['audit'].get('os'), 1)) <= 0:
        return 'priority needs measured headroom'
    return None


def saturated(machine, load):
    """Busy now (busy_reason) AND the 5-minute average over the busy line: a sustained squeeze, not a burst."""
    limit = BUSY_LOAD_PER_CORE.get(machine['audit'].get('os', 'linux'), 1.0)
    five = load.get('load5_per_core')
    return five is not None and five >= limit and busy_reason(machine, unasked(load)) is not None  # a no to new work moves none that runs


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
# while five paused workers waited on a manual "resume heavy"). fill_reserve_slots: CPU slots kept free beyond the one
# the resumed task takes, so a running priority worker is never slowed. fill_window_min_s / fill_window_max_s:
# hysteresis, free on two reads at least min apart with no read gap over max, so a passing dip never starts work.
THRESHOLDS = {'running_min_remaining_s': 1800, 'running_min_saturated_s': 600, 'split_min_slice_s': 900,
              'busy_swap_mib_s': host_platform.SWAP_THRASH_MIB_S, 'busy_idle_percent': 15,
              'park_idle_min': 30, 'park_batch': 4, 'park_settle_s': 20, 'park_min_gain_gib': 0.1, 'busy_psi_memory': 20,
              'prs_in_work': 4,  # open pull requests with a worker at work, over all machines (work_queue.py work_cap)
              'worker_full_idle_percent': 5, 'fill_reserve_slots': 1, 'fill_window_min_s': 120,
              'fill_window_max_s': 1800,
              **{k: v for k, v in admission_pacing.DEFAULTS.items() if k != 'backlog_load_per_core'},
              'backlog_load_per_core': 1.5}


def thresholds():
    try:
        tuned = json.loads((agents_home() / 'state' / 'allocator-thresholds.json').read_text()).get('values', {})
    except (OSError, ValueError):
        tuned = {}
    return {k: tuned.get(k, v) for k, v in THRESHOLDS.items()}


def balance_decision(machines, loads, task, source, state, remaining_s=0, checkpoint_clean=False,
                     saturated_for_s=0, pinned=None, handoff_s=HANDOFF_SEED_S, setup_s=None, rebuild_s=None, history=()):
    """Move a task off `source`? state 'queued': steal it whenever the source is saturated and another eligible
    machine has headroom (work stealing). state 'running': let it finish unless ALL hold: at least
    running_min_remaining_s left, a clean checkpoint (committed and pushed, no live stack, simulator or port),
    the source saturated for at least running_min_saturated_s, and moving beats staying (move_decision)."""
    t = thresholds()
    for seconds in (remaining_s, saturated_for_s, handoff_s, setup_s, rebuild_s):
        if seconds is not None:
            duration(seconds)
    moved = priority_decision(machines, loads, task, source, state, checkpoint_clean, pinned)
    if moved:
        return moved
    if state == 'running':
        blockers = [why for bad, why in (
            (remaining_s < t['running_min_remaining_s'], 'under %d s left' % t['running_min_remaining_s']),
            (setup_s is None or rebuild_s is None, 'setup and rebuild time estimates required'),
            (not checkpoint_clean, 'no clean checkpoint (commit, push, no live stack)'),
            (saturated_for_s < t['running_min_saturated_s'], 'source saturated under %d s' % t['running_min_saturated_s']))
            if bad]
        gate = migration_gate(history)
        if gate:
            blockers.append(gate)
        if blockers:
            return {'move': False, 'from': source, 'to': None, 'reason': 'let it finish: ' + '; '.join(blockers)}
        return move_decision(machines, loads, task, source, remaining_s, pinned, handoff_s, setup_s, rebuild_s)
    decision = move_decision(machines, loads, task, source, max(remaining_s, 1), pinned, 0)
    if decision.get('to') and not pinned and 'not saturated' not in decision.get('reason', ''):
        decision.update(move=True, reason='steal queued work: %s is saturated, %s has headroom' % (source, decision['to']))
    return decision


def priority_decision(machines, loads, task, source, state, checkpoint_clean=False, pinned=None):
    """The priority half of should-move, or None to fall through to the load rules. A low task on the orchestrator
    moves to a worker that can take it; a high task on a machine past its busy line moves to one under its own line.
    Only queued work is eligible for this shortcut."""
    level = task.get('priority')
    by_name = {m['name']: m for m in machines}
    here, load = by_name.get(source), loads.get(source)
    if level not in ('live', 'high', 'low') or pinned or not here or not load or not here.get('audit'):
        return None
    if state != 'queued':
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
    if urgent(level) and busy_reason(target, loads[target['name']]):
        return None
    why = ('low priority leaves the orchestrator for a worker' if level == 'low' else
           '%s priority leaves %s (%s) for a machine under its busy line' % (level, source, busy_reason(here, load)))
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


def move_decision(machines, loads, task, source, remaining_s, pinned=None, handoff_s=HANDOFF_SEED_S, setup_s=0, rebuild_s=0):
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
    if busy_reason(target, loads[target['name']]):
        return dict(out, reason='no other eligible machine has headroom')
    source_speed, target_speed = cpu_speed(here), cpu_speed(target)
    relative_time = source_speed['single'] / target_speed['single'] if source_speed and target_speed else 1.0
    target_s = remaining_s * relative_time * stretch(target, loads[target['name']])
    move_s = setup_s + rebuild_s + handoff_s + target_s
    if not math.isfinite(stay_s) or not math.isfinite(move_s):
        return dict(out, reason='finish-time estimate exceeds finite range')
    out.update(to=target['name'], stay_s=stay_s, move_s=move_s, setup_s=setup_s, rebuild_s=rebuild_s, move=move_s < stay_s)
    out['reason'] = '%s %s: stay %d s vs move %d s' % ('move to' if out['move'] else 'stay; would move to',
                                                       target['name'], stay_s, move_s)
    return out


def place(machines, loads, task, count=1, held=(), queue_row=None):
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
        reason = queue_fits(queue_row, machine) if queue_row is not None else None
        reason = reason or hard_filter(machine, task)
        if not reason:
            reason, brokered = needs_filter(machine, task, machines, loads)
        if reason:
            refused[machine['name']] = reason
            continue
        eligible.append((machine, dict(load)))
        broker[machine['name']] = brokered
    result = {'placements': [], 'refused': refused, 'busy': busy, 'fallback': False, 'saturated': False,
              'spill': False, 'spilled_from': None, 'yield': [], 'finish': {}}
    if not eligible:
        return result
    # A temporary setup/auth/reachability refusal must not erase the orchestrator's load cap.
    # A native stage still belongs on its required platform and uses that platform's heavy lease.
    native = task.get('stage') == 'native' or (task.get('stage') != 'code' and KINDS[task.get('kind') or 'general'] == 'ios-simulator')
    measured = any(cpu_speed(m) for m, _ in eligible)
    speeds = [cpu_speed(m) for m, _ in eligible if cpu_speed(m)]
    median_single = statistics.median(s['single'] for s in speeds) if speeds else 1
    median_per_core = statistics.median(s['per_core'] for s in speeds) if speeds else 1
    def capacity_of(machine):
        speed = cpu_speed(machine)
        hw = machine['audit']['hardware']
        return speed['capacity'] if speed else (hw.get('physical_cores') or hw['cores']) * median_per_core
    max_capacity = max(capacity_of(m) for m, _ in eligible)
    max_logical_capacity = max((cpu_speed(m) or {}).get('single', median_single) * m['audit']['hardware']['cores'] for m, _ in eligible)
    max_ram = max(m['audit']['hardware']['ram_gib'] or 0 for m, _ in eligible) or 1
    # Objective (Simon, 2026-12-24): "the load balancer ... needs to be just optimized towards the KPIs and it needs to
    # be dynamic": among the machines with room, the one expected to finish first (bin/finish_time.py: its usual wait for a
    # heavy step plus the run time there). Estimates within a tenth are the same: then a worker before the
    # orchestrator, a strong machine before a weak one, then the most headroom. No fixed "servers first".
    # The orchestrator still comes last in two cases: Mac-only work is waiting for it (mac_waits), and low work.
    # Tiers only name what was picked: 0 a strong worker, 1 a weak one, 2 the orchestrator, 3 a weak orchestrator for
    # a big task; 4 every machine past its line and not thrashing, most headroom first, only when none has room.
    # A thrashing machine never takes new work. Mac-only work (iOS native) has only the orchestrator eligible.
    # Three task fields bend this (references/parallelization.md § Place tasks across machines):
    # prefer: Simon's placement word ("on remote", "on this machine") names the first choice, never a cap: it wins
    #   while under its busy line and spills to a machine under its own line once it is not (spilled_from).
    # priority 'high': first claim on a capable worker with headroom; the orchestrator is spill capacity. ORCHESTRATOR_MAX_LOAD_PER_CORE, thrash and budget still hold.
    # measure: a timing or performance run places like normal work on the least-loaded eligible machine and runs its
    #   arms INTERLEAVED (ab_plan), so shared load hits both arms alike; only --quiet (an absolute number, never an
    #   A/B) waits for a machine under its busy line. Its placement carries the load it ran at.
    # priority 'low' (upkeep, SRE and bot work, re-checks of green PRs, backlog, config learning): workers only while
    #   any worker passes the hard filters, a full one before the orchestrator. It takes the orchestrator last, only
    #   under its busy line, and never while high work is held there or held past its line on any machine (that high
    #   work gets the orchestrator first: priority_moves). High work treats low work held on a machine as yielding:
    #   the orchestrator core cap does not stop it there, and the placement lists that low work under 'yield'.
    names = [m for m, _ in eligible]
    strong_elsewhere = sorted(
        m['name'] for m in names if 0.5 * capacity_of(m) / max_capacity
        + 0.5 * (m['audit']['hardware']['ram_gib'] or 0) / max_ram >= STRONG_STRENGTH)
    any_worker = any(not is_orchestrator(m, names) for m in names)
    prefer, high, measure = task.get('prefer'), urgent(task.get('priority')), bool(task.get('measure'))
    quiet = measure and task.get('quiet')  # an absolute number: only a machine under its busy line
    low = task.get('priority') == 'low'
    rows_of = lambda levels: [r for r in held if (r.get('task') or {}).get('priority') in levels]  # noqa: E731
    high_rows, low_rows = rows_of(URGENT), rows_of(('low',))
    by_name = {m['name']: (m, l) for m, l in eligible}
    high_waiting = sorted({r['name'] for r in high_rows if r['name'] in by_name
                           and busy_reason(*by_name[r['name']])})
    for _ in range(count):
        ranked, waiting_behind = [], set()  # a Mac past a line or count of ours goes after every free server
        for machine, load in eligible:
            if task.get('succeeds_on') == machine['name']:
                load = unasked(load)  # it takes the place of a worker there (agent_cap)
            hw = machine['audit']['hardware']
            lead = is_orchestrator(machine, names)
            if turns_away(load) or thrash_reason(load, machine) or budget_reason(machine, load) or cpu_contention_reason(machine, load) or cpu_backlog_reason(machine, load):
                busy[machine['name']] = start_refusal(machine, load) or thrash_reason(load, machine)
                continue
            spent = account_reason(load, task, machine)
            if spent:  # free CPU without a free account starts a worker that must stop again
                busy[machine['name']] = spent
                continue
            crowd = crowd_reason(machine, load, task)
            if crowd:  # holds for every priority: waiting in the queue beats overloading the machine
                busy[machine['name']] = crowd
                continue
            if load.get('pace_reason') and not (high or native or measure):
                busy[machine['name']] = load['pace_reason']
                continue
            yields = high and any(r['name'] == machine['name'] for r in low_rows)
            unread = lead and load.get('agents_unread') and not (
                native or task.get('platform') == 'macos' or task.get('succeeds_on') == machine['name'])
            if unread and not on_mac(machine):
                busy[machine['name']] = 'its agents were not read; only work that can run nowhere else starts here'
                continue
            loaded = lead and not native and not yields and load['load_per_core'] >= ORCHESTRATOR_MAX_LOAD_PER_CORE
            paging = (load.get('swap_io_mib_s') or 0) >= thresholds()['busy_swap_mib_s']
            past_line = on_mac(machine) and (loaded or unread or paging)
            if past_line:
                waits = next_start_reason(load.get('reserved_workers'), load)
                if waits:
                    busy[machine['name']] = waits
                    continue
            if loaded and not on_mac(machine):
                busy[machine['name']] = ('orchestrator load %.2f per core at or over its core count; work a worker '
                                         'can run waits for one' % load['load_per_core'])
                continue
            if low and lead and any_worker:
                gate = ('it holds high work' if any(r['name'] == machine['name'] for r in high_rows) else
                        'high work on %s waits past its busy line' % ', '.join(high_waiting) if high_waiting else
                        start_refusal(machine, load))
                if gate:
                    busy[machine['name']] = 'low priority stays off the orchestrator: ' + gate
                    continue
            full = (priority_busy_reason(machine, load) if high else
                    busy_reason(machine, load) if (lead or measure) else worker_full_reason(machine, load))
            if full and quiet:
                busy[machine['name']] = full + '; a --quiet timing run waits for a machine under its busy line'
                continue
            capacity = capacity_of(machine)
            strength = 0.5 * capacity / max_capacity + 0.5 * (hw['ram_gib'] or 0) / max_ram
            strong = strength >= STRONG_STRENGTH
            if not strong and not lead and task['size'] == 'big' and strong_elsewhere:
                busy[machine['name']] = 'small jobs only: a big job waits for %s' % ', '.join(strong_elsewhere)
                continue
            if full:
                busy[machine['name']] = full
                over = overload_reason(machine, load) if task.get('stage') != 'native' else None
                if over:  # Mac-only native work keeps the Mac's room; its own lease gates it
                    busy[machine['name']] = full + '; ' + over
                    continue  # past every line with no CPU left: queue for headroom, never pile on
                tier = 4  # past every line: the one with the most headroom left, worker or orchestrator
            else:
                busy.pop(machine['name'], None)
                tier = (2 if strong or task['size'] == 'small' else 3) if lead else (0 if strong else 1)
            if low and lead and any_worker:
                tier = 5  # after every worker, full ones included
            limit = BUSY_LOAD_PER_CORE.get(machine['audit'].get('os'), 1.0)
            score = (expected_throughput(machine, load, median_single)['expected_throughput'] / max_logical_capacity
                     if measured else headroom(load, hw, limit))
            # Prefer usable memory and short run queues even when instantaneous CPU idle is high.
            available = load.get('mem_available_gib')
            if available is not None:
                score *= 0.75 + 0.25 * min(1, max(0, available) / max_ram)
            score /= 1 + max(0, load['load_per_core'])
            ranked.append((tier, score, strength, machine, load))
            full_house = (on_mac(machine) and not capped_by_memory(machine)
                          and agents_held(machine, load) >= agent_cap(machine))
            if past_line or full_house:  # it takes what no free server can
                waiting_behind.add(machine['name'])
        if not ranked:
            break

        def behind(machine):
            return machine['name'] in waiting_behind or task.get('mac_waits') and is_orchestrator(machine, names)
        finish = finish_times([(e[3], e[4]) for e in ranked], task)
        roomy = [e for e in ranked if e[0] < 4 and not behind(e[3])]
        soonest = min((finish[e[3]['name']]['finish_s'] for e in roomy), default=None)

        def order(e):
            tier, score, strength, machine, _ = e
            last = tier if tier >= 4 else 1 if behind(machine) else 0
            seconds = finish[machine['name']]['finish_s']
            later = 0 if last or seconds <= finish_time.NEAR * soonest else seconds
            alike = (is_orchestrator(machine, names), strength < STRONG_STRENGTH) if last < 4 else ()
            return (last, later, *alike, -score, -strength, machine['name'])
        under = [e for e in ranked if (priority_busy_reason(e[3], e[4]) if high else busy_reason(e[3], e[4])) is None]
        pick = ([e for e in under if e[3]['name'] == prefer] or under or ranked) if prefer else ranked
        selected_plan = {}
        if not prefer and task.get('agent') in ('claude', 'codex'):
            try:
                import subscription_balance
                provider = {'claude': 'anthropic', 'codex': 'openai'}[task['agent']]
                def plan_offer(e):
                    if task['agent'] == 'claude' and e[3].get('local'):
                        import boundaries
                        if task.get('boundary') in boundaries.own_login_classes():
                            return {}  # this task uses its own folder, not the default meter in the machine probe
                    return e[4].get('quota_plans') or {}
                selected_plan = subscription_balance.placement_plan(provider, [plan_offer(e) for e in roomy])
                matches = [e for e in roomy if selected_plan and subscription_balance.placement_matches(selected_plan, plan_offer(e))]
                if matches:
                    pick = matches  # all hard admission checks already passed; this plan gets every new start while it has room
                else:
                    selected_plan = {}
            except Exception:
                selected_plan = {}  # unknown plan preference does not erase an eligible machine
        tier, score, strength, machine, load = min(pick, key=order)
        task['balance_plan'] = selected_plan
        if prefer and machine['name'] != prefer:
            mine = [e for e in ranked if e[3]['name'] == prefer]
            result['spilled_from'] = prefer
            result['spill_reason'] = (busy_reason(mine[0][3], mine[0][4]) if mine else
                                      busy.get(prefer) or refused.get(prefer) or 'not registered')
        if tier in (1, 3) and task['size'] != 'small':
            result['fallback'] = True
        if tier >= 4:
            result['saturated'] = True
        if is_orchestrator(machine, names) and any_worker and tier in (2, 3) and not any(e[0] < 2 for e in ranked):
            result['spill'] = True
        result['finish'] = {name: dict(row, room=name in {e[3]['name'] for e in ranked if e[0] < 4})
                            for name, row in finish.items()}
        result['placements'].append({'name': machine['name'], 'herdr': machine.get('herdr'),
                                     'local': bool(machine.get('local')), 'score': round(score, 3),
                                     'strength': round(strength, 3), 'cpu_speed': cpu_speed(machine),
                                     'cpu_capacity': capacity_of(machine),
                                     **expected_throughput(machine, load, median_single),
                                     'os': machine['audit'].get('os'),
                                     'speed_estimated': (cpu_speed(machine) or {}).get('estimated', True),
                                     'load_per_core': load['load_per_core'],  # the live reading it was picked at
                                     'cpu_idle_percent': load.get('cpu_idle_percent'),
                                     'orchestrator': is_orchestrator(machine, names), 'tier': tier,
                                     'finish_s': finish[machine['name']]['finish_s'],
                                     'soonest_s': min((r['finish_s'] for r in result['finish'].values() if r['room']), default=None),
                                     'broker': broker.get(machine['name'], []),
                                     'balance_plan': selected_plan,
                                     'account_login': account_login(load, task, machine) or {},
                                     'login': {'agent': task['agent'], 'boundary': task['boundary']}})
        if load.get('pace_left') is not None and not (high or native or measure):
            load['pace_left'] -= 1
            if load['pace_left'] <= 0:
                load['pace_reason'] = load.get('pace_reason') or 'paced: this window\'s admission step is used'
        if high:
            result['yield'] += [{'label': r.get('label'), 'from': machine['name']}
                                for r in low_rows if r['name'] == machine['name']]
        charge(load, machine['audit']['hardware'])
    return result


def finish_times(entries, task):
    """bin/finish_time.py's estimate for (machine, load) pairs, from the same live readings the other rules use. A Mac's
    load average counts disk waits, so a Mac with measured idle CPU is judged on that idle CPU."""
    facts = {}
    for machine, load in entries:
        cores = machine['audit']['hardware']['cores']
        share = _cpu_used_share(machine, load) if load_counts_io(machine, load) else load.get('load_per_core') or 0
        booked = ((load.get('active_workers') or 0) + load.get('reserved_workers', 0)) * SLOT_CORES
        facts[machine['name']] = dict(heavy=load.get('heavy'), single=(cpu_speed(machine) or {}).get('single'), cores=cores,
                                      used_cores=max(cores * share, booked), steal=cpu_steal_fraction(load))
    return finish_time.estimate(facts, task.get('kind') or 'general', task.get('size'))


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
        if level not in ('live', 'high', 'low') or not here or not here.get('audit') or not loads.get(r['name']):
            continue
        others = [m for m in machines if m['name'] != r['name']]
        if urgent(level):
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
        if urgent(level) and busy_reason(target, loads[target['name']]):
            continue  # nowhere under its line: moving buys nothing
        moves.append({'priority': level, 'label': r.get('label'), 'from': r['name'], 'to': target['name']})
    return moves


# parked.json is the ONE work queue (references/parallelization.md § Keep every machine fed from one queue): fill
# resumes or places only paused and queued rows; bin/work_queue.py moves a row to running when it hands it out and to
# waiting-human when a worker reports it ready for Simon or blocked on a step only he can do.
FILLABLE = ('paused', 'queued')
WHERE = ('any', 'mac')  # mac: iOS/Xcode, phone walks, the Mac's prod or Stripe-test logins; any: code, tests, review


def queue_fits(row, machine):
    """None when this machine may take the queue row, else why not: a pin to another machine, a Mac-only row on a
    machine whose audit is not macOS, or a boundary the machine does not run. fill and work_queue.py both use it."""
    refusal = state_reason(machine, {})
    if refusal:
        return refusal if quiet_active(machine.get('_quiet_order')) else 'machine in setup; task stays queued until ready'
    if machine.get('name') in row.get('_unavailable_checkouts', {}):
        return row['_unavailable_checkouts'][machine['name']]
    if row.get('constraints_pending'):
        return row['constraints_pending']
    platform = row.get('platform')
    if platform and platform != 'any' and (machine.get('audit') or {}).get('os') != platform:
        return f'requires {platform}'
    if row.get('machine') not in (None, machine.get('name')):
        return 'pinned to %s' % row['machine']
    if row.get('where') == 'mac' and (machine.get('audit') or {}).get('os') != 'macos':
        return 'Mac-only (iOS/Xcode, phone walk or a Mac-held login)'
    if row.get('boundary') and machine.get('boundary') and row['boundary'] not in allowed_boundaries(machine):
        return '%s machine does not run %s tasks' % (machine['boundary'], row['boundary'])
    return None


def queued_placement(row, machines, loads, held=()):
    """Place new work across the fleet, respecting explicit pins and the original login boundary."""
    task = dict(boundary=row.get('boundary'), kind=row.get('kind') or 'general',
                size=row.get('size') or job_size(row.get('brief')), agent=row.get('agent') or 'codex',
                priority=row.get('priority') or 'normal', stage=row.get('stage') or 'all',
                needs=row.get('needs') or [], succeeds_on=row.get('succeeds_on'), mac_waits=row.get('mac_waits'))
    if isinstance(task['needs'], str):
        task['needs'] = parse_needs(task['needs'])
    booked = {r['name']: r['full'] for r in held if r.get('full') and r.get('label') != row.get('label')}
    if booked:  # the Orchestrator's own priority job fills its machine for every other row
        row = dict(row, _unavailable_checkouts={**(row.get('_unavailable_checkouts') or {}), **booked})
    return place(machines, loads, task, held=held, queue_row=row)


def startable(row):
    """A queue row that only waits for room: nothing holds it back."""
    return row.get('state', 'queued') in FILLABLE and not row.get('discovery_hold') and not row.get('constraints_pending')


def takers(task, machines, loads):
    """The machines this queue task could start on if they stood empty: place() with every reading calm, so a pin, a platform,
    a boundary, a login or a big job on the weak box still says no and a pause, the agent cap and a busy moment do not."""
    calm = {}
    for m in machines:
        if loads.get(m['name']):
            ram = ((m.get('audit') or {}).get('hardware') or {}).get('ram_gib') or SLOT_RAM_GIB
            calm[m['name']] = dict(load_per_core=0, cpu_idle_percent=100, mem_available_gib=ram, ram_gib=ram, steal_percent=0)
    result = queued_placement(dict(task, priority='normal'), machines, calm)
    return set(calm) - set(result['refused']) - set(result['busy'])


def mac_waits(rows):
    """True while a row only a Mac can run waits for room: work any machine can run then takes the Mac last."""
    return any(startable(r) and (r.get('platform') == 'macos' or r.get('where') == 'mac') for r in rows)


def parked_path():
    return registry_path().with_name('parked.json')


def read_parked():
    try:
        return json.loads(parked_path().read_text())
    except (OSError, ValueError):
        return []


def fill_window_path():
    return registry_path().with_name('fill-window.json')


def fill_reason(machine, load, machines, ram_gib=SLOT_RAM_GIB):
    """Why a machine cannot take one more parked task now, or None: it must stay under every busy line (budget,
    steal, idle, thrash, overload) after charging the resumed task and preserving fill_reserve_slots of CPU capacity, so priority work
    already running there keeps its room; the orchestrator also stays under its core cap. `ram_gib`: what the task itself grows
    to, for one that is measured smaller than a slot; the floor that stays free is the same."""
    if quiet_active(machine.get('_quiet_order')):
        return 'machine quiet by verified sleep order'
    if not load or not machine.get('audit'):
        return 'unreachable'
    hw = machine['audit'].get('hardware') or {}
    if not hw.get('cores'):
        return 'no hardware audit'
    crowd = crowd_reason(machine, load)
    if crowd:
        return crowd
    after = dict(load)
    charge(after, hw, ram_gib=ram_gib)
    for _ in range(int(thresholds()['fill_reserve_slots'])):
        # Spare scheduling capacity protects running work. Only actual candidates
        # and pending launches consume the RAM budget; the kernel floor stays free.
        charge(after, hw, reserve_ram=False)
    why = (turns_away(after) or thrash_reason(after, machine) if on_mac(machine) else
           busy_reason(machine, after) or overload_reason(machine, after))
    if why:
        return 'no headroom with %d reserve slot(s): %s' % (thresholds()['fill_reserve_slots'], why)
    if is_orchestrator(machine, machines) and not on_mac(machine) and after['load_per_core'] >= ORCHESTRATOR_MAX_LOAD_PER_CORE:
        return 'orchestrator would reach %.2f per core (cap %.1f)' % (after['load_per_core'],
                                                                     ORCHESTRATOR_MAX_LOAD_PER_CORE)
    return None


def fill_decision(machines, loads, parked, held, window, now_ts):
    """(picks, notes, window): at most ONE parked task per machine whose free window held, by value
    (work_queue.by_value). A machine is in its window when fill_reason is None on this read and on a read at least
    fill_window_min_s earlier, with no gap over fill_window_max_s between reads; a pick restarts its window, so the
    next start waits for a fresh sustained-free reading that includes the task just resumed (no thrash). Low work
    never resumes on a machine holding high work (it yields, as in place). A queued task with no machine goes to
    the first machine in its window, through `place`, which keeps every hard filter."""
    t = thresholds()
    window, notes, picks, ready = dict(window), {}, [], []
    silent = {name: why for name, load in loads.items() if (why := turns_away(load)) and not room(load).get('no')}
    loads = {name: unasked(load) if name in silent else load for name, load in loads.items()}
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
    import work_queue
    queue = [row for row, _, _ in work_queue.by_value(parked, now_ts)]
    high_on = {r['name'] for r in held if urgent((r.get('task') or {}).get('priority'))}
    import worker_launch
    used = set()
    for row in queue:
        if row.get('state', 'queued') not in FILLABLE:
            continue
        task = dict(row)
        # A new start is checked as the pick would place it (work_queue.own_hold), the next provider included; a paused
        # worker only as what it runs on.
        pinned = worker_launch.row_pin(row)[0]
        if row.get('state') == 'paused':
            pinned = pinned or (row.get('worker') and work_queue.session_agent(row['worker']))
            task['agent'] = pinned
        else:
            task['agent'] = work_queue.own_hold(dict(row), now_ts)[2]
        problem = None
        if not task['agent']:
            problem = 'provider missing: park it again with --agent'
        elif not row.get('boundary'):
            problem = 'project boundary missing'
        elif row.get('state') == 'paused' and row.get('worker') and not row.get('machine'):
            problem = 'paused worker machine missing'
        if problem:
            for name in ready:
                if row.get('machine') in (None, name):
                    notes.setdefault(name, row['label'] + ': ' + problem)
            continue
        excluded = dict(row.get('_unavailable_checkouts') or {})
        for machine in machines:
            name = machine['name']
            if name not in ready or name in used:
                excluded[name] = 'outside the free window'
            elif name in silent and row.get('state') != 'paused':  # a paused one lives there, and no answer may hold it for ever
                excluded[name] = silent[name]
            elif row.get('priority') == 'low' and name in high_on:
                excluded[name] = 'higher priority work is held'
            elif urgent(row.get('priority')) and not on_mac(machine) and priority_busy_reason(machine, loads[name]):
                excluded[name] = 'priority requires CPU headroom'
        task['_unavailable_checkouts'] = excluded
        for agent in [task['agent'], *work_queue.other_agents(pinned, task['agent'])]:
            result = queued_placement(dict(task, agent=agent), machines, loads, held)
            if result['placements']:
                name = result['placements'][0]['name']
                used.add(name)
                picks.append(dict(row, agent=agent, to=name))
                window.pop(name, None)
                break
    for name in ready:
        if name not in used:
            notes.setdefault(name, 'free, nothing parked for it')
    return picks, notes, window


# ---------- heavy-step holds: a capped machine runs the top priority's heavy steps first ----------
# Simon 2026-12-10: the 3-slot server sat over its provider CPU budget with ~17 workers while his priority PRs waited
# and the Mac idled; placement acts only at dispatch, so every in-flight worker kept its heavy steps there and the
# orchestrator held them by hand. Mainstream schedulers rank waiting work by priority and let a higher class go
# first: Kubernetes queues a pending higher PriorityClass pod ahead of lower ones (preemptionPolicy: Never waits for
# free resources instead of evicting), Slurm's PreemptMode=SUSPEND pauses lower jobs and resumes them when the
# preemptor ends, and a GitHub Actions concurrency group keeps new runs pending without cancel-in-progress. Here
# nothing is stopped: a lower-priority worker's NEXT heavy step (build, e2e, screenshots, full matrix: every
# `local-capacity.py run`) waits at admission behind a hold file the orchestrator writes on the capped machine,
# shows a wait beacon (Herdr: "queued", not stale), and goes ahead the moment the hold lifts.
HOLD_TTL_S = 900          # a hold the orchestrator stopped refreshing lifts itself (fail open)
HOLD_REFRESH_S = 300      # rewrite an unchanged hold this long before it would lapse
HOLD_RECHECK_S = 30       # a held step re-reads the hold and its own load this often
HOLD_MAX_WAIT_S = 3600    # then exit BUSY (75) loudly: the worker parks and reports instead of waiting silently
WORKER_PRIORITY_HOURS = 4


def heavy_hold_file():
    """The hold file on THIS machine: written by the orchestrator's hold-sync (locally or over ssh), read by
    every heavy step's admission (local-capacity.py run -> hold_wait)."""
    return Path(os.environ.get('AGENT_HEAVY_HOLD_FILE') or
                os.path.expanduser('~/.local/state/agents/heavy-hold.json'))


def worker_priorities_path():
    return registry_path().with_name('worker-priority.json')


def read_worker_priorities(now_ts):
    try:
        rows = json.loads(worker_priorities_path().read_text())
    except (OSError, ValueError):
        return []
    return [r for r in rows if r.get('expires', 0) > now_ts and r.get('priority') in PRIORITIES]


def set_worker_priority(rows, worker, machine, priority, now_ts, cwd=None, label=None, hours=WORKER_PRIORITY_HOURS,
                        boundary=None):
    """rows with this worker's priority set (or cleared with priority None). One row per worker address."""
    rows = [r for r in rows if r.get('worker') != worker]
    if priority:
        rows.append({'worker': worker, 'machine': machine, 'priority': priority, 'cwd': cwd, 'label': label,
                     'boundary': boundary, 'at': now_ts, 'expires': now_ts + hours * 3600})
    return rows


def merge_orders(root):
    """PR numbers with a live merge order of Simon's in this repo's decision ledger (bin/decision_ledger.py), as strings.
    None when the ledger is missing, unreadable or holds no line this machine can verify: that is not "no orders". One that
    waits for his own condition is not live yet (decision_ledger.given)."""
    try:
        import decision_ledger
        if not decision_ledger.record_sync.lines(root, 'decisions'):
            return None
        state = decision_ledger.replay(Path(root))
        ready = [d for d in decision_ledger.ready(Path(root), state=state) if d.get('pr')]
        return {n for n in {str(d['pr']) for d in ready} if decision_ledger.given([d for d in ready if str(d['pr']) == n])} if state else None
    except Exception:  # noqa: BLE001 - any ledger failure means no merge-order signal
        return None


def merge_order_prs(root):
    """merge_orders, empty when unreadable: a hint that may raise a priority, never a gate and never a reason to lower one."""
    return merge_orders(root) or set()


def cap_reason(machine, load):
    """Why a machine is capped for heavy steps, or None: over its provider CPU budget, or past every line
    (overload or thrash). Plain busy is not a cap: placement already stops sending it new work."""
    if not load:
        return None
    return budget_reason(machine, load) or overload_reason(machine, load) or thrash_reason(load)


def release_rule(machine, load):
    """The load line under which a held step on the machine releases ITSELF, read with os.getloadavg there: the
    15-minute average per core under the budget for a budget cap, else the 1-minute average under the busy line. A full worker held
    for its 1-minute load alone is released by that load."""
    if full_cpu_budget(machine):
        if budget_reason(machine, load) == (cpu_backlog_reason(machine, load) or ''):  # steal, samples and memory are asked before it
            return {'metric': 'load1', 'per_core': thresholds()['backlog_release_load_per_core']}  # one minute's load set it, the same load lifts it
        return {'metric': 'health'}  # steal and memory: only a fresh healthy probe/hold-sync releases them
    if budget_reason(machine, load):
        return {'metric': 'load15', 'per_core': machine['cpu_budget']}
    return {'metric': 'load1', 'per_core': BUSY_LOAD_PER_CORE.get((machine.get('audit') or {}).get('os'), 1.0)}


def top_level(workers, held, parked):
    """The highest priority with work in flight or waiting anywhere: worker priorities, held placements and parked
    queued or paused rows. None when nothing carries a priority."""
    levels = [w['priority'] for w in workers]
    levels += [(r.get('task') or {}).get('priority') for r in held]
    levels += [r.get('priority') for r in parked if r.get('state', 'queued') in FILLABLE]
    levels = [lv for lv in levels if lv in LEVEL_ORDER]
    return min(levels, key=LEVEL_ORDER.get) if levels else None


def hold_plan(machines, loads, workers, held, parked, now_ts):
    """(plans, offloads). plans: {machine: hold record or None (no hold: release)}. A capped machine gets a hold
    whose floor is the top priority in flight; heavy steps of any LOWER priority wait there. offloads: each top
    priority (live or high) worker on a capped machine, with the first machine free with its reserve slot that may
    run its boundary: place its next heavy stage there (that machine runs the stage from the pushed branch)."""
    top = top_level(workers, held, parked)
    free = [m for m in machines if fill_reason(m, loads.get(m['name']), machines) is None]
    plans, offloads = {}, []
    for m in machines:
        load = loads.get(m['name'])
        why = cap_reason(m, load)
        if not why or top is None or top == 'low':
            plans[m['name']] = None
            continue
        mine = [w for w in workers if w.get('machine') == m['name']]
        plans[m['name']] = {'v': 1, 'machine': m['name'], 'floor': top, 'reason': why, 'since': int(now_ts),
                            'until': int(now_ts + HOLD_TTL_S), 'release': release_rule(m, load),
                            'workers': [{k: w.get(k) for k in ('worker', 'cwd', 'priority', 'label')} for w in mine]}
        for w in mine:
            if w['priority'] != top or not urgent(top):
                continue
            boundary = w.get('boundary') or (m.get('boundary') if m.get('boundary') in ('work', 'personal') else None)
            target = next((f for f in free if f['name'] != m['name']
                           and not queue_fits({'boundary': boundary}, f)), None)
            if target:
                offloads.append({'worker': w['worker'], 'label': w.get('label') or w['worker'], 'priority': top,
                                 'from': m['name'], 'to': target['name'], 'boundary': boundary})
    return plans, offloads


def _terminal_short(address):
    return (address or '').rsplit(':', 1)[-1].rsplit('/', 1)[-1]


# --- The first item: what goes before everything else
# 24 and 25 Dec 2026: his first pull request waited behind config checks of 45 minutes and other work's tests. The hold below
# was there and nobody fed it. Now the order the lead agent wrote names the first item on every machine by itself.
FIRST_GAP_S = 600        # the first item's next step mostly starts this soon after its last one; lower steps stay out so long
HOME_GAP_S = 1800        # where the first item's worker lives, lower steps stay out this long after its last step there
FIRST_KEEP_S = 4 * 3600  # an order nobody renewed ends by itself on the machines


def first_step_file():
    return heavy_hold_file().with_name('first-step.json')


SHELL_DIRS = re.compile(r'''(?:^|[;&|(\s])(?:cd|git\s+-C)\s+("[^"]+"|'[^']+'|[^\s;&|)]+)''')


def command_paths(command):
    """The places a step's own words name: every `cd` and `git -C` target, then every argument that is a path."""
    words = [str(word) for word in command or ()]
    named = [after for before, after in zip(words, words[1:]) if before in ('cd', '-C')]
    named += [found.strip('"\'') for word in words for found in SHELL_DIRS.findall(word)]
    paths = [word.split('=', 1)[-1] if word.startswith('-') else word for word in words]
    return named + [path for path in paths if '/' in path]


def checkouts_of(cwd):
    """[folder, head, branch] of every checkout of the repository at cwd, from one git call."""
    try:
        got = subprocess.run(['git', '-C', cwd, 'worktree', 'list', '--porcelain'], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for line in got.stdout.splitlines() if got.returncode == 0 else ():
        key, _, value = line.partition(' ')
        if key == 'worktree':
            found.append([os.path.realpath(value), '', ''])
        elif found and key == 'HEAD':
            found[-1][1] = value
        elif found and key == 'branch':
            found[-1][2] = value.removeprefix('refs/heads/')
    return found


def place_named(items, cwd, command, trees):
    """(place, item) of the item whose branch or head is checked out where the command's own words point, else (None, None).
    Only a path that exists counts, in the deepest checkout around it: a number in free text never does."""
    for path in command_paths(command) if trees else ():
        full = os.path.realpath(os.path.join(cwd, os.path.expanduser(path)))
        around = [tree for tree in trees if full == tree[0] or full.startswith(tree[0] + os.sep)]
        if not around or not os.path.exists(full):
            continue
        _, head, branch = max(around, key=lambda tree: len(tree[0]))
        for place, item in enumerate(items):
            if branch and branch == item.get('branch') or head and head == item.get('head'):
                return place, item
    return None, None


def item_place(hold, cwd, now_ts=None, command=(), who=()):
    """(place, item) of the listed item this step belongs to; (None, None) for any other work. The checkout it starts in
    decides: its branch, its head or the number in its folder's name; a worktree on another branch is other work, whoever
    starts it there. Else (the main or a detached checkout) a checkout its command names (place_named), else who starts it: a terminal or --owner in `who` that the hold names as a worker of the item. 29 Dec 2026: the first
    item's steps started from the main checkout, were never marked first and waited 20 minutes while others passed."""
    items = (hold or {}).get('first') or ()
    if not items or not cwd or (hold.get('first_until') or 0) <= (now_ts or time.time()):
        return None, None
    try:
        got = subprocess.run(['git', '-C', cwd, 'rev-parse', 'HEAD', '--abbrev-ref', 'HEAD'], capture_output=True, text=True, timeout=5)
        words = got.stdout.split() if got.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired):
        words = []
    head, branch = words if len(words) == 2 else ('', '')  # a detached checkout names its branch HEAD
    for place, item in enumerate(items):
        if (branch and branch == item.get('branch') or head and head == item.get('head')
                or re.search(r'(?<!\d)%s(?!\d)' % re.escape(str(item['pr'])), str(cwd))):
            return place, item
    trees, here = checkouts_of(str(cwd)), os.path.realpath(str(cwd))
    linked = [tree for tree in trees[1:] if here == tree[0] or here.startswith(tree[0] + os.sep)]
    if linked and max(linked, key=lambda tree: len(tree[0]))[2]:
        return None, None
    place, item = place_named(items, str(cwd), command, trees)
    if item:
        return place, item
    mine = {_terminal_short(str(name)) for name in who if name}
    for place, item in enumerate(items):
        if mine & {_terminal_short(name) for name in item.get('workers') or ()}:
            return place, item
    return None, None


def first_lock_file(pr):
    return first_step_file().with_name('first-step-%s.lock' % pr)


def first_step_lives(pr):
    """True while a step of this item waits or runs on this machine: it holds a shared lock on the item's lock file, which
    the kernel frees when the step ends or dies. A pid cannot say that: a sandboxed worker has its own PID namespace
    (bin/local-capacity.py liveness judges a lease the same way)."""
    try:
        with open(first_lock_file(pr)) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


@contextmanager
def first_step(cwd, hold=None, command=(), who=()):
    """While the first item's heavy step waits or runs here, lower steps on this machine stay out, and for a short while after."""
    hold = read_hold() if hold is None else hold
    place, item = item_place(hold, cwd, command=command, who=who)
    if place != 0:
        yield place
        return
    # pid: only for a waiter that loaded this module before the lock did its work
    path, mark, lock = first_step_file(), dict(pr=item['pr'], pid=os.getpid(), at=time.time()), None
    try:
        lock = open(first_lock_file(item['pr']), 'a')
        fcntl.flock(lock, fcntl.LOCK_SH)  # before the mark: no reader sees a running step unlocked
        _write_rows(path, mark)
    except OSError:
        pass  # a mark is a hint: the step itself goes on
    try:
        yield place
    finally:
        try:
            _write_rows(path, dict(mark, ended=time.time()))
        except OSError:
            pass
        if lock:
            lock.close()


def first_here(hold, now_ts, gap=None):
    """Why lower work waits for the first item on this machine, or None: its step waits or runs here, or ended just now. A
    machine the first item doesn't use stays open to the rest."""
    items = (hold or {}).get('first') or ()
    if not items or (hold.get('first_until') or 0) <= now_ts:
        return None
    home, gap = hold.get('home'), gap or FIRST_GAP_S
    if home:  # its worker lives here and computes here. A worker that only writes or waits keeps no machine empty: on 28 Dec 2026
        gap = max(gap, HOME_GAP_S)  # a landing check stood still for 12 minutes on an idle server, for an item with no step to run
    try:
        if not first_step_lives(items[0]['pr']):  # else only a step that ended just now holds; a dead one left no end
            mark = json.loads(first_step_file().read_text())
            if str(mark['pr']) != str(items[0]['pr']) or mark.get('ended') is None or now_ts - mark['ended'] >= gap:
                return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return '#%s goes first (%s) and %s this machine' % (items[0]['pr'], items[0].get('why') or 'the written order',
                                                       'its worker computes on' if home else 'uses')


def names_item(item, row):
    """Whether a worker, queue row or terminal is about this item: its number in the folder, its own `pr`, a label that
    names the PR (work_queue.named_prs: #N, pr-N, fix-N and the like; any other number is not one), or its branch as
    the folder."""
    import work_queue
    pr = str(item['pr'])
    cwd = str(row.get('cwd') or '').rstrip('/')
    return bool(re.search(r'(?<!\d)%s(?!\d)' % re.escape(pr), os.path.basename(cwd))
                or pr in (str(row.get('pr') or ''), work_queue.row_pr(row))
                or pr in work_queue.named_prs(row.get('label'))
                or item.get('branch') and cwd.endswith('/' + item['branch'].rsplit('/', 1)[-1]))


def lives_on(item, workers):
    """The machines where a worker of this item is at work."""
    return {w.get('machine') for w in workers if names_item(item, w)}


def item_workers(item, machine, machines, workers, rows=(), terms=()):
    """The names and addresses of this machine's workers on the item, from the worker list, the queue rows and `hc ls`, so
    a step that starts outside the item's checkout is still known there as its own (item_place)."""
    def here(where, address):
        address = str(address or '')
        where = address.split('/', 1)[0] if '/' in address else where or 'here'
        return (machine_alias({'machines': machines}, where) or {}).get('name') == machine['name']

    open_rows = [r for r in rows if r.get('state', 'queued') in FILLABLE + ('running',)]  # a row that waits or ended names no one
    named = {str(r['worker']) for r in (*workers, *open_rows)
             if r.get('worker') and names_item(item, r) and here(r.get('machine'), r['worker'])}
    for t in terms:
        if (t.get('state') == 'live' and t.get('address') and here(None, t['address'])
                and (str((t.get('labels') or {}).get('queue.pr') or '') == str(item['pr'])
                     or t.get('name') in named or names_item(item, {'label': t.get('name')}))):
            named.add(str(t['address']))
    return sorted(named)


def with_first(machines, plans, items, now_ts, workers=(), rows=(), terms=()):
    """The plans with the first items added on every machine that may be contacted now."""
    if not items:
        return plans
    out, homes = dict(plans), lives_on(items[0], workers)
    sender = next((m['name'] for m in machines if m.get('local')), None)
    for m in machines:
        if is_ruled_out(m) or quiet_active(m.get('_quiet_order')):
            continue
        first = []
        for item in items:
            named = item_workers(item, m, machines, workers, rows, terms)
            first.append(dict(item, workers=named) if named else item)
        out[m['name']] = dict(plans.get(m['name']) or {'v': 1, 'machine': m['name'], 'floor': None, 'reason': '', 'since': int(now_ts),
                                                       'until': int(now_ts), 'release': {}, 'workers': []},
                              first=first, first_until=int(now_ts + FIRST_KEEP_S), home=m['name'] in homes, first_from=sender)
    return out


def step_priority(explicit, hold, cwd, terminal, env, command=(), owner=None):
    """(level, source) of the heavy step about to run: --priority, then AGENT_TASK_PRIORITY, then this worker's
    row in the hold file (by Herdr terminal or checkout path), then AGENT_TASK_LABEL's words, else normal. The first item
    is live whatever its worker says."""
    place, item = item_place(hold, cwd, command=command, who=(terminal, owner))
    if place == 0:
        return 'live', 'first item #%s' % item['pr']
    if explicit in PRIORITIES:
        return explicit, '--priority'
    if env.get('AGENT_TASK_PRIORITY') in PRIORITIES:
        return env['AGENT_TASK_PRIORITY'], 'AGENT_TASK_PRIORITY'
    for w in (hold or {}).get('workers') or ():
        if terminal and w.get('worker') and _terminal_short(w['worker']) == _terminal_short(terminal):
            return w['priority'], 'worker %s' % w['worker']
        if w.get('cwd') and cwd and (cwd == w['cwd'] or cwd.startswith(w['cwd'].rstrip('/') + '/')):
            return w['priority'], 'worker %s' % (w.get('worker') or w['cwd'])
    if env.get('AGENT_TASK_LABEL'):
        return classify_priority(env['AGENT_TASK_LABEL'])[0], 'AGENT_TASK_LABEL'
    return 'normal', 'default'


def hold_reason(hold, level, now_ts, loadavg, cores, gap=None):
    """Why a heavy step of `level` waits now, or None. No hold, a lapsed hold, a step at or above the floor, or a
    machine whose own load fell under the hold's release line all mean go."""
    if quiet_active(hold, now_ts):
        return 'machine quiet by verified sleep order'
    first = first_here(hold, now_ts, gap) if level != 'live' else None
    if first:
        return '%s heavy step held: %s' % (level, first)
    if not hold or hold.get('quiet') is not None or hold.get('until', 0) <= now_ts or hold.get('floor') not in LEVEL_ORDER:
        return None
    if LEVEL_ORDER.get(level, 1) <= LEVEL_ORDER[hold['floor']]:
        return None
    rule = hold.get('release') or {}
    if rule.get('metric') in ('load1', 'load15') and loadavg and cores:
        value = loadavg[2] if rule.get('metric') == 'load15' else loadavg[0]
        if value / cores < rule.get('per_core', 0):
            return None
    return '%s heavy step held: %s work goes first on %s (%s)' % (level, hold['floor'], hold.get('machine', 'here'),
                                                                  hold.get('reason', 'capped'))


def read_hold(path=None):
    try:
        remote_order = read_quiet((path or heavy_hold_file()).with_name('sleep-order.json'))
        if quiet_active(remote_order):
            return remote_order
        return json.loads((path or heavy_hold_file()).read_text())
    except (OSError, ValueError):
        return None


def _beacon(what, until):
    """A bin/wait_beacon.py beacon (Herdr shows the step "queued"), or None while that module is absent."""
    try:
        import wait_beacon
    except ImportError:
        return None
    return wait_beacon.Beacon(what, every=HOLD_RECHECK_S, until=until)


def held_step_file():
    return heavy_hold_file().with_name('held-step.json')


def held_here(now_ts):
    """Why a config check stands back although no first item works here, or None: a step of other work is held on this machine right
    now. 25 Dec 2026: a pull request's film waited for the load that the config check beside it made. A mark not renewed is over."""
    try:
        mark = json.loads(held_step_file().read_text())
        if not 0 <= now_ts - mark['at'] <= 3 * HOLD_RECHECK_S:
            return None
        os.kill(int(mark['pid']), 0)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return 'a step of other work waits on this machine (%s)' % (mark.get('why') or 'held')


def hold_wait(level, what, max_wait_s=HOLD_MAX_WAIT_S, recheck_s=HOLD_RECHECK_S, read=read_hold, clock=None,
              sleep=None, loadavg=os.getloadavg, cores=None, beacon=_beacon, log=None, gap=None):
    """Wait while a hold applies to a heavy step of `level`; (0, None) to go, (BUSY, reason) after max_wait_s.
    A cooperative wait at the step boundary: nothing running is signalled or stopped."""
    import time
    clock, sleep = clock or time.time, sleep or time.sleep
    cores = cores or os.cpu_count() or 1
    log = log or (lambda line: print(line, file=sys.stderr))
    start = clock()
    reason = hold_reason(read(), level, start, loadavg(), cores, gap)
    if not reason:
        return 0, None
    b = beacon(what or 'heavy step', start + max_wait_s)
    if b is not None:
        b.__enter__()
    try:
        while reason:
            if b is not None:
                b.beat(reason)
            if read is read_hold:  # the hold of this machine, never a test's own
                try:
                    _write_rows(held_step_file(), dict(pid=os.getpid(), at=clock(), why=str(reason)[:200]))
                except OSError:
                    pass  # a mark is a hint: the step waits all the same
            if clock() - start >= max_wait_s:
                return BUSY, '%s for %d min; park this task and report the hold' % (reason, max_wait_s // 60)
            log('heavy-hold: %s; re-checking in %ds' % (reason, recheck_s))
            sleep(recheck_s)
            reason = hold_reason(read(), level, clock(), loadavg(), cores, gap)
        log('heavy-release: %s step goes ahead after %ds' % (level, int(clock() - start)))
        return 0, None
    finally:
        if b is not None:
            b.__exit__(None, None, None)


def hold_pushed_path():
    return registry_path().with_name('hold-pushed.json')


@contextmanager
def start_order_guard(name, *, native_address=None):
    """The hub cannot accept a sleep order between this final check and native start."""
    path = quiet_order_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        order = read_quiet(path)
        source_order = read_quiet(heavy_hold_file().with_name('sleep-order.json'))
        latest = {}
        for record in (order, source_order):
            machine = record.get('machine')
            if machine and record.get('ordered_at', 0) >= latest.get(machine, {}).get('ordered_at', 0):
                latest[machine] = record
        for machine, record in latest.items():
            if not quiet_active(record):
                continue
            if machine == name:
                yield False
                return
            if native_address is not None:
                # A native alias may change before the registry has been synchronized.
                # During quiet, only a positively distinct endpoint can take fresh work.
                source = machine_alias(read_registry(), machine)
                if not source:
                    yield False
                    return
                # Herdr's own list names every server's id (the core id that ROUTE_PROBE reads there), so nobody asks the sleeping one.
                route = native_address.rpartition('/')[0]
                if not route and not source.get('local'):
                    continue   # a terminal of this machine
                cores = {row.get('name'): row.get('id') for row in (herdr_machines() or [] if route else [])}
                original = 'here' if source.get('local') else cores.get(source.get('herdr'))
                actual = cores.get(route) if route else 'here'
                if not original or not actual or original == actual:
                    yield False
                    return
        yield True


def receive_quiet():
    import hmac
    import herdr_update
    import decision_ledger as dl
    record = json.load(sys.stdin)
    signature = record.pop('sig', '')
    if not signature or not hmac.compare_digest(signature, dl._relay_sig(record)):
        print('quiet signature refused: verify decision_ledger.py relay-key-sync from the home machine', file=sys.stderr)
        return REFUSED
    local = machine_alias(read_registry(), 'here')
    if not local or record['machine'] != local.get('name'):
        return REFUSED
    path = heavy_hold_file().with_name('sleep-order.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    herdr_update.state_dir().mkdir(parents=True, exist_ok=True)
    lock_path = quiet_order_path()
    lock_path.parent.mkdir(parents=True,exist_ok=True)
    with open(str(lock_path)+'.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        with herdr_update.mutation_guard() as available:
            if not available:
                return BUSY
            return store_quiet_packet(path,record)


def store_quiet_packet(path,record):
    prior = read_quiet(path)
    if prior.get('ordered_at',0) > record['ordered_at']:
        return REFUSED
    _write_rows(path, record)
    print(json.dumps(dict(event_id=record['event_id'], quiet=record['quiet'])))
    return 0


def push_hold(machine, plan, run=subprocess.run, *, quiet=False):
    """Write (plan) or remove (None) the machine's hold file: locally, or over the orchestrator's existing ssh
    route. True when it landed. Only the one state file is touched. Under a probe fixture (tests) every machine is
    fake: its hold goes to hold-<name>.json beside the registry, never to this machine or over ssh."""
    fixture = bool(os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE'))
    if machine.get('local') or fixture:
        path = registry_path().with_name('hold-%s.json' % machine['name']) if fixture else heavy_hold_file()
        if quiet:
            path = path.with_name('quiet-%s.json' % machine['name'] if fixture else 'sleep-order.json')
        if plan is None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_rows(path, plan)
        return True
    if quiet:
        import decision_ledger as dl
        packet = {k: plan[k] for k in ('event_id','ordered_at','quiet','machine')}
        packet['until'] = plan.get('until')
        packet['sig'] = dl._relay_sig(packet)
        try:
            with for_his_order(math.inf):   # the order that lifts the old one always arrives
                route = ssh_argv(machine)
            out = run(route + ['python3 ~/.agents/bin/machine_allocator.py receive-quiet'],
                      input=json.dumps(packet), capture_output=True, text=True, timeout=20)
            if out.returncode:
                plan['delivery_reason'] = ('source refused the signature; verify decision_ledger.py relay-key-sync on the home machine'
                                           if 'quiet signature refused' in (out.stderr or '') else 'source transport or admission refused')
                return False
            return json.loads(out.stdout) == dict(event_id=plan['event_id'], quiet=plan['quiet'])
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return False
    target = '~/.local/state/agents/' + ('sleep-order.json' if quiet else 'heavy-hold.json')
    script = ('rm -f %s' % target if plan is None else
              # mktemp, never a fixed name: two sessions holding one box would share a temp (bin/atomic_file.py)
              'mkdir -p ~/.local/state/agents && t=$(mktemp %s.XXXXXX) && cat > "$t" && mv "$t" %s' % (target, target))
    try:
        out = run(ssh_argv(machine) + [script],
                  input='' if plan is None else json.dumps(plan), capture_output=True, text=True, timeout=20,
                  check=False)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0


def sync_holds(machines, plans, pushed, now_ts, push=push_hold):
    """Push each changed or soon-lapsing hold; returns (lines, pushed). A hold is re-pushed when its floor or
    worker list or its release line changed, when it lifts, or HOLD_REFRESH_S before it would lapse."""
    lines, pushed = [], dict(pushed)
    by_name = {m['name']: m for m in machines}
    for name, plan in plans.items():
        last = pushed.get(name)
        if plan is None and last is None:
            continue
        same = (plan and last and last.get('floor') == plan['floor'] and last.get('workers') == plan['workers']
                and last.get('release') == plan.get('release')
                and (plan['floor'] is None or last.get('until', 0) - now_ts > HOLD_REFRESH_S)
                and last.get('first') == plan.get('first') and bool(last.get('home')) == bool(plan.get('home'))
                and (not plan.get('first') or last.get('first_until', 0) - now_ts > FIRST_KEEP_S / 2))
        if same:
            continue
        if not push(by_name[name], plan):
            lines.append('heavy-hold %s: could not write the hold file (unreachable); its steps admit as before'
                         % name)
            continue
        if plan is None:
            pushed.pop(name, None)
            lines.append('heavy-release %s: under its line again; held heavy steps go ahead' % name)
        else:
            pushed[name] = {k: plan[k] for k in ('floor', 'workers', 'release', 'until', 'first', 'first_until', 'home') if k in plan}
            if plan.get('first') and (last or {}).get('first') != plan['first']:
                lines.append('first item on %s: #%s (%s); lower heavy steps wait while it uses the machine' % (
                    name, plan['first'][0]['pr'], plan['first'][0].get('why')))
            if plan['floor'] is None:
                continue
            lines.append('heavy-hold %s: %s; heavy steps below %s wait (%d held worker(s) named)' % (
                name, plan['reason'], plan['floor'],
                sum(1 for w in plan['workers'] if LEVEL_ORDER.get(w['priority'], 1) > LEVEL_ORDER[plan['floor']])))
    return lines, pushed


def offload_line(o):
    return ('offload: %s (%s) heavy stage %s -> %s: machine_allocator.py place --prefer %s --priority %s --label '
            '"%s heavy stage"%s --json, then run the stage there from the pushed branch' % (
                o['label'], o['priority'], o['from'], o['to'], o['to'], o['priority'], o['label'],
                ' --boundary %s' % o['boundary'] if o.get('boundary') else ''))


def run_hold_sync(data, loads, now_ts, dry_run=False, push=push_hold):
    """One hold-sync pass over live loads (already charged with reservations): the lines to print."""
    workers, parked = read_worker_priorities(now_ts), read_parked()
    plans, offloads = hold_plan(data['machines'], loads, workers, _held(now_ts), parked, now_ts)
    try:
        import work_queue
        first = work_queue.first_items(now_ts)
        plans = with_first(data['machines'], plans, first, now_ts, workers, parked, (list_terminals() or ()) if first else ())
    except Exception as why:  # noqa: BLE001 - an unreadable order never stops the holds by load
        print('first item not read: %s' % type(why).__name__, file=sys.stderr)
    try:
        pushed = json.loads(hold_pushed_path().read_text())
    except (OSError, ValueError):
        pushed = {}
    if dry_run:
        lines = ['heavy-hold %s (dry run): %s; below %s waits' % (n, p['reason'], p['floor'])
                 for n, p in sorted(plans.items()) if p and p['floor']]
        lines += ['first item on %s (dry run): #%s' % (n, p['first'][0]['pr']) for n, p in sorted(plans.items()) if p and p.get('first')]
    else:
        lines, pushed = sync_holds(data['machines'], plans, pushed, now_ts, push)
        lines.extend(retry_quiet_delivery(data))
        _write_rows(hold_pushed_path(), pushed)
    return lines + [offload_line(o) for o in offloads]


# ---------- live items: Simon is waiting on them now ----------
# A live item never queues behind a long step (Simon 2026-12-09: a one-line UI fix sent to a remote worker in the
# middle of a 9-minute build loop sat queued, `hc interrupt` could not break in, and it took 68 min). An agent's
# message queue is first-come first-served, so a message to a busy agent waits for its whole step: route to an agent
# that can read it now, as a priority queue serves the highest class first (Kingman: waiting grows without bound as
# a server nears full use). Agent status comes from `herdr-app ls` (idle or working); a working agent counts as
# inside a long step unless the caller marks its step interactive.

def route_live(workers, machines=(), loads=None, holder=None):
    """{to, reason, skipped}: where a live item goes. workers: [{address, machine, status: idle|working|blocked|done,
    step: long|interactive|none, holds: [...]}]. Order: the agent holding Simon's live stack (holder) when it can read
    now; then an idle agent on a machine that is not thrashing or overloaded, the orchestrator's machine first (no
    ssh hop to the stack Simon sees); else 'orchestrator': the orchestrator makes it itself."""
    by_name = {m['name']: m for m in machines}
    loads = loads or {}
    skipped, ready = {}, []
    for w in workers:
        addr = w.get('address') or '?'
        status, step = w.get('status', 'unknown'), w.get('step')
        if step == 'long' or (status == 'working' and step != 'interactive'):
            skipped[addr] = 'inside a long step: a message waits behind it'
            continue
        if status not in ('idle', 'working'):
            skipped[addr] = 'status %s' % status
            continue
        m = machine_alias({'machines': machines}, w['machine']) if w.get('machine') else None
        load = loads.get(m['name']) if m else None
        if m and quiet_active(m.get('_quiet_order')):
            skipped[addr] = 'machine quiet by verified sleep order'
            continue
        if m and load and m.get('audit'):
            why = turns_away(load) or thrash_reason(load, m) or overload_reason(m, load)
            if why:
                skipped[addr] = 'machine %s: %s' % (w.get('machine'), why)
                continue
        lead = bool(m and is_orchestrator(m, list(by_name.values())))
        ready.append((0 if addr == holder or 'walk-stack' in (w.get('holds') or []) else 1, 0 if lead else 1, addr))
    if not ready:
        return {'to': 'orchestrator', 'reason': 'no agent can read it now; make it yourself', 'skipped': skipped}
    first = min(ready)
    reason = 'holds the live stack and can read now' if first[0] == 0 else 'idle agent, nearest the live stack'
    return {'to': first[2], 'reason': reason, 'skipped': skipped}


def live_path():
    return registry_path().with_name('live.json')


def read_live():
    try:
        return json.loads(live_path().read_text())
    except (OSError, ValueError):
        return []


def live_overdue(rows, now_ts, ack_s=LIVE_ACK_S):
    """Live items sent at least ack_s ago to an agent (not the orchestrator) and still unacknowledged."""
    return [r for r in rows if not r.get('acked_at') and r.get('to') != 'orchestrator'
            and now_ts - r.get('sent_at', now_ts) >= ack_s]


def log_rows(rows):
    """Append load-balancing rows to the orchestrator log (bin/orchestrator_log.py owns the file and the metrics)."""
    try:
        import orchestrator_log
        orchestrator_log._append(rows, orchestrator_log.log_path())
    except (OSError, ImportError):
        pass


def capacity_rows(machines, loads, parked, now_iso=None):
    """One `cap` row per machine and read: free (could take one more task with the reserve slot), over (thrashing or
    overloaded), and the parked count fleet-wide. orchestrator_log.lb_metrics turns consecutive rows into
    idle-capacity minutes while work was parked and overload minutes."""
    at = now_iso or now()
    rows = []
    for m in machines:
        load = loads.get(m['name'])
        if not load or not m.get('audit'):
            continue
        rows.append({'t': 'cap', 'at': at, 'machine': m['name'],
                     'free': fill_reason(m, load, machines) is None, 'quiet': quiet_active(m.get('_quiet_order')),
                     'over': bool(thrash_reason(load, m) or overload_reason(m, load)),
                     'agents': agents_held(m, load), 'agent_cap': agent_cap(m, load), 'idle_agents': load.get('idle_workers'),
                     'mem_available_gib': load.get('measured_mem_available_gib', load.get('mem_available_gib')),
                     'parked': len([r for r in parked if r.get('machine') in (None, m['name'])]),
                     'waiting': len([r for r in parked if startable(r) and r.get('machine') in (None, m['name'])]),
                     'slow': (load.get('heavy') or {}).get('slow'), 'first': (load.get('heavy') or {}).get('first'),
                     'kept_here': (load.get('heavy') or {}).get('day'),
                     'first_wait_s': ((load.get('heavy') or {}).get('first') or [None])[0],
                     'load_per_core': load.get('load_per_core'), 'cpu_idle_percent': load.get('cpu_idle_percent'),
                     'util': load.get('pace_util'), 'zone': load.get('pace_zone'),
                     'paced': bool(load.get('pace_reason'))})
    return rows


# ---------- timing comparisons: interleave, never wait for a quiet box ----------
# Simon 2026-12-09: a 30-run old-vs-new benchmark held a merge for hours waiting for a quiet box. On shared, noisy
# machines the established method is randomized multiple interleaved trials (Abedi and Brecht, ICPE 2017,
# https://research.spec.org/icpe_proceedings/2017/proceedings/p287.pdf): both arms see the same load, so their
# paired ratio holds while absolute times drift.

def ab_plan(runs, seed=0):
    """Interleaved order for `runs` runs per arm: ABBA blocks (a linear drift cancels inside each block), with each
    block's direction shuffled by seed so a periodic load never lines up with one arm."""
    import random
    rng = random.Random(seed)
    order = []
    for _ in range((runs + 1) // 2):
        order += ['A', 'B', 'B', 'A'] if rng.random() < 0.5 else ['B', 'A', 'A', 'B']
    a = b = 0
    out = []
    for arm in order:
        if arm == 'A' and a < runs:
            a += 1
            out.append('A')
        elif arm == 'B' and b < runs:
            b += 1
            out.append('B')
    return out


def ab_verdict(a_times, b_times, tolerance=0.02):
    """Paired verdict for interleaved runs (pair i = the i-th A run with the i-th B run, adjacent in time): the
    median B/A ratio, the share of pairs where B was faster, and no_slower when the median ratio is at most
    1 + tolerance. Needs at least 5 pairs."""
    pairs = list(zip(a_times, b_times))
    if len(pairs) < 5:
        return {'pairs': len(pairs), 'no_slower': None, 'reason': 'need at least 5 interleaved pairs'}
    ratios = sorted(b / a for a, b in pairs if a > 0)
    med = statistics.median(ratios)
    faster = sum(1 for r in ratios if r < 1) / len(ratios)
    return {'pairs': len(pairs), 'median_ratio': round(med, 4), 'b_faster_share': round(faster, 2),
            'no_slower': med <= 1 + tolerance, 'tolerance': tolerance,
            'reason': 'B median %.1f%% %s A, paired' % (abs(med - 1) * 100, 'under' if med < 1 else 'over')}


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

def save_audits(data, names):
    """Put the fresh audits of these machines into the registry as it stands now, and touch nothing else in it. The caller may
    hold only some of the machines: written back whole, its list dropped both servers from the registry (26 Dec 2026)."""
    fresh = {m['name']: m for m in data['machines'] if m['name'] in names}
    kept = read_registry()
    for machine in kept['machines']:
        row = fresh.get(machine['name'])
        if row:
            for key in ('audit', 'audited_at', 'speed_override'):
                if key in row:
                    machine[key] = row[key]
    if any(m['name'] in fresh for m in kept['machines']):
        write_registry(kept)
        import orchestrator_log
        left = {m['name'] for m in read_registry()['machines']}
        orchestrator_log.signal('registry-saved', lost=len({m['name'] for m in kept['machines']} - left), kept=len(left))


def live_loads(data):
    loads, changed = {}, []
    census = worker_census(data)
    for machine in data['machines']:
        load = probe_load(machine)
        loads[machine['name']] = load
        if load is not None:
            note_workers(load, machine['name'], census)
        hw = (machine.get('audit') or {}).get('hardware')
        if load and (not hw or hw.get('cores') != load.get('cores')
                     or abs((hw.get('ram_gib') or 0) - (load.get('ram_gib') or 0)) > 1 or audit_stale(machine)):
            if audit(machine):
                changed.append(machine['name'])
    if changed:
        save_audits(data, changed)
    apply_pacing(data['machines'], loads, time.time())
    return loads, changed


def observed_task_key(row):
    import hashlib
    identity = [row.get('project_key') or row.get('cwd'), row.get('source_id') or row.get('label')]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest() if all(identity) else None


def observed_eligible(name, pending, machines, loads, ts, project, root, deadline, counted=()):
    """Check every unassigned identity with ordinary admission and batch only checkout metadata. `counted`: rows whose checkout is
    looked up in the same batch, room or not; `placed` then holds the id() of each that has one, or None when none could be read."""
    from functools import lru_cache
    import work_queue
    import worker_launch
    machine = machines[name]
    holds = _held(ts)
    provider_check = lru_cache(maxsize=None)(work_queue.provider_hold)
    candidates = []
    for row in pending:
        if row.get('discovery_hold') or row.get('constraints_pending') or row.get('machine') not in (None, name):
            # These ordinary hard holds never need provider, origin or PR-cache I/O.
            continue
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired('queue selection', 0)
        if not row.get('label'):
            raise ValueError('missing queue label')
        choice, _, _ = work_queue.select([dict(row, machine=name)], machines, loads, ts, record=False,
                                         require_headroom=True, holds=holds, provider_check=provider_check)
        if choice is not None:
            candidates.append(row)
    wanted = {id(r) for r in candidates}
    candidates += [r for r in counted if id(r) not in wanted]
    if not candidates:
        return dict(eligible=0, eligible_ids=[], eligible_here=0, **(dict(placed=set()) if counted else {}))

    def bounded(argv, **kwargs):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        kwargs['timeout'] = min(kwargs.get('timeout', remaining), remaining)
        return subprocess.run(argv, **kwargs)

    def source_root(row):
        return row.get('project_root') or row.get('cwd')

    sources = work_queue.checkout_origins((source_root(r) for r in candidates if source_root(r)), None, bounded, deadline)
    ssh_on = None
    if machine.get('local'):
        translate = lambda cwd: str(Path(cwd).expanduser())
    else:
        ssh_on, _ = worker_launch.targets(name, bounded)
        home = worker_launch.remote_home(ssh_on, bounded)
        if not home:
            raise ValueError('destination home unavailable')
        translate = lambda cwd: worker_launch.home_relative_cwd(cwd, home)
    paths = [work_queue.checkout_paths(r, machine, machines, translate) for r in candidates]
    destinations = work_queue.checkout_origins((cwd for group in paths for cwd, _ in group), ssh_on, bounded, deadline)
    keys, here = set(), set()
    missing, no_checkout, placed, unread = set(), [], set(), False
    for row, group in zip(candidates, paths):
        mine = id(row) in wanted
        expected = sources.get(source_root(row))
        if not expected:
            # A row that names no checkout can start nowhere: named, it hides no other (25 Dec 2026, one hid a whole machine).
            folder = source_root(row) and Path(source_root(row)).expanduser()
            if folder and any((p / '.git').exists() for p in (folder, *folder.parents)):
                unread = True
                if mine:
                    missing.add('source origin')
            elif mine:
                no_checkout.append(str(row.get('label'))[:80])
            continue
        if work_queue.verified_checkout(group, expected, destinations.get):
            placed.add(id(row))
            if not mine:
                continue
            key = observed_task_key(row)
            keys.add(key)
            if (project and project in (row.get('event_project'), row.get('project_key'))
                    or row.get('cwd') and Path(row['cwd']).resolve() == root):
                here.add(key)
        elif any(destinations[cwd] is None for cwd, _ in group):
            unread = True
            if mine:
                missing.add('destination origin')
    # One folder nobody could read hides no other task; with none readable the count stays unknown (26 Dec 2026).
    values = dict(eligible=len(keys) if keys or not missing else None, eligible_ids=sorted(keys), eligible_here=len(here))
    if missing:
        values['eligibility_reason'] = 'unreadable ' + ', '.join(sorted(missing))
    if no_checkout:
        values['no_checkout'] = sorted(no_checkout)
    if counted:
        values['placed'] = None if unread and not placed else placed
    return values


def observation_readings(root, publish=None):
    """Sample current machines and native queue without reservations, audits, moves or dispatch."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import work_queue
    import worker_liveness
    errors = (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError)
    data = read_registry()
    machines = {m['name']:m for m in data['machines']}
    try:
        inventory = worker_liveness.hc_json(['ls'], timeout=3).get('terminals')
        census = worker_census(data, inventory) if isinstance(inventory, list) else None
    except errors:
        census = None
    workers = census and census[0]
    readings = [dict(part='workers', result='unknown' if workers is None else 'pass', source='hc ls',
                     values=dict(active_tasks=sum(map(len, workers.values())) if workers is not None else None))]
    if machines:
        readings.append(dict(part='fleet-registry',result='pass',source='registered fleet',machines=sorted(machines)))
    try:
        rows = json.loads(parked_path().read_text())
        if not isinstance(rows,list) or not all(isinstance(r,dict) for r in rows):
            raise ValueError('invalid queue')
        # A held row is never eligible, so one with no project (its worker ended) only counts as queued; without a hold it can
        # start nowhere either, and observed_eligible names it. A row with no label says nothing at all.
        if any(r.get('state','queued') == 'queued' and not r.get('label') and not r.get('discovery_hold') for r in rows):
            raise ValueError('queued identity unavailable')
        assigned = {observed_task_key(r) for r in rows if r.get('state','queued') != 'queued' or
                    any(r.get(k) for k in ('worker','to','decision_id','launch_attempted'))}
        pending = [r for r in rows if r.get('state','queued')=='queued'
                   and (not observed_task_key(r) or observed_task_key(r) not in assigned)]
    except FileNotFoundError:
        rows, pending = [], []
    except errors:
        rows, pending = [], None
    readings.append(dict(part='queue',result='unknown' if pending is None else 'pass',source='allocator queue',
                         values=dict(queued=len(pending) if pending is not None else None)))
    if publish:
        for row in readings:
            publish(row)

    def probe(machine):
        try:
            load = probe_load(machine)
            return load if isinstance(load, dict) else None
        except errors:
            return None

    def finite(value):
        return type(value) in (int, float) and math.isfinite(value)

    required = ('cores','cpu_percent','load_per_vcpu','free_ram_gib','active_tasks','eligible')
    def reading(name, values):
        unread = values.get('admission') == 'quiet' and not any(finite(values.get(k)) for k in required[1:4])  # on his word; cores are on record
        missing = [] if unread else [k for k in required if not finite(values.get(k))]
        overloaded = finite(values['load_per_vcpu']) and values['load_per_vcpu'] > 1.5
        row = dict(part='balancer/'+name, source='native host load, hc ls, allocator queue',
                   result='fail' if overloaded else 'unknown' if missing else 'pass', values=values)
        if missing:
            row['missing_signals'] = missing
        if overloaded:
            row['reason'] = 'load exceeds 1.5 per vCPU'
        elif missing:
            row['reason'] = values.get('eligibility_reason') or 'missing ' + ', '.join(missing)
        return row

    deadline = time.monotonic() + 35  # The existing sampler process has a total 50 second wall clock.
    ts = time.time()
    loads, capacity_loads, values_by_name = {}, {}, {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        probes = {pool.submit(probe, m): name for name, m in machines.items()}
        for future in as_completed(probes):
            name = probes[future]
            machine = machines[name]
            live = future.result() or {}
            idle = live.get('cpu_idle_percent')
            active = len(workers[name]) if workers is not None else None
            if live:
                note_workers(live, name, census)
            # The sleep-order registry owner supplies the annotation; its ordinary admission
            # predicate also checks expiration. Setup is independently visible on older registries.
            quiet = bool(machine.get('_quiet_order') and state_reason(machine, dict(setup=True)))
            admission = 'quiet' if quiet else machine.get('state') or 'setup'
            values = dict(cores=live.get('cores') or ((machine.get('audit') or {}).get('hardware') or {}).get('cores'),
                          cpu_percent=100-idle if finite(idle) else None, load_per_vcpu=live.get('load_per_core'),
                          free_ram_gib=live.get('mem_available_gib'), active_tasks=active, admission=admission,
                          available=None, eligible=None)
            if admission != 'ready':
                values.update(available=False, eligible=0, eligible_here=0, eligible_ids=[])
            values_by_name[name] = values
            # The native capacity journal accepts partial host readings. Queue admission
            # requires every physical signal and the worker census for this machine.
            capacity_loads[name] = live or None
            loads[name] = live if all(finite(values[k]) for k in
                                      ('cores','cpu_percent','load_per_vcpu','free_ram_gib','active_tasks')) else None
            if publish:
                publish(reading(name, dict(values)))

    try:
        apply_reservations(data, capacity_loads, ts)
        if pending is not None and any(quiet_active(m.get('_quiet_order')) for m in machines.values()):
            log_rows(capacity_rows(list(machines.values()), capacity_loads, rows))
        work_queue.charge_queue_claims(machines, rows, loads, ts)
        capacity_known = True
    except errors:
        capacity_known = False
    # What waits for each server and what holds it, for the alarm of a calm one (scheduled_tasks.calm_alarm): counted
    # before the pause below takes rows out, or a paused queue would read as no work at all. work_queue.waits_for applies the
    # holds of the queue's own pick, and measure() looks for a checkout, room or not, so what is counted here could start there.
    # No key `waiting` means not counted, 0 none.
    held, causes = False, {}
    if pending is not None:
        fleet = list(machines.values())
        causes = {name: [] for name in machines if loads[name] and not is_orchestrator(machines[name], fleet)}
        try:
            judge = work_queue.waits_for(machines, loads, ts)
        except errors:
            judge, causes = None, {}
        for row in pending if causes else ():
            if time.monotonic() >= deadline:
                causes = {name: why for name, why in causes.items() if why}   # the rest of the queue was not judged: no zero
                break
            try:
                names, why = judge(row)
            except errors:
                continue   # a row that cannot be judged hides itself alone
            for name in names & set(causes):
                causes[name].append((row, why))
        for name, rows_there in causes.items():
            values_by_name[name]['waiting'] = len(rows_there)
    try:
        # A pause stops automatic starts only: what an agent asked for by name, and what the pause excepts, stay eligible.
        held = bool(pending) and bool(work_queue.paused())
        if held:
            pending = [r for r in pending if work_queue.passes_pause(r)]
        quota = work_queue.quota_hold(held) if pending else False
    except errors:
        quota = None
    root = Path(root).resolve()
    try:
        project = work_queue.project_key(root)
    except errors:
        project = None

    def measure(name):
        values = values_by_name[name]
        stage = 'queue assignment'
        try:
            if pending is not None:
                values['assigned_tasks'] = sum(
                    r.get('state') in ('running', 'paused') and
                    (r.get('to') or r.get('machine') or (work_queue.machine_of(r['worker'], machines)
                     if r.get('worker') else None)) == name for r in rows)
            if values['admission'] != 'ready':
                return reading(name, values)
            audit = machines[name].get('audit') or {}
            if not loads[name]:
                values['eligibility_reason'] = 'native host or worker signals unavailable'
            elif not capacity_known or not (audit.get('hardware') or {}).get('cores') or not audit.get('os'):
                values['eligibility_reason'] = 'hardware audit or reservation inventory unavailable'
            else:
                stage = 'capacity'
                full = fill_reason(machines[name], loads[name], list(machines.values()))
                values['available'] = full is None
                counted = causes.get(name) or []
                open_here = bool(pending) and values['available'] and quota is False and isinstance(audit.get('capabilities'), dict)
                if pending is None:
                    values['eligibility_reason'] = 'queue inventory unavailable'
                elif not pending or values['available'] is False or quota is True:
                    values.update(eligible=0, eligible_here=0, eligible_ids=[])
                elif quota is None:
                    values['eligibility_reason'] = 'quota inventory unavailable'
                elif not isinstance(audit.get('capabilities'), dict):
                    values['eligibility_reason'] = 'capability inventory unavailable'
                if open_here or counted:
                    stage = 'queue selection or source/destination verification'
                    waiting = values.pop('waiting', None)   # back once the checkouts were read: an unread one is no count
                    look = lambda queue: observed_eligible(name, queue, machines, loads, ts, project, root, deadline, [r for r, _ in counted])  # noqa: E731
                    try:
                        got = look(pending if open_here else ())
                    except errors as exc:
                        if not open_here:
                            return reading(name, values)
                        values['eligibility_reason'] = stage + ' unavailable (' + type(exc).__name__ + ')'
                        got, open_here = look(()), False   # what waits is still counted: one row the pick cannot read hides no other
                    placed = got.pop('placed', None)
                    if open_here:
                        values.update(got)
                    if waiting is not None and (placed is not None or not counted):
                        why = {}
                        for r, cause in counted:
                            if id(r) in placed:
                                why[cause] = why.get(cause, 0) + 1
                        values['waiting'] = sum(why.values())
                        room = full or ('quota or a restart of all sessions' if quota else 'nothing: it has room and the queue has not started them')
                        if len(why) == 1:
                            values['held_by'] = next(iter(why)) or room
                        elif why:
                            values['held_by'] = '; '.join('%d by %s' % (n, w or room) for w, n in sorted(why.items(), key=lambda c: -c[1]))
        except errors as exc:
            values['eligibility_reason'] = stage + ' unavailable (' + type(exc).__name__ + ')'
        return reading(name, values)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for future in as_completed([pool.submit(measure, name) for name in machines]):
            row = future.result()
            readings.append(row)
            if publish:
                publish(row)
    gaps = {r['part'].split('/',1)[1]:r['missing_signals'] for r in readings
            if r['part'].startswith('balancer/') and r.get('missing_signals')}
    measured = len(machines) - len(gaps)
    all_signals = measured == len(machines) if machines else None
    fleet = dict(part='fleet',source='registered machines and current native samples',
                 result='pass' if all_signals else 'unknown',values=dict(all_machine_signals=all_signals,
                             measured_machines=measured,required_machines=len(machines),
                             queue_eligibility_complete=bool(machines) and pending is not None and
                             all(finite(v.get('eligible')) for v in values_by_name.values())))
    if gaps or not machines:
        fleet.update(reason='missing registered host signals' if gaps else 'no registered machines',
                     missing_signals=gaps, eligibility_reasons={name:v['eligibility_reason']
                     for name, v in values_by_name.items() if v.get('eligibility_reason')})
    readings.append(fleet)
    if publish:
        publish(fleet)
    return readings


def cmd_register(args):
    data = read_registry()
    prior = find(data, args.name) or {}
    data['machines'] = [m for m in data['machines'] if m['name'] != args.name]
    subs = []
    for item in args.sub or []:
        agent, _, boundary = item.partition(':')
        if boundary not in ('work', 'personal'):
            raise SystemExit('--sub takes agent:work or agent:personal')
        subs.append({'agent': agent, 'boundary': boundary})
    machine = {'name': args.name, 'local': args.local, 'ssh': args.ssh, 'herdr': args.herdr,
               'boundary': args.boundary, 'subscriptions': subs,
               'runs': args.runs.split(',') if args.runs else None, 'role': args.role,
               'state': 'setup', 'setup_reason': 'new machine', 'setup_since': time.time()}
    # Re-registering refreshes metadata; it never silently drops a verified machine back into setup.
    for key in ('state', 'ready_evidence', 'setup_reason', 'setup_since'):
        if key in prior:
            machine[key] = prior[key]
    if machine['state'] == 'ready':
        machine.pop('setup_reason', None)
        machine.pop('setup_since', None)
    if args.cpu_budget:
        machine['cpu_budget'] = args.cpu_budget
    if args.dedicated:
        machine['dedicated'] = True
    name, problem = herdr_name(machine, herdr_machines())
    if problem and name is None:
        raise SystemExit('register: ' + problem)
    if problem:
        print('register: %s; using %s' % (problem, name))
        machine['herdr'] = name
    audit(machine)
    data['machines'].append(machine)
    write_registry(data)
    print('registered %s (%s)%s' % (args.name, args.boundary, '' if machine.get('audit') else '; audit failed'))
    return 0


def cmd_profile(args):
    data = read_registry()
    machine = find(data, args.name)
    if args.dedicated is None and args.cpu_budget is None and args.provider is None:
        raise SystemExit('profile needs --dedicated, --cpu-budget or --provider')
    if args.dedicated == 'on':
        machine['dedicated'] = True
    elif args.dedicated == 'off':
        machine.pop('dedicated', None)
    if args.cpu_budget is not None:
        if not 0 < args.cpu_budget <= 1:
            raise SystemExit('--cpu-budget must be greater than 0 and at most 1')
        machine['cpu_budget'] = args.cpu_budget
    if args.provider is not None:
        if args.provider != 'none' and not host_platform.provider_file(args.provider):
            raise SystemExit('--provider names a module bin/provider_<name>.py, or none')
        machine.pop('provider', None)
        if args.provider != 'none':
            machine['provider'] = args.provider
    write_registry(data)
    if args.cpu_budget is not None:
        print('%s: cpu_budget %.2f; CPUQuota %s; %s' % (args.name, machine['cpu_budget'],
              cpu_slice_quota(machine), 'measured steal >10% or memory/swap backoff'
              if full_cpu_budget(machine) else 'existing load and health limits'))
    if args.dedicated is None:
        return 0
    print('%s: %s' % (args.name, 'dedicated (heavy slots by cores and RAM, no CPU-idle gate)' if args.dedicated == 'on'
                      else 'conservative (CPU idle and load lines)'))
    if args.dedicated == 'on' and (machine.get('audit') or {}).get('hardware'):
        hw = machine['audit']['hardware']
        print('heavy slots: %d = min(%d cores, (%.1f GiB - %.1f reserve) / %.1f GiB per heavy job)' % (
            slots(hw, machine), hw['cores'], hw.get('ram_gib') or 0, dedicated_reserve_gib(hw.get('ram_gib')),
            DEDICATED_HEAVY_JOB_GIB))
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


def cmd_cpu_score(args):
    row=dict(suite='geekbench6',single_core_score=args.single_core_score,source_url=args.source_url,
             max_mhz=args.max_mhz,looked_up_at=now())
    if not valid_cpu_score(row):
        raise SystemExit('score needs positive Geekbench 6 single-core score and a Geekbench 6 source URL')
    data=read_registry()
    data.setdefault('cpu_models',{})[cpu_model_key(args.model)]=row
    write_registry(data)
    print('cached GB6 score for '+cpu_model_key(args.model))
    return 0


def cmd_audit(args):
    data=read_registry()
    targets=[find(data,args.name)] if args.name else data['machines']
    suspect=getattr(args,'suspect_speed',None)
    if suspect and (not args.name or targets[0].get('local')):
        raise SystemExit('--suspect-speed needs one remote --name and an observed slowdown/steal reason')
    rc=0
    for machine in targets:
        ok=audit(machine,suspect=suspect) if suspect else audit(machine)
        speed=cpu_speed(machine)
        error=(machine.get('audit') or {}).get('speed_audit_error')
        rc |= 0 if ok and not error else 1
        print('%s: %s; speed=%s' % (machine['name'],'audited' if ok else 'audit unavailable',error or speed or 'unknown CPU model/clock; add a published GB6 score'))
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


def cmd_set_state(args):
    """Mark a machine setup or ready. ready needs the verify pass table (references/remote-machine-setup.md § Verify)
    with at least one row and none failing, so a box half set up never takes regular work."""
    data = read_registry()
    machine = find(data, args.name)
    if not machine:
        raise SystemExit('no machine named %s; register it first' % args.name)
    if args.state == 'ready':
        if not args.pass_table:
            raise SystemExit('set-state ready needs --pass-table FILE: the verify pass table with every row PASS')
        text = Path(args.pass_table).read_text()
        rows = [l for l in text.splitlines() if l.strip().startswith('|')]
        bad = failing_rows(text)
        if len(rows) < 3 or bad:
            raise SystemExit('%s stays in setup; %s' % (args.name, ('failing rows:\n  ' + '\n  '.join(bad)) if bad
                                                         else 'no pass table rows in %s' % args.pass_table))
        if not machine.get('audit'):
            raise SystemExit('%s stays in setup: no capability audit; run machine_allocator.py audit --name %s'
                             % (args.name, args.name))
    was_ready = machine.get('state') == 'ready'
    if args.state == 'ready':
        # The saved table lets the fleet reconciler (machine_health.admission_findings) prove a later hold is stale.
        machine['ready_evidence'] = {'pass_table': str(Path(args.pass_table).resolve()), 'at': now(),
                                     'sha256': hashlib.sha256(text.encode()).hexdigest()}
        machine.pop('setup_reason', None)
        machine.pop('setup_since', None)
    else:
        reason = (getattr(args, 'reason', None) or '').strip()
        if was_ready and not reason:
            raise SystemExit('set-state setup on a ready machine needs --reason "<the setup change>"; a pause '
                             '(Simon asleep, a quiet hold) is machine_allocator.py sleep-order, never setup')
        machine['setup_reason'] = reason or 'new machine'
        machine['setup_since'] = machine.get('setup_since') or time.time()
        # A real setup change invalidates the last pass table: the reconciler must resume setup, not restore it.
        machine.pop('ready_evidence', None)
    machine['state'] = args.state
    write_registry(data)
    print('%s is now %s' % (args.name, args.state))
    if args.state == 'ready' and not was_ready:
        import work_queue
        print(work_queue.ready_machine(args.name))
    return 0


def capacity_line(machines, loads):
    parts = []
    for machine in machines:
        load = loads.get(machine['name'])
        hw = (machine.get('audit') or {}).get('hardware') or {}
        if not load or not hw:
            parts.append(machine['name'] + ': unavailable')
            continue
        metrics = expected_throughput(machine, load)
        workers = load.get('active_workers')
        parts.append('%s: agents %s of %d, %s vCPU, heavy slots %s, free CPU %.1f, effective capacity %.0f' % (
            machine['name'], agents_held(machine, load) if workers is not None else '?', agent_cap(machine, load), hw['cores'],
            slots(hw, machine),
            metrics['free_cores'], metrics['effective_capacity'] * CPU_SPEED_UNIT))
    return 'Tasks / capacity: ' + '; '.join(parts)


def old_rules(data, loads):
    """{machine: who still holds an older config}: live agents whose loaded CLAUDE.md, rules or role page differ from
    that machine's files (bin/rules_reread.py), or all of them when the machine's checkout differs from this one. An
    idle agent is counted apart: it reads the change at its next prompt. None when the machine could not say."""
    import time
    import rules_reread
    found = {}
    for machine in data['machines']:
        reading = loads.get(machine['name']) or {}
        found[machine['name']] = reading.get('rules') or (rules_reread.behind() if machine.get('local') else None)
    try:
        mine = rules_reread.version()
    except (OSError, ValueError, KeyError):
        mine = None
    census, seen_census = {}, False
    result = {}
    for machine in data['machines']:
        state = found[machine['name']]
        if not state:
            result[machine['name']] = None
            continue
        lagging = bool(mine) and state['version'] != mine
        stale = [agent for agent in state['agents'] if agent['behind'] or lagging]
        due = [agent for agent in state['agents'] if agent.get('needs')]
        if (stale or due) and not seen_census:
            seen_census = True
            local = next((m['name'] for m in data['machines'] if m.get('local')), None)
            for terminal in list_terminals() or []:
                address = terminal.get('address') or ''
                owner = machine_alias(data, address.split('/')[0]) if '/' in address else None
                census[(owner['name'] if owner else local, address.split('/')[-1])] = terminal
        running, idle = [], 0
        for agent in stale:
            terminal = census.get((machine['name'], agent['terminal'])) or {}
            status = terminal.get('status')
            status = status.get('state') if isinstance(status, dict) else status
            if terminal and terminal.get('state') != 'live':
                continue
            if status in ('working', 'blocked') or (not status and time.time() - agent['seen'] < rules_reread.QUIET_S):
                name = terminal.get('name') or agent['terminal'] or 'no terminal'
                running.append((agent['since'], '%s (%s)' % (name, agent['role']) if agent['role'] else name))
            else:
                idle += 1
        result[machine['name']] = {'running': len(running), 'idle': idle, 'oldest': min(running)[1] if running else '',
                                   'checkout_differs': lagging, 'restart': needs_restart(machine, due, census)}
    return result


def needs_restart(machine, due, census):
    """The live agents that only a restart brings up to date, each with why it still waits (session_rotate.py)."""
    if not due:
        return []
    import session_rotate
    waits, named = session_rotate.waiting(), []
    for agent in due:
        terminal = census.get((machine['name'], agent['terminal'])) or {}
        if terminal and terminal.get('state') != 'live':
            continue
        name = terminal.get('name') or agent['terminal'] or 'no terminal'
        named.append('%s: %s' % (name, waits.get(terminal.get('address')) or ', '.join(agent['needs'])))
    return named


def old_rules_text(row):
    if row is None:
        return 'old-rules=unknown needs-restart=unknown'
    text = 'old-rules=%d' % row['running']
    if row['oldest']:
        text += ' (oldest %s)' % row['oldest']
    if row['idle']:
        text += ' +%d idle' % row['idle']
    if row['checkout_differs']:
        text += ' [its config checkout differs]'
    return text + ' needs-restart=%d' % len(row['restart']) + (' (%s)' % '; '.join(row['restart'][:3]) if row['restart'] else '')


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
                     'slots': slots(hw, machine) if hw else None, 'cpu_speed': cpu_speed(machine),
                     'speed_audit_error': (machine.get('audit') or {}).get('speed_audit_error'),
                     'busy': (busy_reason(machine, load) if load and machine.get('audit') else 'unreachable'),
                     'reaudited': machine['name'] in changed})
    log_rows(capacity_rows(data['machines'], loads, read_parked()))
    stale = old_rules(data, loads)
    for row in rows:
        row['old_rules'] = stale.get(row['name'])
        if row['load']:
            row['load'] = {key: value for key, value in row['load'].items() if key != 'rules'}
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print(capacity_line(data['machines'], loads))
        for row in rows:
            load = row['load'] or {}
            print('%-16s %-8s slots=%s speed=%s idle=%s%% available-RAM=%sGiB swap-io=%sMiB/s load/core=%s steal=%s agents=%s %s %s' % (
                row['name'], row['boundary'], row['slots'],
                ('%.2fx single / %.2f capacity (%s)' % (row['cpu_speed']['single'], row['cpu_speed']['capacity'], row['cpu_speed']['method'])
                 if row['cpu_speed'] else 'unknown (audit or cpu-score)'), load.get('cpu_idle_percent'), load.get('mem_available_gib'), load.get('swap_io_mib_s'),
                load.get('load_per_core'), load.get('steal_percent'), load.get('agents'),
                old_rules_text(row['old_rules']), row['busy'] or 'free'))
            if room(load):
                print('  %s: %s' % (row['name'], room(load).get('text')))
    return 0


PLACE_RETRY_S = float(os.environ.get('AGENT_ALLOCATOR_PLACE_RETRY_S', 30))  # a waiting placement re-reads every machine's live load this often


def cmd_place(args):
    """Place now; with --wait-min, a busy answer (every eligible machine busy) re-reads live load every
    PLACE_RETRY_S until a machine has headroom or the wait ends: queued work starts the moment headroom returns,
    held by the waiting caller (a session-bound wait), never a daemon. A refusal never waits."""
    import fcntl
    import time
    started = time.monotonic()
    deadline = started + 60 * (getattr(args, 'wait_min', 0) or 0)
    priority, priority_why = getattr(args, 'priority', None), 'given'
    if not priority:
        priority, priority_why = classify_priority(getattr(args, 'label', None), merge_order_prs(os.getcwd()))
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
                    'measure': getattr(args, 'measure', False), 'quiet': getattr(args, 'quiet', False),
                    'setup': getattr(args, 'setup', False), 'mac_waits': mac_waits(read_parked())}
            held = _held(now_ts)
            result = place(data['machines'], loads, task, args.count, held)
            result['priority'], result['priority_reason'] = priority, priority_why
            result['moves'] = priority_moves(data['machines'], loads, held)
            if not args.dry_run:
                reserve(result['placements'], now_ts, task, getattr(args, 'label', None))
                log_rows(capacity_rows(data['machines'], loads, read_parked()))
        if task['measure'] and not task['quiet'] and result['placements']:
            result['interleave'] = ('run both arms on %s in the order `machine_allocator.py ab-plan --runs N` prints, '
                                    'then `ab-verdict`; never wait for a quiet box' % result['placements'][0]['name'])
        remaining = deadline - time.monotonic()
        if result['placements'] or not result['busy'] or remaining <= 0:
            break
        print(placement_wait(result, time.monotonic() - started), file=sys.stderr)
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
        if result.get('interleave'):
            print('interleave: ' + result['interleave'])
        if result['priority'] == 'live':
            print('live: send it with `machine_allocator.py route --label <label>` (never to an agent inside a long '
                  'step); ack within %d s or it re-routes to you' % LIVE_ACK_S)
        for y in result.get('yield', []):
            print('yield: low work %s on %s pauses its heavy steps or moves (should-move --priority low)' % (
                y['label'] or '(unlabelled)', y['from']))
        for mv in result.get('moves', []):
            print('move: %s work %s from %s to %s (should-move --priority %s, before any running handoff)' % (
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
    worker with room would finish it no later (misplaced), and each queued reservation on the orchestrator such a worker
    could take now."""
    rows, flags = [], []
    finish = finish_times([(m, loads[m['name']]) for m in machines if m.get('audit') and loads.get(m['name'])], {})
    lead_finish = min((finish[m['name']]['finish_s'] for m in machines if m['name'] in finish and is_orchestrator(m, machines)),
                      default=float('inf'))
    worker_room = [m['name'] for m in machines if m['name'] in finish and not is_orchestrator(m, machines)
                   and not worker_full_reason(m, loads[m['name']]) and finish[m['name']]['finish_s'] <= finish_time.NEAR * lead_finish]
    for m in machines:
        a, load = m.get('audit') or {}, loads.get(m['name'])
        lead = is_orchestrator(m, machines)
        if not load or not a:
            state = 'unreachable'
        elif thrash_reason(load, m):
            state = 'thrashing: ' + thrash_reason(load, m)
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
                moved = place([x for x in machines if x['name'] in worker_room],
                              {name: loads[name] for name in worker_room}, task)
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


def cmd_priority_job(args):
    """Write down, or with --clear take back, a priority job of the Orchestrator on one machine. It is a priority hold in
    reservations.json that ends by itself; while it is on, queued_placement sends no other queue row there."""
    machine = machine_alias(read_registry(), args.machine)
    if not machine:
        raise SystemExit('no registered machine %s' % args.machine)
    if not 0 < args.hours <= PRIORITY_JOB_MAX_HOURS:
        raise SystemExit('--hours takes more than 0 and at most %d; write it down again if it runs longer' % PRIORITY_JOB_MAX_HOURS)
    now_ts = time.time()
    path = reservations_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = _rows(now_ts)
        kept = [r for r in rows if not (r.get('full') and r['name'] == machine['name'] and r.get('label') == args.label)]
        until = now_ts + args.hours * 3600
        said = time.strftime('%d %b %H:%M UTC', time.gmtime(until))
        _write_rows(path, kept if args.clear else kept + [
            {'name': machine['name'], 'label': args.label, 'hold': until,
             'full': 'full: priority job "%s" of the Orchestrator until %s' % (args.label, said)}])
    if args.clear:
        print('priority job %s on %s: %s' % (args.label, machine['name'], 'taken back' if len(kept) != len(rows) else 'none on record'))
        return 0 if len(kept) != len(rows) else 1
    print('priority job %s on %s until %s: the queue starts nothing else there' % (args.label, machine['name'], said))
    return 0


def park_origin(folder, machine=None):
    """The git origin of a parked folder that is not on this machine, read where it is: '' when this machine has it (the sync reads it
    here) or nothing can say. Asked on the named machine, else on every machine whose home holds it: all must give one answer, as a
    wrong origin would put the row in another profile's database."""
    import worker_launch
    path = Path(re.sub(r'^/System/Volumes/Data(?=/home/)', '', folder))  # the server has no such name
    if not path.is_absolute() or path.is_dir():
        return ''
    data = read_registry()
    hosts = [machine_alias(data, machine)] if machine else [
        m for m in data.get('machines', []) if (home := (m.get('audit') or {}).get('home')) and Path(home) in path.parents]
    def soon(command, **kw):  # a machine that is away or slow must not hold up the parking
        return subprocess.run(command, **{**kw, 'timeout': 5})
    found = {worker_launch.checkout_origin(str(path), m.get('ssh') or m['name'], soon)
             for m in hosts if m and not m.get('local')}
    origin = found.pop() if len(found) == 1 else ''
    return re.sub(r'(?<=://)[^/]*@', '', origin)  # a token in the address stays out of the file


def cmd_park(args):
    """Record a paused or queued heavy task so `fill` resumes it when capacity frees, never prose memory."""
    import agent_setup
    import worker_launch
    import work_queue
    if args.state == 'paused' and not args.machine:
        raise SystemExit('park --state paused needs --machine: the machine the paused worker runs on')
    given = str(Path(args.cwd or os.getcwd()).expanduser())
    cwd = str(Path(given).resolve())
    try:
        far = park_origin(given, args.machine)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SystemExit):  # a broken list of machines costs the origin, never the row
        far = ''
    if not far and not Path(cwd).is_dir():
        print('park: no git origin read for %s; the row stays in this machine\'s file' % given, file=sys.stderr)
    boundary = args.boundary
    if not boundary:
        try:
            boundary = worker_launch.repo_boundary(cwd, None, worker_launch.identity(), subprocess.run, strict=True)
        except ValueError:
            pass  # Retain the job; queue dispatch holds it until its project boundary is known.
    pin = {}
    if args.state == 'paused' or args.worker:   # it continues a session: that session's provider, never the parking lead's
        agent = args.agent or (args.worker and work_queue.session_agent(args.worker))
        if agent:
            pin = {'agent': agent, 'agent_why': worker_launch.CONTINUES}
        elif args.state == 'paused':   # no start picks a provider for it, so it would wait for nothing
            raise SystemExit('park --state paused: give --agent, no record here says what this session runs on')
    else:   # a new start gets its provider when it starts, unless his words or its role name one now
        asked = next((p for p, kind in worker_launch.AGENT_KIND.items() if kind == args.agent), None)
        role = agent_setup.named_role(args.label, args.brief or '', agent_setup.model_policy())
        providers, why, unused = worker_launch.choose(args.brief, role=role, provider=asked, his_words=args.his_words)
        if why in (worker_launch.HIS_WORDS, worker_launch.ROLE_NEEDS):
            pin = {'agent': worker_launch.AGENT_KIND[providers[0]], 'agent_why': why}
        if unused:
            print('park: %s; the balance decides when it starts' % unused, file=sys.stderr)
    with work_queue.queue_lock():
        rows = [r for r in read_parked() if r.get('label') != args.label]
        rows.append({'label': args.label, 'state': args.state, 'priority': args.priority, 'machine': args.machine,
                     'worker': args.worker, 'boundary': boundary, 'kind': args.kind, 'at': time.time(),
                     **pin, 'cwd': cwd, 'brief': args.brief, 'owner': args.owner, 'where': args.where,
                     **({'size': args.job} if getattr(args, 'job', None) else {}), **({'project_origin': far} if far else {})})
        _write_rows(parked_path(), rows)
    print('parked %s (%s, %s) on %s' % (args.label, args.state, args.priority, args.machine or 'any machine'))
    return 0


def cmd_unpark(args):
    import work_queue
    with work_queue.queue_lock():
        rows = read_parked()
        kept = [r for r in rows if r.get('label') != args.label]
        _write_rows(parked_path(), kept)
    print('unparked %d row(s) labelled %s' % (len(rows) - len(kept), args.label))
    return 0 if len(kept) != len(rows) else 1


def cmd_fill(args):
    """Which parked task to resume or place now. Run at every orchestrator turn boundary and status check; it
    reads live load once and decides, it never waits or polls (no daemon)."""
    import work_queue
    data = read_registry()
    path = reservations_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with work_queue.queue_lock(), open(str(path) + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        loads, _ = live_loads(data)
        now_ts = time.time()
        apply_reservations(data, loads, now_ts)
        try:
            window = json.loads(fill_window_path().read_text())
        except (OSError, ValueError):
            window = {}
        parked = read_parked()
        paused = [r for r in parked if r.get('state') == 'paused']
        picks, notes, window = fill_decision(data['machines'], loads, paused, _held(now_ts), window, now_ts)
        queue_command = None
        if data['machines'] and any(r.get('state', 'queued') == 'queued' for r in parked):
            import shlex
            local = next((m for m in data['machines'] if m.get('local')), data['machines'][0])
            queue_command = 'python3 ~/.agents/bin/work_queue.py next --machine ' + shlex.quote(local['name'])
        reroutes = [] if args.dry_run else live_reroute(now_ts)
        hold_lines = run_hold_sync(data, loads, now_ts, dry_run=args.dry_run)
        if not args.dry_run:
            log_rows(capacity_rows(data['machines'], loads, parked))
            _write_rows(fill_window_path(), window)
            done = {p['label'] for p in picks}
            _write_rows(parked_path(), [r for r in parked if r.get('state') != 'paused' or r.get('label') not in done])
            for p in picks:
                if p['state'] == 'paused':  # a queued pick is charged by its own `place`
                    known = next((r.get('worker') for r in paused if r.get('label') == p['label']), None)
                    reserve([{'name': p['to']}], now_ts, {'priority': p['priority'], 'worker_name': listed_as(known)}, p['label'])
    rebalance = None
    import subscription_switch
    if (not args.dry_run and not os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE')
            and not os.environ.get('AGENT_HOST_LOAD_FIXTURE')
            and (subscription_switch.pending_rebalance() or subscription_switch.pending_sleep_handover())):
        rebalance = subscription_switch.start_rebalance()
    elif any(m.get('local') and (m.get('audit') or {}).get('os') == 'macos'
             and thrash_reason(loads.get(m['name']) or {}, m) for m in data['machines']):
        hold_lines.append('rebalance: local memory pressure; check running work with should-move at a clean checkpoint')
    rotation = None
    if not args.dry_run and not rebalance:
        import session_rotate  # a long-lived agent restarts in place, same conversation (references/agent-hosts.md)
        rotation = session_rotate.start_due()
    if args.json:
        print(json.dumps({'picks': picks, 'notes': notes, 'reroutes': reroutes, 'holds': hold_lines,
                          'rebalance_pid': rebalance, 'rotation': rotation,
                          'queue_command': queue_command}, indent=2))
    else:
        if queue_command:
            print('queue: ' + queue_command)
        if rebalance:
            print('rebalance: checkpoint/relaunch event pid %s; state/quota/migrations.jsonl owns its outcome' % rebalance)
        if rotation:
            print('rotation: due-agent discovery pid %s; state/quota/rotations.jsonl owns its outcome' % rotation)
        for line in hold_lines:
            print(line)
        for r in reroutes:
            print(reroute_line(r))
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
            if why == 'free, nothing parked for it' and not queue_command:
                print('pull %s: idle capacity; park the next queued item of the plan, a teammate queue or the '
                      'backlog (park --state queued) so the next fill places it' % name)
    return 0 if picks or reroutes or rebalance else 1


def reroute_line(r):
    return ('reroute: live item %s sent to %s %d s ago with no ack: make it yourself now, then hand the commit to '
            'that agent' % (r['label'], r['to'], r['queued_s']))


def live_reroute(now_ts):
    """Close every overdue live item as re-routed to the orchestrator; log each; return them."""
    rows = read_live()
    overdue = live_overdue(rows, now_ts)
    if not overdue:
        return []
    out = [{'label': r['label'], 'to': r['to'], 'queued_s': round(now_ts - r['sent_at'])} for r in overdue]
    done = {r['label'] for r in overdue}
    _write_rows(live_path(), [r for r in rows if r.get('label') not in done])
    log_rows([{'t': 'live', 'at': now(), 'label': o['label'], 'to': o['to'], 'queued_s': o['queued_s'],
               'outcome': 'rerouted'} for o in out])
    return out


def cmd_route(args):
    """Pick where a live item goes and record the send; the ack clock (LIVE_ACK_S) starts now."""
    import time
    data = read_registry()
    if args.workers:
        workers = json.loads(Path(args.workers).read_text())
    else:
        import orchestrator_log
        local = next((m['name'] for m in data['machines'] if m.get('local')), 'local')
        try:
            terms = orchestrator_log.terminals(json.loads(subprocess.run(
                ['herdr-app', 'ls'], capture_output=True, text=True, timeout=20).stdout or '{}'))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            terms = []
        workers = [{'address': '%s/%s' % (m, sp), 'machine': local if m == 'local' else m, 'status': st}
                   for m, sp, st in terms]
    loads, _ = live_loads(data) if data['machines'] else ({}, [])
    result = route_live(workers, data['machines'], loads, args.holder)
    if result['to'] == 'orchestrator':
        log_rows([{'t': 'live', 'at': now(), 'label': args.label, 'to': 'orchestrator', 'queued_s': 0,
                   'outcome': 'self'}])
    else:
        rows = [r for r in read_live() if r.get('label') != args.label]
        rows.append({'label': args.label, 'to': result['to'], 'sent_at': time.time()})
        path = live_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_rows(path, rows)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print('route: %s -> %s (%s)' % (args.label, result['to'], result['reason']))
        for addr, why in sorted(result['skipped'].items()):
            print('skip %s: %s' % (addr, why))
        if result['to'] != 'orchestrator':
            print('ack: run `machine_allocator.py ack --label "%s"` when it answers; no ack in %d s: '
                  '`live-check` (or the next `fill`) re-routes it to you' % (args.label, LIVE_ACK_S))
    return 0


def cmd_ack(args):
    import time
    rows = read_live()
    hit = [r for r in rows if r.get('label') == args.label]
    if not hit:
        print('no open live item labelled %s' % args.label)
        return 1
    queued = round(time.time() - hit[0]['sent_at'])
    _write_rows(live_path(), [r for r in rows if r.get('label') != args.label])
    log_rows([{'t': 'live', 'at': now(), 'label': args.label, 'to': hit[0]['to'], 'queued_s': queued,
               'outcome': 'acked'}])
    print('acked %s after %d s' % (args.label, queued))
    return 0


def cmd_live_check(args):
    import time
    out = live_reroute(time.time())
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        for r in out:
            print(reroute_line(r))
        for r in read_live():
            print('waiting: live item %s at %s for %d s' % (r['label'], r['to'], time.time() - r['sent_at']))
    return 1 if out else 0


def cmd_set_priority(args):
    """Give a running worker a priority (Simon's stated priority, a merge order, the dispatch class) so a capped
    machine's hold lets its heavy steps go first; --clear drops it. Expires after --hours."""
    import time
    now_ts = time.time()
    level = None if args.clear else (args.priority or classify_priority(args.label, merge_order_prs(os.getcwd()))[0])
    rows = set_worker_priority(read_worker_priorities(now_ts), args.worker, args.machine, level, now_ts,
                               cwd=args.cwd, label=args.label, hours=args.hours)
    path = worker_priorities_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_rows(path, rows)
    print('worker %s: %s' % (args.worker, 'priority cleared' if level is None else 'priority %s on %s' % (
        level, args.machine)))
    print('run machine_allocator.py hold-sync (or fill) to push it to the machine\'s hold')
    return 0


def cmd_hold_sync(args):
    """Write or lift each machine's heavy-step hold from live load and the priorities in flight; print offload lines
    for top-priority workers on a capped machine. fill runs it at every turn boundary; no daemon."""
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
        lines = run_hold_sync(data, loads, now_ts, dry_run=args.dry_run)
    for line in lines or ['heavy-hold: no machine capped, or nothing with a priority in flight; no holds']:
        print(line)
    return 0


def cmd_hold_wait(args):
    """Run by local-capacity.py before each heavy step: wait while this machine's hold applies to the step's
    priority, with a wait beacon; exit 0 to go, 75 after --max-min."""
    hold = read_hold()
    level, source = step_priority(args.priority, hold, args.cwd or os.getcwd(), os.environ.get('HC_TERMINAL_ID'),
                                  os.environ)
    code, reason = hold_wait(level, args.what, max_wait_s=int(args.max_min * 60))
    if code:
        print('heavy-hold: %s (priority %s from %s)' % (reason, level, source), file=sys.stderr)
    return code


def cmd_ab_plan(args):
    print(' '.join(ab_plan(args.runs, args.seed)))
    return 0


def cmd_ab_verdict(args):
    read = lambda f: [float(x) for x in Path(f).read_text().split()]  # noqa: E731
    result = ab_verdict(read(args.a), read(args.b), args.tolerance)
    print(json.dumps(result, indent=2))
    return 0 if result.get('no_slower') else 1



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


def duration(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError('seconds must be finite and nonnegative')
    return seconds


GATE_KINDS = ('rebalance-accept', 'rebalance-finish')  # all migration_gate reads


def migration_gate(rows):
    """One accepted move at a time. Compare summed elapsed vs stay over the last five joined completions."""
    accepted = {}
    completed = []
    for row in rows:
        key = row.get('decision_id')
        if row.get('t') == 'rebalance-accept':
            accepted[key] = row
        elif row.get('t') == 'rebalance-finish' and key in accepted:
            completed.append((accepted.pop(key)['stay_s'], row['actual_s']))
    if accepted:
        return 'waiting for completion observation of ' + next(iter(accepted))
    recent = completed[-5:]
    if recent and sum(actual for _, actual in recent) > sum(stay for stay, _ in recent):
        return 'running migrations disabled: recent observed total exceeds estimated stay time'
    return None


@contextmanager
def migration_log(history=True, **want):
    """(rows, append) under the log's lock. An append-only caller passes history=False: parsing the whole log for
    each held row kept the queue lock for minutes (2026-12-22, 169 MB), and every other queue command hung.
    A reader names the rows it uses (`kinds`, `empty_picks` of orchestrator_log._rows)."""
    import orchestrator_log
    path = Path(orchestrator_log.log_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + '.rebalance.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield orchestrator_log._rows(path, **want) if history else [], lambda row: orchestrator_log._append([row], path)


def load_snapshot(loads):
    fields = ('cores','load_per_core', 'load5_per_core', 'cpu_idle_percent', 'mem_available_gib', 'measured_mem_available_gib',
              'ram_sampled_at', 'reserved_workers',
              'active_workers', 'idle_workers', 'steal_percent', 'swap_io_mib_s', 'psi_memory_some10', 'memory_pressure_level',
              'swap_used_percent')
    return {name: {k: reading[k] for k in fields if k in reading} if reading else None
            for name, reading in loads.items()}


def predicted_loads(machines, loads, target):
    """The chosen machine's reading with this task on it. Every other machine stays as `load_before` says."""
    if not target:
        return {}
    reading = dict(loads[target])
    charge(reading, next(m for m in machines if m['name'] == target)['audit']['hardware'])
    return load_snapshot({target: reading})


def log_queued_placement(row, result, machines, loads, event='queue-pick', first=None):
    """`first` is an earlier decision of the same pass: while its readings still hold, this row names it in `load_from`."""
    before = load_snapshot(loads)
    same = first and first.get('load_before') == before
    target = next((p['name'] for p in result['placements']), None)
    decision = dict(t='rebalance-decision', at=now(), decision_id=uuid.uuid4().hex, state='queued',
                    event=event, label=row['label'], to=target, task={k: row.get(k) for k in
                    ('boundary', 'kind', 'stage', 'agent', 'size', 'priority', 'needs', 'where', 'machine')},
                    reason='highest ranked eligible machine' if target else 'no eligible placement',
                    refused=result['refused'], busy=result['busy'],
                    **({'load_from': first['decision_id']} if same else {'load_before': before}),
                    predicted_load_after=predicted_loads(machines, loads, target))
    with migration_log(history=False) as (_, append):
        append(decision)
    return decision


def migration_decision(data, loads, task, inputs, rows):
    return balance_decision(data['machines'], loads, task, history=rows, **inputs)


def kick_cleanup(event='Wake'):
    """Start one detached `session-reaper.py fleet` (it sweeps each registry machine at most every 30 min and relays
    stack hand-off checks); never waits, never raises. Every orchestrator wake and `work_queue.py check --apply` call
    it, so cleanup follows the orchestrator's own cadence with no daemon. A test or fixture run (a registry, home or
    load override in the environment) and AGENT_SESSION_REAPER_FLEET=off start nothing. Returns the pid or None."""
    if os.environ.get('AGENT_SESSION_REAPER_FLEET') == 'off' or any(
            os.environ.get(k) for k in ('AGENT_MACHINE_REGISTRY', 'AGENT_HOME', 'AGENT_ALLOCATOR_PROBE_FIXTURE',
                                        'AGENT_HOST_LOAD_FIXTURE')):
        return None
    try:
        return subprocess.Popen([sys.executable, str(Path(__file__).resolve().with_name('session-reaper.py')), 'fleet',
                                 '--event', event], start_new_session=True, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid
    except OSError:
        return None


def cmd_should_move(args):
    data = read_registry()
    loads, _ = live_loads(data)
    before = load_snapshot(loads)
    apply_reservations(data, loads, time.time())
    if args.cmd == 'rebalance' and not args.label:
        if args.source or args.state or args.boundary:
            raise SystemExit('task-specific rebalance needs --label and --boundary')
        row = dict(t='rebalance-snapshot', decision_id=uuid.uuid4().hex, at=now(), event=args.event,
                   load_before=before, load_with_reservations=load_snapshot(loads))
        if args.event == 'wake':
            row['cleanup_pid'] = kick_cleanup('Wake')
        with migration_log(kinds=GATE_KINDS) as (rows, append):
            row['migration_admission'] = migration_gate(rows) or 'available only after costed checkpoint admission'
            append(row)
        print(json.dumps(row, indent=2))
        return 0
    if not args.boundary or (args.pinned and not args.source):
        raise SystemExit('task placement needs --boundary and a pin needs --from')
    task = {'boundary': args.boundary, 'kind': args.kind, 'size': args.size, 'agent': args.agent,
            'stage': args.stage, 'needs': parse_needs(args.needs), 'priority': args.priority}
    state = args.state or ('running' if args.cmd == 'should-move' or args.source else 'queued')
    if state == 'running' and not args.source:
        raise SystemExit('running work needs --from')
    with migration_log(kinds=GATE_KINDS) as (rows, append):
        import orchestrator_log
        handoff = args.handoff_s
        if handoff is None:
            median = orchestrator_log.handoff_median(orchestrator_log.log_path())
            handoff = HANDOFF_SEED_S if median is None else median
        inputs = dict(source=args.source, state=state, remaining_s=args.remaining_s or 0,
                      checkpoint_clean=args.checkpoint_clean, saturated_for_s=args.saturated_for_s,
                      pinned=args.pinned, handoff_s=handoff, setup_s=args.setup_s, rebuild_s=args.rebuild_s)
        if state == 'queued' and args.cmd == 'rebalance':
            placed = queued_placement(dict(task, machine=args.source if args.pinned else None),
                                      data['machines'], loads, _held(time.time()))
            target = next((p['name'] for p in placed['placements']), None)
            result = dict(placed, move=bool(target and target != args.source), to=target,
                          reason='fresh queue placement' if target else 'no eligible placement')
        else:
            result = migration_decision(data, loads, task, inputs, rows)
        target = result['to'] if result['move'] or state == 'queued' and args.cmd == 'rebalance' else None
        row = dict(result, t='rebalance-decision', decision_id=uuid.uuid4().hex, at=now(),
                   event=args.event, label=args.label, state=state, task=task, inputs=inputs,
                   load_before=before, predicted_load_after=predicted_loads(data['machines'], loads, target))
        append(row)
    print(json.dumps(row, indent=2))
    return 0 if result['move'] or (args.cmd == 'rebalance' and state == 'queued' and result['to']) else 1


def cmd_migration_event(args):
    data = read_registry()
    loads, _ = live_loads(data)
    with migration_log(kinds=(*GATE_KINDS, 'rebalance-decision'), empty_picks=False) as (rows, append):
        events = [r for r in rows if r.get('decision_id') == args.decision_id]
        decision = next((r for r in events if r['t'] == 'rebalance-decision'), None)
        if not decision or decision['state'] != 'running' or not decision['move']:
            raise SystemExit('a recommended running migration decision ID is required')
        if any(r['t'] == args.cmd for r in events):
            raise SystemExit('event already recorded for this decision')
        row = dict(t=args.cmd, decision_id=args.decision_id, at=now(), label=decision['label'],
                   source=decision['from'], to=decision['to'], load_observed=load_snapshot(loads))
        if args.cmd == 'rebalance-accept':
            age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(
                decision['at'].replace('Z', '+00:00'))
            if age.total_seconds() > 120:
                raise SystemExit('recommendation expired; obtain a fresh checkpoint decision')
            apply_reservations(data, loads, time.time())
            current = migration_decision(data, loads, decision['task'], decision['inputs'], rows)
            if not current['move'] or current['to'] != decision['to']:
                raise SystemExit('migration refused: ' + current['reason'])
            row.update(stay_s=current['stay_s'], move_s=current['move_s'])
        else:
            if not any(r['t'] == 'rebalance-accept' for r in events):
                raise SystemExit('completion needs an accepted migration')
            row['actual_s'] = args.actual_s
        append(row)
    print(json.dumps(row, indent=2))
    return 0


FLEET_EVENTS = ('SessionStart', 'UserPromptSubmit', 'PostToolUse', 'Stop')


def event_session(root, sid):
    import hashlib
    if not isinstance(sid, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', sid):
        return None
    root = Path(root).expanduser().resolve()
    key = hashlib.sha256(sid.encode()).hexdigest()
    return root, registry_path().parent / 'fleet-event-sessions' / key


def event_leader():
    machines = read_registry().get('machines', [])
    return any(m.get('local') and is_orchestrator(m, machines) for m in machines)


def event_worker(payload):
    return (os.environ.get('AGENT_DELEGATED_WORKER') == '1' or payload.get('agent_id') or payload.get('agent_type')
            or '/subagents/' in str(payload.get('transcript_path') or '').replace(os.sep, '/'))


def event_key(payload):
    import hashlib
    import time
    event = payload['hook_event_name']
    native = next((payload[k] for k in ('event_id', 'tool_use_id', 'call_id', 'message_id')
                   if isinstance(payload.get(k), str) and payload[k]), None)
    if native is None:
        # Native adapters do not all expose IDs. Hash the event locally; no prompt/command enters
        # argv or state. The transcript offset or time window distinguishes recurring wake events.
        path = payload.get('transcript_path')
        try:
            offset = Path(path).stat().st_size if path else None
        except OSError:
            offset = None
        native = [payload.get('tool_name'), payload.get('tool_input'), payload.get('prompt'),
                  payload.get('source'), offset, int(time.time() // 30)]
    return hashlib.sha256(json.dumps([event, native], sort_keys=True).encode()).hexdigest()


SUCCESSOR_S = 600  # a branch started 11 s after its session ended; closing a chat and resuming it by hand takes minutes


def left_subscription(marker):
    """Where a session that ends in this terminal leaves its subscription for the chat that goes on there; None outside Herdr."""
    terminal = os.environ.get('HC_TERMINAL_ID', '')
    return marker.parent.parent / ('left-' + terminal + '.json') if re.fullmatch(r't[0-9a-z]+', terminal) else None


def leave_subscription(sid, root, marker):
    left = left_subscription(marker)
    if left:
        atomic_file.write_text(left, json.dumps(dict(sid=sid, root=str(root), at=time.time())), mode=0o600)


def take_over_subscription(payload, cwd, marker):
    """A chat that is branched or cleared goes on under a new session id, and a resumed one under its old id, after SessionEnd dropped
    the subscription. 29 Dec 2026: the Orchestrator branched, so the five-minute watch and the health passes stopped for the night.
    A new chat in the same terminal gets nothing."""
    left = left_subscription(marker)
    try:
        row = json.loads(left.read_text()) if left else None
    except (OSError, ValueError):
        return
    if not row or payload.get('source') == 'compact':
        return
    left.unlink(missing_ok=True)
    root = Path(row['root'])
    goes_on = payload.get('source') in ('fork', 'clear') or payload.get('source') == 'resume' and payload['session_id'] == row['sid']
    if goes_on and 0 <= time.time() - row['at'] < SUCCESSOR_S and (cwd == root or root in cwd.parents):
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_file.write_text(marker, str(root), mode=0o600)


def trigger_event(payload):
    import prompt_hook
    if isinstance(payload, dict):
        context = capture_sleep_reference(payload)
        if context:
            return context
        if payload.get('hook_event_name') == 'SessionStart' and not event_worker(payload):
            recover_sleep_references()
    if (not isinstance(payload, dict) or payload.get('hook_event_name') not in FLEET_EVENTS + ('SessionEnd',)
            or event_worker(payload) or os.environ.get('AGENT_PROMPT_BACKGROUND') == '1'):
        return
    sid, cwd = payload.get('session_id'), payload.get('cwd')
    if not isinstance(cwd, str) or not cwd:
        return
    session = event_session(cwd, sid)
    if not session:
        return
    cwd, directory = session
    marker = directory / 'subscription'
    event = payload['hook_event_name']
    if event == 'SessionStart' and event_leader():
        take_over_subscription(payload, cwd, marker)
    if not marker.is_file() or not event_leader():
        return
    root = Path(marker.read_text())
    if cwd != root and root not in cwd.parents:
        return
    if event == 'SessionEnd':
        leave_subscription(sid, root, marker)
        marker.unlink(missing_ok=True)
        import scheduled_tasks
        scheduled_tasks.stop_fleet(directory)
        return
    if event == 'PostToolUse':
        tool_input = payload.get('tool_input')
        command = (tool_input.get('command') or tool_input.get('cmd') or '') if isinstance(tool_input, dict) else ''
        command = command if isinstance(command, str) else ''
        if re.search(r'\b(?:work_queue\.py\s+reconcile|machine_allocator\.py\s+event)\b', command):
            return
        # Explicit work/capacity changes bypass the ordinary tool-result throttle.
        changed = re.search(r'\b(?:work_queue\.py\s+(?:report|reclaim)|machine_allocator\.py\s+(?:park|set-state))\b', command)
        if not changed:
            import time
            import prompt_hook
            fd = prompt_hook._locked(directory / 'post.lock')
            if fd is None:
                return
            try:
                last = directory / 'last-post'
                if last.exists() and time.time() - last.stat().st_mtime < 60:
                    return
                last.touch(mode=0o600)
            finally:
                os.close(fd)
    key = event_key(payload)
    if (directory / 'completed').exists() and (directory / 'completed').read_text() == key:
        return
    atomic_file.write_text(directory / 'pending', key, mode=0o600)
    start_event_drainer(root, sid, directory)


EVENT_DRAIN_SECONDS = 15 * 60
SLEEP_UNREAD_NOTICE = "couldn't read whether you want the machine quiet; say 'sleep' or 'wake'"


def sleep_reference_path(directory, reference):
    generation = reference.get('generation','')
    if not isinstance(generation,str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}',generation):
        raise ValueError('invalid sleep reference generation')
    return directory/f'sleep-submit-{generation}.json'


def sleep_references(directory):
    """Migrate the former single slot once; read only immutable per-generation references."""
    if not directory.is_dir():
        return []
    legacy = directory/'sleep-submit.json'
    with sleep_reference_lock(directory):
        if legacy.exists():
            ref = read_quiet(legacy)
            if ref:
                ref.setdefault('generation',uuid.uuid4().hex)
                path = sleep_reference_path(directory,ref)
                if path.exists() and read_quiet(path) != ref:
                    raise ValueError('sleep reference generation collision')
                _write_rows(path,ref)
                legacy.unlink()
        def place(path):
            at = read_quiet(path)['submitted']
            return time.time() - at > PROOF_S, at, path.name   # an old one never makes a new one wait
        return sorted(directory.glob('sleep-submit-*.json'), key=place)


def next_sleep_reference(directory):
    """The newest input: whoever asks by hand asks about the message just typed."""
    return max(map(read_quiet, sleep_references(directory)), key=lambda ref: ref['submitted'], default={})


def notice_sleep_unread(directory, ref):
    """Send one accepted notice to the captured native terminal incarnation, never another owner."""
    import worker_liveness
    with (directory/f"sleep-notice-{ref['generation']}.lock").open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)  # Native probes must never hold the foreground capture lock.
        marker = directory/f"sleep-notice-{ref['generation']}.json"
        if marker.exists():
            return True
        terminal = worker_liveness.hc_json(['get',ref['terminal']])
        if (terminal.get('address') != ref['terminal'] or terminal.get('created_ms') != ref['terminal_birth']
                or terminal.get('state') != 'live'):
            return False
        receipt = worker_liveness.hc_json(['send','--json',ref['terminal'],'[from sleep-placement] '+SLEEP_UNREAD_NOTICE])
        if receipt.get('error') or not isinstance(receipt.get('turn'),int):
            return False
        _write_rows(marker,dict(at=now(),terminal=ref['terminal'],turn=receipt['turn']))
        return True


def capture_sleep_reference(payload):
    """Persist a reference before deferred hooks coalesce. No prompt text enters the event store."""
    import hashlib
    if (payload.get('hook_event_name') != 'UserPromptSubmit' or event_worker(payload)
            or os.environ.get('AGENT_PROMPT_BACKGROUND') == '1'):
        return ''
    text = payload.get('prompt') or ''
    if not sleep_cue(text):
        return ''
    sid, cwd = payload.get('session_id'), payload.get('cwd')
    if not cwd or not event_session(cwd, sid):
        return ''
    try:
        uuid.UUID(sid)
    except (ValueError, TypeError):
        return ''
    root, directory = event_session(cwd, sid)
    import scheduled_tasks
    import worker_liveness
    if scheduled_tasks.is_scheduled(root, payload):
        return ''   # 25 Dec 2026: a timed check that named the machine was taken for his sleep words
    native_sessions = {os.environ.get(k) for k in ('CODEX_THREAD_ID','CLAUDE_CODE_SESSION_ID','CODEX_SESSION_ID')} - {None,''}
    if native_sessions and sid not in native_sessions:
        return ''
    terminal = os.environ.get('HC_TERMINAL_ID', '')
    if (not re.fullmatch(r't[0-9a-z]+', terminal)
            or any(payload.get(k) for k in ('via','sender','from','relayed','isMeta','queued'))
            or payload.get('origin') not in (None, {'kind':'human'})
            or payload.get('promptSource') not in (None,'typed')
            or payload.get('turnOrigin') not in (None,'human')):
        return ''
    native = worker_liveness.hc_json(['get',terminal])
    argv = native.get('argv') or []
    checkout = (native.get('foreground') or {}).get('cwd') or native.get('cwd')
    if (native.get('address') != terminal or native.get('state') != 'live' or not native.get('created_ms')
            or not checkout or Path(checkout).resolve() != root or not argv
            or (native.get('labels') or {}).get('launch_id') or 'AGENT_DELEGATED_WORKER=1' in argv
            or any(text.strip() == str(arg).strip() for arg in argv)):
        return ''
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    ref = dict(session=sid, cwd=str(root), transcript=payload.get('transcript_path') or '',
               submitted=time.time(), turn_id=payload.get('turn_id') or '', terminal=terminal, terminal_birth=native['created_ms'],
               digest=hashlib.sha256(text.encode()).hexdigest())
    fallback = sentence_sleep_intent(text,0)
    ref['expect'] = ('sleep' if fallback['quiet'] else 'awake') if fallback else ''
    ref['generation'] = uuid.uuid4().hex
    with sleep_reference_lock(directory):
        _write_rows(sleep_reference_path(directory,ref), ref)
    start_event_drainer(root, sid, directory)
    return 'Sleep placement received; the fleet reconciler is verifying this native input.'


@contextmanager
def sleep_reference_lock(directory):
    with (directory / 'sleep-submit.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def sleep_submit_status(root, sid, directory):
    """Attempt each captured input oldest first; one pending proof cannot hide a later wake."""
    codes = [submit_sleep_reference(root,sid,directory,path) for path in sleep_references(directory)]
    return next((code for code in codes if code not in (0,BUSY)),BUSY if BUSY in codes else 0)


GATE_CLOSED = re.compile(r'^Sleep admission closed on .* Heavy gate confirmed\.$', re.M)


def submit_sleep_reference(root, sid, directory, path):
    """Deliver one exact verified source reference through the existing fleet-lead route."""
    ref = read_quiet(path)
    if not ref:
        return 0  # Another successful drainer already acknowledged this immutable reference.
    data = read_registry()
    source = machine_alias(data, 'here')
    leads = [m for m in data['machines'] if m.get('role') == 'orchestrator']
    if not source or len(leads) != 1:
        return BUSY
    native = ref['transcript']
    if not native:
        paths = [p for home in codex_sleep_homes() for p in (home/'sessions').glob('*/*/*/rollout-*'+sid+'.jsonl')]
        native = str(paths[0]) if len(paths) == 1 else ''
    if not native:
        return BUSY
    flags = ['sleep-order','--session',sid,'--cwd',str(root),'--transcript',native,'--source-machine',source['name'],
             '--reference',json.dumps(ref)]
    if ref.get('expect'):
        flags.extend(['--expect',ref['expect']])
    cmd = ([sys.executable, str(Path(__file__).resolve())] if leads[0].get('local') else
           ['hc','exec','--on',leads[0].get('herdr') or leads[0]['name'],'--timeout','120','--','python3',
            '.agents/bin/machine_allocator.py'])
    result = run_hc(cmd + flags, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=125)
    _write_rows(directory / 'sleep-result.json', dict(at=now(), status=result.returncode,
                outcome=result.stdout[-1200:], source=source['name']))
    # Once the gate is closed the order stands; the handover has its own retries (subscription_switch.pending_sleep_handover).
    if result.returncode == 0 or result.returncode == BUSY and GATE_CLOSED.search(result.stdout or ''):
        if SLEEP_UNREAD_NOTICE in result.stdout.splitlines() and not notice_sleep_unread(directory,ref):
            return BUSY
        with sleep_reference_lock(directory):
            if read_quiet(path) == ref:
                path.unlink(missing_ok=True)
        return 0
    return result.returncode


def drain_sleep_reference(root, sid, directory, budget=EVENT_DRAIN_SECONDS):
    deadline = time.monotonic() + budget
    delay = 1
    while sleep_references(directory) and time.monotonic() < deadline:
        try:
            rc = sleep_submit_status(root,sid,directory)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            _write_rows(directory / 'sleep-result.json', dict(at=now(), status=BUSY, outcome=type(exc).__name__))
            rc = BUSY
        if rc == 0:
            delay = 1
            continue  # A successful receipt removes only itself; drain the next oldest input.
        if rc != BUSY:
            return
        time.sleep(min(delay, max(0, deadline-time.monotonic())))
        delay = min(delay * 2, 30)


def recover_sleep_references():
    home = registry_path().parent / 'fleet-event-sessions'
    directories = {path.parent for pattern in ('*/sleep-submit-*.json','*/sleep-submit.json') for path in home.glob(pattern)}
    for directory in directories:
        ref = next_sleep_reference(directory)
        session = event_session(ref['cwd'], ref['session'])
        if session and session[1] == directory:
            start_event_drainer(session[0],ref['session'],directory)


def start_event_drainer(root, sid, directory):
    import prompt_hook
    fd = prompt_hook._locked(directory / 'drain.lock')
    if fd is None:
        return
    try:
        argv = [sys.executable, str(Path(__file__).resolve()), 'event', '--deliver', '--root', str(root),
                '--session', sid]
        subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(fd,),
                         env=dict(os.environ, AGENT_FLEET_DRAIN_FD=str(fd), AGENT_PROMPT_BACKGROUND='1',
                                  AGENT_FLEET_CLOCK_EVENT='0'))
    except OSError as exc:
        _write_rows(directory / 'last-result.json', dict(at=int(time.time()), state='spawn-failed',
                                                         error=type(exc).__name__))
    finally:
        os.close(fd)  # inherited by the detached worker, or released if spawn failed


def pending_event(directory, root):
    try:
        if (directory / 'subscription').read_text() != str(root):
            return None
        key = (directory / 'pending').read_text()
        done = directory / 'completed'
        if re.fullmatch('[0-9a-f]{64}', key) and not (done.is_file() and done.read_text() == key):
            return key
    except FileNotFoundError:
        pass
    return None


def run_reconcile(argv, root, timeout):
    import prompt_hook
    child = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        return child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        prompt_hook._kill(child)  # terminate the bounded CLI and its subordinate probes
        raise


def deliver_event(root, sid, directory, key, timeout):
    try:
        if os.environ.get('HC_TERMINAL_ID'):
            notify = [sys.executable, str(Path(__file__).with_name('scheduled_tasks.py')),
                      'fleet-notify', str(root), sid, key]
            subprocess.Popen(notify, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        pass  # Observation failure cannot interrupt a dispatch; its expected slot stays visible.
    receipt = {'at': int(time.time()), 'event_id': key, 'state': 'started'}
    result_path = directory / 'last-result.json'
    _write_rows(result_path, receipt)
    argv = [sys.executable, str(Path(__file__).with_name('work_queue.py')), 'reconcile',
            '--root', str(root), '--session', sid, '--event-id', key, '--drain-capacity', '--json']
    try:
        rc = run_reconcile(argv, root, timeout)
        receipt.update(state='finished' if rc == 0 else 'failed', returncode=rc)
        if rc == 0:
            atomic_file.write_text(directory / 'completed', key, mode=0o600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        rc = 75
        receipt.update(state='failed', error=type(exc).__name__)
    _write_rows(result_path, receipt)
    return rc


def handoff_events(fd, root, sid, directory, exhausted=None):
    # Releasing before the final read closes the idle-exit race. Either the producer
    # acquired this released lock, or it published under our old lock and we kick it.
    fcntl.flock(fd, fcntl.LOCK_UN)
    try:
        active_root = Path((directory / 'subscription').read_text())
    except FileNotFoundError:
        return
    key = pending_event(directory, active_root) if event_leader() else None
    if key and (key != exhausted or active_root != root):
        start_event_drainer(active_root, sid, directory)


def drain_events(root, sid, directory, fd, budget=EVENT_DRAIN_SECONDS):
    deadline = time.monotonic() + budget
    delay, attempted = 1, None
    while True:
        key = pending_event(directory, root) if event_leader() else None
        remaining = deadline - time.monotonic()
        if not key or remaining <= 0:
            if key:
                _write_rows(directory / 'last-deadline.json', dict(at=int(time.time()), event_id=key,
                                                                   state='deadline-pending', attempted=attempted))
            handoff_events(fd, root, sid, directory, attempted if remaining <= 0 else None)
            return
        rc = deliver_event(root, sid, directory, key, min(55, remaining))
        attempted = key
        if rc == 0 or pending_event(directory, root) != key:
            delay = 1
            continue
        # Store failed events for recovery. Retry transient exit 75 without an agent wake.
        if rc != 75:
            handoff_events(fd, root, sid, directory, key)
            return
        wait_until = min(deadline, time.monotonic() + delay)
        while time.monotonic() < wait_until and pending_event(directory, root) == key:
            time.sleep(min(1, max(0, wait_until - time.monotonic())))
        delay = min(30, delay * 2)


def cmd_event(args):
    try:
        if args.enable or args.deliver:
            if not args.root or not args.session or event_worker({}):
                return 1
            session = event_session(args.root, args.session)
            if not session or not session[0].is_dir() or (not args.deliver and not event_leader()):
                return 1
            root, directory = session
            if args.deliver:
                fd = int(os.environ['AGENT_FLEET_DRAIN_FD'])
                if not os.path.samestat(os.fstat(fd), (directory / 'drain.lock').stat()):
                    return 1
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    original_refs = set(sleep_references(directory))
                    drain_sleep_reference(root,args.session,directory)
                    if event_leader() and (directory / 'subscription').is_file():
                        drain_events(root, args.session, directory, fd)
                finally:
                    os.close(fd)
                if set(sleep_references(directory)) - original_refs:
                    start_event_drainer(root,args.session,directory)
                return 0
            native_ids = {os.environ.get(k) for k in ('CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CLAUDE_CODE_SESSION_ID')} - {None, ''}
            if native_ids and args.session not in native_ids:
                return 1
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_file.write_text(directory / 'subscription', str(root), mode=0o600)
            trigger_event({'hook_event_name': 'SessionStart', 'session_id': args.session,
                           'cwd': str(root), 'source': 'enable'})
            return 0
        context = trigger_event(json.load(sys.stdin))
        if context:
            print(json.dumps({'hookSpecificOutput':{'hookEventName':'UserPromptSubmit','additionalContext':context}}))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return 1 if args.enable or args.deliver else 0
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('event', help='defer one fleet reconciliation for a registered orchestrator session')
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--enable', action='store_true')
    mode.add_argument('--deliver', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--root')
    p.add_argument('--session')
    p.set_defaults(fn=cmd_event)
    sub.add_parser('receive-quiet', help=argparse.SUPPRESS).set_defaults(fn=lambda args: receive_quiet())
    for name, action in [('sleep-order',cmd_sleep_order), ('sleep-evidence',cmd_sleep_evidence)]:
        p = sub.add_parser(name, help='read a sleep or wake order from its original native session')
        p.add_argument('--session', required=True)
        p.add_argument('--transcript', required=True)
        p.add_argument('--reference', type=json.loads)
        p.add_argument('--zone')
        p.add_argument('--quiet-sources',type=json.loads,default=[])
        p.add_argument('--cwd', required=True)
        if name == 'sleep-order':
            p.add_argument('--expect', choices=('sleep', 'awake'))
            p.add_argument('--source-machine', help='registered host of the original native input')
        p.set_defaults(fn=action)
    p = sub.add_parser('sleep-reread', help='read the message behind the standing quiet order again; lift it when it is none')
    for flag in ('--session', '--transcript', '--cwd'):
        p.add_argument(flag, required=True)
    p.set_defaults(fn=cmd_sleep_reread)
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
                   'e.g. 0.5; see references/remote-machine-setup.md § CPU budget')
    p.add_argument('--dedicated', action='store_true', help='an agent/build box nobody works at: heavy slots min(cores, '
                   '(RAM - reserve) / 2.5 GiB), no CPU-idle gate (references/dev-server-hygiene.md § Machine-wide capacity)')
    p.set_defaults(fn=cmd_register)
    p = sub.add_parser('profile', help='update dedicated/CPU policy without resetting a registered machine')
    p.add_argument('--name', required=True)
    p.add_argument('--dedicated', choices=('on', 'off'))
    p.add_argument('--cpu-budget', type=float, help='update the existing CPU share (0 < share <= 1); Linux workers '
                   'at 1 use measured steal >10%% and memory/swap backoff, without changing setup or memory limits')
    p.add_argument('--provider', help='the module bin/provider_<name>.py that this machine asks for its own room, or none; set it on the machine itself')
    p.set_defaults(fn=cmd_profile)
    p = sub.add_parser('cpu-slice', help="print, or with --apply set, this machine's user-slice CPUQuota from its cpu_budget")
    p.add_argument('--apply', action='store_true')
    p.set_defaults(fn=cmd_cpu_slice)
    p = sub.add_parser('cpu-score', help='cache a published Geekbench 6 single-core score once per CPU model')
    p.add_argument('--model',required=True)
    p.add_argument('--single-core-score',type=float,required=True)
    p.add_argument('--source-url',required=True)
    p.add_argument('--max-mhz',type=float)
    p.set_defaults(fn=cmd_cpu_score)
    p = sub.add_parser('audit')
    p.add_argument('--name')
    p.add_argument('--suspect-speed',help='observed remote slowdown or sustained >10%% VM steal; opt-in 2s existing-Python probe')
    p.set_defaults(fn=cmd_audit)
    p = sub.add_parser('show', help='every machine with its role; exit 1 unless exactly one is the orchestrator')
    p.set_defaults(fn=cmd_show)
    p = sub.add_parser('role', help="this machine's role (orchestrator or worker)")
    p.set_defaults(fn=cmd_role)
    p = sub.add_parser('set-role', help='set a machine\'s role; setting a new orchestrator makes the old one a worker')
    p.add_argument('--name', required=True)
    p.add_argument('--role', required=True, choices=ROLES)
    p.set_defaults(fn=cmd_set_role)
    p = sub.add_parser('set-state', help='setup (only --setup jobs place there) or ready (regular work); ready needs '
                       '--pass-table with every verify row PASS')
    p.add_argument('--name', required=True)
    p.add_argument('--state', required=True, choices=MACHINE_STATES)
    p.add_argument('--pass-table', help='the machine\'s verify pass table (markdown); any FAIL or PARTIAL row refuses')
    p.add_argument('--reason', help='setup only: the setup change that reopens verification (required on a ready '
                   'machine); a pause is sleep-order, never setup')
    p.set_defaults(fn=cmd_set_state)
    p = sub.add_parser('status')
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=cmd_status)
    p = sub.add_parser('place')
    p.add_argument('--boundary', required=True, choices=('work', 'personal'))
    p.add_argument('--kind', default='general', choices=sorted(KINDS))
    p.add_argument('--size', '--job', dest='size', default='small', choices=('small', 'big'))
    p.add_argument('--agent', default='claude', choices=('claude', 'codex'))
    p.add_argument('--count', type=int, default=1)
    p.add_argument('--stage', default='all', choices=('all', 'code', 'native'),
                   help='code: the non-native stages of an ios/android task (edits, tests, review, CI, PR) place '
                        'anywhere; native: the simulator/emulator step only')
    p.add_argument('--json', action='store_true')
    p.add_argument('--dry-run', action='store_true', help='answer without reserving the slots')
    p.add_argument('--setup', action='store_true',
                   help='a setup or verify job for a machine still in setup; regular work never places there')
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
                   help='a timing or performance run: places like normal work and runs its arms interleaved (ab-plan)')
    p.add_argument('--quiet', action='store_true',
                   help='with --measure: an absolute number (no A/B), only on a machine under its busy line')
    p.add_argument('--wait-min', type=float, default=0,
                   help='when every eligible machine is busy, re-read live load every %ds for up to this many '
                        'minutes and place as soon as one has headroom (exit 75 if none did)' % PLACE_RETRY_S)
    p.set_defaults(fn=cmd_place)
    for name in ('should-move', 'rebalance'):
        p = sub.add_parser(name, help='check fresh placement or estimate a checkpoint handoff at this event')
        p.add_argument('--from', dest='source', required=name == 'should-move')
        p.add_argument('--boundary', required=name == 'should-move', choices=('work', 'personal'))
        p.add_argument('--kind', default='general', choices=sorted(KINDS))
        p.add_argument('--size', '--job', dest='size', default='small', choices=('small', 'big'))
        p.add_argument('--agent', default='claude' if name == 'should-move' else 'codex', choices=('claude', 'codex'))
        p.add_argument('--remaining-s', type=duration, required=name == 'should-move', help='estimated seconds of work left')
        p.add_argument('--pinned', help='why it may not move: a held lease or simulator, mid-push, mid-merge')
        p.add_argument('--handoff-s', type=duration, help='default: the measured median, else %d' % HANDOFF_SEED_S)
        p.add_argument('--state', choices=('queued', 'running'),
                       help='queued: steal it off a saturated machine; running: let it finish unless long, checkpointed '
                            'and the source saturated a while')
        p.add_argument('--needs')
        p.add_argument('--checkpoint-clean', action='store_true', help='committed and pushed, no live stack, simulator or port')
        p.add_argument('--saturated-for-s', type=duration, default=0, help='how long the source has been over its busy line')
        p.add_argument('--priority', default='normal', choices=PRIORITIES,
                       help='low: leave the orchestrator for a worker that can take it; high: leave a machine past its '
                            'busy line for one under its line (a running task needs --checkpoint-clean)')
        p.add_argument('--stage', choices=('all', 'code', 'native'), default='all')
        p.add_argument('--event', default='inspection')
        p.add_argument('--label', default='unlabelled should-move' if name == 'should-move' else None)
        p.add_argument('--setup-s', type=duration, help='stack, environment and dependency setup time')
        p.add_argument('--rebuild-s', type=duration, help='lost work and rebuild time')
        p.set_defaults(fn=cmd_should_move)
    for name in ('rebalance-accept', 'rebalance-finish'):
        p = sub.add_parser(name)
        p.add_argument('--decision-id', required=True)
        if name == 'rebalance-finish':
            p.add_argument('--actual-s', type=duration, required=True, help='total elapsed including handoff to finish')
        p.set_defaults(fn=cmd_migration_event)
    p = sub.add_parser('release', help='end the priority hold of a finished task placed with --label; exit 1 if none')
    p.add_argument('--label', required=True)
    p.set_defaults(fn=cmd_release)
    p = sub.add_parser('priority-job', help='a priority job of the Orchestrator runs on this machine: it counts as full for '
                       'every other queue row until --hours pass or --clear')
    p.add_argument('--machine', required=True)
    p.add_argument('--label', required=True, help='what the job is; its own queue row of this label still fits')
    p.add_argument('--hours', type=float, default=PRIORITY_HOLD_MINUTES / 60)
    p.add_argument('--clear', action='store_true', help='take it back before its time')
    p.set_defaults(fn=cmd_priority_job)
    p = sub.add_parser('park', help='record a paused or queued heavy task for `fill` to resume when capacity frees')
    p.add_argument('--label', required=True)
    p.add_argument('--state', required=True, choices=('paused', 'queued'))
    p.add_argument('--priority', default='normal', choices=PRIORITIES)
    p.add_argument('--machine', help='where a paused task runs (required for paused); omit for a queued task')
    p.add_argument('--worker', help='the paused worker\'s hc address, for the resume line')
    p.add_argument('--boundary', choices=('work', 'personal'))
    p.add_argument('--kind', choices=sorted(KINDS))
    p.add_argument('--job', choices=('small', 'big'), help='declared execution size, retained by the queue')
    p.add_argument('--brief', help='the self-contained brief a worker starts from (bin/work_queue.py next prints it)')
    p.add_argument('--owner', help='who owns the deliverable: the hc address of the worker whose follow-up it is')
    p.add_argument('--where', default='any', choices=WHERE,
                   help='mac: iOS/Xcode, phone walks, prod or Stripe-test logins only the Mac holds; any: server-ok')
    p.add_argument('--agent', choices=('claude', 'codex'), help="a paused worker's own provider; a new start takes it only with --his-words")
    p.add_argument('--his-words', default='', help='his own typed words that name the provider of --agent')
    p.add_argument('--cwd', help='project checkout for boundary lookup and eventual launch')
    p.set_defaults(fn=cmd_park)
    p = sub.add_parser('unpark', help='drop a parked task (finished, cancelled or resumed by hand)')
    p.add_argument('--label', required=True)
    p.set_defaults(fn=cmd_unpark)
    p = sub.add_parser('route', help='send a live item (Simon waiting now) to the stack holder or an idle agent, '
                       'never one inside a long step, else to the orchestrator itself')
    p.add_argument('--label', required=True)
    p.add_argument('--workers', help='JSON list of {address, machine, status, step, holds}; default: herdr-app ls')
    p.add_argument('--holder', help="the agent holding Simon's live stack (hc address)")
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=cmd_route)
    p = sub.add_parser('ack', help='record that the routed agent acknowledged a live item')
    p.add_argument('--label', required=True)
    p.set_defaults(fn=cmd_ack)
    p = sub.add_parser('live-check', help='re-route live items unacknowledged after %d s to the orchestrator; exit 1 '
                       'when it re-routed any' % LIVE_ACK_S)
    p.add_argument('--json', action='store_true')
    p.set_defaults(fn=cmd_live_check)
    p = sub.add_parser('set-priority', help="give a running worker a priority so a capped machine's hold lets its "
                       'heavy steps go first (or --clear)')
    p.add_argument('--worker', required=True, help='its hc address, e.g. server:t12')
    p.add_argument('--machine', required=True, help='the registry machine it runs on')
    p.add_argument('--priority', choices=PRIORITIES, help='default: classified from --label (merge orders included)')
    p.add_argument('--label', help='its task label, e.g. "Pip #2101 merge"')
    p.add_argument('--cwd', help="its checkout path on that machine (matches steps run outside its terminal)")
    p.add_argument('--hours', type=float, default=WORKER_PRIORITY_HOURS)
    p.add_argument('--clear', action='store_true')
    p.set_defaults(fn=cmd_set_priority)
    p = sub.add_parser('hold-sync', help="write or lift each capped machine's heavy-step hold; print offload lines")
    p.add_argument('--dry-run', action='store_true')
    p.set_defaults(fn=cmd_hold_sync)
    p = sub.add_parser('hold-wait', help='before a heavy step: wait while this machine holds steps of its priority')
    p.add_argument('--priority', choices=PRIORITIES)
    p.add_argument('--what', default='heavy step')
    p.add_argument('--cwd')
    p.add_argument('--max-min', type=float, default=HOLD_MAX_WAIT_S / 60)
    p.set_defaults(fn=cmd_hold_wait)
    p = sub.add_parser('ab-plan', help='interleaved A/B run order (ABBA blocks) for a timing comparison')
    p.add_argument('--runs', type=int, required=True, help='runs per arm')
    p.add_argument('--seed', type=int, default=0)
    p.set_defaults(fn=cmd_ab_plan)
    p = sub.add_parser('ab-verdict', help='paired verdict over interleaved runs; exit 0 when B is no slower')
    p.add_argument('--a', required=True, help='file of A (old) seconds, one per run, in run order')
    p.add_argument('--b', required=True, help='file of B (new) seconds, one per run, in run order')
    p.add_argument('--tolerance', type=float, default=0.02)
    p.set_defaults(fn=cmd_ab_verdict)
    p = sub.add_parser('fill', help='resume at most one paused task per machine; fresh queued tasks use work_queue.py next: the machine '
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
