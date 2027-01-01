#!/usr/bin/env python3
"""The one host-platform probe: which OS this is and which native capabilities it has.

Every hook, test and skill that needs a macOS-only or hardware-only capability reads it here, never
its own `uname` or `xcrun` check. A missing capability means "not available on this host": the step
is skipped with the reason printed, and an iOS check is handed to a Mac host, never marked passed.

  host_platform.py               one summary line (os, package manager, each capability yes/no)
  host_platform.py --json        the full probe as JSON
  host_platform.py has <cap>     exit 0 when present, 1 with the reason on stderr when absent
  host_platform.py room          whether this machine takes another heavy job now: yes (exit 0), or no and when to ask again (exit 1)

Capabilities: macos, ios-simulator (macOS + xcrun simctl), android-emulator (VM-x/AMD-V or /dev/kvm),
launchd, lockf (/usr/bin/lockf), homebrew, apt, zsh-login (zsh present), taskpolicy, chrome, playwright,
node-playwright (node plus a globally installed package), uv, chrome-for-testing, headless-browser (any of those three), docker, android-sdk,
herdr (an `hc` on PATH is a link to herdr-core).
AGENT_HOST_PLATFORM_FIXTURE=<json file> replaces the probe for tests (keys as in --json).
Cost: file and PATH lookups only, no subprocess, no network.

  host_platform.py --audit-json  probe() plus hardware() (cores, RAM, free disk, GPU) and inventory() (CLI logins,
                                 signed-in Chrome profiles, connector capabilities): the capability audit
  host_platform.py --load-json   load(): 1-minute load per core, available RAM, CPU steal, agent count

hardware() and load() are what bin/machine_allocator.py reads on each machine, locally or over ssh.
load() labels the 0.5-second Linux sample instant; headline and placement use the latest fresh sysstat
interval or a settled >=5-second fallback. macOS uses iostat for 2 s: CPU idle now, swap paging rate
(swap_io_mib_s, both OSes), Linux PSI and swap in use. Load average is reported but lags; idle, PSI and paging
react at once. AGENT_HOST_HARDWARE_FIXTURE and AGENT_HOST_LOAD_FIXTURE replace them in tests.
"""
import json
import subprocess
import os
from pathlib import Path
import platform
import shutil
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402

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
    # Tooling the allocator places by (machine_allocator.py place --needs / --kind web-e2e): file and PATH lookups.
    'chrome': 'needs Google Chrome or Chromium installed',
    'playwright': 'needs Playwright browsers installed (npx playwright install)',
    'node-playwright': 'needs node on PATH and a Node Playwright package (npm install -g playwright)',
    'uv': 'needs uv (Python Playwright runs through it)',
    'chrome-for-testing': 'needs Chrome for Testing (npx @puppeteer/browsers install chrome)',
    'headless-browser': 'needs a headless browser: Playwright browsers, Chrome for Testing or Chrome',
    'docker': 'needs Docker (local dev stacks)',
    'android-sdk': 'needs the Android SDK (adb on PATH or ANDROID_HOME)',
    'herdr': 'needs the Herdr CLI (hc)',
}

HOME = Path.home()
CHROME_APPS = ('/Applications/Google Chrome.app', '/Applications/Chromium.app')
PLAYWRIGHT_CACHES = (HOME / 'Library/Caches/ms-playwright', HOME / '.cache/ms-playwright')
CFT_CACHES = (HOME / '.cache/puppeteer', HOME / '.cache/chrome-for-testing', HOME / 'Library/Caches/puppeteer')
# A CLI login is the presence of its credential FILE, never its contents (rules/security.md: never read a secret).
LOGIN_FILES = {'gh': ('.config/gh/hosts.yml',), 'gcloud': ('.config/gcloud/credentials.db',),
               'firebase': ('.config/configstore/firebase-tools.json',), 'aws': ('.aws/credentials', '.aws/sso/cache'),
               'claude': ('.claude/.credentials.json', '.claude.json'), 'codex': ('.codex/auth.json',)}
CHROME_PROFILE_ROOTS = (HOME / 'Library/Application Support/Google/Chrome', HOME / '.config/google-chrome',
                        HOME / '.config/chromium')


def _any_child(roots, prefix=''):
    for root in roots:
        try:
            if any(child.name.startswith(prefix) for child in Path(root).iterdir()):
                return True
        except OSError:
            continue
    return False


def herdr_cli():
    """Whether an `hc` on PATH is Herdr's, a link to herdr-core: GitHub's Linux runner has another program of that name.
    Not only the first one: a test run puts a script in front that hands on to the real one."""
    return any((Path(folder) / 'hc').resolve().name == 'herdr-core' and os.access(Path(folder) / 'hc', os.X_OK)
               for folder in os.get_exec_path())


def tooling():
    """Browser, container and Android tooling present on this host (PATH and file lookups only)."""
    chrome = any(Path(app).exists() for app in CHROME_APPS) or any(
        shutil.which(b) for b in ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser'))
    playwright = _any_child(PLAYWRIGHT_CACHES, 'chromium')
    cft = _any_child(CFT_CACHES, 'chrome')
    import node_playwright
    node = playwright and node_playwright.installed_globally()
    return {'chrome': chrome, 'playwright': playwright, 'node-playwright': node, 'uv': bool(shutil.which('uv')), 'chrome-for-testing': cft,
            'headless-browser': chrome or playwright or cft, 'docker': bool(shutil.which('docker')),
            'android-sdk': bool(shutil.which('adb') or os.environ.get('ANDROID_HOME')), 'herdr': herdr_cli()}


def _present(path):
    """A credential file with content, or a credential folder with at least one entry; never read, only sized."""
    try:
        if path.is_dir():
            return any(path.iterdir())
        return path.stat().st_size > 0
    except OSError:
        return False


def inventory():
    """What this host can reach: CLI logins (credential file present), Chrome profiles with a cookie store
    (signed-in browser sessions), and the connector capabilities its registry resolves. Names only, never values."""
    logins = sorted(name for name, files in LOGIN_FILES.items() if any(_present(HOME / f) for f in files))
    profiles = 0
    for root in CHROME_PROFILE_ROOTS:
        try:
            profiles += sum(1 for d in Path(root).iterdir() if (d / 'Cookies').exists() or (d / 'Network/Cookies').exists())
        except PermissionError:
            profiles = None  # macOS privacy (TCC) hides the folder: unknown, never a false 0
            break
        except OSError:
            continue
    connectors = []
    try:
        out = subprocess.run([sys.executable, str(Path(__file__).with_name('connector_registry.py')), 'list', '--json'],
                             capture_output=True, text=True, timeout=20, check=False)
        rows = json.loads(out.stdout) if out.returncode == 0 else []
        connectors = sorted({'%s:%s' % (r.get('boundary'), c) for r in rows for c in (r.get('capabilities') or [])
                             if r.get('state', 'active') not in ('disabled', 'blocked')})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return {'logins': logins, 'browser_profiles': profiles, 'connectors': connectors}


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
    caps.update(tooling())
    return {'os': 'macos' if macos else system.lower(), 'machine': platform.machine(), 'home': str(Path.home()),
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
AUDIT_VERSION = 5  # bump when the audit gains a field: machine_allocator re-audits any machine on an older one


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


def cpu_hardware(runner=None):
    """Read topology/model/clock from the OS, without a benchmark or an install.

    Clock alone misleads across generations: i7-7500U and EPYC 9355P have similar GHz but
    different instructions per cycle. Published same-version per-core scores own that comparison.
    In a VM, topology is the guest's allocated cores, never the host model's advertised core count.
    """
    runner = runner or subprocess.run
    def read(command):
        try:
            out=runner(command,capture_output=True,text=True,timeout=5)
            return out.stdout.strip() if out.returncode == 0 else ''
        except (OSError,subprocess.TimeoutExpired):
            return ''
    def number(value):
        try:
            value=float(value)
            return value if value > 0 else None
        except (ValueError,TypeError):
            return None
    if platform.system() == 'Darwin':
        model=read(['sysctl','-n','machdep.cpu.brand_string'])
        physical=number(read(['sysctl','-n','hw.physicalcpu']))
        logical=number(read(['sysctl','-n','hw.logicalcpu']))
        clock=number(read(['sysctl','-n','hw.cpufrequency_max']))
        return dict(cpu_model=model or None,physical_cores=int(physical) if physical else None,
                    logical_cores=int(logical) if logical else os.cpu_count(),
                    max_mhz=clock/1e6 if clock else None)
    try:
        rows=json.loads(read(['lscpu','-J'])).get('lscpu',[])
    except ValueError:
        rows=[]
    flat={}
    def visit(rows):
        for row in rows:
            flat[row.get('field','').rstrip(':')]=row.get('data')
            visit(row.get('children',[]))
    visit(rows)
    cores=number(flat.get('Core(s) per socket'))
    sockets=number(flat.get('Socket(s)'))
    logical=number(flat.get('CPU(s)')) or os.cpu_count() or 1
    physical=min(int(cores*sockets),int(logical)) if cores and sockets else None
    return dict(cpu_model=flat.get('Model name'),physical_cores=physical,logical_cores=int(logical),
                max_mhz=number(flat.get('CPU max MHz')))


def cpu_rate(turn=.1, together=1.0):
    """{one, all}: the MB of the same text that bzip2 packs here in a second of processor time, by one program and by one on every core
    together. Every machine measures itself, so a new one needs no table, and a chip nobody knows has its value too. Processor time
    leaves out what else runs there; cores of two kinds, and threads that share one, show in `all`. bzip2 is plain C that no processor
    has special code for (401.bzip2 of SPEC CPU2006, https://www.spec.org/cpu2006/Docs/401.bzip2.html)."""
    import bz2
    import random
    from concurrent.futures import ThreadPoolExecutor
    text = ' '.join(random.Random(1).choices([format(n * 7919 % 100003, 'x') for n in range(5000)], k=70000)).encode()

    def rate(seconds):
        until, used, done = time.monotonic() + seconds, time.thread_time(), 0
        while not done or time.monotonic() < until:
            bz2.compress(text)
            done += len(text) / 1e6
        return done / max(1e-6, time.thread_time() - used)
    cores = os.cpu_count() or 1
    one = max(rate(turn) for _ in range(5))
    with ThreadPoolExecutor(cores) as pool:
        return {'one': round(one, 2), 'all': round(sum(pool.map(rate, [together] * cores)), 2)}


def audit():
    """What machine_allocator keeps of a machine: what it can do, what it has and how fast it is."""
    return dict(probe(), hardware=hardware(), inventory=inventory(), cpu_rate=cpu_rate(), audit_version=AUDIT_VERSION)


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
            'disk_free_gib': _gib(shutil.disk_usage(str(Path.home())).free), 'gpu': gpu, **cpu_hardware()}


def _cpu_times():
    first = Path('/proc/stat').read_text().splitlines()[0].split()[1:]
    return [int(x) for x in first]


def swap_pages():
    """(pages swapped in + out since boot, page size in bytes), or None where unreadable. Linux /proc/vmstat
    pswpin + pswpout; macOS `vm_stat` Swapins + Swapouts. The delta over a sample is the paging rate."""
    try:
        if Path('/proc/vmstat').exists():
            stats = dict(line.split()[:2] for line in Path('/proc/vmstat').read_text().splitlines())
            return int(stats['pswpin']) + int(stats['pswpout']), os.sysconf('SC_PAGE_SIZE')
        out = subprocess.run(['/usr/bin/vm_stat'], capture_output=True, text=True, timeout=5,
                             check=False).stdout
        import re
        size = int(re.search(r'page size of (\d+) bytes', out).group(1))
        counts = dict(re.findall(r'^(Swapins|Swapouts):\s+(\d+)\.', out, re.M))
        return int(counts['Swapins']) + int(counts['Swapouts']), size
    except (OSError, subprocess.TimeoutExpired, AttributeError, KeyError, ValueError):
        return None


def swap_rate_mib_s(before, after, seconds):
    """Swap paging in MiB/s between two swap_pages() reads: the memory-saturation signal (USE method: sustained
    swapping is saturation). None when either read failed."""
    if before is None or after is None or seconds <= 0:
        return None
    return round((after[0] - before[0]) * after[1] / 1048576.0 / seconds, 1)


def _linux_cpu(interval=0.5, *, include_iowait=True):
    """(steal %, idle %, swap MiB/s); admission includes iowait in idle, headline matches sar %idle."""
    try:
        pages = swap_pages()
        a = _cpu_times()
        time.sleep(interval)
        b = _cpu_times()
    except (OSError, ValueError, IndexError):
        return None, None, None
    swap = swap_rate_mib_s(pages, swap_pages(), interval)
    delta = [y - x for x, y in zip(a, b)]
    total = sum(delta)
    if total <= 0 or len(delta) <= 7:
        return 0.0, None, swap
    return round(100.0 * delta[7] / total, 1), round(100.0 * (delta[3] + (delta[4] if include_iowait else 0)) / total, 1), swap


def linux_cpu_average(history=None, now=None):
    """Shared headline/admission CPU window: fresh sysstat interval, else settled >=5-second sample."""
    now = time.time() if now is None else now
    if history is None:
        from machine_status import native_history
        history = native_history(now, None, cpu_only=True)
    candidates = [r for r in history if r.get('cpu_percent') is not None and 0 <= r['cpu_percent'] <= 100
                  and 540 <= r.get('at', 0) - r.get('start_at', r.get('at', 0)) <= 660
                  and 0 <= now - r.get('at', 0) <= 1200]
    if candidates:
        row = max(candidates, key=lambda r: r['at'])
        return dict(cpu_average_percent=row['cpu_percent'], cpu_average_idle_percent=100-row['cpu_percent'],
                    cpu_average_steal_percent=row.get('steal_percent'), cpu_average_source='sysstat',
                    cpu_average_busy_percent=row.get('cpu_busy_percent'),
                    cpu_average_window_s=row['at']-row['start_at'], cpu_average_at=row['at'], cpu_history=history)
    time.sleep(1)  # allow probe startup to settle before the measured fallback interval
    steal, idle, _swap = _linux_cpu(interval=5.0, include_iowait=False)
    return dict(cpu_average_percent=100-idle if idle is not None else None,
                cpu_average_idle_percent=idle, cpu_average_steal_percent=steal,
                cpu_average_source='settled sample' if idle is not None else 'unavailable',
                cpu_average_window_s=5, cpu_average_at=time.time(), cpu_history=history)


# Swap paging (pages in + out) at or over this many MiB/s is memory thrash: the one line bin/local-capacity.py
# admission and bin/machine_allocator.py placement both read. A thrashing 24 GiB Mac paged 7-17 MiB/s at 94% swap
# (2026-12-03) while a machine with headroom pages ~0. Swap IN USE is not the signal: swap files persist after
# the squeeze ends. USE method, sustained paging = memory saturation: https://www.brendangregg.com/usemethod.html
SWAP_THRASH_MIB_S = 4

# CPU smoothing: every idle probe (a lease admission, a lease wait retry every 10 s, a placement) appends its
# reading here, and decisions read min(now, EWMA over the last SMOOTH_WINDOW_S). One-second iostat samples on the
# thrashing Mac swung 5-49% idle within seconds, so a single high sample admitted work into a choked host. The
# EWMA (time constant SMOOTH_TAU_S) plus the min means admission needs a SUSTAINED recovery (hysteresis), as the
# Kubernetes HPA stabilization window does for scale-down. Sampling happens only while agent work is asking, so
# no daemon runs (mainstream scrape intervals are 10-15 s: Prometheus/node_exporter, metrics-server).
SMOOTH_WINDOW_S = 120
SMOOTH_TAU_S = 30.0


def samples_path():
    return Path(os.environ.get('AGENT_CPU_SAMPLES') or
                Path(os.environ.get('AGENT_HOME') or Path.home() / '.agents') / 'state' / 'cpu-samples.json')


def smoothed_idle(idle, now=None):
    """Record this idle reading and return min(idle, EWMA of recent readings). Never raises: an unwritable
    state file returns the reading itself."""
    import math
    now = time.time() if now is None else now
    path = samples_path()
    try:
        rows = [r for r in json.loads(path.read_text()) if now - r[0] <= SMOOTH_WINDOW_S]
    except (OSError, ValueError, TypeError, IndexError):
        rows = []
    rows.append([now, idle])
    ewma, last = rows[0][1], rows[0][0]
    for at, value in rows[1:]:
        weight = 1 - math.exp(-max(0.0, at - last) / SMOOTH_TAU_S)
        ewma, last = ewma + weight * (value - ewma), at
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_file.write_text(path, json.dumps(rows[-30:]))
    except OSError:
        return idle
    return round(min(idle, ewma), 1)


def cpu_taken_share(first=None, now=None):
    """0..1: how much of the processor work took since the youngest reading at least a minute old, without what programs at a lower
    nice took: our checks run at 19 and take only what is left over, and the kernel's own time is split between the two alike. The first
    look in 20 minutes compares with `first`, a reading of a moment ago. None off Linux."""
    now, path = time.time() if now is None else now, samples_path().with_name('cpu-times.json')
    try:
        t = _cpu_times()
        times = [t[0], t[1], t[2] + t[5] + t[6], sum(t[:8])]
    except (OSError, ValueError, IndexError):
        return None
    try:
        rows = [r for r in json.loads(path.read_text()) if 0 <= now - r[0] <= 1200 and r[1][3] <= times[3]]
    except (OSError, ValueError, TypeError, IndexError):
        rows = []
    old = [r[1] for r in rows if now - r[0] >= 60]
    if not rows or now - rows[-1][0] >= 10:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_file.write_text(path, json.dumps((rows + [[now, times]])[-30:]))
        except OSError:
            pass
    before = old[-1] if old else first and [first[0], first[1], first[2] + first[5] + first[6], sum(first[:8])]
    if not before or times[3] <= before[3]:
        return None
    user, nice, kernel, total = (b - a for a, b in zip(before, times))
    return round(min(1.0, (user + kernel * user / max(1, user + nice)) / total), 3)


def cpu_turn(cpu=.06, at_most=1.0):
    """0..1: how much of a processor a program that starts now gets here, whoever fills the machine and whether our queue knows of it or not.
    What runs behind it (our lower steps) takes nothing from it. On a Mac neither the load average, which counts waits for the disk, nor the
    idle share says that."""
    began, spent = time.monotonic(), time.thread_time()
    while time.thread_time() - spent < cpu and time.monotonic() - began < at_most:
        pass
    return round(min(1.0, (time.thread_time() - spent) / max(1e-6, time.monotonic() - began)), 2)


def build_jobs(idle, cores=None, dedicated=False):
    """Parallel jobs a build or test runner may use now: half the idle cores, 1 to 4 (xcodebuild -jobs,
    vitest --maxWorkers, Gradle --max-workers). 8 cores at 90% idle -> 4; at 40% -> 2; under 25% -> 1.
    A dedicated box (machine_allocator.py `dedicated`) takes all `cores` given: local-capacity passes the box's cores
    split across its heavy-job cap, so the running heavy jobs together use every core."""
    cores = cores or os.cpu_count() or 1
    if dedicated:
        return cores
    return max(1, min(4, int(cores * max(0.0, idle) / 100.0 / 2 + 0.5)))


IOSTAT = ['/usr/sbin/iostat', '-d', '-C', '-n', '0', '-c', '2', '-w', '1']


def mac_idle_percent(runner=subprocess.run):
    """The one macOS CPU idle reader: iostat's SECOND one-second sample (the first is the since-boot average).
    Raises ValueError naming a fixed class on unexpected output; bin/local-capacity.py passes its bounded
    probe runner and fails closed, load() reads None."""
    result = runner(IOSTAT, capture_output=True, text=True, timeout=5, check=False)
    if result.returncode:
        raise ValueError("iostat exited %d" % result.returncode)
    rows = [line.split() for line in result.stdout.splitlines() if line.strip()]
    if len(rows) != 4 or rows[:2] != [["cpu"], ["us", "sy", "id"]]:
        raise ValueError("iostat CPU header or two-sample output changed")
    import math
    for row in rows[2:]:
        if len(row) != 3:
            raise ValueError("invalid CPU sample")
        values = [float(field) for field in row]
        if any(not math.isfinite(v) or not 0 <= v <= 100 for v in values) or not 99 <= sum(values) <= 101:
            raise ValueError("invalid CPU sample")
    return values[2]


def _mac_cpu():
    """(idle %, swap MiB/s) on macOS, both over the same iostat interval."""
    pages, start = swap_pages(), time.monotonic()
    try:
        idle = mac_idle_percent()
    except (OSError, subprocess.TimeoutExpired, ValueError):
        idle = None
    return idle, swap_rate_mib_s(pages, swap_pages(), time.monotonic() - start)


def upkeep_idle_percent(sample=True):
    """Reuse a raw local CPU reading from the last 30 s. Only upkeep that may wait takes a new
    bounded sample; a zero-wait pass never adds a probe to a prompt. Share it through the existing samples file."""
    import math
    try:
        at, idle = json.loads(samples_path().read_text())[-1]
        if (type(at) in (int, float) and type(idle) in (int, float) and math.isfinite(at) and
                math.isfinite(idle) and 0 <= time.time() - at <= 30 and 0 <= idle <= 100):
            return idle
    except (OSError, ValueError, TypeError, IndexError, KeyError):
        pass
    return smoothed_idle(mac_idle_percent()) if sample else None


def step_aside(what, seconds=3600):
    """Our own upkeep on the Mac he works at: it waits while his share is short (machine_allocator.share_short), `seconds` at the longest,
    or its measured CPU is full, then runs in the background class, for the processor and the disk. Nothing on another system. Returns whether his share is
    free now. The wait is in this program, so it ends with it."""
    if platform.system() != 'Darwin' or os.environ.get('AGENT_STEP_ASIDE') == 'off':
        return True
    import machine_allocator
    until, told = time.monotonic() + seconds, False
    his = machine_allocator.his_mac()
    while True:
        why = machine_allocator.share_short()
        if not why and his:
            try:
                # One local one-second sample, bounded to five seconds. No fleet/account probe or
                # nested capacity command, and no credit for CPU that background work really uses.
                idle = upkeep_idle_percent(sample=until - time.monotonic() >= 5)
                cores = os.cpu_count() or 1
                if idle is not None:
                    why = machine_allocator.processor_full(cores, cores * (100 - idle) / 100, his=True)
            except (OSError, subprocess.SubprocessError, ValueError):
                pass  # an unavailable CPU reading adds no wait; the memory brake above still holds
        left = until - time.monotonic()
        if not why or left <= 0:
            break
        if not told:
            print('%s waits: %s; up to %d min' % (what, why, round(seconds / 60)), file=sys.stderr, flush=True)
        told = True
        time.sleep(min(30, left))
    background(0)
    return not why


def background(pid, on=True):
    """Put a program of ours (0: this one) into macOS's background class or take it out: the processor and the disk serve all others first."""
    try:
        os.setpriority(4, pid, 0x1000 if on else 0)  # PRIO_DARWIN_PROCESS, PRIO_DARWIN_BG: setpriority(2)
    except OSError:
        pass  # it ended meanwhile


CLAMP = '/usr/sbin/taskpolicy'


def apart(argv):
    """argv for a program that nobody waits for. On a Mac it and all it starts run in the utility class, so what he does goes before them.
    Not background(): under a load of 90 a loop of 1 s took 6 s in that class (31 Dec 2026), and the config suite starved in it before.
    Elsewhere: argv as it is."""
    return [CLAMP, '-c', 'utility', *argv] if sys.platform == 'darwin' and os.path.exists(CLAMP) else list(argv)


def lower():
    """This thread joins the utility class, for what a program still does after it has answered. What it starts is not lowered with it, so a
    reader of messages that it starts stays as quick as before."""
    if sys.platform == 'darwin':
        import ctypes
        ctypes.CDLL(None).pthread_set_qos_class_self_np(0x11, 0)  # QOS_CLASS_UTILITY, <sys/qos.h>

def _psi_10(resource, line=0):
    """Linux pressure stall information: % of the last 10 s at least one task waited on `resource` (cpu or memory),
    or with line 1 every task at once ("full"). https://docs.kernel.org/accounting/psi.html. None where PSI is absent (macOS)."""
    try:
        line = Path('/proc/pressure/%s' % resource).read_text().splitlines()[line]
        return float(dict(kv.split('=') for kv in line.split()[1:])['avg10'])
    except (OSError, IndexError, KeyError, ValueError):
        return None


def managed_agent_count(terminals):
    """Local live native Herdr agents; executable names may be version numbers."""
    return len({t['address'] for t in terminals if isinstance(t, dict) and t.get('address') and '/' not in t['address']
                and t.get('state', 'live') == 'live' and t.get('agent') in ('claude-code', 'codex')})


def _agent_count():
    try:
        import herdr
        result = herdr.run_process(['hc', 'ls', '--json'], capture_output=True, text=True, timeout=3)
        data = json.loads(result.stdout) if result.returncode == 0 else {}
        if isinstance(data, dict) and isinstance(data.get('terminals'), list):
            return managed_agent_count(data['terminals'])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return _native_agent_count()  # unmanaged/native-name lower bound when Herdr cannot be read


def _native_agent_count():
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


def memory_capacity(info=None):
    """Linux memory admission inputs shared by placement and heavy-step admission.

    None is unmeasured. The _meminfo reader exposes fixed SwapTotal/SwapFree in bytes; no swap
    means zero total and must never be treated as full swap.
    """
    if info is None and platform.system() == 'Darwin':
        return mac_memory_capacity()
    info = _meminfo() if info is None and Path('/proc/meminfo').exists() else (info or {})
    return {'mem_available_gib': _gib(info.get('MemAvailable')),
            'ram_gib': _gib(info.get('MemTotal')),
            'swap_total_gib': info.get('SwapTotal', 0) / 1024 ** 3 if info else None,
            'swap_free_gib': info.get('SwapFree', 0) / 1024 ** 3 if info else None,
            'psi_memory_some10': _psi_10('memory'), 'psi_memory_full10': _psi_10('memory', 1)}


def mac_memory_capacity():
    """Bounded query-only reads. Reclaimable pages exclude purgeable to avoid double counting."""
    import re
    def read(command):
        try:
            p = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False)
            return p.stdout.strip() if p.returncode == 0 else ''
        except (OSError, subprocess.TimeoutExpired):
            return ''
    vm = read(['/usr/bin/vm_stat'])
    page = re.search(r'page size of (\d+) bytes', vm)
    counts = dict(re.findall(r'^Pages (free|inactive|speculative):\s+(\d+)\.', vm, re.M))
    available = sum(int(n) for n in counts.values()) * int(page[1]) / 1024 ** 3 if page and counts else None
    swap = read(['/usr/sbin/sysctl', '-n', 'vm.swapusage'])
    values = {k: float(v) / 1024 for k, v in re.findall(r'(total|used|free) = ([0-9.]+)M', swap)}
    pressure = read(['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level'])
    ram = read(['/usr/sbin/sysctl', '-n', 'hw.memsize'])
    moved = None
    if pressure.isdigit() and int(pressure) >= 2:  # the level can stay up long after a squeeze; swap that moves now says it lasts
        pages, start = swap_pages(), time.monotonic()
        time.sleep(1)
        moved = swap_rate_mib_s(pages, swap_pages(), time.monotonic() - start)
    return {'mem_available_gib': available, 'ram_gib': int(ram) / 1024 ** 3 if ram.isdigit() else None,
            'swap_total_gib': values.get('total'), 'swap_free_gib': values.get('free'),
            'memory_pressure_level': int(pressure) if pressure.isdigit() else None, 'swap_io_mib_s': moved,
            'psi_memory_some10': None}


def _account_key():
    try:
        import quota_resume
        return quota_resume.login_key('')
    except Exception:
        return {}


def _account_windows(identity=None):
    """This machine's own usage windows per agent ({'claude': {window: {pct, resets_at}}, 'codex': ...}): the figures
    its sessions reported last, no login and no request. Each machine may be signed in to a different account."""
    try:
        import quota_resume
        identity = quota_resume.login_key('') if identity is None else identity
        reading = quota_resume.read_json(quota_resume.reading_file(''), {}) or {}
        return {'claude': quota_resume.signed_in_windows(reading, identity.get('account') or '', identity),
                'codex': quota_resume.codex_windows()}  # both the windows and their name use this exact captured key
    except Exception:  # noqa: BLE001 - an unreadable meter never costs the load reading
        return {}


def _quota_placement(identity=None):
    """Only existing local metadata, never a native meter request on the placement path."""
    try:
        import quota_resume
        import subscription_balance
        identity = quota_resume.login_key('') if identity is None else identity
        return {'quota_plans': subscription_balance.placement_snapshot(identity),
                'account_logins': {'claude': identity}}
    except Exception:
        return {}  # missing metadata leaves ordinary placement and the session soft stop intact


def _account_probe():
    identity = _account_key()
    return {'accounts': _account_windows(identity), 'account_logins': {'claude': identity},
            **_quota_placement(identity)}


def _heavy_steps():
    """What this machine's own heavy steps took and waited (bin/finish_time.py); {} never stops a load reading."""
    try:
        import finish_time
        return finish_time.summary()
    except Exception:  # noqa: BLE001 - a missing estimate only means the model decides
        return {}


def provider_file(name):
    """bin/provider_<name>.py, what a machine of that provider knows about itself, or None."""
    path = Path(__file__).resolve().with_name('provider_%s.py' % (name if str(name).isalnum() else ''))
    return path if path.exists() else None


def room(history=None):
    """This machine's own answer about room for work, from the module of its provider: {} without one, `error` without an answer. It never stops a load reading."""
    if os.environ.get('AGENT_MACHINE_REGISTRY'):
        return {}  # another registry, as in a test: never this machine's real limits
    try:
        import importlib
        import machine_allocator
        me = next((m for m in machine_allocator.read_registry().get('machines', []) if m.get('local')), {})
        if not provider_file(me.get('provider')):
            return {}
        if history is None:
            from machine_status import native_history
            history = native_history(time.time(), None, cpu_only=True)
        said = importlib.import_module(provider_file(me['provider']).stem).room(history, time.time())
        return said if 'share' in said else dict(said, error='no reading of the last hour')
    except (Exception, SystemExit) as error:  # noqa: BLE001 - an unread answer is what we had before
        return {'error': type(error).__name__}


def load():
    """Live load, read at assignment time. Null means "not measured on this OS", never zero."""
    fixture = os.environ.get('AGENT_HOST_LOAD_FIXTURE')
    if fixture:
        return json.loads(Path(fixture).read_text())
    cores = os.cpu_count() or 1
    linux = Path('/proc/stat').exists()
    ram_sampled_at = time.time()
    info = _meminfo() if linux else {}
    memory = memory_capacity(info if linux else None)
    avg = os.getloadavg()
    try:
        first = _cpu_times() if linux else None
    except (OSError, ValueError):
        first = None
    steal, idle, swap_rate = _linux_cpu() if linux else ((None,) + _mac_cpu())
    raw_idle = idle
    raw_steal = steal
    average = linux_cpu_average() if linux else {}
    if linux:
        steal = average['cpu_average_steal_percent']  # sustained provider contention uses the sampled interval
    idle = smoothed_idle(idle) if idle is not None else None
    result = {'load_per_core': avg[0] / cores, 'load5_per_core': avg[1] / cores,
            'load15_per_core': avg[2] / cores,
            **memory, 'ram_sampled_at': ram_sampled_at,
            'steal_percent': steal, 'cpu_instant_steal_percent': raw_steal,
            'cpu_idle_percent': idle,
            'psi_cpu_some10': _psi_10('cpu'),
            'cpu_taken_share': cpu_taken_share(first) if linux else None, 'cpu_turn': None if linux else cpu_turn(),
            'swap_used_percent': _swap_used_percent(info),
            'swap_io_mib_s': swap_rate,
            'agents': _agent_count(), 'cores': cores, 'heavy': _heavy_steps(), **_account_probe()}
    history = average.pop('cpu_history', None)
    result.update(average)
    result['cpu_instant_percent'] = 100 - raw_idle if raw_idle is not None else None
    result['cpu_busy_percent'] = max(0.0, 100 - raw_idle - (raw_steal or 0)) if raw_idle is not None else None
    if linux:
        result['room'] = room(history)
    return result


def main(argv):
    if argv[:1] == ['--json']:
        print(json.dumps(probe(), sort_keys=True))
        return 0
    if argv[:1] == ['--audit-json']:
        print(json.dumps(audit(), sort_keys=True))
        return 0
    if argv[:1] == ['--load-json']:
        import rules_reread  # this machine's agents on an older config travel with its live reading
        print(json.dumps(dict(load(), rules=rules_reread.behind()), sort_keys=True))
        return 0
    if argv == ['room']:
        import machine_allocator
        said = room()
        no = machine_allocator.turns_away({'room': said})
        print('no, ' + no if no else ', '.join(filter(None, ('yes', said.get('text')))))
        return 1 if no else 0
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
