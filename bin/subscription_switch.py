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
    out = hc('get', address, '--json', timeout=5)
    try:
        return json.loads(out.stdout) if out.returncode == 0 else {}
    except ValueError:
        return {}


def status_state(native):
    status = native.get('status')
    return status.get('state') if isinstance(status,dict) else status


def is_orchestrator(term: dict, info: dict) -> bool:
    labels = info.get('labels') or {}
    return labels.get('role') == 'Orchestrator' or (term.get('name') or info.get('name')) in ('orchestrator',
                                                                                           'orchestrator-codex')


def instruction(provider: str, rebalance=False) -> str:
    if rebalance:
        return ("MEMORY REBALANCE (Simon's standing order): move this project worker to a ready remote. "
                'Keep the same subscription provider. Finish owned local heavy steps before acknowledging. '
                'Finish ' + instruction(provider).split('Finish ', 1)[1])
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


def launch(term: dict, info: dict, note: str, provider: str, orchestrator: bool, dry: bool, destination=None):
    """The successor's address, or None."""
    name = (term.get('name') or info.get('name') or 'worker')[:24] + '-' + SUFFIX[provider]
    cwd = str(Path(note).parent.parent)
    if dry:
        return 'dry-run/' + name
    before = {t['address'] for t in terminals()}
    target = destination or machine_of(term['address'])
    prompt = brief(note, orchestrator)
    if destination:
        prompt = 'Provider: ' + provider + '\n' + prompt
    fake = os.environ.get('SUBSCRIPTION_SWITCH_LAUNCH')
    if fake:
        cmd = [sys.executable, fake, '--role', 'orchestrator' if orchestrator else 'worker', '--name', name,
               '--cwd', cwd, '--on', target or '', prompt]
    elif orchestrator:
        cmd = [sys.executable, str(HERE / 'agent_roles.py'), 'start', 'Orchestrator', '--cwd', cwd,
               '--argv', json.dumps([str(HERE / LAUNCHER[provider])]), brief(note, True)]
    else:
        cmd = [sys.executable, str(HERE / 'worker_launch.py'), '--name', name, '--cwd', cwd, prompt]
        if target:
            cmd[3:3] = ['--on', target]
        if destination:
            import worker_launch
            receipt = json.loads(worker_launch.receipt_path(term['address']).read_text())
            if receipt.get('needs') == 'linux':
                cmd[3:3] = ['--needs','linux']
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=quota_resume.child_env())
    if out.returncode:
        return None
    new = [t['address'] for t in terminals() if t['address'] not in before and t.get('agent') == KIND[provider]
           and t.get('name') == name and machine_of(t['address']) == target]
    return new[0] if len(new) == 1 else None


def cmd_migrate(args) -> int:
    provider = args.to
    destination = getattr(args, 'destination', None)
    rebalance = bool(destination)
    lock = getattr(args, 'migration_lock', None) or open(quota_resume.state() / 'switch.lock', 'w')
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
        if getattr(args, 'address', None) and term['address'] != args.address:
            continue
        if term.get('agent') not in KIND.values() or (not rebalance and term.get('agent') == KIND[provider]):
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
                hc('send', term['address'], instruction(provider, rebalance))
                record(address=term['address'], step='asked', to=provider, destination=destination,
                       source_birth=_info.get('created_ms'))
    lines = []
    for term, info, orchestrator in movers:                 # phase B: one agent at a time
        address = term['address']
        row = done.get(address) or {}
        note = row.get('note')
        source_birth = row.get('source_birth', info.get('created_ms'))
        checkpoint_turn = row.get('checkpoint_turn')
        if destination and (not source_birth or info.get('created_ms') != source_birth):
            lines.append('%s: checkpoint source ownership changed; retained both owners' % address)
            continue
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
            if destination and not args.dry_run:
                checkpoint = detail(address)
                if (checkpoint.get('created_ms') != source_birth or status_state(checkpoint) not in ('done','idle')
                        or checkpoint.get('turn') is None):
                    lines.append('%s: checkpoint is not idle on its native owner; retained original' % address)
                    continue
                checkpoint_turn = checkpoint.get('turn')
            if not args.dry_run:
                record(address=address, step='checkpointed', note=note, to=provider, destination=destination,
                       source_birth=source_birth,checkpoint_turn=checkpoint_turn)
        target_note = row.get('target_note') or note
        if destination and not row.get('successor') and not args.dry_run:
            try:
                target_note = prepare_remote_checkpoint(term, info, note, destination)
            except (ValueError, OSError, subprocess.SubprocessError):
                lines.append('%s: remote checkpoint preparation refused; old owner retained' % address)
                continue
        new = row.get('successor') or (launch(term, info, target_note, provider, orchestrator, args.dry_run, destination)
                                      if destination else launch(term, info, note, provider, orchestrator, args.dry_run))
        if not new:
            lines.append('%s: relaunch on %s failed; left running' % (address, provider))
            continue
        if not args.dry_run:
            record(address=address, step='launched', note=note, target_note=target_note, destination=destination,
                   successor=new, to=provider, source_birth=source_birth,checkpoint_turn=checkpoint_turn)
            deadline = time.time() + args.pickup_wait
            while not file_exists(machine_of(new), target_note + '.picked-up') and time.time() < deadline:
                hc('wait', new, '--timeout', '30', timeout=90)
            if not file_exists(machine_of(new), target_note + '.picked-up'):
                lines.append('%s: %s started but did not confirm; old agent left running' % (address, new))
                continue
            record(address=address, step='confirmed', note=note, target_note=target_note, destination=destination,
                   successor=new, to=provider, source_birth=source_birth,checkpoint_turn=checkpoint_turn)
            if destination:
                current = detail(address)
                if (current.get('created_ms') != source_birth or current.get('turn') != checkpoint_turn
                        or status_state(current) not in ('done','idle')):
                    lines.append('%s: native owner or checkpoint turn changed; retained both terminals' % address)
                    continue
            if hc('kill', address).returncode:
                lines.append('%s: old terminal close failed; retained migration receipt' % address)
                continue
            record(address=address, step='closed', note=note, target_note=target_note, destination=destination, successor=new, to=provider)
        lines.append('%s%s -> %s (%s) from %s' % (address, ' [orchestrator]' if orchestrator else '', new,
                                                 SUFFIX[provider], note))
    if not args.dry_run:
        if not rebalance:
            (quota_resume.state() / 'switch-pending.json').unlink(missing_ok=True)
        with open(quota_resume.state() / 'resume-log.jsonl', 'a') as fh:
            fh.write(json.dumps({'at': int(quota_resume.now()), 'lines': [('rebalance:' if rebalance else 'switch to %s:' % provider)] + lines,
                                 'seen': False}) + '\n')
    print('\n'.join(lines) or 'switch: no running agent to move')
    return 0


def rebalance_candidate(machines, loads, terms, details, receipts):
    """One proven project owner leaves a pressured Mac for an eligible remote with headroom."""
    import machine_allocator as allocator
    import worker_launch
    source = next((m for m in machines if m.get('local') and (m.get('audit') or {}).get('os') == 'macos'), None)
    if not source or not allocator.thrash_reason(loads.get(source['name']) or {}, source):
        return None
    for term in sorted(terms, key=lambda t: t.get('address', '')):
        address = term.get('address', '')
        info, receipt = details.get(address) or {}, receipts.get(address) or {}
        if ('/' in address or address == os.environ.get('HC_TERMINAL_ID') or not address
                or term.get('state', 'live') != 'live' or term.get('status') not in ('working', 'blocked')
                or term.get('agent') not in KIND.values() or is_orchestrator(term, info)):
            continue
        if (not receipt.get('created_ms') or receipt['created_ms'] != info.get('created_ms')
                or receipt.get('address') != address or not receipt.get('cwd') or not receipt.get('brief')
                or receipt.get('provider') != next(p for p, k in KIND.items() if k == term['agent'])):
            continue
        cwd = Path(receipt['cwd']).resolve()
        if (cwd.is_relative_to(quota_resume.home()) or receipt.get('needs') == 'macos'
                or receipt.get('placement_reason') or (info.get('labels') or {}).get('mac-only')
                or worker_launch.MACOS_JOB.search(receipt['brief'])):
            continue
        try:
            boundary = worker_launch.repo_boundary(str(cwd), None, worker_launch.identity(), subprocess.run, strict=True)
        except (ValueError, OSError, subprocess.SubprocessError):
            continue
        task = dict(boundary=boundary, kind='general', size='small', stage='all', priority='normal',
                    agent=worker_launch.AGENT_KIND[receipt['provider']])
        remotes = [m for m in machines if not m.get('local') and
                   (receipt.get('needs') != 'linux' or (m.get('audit') or {}).get('os') == 'linux')]
        picked = allocator.place(remotes, loads, task)['placements']
        if not picked:
            continue
        target = next(m for m in remotes if m['name'] == picked[0]['name'])
        if allocator.busy_reason(target, loads.get(target['name']) or {}):
            continue
        return dict(address=address, destination=target.get('herdr') or target['name'],
                    provider=receipt['provider'], reason=allocator.thrash_reason(loads[source['name']], source))
    return None


# Input travels on stdin, never in process arguments. Output is paths only; no note or origin is printed.
REMOTE_CHECKPOINT = r'''
import json, os, subprocess, sys
from pathlib import Path
d = json.load(sys.stdin)
def git(root, *args):
    return subprocess.run(['git','-C',str(root),*args],check=True,capture_output=True,text=True,timeout=90).stdout.strip()
base = Path.home()/d['relative_repo']
if not base.is_dir() or git(base,'remote','get-url','origin') != d['origin']:
    raise SystemExit('remote repository identity unavailable')
git(base,'fetch','--quiet','origin',d['branch'])
git(base,'cat-file','-e',d['head']+'^{commit}')
dest = base/'.claude'/'worktrees'/('rebalance-'+d['key'])
marker = dest/'.context'/'rebalance-owner.json'
if dest.exists():
    if not marker.is_file() or json.loads(marker.read_text()) != {'key':d['key']} or git(dest,'rev-parse','HEAD') != d['head']:
        raise SystemExit('target worktree ownership differs; preserve it')
    if git(dest,'status','--porcelain','--untracked-files=no'):
        raise SystemExit('target worktree has changes; preserve it')
branch = git(base,'show-ref','--verify','--hash','refs/heads/'+d['branch']) if subprocess.run(
    ['git','-C',str(base),'show-ref','--verify','--quiet','refs/heads/'+d['branch']],capture_output=True).returncode == 0 else ''
if branch and branch != d['head']:
    raise SystemExit('existing target branch differs; no reset permitted')
if not dest.exists():
    git(base,'worktree','add',str(dest),d['branch']) if branch else git(base,'worktree','add','-b',d['branch'],str(dest),d['head'])
note = dest/'.context'/d['note_name']
note.parent.mkdir(exist_ok=True)
if Path(str(note)+'.picked-up').exists():
    raise SystemExit('prior successor pickup exists; retain it for recovery')
if note.exists() and note.read_text() != d['note']:
    raise SystemExit('checkpoint note changed; preserve it')
if not note.exists():
    fd = os.open(note,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as f: f.write(d['note'])
if not marker.exists():
    fd = os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as f: json.dump({'key':d['key']},f)
print(json.dumps({'note':str(note)}))
'''


def prepare_remote_checkpoint(term, info, note, destination):
    """Require a clean pushed source; add one worktree in the same registered repository remotely."""
    import hashlib
    import worker_launch
    receipt = json.loads(worker_launch.receipt_path(term['address']).read_text())
    cwd = Path(receipt['cwd']).resolve()
    path = Path(note).resolve()
    if not path.is_relative_to(cwd / '.context') or path.stat().st_size > 1024 * 1024:
        raise ValueError('checkpoint note outside the owned worktree or too large')
    def git(*args):
        return subprocess.run(['git','-C',str(cwd),*args],check=True,capture_output=True,text=True,timeout=30).stdout.strip()
    branch, head = git('symbolic-ref','--short','HEAD'), git('rev-parse','HEAD')
    if git('status','--porcelain') or git('rev-list','@{upstream}..HEAD'):
        raise ValueError('checkpoint has dirty or unpushed work')
    origin = git('remote','get-url','origin')
    if re.search(r'://[^/]*@',origin):
        raise ValueError('origin contains user information')
    common = Path(git('rev-parse','--path-format=absolute','--git-common-dir')).parent
    relative = common.relative_to(Path.home())
    if relative.parts[0] in ('.agents','.codex','.claude'):
        raise ValueError('home config cannot move')
    payload = dict(relative_repo=str(relative), origin=origin, branch=branch, head=head,
                   key=hashlib.sha256((term['address']+str(info['created_ms'])).encode()).hexdigest()[:16],
                   note_name=path.name, note=path.read_text())
    result = subprocess.run([hc_bin(),'exec','--on',destination,'-i','python3','-c',REMOTE_CHECKPOINT],
                            input=json.dumps(payload),capture_output=True,text=True,timeout=180,
                            env=quota_resume.child_env())
    if result.returncode:
        raise ValueError('remote worktree refused; old owner retained')
    return json.loads(result.stdout)['note']


def cmd_rebalance(args):
    """Existing migrate path, same provider, one worker per event. No daemon or process eviction."""
    import machine_allocator as allocator
    import worker_launch
    from types import SimpleNamespace
    if not args.dry_run and (os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE') or os.environ.get('AGENT_HOST_LOAD_FIXTURE')):
        raise ValueError('fixture load cannot trigger real migrations; use --dry-run')
    import fcntl
    lock = open(quota_resume.state() / 'switch.lock', 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('rebalance: another migration is running')
        return 0
    terms = terminals()
    details = {t['address']: detail(t['address']) for t in terms if '/' not in t.get('address','')
               and t.get('agent') in KIND.values() and t.get('state','live') == 'live'}
    receipts = {}
    for address in details:
        try:
            receipts[address] = json.loads(worker_launch.receipt_path(address).read_text())
        except (OSError, ValueError):
            pass
    data = allocator.read_registry()
    loads, _ = allocator.live_loads(data)
    pending = next((r for a,r in progress().items() if r.get('destination') and r.get('step') != 'closed'
                    and any(t.get('address') == a for t in terms)), None)
    if pending:
        return cmd_migrate(SimpleNamespace(to=pending['to'],destination=pending['destination'],
            address=pending['address'],include_orchestrator=False,dry_run=args.dry_run,
            ack_wait=args.ack_wait,pickup_wait=args.pickup_wait,migration_lock=lock))
    if not args.dry_run:
        print('rebalance: leave running owners; admit a costed decision with machine_allocator.py rebalance '
              'before checkpoint/handoff. Fresh queued work uses current fleet placement.')
        return 0
    other_moves = {a for a,r in progress().items() if r.get('step') != 'closed'}
    candidate = rebalance_candidate(data['machines'],loads,
                                    [t for t in terms if t['address'] not in other_moves],details,receipts)
    if not candidate:
        print('rebalance: no movable owner with pressured source and eligible remote headroom')
        return 0
    return cmd_migrate(SimpleNamespace(to=candidate['provider'],destination=candidate['destination'],
        address=candidate['address'],include_orchestrator=False,dry_run=args.dry_run,
        ack_wait=args.ack_wait,pickup_wait=args.pickup_wait,migration_lock=lock))


def start_rebalance():
    """One bounded event worker; migrate's shared lock serializes it with subscription switches."""
    import fcntl
    lock = open(quota_resume.state() / 'switch.lock','a')
    try:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None  # the existing migration owns this event already
    finally:
        lock.close()
    path = quota_resume.state() / 'rebalance.log'
    with path.open('a') as log:
        proc = subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'rebalance'],
                                stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True,
                                env=quota_resume.child_env())
    return proc.pid


def pending_rebalance():
    return any(r.get('destination') and r.get('step') != 'closed' for r in progress().values())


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
    p = sub.add_parser('rebalance')
    p.add_argument('--dry-run',action='store_true')
    p.add_argument('--ack-wait',type=int,default=1800)
    p.add_argument('--pickup-wait',type=int,default=900)
    p.set_defaults(fn=cmd_rebalance)
    sub.add_parser('overlays').set_defaults(fn=cmd_overlays)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
