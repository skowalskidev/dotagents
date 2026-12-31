#!/usr/bin/env python3
"""What a server at Hostinger knows about itself: when it can take another heavy job, and how fast it may run. bin/host_platform.py asks it on that server,
because the server's own registry row says `provider: hostinger`; every other machine and program reads only the answer (`room` in the live reading).

Hostinger allows short full use and limits a server for hours after long use; it publishes no figure
(https://www.hostinger.com/support/6899741-what-is-the-cpu-use-limit-for-vps-at-hostinger/). So this keeps the balance that AWS and Azure publish for such
machines: use under a baseline saves time, use over it spends it. The figures are ours, fitted to three limits of 22 to 25 Dec 2026 (33.8 h at 27% use).
Replayed on 19 to 28 Dec, 10-minute readings, two best models: without a rule the store runs out 3 or 4 times, with this one once, in the unread
hour after a restart of the server. It cost 10 h at a lower share, and at most 2 core-hours of work waited.
The lowest share holds only while little is saved (31 Dec 2026: 20 minutes at 30% with 45% saved, and hooks ran out of time). Replayed on 23 to 31 Dec
with the three models that start all three limits: no limit in any, 1.3 h at 30% (4.2 before) and 11.8 h at 50%; 50% alone brings three limits in one.

  python3 bin/provider_hostinger.py      print the answer; changes nothing
"""
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

BASELINE, BURST_HOURS = 0.6, 2       # use under 60% saves time; a full store lasts 2 h at 100%
RESERVE, FULL_AGAIN = 0.3, 0.5       # under 30% saved the machine slows down, at 50% it runs at full speed again
SLOW_SHARE = 0.5                     # under the baseline, so it saves again
# A limit in our own history: this much of the processor is taken and this little is left to us (measured: 57 to 62% and 27%).
LIMIT_STEAL_PERCENT, LIMIT_BUSY_PERCENT, LIMIT_FOR_S = 40, 45, 1800
LIMITED_SHARE = 0.3                  # what a limit leaves anyway; asking for no more is what lifts it
NO_CREDIT_STEAL_PERCENT = 15         # a quiet hour in which the provider takes this much saves nothing (3.5% of the readings outside a limit)
HELD_BUSY, HELD_READINGS = 0.55, 3   # still this busy at the slow share with less than RESERVE saved: work outside our slice uses the rest, and nothing is saved


def saved(rows, at):
    """Our estimate from measured sysstat intervals, never the provider's own balance; {} while the last hour isn't measured.
    Start at zero; a gap and a limit set it back to zero. `limited_s`: for how long a limit has held up to the latest interval."""
    capacity = (1.0 - BASELINE) * BURST_HOURS * 3600
    valid = set()
    for row in rows or ():
        start, end, busy, steal = (row.get(k) for k in ('start_at', 'at', 'cpu_busy_percent', 'steal_percent'))
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (start, end, busy, steal)):
            continue
        if 0 < end - start <= 900 and 0 <= busy <= 100 and 0 <= steal <= 100 and end <= at:
            valid.add((start, end, busy / 100.0, steal))
    valid = sorted(valid)
    if not valid or at - valid[-1][1] > 900:
        return {}
    balance, last, limited_s, since, share, still, probe = 0.0, None, 0, None, 1.0, 0, 0
    for start, end, busy, steal in valid:
        if last is None or abs(start - last) > 1:
            balance, limited_s, since, share, still, probe = 0.0, 0, start, 1.0, 0, 0
        gain = (BASELINE - busy) * (end - start)
        balance = max(0.0, min(capacity, balance + (gain if gain < 0 or steal < NO_CREDIT_STEAL_PERCENT else 0)))
        limited_s = limited_s + end - start if steal >= LIMIT_STEAL_PERCENT and 100 * busy <= LIMIT_BUSY_PERCENT else 0
        if limited_s >= LIMIT_FOR_S:
            balance = 0.0
        # The share comes from the readings alone, so two readings of one history agree and a failed one changes nothing after it.
        still = still + 1 if share == SLOW_SHARE and busy >= HELD_BUSY else 0
        if limited_s >= LIMIT_FOR_S:
            share, probe = LIMITED_SHARE, end + LIMIT_FOR_S
        elif balance / capacity >= (FULL_AGAIN if share < 1 else RESERVE) and not probe:
            share = 1.0
        elif probe and end < probe or balance / capacity < RESERVE and (still >= HELD_READINGS or share == LIMITED_SHARE and not probe):
            share = LIMITED_SHARE
        else:
            share, probe = SLOW_SHARE, 0
        last = end
    if last - since < 3599:
        return {}
    hour = [(end - max(start, last - 3600), busy) for start, end, busy, _ in valid if end > last - 3600]
    return {'saved': balance / capacity, 'limited_s': limited_s, 'share': share, 'busy_hour': sum(s * b for s, b in hour) / 3600, 'capacity_s': capacity}


def answer(rows, at):
    """{'share': how much of the machine our work may use, 'no': why no new heavy job starts (or None), 'until': when to ask again, 'text': one line}.
    {} without a reading: that stops nothing."""
    got = saved(rows, at)
    if not got:
        return {}
    limited = got['limited_s'] >= LIMIT_FOR_S
    share = got['share']
    no = until = None
    if limited or got['saved'] < RESERVE:
        refill = max(BASELINE - min(got['busy_hour'], share), 0.05)
        until = at + max(600, (RESERVE - got['saved']) * got['capacity_s'] / refill)
        no = 'full, try again about %s: %s' % (time.strftime('%H:%M', time.localtime(until)), (
            'the provider has limited this machine for %.1f h' % (got['limited_s'] / 3600) if limited else
            '%.0f%% of its saved CPU time is left, and under %.0f%% the provider soon limits it' % (100 * got['saved'], 100 * RESERVE)))
    return {'share': share, 'no': no, 'until': until, 'saved': round(got['saved'], 2), 'limited_s': round(got['limited_s']),
            'text': '%.0f%% saved CPU time, may use %.0f%% of the machine%s' % (100 * got['saved'], 100 * share, '; LIMITED by its provider' if limited else '')}


def slice_share(run=subprocess.run):
    """The share of the machine that this user's slice allows now."""
    shown = run(['systemctl', 'show', 'user-%d.slice' % os.getuid(), '-p', 'CPUQuotaPerSecUSec'], capture_output=True, text=True, timeout=5).stdout
    parts = re.findall(r'([\d.]+)(min|ms|s)\b', shown.partition('=')[2])
    return sum(float(n) * {'min': 60, 's': 1, 'ms': .001}[u] for n, u in parts) / (os.cpu_count() or 1) if parts else 1.0


def room(rows, at, run=subprocess.run):
    """answer(), and the user slice set to its share. That also holds work that asks nobody, most of the load before the first limit (no lease in 61% of
    those hours). Every live reading of the server comes through here, so it needs no timer. A restart of the server gives the full slice back, and so
    does a history that cannot be read. The answer stands also when the slice cannot be read or set: `unset` says so."""
    try:
        was = slice_share(run)
    except (OSError, subprocess.SubprocessError) as error:
        return {**answer(rows, at), 'unset': type(error).__name__}
    got = answer(rows, at)
    share = got.get('share', 1.0)
    if abs(share - was) <= 0.01:
        return got
    try:
        run(['sudo', '-n', 'systemctl', 'set-property', '--runtime', 'user-%d.slice' % os.getuid(), 'CPUQuota=%d%%' % round(100 * share * (os.cpu_count() or 1))],
            check=True, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        return {**got, 'unset': type(error).__name__}
    import machine_allocator
    machine_allocator.log_rows([{'t': 'cpu-pace', 'at': machine_allocator.now(), 'share': share, 'was': round(was, 2), 'saved': got.get('saved'),
                                 'limited_s': got.get('limited_s')}])
    return got


if __name__ == '__main__':
    from machine_status import native_history
    print(json.dumps(answer(native_history(time.time(), None, cpu_only=True), time.time())))
