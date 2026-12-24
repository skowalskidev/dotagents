#!/usr/bin/env python3
# mainstream: {"capability": "native-reach-from-the-diff", "option": "Git", "selected": "Git", "adoption": {"kind": "official", "value": "Git project", "source": "https://git-scm.com/docs/git-diff"}, "maintenance": {"at": "2026-12-24", "source": "https://git-scm.com/docs/git-diff", "event": "Maintainer documentation of git diff opened"}, "decision": {"kind": "extend"}}
"""Does this change need the iPhone simulator? Read from the changed files alone, no model's opinion.

  native_reach.py [--base REV] [--root DIR]

Prints one line: `native: not reached, <why>` (test it in the phone-size browser) or `native: reached, <part>: <file>` for every
part a browser cannot show. Exit 0 with an answer, 2 when the change cannot be read. The rule it serves:
references/testing-strategy.md § Native simulator suites. 24 Dec 2026: every web change of a project with an iPhone app went
through the simulator, because the app shows the web pages; simulator beside suites held the Mac over 5 load units per core in
68% of the minutes.
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

APP_DIRS = ('ios', 'android')
APP_FILE = re.compile(r'\.(?:swift|m|mm|kt|java|xib|storyboard|xcconfig|entitlements|pbxproj|xcscheme|plist|gradle|gradle\.kts)$|'
                      r'(?:^|/)(?:Podfile|Package\.swift|Package\.resolved|AndroidManifest\.xml|capacitor\.config\.\w+|'
                      r'apple-app-site-association|assetlinks\.json)$')
NO_SCREEN = re.compile(r'\.(?:md|mdx|txt|snap|gitignore)$|(?:^|/)(?:docs?|__tests__|__mocks__|tests?|e2e|fixtures?|\.github)/|(?:\.|_)(?:test|spec|stories)\.\w+$')
SCREEN = re.compile(r'\.(?:tsx?|jsx?|mjs|cjs|vue|svelte|html?|css|scss|astro)$')
# What a changed line says when it touches a part that only the phone shows.
PARTS = (
    ('the bridge between page and app', r'webkit\.messageHandlers|ReactNativeWebView|\bCapacitor\b|WKScriptMessage|AndroidBridge|nativeBridge|postMessageToNative'),
    ('keyboard and safe area', r'safe-area-inset|visualViewport|interactive-widget|virtualKeyboard|enterkeyhint|enterKeyHint|viewport-fit'),
    ('scroll and back gesture', r'overscroll-behavior|overscrollBehavior|touch-action|touchAction|ontouchmove|onTouchMove|[\'"]touchmove[\'"]|-webkit-overflow-scrolling'),
    ("Apple's purchase and pay sheet", r'StoreKit|ApplePaySession|\bapplePay\b|apple_pay|PaymentRequest\b|in-app purchase|RevenueCat|Purchases\.'),
    ('push, widget, deep link, camera and share', r'PushManager|pushManager|Notification\.requestPermission|apns|navigator\.share|getUserMedia|capture=|itms-apps|universal link'),
    ('video and sound', r'<video\b|<audio\b|HTML(?:Video|Audio|Media)Element|new Audio\(|playsInline|playsinline|MediaRecorder|AudioContext|\.m3u8|hls\.js'),
)
PARTS = tuple((name, re.compile(rule)) for name, rule in PARTS)


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, errors='replace', timeout=60, check=True).stdout


def base_of(root, base=None):
    if not base:
        try:
            base = git(root, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD').strip()
        except subprocess.CalledProcessError:
            base = 'origin/main'
    return git(root, 'merge-base', 'HEAD', base).strip()


def changed_lines(root, base):
    """{file: [its added and removed lines]}, uncommitted and new files included."""
    out, name = {}, None
    for line in git(root, 'diff', '--no-ext-diff', '--no-renames', '--unified=0', base).splitlines():
        if line.startswith('diff --git '):
            name = line.rsplit(' b/', 1)[-1]
            out[name] = []
        elif name and line[:1] in '+-' and not line.startswith(('+++ ', '--- ')):
            out[name].append(line[1:])
    for name in filter(None, git(root, 'ls-files', '--others', '--exclude-standard', '-z').split('\0')):
        path = Path(root) / name
        out[name] = path.read_text(errors='replace').splitlines() if SCREEN.search(name) and path.is_file() else []
    return out


def reach(changes, has_app=True):
    """[(part, file)] of what only the phone shows; empty for a change that a browser covers."""
    if not has_app:
        return []
    found = []
    for name, lines in sorted(changes.items()):
        if NO_SCREEN.search(name):
            continue
        if name.split('/')[0] in APP_DIRS or APP_FILE.search(name):
            found.append(("the app's own code or settings", name))
        elif SCREEN.search(name):
            found += [(part, name) for part, rule in PARTS if any(rule.search(line) for line in lines)]
    return found


def answer(root, base=None):
    root = Path(git(root, 'rev-parse', '--show-toplevel').strip())
    has_app = any((root / d).is_dir() for d in APP_DIRS) or bool(git(root, 'ls-files', '--', '*.xcodeproj/*', '*capacitor.config.*').strip())
    changes = changed_lines(root, base_of(root, base))
    found = reach(changes, has_app)
    if found:
        parts = {}
        for part, name in found:
            parts.setdefault(part, []).append(name)
        return 'native: reached, ' + '; '.join('%s: %s%s' % (part, ', '.join(names[:3]), ' and %d more' % (len(names) - 3) if len(names) > 3 else '')
                                               for part, names in parts.items())
    if not has_app:
        return 'native: not reached, this project has no phone app'
    return ("native: not reached, none of the %d changed files touches the app's own code or a part only a phone shows; "
            'test the pages in the phone-size browser' % len(changes))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--base')
    parser.add_argument('--root', default='.')
    args = parser.parse_args(argv)
    try:
        print(answer(args.root, args.base))
        return 0
    except (OSError, subprocess.SubprocessError) as why:
        print('native: unknown, the change cannot be read (%s)' % type(why).__name__, file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
