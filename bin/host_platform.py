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


def main(argv):
    if argv[:1] == ['--json']:
        print(json.dumps(probe(), sort_keys=True))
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
