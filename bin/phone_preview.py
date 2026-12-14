#!/usr/bin/env python3
"""Share an existing Next dev + API stack in this orchestrator turn. No worker relay."""
from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path
import re
import signal
import shlex
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import supervisor
import atomic_file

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


def main():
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
