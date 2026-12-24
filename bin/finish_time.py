#!/usr/bin/env python3
# mainstream: {"capability":"finish-time-placement","option":"Python standard library","selected":"Python standard library","adoption":{"kind":"official","value":"Python Software Foundation","source":"https://docs.python.org/3/library/statistics.html"},"maintenance":{"at":"2026-12-08","source":"https://www.python.org/downloads/","event":"Python 3.15.3 released 2026-12-08"},"decision":{"kind":"extend"}}
"""When a machine would finish a piece of work: its usual wait for a heavy step plus the run time there, times the steps.

place() ranked the machines in a fixed order, servers first. In the 24 h before 24 Dec 2026 a heavy step waited 58 s
(median) for its turn on the busiest server, 12 s on the Mac and 1 s on the smallest box, so the order cost time. Now the
machine that is expected to finish first wins, on 1 to N machines. The idea is Dask's, which places a task where it starts
soonest, queue wait included (https://distributed.dask.org/en/latest/scheduling-policies.html); Dask itself runs Python
tasks inside its own workers and cannot place agent sessions.

It learns with no job of its own: local-capacity.py writes every heavy step's wait, run time and kind on the machine it ran
on, each live load reading carries this summary, and the next placement uses it.
"""
import json
import os
import re
import statistics
import time
from pathlib import Path

RUN_S, STEPS = 120.0, 3        # before anything is measured: the fleet's median heavy step and steps per worker, 24 Dec 2026
WAIT_WINDOW_S = 2 * 3600       # a queue changes within hours; with fewer than MIN_WAITS rows the last day counts
MIN_WAITS, MIN_RUNS = 3, 5
KEEP_S = 14 * 86400
TAIL_BYTES = 600_000
SLOW, SLOW_MIN_S = 2.0, 60     # a run counts as misjudged at over twice its expected time and at least a minute late
NEAR = 1.10                    # estimates within a tenth are the same; then headroom decides
KINDS = (('simulator', r'\b(?:xcodebuild|simctl|xcrun|maestro)\b'), ('browser-test', r'\bplaywright\b'),
         ('database', r'\b(?:supabase|psql|pg_prove)\b'), ('build', r'\b(?:next build|vite build|gradlew?|tsc|run build)\b'),
         ('unit-test', r'\b(?:vitest|jest|pytest|deno test|npm (?:run )?test)\b|\.test\.(?:py|ts|tsx|mjs|js)\b'))
WORK = {'ios': 'simulator', 'web-e2e': 'browser-test'}   # place()'s kind of work -> the heavy step that dominates it


def kind_of(command):
    """The class of a heavy command. Only this word is stored, never the command."""
    text = ' '.join(str(part) for part in command)[:2000]
    return next((kind for kind, pattern in KINDS if re.search(pattern, text)), 'other')


def rows(path):
    try:
        with open(path, 'rb') as log:
            log.seek(0, os.SEEK_END)
            start = max(0, log.tell() - TAIL_BYTES)
            log.seek(start)
            lines = log.read().decode('utf-8', 'replace').splitlines()[1 if start else 0:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get('time'), (int, float)) and row.get('event') in ('result', 'deferred'):
            out.append(row)
    return out


def summary(path=None, now=None):
    """{wait_s, run_s, runs, steps, kinds: {kind: [runs, median s]}, slow: [misjudged, judged]} of this machine; {} when
    nothing is recorded. A failed step ends early, so it teaches no run time."""
    now = now or time.time()
    path = path or Path(os.environ.get('AGENT_LOCAL_CAPACITY_STATE') or Path.home() / '.agents/state/local-capacity') / 'telemetry.jsonl'
    every = [r for r in rows(path) if now - KEEP_S <= r['time'] <= now]
    waits = [r.get('wait_seconds') or 0 for r in every if r['time'] >= now - WAIT_WINDOW_S]
    if len(waits) < MIN_WAITS:
        waits = [r.get('wait_seconds') or 0 for r in every if r['time'] >= now - 86400]
    good = [r for r in every if r['event'] == 'result' and r.get('result') == 0 and (r.get('hold_seconds') or 0) > 0]
    if not every:
        return {}
    kinds, owners = {}, {}
    for r in good:
        kinds.setdefault(r.get('kind') or 'other', []).append(r['hold_seconds'])
        owners[r.get('owner')] = owners.get(r.get('owner'), 0) + 1
    judged = [r for r in good if r.get('expected_seconds') and r['time'] >= now - 86400]
    out = {'wait_s': round(statistics.median(waits), 1) if waits else 0.0,
           'kinds': {k: [len(v), round(statistics.median(v), 1)] for k, v in kinds.items()},
           'slow': [sum(late(r['expected_seconds'], r['hold_seconds']) for r in judged), len(judged)]}
    if good:
        out.update(run_s=round(statistics.median(r['hold_seconds'] for r in good), 1), runs=len(good),
                   steps=statistics.median(owners.values()))
    return out


def expected_run(command, path=None, now=None):
    """What this machine's own past says about a command's run time, or None with too few runs of its kind."""
    runs, median = summary(path, now).get('kinds', {}).get(kind_of(command), (0, None))
    return median if runs >= MIN_RUNS else None


def late(expected, actual):
    return actual > SLOW * expected and actual - expected >= SLOW_MIN_S


def crowding(cores, used_cores):
    """How much longer one more busy core's worth of work takes there: 1 while the cores are not all used."""
    return max(1.0, (used_cores + 1) / max(1, cores))


def estimate(machines, work='general', size=None):
    """{name: {finish_s, wait_s, run_s, basis}}. `machines` is {name: dict(heavy=summary, single=speed or None, cores,
    used_cores, steal=0..1)}. The run time of the kind measured on the machine replaces the model as its runs add up."""
    heavy = {name: m.get('heavy') or {} for name, m in machines.items()}
    known = [(h['runs'], h['run_s']) for h in heavy.values() if h.get('runs')]
    fleet = sum(n * s for n, s in known) / sum(n for n, _ in known) if known else RUN_S
    steps = statistics.median(h['steps'] for h in heavy.values() if h.get('steps')) if known else STEPS
    steps = max(1.0, steps) * {'small': 0.5, 'big': 2}.get(size, 1)
    speeds = [m['single'] for m in machines.values() if m.get('single')]
    usual = statistics.median(speeds) if speeds else None
    kind, out = WORK.get(work), {}
    alike = [h['kinds'][kind] for h in heavy.values() if kind in h.get('kinds', {})] if kind else []
    base = sum(n * s for n, s in alike) / sum(n for n, _ in alike) if alike else fleet
    for name, m in machines.items():
        run = base * (usual / m['single'] if usual and m.get('single') else 1) / max(0.1, 1 - (m.get('steal') or 0))
        basis = 'model'
        runs, median = heavy[name].get('kinds', {}).get(kind, (0, None)) if kind else (0, None)
        if runs >= MIN_RUNS:
            share = runs / (runs + MIN_RUNS)
            run, basis = share * median + (1 - share) * run, 'measured'
        run *= crowding(m.get('cores') or 1, m.get('used_cores') or 0)
        wait = heavy[name].get('wait_s') or 0.0
        out[name] = dict(finish_s=round(steps * (wait + run)), wait_s=round(wait, 1), run_s=round(run, 1), basis=basis)
    return out


if __name__ == '__main__':
    print(json.dumps(summary()))
