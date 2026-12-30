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

from contextlib import contextmanager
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
    return run_hc([hc_bin(), *args], capture_output=True, text=True, timeout=timeout, env=quota_resume.child_env())


def run_hc(argv, **kw):
    import machine_allocator
    return machine_allocator.run_hc(argv, **kw)


def ledger() -> Path:
    return quota_resume.state() / 'migrations.jsonl'


def record(**row) -> None:
    with open(ledger(), 'a') as fh:
        fh.write(json.dumps({'at': int(quota_resume.now()), **row}) + '\n')


def progress(*, sleep=False) -> dict:
    """Latest step per old terminal address."""
    rows = {}
    try:
        for line in ledger().read_text().splitlines():
            row = json.loads(line)
            if bool(row.get('sleep_order')) == sleep:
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


SENDER = '[from subscription-switch] '  # a receiver never takes it for Simon's typing (bin/agent_sends.py)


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
        out = hc('exec', '--on', machine, '--', 'cat', '.agents/state/quota/acks/' + local)
        return out.stdout if out.returncode == 0 else ''
    try:
        return (quota_resume.home() / 'state' / 'quota' / 'acks' / local).read_text()
    except OSError:
        return ''


def machine_of(address: str):
    return address.split('/', 1)[0] if '/' in address else None


def file_exists(machine, path: str) -> bool:
    if machine:
        return hc('exec', '--on', machine, '--', 'test', '-e', path, timeout=60).returncode == 0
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
            cmd[2:2] = ['--on', target]
        if destination:
            cmd[2:2] = ['--reason', 'capacity: verified migration destination', '--required-provider', provider]
            import worker_launch
            receipt = json.loads(worker_launch.receipt_path(term['address']).read_text())
            if receipt.get('needs') == 'linux':
                cmd[2:2] = ['--needs','linux']
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=300,
                         env=dict(quota_resume.child_env(), WORKER_SUCCEEDS=term['address']))
    if out.returncode:
        return None
    if not fake and not orchestrator:
        try:
            launched = json.loads(out.stdout.strip().splitlines()[-1])
            return launched.get('address') if launched.get('provider') == provider else None
        except (IndexError, ValueError):
            return None
    new = [t['address'] for t in terminals() if t['address'] not in before and t.get('agent') == KIND[provider]
           and t.get('name') == name and machine_of(t['address']) == target]
    return new[0] if len(new) == 1 else None


def cmd_migrate(args) -> int:
    lock = getattr(args, 'migration_lock', None)
    if lock is not None:
        return migrate_locked(args, lock)
    with open(quota_resume.state() / 'switch.lock', 'a') as lock:
        return migrate_locked(args, lock)


def migrate_locked(args, lock) -> int:
    provider = args.to
    destination = getattr(args, 'destination', None)
    rebalance = bool(destination)
    import fcntl
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('switch: another migration is running')
        return 0
    me = os.environ.get('HC_TERMINAL_ID')
    done = progress()
    sleep_moves = progress(sleep=True)
    if sleep_moves:
        import machine_allocator as alloc
        order = alloc.read_quiet(alloc.quiet_order_path())
        if order:
            sleep_moves = {k:v for k,v in sleep_moves.items() if v.get('sleep_order') == order.get('event_id')
                           and alloc.quiet_active(order)}
    fleet = terminals()
    if not fleet:  # an agent runs this, so at least its own terminal exists: an empty list is a failed read
        print('switch: the running agents could not be read; nothing moved and the switch stays pending')
        return 0
    movers = []
    for term in fleet:
        if getattr(args, 'address', None) and term['address'] != args.address:
            continue
        if term.get('agent') not in KIND.values() or (not rebalance and term.get('agent') == KIND[provider]):
            continue
        if term.get('state', 'live') != 'live' or term['address'] == me:
            continue
        prev = done.get(term['address']) or {}
        step = prev.get('step')
        if step == 'closed' or (term.get('status') not in ('working', 'blocked') and step is None):
            continue
        info = detail(term['address'])
        sleeping = sleep_moves.get(term['address'], {})
        if sleeping and sleeping.get('step') != 'closed' and sleeping.get('source_birth') == info.get('created_ms'):
            continue
        orchestrator = is_orchestrator(term, info)
        if orchestrator and not args.include_orchestrator:
            continue
        movers.append((term, info, orchestrator))
    for term, _info, _orch in movers:                       # phase A: every checkpoint at once
        if (done.get(term['address']) or {}).get('step') is None:
            if not args.dry_run:
                hc('send', term['address'], SENDER + instruction(provider, rebalance))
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


def sleep_rows(order=None):
    """Latest migration state for each terminal incarnation in this verified order."""
    rows = {}
    try:
        with ledger().open() as stream:
            for line in stream:
                row = json.loads(line)
                event = row.get('sleep_order')
                if event and (order is None or event == order['event_id']):
                    key = (row['address'],row['source_birth'])
                    rows[key if order else (event,*key)] = row
    except FileNotFoundError:
        pass
    return rows


def advance(row, step, **facts):
    if step != row.get('step'):
        row.pop('held_checks',None)
    row.update(step=step, **facts)
    record(**{k:v for k,v in row.items() if k != 'at'})


def target_receipt(address):
    local = address.rsplit('/',1)[-1]
    code = ("import sys,json; from pathlib import Path;sys.path.insert(0,str(Path.home()/'.agents/bin'));"
            "import worker_launch as w; r=json.loads(w.receipt_path(sys.argv[1]).read_text());"
            "keys='address created_ms parent native_parent cwd provider profile on needs boundary queue_constraints launch_id'.split();"
            "print(json.dumps({k:r[k] for k in keys if k in r}))")
    result = hc('exec','--on',machine_of(address),'--','python3','-c',code,local)
    return json.loads(result.stdout) if result.returncode == 0 else {}


def upgrade_receipt_profile(address, birth):
    """Record original profile provenance without rewriting a replaceable terminal receipt."""
    import atomic_file
    import worker_launch as wl
    local = address.rsplit('/',1)[-1]
    if not re.fullmatch(r't[0-9a-z]+',local):
        raise ValueError('profile migration requires a native terminal address')
    native = detail(address)
    path = wl.receipt_path(address)
    receipt = json.loads(path.read_text())
    labels = native.get('labels') or {}
    profile = labels.get('profile')
    status = native.get('status')
    agent = native.get('agent') or (status.get('app') if isinstance(status,dict) else None)
    if (not birth or native.get('address') not in (local,address) or native.get('created_ms') != birth
            or native.get('state') != 'live' or receipt.get('address') != address or receipt.get('created_ms') != birth
            or not profile or receipt.get('profile') not in (None,profile) or receipt.get('boundary') not in ('work','personal')
            or not receipt.get('launch_id') or receipt['launch_id'] != labels.get('launch_id')
            or not receipt.get('native_parent') or receipt['native_parent'] != native.get('parent')
            or not receipt.get('cwd') or receipt['cwd'] != native.get('cwd')
            or KIND.get(receipt.get('provider')) != agent):
        raise ValueError('original profile, boundary or native birth cannot be proven')
    # Birth-qualified sidecar cannot overwrite a replacement terminal's launch receipt.
    proof = {k:receipt[k] for k in ('address','created_ms','launch_id','boundary','native_parent','cwd','provider')}
    proof['profile'] = profile
    migrated = path.with_suffix('.'+str(birth)+'.profile.json')
    if migrated.exists():
        if json.loads(migrated.read_text()) != proof:
            raise ValueError('existing migration evidence differs; preserve it for the owner')
    else:
        atomic_file.write_text(migrated,json.dumps(proof),mode=0o600)
    return proof


class MissingLaunchReceipt(ValueError):
    """Neither host has a receipt for this native birth."""


def owner_receipt(address, native):
    import worker_launch
    name = address.rsplit('/',1)[-1]
    try:
        receipt = json.loads(worker_launch.receipt_path(address).read_text())
    except (ValueError,OSError):
        receipt = {}
    hub_receipt = bool(native.get('created_ms') and receipt.get('created_ms') == native['created_ms'])
    if not hub_receipt:
        receipt = target_receipt(address)
    if not receipt or receipt.get('created_ms') != native.get('created_ms'):
        raise MissingLaunchReceipt('native launch receipt unavailable')
    if 'profile' not in receipt and receipt.get('boundary') in ('personal','work'):
        # Perform an explicit migration on the original host. Never infer the old
        # login from the project's current mapping. Older peers simply hold.
        if hub_receipt:
            proof = upgrade_receipt_profile(address,native['created_ms'])
        else:
            result = hc('exec','--on',machine_of(address),'--','python3','.agents/bin/subscription_switch.py',
                        'receipt-profile-migrate','--terminal',name,'--birth',str(native['created_ms']))
            proof = json.loads(result.stdout) if not result.returncode else {}
        if (proof.get('profile') and proof.get('address') == receipt.get('address')
                and all(proof.get(k) == receipt.get(k) for k in ('created_ms','launch_id','boundary','native_parent','cwd','provider'))):
            receipt = dict(receipt, profile=proof['profile'], profile_migration='original native label and receipt')
    directory = native.get('cwd') or (native.get('foreground') or {}).get('cwd')
    if (not receipt.get('profile') or receipt.get('boundary') not in ('work','personal')
            or receipt.get('address') not in (name,address) or not native.get('created_ms')
            or receipt.get('created_ms') != native['created_ms'] or not native.get('parent')
            or native['parent'] != receipt.get('native_parent') or not receipt.get('parent')
            or not directory or receipt.get('cwd') != directory
            or (native.get('labels') or {}).get('profile') != receipt.get('profile')):
        raise ValueError('source native birth, parent or checkout differs from its launch receipt')
    return receipt


def destination_task(row, receipt, payload, target, data):
    import machine_allocator as alloc
    import worker_launch as wl
    import boundaries
    ident = wl.identity()
    profile = boundaries.profile_of(payload['origin'],receipt['cwd'],ident)
    boundary = boundaries.profiles(ident)[profile]['class']
    if (receipt.get('profile') != profile or receipt.get('boundary') != boundary
            or receipt.get('provider') != row['to'] or not target):
        raise ValueError('destination or original credential profile unavailable')
    constraints = dict(receipt.get('queue_constraints') or {})
    if constraints.get('boundary') not in (None,boundary) or constraints.get('agent') not in (None,wl.AGENT_KIND[row['to']]):
        raise ValueError('source queue requires a different login or boundary')
    constraints.update(boundary=boundary,agent=wl.AGENT_KIND[row['to']])
    platform = receipt.get('needs')
    recorded_machine = receipt.get('on')
    if recorded_machine in (None,'here'):
        recorded_machine = machine_of(row['address'])
    if not wl.recovery_source_matches(recorded_machine,row['address'],platform,subprocess.run):
        raise Held('source platform or native placement is unverified; retain its checkpoint owner')
    if platform != 'any' and target.get('audit',{}).get('os') != platform:
        raise ValueError('destination lacks original platform')
    loads, _ = alloc.live_loads(data)
    here = alloc.machine_alias(data, recorded_machine)
    # The worker moves over from this terminal, so on its own machine it keeps the place it already holds.
    placement = alloc.queued_placement(dict(constraints, succeeds_on=here and here['name']),[target],loads)
    if not placement['placements'] or alloc.start_refusal(target,loads.get(target['name']) or {}):
        raise ValueError('destination lacks original task capacity, login or capabilities')
    return profile,boundary,platform,constraints


class Held(Exception):
    """A recoverable handover condition. The original terminal retains ownership."""


@contextmanager
def active_sleep(order):
    import fcntl
    import machine_allocator as alloc
    with open(str(alloc.quiet_order_path())+'.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_SH)
        current = alloc.read_quiet(alloc.quiet_order_path())
        if current.get('event_id') != order['event_id'] or not alloc.quiet_active(current):
            raise Held('sleep order released or superseded')
        yield


def checkpoint_request(row):
    challenge = row['challenge']
    return ("Sleep handover. Finish only the current atomic step, commit and push your work to its tracked branch. "
            "Write the resume note under your checkout's .context with the pushed SHA, open work and next action. "
            "After verifying a clean checkout and upstream, run python3 ~/.agents/bin/subscription_switch.py "
            "sleep-ack --challenge "+challenge+" --birth "+str(row['source_birth'])+" --note <absolute note path> "
            "during this turn. Then stay idle. Leave any human prompt untouched.")


def cmd_sleep_ack(args):
    """Stamp the challenged checkpoint in the actual owning worker's working turn."""
    import atomic_file
    local = os.environ.get('HC_TERMINAL_ID','')
    native = detail(local) if re.fullmatch(r't[0-9a-z]+',local) else {}
    note = Path(args.note).resolve(strict=True)
    if (not re.fullmatch(r'[a-f0-9]{32}',args.challenge) or native.get('address') != local
            or native.get('created_ms') != args.birth or status_state(native) != 'working'
            or type(native.get('turn')) is not int or not native.get('cwd')
            or not note_checkout(native['cwd'],note) or note.suffix != '.md'):
        raise ValueError('checkpoint acknowledgement requires its original worker and active turn')
    path = quota_resume.home()/'state/quota/acks'/local
    path.parent.mkdir(parents=True,exist_ok=True)
    proof = dict(challenge=args.challenge,birth=args.birth,terminal=local,note=str(note),turn=native['turn'])
    atomic_file.write_text(path,json.dumps(proof),mode=0o600)
    return 0


def supervisor_binding(row, info, receipt, scope):
    """Pin the original supervisor and the independently authorized successor supervisor."""
    import worker_launch as wl
    import scheduled_tasks
    old = info['parent']
    source = machine_of(row['address'])
    if '/' not in old:
        old = source + '/' + old
    old_owner = detail(old if machine_of(old) == source else old.rsplit('/',1)[-1])
    local = old.rsplit('/',1)[-1]
    if (old_owner.get('address') not in (old,local) or old_owner.get('state') != 'live'
            or not old_owner.get('created_ms') or old_owner['created_ms'] > row['source_birth']):
        raise Held('original worker supervisor birth unverified')
    parent = receipt['parent']
    if machine_of(old) == source:
        observer = scheduled_tasks.observer_parent(Path(scope[0]),scope[1]) if scope else None
        import machine_allocator as alloc
        binding = alloc.event_session(*scope) if scope else None
        subscription = scheduled_tasks.subscription_binding(binding[1]) if binding else None
        if (not observer or not subscription or subscription['parent'] != observer
                or subscription['birth'] != detail(observer).get('created_ms')):
            raise Held('source-local supervisor requires the signed fleet observer for transfer')
        parent = observer
    supervisor, birth, local_parent = wl.remote_parent(parent,subprocess.run,scope=scope)
    if machine_of(old) != source and (supervisor != old or birth != old_owner['created_ms']):
        raise Held('hub supervisor differs from the source launch')
    return dict(source_supervisor=old,source_supervisor_birth=old_owner['created_ms'],
                native_parent=supervisor,supervisor_birth=birth,parent_local=local_parent)


def live_supervisors(row):
    for address_key,birth_key in (('source_supervisor','source_supervisor_birth'),('native_parent','supervisor_birth')):
        address = row[address_key]
        # The intended new parent lives on the hub. The old parent may be source-local.
        native = detail(row['parent_local'] if address == row['native_parent'] else address)
        if native.get('created_ms') != row[birth_key] or native.get('state') != 'live':
            raise Held('supervisor incarnation changed; retain the original worker')


def pickup_command(row,wait=0):
    flags = ['--note',row['target_note'],'--challenge',row['challenge'],'--launch-id',row['launch_id'],
             '--head',row['source_head'],'--branch',row['source_branch'],'--wait-seconds',str(wait)]
    return 'python3 ~/.agents/bin/subscription_switch.py pickup '+shlex.join(flags)


def launch_sleep_successor(row, profile, boundary, platform, constraints, scope):
    from types import SimpleNamespace
    import worker_launch as wl
    note = row['target_note']
    proof = (f"Read {shlex.quote(note)} fully and verify the branch and pushed revision before acknowledging "
             f"pickup. From that checkout run {pickup_command(row,900)}. "
             "Run pickup once. On success continue from the note. On cancellation (76), leave the checkout intact "
             "and finish this worker. On timeout (75), stay idle under your supervisor until the fleet contacts you.")
    args = SimpleNamespace(name=row['successor_name'],cwd=str(Path(note).parent.parent),on=row['destination'],
                parent=row['parent_local'], wait=15,wait_min=0,needs=platform, boundary=boundary,
                required_profile=profile,required_provider=row['to'],queue_constraints=constraints,
                reason='capacity: verified sleep handover',priority=constraints.get('priority'),label=None,
                launch_id=row['launch_id'],brief=proof)
    def before_native_start(context):
        if (context['native_parent'],context['parent_birth']) != (row['native_parent'],row['supervisor_birth']):
            raise Held('admitted supervisor changed before native start')
        advance(row,'launching',launch_context=context,start_state='admitted',start_checks=0)
    args.persist_start = before_native_start
    code,result = wl.launch(args, parent_scope=scope, before_start=lambda:advance(row,'launching',start_state='inflight'))
    if code or not result.get('address'):
        if row['step']=='prepared':
            raise Held('destination admission held: '+str(result.get('error') or 'retry native placement'))
        if result.get('spawn_refused'):
            advance(row,'launching',start_state='refused')
        raise Held('successor start unconfirmed; reconcile the native launch ID')
    return result['address']


def cmd_pickup(args):
    import hashlib
    import atomic_file
    import worker_launch as wl
    local = os.environ.get('HC_TERMINAL_ID','').rsplit('/',1)[-1]
    native = detail(local) if local else {}
    path = Path(args.note).resolve(strict=True)
    cwd = path.parent.parent
    birth = native.get('created_ms')
    parent = native.get('parent')
    def owns_checkout(current):
        return (birth and parent and path.parent.name == '.context' and cwd == Path.cwd()
                and current.get('address') == local and current.get('created_ms') == birth
                and current.get('state') == 'live' and current.get('parent') == parent
                and current.get('cwd') == str(cwd) and (current.get('labels') or {}).get('launch_id') == args.launch_id)
    if not owns_checkout(native):
        raise ValueError('pickup requires the original successor in its verified checkout')
    cancel = Path(str(path)+'.cancelled')
    deadline = time.monotonic() + max(0,min(900,getattr(args,'wait_seconds',0)))
    def cancelled():
        try:
            stamp = json.loads(cancel.read_text())
        except FileNotFoundError:
            return False
        return (stamp.get('challenge') == args.challenge and stamp.get('launch_id') == args.launch_id
                and (native.get('labels') or {}).get('launch_id') == args.launch_id)
    while True:
        if cancelled():
            print('Handover cancelled; preserve the checkout and finish this worker.')
            return 76
        try:
            receipt = json.loads(wl.receipt_path(local).read_text())
        except FileNotFoundError:
            receipt = {}
        if receipt.get('created_ms') == birth and receipt.get('launch_id') == args.launch_id:
            break
        if time.monotonic() >= deadline:
            if owns_checkout(detail(local)):
                atomic_file.write_text(Path(str(path)+'.parked'),json.dumps(dict(phase='receipt',challenge=args.challenge,
                                       launch_id=args.launch_id,terminal=local,birth=birth)),mode=0o600)
            return 75
        time.sleep(2)
    if (not owns_checkout(detail(local)) or receipt.get('cwd') != str(cwd)
            or receipt.get('native_parent') != parent):
        raise ValueError('pickup requires the original successor in its verified checkout')
    def git(*cmd):
        return subprocess.check_output(['git','-C',str(cwd),*cmd],text=True,timeout=10).strip()
    if git('branch','--show-current') != args.branch or git('rev-parse','HEAD') != args.head:
        raise ValueError('pickup branch or revision changed')
    # Digest the actual note bytes on this host after the successor has read its instructions.
    data = dict(challenge=args.challenge, launch_id=args.launch_id, birth=native['created_ms'], terminal=local,
                note_digest=hashlib.sha256(path.read_bytes()).hexdigest(), head=args.head,branch=args.branch)
    atomic_file.write_text(Path(str(path)+'.picked-up'),json.dumps(data),mode=0o600)
    parked = Path(str(path)+'.parked')
    while True:
        if cancelled():
            print('Handover cancelled; preserve the checkout and finish this worker.')
            return 76
        expired = time.monotonic() >= deadline
        if expired:
            # Publish before the final release read so a delayed clock knows to wake this owner.
            atomic_file.write_text(parked,json.dumps(data),mode=0o600)
        try:
            accepted = json.loads(Path(str(path)+'.accepted').read_text())
        except FileNotFoundError:
            accepted = {}
        if (isinstance(accepted,dict) and accepted.get('pickup') == data and accepted.get('retired') is True
                and accepted.get('order') and accepted.get('source') and accepted.get('source_birth')):
            if (not owns_checkout(detail(local)) or git('branch','--show-current') != args.branch
                    or git('rev-parse','HEAD') != args.head or hashlib.sha256(path.read_bytes()).hexdigest() != data['note_digest']):
                raise ValueError('successor, checkout or handover note changed while waiting for release')
            if accepted.get('completed_claims'):
                print('Already completed by the original worker; omit these queue claims:',json.dumps(accepted['completed_claims']))
            atomic_file.write_text(Path(str(path)+'.resumed'),json.dumps(data),mode=0o600)
            return 0
        if expired:
            print('Pickup paused under the original supervisor; wait for the fleet release.')
            return 75
        time.sleep(2)


def retry_absent_start(row,data):
    """Retry the same admitted identity only when no native start might still arrive."""
    if retirement_route(data,row['destination']) != row['destination_route']:
        raise Held('cannot verify the destination of the original native start')
    listing = hc('exec','--on',row['destination'],'--','hc','ls','--all','--json')
    entries = json.loads(listing.stdout).get('terminals') if not listing.returncode else None
    if not isinstance(entries,list):
        raise Held('complete destination inventory unavailable; supervisor retains the launch')
    for entry in entries:
        local = entry.get('address') if isinstance(entry,dict) else None
        if not isinstance(local,str) or not re.fullmatch(r't[0-9a-z]+',local):
            raise Held('incomplete destination terminal identity; supervisor retains the launch')
        current = detail(row['destination']+'/'+local)
        if (current.get('address') not in (local,row['destination']+'/'+local) or not current.get('created_ms')
                or current.get('state') not in ('live','finished')):
            raise Held('incomplete destination native detail; supervisor retains the launch')
        if current.get('name') == row['successor_name'] or (current.get('labels') or {}).get('launch_id') == row['launch_id']:
            return False
    if row.get('start_state') not in ('admitted','refused'):
        raise Held('native start may still arrive; supervisor verifies its launch ID before any retry')
    advance(row,'prepared',start_state='absent')
    return True


def successor_proof(row):
    import worker_launch as wl
    parent = detail(row['parent_local'])
    if (parent.get('address') != row['parent_local'] or parent.get('state') != 'live'
            or parent.get('created_ms') != row['supervisor_birth']):
        raise Held('original successor supervisor unverified')
    native = wl.bound_terminal(row['successor_name'],row['destination'],row['launch_id'],subprocess.run)
    if not native or not native.get('created_ms'):
        raise Held('awaiting successor native birth')
    address = native['address']
    if row.get('successor') not in (None,address) or row.get('successor_birth') not in (None,native['created_ms']):
        raise Held('successor address or birth changed')
    if (native.get('parent') != row['native_parent'] or native.get('cwd') != str(Path(row['target_note']).parent.parent)
            or native.get('agent') != KIND[row['to']] or native.get('state') != 'live'
            or (native.get('labels') or {}).get('profile') != row['profile']):
        raise Held('successor checkout, profile or parent unverified')
    try:
        receipt = owner_receipt(address,native)
    except MissingLaunchReceipt:
        context = row.get('launch_context')
        if not context:
            raise Held('successor launch context unavailable')
        receipt = wl.restore_launch(context,native,subprocess.run)
    if (receipt.get('launch_id') != row['launch_id'] or receipt.get('provider') != row['to']
            or receipt.get('profile') != row['profile']):
        raise Held('successor launch receipt differs')
    # The target's own pickup command reads its local copy. Repair an interrupted
    # second receipt write, including after the hub receipt was already committed.
    local = target_receipt(address)
    if (local.get('created_ms'),local.get('launch_id')) != (native['created_ms'],row['launch_id']):
        from types import SimpleNamespace
        context = row.get('launch_context')
        if not context:
            raise Held('target receipt missing from the original admitted launch')
        stored = json.loads(wl.receipt_path(address).read_text())
        if not wl.capture_cleanup_receipt(SimpleNamespace(**context),stored,subprocess.run):
            raise Held('waiting for verified target-local receipt')
    return address,native['created_ms']


def destination_checkpoint(row):
    """Read native target-local ownership, Git and note together before retirement."""
    code = ("import sys,json;from pathlib import Path;sys.path.insert(0,str(Path.home()/'.agents/bin'));"
            "import subscription_switch as s;s.check_pickup_checkout(json.load(sys.stdin))")
    evidence = dict(pickup=pickup_record(row),note=row['target_note'],parent=row['native_parent'],
                    origin=row['source_origin'],profile=row['profile'],provider=row['to'])
    result = run_hc([hc_bin(),'exec','--on',row['destination'],'-i','--','python3','-c',code],
                            input=json.dumps(evidence),capture_output=True,text=True,timeout=90,env=quota_resume.child_env())
    if result.returncode:
        raise Held('destination checkout, pushed revision, note or receipt changed; retain both workers')


def check_pickup_checkout(evidence):
    import hashlib
    import worker_launch as wl
    pickup = evidence['pickup']
    note = Path(evidence['note']).resolve(strict=True)
    cwd = note.parent.parent
    receipt = json.loads(wl.receipt_path(pickup['terminal']).read_text())
    fields = dict(address=pickup['terminal'],created_ms=pickup['birth'],launch_id=pickup['launch_id'],
                  native_parent=evidence['parent'],cwd=str(cwd),profile=evidence['profile'],provider=evidence['provider'])
    if (any(receipt.get(k) != v for k,v in fields.items()) or note.parent.name != '.context'
            or json.loads(Path(str(note)+'.picked-up').read_text()) != pickup
            or hashlib.sha256(note.read_bytes()).hexdigest() != pickup['note_digest']):
        raise ValueError('destination pickup ownership or note differs')
    def git(*args):
        return subprocess.check_output(['git','-C',str(cwd),*args],text=True,timeout=15).strip()
    branch, head = pickup['branch'], pickup['head']
    if (git('branch','--show-current') != branch or git('rev-parse','HEAD') != head
            or git('remote','get-url','origin') != evidence['origin']
            or git('rev-parse','--symbolic-full-name','@{upstream}') != 'refs/remotes/origin/'+branch
            or git('rev-parse','@{upstream}') != head or git('status','--porcelain')
            or git('ls-remote','--exit-code','origin','refs/heads/'+branch).split() != [head,'refs/heads/'+branch]):
        raise ValueError('destination Git checkout or pushed revision differs')


def checked_send(address,birth,message,*,allow_working=False,before_send=None):
    native = detail(address)
    status = status_state(native)
    if (native.get('address') not in (address,address.rsplit('/',1)[-1]) or native.get('created_ms') != birth
            or native.get('state') != 'live' or status not in (('idle','working') if allow_working else ('idle',))):
        raise Held('native recipient is not accepting this notice; supervisor preserves its current turn')
    if before_send:
        before_send()
    result = hc('send','--json','--if',status,address,SENDER + message)
    response = json.loads(result.stdout or '{}') if not result.returncode else {}
    if type(response.get('turn')) is not int:
        raise Held('conditional native send unconfirmed; supervisor verifies recipient before retry')
    return response


def pickup_record(row):
    return dict(challenge=row['challenge'],launch_id=row['launch_id'],birth=row['successor_birth'],
                terminal=row['successor'].rsplit('/',1)[-1],note_digest=row['note_digest'],
                head=row['source_head'],branch=row['source_branch'])


def pending_retirements():
    return [r for r in sleep_rows().values() if r.get('pickup_verified')
            and (r['step'] in ('kill-requested','kill-sent','retired','assigned','notifying')
                 or r['step'] == 'closing' and not r.get('before_kill_request'))]


def retirement_route(data, host):
    import machine_allocator as alloc
    import worker_launch
    machine = alloc.machine_alias(data,host)
    if not machine:
        raise Held('unknown handover endpoint')
    _, native = worker_launch.targets(machine['name'],subprocess.run)
    pair = alloc.route_identity(machine,native,subprocess.run,time.monotonic()+6)
    if native != host or not pair:
        raise Held('handover endpoint core or user unverified')
    return list(pair)


def pending_cancellations(order):
    import machine_allocator as alloc
    active = order.get('event_id') if alloc.quiet_active(order) else None
    before_retirement = ('seen','requesting','asked','checkpointed','prepared','launching','launch-held','launched','awaiting-pickup','closing')
    return [r for r in sleep_rows().values() if r['sleep_order'] != active and r['step'] in before_retirement
            and (r['step'] != 'closing' or r.get('before_kill_request'))]


def write_target_stamp(row,suffix,stamp):
    code = ("import sys;from pathlib import Path;sys.path.insert(0,str(Path.home()/'.agents/bin'));"
            "import atomic_file;atomic_file.write_text(Path(sys.argv[1]),sys.argv[2],mode=0o600)")
    return hc('exec','--on',row['destination'],'--','python3','-c',code,row['target_note']+suffix,json.dumps(stamp))


def cancel_released_orders(data,order):
    for row in pending_cancellations(order):
        holder = row.get('successor') or row.get('successor_name')
        try:
            if row['step'] in ('launching','launch-held','launched','awaiting-pickup','closing'):
                if retirement_route(data,row['destination']) != row['destination_route']:
                    raise Held('successor route changed')
                stamp = dict(order=row['sleep_order'],source=row['address'],source_birth=row['source_birth'],
                             challenge=row['challenge'],launch_id=row['launch_id'])
                if write_target_stamp(row,'.cancelled',stamp).returncode:
                    raise Held('destination cancellation receipt unavailable')
                source = detail(row['address'])
                if (retirement_route(data,machine_of(row['address'])) != row['source_route']
                        or source.get('created_ms') != row['source_birth'] or source.get('state') != 'live'):
                    raise Held('original owner is unavailable; preserve both checkpoints')
                parked = hc('exec','--on',row['destination'],'--','cat',row['target_note']+'.parked')
                if parked.returncode == 0 and row.get('successor_birth') and json.loads(parked.stdout) == pickup_record(row):
                    successor_proof(row)
                    if row.get('cancel_notice_started'):
                        raise Held('cancellation notice outcome unknown; preserve the parked successor')
                    checked_send(row['successor'],row['successor_birth'],
                                'The fleet cancelled this handover. Preserve the checkout and end the paused worker. '
                                'The original worker retains the queue claim.',
                                before_send=lambda:advance(row,row['step'],cancel_notice_started=True))
            advance(row,'cancelled',pickup_verified=False,retained_owner=row['address'],paused_successor=holder,
                    next_action='Original worker retains the claim. The recorded successor supervisor verifies its birth and preserves unique work before closing the paused terminal.')
        except (Held,KeyError,ValueError,OSError,subprocess.SubprocessError) as exc:
            attempts = row.get('cancel_attempts',0)+1
            advance(row,'cancel-held' if attempts >= 3 else row['step'],cancel_attempts=attempts,
                    retained_owner=row['address'],paused_successor=holder,held=str(exc),
                    next_action='Verify the saved successor route and birth; preserve both checkouts under the original supervisor.')
    return bool(pending_cancellations(order))


def finish_retirements(data):
    """Complete a verified cutover after an interrupted close, queue update or release, even after wake."""
    import work_queue
    for row in pending_retirements():
        try:
            address = row['address']
            source,local = address.rsplit('/',1)
            if (retirement_route(data,source) != row['source_route']
                    or retirement_route(data,row['destination']) != row['destination_route']):
                raise Held('original handover endpoint changed')
            if row['step'] in ('closing','kill-requested','kill-sent'):
                listing = hc('exec','--on',source,'--','hc','ls','--all','--json')
                if listing.returncode:
                    raise Held('source inventory unavailable')
                # Include live shells and unclassified terminals. A filtered agent census cannot prove exit.
                terminals = json.loads(listing.stdout)['terminals']
                if not isinstance(terminals,list) or any(not isinstance(t,dict) or not t.get('address') for t in terminals):
                    raise Held('source inventory incomplete')
                matches = [t for t in terminals if t['address'] in (local,address)]
                reused = False
                if matches:
                    native = detail(address)
                    if (len(matches) != 1 or not native.get('created_ms') or native.get('state') not in ('live','finished')
                            or native.get('address') not in (local,address)):
                        raise Held('original source retirement unconfirmed')
                    reused = native['created_ms'] != row['source_birth']
                    if not reused and native['state'] == 'live':
                        import machine_allocator as alloc
                        order = alloc.read_quiet(alloc.quiet_order_path())
                        attempts = row.get('retirement_checks',0)+1
                        if (order.get('event_id') != row['sleep_order'] or not alloc.quiet_active(order)) and attempts >= 3:
                            advance(row,'retirement-held',retained_owner=row['address'],paused_successor=row['successor'],
                                    next_action='Verify original native retirement before releasing the paused successor; preserve both checkouts.')
                            continue
                        advance(row,row['step'],retirement_checks=attempts)
                        raise Held('original source is still live; successor stays paused')
                advance(row,'retired',source_reused=reused)
            expected = dict(pickup=pickup_record(row),retired=True,order=row['sleep_order'],
                            source=row['address'],source_birth=row['source_birth'])
            if row['step'] == 'retired':
                successor_proof(row)
                if row.get('source_origin'):
                    destination_checkpoint(row)
                completed = work_queue.transfer_owner(row)
                advance(row,'assigned',completed_claims=completed)
            completed = row.get('completed_claims') or []
            if completed and len(completed) == len(row['claims']):
                # Completion consumed the source claim while the successor was
                # parked. Publish cancellation, never permission to redo the task.
                cancel = dict(order=row['sleep_order'],source=address,source_birth=row['source_birth'],
                              challenge=row['challenge'],launch_id=row['launch_id'])
                if write_target_stamp(row,'.cancelled',cancel).returncode:
                    raise Held('completed source claim; successor cancellation receipt pending')
                parked = hc('exec','--on',row['destination'],'--','cat',row['target_note']+'.parked')
                if not parked.returncode and json.loads(parked.stdout) == expected['pickup']:
                    if row.get('completed_notice_started'):
                        raise Held('completion notice outcome unknown; preserve the parked successor')
                    checked_send(row['successor'],row['successor_birth'],
                                 'The original worker completed the task. Preserve the checkout and finish this parked worker.',
                                 before_send=lambda:advance(row,row['step'],completed_notice_started=True))
                advance(row,'source-completed',retained_owner=row['native_parent'],
                        next_action='The source completed the original queue claim; its parked successor preserves the checkout.')
                continue
            if completed:
                expected['completed_claims'] = completed
            accepted = row['target_note']+'.accepted'
            previous = hc('exec','--on',row['destination'],'--','cat',accepted)
            prior = None if previous.returncode else json.loads(previous.stdout)
            if prior != expected:
                if prior is not None and prior != expected['pickup']:
                    raise Held('existing successor release belongs to a different checkpoint')
                successor_proof(row)
                if row.get('source_origin'):
                    destination_checkpoint(row)
                if write_target_stamp(row,'.accepted',expected).returncode:
                    raise Held('verified successor release pending')
            parked = hc('exec','--on',row['destination'],'--','cat',row['target_note']+'.parked')
            resumed = hc('exec','--on',row['destination'],'--','cat',row['target_note']+'.resumed')
            if (not (resumed.returncode == 0 and json.loads(resumed.stdout) == expected['pickup'])
                    and parked.returncode == 0 and json.loads(parked.stdout) == expected['pickup']):
                if row['step']=='notifying':
                    raise Held('parked successor has an outstanding native resume notice')
                successor_proof(row)
                message = ('Your sleep handover has been released. If still paused, run '+pickup_command(row)+
                           ' once and continue only on success. If you already resumed, keep your current work.')
                # Record uncertain delivery before the native conditional send, so a
                # lost response never leads to a repeated submission.
                checked_send(row['successor'],row['successor_birth'],message,
                             before_send=lambda:advance(row,'notifying'))
            advance(row,'closed')
            import machine_allocator as alloc
            alloc.log_rows([dict(t='sleep-handover-retired',at=alloc.now(),order=row['sleep_order'],
                                 source=row['address'],birth=row['source_birth'],successor=row['successor'],
                                 successor_birth=row['successor_birth'])])
        except (Held,KeyError,ValueError,OSError,subprocess.SubprocessError) as exc:
            message = str(exc) if isinstance(exc,(ValueError,Held)) else type(exc).__name__
            attempts = row.get('held_checks',0)+1
            import machine_allocator as alloc
            current_order = alloc.read_quiet(alloc.quiet_order_path())
            released = current_order.get('event_id') != row['sleep_order'] or not alloc.quiet_active(current_order)
            if released and row['step'] in ('closing','kill-requested','kill-sent') and attempts >= 3:
                advance(row,'retirement-held',held=message,retained_owner=row['address'],
                        paused_successor=row.get('successor'),held_checks=attempts,
                        next_action='Original supervisor verifies the saved source route and birth. Preserve both checkouts and leave the successor parked.')
            elif row['step'] in ('retired','notifying','assigned') and attempts >= 3:
                advance(row,'release-held',held=message,retained_owner=row['successor'],held_checks=attempts,
                        next_action='The successor supervisor verifies the recorded queue disposition and parked terminal before continuing.')
            else:
                holder = row['successor'] if row['step'] in ('retired','assigned','notifying') else row['address']
                advance(row,row['step'],held=message,held_checks=attempts,retained_owner=holder,
                        paused_successor=row.get('successor'),
                        next_action='The recorded supervisor verifies the source retirement, queue claim and parked successor before release.')
    return bool(pending_retirements())


def sleep_step(order,row,term,info,receipt,target,data,scope):
    import hashlib, uuid
    address = row['address']
    if info.get('created_ms') != row['source_birth'] or status_state(info) not in ('idle','working','done'):
        raise Held('native source birth or human prompt requires its owner')
    if row['step'] in ('seen','requesting'):
        if row['step'] == 'seen':
            advance(row,'requesting',challenge=uuid.uuid4().hex,asked_turn=info.get('turn'))
        with active_sleep(order):
            result = checked_send(address,row['source_birth'],checkpoint_request(row),allow_working=True)
            sent_turn = result['turn']
            busy = result.get('status',status_state(info)) == 'working'
        advance(row,'asked',sent_turn=sent_turn,sent_while_working=busy)
        raise Held('waiting for the challenged checkpoint')
    if row['step'] == 'asked':
        try:
            ack = json.loads(ack_file(address))
        except ValueError:
            ack = {}
        sent_turn, ack_turn = row.get('sent_turn'), ack.get('turn') if isinstance(ack,dict) else None
        # A send to a busy worker may be consumed in its current or immediately
        # following turn. Stamp the turn at acknowledgement and require its exact end.
        permitted = (sent_turn,sent_turn + 1) if type(sent_turn) is int and row.get('sent_while_working') else (sent_turn,)
        if (type(ack_turn) is not int or ack_turn not in permitted
                or ack.get('challenge') != row['challenge'] or ack.get('birth') != row['source_birth']
                or ack.get('terminal') != address.rsplit('/',1)[-1] or status_state(info) not in ('idle','done')
                or info.get('turn') != ack_turn + 1):
            raise Held('awaiting fresh checkpoint acknowledgement from the source owner')
        advance(row,'checkpointed',note=ack['note'],checkpoint_turn=ack_turn + 1)
    if info.get('turn') != row.get('checkpoint_turn') or status_state(info) not in ('idle','done'):
        raise Held('source has resumed work; retain its owner')
    payload = source_checkpoint(term,info,row['note'],receipt,order['event_id'])
    if row.get('source_head') and (payload['head'],payload['branch']) != (row['source_head'],row['source_branch']):
        raise Held('source revision changed; retain both workers')
    if row['step'] == 'checkpointed':
        profile,boundary,platform,constraints = destination_task(row,receipt,payload,target,data)
        payload['sleep_order'] = True
        parents = supervisor_binding(row,info,receipt,scope)
        with active_sleep(order):
            target_note = install_checkpoint(payload,row['destination'])
        advance(row,'prepared',target_note=target_note,source_head=payload['head'],source_branch=payload['branch'],source_origin=payload['origin'],
                note_digest=hashlib.sha256(payload['note'].encode()).hexdigest(),launch_id=uuid.uuid4().hex,
                successor_name='sleep-'+row['challenge'][:16],profile=profile,destination_route=retirement_route(data,row['destination']),
                source_route=retirement_route(data,machine_of(address)),**parents)
    live_supervisors(row)
    if row['step'] == 'launching':
        retry_absent_start(row,data)
    if row['step'] == 'prepared':
        profile,boundary,platform,constraints = destination_task(row,receipt,payload,target,data)
        with active_sleep(order):
            result = launch_sleep_successor(row,profile,boundary,platform,constraints,scope)
        advance(row,'launched',successor=result)
    # A crash after native start but before saving its address is recovered by its
    # unique native label; a name match or a second unverified launch cannot substitute.
    successor,birth = successor_proof(row)
    if row['step'] in ('launching','launched'):
        advance(row,'awaiting-pickup',successor=successor,successor_birth=birth)
    pickup = hc('exec','--on',row['destination'],'--','cat',row['target_note']+'.picked-up')
    if pickup.returncode:
        parked = hc('exec','--on',row['destination'],'--','cat',row['target_note']+'.parked')
        late = dict(phase='receipt',challenge=row['challenge'],launch_id=row['launch_id'],terminal=successor.rsplit('/',1)[-1],birth=birth)
        if not row.get('receipt_prompted') and parked.returncode == 0 and json.loads(parked.stdout)==late:
            checked_send(successor,birth,'Your native receipt is ready. From the transferred checkout run '+
               pickup_command(row,900)+' once. On cancellation, preserve the checkout and finish this worker.',
               before_send=lambda:advance(row,row['step'],receipt_prompted=True))
        raise Held('awaiting successor pickup from its recorded supervisor')
    expected = pickup_record(row)
    if json.loads(pickup.stdout) != expected:
        raise Held('pickup proof differs from the expected note, branch or native worker')
    with active_sleep(order):
        current = detail(address)
        if (current.get('created_ms') != row['source_birth'] or current.get('turn') != row['checkpoint_turn']
                or current.get('parent') != info['parent'] or status_state(current) not in ('done','idle')):
            raise Held('source native ownership changed before retirement')
        current_payload = source_checkpoint(term,current,row['note'],receipt,order['event_id'])
        if ((current_payload['head'],current_payload['branch']) != (row['source_head'],row['source_branch'])
                or hashlib.sha256(current_payload['note'].encode()).hexdigest() != row['note_digest']):
            raise Held('source checkpoint changed before retirement')
        live_supervisors(row)
        successor_proof(row)
        import work_queue
        claims = work_queue.owned_claims(row['address'])
        source_route = retirement_route(data,machine_of(address))
        destination_route = retirement_route(data,row['destination'])
        import machine_allocator as alloc
        if not alloc.quiet_active(order):
            raise Held('sleep interval ended before source retirement')
        if destination_route != row['destination_route'] or source_route != row['source_route']:
            raise Held('handover endpoint changed before retirement')
        # Older in-flight rows reconstruct the origin only from the fresh source proof.
        if row.get('source_origin',current_payload['origin']) != current_payload['origin']:
            raise Held('original source repository changed before retirement')
        row['source_origin'] = current_payload['origin']
        advance(row,'closing',before_kill_request=True,pickup_verified=True,claims=claims,
                source_route=source_route,destination_route=destination_route)
        advance(row,'kill-requested')
        try:
            successor_proof(row)
            destination_checkpoint(row)
        except (Held,KeyError,ValueError,OSError,subprocess.SubprocessError):
            advance(row,'awaiting-pickup',pickup_verified=False)
            raise
        final = detail(address)
        if (not alloc.quiet_active(order) or final.get('created_ms') != row['source_birth']
                or final.get('turn') != row['checkpoint_turn']
                or final.get('parent') != current.get('parent') or status_state(final) not in ('done','idle')):
            advance(row,'awaiting-pickup',pickup_verified=False)
            raise Held('source resumed before retirement')
        if hc('kill',address).returncode:
            raise Held('source retirement unconfirmed')
        advance(row,'kill-sent')
        # Even a successful kill response is not independent evidence of native exit.
        # Reconcile the exact birth from the original machine's complete inventory.


HANDOVER_GAP_S = 60       # one look at the quiet machine a minute at most
HANDOVER_S = 1800         # a move not begun half an hour after his order stays undone until the machine wakes
MOVING = ('prepared','launching','launched','awaiting-pickup','closing')   # two terminals may exist: this one is always finished


def end_handover(order, **said):
    """The order stands; only its move is over. A newer order keeps its own."""
    import fcntl
    import machine_allocator as alloc
    path = alloc.quiet_order_path()
    with open(str(path)+'.lock','a') as file:
        fcntl.flock(file,fcntl.LOCK_EX)
        current = alloc.read_quiet(path)
        if current.get('event_id') == order['event_id'] and current.get('handover_pending'):
            current['handover_pending'] = False
            alloc._write_rows(path,current)
            if said:
                alloc.log_rows([dict(t='sleep-handover-ended',at=alloc.now(),order=order['event_id'],**said)])


def looked_at():
    return quota_resume.state() / 'sleep-handover-looked'


def cmd_sleep_handover(args):
    import machine_allocator as alloc
    with alloc.for_his_order():
        return hand_over(args)


def hand_over(args):
    import machine_allocator as alloc
    import worker_launch as wl
    import fcntl
    data = alloc.read_registry()
    order = alloc.read_quiet(alloc.quiet_order_path())
    if not alloc.quiet_active(order) and not pending_retirements() and not pending_cancellations(order):
        print('No sleep order stands, so there is nothing to hand over. His words become an order with '
              'machine_allocator.py sleep-order.')
        return 0
    if alloc.this_role(data) != 'orchestrator':
        return alloc.REFUSED
    source = alloc.machine_alias(data,order.get('machine')) if order else None
    target = alloc.machine_alias(data,order.get('destination')) if order else None
    if not source and alloc.quiet_active(order):
        print('Sleep handover retained: source is missing from the machine registry.')
        return alloc.BUSY
    destination = (target or {}).get('herdr') or order.get('destination')
    with open(quota_resume.state() / 'switch.lock','a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return alloc.BUSY
        cancellation_pending = cancel_released_orders(data,order)
        if not alloc.quiet_active(order):
            return alloc.BUSY if finish_retirements(data) or cancellation_pending else 0
        # 25 Dec 2026: three stopped workers kept a move open, so the machine he slept beside was asked 2,715 times in seven hours.
        moves = sleep_rows(order).values()
        since = time.time() - (order.get('ordered_at') or 0)
        shut = since > alloc.ORDER_REACH_S   # the door is shut (alloc.closed): what is still open goes on when he is awake
        if shut or not order.get('delivery_pending') and since > HANDOVER_S and not any(r['step'] in MOVING for r in moves):
            stay = sorted(r['address'] for r in moves if r['step'] not in ('closed','source-completed'))
            end_handover(order,remaining=stay)
            print('Sleep handover over: '+(', '.join(stay) or 'nothing')+' stays there, stopped, until the machine wakes.')
            return alloc.BUSY if not shut and finish_retirements(data) else 0
        try:
            _, native_source = wl.targets(source['name'],subprocess.run)
        except ValueError:
            print('Sleep handover retained: source core and user are unverified.')
            return alloc.BUSY
        if target:
            try:
                _, destination = wl.targets(target['name'],subprocess.run)
            except ValueError:
                target = None
        looked_at().touch()
        listing = hc('exec','--on',native_source,'--','hc','ls','--all','--json')
        if listing.returncode:
            alloc.log_rows([dict(t='sleep-handover-held',at=alloc.now(),reason='source inventory unavailable')])
            return alloc.BUSY
        known = sleep_rows(order)
        ordinary = progress()
        visible = set()
        for term in json.loads(listing.stdout)['terminals']:
            local = term.get('address','')
            if (not local or '/' in local or term.get('state','live')!='live' or term.get('agent') not in KIND.values()):
                continue
            address = native_source+'/'+local
            info = detail(address)
            birth = info.get('created_ms') or term.get('created_ms')
            key = (address,birth)
            visible.add(key)
            row = known.get(key) or dict(address=address, source_birth=birth, sleep_order=order['event_id'],
                    destination=destination,to=next(p for p,k in KIND.items() if k==term['agent']),step='seen')
            if key not in known:
                advance(row,'seen')
            if row['step']=='launch-held':
                # A late matching birth can be recovered. A held start is never reissued.
                if not wl.bound_terminal(row['successor_name'],row['destination'],row['launch_id'],subprocess.run):
                    continue
                advance(row,'launching',start_state='inflight',start_checks=0)
            if row['step'] in ('closed','source-completed','kill-requested','kill-sent','retired','assigned','notifying','release-held','retirement-held'):
                continue
            try:
                prior = ordinary.get(address,{})
                if prior and prior.get('step') != 'closed' and prior.get('source_birth') in (None,birth):
                    raise Held('ordinary migration already owns this source checkpoint')
                if not birth or is_orchestrator(term,info) or status_state(info) not in ('working','idle','done'):
                    raise Held('source native ownership or human prompt requires its owner')
                if row['destination'] != destination or (not target and row['step'] not in ('seen','requesting','asked','checkpointed')):
                    raise Held('destination native route unverified or changed')
                receipt = owner_receipt(address,info)
                scope = (str(getattr(args,'root',None) or Path.cwd()),args.session) if getattr(args,'session',None) else None
                sleep_step(order,row,dict(term,address=address),info,receipt,target,data,scope)
            except (Held, ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
                reason = str(exc) if isinstance(exc,(ValueError,Held)) else type(exc).__name__+': verify source checkpoint and destination'
                attempts = row.get('start_checks',0) + 1 if row['step']=='launching' else 0
                step = 'launch-held' if attempts >= 3 else row['step']
                advance(row,step,held=reason,start_checks=attempts,retained_owner=address,
                        next_action=('Original supervisor verifies the saved native launch identity and both checkouts before retrying.'
                                     if attempts else 'The original supervisor verifies the checkpoint and recorded reason before proceeding.'))
                print(address+': '+reason)
        pending_releases = finish_retirements(data)
        known = sleep_rows(order)
        closed = sum(row['step']=='closed' and bool(row.get('pickup_verified')) for row in known.values())
        completed = sum(row['step']=='source-completed' for row in known.values())
        remaining = len(known)-closed-completed
        gate_delivered = not order['delivery_pending']
        complete = gate_delivered and not remaining
        alloc.log_rows([dict(t='sleep-handover-census',at=alloc.now(),source=source['name'],order=order['event_id'],
                             census=len(known),observed=len(visible),verified_push_pickup=closed,completed_source_claims=completed,remaining=remaining,
                             gate_delivered=gate_delivered,complete=complete,owners_verified=complete and closed>0)])
        print(f'Sleep handover: {closed} verified, {completed} already completed, {remaining} retained, gate delivered={gate_delivered}.')
        if complete:
            end_handover(order)
        return 0 if complete and not pending_releases and not cancellation_pending else alloc.BUSY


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
        if (cwd.is_relative_to(quota_resume.home()) or receipt.get('needs') not in ('any', 'linux')
                or receipt.get('placement_reason') or (info.get('labels') or {}).get('mac-only')):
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
base = (Path.home()/d['relative_repo']).resolve()
if not base.is_dir() or git(base,'remote','get-url','origin') != d['origin']:
    raise SystemExit('remote repository identity unavailable')
git(base,'fetch','--quiet','origin','refs/heads/'+d['branch']+':refs/remotes/origin/'+d['branch'])
git(base,'merge-base','--is-ancestor',d['head'],'FETCH_HEAD')
if d.get('sleep_order') and git(base,'rev-parse','FETCH_HEAD') != d['head']:
    raise SystemExit('pushed branch changed before transfer')
dest = base/'.claude'/'worktrees'/('rebalance-'+d['key'])
marker = dest/'.context'/'rebalance-owner.json'
# Record the destination claim before Git can expose the worktree. A retry can
# identify the registered checkout even if the process died before writing its note.
claim = Path(git(base,'rev-parse','--path-format=absolute','--git-common-dir'))/'migration-claims'/d['key']
identity = dict(key=d['key'],dest=str(dest),branch=d['branch'],head=d['head'])
if not claim.exists():
    if dest.exists() and (not marker.is_file() or json.loads(marker.read_text()) != {'key':d['key']}):
        raise SystemExit('unclaimed target exists; preserve it')
    import tempfile
    claim.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=claim.parent,mode='w') as temp:
        json.dump(identity,temp); temp.flush(); os.fsync(temp.fileno())
        try: os.link(temp.name,claim)
        except FileExistsError: pass
if json.loads(claim.read_text()) != identity:
    raise SystemExit('different destination claim; preserve it')
if dest.exists():
    checkout = 'worktree '+str(dest)+'\nHEAD '+d['head']+'\nbranch refs/heads/'+d['branch']
    if (dest.is_symlink() or checkout not in git(base,'worktree','list','--porcelain').split('\n\n')
            or git(dest,'rev-parse','--show-toplevel') != str(dest)
            or marker.exists() and json.loads(marker.read_text()) != {'key':d['key']}
            or git(dest,'status','--porcelain','--untracked-files=no')):
        raise SystemExit('target checkout differs from the journal; preserve it')
branch = git(base,'show-ref','--verify','--hash','refs/heads/'+d['branch']) if subprocess.run(
    ['git','-C',str(base),'show-ref','--verify','--quiet','refs/heads/'+d['branch']],capture_output=True).returncode == 0 else ''
if branch and branch != d['head']:
    raise SystemExit('existing target branch differs; no reset permitted')
if not dest.exists():
    git(base,'worktree','add',str(dest),d['branch']) if branch else git(base,'worktree','add','-b',d['branch'],str(dest),d['head'])
tracking = subprocess.run(['git','-C',str(dest),'rev-parse','--symbolic-full-name','@{upstream}'],
                          capture_output=True,text=True)
expected = 'refs/remotes/origin/'+d['branch']
if tracking.returncode:
    git(dest,'branch','--set-upstream-to='+expected,d['branch'])
elif tracking.stdout.strip() != expected:
    raise SystemExit('existing target branch tracks a different upstream')
note = dest/'.context'/d['note_name']
note.parent.mkdir(exist_ok=True)
if not d.get('sleep_order') and Path(str(note)+'.picked-up').exists():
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


def note_checkout(start, note):
    """The checkout whose .context holds this note: the folder the chat started in, or a registered worktree of the same
    repository, where most workers do their work. None for any other place."""
    import subprocess
    from pathlib import Path
    start = Path(start).resolve()
    listed = subprocess.run(['git','-C',str(start),'worktree','list','--porcelain'],capture_output=True,text=True,timeout=30).stdout
    trees = [start, *(Path(line[9:]).resolve() for line in listed.splitlines() if line.startswith('worktree '))]
    return next((tree for tree in trees if Path(note).resolve().is_relative_to(tree / '.context')), None)


def checkpoint_payload(cwd, note, key):
    import re
    import subprocess
    from pathlib import Path
    cwd = note_checkout(cwd, note)
    path = Path(note).resolve()
    if not cwd or path.stat().st_size > 1024 * 1024:
        raise ValueError('checkpoint note outside the owned worktree or too large')
    def git(*args):
        return subprocess.run(['git','-C',str(cwd),*args],check=True,capture_output=True,text=True,timeout=30).stdout.strip()
    branch, head = git('symbolic-ref','--short','HEAD'), git('rev-parse','HEAD')
    if (git('status','--porcelain') or git('rev-parse','@{upstream}') != head
            or git('rev-parse','--symbolic-full-name','@{upstream}') != 'refs/remotes/origin/'+branch):
        raise ValueError('checkpoint has dirty or unpushed work')
    origin = git('remote','get-url','origin')
    if re.search(r'://[^/]*@',origin):
        raise ValueError('origin contains user information')
    common = Path(git('rev-parse','--path-format=absolute','--git-common-dir')).parent
    relative = common.relative_to(Path.home().resolve())
    if relative.parts[0] in ('.agents','.codex','.claude'):
        raise ValueError('home config cannot move')
    payload = dict(relative_repo=str(relative), origin=origin, branch=branch, head=head,
                   key=key,
                   note_name=path.name, note=path.read_text())
    return payload


def source_checkpoint(term, info, note, receipt=None, generation=None):
    """Read only the owned checkout on its native host; a dirty or unpushed source stays in place."""
    import hashlib
    import worker_launch
    receipt = receipt or json.loads(worker_launch.receipt_path(term['address']).read_text())
    key = hashlib.sha256((term['address']+str(info['created_ms'])+(generation or '')).encode()).hexdigest()[:16]
    source = machine_of(term['address'])
    if source:
        import inspect
        code = inspect.getsource(note_checkout) + '\n' + inspect.getsource(checkpoint_payload) + '\nimport json, sys\nprint(json.dumps(checkpoint_payload(*json.load(sys.stdin))))'
        result = run_hc([hc_bin(), 'exec', '--on', source, '-i', 'python3', '-c', code],
                                input=json.dumps([receipt['cwd'], note, key]), capture_output=True,
                                text=True, timeout=180, env=quota_resume.child_env())
        if result.returncode:
            raise ValueError('source checkpoint is not clean and pushed')
        return json.loads(result.stdout)
    return checkpoint_payload(receipt['cwd'], note, key)


def prepare_remote_checkpoint(term, info, note, destination, with_revision=False):
    """Create or verify the owned destination worktree against the source's pushed commit."""
    payload = source_checkpoint(term, info, note)
    return install_checkpoint(payload, destination, with_revision)


def install_checkpoint(payload, destination, with_revision=False):
    result = run_hc([hc_bin(),'exec','--on',destination,'-i','--','python3','-c',REMOTE_CHECKPOINT],
                            input=json.dumps(payload),capture_output=True,text=True,timeout=180,
                            env=quota_resume.child_env())
    if result.returncode:
        raise ValueError('remote worktree refused; old owner retained')
    target_note = json.loads(result.stdout)['note']
    return (target_note, payload['head'], payload['branch']) if with_revision else target_note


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
    pending = next((r for a,r in progress().items() if r.get('destination') and not r.get('sleep_order') and r.get('step') != 'closed'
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
        action = 'sleep-handover' if pending_sleep_handover() else 'rebalance'
        proc = subprocess.Popen([sys.executable,str(Path(__file__).resolve()),action],
                                stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True,
                                env=quota_resume.child_env())
    return proc.pid


def pending_sleep_handover(order=None):
    import machine_allocator as alloc
    if order is None:
        order = alloc.read_quiet(alloc.quiet_order_path())
    if order and alloc.quiet_active(order) and time.time() - (order.get('ordered_at') or 0) > alloc.ORDER_REACH_S:
        return bool(order.get('handover_pending'))   # one pass ends it; the rest waits until he is awake
    due = looked_at().stat().st_mtime + HANDOVER_GAP_S <= time.time() if looked_at().exists() else True
    return bool(order and ((order.get('handover_pending') and alloc.quiet_active(order) and due) or pending_retirements() or pending_cancellations(order)))


def pending_rebalance():
    return any(r.get('destination') and not r.get('sleep_order') and r.get('step') != 'closed' for r in progress().values())


def cmd_overlays(args) -> int:
    out = hc('machine', 'ls', '--json')
    try:
        import machine_allocator
        machines = [m['name'] for m in json.loads(out.stdout).get('machines', []) if m.get('state') == 'connected' and m['name'] not in machine_allocator.left_alone()]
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
    p = sub.add_parser('receipt-profile-migrate',help='verify and stamp an existing native worker’s original profile')
    p.add_argument('--terminal',required=True)
    p.add_argument('--birth',required=True,type=int)
    p.set_defaults(fn=lambda args:print(json.dumps(upgrade_receipt_profile(args.terminal,args.birth))) or 0)
    p = sub.add_parser('sleep-ack',help='acknowledge the checkpoint from its working native turn')
    p.add_argument('--challenge',required=True)
    p.add_argument('--birth',required=True,type=int)
    p.add_argument('--note',required=True)
    p.set_defaults(fn=cmd_sleep_ack)
    p = sub.add_parser('pickup', help='confirm reading the transferred checkpoint on its native successor')
    for flag in ('note','challenge','launch-id','head','branch'):
        p.add_argument('--'+flag,required=True)
    p.add_argument('--wait-seconds',type=int,default=0)
    p.set_defaults(fn=cmd_pickup)
    sub.add_parser('sleep-handover', help='checkpoint and transfer verified workers from the quiet machine').set_defaults(fn=cmd_sleep_handover)
    sub.add_parser('overlays').set_defaults(fn=cmd_overlays)
    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == '__main__':
    sys.exit(main())
