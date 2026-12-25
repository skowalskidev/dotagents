#!/usr/bin/env python3
"""Share an existing Next dev + API stack in this orchestrator turn. No worker relay.

`open` puts the current scenario of a running walk on Simon's phone: `phone_preview.py open --help`."""
from __future__ import annotations

import argparse
import importlib
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import supervisor
import atomic_file
import scenario_preconditions

HOME = Path(__file__).resolve().parents[1]


def used_ports(config):
    ports = {int(p) for p in (config.get('TCP') or {})}
    for key in ('Web', 'AllowFunnel'):
        ports.update(int(k.rsplit(':', 1)[1]) for k in (config.get(key) or {}) if ':' in k)
    return ports


class Preview:
    def __init__(self, args):
        self.args = args
        self.started = time.monotonic()
        self.deadline = self.started + 110
        self.registry = str(HOME / 'bin' / 'port-registry.sh')
        self.claimed, self.served = [], []
        self.process = None
        self.old_stopped = False
        self.targets = {}

    def run(self, command, *, check=True):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError('phone preview exceeded its 110-second setup budget')
        result = subprocess.run(command, cwd=self.args.web_cwd, text=True, capture_output=True,
                                timeout=min(20, remaining), stdin=subprocess.DEVNULL)
        if check and result.returncode:
            raise RuntimeError(f'{Path(command[0]).name} failed; check the existing route or dev-server log')
        return result

    def config(self):
        return json.loads(self.run(['tailscale', 'serve', 'status', '--json']).stdout or '{}')

    def fetch(self, url):
        self.run(['curl', '--fail', '--silent', '--show-error', '--output', os.devnull,
                  '--max-time', '8', url])

    def listeners(self, port):
        text = self.run(['lsof', '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-Fpn']).stdout
        rows = supervisor.parse_lsof(text)
        if not rows or any(not (name.startswith('127.0.0.1:') or name.startswith('[::1]:')) for name in rows):
            raise RuntimeError(f'port {port} must already listen on loopback only')
        return {pid for pids in rows.values() for pid in pids}

    def birth(self, pid):
        return importlib.import_module('session-reaper').process_birth(pid)

    def cwd(self, pid):
        text = self.run(['lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fn']).stdout
        paths = [line[1:] for line in text.splitlines() if line.startswith('n')]
        return Path(paths[0]).resolve() if len(paths) == 1 else None

    def owned_next(self, web, api):
        table = supervisor.ps_table()
        pid = self.args.next_pid
        family = {pid} | {p['pid'] for p in supervisor.descendants(table, pid)}
        name = (table.get(pid) or {}).get('name', '').lower()
        dev = 'next' in name and 'dev' in name
        if not dev and name == 'node':
            # The Next CLI parent normally retains Node's process name. Its server child's
            # framework-owned development lock proves dev mode without inspecting argv/env.
            lock = getattr(self.args, 'dev_lock', None) or self.args.web_cwd / '.next' / 'dev' / 'lock'
            try:
                child = int(json.loads(Path(lock).read_text())['pid'])
                dev = child in family and (child == pid or (table.get(child) or {}).get('ppid') == pid)
            except (OSError, ValueError, KeyError, TypeError):
                dev = False
        if (not pid or not web <= family or api & family or self.cwd(pid) != self.args.web_cwd.resolve()
                or not dev):
            raise RuntimeError('--next-pid must name this workspace Next dev parent, excluding the API')
        stamp = self.birth(pid)
        uid = self.run(['ps', '-p', str(pid), '-o', 'uid=']).stdout.strip()
        if not stamp or uid != str(os.getuid()):
            raise RuntimeError('cannot establish the Next process birth; nothing restarted')
        return pid, stamp

    def claim_ports(self, config, claims):
        occupied = used_ports(config) | set(claims)
        for port in range(10000, 10100):
            if port in occupied or port in (self.args.web_port, self.args.api_port):
                continue
            result = self.run([self.registry, 'claim', str(port), '--for', 'phone preview'], check=False)
            if result.returncode == 0:
                self.claimed.append(port)
                if len(self.claimed) == 2:
                    return self.claimed
        raise RuntimeError('no pair of unused tailnet ports available')

    def serve(self, port, backend, host):
        if port in used_ports(self.config()):
            raise RuntimeError('selected Serve port changed before setup; preserving the existing route')
        self.served.append(port)
        self.targets[port] = f'http://127.0.0.1:{backend}'
        self.save(phase='preparing')
        result = self.run(['tailscale', 'serve', '--bg', f'--https={port}', f'http://127.0.0.1:{backend}'])
        urls = re.findall(r'https://[a-zA-Z0-9.-]+(?::\d+)?', result.stdout)
        url = f'https://{host}:{port}'
        if url not in urls:
            raise RuntimeError('Serve did not confirm the expected node hostname and port')
        return url

    def save(self, **extra):
        state = dict(host=self.host, ports=list(self.served), claimed=list(self.claimed),
                     targets=dict(self.targets), web_cwd=str(self.args.web_cwd),
                     next_pid=self.process.pid if self.process else self.args.next_pid, log=str(self.args.log),
                     stack={key: str(value) if isinstance(value, Path) else value for key, value in vars(self.args).items()
                            if key in ('web_port', 'api_port', 'api_env', 'restore_api_url', 'api_health', 'api_prefix', 'dev_lock')},
                     **extra)
        atomic_file.write_text(self.args.state, json.dumps(state, indent=2) + '\n', mode=0o600)

    def next_binary(self):
        binary = next((parent / 'node_modules' / '.bin' / 'next' for parent in
                       [self.args.web_cwd, *self.args.web_cwd.parents]
                       if (parent / 'node_modules' / '.bin' / 'next').is_file()), None)
        if binary is None:
            raise RuntimeError('local Next executable is missing; no dependency is installed')
        return binary

    def start_next(self, api_url):
        env = dict(os.environ, NODE_ENV='development')
        env[self.args.api_env] = api_url
        self.args.log.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.args.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'ab') as log:
            self.process = subprocess.Popen([str(self.next_binary()), 'dev', '--hostname', '127.0.0.1',
                                            '--port', str(self.args.web_port)], cwd=self.args.web_cwd,
                                            env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                            start_new_session=True)

    def restart(self, pid, stamp, api_url):
        if self.birth(pid) != stamp:
            raise RuntimeError('Next PID changed before restart; nothing signalled')
        os.kill(pid, signal.SIGTERM)
        end = min(self.deadline, time.monotonic() + 12)
        while self.birth(pid) == stamp:
            if time.monotonic() >= end:
                raise RuntimeError('Next did not stop within 12 seconds; API was not signalled')
            time.sleep(.2)
        self.old_stopped = True
        self.start_next(api_url)
        self.run([self.registry, 'claim', str(self.args.web_port), '--for', 'Next dev phone preview'])

    def cleanup_shares(self):
        # Never reset a node or touch somebody else's routes.
        removed, errors = set(), []
        for port in reversed(self.served):
            config = self.config()
            key = f'{self.host}:{port}'
            handlers = ((config.get('Web') or {}).get(key) or {}).get('Handlers') or {}
            if str(port) not in (config.get('TCP') or {}) and not handlers:
                removed.add(port)
                continue
            if handlers != {'/': {'Proxy': self.targets[port]}}:
                errors.append(f'route {port} changed ownership; preserving it for review')
                continue
            self.run(['tailscale', 'serve', f'--https={port}', 'off'])
            result = self.run(['curl', '--fail', '--silent', '--output', os.devnull, '--max-time', '3',
                               f'https://{self.host}:{port}/'], check=False)
            if result.returncode == 0:
                errors.append(f'route {port} still responds after teardown; retain its claim')
            else:
                removed.add(port)
        for port in self.claimed:
            if port not in self.served or port in removed:
                self.run([self.registry, 'release', str(port)])
        if errors:
            raise RuntimeError('; '.join(errors))

    def prepare(self):
        a = self.args
        if not re.fullmatch(r'NEXT_PUBLIC_[A-Z0-9_]+', a.api_env):
            raise ValueError('--api-env must be the existing public Next API URL variable')
        identity = self.run([self.registry, 'whoami']).stdout
        owner = re.search(r'^session:\s*(.+)$', identity, re.M)
        rows = [line.split('\t') for line in self.run([self.registry, 'list', '--tsv']).stdout.splitlines()]
        claims = {int(r[0]): r for r in rows if len(r) >= 6 and r[0].isdigit()}
        for port in (a.web_port, a.api_port):
            row = claims.get(port)
            if (not owner or not row or row[1] != owner.group(1).strip()
                    or not a.web_cwd.resolve().is_relative_to(Path(row[2]).resolve())):
                raise RuntimeError(f'port {port} is not claimed by this workspace; no server touched')
        web, api = self.listeners(a.web_port), self.listeners(a.api_port)
        self.next_binary()  # fail before stopping a working server
        node = json.loads(self.run(['tailscale', 'status', '--json']).stdout)
        host = ((node.get('Self') or {}).get('DNSName') or '').rstrip('.')
        if node.get('BackendState') != 'Running' or not re.fullmatch(r'[a-zA-Z0-9.-]+\.ts\.net', host):
            raise RuntimeError('the resolved Tailscale route is not running with a verified HTTPS hostname')
        self.host = host
        if a.state.exists():
            old = json.loads(a.state.read_text())
            if old.get('phase') == 'ready' and old.get('host') == host and old.get('web_cwd') == str(a.web_cwd):
                config = self.config()
                for port in old['ports']:
                    handlers = ((config.get('Web') or {}).get(f'{host}:{port}') or {}).get('Handlers') or {}
                    if (handlers != {'/': {'Proxy': old['targets'][str(port)]}}
                            or (config.get('AllowFunnel') or {}).get(f'{host}:{port}')):
                        raise RuntimeError('recorded preview route changed; preserve it for review')
                a.next_pid = int(old['next_pid'])
                self.owned_next(web, api)
                self.fetch(old['url'])
                self.fetch(old['api'] + a.api_health)
                return dict(old, reused=True, elapsed_s=round(time.monotonic() - self.started, 2))
            raise RuntimeError('a recorded preview needs its own --stop first; no server restarted')
        pid, stamp = self.owned_next(web, api)
        # Next owns the origin matcher; this reads config but prints no environment values.
        js = "const c=await import('next/dist/server/config.js');const k=await import('next/constants.js');" \
             "const m=await import('next/dist/server/app-render/csrf-protection.js');" \
             "const x=await(c.default.default||c.default)(k.PHASE_DEVELOPMENT_SERVER,process.cwd());" \
             "process.exit(m.isCsrfOriginAllowed(process.argv[1],x.allowedDevOrigins||[])?0:2)"
        self.run(['node', '--input-type=module', '-e', js, host])
        self.fetch(f'http://127.0.0.1:{a.api_port}{a.api_health}')
        self.fetch(f'http://127.0.0.1:{a.web_port}/')
        try:
            self.claim_ports(self.config(), claims)
            self.save(phase='preparing')
            api_url = self.serve(self.claimed[1], a.api_port, host)
            web_url = self.serve(self.claimed[0], a.web_port, host)
            self.restart(pid, stamp, api_url + a.api_prefix)
            while True:
                if self.process.poll() is not None:
                    raise RuntimeError('Next exited during restart; inspect the private log')
                try:
                    self.fetch(web_url + '/')
                    break
                except RuntimeError:
                    if self.deadline - time.monotonic() < 10:
                        raise
                    time.sleep(.3)
            self.fetch(api_url + a.api_health)
            config = self.config()
            if any(config.get('AllowFunnel', {}).get(f'{host}:{port}') for port in self.served):
                raise RuntimeError('a selected route is public; removing this preview')
            result = dict(url=web_url + '/?v=' + str(int(time.time())), api=api_url,
                          elapsed_s=round(time.monotonic() - self.started, 2), phone_login='not yet verified')
            result['teardown'] = shlex.join([sys.executable, str(Path(__file__).resolve()), '--stop', '--state', str(a.state)])
            self.save(phase='ready', **result)
            return json.loads(a.state.read_text())
        except Exception:
            self.deadline = time.monotonic() + 20
            try:
                self.cleanup_shares()
            finally:
                if self.old_stopped:
                    if self.process and self.process.poll() is None:
                        self.process.terminate()
                        self.process.wait(timeout=8)
                    self.start_next(a.restore_api_url)
                    self.run([self.registry, 'claim', str(a.web_port), '--for', 'restored Next dev'])
                self.save(phase='failed')
            raise

    def stop(self, state):
        """Remove only this share and restore the existing local API URL in owned Next dev."""
        self.host, self.served = state['host'], state['ports']
        self.targets = {int(k): v for k, v in state['targets'].items()}
        self.claimed = state.get('claimed', state['ports'])
        self.args.next_pid = int(state['next_pid'])
        pid, stamp = self.owned_next(self.listeners(self.args.web_port), self.listeners(self.args.api_port))
        self.cleanup_shares()
        self.restart(pid, stamp, self.args.restore_api_url)
        while True:
            if self.process.poll() is not None:
                raise RuntimeError('restored Next exited; inspect the private log')
            try:
                self.fetch(f'http://127.0.0.1:{self.args.web_port}/')
                break
            except RuntimeError:
                if self.deadline - time.monotonic() < 10:
                    raise
                time.sleep(.3)
        self.args.state.unlink()


# ---- open: the scenario on the phone itself ----
OPEN_HELP = """Open the current scenario on Simon's phone and check that the part that counts is on screen.

Needs a running walk (scenario_preconditions.py begin-walk). The scenario's row in its table says what is under test:
  "phone": {"server": "<test address>", "app": "<bundle id or package, only for a native app>"}
A web page opens server + the step's route in the phone's own browser; a native app opens at the step's route when that
is a link, else at its start. The command opens, takes a picture and reads it. It has no tap, typing, unlock or setting.
Exit 0: shown, the `Say:` line is the one for Simon. 1: refused. 3: the `Ask:` line is his. 4: not proven on screen."""
BROWSER = {'ios': 'com.apple.mobilesafari', 'android': 'com.android.chrome'}
PHONE_OWN = ('com.apple.', 'com.android.', 'com.google.android.')  # Settings, Messages, the stores: never under test
WALK_LIVE_MIN = 60  # every handed step rewrites the walk's record, so an older one is a test nobody is doing now
SHOW_SECONDS = 20  # a cold page load on a dev server; the picture is taken again until then
REFUSED, ASK, UNPROVEN = 1, 3, 4
# macOS reads the words in the picture with its own Vision framework; nothing to install, nothing leaves the Mac.
READ_PICTURE = """ObjC.import('Vision');
function run(argv) {
  const request = $.VNRecognizeTextRequest.alloc.init;
  request.automaticallyDetectsLanguage = true;
  const picture = $.NSURL.fileURLWithPath(argv[0]);
  const handler = $.VNImageRequestHandler.alloc.initWithURLOptions(picture, $.NSDictionary.dictionary);
  if (!handler.performRequestsError($.NSArray.arrayWithObject(request), null)) throw new Error('not read');
  const lines = [];
  for (let i = 0; i < request.results.count; i++)
    lines.push(request.results.objectAtIndex(i).topCandidates(1).objectAtIndex(0).string.js);
  return lines.join('\\n');
}"""


class Stop(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


def test_address(host):
    """True for a host only this machine, its private network or the tailnet can reach; any public host may be production."""
    host = (host or '').rstrip('.').lower()
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip in ipaddress.ip_network('100.64.0.0/10')  # the tailnet's own range
    except (ValueError, TypeError):
        return bool(host) and ('.' not in host or host.endswith(('.ts.net', '.local', '.localhost')))


def web_addresses(text):
    """Every web address in a link, one wrapped inside another link's query included."""
    found = set()
    for _ in range(4):
        found.update(re.findall(r'(?=(https?://[^\s"\'<>]+))', text, re.I))
        text = urllib.parse.unquote(text)
    return found


def origin(url):
    parts = urllib.parse.urlsplit(url)
    return parts.scheme.lower(), parts.hostname, parts.port


def scenario_target(args, now=None):
    """(app, link or None) of the walk running in this session, or Stop. Reads files only; no phone is touched."""
    context = scenario_preconditions.walk_context_path(Path.cwd(), args.session_id)
    try:
        age = (time.time() if now is None else now) - context.stat().st_mtime
        walk = json.loads(context.read_text())
        if walk['session_id'] != args.session_id:
            raise ValueError('another session')
        row = json.loads(Path(walk['table']).read_text())[walk['scenario']]
    except (OSError, ValueError, KeyError, TypeError):
        raise Stop(REFUSED, 'no test is running in this session; scenario_preconditions.py begin-walk starts one') from None
    if age > WALK_LIVE_MIN * 60:
        raise Stop(REFUSED, f'no step of this test in the last {WALK_LIVE_MIN} minutes; begin the walk again once he is testing')
    try:
        phone, route = row['phone'], row['steps'][args.step]['route']
        server, app = phone['server'], phone.get('app') or BROWSER[args.platform]
        if not all(isinstance(value, str) for value in (route, server, app)):
            raise TypeError('text expected')
    except (KeyError, TypeError, AttributeError):
        raise Stop(REFUSED, 'the scenario needs this step\'s route and "phone": {"server": ...} in its table') from None
    if args.app and args.app != app:
        raise Stop(REFUSED, 'that is another app than the one under test')
    web = app == BROWSER[args.platform]
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', app) or (not web and app.startswith(PHONE_OWN)):
        raise Stop(REFUSED, 'one of the phone\'s own apps is never the app under test')
    link = args.url or (server.rstrip('/') + '/' + route.lstrip('/') if web else route if '://' in route else None)
    try:
        inside = [server] + sorted(web_addresses(link or ''))
        if origin(server)[0] not in ('http', 'https') or not all(test_address(origin(url)[1]) for url in inside):
            raise Stop(REFUSED, 'a public address may be production; open only a test server on this network or the tailnet')
        if web and origin(link) != origin(server):
            raise Stop(REFUSED, 'the page is not on the server under test')
    except ValueError:
        raise Stop(REFUSED, 'the address cannot be read') from None
    return app, link


class Phone:
    """The platform owner's own tools: Apple's devicectl, Android's adb."""
    def __init__(self, platform, device):
        self.ios, self.device = platform == 'ios', device

    def call(self, command):
        try:
            result = subprocess.run(command, capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
        except FileNotFoundError:
            raise Stop(UNPROVEN, f'{command[0]} is not installed on this machine') from None
        except subprocess.TimeoutExpired:
            raise Stop(ASK, 'Ask: I cannot reach your phone. Is it unlocked and connected?') from None
        text = (result.stdout + result.stderr).decode(errors='replace')
        if result.returncode:
            if re.search(r'\blocked\b|\bunlocked\b', text, re.I):
                self.ask_unlock()
            if re.search(r'not found|no devices|offline|unauthorized|unavailable|not connected', text, re.I):
                raise Stop(ASK, 'Ask: I cannot reach your phone. Is it unlocked and connected?')
            reason = (text.strip().splitlines() or ['no reason given'])[0].replace(self.device, '<phone>')
            raise Stop(UNPROVEN, f'{command[0]} failed: {reason[:200]}')
        return result.stdout

    def tool(self, *args):
        if self.ios:
            return self.call(['xcrun', 'devicectl', 'device', *args[:2], '--device', self.device, *args[2:]])
        return self.call(['adb', '-s', self.device, *args])

    @staticmethod
    def ask_unlock():
        raise Stop(ASK, 'Ask: Your phone is locked. Please unlock it and say go.')

    def android_front(self):
        """The package in front; asks him when the screen is locked or cannot be read."""
        text = self.tool('shell', 'dumpsys activity activities').decode(errors='replace')
        shown = re.findall(r'KeyguardShowing=(true|false)', text)
        front = re.search(r'ResumedActivity[:=].*?\bu\d+ ([\w.]+)/', text)
        if 'true' in shown:
            self.ask_unlock()
        if not shown or not front:
            raise Stop(ASK, 'Ask: Is your phone unlocked and free for the test?')
        return front[1]

    def ready(self, app):
        """Ask him when the phone is locked or, where the system tells, in use for something else."""
        if self.ios:
            # iOS names no app in front, and refuses a launch on a locked phone by itself (call() reads that).
            try:
                state = json.loads(self.tool('info', 'lockState', '--quiet', '--json-output', '-'))['result']
            except (ValueError, KeyError, TypeError):
                return
            except Stop as stop:
                if stop.code == ASK:
                    raise
                return  # an Xcode without this command
            if isinstance(state, dict) and state.get('passcodeRequired') is True:
                self.ask_unlock()
            return
        front = self.android_front()
        home = self.tool('shell', 'cmd package resolve-activity --brief -a android.intent.action.MAIN '
                                  '-c android.intent.category.HOME').decode(errors='replace').split()
        if front != app and not (home and home[-1].startswith(front + '/')):
            raise Stop(ASK, 'Ask: Your phone is showing another app. May I open the test on it now?')

    def open(self, app, link):
        if self.ios:
            self.tool('process', 'launch', *(['--payload-url', link] if link else []), app)
            return
        # The phone's own shell reads this line, so the address is quoted for it; the package keeps other apps out.
        view = f'-a android.intent.action.VIEW -d {shlex.quote(link)} ' if link else ''
        text = self.tool('shell', f'am start -W {view}{app}').decode(errors='replace')
        if re.search(r'^Error', text, re.M):
            raise Stop(UNPROVEN, 'the phone did not open the app under test')

    def picture(self, path):
        if self.ios:
            self.tool('capture', 'screenshot', '--destination', str(path))
        else:
            path.write_bytes(self.tool('exec-out', 'screencap', '-p'))
        path.chmod(0o600)


def words(text):
    return ' '.join(text.split()).casefold()


def read_picture(path):
    """The words in the picture, or None when this machine cannot read them."""
    try:
        result = subprocess.run(['osascript', '-l', 'JavaScript', '-e', READ_PICTURE, str(path)], text=True,
                                capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def open_scenario(args):
    app, link = scenario_target(args)
    expect, look = words(args.expect), ' '.join(args.look.split())
    if not expect or not look:
        raise Stop(REFUSED, '--expect and --look each need words')
    phone = Phone(args.platform, args.device)
    phone.ready(app)
    phone.open(app, link)
    path = Path(tempfile.mkdtemp(prefix='phone-walk-')) / 'screen.png'  # a private folder, never the project
    end = time.monotonic() + SHOW_SECONDS
    while True:
        phone.picture(path)
        seen = read_picture(path)
        if seen is None:
            raise Stop(UNPROVEN, f'the words in {path} could not be read here; view it, and hand over only if the part shows')
        if expect in words(seen):
            break
        if time.monotonic() >= end:
            raise Stop(UNPROVEN, f'"{args.expect}" is not on the screen; view {path}, and delete it if it shows anything else than the test')
        time.sleep(1)
    if not phone.ios and phone.android_front() != app:
        path.unlink()
        raise Stop(UNPROVEN, 'another app is in front; its picture is deleted')
    print(f'SHOWN: {path}')
    print(f'Say: On your phone now: {look} (I opened it and took a picture of the screen.)')


def open_main(argv):
    p = argparse.ArgumentParser(prog='phone_preview.py open', description=OPEN_HELP,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--session-id', required=True, help='the native session id the walk was begun with')
    p.add_argument('--platform', required=True, choices=('ios', 'android'))
    p.add_argument('--device', required=True, help='from `xcrun devicectl list devices` or `adb devices`')
    p.add_argument('--step', required=True, help='the step of the scenario table to open')
    p.add_argument('--expect', required=True, help='words on screen that prove the part that counts is there')
    p.add_argument('--look', required=True, help='what he should look at, in one short line')
    p.add_argument('--url', help='the same page with its own query, such as ?v=2; must stay on the server under test')
    p.add_argument('--app', help='refuse unless this is the app under test')
    args = p.parse_args(argv)
    code = 0
    try:
        open_scenario(args)
    except Stop as stop:
        print(stop if stop.code == ASK else f'Not shown: {stop}', file=sys.stderr)
        code = stop.code
    try:  # counts only: no page, app, device or word of the test
        import orchestrator_log
        orchestrator_log._append([dict(t='phone-open', at=time.time(), platform=args.platform, shown=code == 0, code=code)],
                                 orchestrator_log.log_path())
    except Exception:  # noqa: BLE001 - a count that cannot be written never stops a test
        pass
    return code


def main():
    if sys.argv[1:2] == ['open']:
        return open_main(sys.argv[2:])
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--stop', action='store_true')
    p.add_argument('--web-cwd', type=Path)
    p.add_argument('--web-port', type=int)
    p.add_argument('--api-port', type=int)
    p.add_argument('--api-env')
    p.add_argument('--next-pid', type=int)
    p.add_argument('--dev-lock', type=Path, help='Next development lock for a custom distDir')
    p.add_argument('--restore-api-url', help='existing local API URL, read from the running stack configuration')
    p.add_argument('--api-health', default='/')
    p.add_argument('--api-prefix', default='')
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--log', type=Path)
    a = p.parse_args()
    try:
        if a.stop:
            state = json.loads(a.state.read_text())
            a.web_cwd = Path(state['web_cwd'])
            a.log = Path(state['log'])
            for key, value in state['stack'].items():
                setattr(a, key, value)
            preview = Preview(a)
            preview.stop(state)
            print('Phone preview stopped; local stack remains running')
            return 0
        if any(getattr(a, key) is None for key in ('web_cwd', 'web_port', 'api_port', 'api_env', 'next_pid', 'log', 'restore_api_url')):
            p.error('setup needs the existing stack cwd, ports, public API variable, Next PID, log and restore API URL')
        print(json.dumps(Preview(a).prepare()))
        return 0
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f'Phone preview incomplete: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
