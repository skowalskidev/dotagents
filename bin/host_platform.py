#!/usr/bin/env python3
"""The one host-platform probe: which OS this is and which native capabilities it has.

Every hook, test and skill that needs a macOS-only or hardware-only capability reads it here, never
its own `uname` or `xcrun` check. A missing capability means "not available on this host": the step
is skipped with the reason printed, and an iOS check is handed to a Mac host, never marked passed.

  host_platform.py               one summary line (os, package manager, each capability yes/no)
  host_platform.py --json        the full probe as JSON
  host_platform.py has <cap>     exit 0 when present, 1 with the reason on stderr when absent

Capabilities: macos, ios-simulator (macOS + xcrun simctl), android-emulator (VM-x/AMD-V or /dev/kvm),
launchd, lockf (/usr/bin/lockf), homebrew, apt, zsh-login (zsh present), taskpolicy.
AGENT_HOST_PLATFORM_FIXTURE=<json file> replaces the probe for tests (keys as in --json).
Cost: file and PATH lookups only, no subprocess, no network.

  host_platform.py --audit-json  probe() plus hardware(): cores, RAM, free disk, GPU (the capability audit)
  host_platform.py --load-json   load(): 1-minute load per core, available RAM, CPU steal, agent count

hardware() and load() are what bin/machine_allocator.py reads on each machine, locally or over ssh.
load() samples /proc/stat for 0.5 s on Linux; on macOS it reads the load average and makes one
`ps -axo comm=` call, and reports RAM and steal as null (macOS admission reads CPU only, as in
bin/local-capacity.py). AGENT_HOST_HARDWARE_FIXTURE and AGENT_HOST_LOAD_FIXTURE replace them in tests.
"""
import json
import os
from pathlib import Path
import platform
import shutil
import sys

REASONS = {
    'macos': 'needs macOS',
    'ios-simulator': 'needs macOS with Xcode (xcrun simctl); hand iOS checks to a Mac host',
    'android-emulator': 'needs hardware virtualisation (VM-x/AMD-V or /dev/kvm)',
    'launchd': 'needs macOS launchd',
    'lockf': 'needs /usr/bin/lockf (macOS)',
    'homebrew': 'needs Homebrew (brew)',
    'apt': 'needs apt (Debian or Ubuntu)',
    'zsh-login': 'needs zsh',
    'taskpolicy': 'needs macOS /usr/sbin/taskpolicy',
}


def _cpu_virtualisation():
    if Path('/dev/kvm').exists():
        return True
    try:
        flags = Path('/proc/cpuinfo').read_text(errors='ignore')
    except OSError:
        return False
    return any(word in ('vmx', 'svm') for line in flags.splitlines() if line.startswith('flags')
               for word in line.split())


def probe():
    fixture = os.environ.get('AGENT_HOST_PLATFORM_FIXTURE')
    if fixture:
        data = json.loads(Path(fixture).read_text())
        data.setdefault('capabilities', {})
        for cap in REASONS:
            data['capabilities'].setdefault(cap, False)
        return data
    system = platform.system()
    macos = system == 'Darwin'
    caps = {
        'macos': macos,
        'ios-simulator': macos and Path('/usr/bin/xcrun').exists()
                         and Path('/Applications/Xcode.app').exists(),
        # Apple silicon Macs run the Android emulator through Hypervisor.framework.
        'android-emulator': macos or _cpu_virtualisation(),
        'launchd': macos and Path('/bin/launchctl').exists(),
        'lockf': Path('/usr/bin/lockf').exists(),
        'homebrew': bool(shutil.which('brew')),
        'apt': bool(shutil.which('apt-get')),
        'zsh-login': bool(shutil.which('zsh')),
        'taskpolicy': Path('/usr/sbin/taskpolicy').exists(),
    }
    return {'os': 'macos' if macos else system.lower(), 'machine': platform.machine(),
            'capabilities': caps}


def has(cap, data=None):
    if cap not in REASONS:
        raise ValueError('unknown capability %r; known: %s' % (cap, ', '.join(sorted(REASONS))))
    data = data or probe()
    return bool(data['capabilities'].get(cap))


def reason(cap, data=None):
    data = data or probe()
    return 'not available on this host (%s): %s' % (data['os'], REASONS[cap])


def summary(data=None):
    data = data or probe()
    caps = ' '.join('%s=%s' % (cap, 'yes' if ok else 'no') for cap, ok in sorted(data['capabilities'].items()))
    return 'host: %s %s; %s' % (data['os'], data.get('machine', ''), caps)


AGENT_NAMES = ('claude', 'codex')


def _meminfo():
    try:
        rows = Path('/proc/meminfo').read_text().splitlines()
    except OSError:
        return {}
    out = {}
    for row in rows:
        key, _, rest = row.partition(':')
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key] = int(parts[0]) * 1024
    return out


def _gib(value):
    return None if value is None else round(value / 2 ** 30, 1)


def hardware():
    """Static capacity: what the machine can hold. Refreshed when it changes, never per task."""
    fixture = os.environ.get('AGENT_HOST_HARDWARE_FIXTURE')
    if fixture:
        return json.loads(Path(fixture).read_text())
    try:
        ram = os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
    except (ValueError, OSError, AttributeError):
        ram = _meminfo().get('MemTotal')
    gpu = None
    if Path('/proc/driver/nvidia').exists() or shutil.which('nvidia-smi'):
        gpu = 'nvidia'
    elif platform.system() == 'Darwin' and platform.machine() == 'arm64':
        gpu = 'apple'
    return {'cores': os.cpu_count() or 1, 'ram_gib': _gib(ram),
            'disk_free_gib': _gib(shutil.disk_usage(str(Path.home())).free), 'gpu': gpu}


def _cpu_times():
    first = Path('/proc/stat').read_text().splitlines()[0].split()[1:]
    return [int(x) for x in first]


def _steal_percent(interval=0.5):
    import time
    try:
        a = _cpu_times()
        time.sleep(interval)
        b = _cpu_times()
    except (OSError, ValueError, IndexError):
        return None
    delta = [y - x for x, y in zip(a, b)]
    total = sum(delta)
    return round(100.0 * delta[7] / total, 1) if total > 0 and len(delta) > 7 else 0.0


def _agent_count():
    names = []
    proc = Path('/proc')
    if proc.is_dir() and any(proc.glob('[0-9]*/comm')):
        for comm in proc.glob('[0-9]*/comm'):
            try:
                names.append(comm.read_text().strip())
            except OSError:
                continue
    else:
        import subprocess
        try:
            out = subprocess.run(['/bin/ps', '-axo', 'comm='], capture_output=True, text=True,
                                 timeout=5, check=False).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        names = [line.strip().rsplit('/', 1)[-1] for line in out.splitlines()]
    return sum(1 for name in names if name in AGENT_NAMES)


def _swap_used_percent(info):
    """Swap in use as a percent of swap total: the memory-thrash signal. macOS reads `sysctl vm.swapusage`
    ("total = 13312.00M  used = 11750.00M ..."), Linux /proc/meminfo. None when unmeasured or no swap."""
    if info:
        total, free = info.get('SwapTotal'), info.get('SwapFree')
        return round(100 * (total - free) / total) if total and free is not None else None
    try:
        text = subprocess.run(['/usr/sbin/sysctl', '-n', 'vm.swapusage'], capture_output=True, text=True,
                              timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    import re
    nums = dict(re.findall(r'(total|used) = ([0-9.]+)M', text))
    total, used = float(nums.get('total', 0)), float(nums.get('used', 0))
    return round(100 * used / total) if total else None


def load():
    """Live load, read at assignment time. Null means "not measured on this OS", never zero."""
    fixture = os.environ.get('AGENT_HOST_LOAD_FIXTURE')
    if fixture:
        return json.loads(Path(fixture).read_text())
    cores = os.cpu_count() or 1
    linux = Path('/proc/stat').exists()
    info = _meminfo() if linux else {}
    avg = os.getloadavg()
    return {'load_per_core': round(avg[0] / cores, 2), 'load5_per_core': round(avg[1] / cores, 2),
            'mem_available_gib': _gib(info.get('MemAvailable')),
            'steal_percent': _steal_percent() if linux else None,
            'swap_used_percent': _swap_used_percent(info),
            'agents': _agent_count(), 'cores': cores,
            'ram_gib': _gib(info.get('MemTotal')) if linux else hardware()['ram_gib']}


def main(argv):
    if argv[:1] == ['--json']:
        print(json.dumps(probe(), sort_keys=True))
        return 0
    if argv[:1] == ['--audit-json']:
        print(json.dumps(dict(probe(), hardware=hardware()), sort_keys=True))
        return 0
    if argv[:1] == ['--load-json']:
        print(json.dumps(load(), sort_keys=True))
        return 0
    if argv[:1] == ['has'] and len(argv) == 2:
        try:
            present = has(argv[1])
        except ValueError as error:
            print(error, file=sys.stderr)
            return 2
        if not present:
            print(reason(argv[1]), file=sys.stderr)
        return 0 if present else 1
    if argv:
        print(__doc__.split('\n\n')[1], file=sys.stderr)
        return 2
    print(summary())
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
