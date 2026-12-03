#!/usr/bin/env python3
"""Start a worker as a native Herdr terminal on the first provider in Simon's standing order, falling back.

    worker_launch.py --name SLUG --cwd DIR [--on MACHINE] [--wait S] [--parent T] BRIEF

The order is agent_setup.worker_provider_order() (identity overlay `workerProviderOrder`, e.g. ["openai",
"anthropic"]); with none, the chat's own provider. Each provider starts through its launcher (codex-launch.py,
claude-launch.py) with `hc run --bg --outlive-parent`, so the worker gets the same Team row, role mark, hc
send/read/wait and learning-before-cleanup as any other. A start counts once `hc ls` shows the terminal with
that provider's agent kind within --wait seconds; otherwise the terminal is closed and the next provider is
tried. Every fallback is recorded in agent-worker-provider.jsonl in the config repo's Git directory with its
reason (2026-12-03: codex was off the server's non-login PATH, `hc run` failed with spawn_failed, and workers
fell back to Claude with no record, while Simon had asked for OpenAI first).
"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_setup  # noqa: E402
import connector_fallback  # noqa: E402

LAUNCHER = {'openai': 'codex-launch.py', 'anthropic': 'claude-launch.py'}
AGENT_KIND = {'openai': 'codex', 'anthropic': 'claude'}  # hc ls `agent` begins with this
LOG = 'agent-worker-provider.jsonl'


def order():
    listed = agent_setup.worker_provider_order()
    if listed:
        return listed
    try:
        return [agent_setup.current_provider() or 'anthropic']
    except ValueError:
        return ['anthropic']


def remote_home(on, run):
    """The machine's home over ssh: `hc run --on` takes the program path literally, so ~ is not expanded."""
    r = run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', on, 'printf %s "$HOME"'],
            capture_output=True, text=True, timeout=20)
    return (r.stdout or '').strip() if r.returncode == 0 else ''


def launcher_path(provider, on, run=subprocess.run):
    """The launcher in ~/.agents/bin on the machine that runs it."""
    name = LAUNCHER[provider]
    if not on:
        return str(Path(__file__).resolve().parent / name)
    home = remote_home(on, run)
    return f'{home}/.agents/bin/{name}' if home else f'~/.agents/bin/{name}'


def find_terminal(name, run):
    r = run(['hc', 'ls', '--json'], capture_output=True, text=True, timeout=30)
    try:
        terminals = json.loads(r.stdout or '{}').get('terminals', [])
    except ValueError:
        return None
    return next((t for t in terminals if t.get('name') == name), None)


def started(name, provider, wait, run, sleep=time.sleep):
    """(ok, reason): the terminal shows provider's agent kind within wait seconds."""
    deadline = time.monotonic() + wait
    seen = None
    while True:
        seen = find_terminal(name, run)
        agent = (seen or {}).get('agent') or ''
        if agent.startswith(AGENT_KIND[provider]):
            return True, ''
        if seen and seen.get('state') in ('exited', 'ended', 'dead'):
            return False, f'terminal ended before {AGENT_KIND[provider]} started (agent={agent or "none"})'
        if time.monotonic() >= deadline:
            return False, (f'no {AGENT_KIND[provider]} agent within {wait} s (agent={agent or "none"})' if seen
                           else f'no terminal named {name} within {wait} s')
        sleep(2)


def record(entry):
    git = Path.home() / '.agents' / '.git'
    path = (git if git.is_dir() else Path.home() / '.agents') / LOG
    try:
        with open(path, 'a') as f:
            f.write(json.dumps(entry) + '\n')
    except OSError:
        pass


def launch(args, run=subprocess.run, sleep=time.sleep):
    # A remote cwd has no local git origin. Resolve in the dispatcher's proven project instead.
    connector_cwd = str(Path.cwd()) if args.on else args.cwd
    problem = connector_fallback.brief_problem(args.brief, connector_cwd)
    if problem:
        return 2, {'name': args.name, 'error': connector_fallback.fix(problem)}
    tried = []
    for provider in order():
        cmd = ['hc', 'run', '--bg', '--name', args.name, '--cwd', args.cwd]
        if args.on:
            cmd += ['--on', args.on]
        if args.parent:
            cmd += ['--parent', args.parent]
        cmd += ['--outlive-parent', launcher_path(provider, args.on, run), args.brief]
        r = run(cmd, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            ok, reason = False, ('hc run failed: ' + ((r.stderr or r.stdout or '').strip().splitlines() or ['?'])[-1])[:200]
        else:
            ok, reason = started(args.name, provider, args.wait, run, sleep)
        if ok:
            result = {'name': args.name, 'on': args.on or 'here', 'provider': provider, 'fallback_from': tried}
            if tried:
                record(dict(result, at=dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')))
            return 0, result
        run(['hc', 'close', args.name], capture_output=True, text=True, timeout=30)
        tried.append({'provider': provider, 'reason': reason})
        print(f'worker_launch: {provider} did not start {args.name}: {reason}; trying the next provider',
              file=sys.stderr)
    record({'name': args.name, 'on': args.on or 'here', 'provider': None, 'fallback_from': tried,
            'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')})
    return 1, {'name': args.name, 'provider': None, 'fallback_from': tried}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--name', required=True)
    p.add_argument('--cwd', required=True)
    p.add_argument('--on')
    p.add_argument('--parent')
    p.add_argument('--wait', type=int, default=60)
    p.add_argument('brief')
    args = p.parse_args(argv)
    rc, result = launch(args)
    print(json.dumps(result))
    return rc


if __name__ == '__main__':
    sys.exit(main())
