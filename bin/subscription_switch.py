#!/usr/bin/env python3
"""Move every running agent, on every Herdr machine, to another subscription's provider without losing an owner.

WHY: Simon, 2026-12-11: "when i mean switch i meant the thing i spoke abbout adding to the config earlier ie all
machines" and "ensure the config is updated to do all this the way i described earlier". A switch flips
workerProviderOrder on every machine's overlay AND migrates every running worker and the orchestrator:
checkpoint, relaunch on the new provider from a resume note, close the old one only after the new one confirms.
bin/subscription_balance.py `apply` starts it (detached, on the Mac hub) when the leading provider changes.

  migrate --to anthropic|openai [--include-orchestrator] [--dry-run] [--ack-wait S] [--pickup-wait S]
  overlays                         run `subscription_balance.py apply --local` on every connected machine

Steps per agent (state in state/quota/migrations.jsonl, so a re-run continues where one stopped):
  asked        every running agent of the other provider (hc ls: status working) gets the checkpoint instruction at
               once: finish the atomic step, commit and push WIP, write <worktree>/.context/resume-<provider>.md,
               reply `CHECKPOINTED <note>`. Checkpointing in parallel is safe: no old agent closes before its
               successor confirms.
  checkpointed then ONE AT A TIME: `hc wait` for its turn to end and read `CHECKPOINTED <note>` from its screen.
  launched     a worker restarts through bin/worker_launch.py (the flipped order puts the new provider first) on
               the same machine and cwd, named <name>-<provider>; the orchestrator through agent_roles.py start with
               the new provider's launcher, so it keeps its role space.
  confirmed    the successor's first command creates <note>.picked-up (checked with hc exec); only then:
  closed       `hc kill` on the old terminal. No ack or no pickup leaves the old agent running and is reported.
Skips this session's own terminal, finished agents (status done or idle) and agents already on the target.

Standard library only. SUBSCRIPTION_SWITCH_HC and SUBSCRIPTION_SWITCH_LAUNCH override the hc binary and the worker
launcher for tests.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import quota_resume  # noqa: E402

KIND = {'anthropic': 'claude-code', 'openai': 'codex'}
LAUNCHER = {'anthropic': 'claude-launch.py', 'openai': 'codex-launch.py'}
SUFFIX = {'anthropic': 'claude', 'openai': 'codex'}
ACK = re.compile(r'CHECKPOINTED (/\S+\.md)')


def hc_bin() -> str:
    return os.environ.get('SUBSCRIPTION_SWITCH_HC') or 'hc'


def hc(*args, timeout=60):
    return subprocess.run([hc_bin(), *args], capture_output=True, text=True, timeout=timeout,
                          env=quota_resume.child_env())


def ledger() -> Path:
    return quota_resume.state() / 'migrations.jsonl'


def record(**row) -> None:
    with open(ledger(), 'a') as fh:
        fh.write(json.dumps({'at': int(quota_resume.now()), **row}) + '\n')


def progress() -> dict:
    """Latest step per old terminal address."""
    rows = {}
    try:
        for line in ledger().read_text().splitlines():
            row = json.loads(line)
            rows[row['address']] = row
    except (OSError, ValueError):
        pass
    return rows


def terminals() -> list:
    out = hc('ls', '--json')
    return json.loads(out.stdout).get('terminals', []) if out.returncode == 0 else []


def detail(address: str) -> dict:
    out = hc('get', address, '--json')
    try:
        return json.loads(out.stdout) if out.returncode == 0 else {}
    except ValueError:
        return {}


def is_orchestrator(term: dict, info: dict) -> bool:
    labels = info.get('labels') or {}
    return labels.get('role') == 'Orchestrator' or (term.get('name') or info.get('name')) in ('orchestrator',
                                                                                           'orchestrator-codex')


def instruction(provider: str) -> str:
    return ('QUOTA SWITCH (bin/subscription_switch.py, on Simon\'s standing order): this agent moves to %s now. Finish '
            'only your current atomic step, then: 1) commit and push all WIP on your branch; 2) write a resume note to '
            '<your worktree>/.context/resume-%s.md with worktree path, branch, head SHA, PR number and URL, what is '
            'done, open background jobs and the exact next action; 3) run `mkdir -p ~/.agents/state/quota/acks && echo '
            '"CHECKPOINTED <absolute path of the note>" > ~/.agents/state/quota/acks/$HC_TERMINAL_ID` and reply with '
            'that same line. Then stop and start nothing new.' % (SUFFIX[provider].title(), SUFFIX[provider]))


def brief(note: str, orchestrator: bool) -> str:
    first = 'Your first action: run `touch %s.picked-up`.' % shlex.quote(note)
    if orchestrator:
        return ('%s You take over as the orchestrator after a subscription switch. Read %s, re-read the living plan '
                'and `python3 ~/.agents/bin/obligations.py status`, then continue.' % (first, note))
    return ('%s Resume this worker after a subscription switch from %s: read it, re-check the PR head and CI with gh '
            'instead of trusting the note, then continue from its next action.' % (first, note))


def ack_file(address: str) -> str:
    """The ack the agent wrote to ~/.agents/state/quota/acks/<its terminal id> on its own machine, or ''."""
    machine, local = machine_of(address), address.split('/')[-1]
    if machine:
        out = hc('exec', '--on', machine, 'cat ~/.agents/state/quota/acks/%s 2>/dev/null' % shlex.quote(local))
        return out.stdout if out.returncode == 0 else ''
    try:
        return (quota_resume.home() / 'state' / 'quota' / 'acks' / local).read_text()
    except OSError:
        return ''


def machine_of(address: str):
    return address.split('/', 1)[0] if '/' in address else None


def file_exists(machine, path: str) -> bool:
    if machine:
        return hc('exec', '--on', machine, 'test -e %s' % shlex.quote(path), timeout=60).returncode == 0
    return os.path.exists(path)


def launch(term: dict, info: dict, note: str, provider: str, orchestrator: bool, dry: bool):
    """The successor's address, or None."""
    name = (term.get('name') or info.get('name') or 'worker')[:24] + '-' + SUFFIX[provider]
    cwd = str(Path(note).parent.parent)
    if dry:
        return 'dry-run/' + name
    before = {t['address'] for t in terminals()}
    fake = os.environ.get('SUBSCRIPTION_SWITCH_LAUNCH')
    if fake:
        cmd = [sys.executable, fake, '--role', 'orchestrator' if orchestrator else 'worker', '--name', name,
               '--cwd', cwd, '--on', machine_of(term['address']) or '', brief(note, orchestrator)]
    elif orchestrator:
        cmd = [sys.executable, str(HERE / 'agent_roles.py'), 'start', 'Orchestrator', '--cwd', cwd,
               '--argv', json.dumps([str(HERE / LAUNCHER[provider])]), brief(note, True)]
    else:
        cmd = [sys.executable, str(HERE / 'worker_launch.py'), '--name', name, '--cwd', cwd, brief(note, False)]
        if machine_of(term['address']):
            cmd[3:3] = ['--on', machine_of(term['address'])]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=quota_resume.child_env())
    if out.returncode:
        return None
    new = [t['address'] for t in terminals() if t['address'] not in before and t.get('agent') == KIND[provider]]
    found = re.findall(r'\b(?:[\w-]+/)?t[0-9a-z]+\b', out.stdout)
    return new[0] if new else (found[-1] if found else None)


def cmd_migrate(args) -> int:
    provider = args.to
    lock = open(quota_resume.state() / 'switch.lock', 'w')
    import fcntl
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('switch: another migration is running')
        return 0
    me = os.environ.get('HC_TERMINAL_ID')
    done = progress()
    movers = []
    for term in terminals():
        if term.get('agent') not in KIND.values() or term.get('agent') == KIND[provider]:
            continue
        if term.get('state', 'live') != 'live' or term['address'] == me:
            continue
        step = (done.get(term['address']) or {}).get('step')
        if step == 'closed' or (term.get('status') not in ('working', 'blocked') and step is None):
            continue
        info = detail(term['address'])
        orchestrator = is_orchestrator(term, info)
        if orchestrator and not args.include_orchestrator:
            continue
        movers.append((term, info, orchestrator))
    for term, _info, _orch in movers:                       # phase A: every checkpoint at once
        if (done.get(term['address']) or {}).get('step') is None:
            if not args.dry_run:
                hc('send', term['address'], instruction(provider))
                record(address=term['address'], step='asked', to=provider)
    lines = []
    for term, info, orchestrator in movers:                 # phase B: one agent at a time
        address = term['address']
        row = done.get(address) or {}
        note = row.get('note')
        if not note:
            if not args.dry_run:
                hc('wait', address, '--timeout', str(args.ack_wait), timeout=args.ack_wait + 60)
            screen = ack_file(address) + '\n' + hc('read', address).stdout if not args.dry_run else \
                'CHECKPOINTED /dry/run/.context/resume.md'
            acks = [n for n in ACK.findall(screen) if '<' not in n] or re.findall(
                r'(/[^\s<>`\'"]+/\.context/resume-%s\.md)' % SUFFIX[provider], screen)   # a prose ack names the note
            if not acks:
                lines.append('%s: no checkpoint ack; left running' % address)
                continue
            note = acks[-1]
            if not args.dry_run:
                record(address=address, step='checkpointed', note=note, to=provider)
        new = row.get('successor') or launch(term, info, note, provider, orchestrator, args.dry_run)
        if not new:
            lines.append('%s: relaunch on %s failed; left running' % (address, provider))
            continue
        if not args.dry_run:
            record(address=address, step='launched', note=note, successor=new, to=provider)
            deadline = time.time() + args.pickup_wait
            while not file_exists(machine_of(address), note + '.picked-up') and time.time() < deadline:
                hc('wait', new, '--timeout', '30', timeout=90)
            if not file_exists(machine_of(address), note + '.picked-up'):
                lines.append('%s: %s started but did not confirm; old agent left running' % (address, new))
                continue
            record(address=address, step='confirmed', note=note, successor=new, to=provider)
            hc('kill', address)
            record(address=address, step='closed', note=note, successor=new, to=provider)
        lines.append('%s%s -> %s (%s) from %s' % (address, ' [orchestrator]' if orchestrator else '', new,
                                                 SUFFIX[provider], note))
    if not args.dry_run:
        (quota_resume.state() / 'switch-pending.json').unlink(missing_ok=True)
        with open(quota_resume.state() / 'resume-log.jsonl', 'a') as fh:
            fh.write(json.dumps({'at': int(quota_resume.now()), 'lines': ['switch to %s:' % provider] + lines,
                                 'seen': False}) + '\n')
    print('\n'.join(lines) or 'switch: no running agent to move')
    return 0


def cmd_overlays(args) -> int:
    out = hc('machine', 'ls', '--json')
    try:
        machines = [m['name'] for m in json.loads(out.stdout).get('machines', []) if m.get('state') == 'connected']
    except (ValueError, AttributeError):
        machines = []
    for name in machines:
        res = hc('exec', '--on', name, 'python3 ~/.agents/bin/subscription_balance.py apply --local', timeout=120)
        print('%s: %s' % (name, (res.stdout.strip().splitlines() or ['no output'])[-1]))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('migrate')
    p.add_argument('--to', required=True, choices=sorted(KIND))
    p.add_argument('--include-orchestrator', action='store_true')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--ack-wait', type=int, default=1800)
    p.add_argument('--pickup-wait', type=int, default=900)
    p.set_defaults(fn=cmd_migrate)
    sub.add_parser('overlays').set_defaults(fn=cmd_overlays)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
