#!/usr/bin/env python3
"""Per-machine, per-day usage histograms and percentiles from the history the fleet already records.

  usage_history.py summary [--days 7] [--json]   p50/p90/p99 CPU, RAM and load per vCPU, % of time idle, in the
                                                 target band, saturated and starved (under the band while work
                                                 waited), a 10-bin CPU histogram, admitted and queued counts and
                                                 queue wait, per machine per UTC day

No daemon and no new store. Sources, all existing: state/machine-health/samples.jsonl (bin/machine_status.py:
sysstat ten-minute rows on Linux plus every status run), and state/orchestrator-log.jsonl (bin/machine_allocator.py
`cap` rows at each place/fill/status read, `placement` rows, `rebalance-decision` queue picks, the balancer's
`observation-sample` rows at each orchestrator wake, and `dispatch`/`wait` queue waits). Readings are averaged into
ten-minute bins first, so a burst of status reads does not outweigh a quiet hour. The nightly run
(bin/nightly_learning.py) calls `nightly`, which saves state/machine-health/usage-summary.json.
"""
import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

BIN_S = 600
BAND = (0.60, 0.75)       # CPU share of a machine that works and has room; a reading, no limit
IDLE_CPU = 10.0          # percent: a bin under this did no real work
SATURATED_CPU = 90.0     # percent: a bin at or over this, or over the 1.5 load line, is saturated
OVERLOAD_LOAD = 1.5
WANTED = ('"t": "cap"', '"t": "placement"', '"t": "rebalance-decision"', '"t": "observation-sample"',
          '"t": "dispatch"', '"t": "wait"')


def agents_home():
    return Path(os.environ.get('AGENT_HOME', str(Path.home() / '.agents')))


def samples_path():
    return Path(os.environ.get('AGENT_MACHINE_HEALTH_STATE') or agents_home() / 'state' / 'machine-health') / 'samples.jsonl'


def log_path():
    return Path(os.environ.get('AGENT_ORCHESTRATOR_LOG') or agents_home() / 'state' / 'orchestrator-log.jsonl')


def summary_path():
    return samples_path().with_name('usage-summary.json')


def _epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return dt.datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def aliases():
    """Every name a machine appears under (registry name, Herdr name, 'local') -> its registry name."""
    out = {}
    try:
        import machine_allocator
        for m in machine_allocator.read_registry().get('machines', []):
            out[m['name']] = m['name']
            if m.get('herdr'):
                out[m['herdr']] = m['name']
            if m.get('local'):
                out['local'] = m['name']
    except (SystemExit, Exception):  # noqa: BLE001 - a missing registry leaves names as recorded
        pass
    return out


def read_events(since, samples=None, log=None):
    """[(epoch, machine, field, value)] readings plus [(epoch, machine|None, kind, seconds)] counts since `since`."""
    names = aliases()
    canon = lambda n: names.get(n, n)  # noqa: E731
    readings, counts = [], []
    try:
        lines = Path(samples or samples_path()).read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        at = _epoch(r.get('at'))
        if at is None or at < since:
            continue
        for field in ('cpu_percent', 'ram_percent', 'disk_percent', 'load_per_vcpu'):
            if isinstance(r.get(field), (int, float)):
                readings.append((at, canon(r.get('machine')), field, float(r[field])))
    try:
        handle = open(log or log_path())
    except OSError:
        handle = None
    with handle or open(os.devnull) as fh:
        for line in fh:
            if not any(w in line for w in WANTED):
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t, at = r.get('t'), _epoch(r.get('epoch') or r.get('at'))
            if at is None or at < since:
                continue
            if t == 'cap':
                m = canon(r.get('machine'))
                if isinstance(r.get('load_per_core'), (int, float)):
                    readings.append((at, m, 'load_per_vcpu', float(r['load_per_core'])))
                if isinstance(r.get('cpu_idle_percent'), (int, float)):
                    readings.append((at, m, 'cpu_percent', 100.0 - float(r['cpu_idle_percent'])))
            elif t == 'observation-sample' and str(r.get('part', '')).startswith('balancer/'):
                m, v = canon(r['part'].split('/', 1)[1]), r.get('values') or {}
                for src, field in (('cpu_percent', 'cpu_percent'), ('load_per_vcpu', 'load_per_vcpu')):
                    if isinstance(v.get(src), (int, float)):
                        readings.append((at, m, field, float(v[src])))
                if isinstance(v.get('active_tasks'), (int, float)):
                    readings.append((at, m, 'active_tasks', float(v['active_tasks'])))
            elif t == 'placement':
                counts.append((at, canon(r.get('machine')), 'admitted', 0))
            elif t == 'rebalance-decision' and r.get('state') == 'queued' and not r.get('to'):
                counts.append((at, None, 'queued', 0))
            elif t == 'dispatch' and isinstance(r.get('queued_s'), (int, float)):
                counts.append((at, canon(r.get('machine')), 'wait', float(r['queued_s'])))
            elif t == 'wait' and isinstance(r.get('seconds'), (int, float)):
                counts.append((at, canon(r.get('machine')), 'wait', float(r['seconds'])))
    return readings, counts


def percentile(values, p):
    """Nearest-rank percentile (the definition sysstat and most monitoring tools report); None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * p // 100))
    return ordered[int(rank) - 1]


def day_of(at):
    return dt.datetime.fromtimestamp(at, dt.timezone.utc).strftime('%Y-%m-%d')


def summarize(readings, counts):
    """{machine: {day: stats}} over ten-minute bins. A bin's value is the mean of its readings per field."""
    low, high = BAND
    bins = {}
    for at, machine, field, value in readings:
        if not machine:
            continue
        bins.setdefault(machine, {}).setdefault(int(at // BIN_S), {}).setdefault(field, []).append(value)
    queued_bins = {}
    for at, machine, kind, _ in counts:
        if kind == 'queued':
            queued_bins.setdefault(int(at // BIN_S), set()).add(machine)
    out = {}
    for machine, per_bin in bins.items():
        for b, fields in per_bin.items():
            day = out.setdefault(machine, {}).setdefault(day_of(b * BIN_S), {'_bins': []})
            day['_bins'].append((b, {f: sum(v) / len(v) for f, v in fields.items()}))
    for machine, days in out.items():
        for day, d in days.items():
            rows = d.pop('_bins')
            cpu = [v['cpu_percent'] for _, v in rows if 'cpu_percent' in v]
            load = [v['load_per_vcpu'] for _, v in rows if 'load_per_vcpu' in v]
            ram = [v['ram_percent'] for _, v in rows if 'ram_percent' in v]
            disk = [v['disk_percent'] for _, v in rows if 'disk_percent' in v]
            measured = [(b, v) for b, v in rows if 'cpu_percent' in v or 'load_per_vcpu' in v]
            def cpu_of(v):
                return v.get('cpu_percent', min(100.0, 100.0 * v.get('load_per_vcpu', 0)))
            saturated = [b for b, v in measured if cpu_of(v) >= SATURATED_CPU or v.get('load_per_vcpu', 0) > OVERLOAD_LOAD]
            idle = [b for b, v in measured if cpu_of(v) < IDLE_CPU]
            band = [b for b, v in measured if 100 * low <= cpu_of(v) <= 100 * high]
            starved = [b for b, v in measured if cpu_of(v) < 100 * low and (b in queued_bins)
                       and (machine in queued_bins[b] or None in queued_bins[b])]
            n = len(measured)
            pct = lambda xs: round(100.0 * len(xs) / n, 1) if n else None  # noqa: E731
            hist = [0] * 10
            for v in cpu:
                hist[min(9, int(v // 10))] += 1
            in_day = lambda at: day_of(at) == day  # noqa: E731
            waits = [s for at, m, k, s in counts if k == 'wait' and m == machine and in_day(at)]
            d.update({
                'bins': n,
                'cpu_p50': percentile(cpu, 50), 'cpu_p90': percentile(cpu, 90), 'cpu_p99': percentile(cpu, 99),
                'load_p50': percentile(load, 50), 'load_p90': percentile(load, 90), 'load_p99': percentile(load, 99),
                'ram_p50': percentile(ram, 50), 'ram_p90': percentile(ram, 90), 'ram_p99': percentile(ram, 99),
                'disk_max': max(disk) if disk else None,
                'idle_pct': pct(idle), 'band_pct': pct(band), 'saturated_pct': pct(saturated),
                'starved_pct': pct(starved), 'cpu_hist': hist,
                'admitted': sum(1 for at, m, k, _ in counts if k == 'admitted' and m == machine and in_day(at)),
                'queued_decisions': sum(1 for at, m, k, _ in counts if k == 'queued' and in_day(at)),
                'wait_p50_s': percentile(waits, 50), 'wait_p90_s': percentile(waits, 90),
            })
            for k, v in list(d.items()):
                if isinstance(v, float):
                    d[k] = round(v, 2)
    return out


def render(summary):
    blocks = '▁▂▃▄▅▆▇█'
    fmt = lambda v, s='': '?' if v is None else ('%.0f' % v) + s  # noqa: E731
    out = ['Per machine per UTC day, ten-minute bins. CPU hist = share of bins per 10% CPU decile, 0-10% first.']
    for machine in sorted(summary):
        for day in sorted(summary[machine]):
            d = summary[machine][day]
            top = max(d['cpu_hist']) or 1
            hist = ''.join(blocks[min(7, int(7 * c / top))] if c else '·' for c in d['cpu_hist'])
            out.append('%s %s bins=%d CPU p50/p90/p99 %s/%s/%s%% [%s] | idle %s%% band %s%% sat %s%% starved %s%% | '
                       'load p90 %s | RAM p90 %s%% | disk max %s%% | admitted %d queued %d | wait p50/p90 %s/%ss'
                       % (machine, day, d['bins'], fmt(d['cpu_p50']), fmt(d['cpu_p90']), fmt(d['cpu_p99']), hist,
                          fmt(d['idle_pct']), fmt(d['band_pct']), fmt(d['saturated_pct']), fmt(d['starved_pct']),
                          '?' if d['load_p90'] is None else '%.2f' % d['load_p90'], fmt(d['ram_p90']),
                          fmt(d['disk_max']), d['admitted'], d['queued_decisions'],
                          fmt(d['wait_p50_s']), fmt(d['wait_p90_s'])))
    return '\n'.join(out)


def build(days=7, now_ts=None):
    import time
    now_ts = now_ts or time.time()
    readings, counts = read_events(now_ts - days * 86400)
    return summarize(readings, counts)


def save(summary):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import atomic_file
    path = summary_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(str(path), json.dumps(summary, indent=1), mode=0o600)


def nightly():
    """Save the 7-day summary; one printable line."""
    summary = build(7)
    save(summary)
    return 'usage history: %d machines, %d machine-days' % (len(summary), sum(len(v) for v in summary.values()))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('summary')
    s.add_argument('--days', type=float, default=7)
    s.add_argument('--json', action='store_true')
    sub.add_parser('nightly')
    a = ap.parse_args(argv)
    if a.cmd == 'summary':
        summary = build(a.days)
        print(json.dumps(summary, indent=1) if a.json else render(summary))
    else:
        print(nightly())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
