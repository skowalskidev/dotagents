#!/usr/bin/env python3
# mainstream: {"capability":"admission-pacing","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/statistics.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
"""Admission pacing: admit queued work toward a target CPU band at a bounded rate, never all-or-nothing.

machine_allocator.py's hard lines (thrash, steal, 1-minute load over 1.5 per vCPU) say WHETHER a machine may take
work. Alone they flip a machine between all-queued and all-running: a burst of launches lands while the lagging
1-minute load is still low, the load overshoots the line, everything queues, the load decays under it and the next
burst repeats (2026-12-16..17: the 1.5 line flipped 54 times on the Mac and 42 on the VPS in 31 hours of
rebalance decisions). This module says HOW FAST, in the shape the mainstream controllers share (of 9 primary
sources, 9 damp the signal and use a band or hysteresis, 6 cap the step). It copies their semantics in stdlib
Python; Kubernetes HPA and Netflix concurrency-limits (Java) pace replicas or requests inside their own runtimes and
cannot pace agent launches across three hosts:

  - damped signal: an exponentially weighted CPU-used share (time constant pace_tau_s), as the kernel damps its own
    load average (https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html) and Autopilot its usage
    histograms (https://research.google/pubs/autopilot-workload-autoscaling-at-google-scale/);
  - target band target_util_low..target_util_high (Kubernetes HPA target plus tolerance,
    https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/): below it the per-window
    step grows by one (AIMD additive increase, https://github.com/Netflix/concurrency-limits); inside it one admission
    per window; above it one per three windows, so a machine still creeps toward 100% (no hard cap, Simon
    2026-12-02) without a burst;
  - multiplicative decrease: an overload read halves the step;
  - hysteresis plus stabilization: after an overload the machine stays closed until its 1-minute load is at or under
    backlog_release_load_per_core for one window (HPA stabilizationWindowSeconds; HTCondor start/evict thresholds,
    https://htcondor.readthedocs.io/en/latest/admin-manual/ep-policy-configuration.html), so it does not reopen at
    1.49 and re-overload at 1.51.

The band's numbers have no universal source; the nightly run (bin/usage_history.py tune) moves them from this
fleet's own histograms. Pure functions over a per-machine state dict; machine_allocator.py owns the state file and
the thresholds. Live and high priority, native stages and timing runs bypass pacing (they keep their own rules).
"""
import math

DEFAULTS = {'target_util_low': 0.60, 'target_util_high': 0.75, 'pace_window_s': 120, 'pace_step_max': 3,
            'pace_tau_s': 120, 'backlog_load_per_core': 1.5, 'backlog_release_load_per_core': 1.2}
HIGH_ZONE_WINDOWS = 3


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def used_share(load, limit=1.0):
    """0..1 CPU in use from a live reading: measured idle first, load per vCPU against the busy line as fallback."""
    idle = load.get('cpu_idle_percent')
    if _num(idle):
        return max(0.0, min(1.0, 1.0 - idle / 100.0))
    per_core = load.get('load_per_core')
    if _num(per_core):
        return max(0.0, min(1.0, per_core / (limit or 1.0)))
    return None


def observe(state, util, load_per_core, now_ts, t):
    """Fold one reading into the machine's state: EWMA, overload hysteresis and the AIMD step. Returns new state.
    load_per_core None means the caller measured enough idle CPU that the load average says nothing (macOS counts disk
    waits in it): that reading is under the release line. Read as "unknown" it restarted the wait each time, so a calm
    Mac stayed closed for hours (24 Dec 2026: 1,071 refusals in 24 h)."""
    s = dict(state or {})
    s['step'] = int(s.get('step', 1))
    s['admits'] = list(s.get('admits', []))
    if util is not None:
        prev, at = s.get('ewma'), s.get('at')
        if prev is None or at is None:
            s['ewma'] = util
        elif now_ts > at:
            alpha = 1.0 - math.exp(-(now_ts - at) / max(1.0, t['pace_tau_s']))
            s['ewma'] = prev + alpha * (util - prev)
        s['ewma'] = round(s['ewma'], 4)
        s['at'] = max(now_ts, at or now_ts)
    if _num(load_per_core) and load_per_core > t['backlog_load_per_core']:
        if not s.get('backlog'):
            s['step'] = max(1, s['step'] // 2)  # multiplicative decrease, once per overload episode
        s['backlog'], s['backlog_since'] = True, now_ts
        s.pop('release_since', None)
    elif s.get('backlog') and (load_per_core is None or _num(load_per_core) and load_per_core <= t['backlog_release_load_per_core']):
        s.setdefault('release_since', now_ts)
        if now_ts - s['release_since'] >= t['pace_window_s']:
            s['backlog'], s['step_at'] = False, now_ts
            s.pop('release_since', None)
    elif s.get('backlog'):
        s.pop('release_since', None)  # back over the release line: the stabilization window restarts
    ewma = s.get('ewma')
    if (not s.get('backlog') and ewma is not None and ewma < t['target_util_low']
            and now_ts - s.get('step_at', 0) >= t['pace_window_s']):
        s['step'] = min(int(t['pace_step_max']), s['step'] + 1)  # additive increase, once per window
        s['step_at'] = now_ts
    s['admits'] = [a for a in s['admits'] if now_ts - a < HIGH_ZONE_WINDOWS * t['pace_window_s']]
    return s


def zone(state, t):
    ewma = (state or {}).get('ewma')
    if ewma is None:
        return 'unknown'
    return 'low' if ewma < t['target_util_low'] else 'band' if ewma <= t['target_util_high'] else 'high'


def allowance(state, now_ts, t):
    """(slots left now, reason when none). The reason names the zone, the count and when the next slot opens."""
    s = state or {}
    window = t['pace_window_s']
    if s.get('backlog'):
        return 0, ('overload hysteresis: reopens after 1-min load stays at or under %.2f per vCPU for %ds (step %d)'
                   % (t['backlog_release_load_per_core'], window, s.get('step', 1)))
    z = zone(s, t)
    span, limit = ((HIGH_ZONE_WINDOWS * window, 1) if z == 'high' else (window, 1) if z == 'band'
                   else (window, int(s.get('step', 1))))
    recent = sorted(a for a in s.get('admits', []) if now_ts - a < span)
    left = limit - len(recent)
    if left > 0:
        return left, None
    wait = max(0, int(math.ceil(span - (now_ts - recent[-limit]))))
    cpu = '?' if s.get('ewma') is None else '%.0f%%' % (100 * s['ewma'])
    where = {'low': 'under', 'band': 'in', 'high': 'over', 'unknown': 'vs'}[z]
    return 0, ('paced: %d admitted in the last %ds, CPU %s %s band %.0f-%.0f%%; next slot in %ds'
               % (len(recent), span, cpu, where, 100 * t['target_util_low'], 100 * t['target_util_high'], wait))


def admit(state, now_ts):
    s = dict(state or {})
    s['admits'] = list(s.get('admits', [])) + [now_ts]
    return s


def simulate(policy, steps, t=None, session_load=0.15, queue=20, dt_s=30):
    """Deterministic model for tests: `queue` waiting sessions, each adding session_load per vCPU once admitted; the
    observed load lags admissions like the kernel's 1-minute average, and one session finishes and re-queues every
    four steps. 'threshold' admits everything while the lagged load is at or under the line (the old rule); 'paced'
    applies this module. Returns (loads, overloads, peak): overloads counts upward crossings of the 1.5 line, the
    swing the old rule produced."""
    t = dict(DEFAULTS, **(t or {}))
    state, running, lagged, loads, overloads, above = {}, 0, 0.0, [], 0, False
    for i in range(steps):
        now_ts = i * dt_s
        lagged += (1 - math.exp(-dt_s / 60.0)) * (running * session_load - lagged)
        if lagged > t['backlog_load_per_core'] and not above:
            overloads += 1
        above = lagged > t['backlog_load_per_core']
        if policy == 'threshold':
            take = queue if lagged <= t['backlog_load_per_core'] else 0
        else:
            state = observe(state, min(1.0, lagged), lagged, now_ts, t)
            take = min(queue, allowance(state, now_ts, t)[0])
            for _ in range(take):
                state = admit(state, now_ts)
        queue -= take
        running += take
        if i % 4 == 3 and running:
            running -= 1
            queue += 1
        loads.append(round(lagged, 3))
    return loads, overloads, max(loads)
