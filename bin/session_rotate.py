#!/usr/bin/env python3
"""Rotate a long-running agent session in place: a fresh process, the same conversation, the same Herdr terminal.

WHY: Simon, 2026-12-21: "when the computer is under heavy load, then I am hardly able to even scroll the terminal
for the orchestrator ... maybe we should just like restart it, but give it to another agent so it restarts it
gracefully. With no loose ends". The orchestrator's Claude Code process had run 15.7 days (1.8 GB footprint, 29 CPU
hours, 40 compactions, a 550 MB transcript). Claude Code's own fix for a slow, memory-heavy session is to restart the
process and continue the conversation (code.claude.com/docs/en/troubleshooting#high-cpu-or-memory-usage); its
fullscreen renderer never trims its message list at compaction (anthropics/claude-code#111647). Measured here: a fresh
process resuming a copy of that 550 MB transcript took 31 s at load ~100 and peaked at 437 MB.

Resuming the SAME session id keeps every session-keyed record (obligations, scheduled tasks, reply watches, the ask
watch, decision orders) with its owner, so nothing has to be re-owned; the checkpoint note is the belt and braces
the fresh process reads first.

  session_rotate.py due [--json]                 live shell-hosted agents over a threshold (age or memory)
  session_rotate.py rotate <address> [--dry-run] [--no-compact] [--ack-wait S] [--step-wait S] [--pickup-wait S]
  session_rotate.py start-due                    detached rotate of the first due agent; bin/machine_allocator.py
                                                 fill calls it at every orchestrator turn boundary

Steps (state/quota/rotations.jsonl, so a re-run continues where one stopped; state/quota/switch.lock serializes it
with subscription migrations):
  asked       the agent finishes its atomic step, commits and pushes WIP, writes <cwd>/.context/resume-rotate.md
              (open obligations, live workers, PRs, scheduled tasks, reply watches, next action) and acks
              `ROTATE-READY <note> SESSION <session id>`, or `ROTATION DEFERRED <reason>` during a live walk,
              preview or pairing with Simon, or within 10 minutes of his last typed message.
  ready       the ack is read once the turn ends (`hc wait`).
  compacted   `/compact <focus>` so the resumed context starts lean (skipped by --no-compact).
  exited      `/exit` (Claude) or `/quit` (Codex); the terminal's shell must be in the foreground again.
  relaunched  `clear && <launcher> --resume <id>` (Codex: `resume <id>`) typed into that shell.
  confirmed   the successor gets a `[from session-rotate]` brief and creates <note>.picked-up.
Only a terminal whose own program is a shell (role agents started by Herdr) rotates in place; an `hc run` worker
ends with its program, so `due` skips it and `rotate` refuses it. Nothing is ever killed: a step that does not
complete stops the rotation, records it and prints the exact resume command.

Standard library only. SESSION_ROTATE_HC overrides the hc binary, SESSION_ROTATE_PS the process table, for tests.
"""
# mainstream: {"capability":"session-rotation","option":"anthropics/claude-code","selected":"anthropics/claude-code","adoption":{"kind":"stars","value":159601,"source":"https://github.com/anthropics/claude-code"},"maintenance":{"at":"2026-12-17","source":"https://github.com/anthropics/claude-code/releases","event":"Claude Code v2.1.352 released 2026-12-17"},"decision":{"kind":"extend"}}
# Closest checked: Claude Code's own `--resume`/`--continue` and `/compact` do the restart and the context work (used
# here); tmux-resurrect (bruno-/tmux-resurrect, 12k stars) restores panes after a reboot but not an agent's
# checkpoint handshake; bin/subscription_switch.py migrate moves an agent to a NEW terminal and session, which would
# orphan every session-keyed record, so this extends its ack/lock pattern for an in-place restart.
from __future__ import annotations

import argparse
import fcntl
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

# Thresholds. Claude Code warns at a 2.5 GB heap (troubleshooting page above); rotate well before it. Three days
# is where the measured orchestrator was already past 1 GB resident.
ROTATE_AGE_H = 72
ROTATE_RSS_MB = 1536
COOLDOWN_H = 6            # a deferred or stopped rotation is not retried sooner
SHELLS = {'zsh', 'bash', 'sh', 'fish', 'dash'}
LAUNCHER = {'claude-code': 'claude-launch.py', 'codex': 'codex-launch.py'}
EXIT = {'claude-code': '/exit', 'codex': '/quit'}
READY = re.compile(r'ROTATE-READY (/\S+\.md) SESSION ([0-9A-Za-z][\w-]{7,})')
DEFERRED = re.compile(r'ROTATION DEFERRED\b[: ]*(.*)')
TERMINAL_STEPS = ('confirmed', 'deferred', 'stopped')


def hc(*args, timeout=60):
    return subprocess.run([os.environ.get('SESSION_ROTATE_HC') or 'hc', *args], capture_output=True, text=True,
                          timeout=timeout, env=quota_resume.child_env())


def detail(address: str) -> dict:
    out = hc('get', address, timeout=15)
    try:
        return json.loads(out.stdout) if out.returncode == 0 else {}
    except ValueError:
        return {}


def terminals() -> list:
    out = hc('ls', '--json')
    try:
        return json.loads(out.stdout).get('terminals', []) if out.returncode == 0 else []
    except ValueError:
        return []


def state_of(info: dict) -> str:
    status = info.get('status')
    return (status.get('state') if isinstance(status, dict) else status) or ''


def machine_of(address: str):
    return address.split('/', 1)[0] if '/' in address else None


def ledger() -> Path:
    return quota_resume.state() / 'rotations.jsonl'


def record(**row) -> dict:
    row = {'at': int(quota_resume.now()), **row}
    with open(ledger(), 'a') as fh:
        fh.write(json.dumps(row) + '\n')
    return row


def latest() -> dict:
    """Latest row per terminal address."""
    rows = {}
    try:
        for line in ledger().read_text().splitlines():
            row = json.loads(line)
            rows[row['address']] = row
    except (OSError, ValueError, KeyError):
        pass
    return rows


def shell_hosted(info: dict) -> bool:
    argv = info.get('argv') or []
    return bool(argv) and Path(argv[0]).name.lstrip('-') in SHELLS


def foreground_is_shell(info: dict) -> bool:
    fg = (info.get('foreground') or {}).get('argv') or []
    return bool(fg) and Path(fg[0]).name.lstrip('-') in SHELLS


def process_table(machine=None) -> list:
    """[(pid, ppid, rss_kb, elapsed_s)] from ps on the terminal's machine."""
    fixture = os.environ.get('SESSION_ROTATE_PS')
    if fixture:
        text = Path(fixture).read_text()
    elif machine:
        out = hc('exec', '--on', machine, '--', 'ps', '-Ao', 'pid=,ppid=,rss=,etime=', timeout=60)
        text = out.stdout if out.returncode == 0 else ''
    else:
        out = subprocess.run(['ps', '-Ao', 'pid=,ppid=,rss=,etime='], capture_output=True, text=True, timeout=30)
        text = out.stdout
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit():
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), etime_seconds(parts[3])))
    return rows


def etime_seconds(text: str) -> int:
    """ps etime ([[dd-]hh:]mm:ss) in seconds."""
    days, _, rest = text.rpartition('-')
    parts = [int(p) for p in rest.split(':') if p.isdigit()]
    while len(parts) < 3:
        parts.insert(0, 0)
    return int(days or 0) * 86400 + parts[-3] * 3600 + parts[-2] * 60 + parts[-1]


def agent_metrics(info: dict, table: list) -> dict:
    """The foreground agent's age (its launcher's elapsed time) and its largest resident process, children included."""
    pid = (info.get('foreground') or {}).get('pid')
    if not pid:
        return {}
    children, own = {}, {}
    for p, pp, rss, age in table:
        children.setdefault(pp, []).append(p)
        own[p] = (rss, age)
    if pid not in own:
        return {}
    seen, stack = [], [pid]
    while stack:
        p = stack.pop()
        seen.append(p)
        stack.extend(children.get(p, []))
    return {'age_h': round(own[pid][1] / 3600, 1), 'rss_mb': max(own[p][0] for p in seen if p in own) // 1024}


def due(now=None, terms=None) -> list:
    """[{address, agent, age_h, rss_mb, reason}] for live shell-hosted agents over a threshold, not in cooldown."""
    now = now or quota_resume.now()
    rows, tables, out = latest(), {}, []
    for term in terms if terms is not None else terminals():
        if term.get('agent') not in LAUNCHER or term.get('state', 'live') != 'live':
            continue
        address = term['address']
        last = rows.get(address) or {}
        if last and last.get('step') not in TERMINAL_STEPS:
            continue  # a rotation of it is in flight
        if last and now - last.get('at', 0) < COOLDOWN_H * 3600:
            continue
        info = detail(address)
        if not shell_hosted(info) or foreground_is_shell(info):
            continue
        machine = machine_of(address)
        if machine not in tables:
            tables[machine] = process_table(machine)
        got = agent_metrics(info, tables[machine])
        if not got:
            continue
        reasons = ([f"age {got['age_h']} h >= {ROTATE_AGE_H} h"] if got['age_h'] >= ROTATE_AGE_H else []) + \
                  ([f"memory {got['rss_mb']} MB >= {ROTATE_RSS_MB} MB"] if got['rss_mb'] >= ROTATE_RSS_MB else [])
        if reasons:
            out.append({'address': address, 'agent': term['agent'], **got, 'reason': '; '.join(reasons)})
    return out


def instruction(address: str) -> str:
    ack = '~/.agents/state/quota/acks/' + address.split('/')[-1]
    return ('SESSION ROTATION (bin/session_rotate.py, Simon\'s standing order to keep long sessions lean): this '
            'terminal restarts its agent process in place and resumes this same conversation. If you are in a live '
            'walk, preview or pairing with Simon, or he typed to you in the last 10 minutes, run `mkdir -p '
            '~/.agents/state/quota/acks && echo "ROTATION DEFERRED <reason>" > %s`, reply with that line and carry '
            'on. Otherwise finish only your current atomic step, then: 1) commit and push all WIP; 2) write <your '
            'cwd>/.context/resume-rotate.md with every open obligation (`python3 ~/.agents/bin/obligations.py '
            'status`), every live worker you own (hc ls), each PR with its URL and next action, scheduled tasks, '
            'reply watches, background jobs and your exact next action; 3) run `mkdir -p ~/.agents/state/quota/acks '
            '&& echo "ROTATE-READY <absolute note path> SESSION $CLAUDE_CODE_SESSION_ID$CODEX_THREAD_ID" > %s` and '
            'reply with that same line. Start nothing new; the restart follows.' % (ack, ack))


def compact_focus(note: str) -> str:
    return ('/compact Keep every open obligation, live worker, PR, scheduled task, reply watch and the next action; '
            'the full checkpoint is ' + note)


def pickup_brief(note: str) -> str:
    return ('[from session-rotate] This session was rotated in place to a fresh process (same conversation). First '
            'action: run `touch %s`. Then read %s, run `python3 ~/.agents/bin/obligations.py status`, re-check live '
            'workers with hc ls and continue from the note\'s next action.' % (shlex.quote(note + '.picked-up'), note))


def relaunch_command(info: dict, agent: str, session: str) -> str:
    fg = (info.get('foreground') or {}).get('argv') or []
    launcher = next((a for a in fg if a.endswith('-launch.py')), str(HERE / LAUNCHER[agent]))
    resume = ['--resume', session] if agent == 'claude-code' else ['resume', session]
    return 'clear && ' + shlex.join([launcher, *resume])


def file_exists(machine, path: str) -> bool:
    if machine:
        return hc('exec', '--on', machine, '--', 'test', '-e', path, timeout=60).returncode == 0
    return os.path.exists(path)


def ack_text(address: str) -> str:
    local, machine = address.split('/')[-1], machine_of(address)
    if machine:
        out = hc('exec', '--on', machine, '--', 'cat', '.agents/state/quota/acks/' + local)
        return out.stdout if out.returncode == 0 else ''
    try:
        return (quota_resume.home() / 'state' / 'quota' / 'acks' / local).read_text()
    except OSError:
        return ''


def clear_ack(address: str) -> None:
    local, machine = address.split('/')[-1], machine_of(address)
    if machine:
        hc('exec', '--on', machine, '--', 'rm', '-f', '.agents/state/quota/acks/' + local)
    else:
        (quota_resume.state() / 'acks' / local).unlink(missing_ok=True)


def wait_until(predicate, seconds: float, address: str) -> bool:
    """True once predicate() holds; each round blocks on the terminal's own turn end (`hc wait`), never a poll."""
    deadline = time.time() + seconds
    while not predicate():
        left = deadline - time.time()
        if left <= 0:
            return False
        started = time.time()
        hc('wait', address, '--timeout', str(max(1, min(30, int(left)))), timeout=90)
        if time.time() - started < 1:
            time.sleep(min(1.0, max(0.0, deadline - time.time())))  # hc returned at once: an idle terminal
    return True


def idle(address: str) -> bool:
    return state_of(detail(address)) in ('idle', 'done')


def stop(address: str, why: str, **facts) -> int:
    record(address=address, step='stopped', reason=why, **facts)
    hint = ('; resume by typing in its shell: ' + facts['command']) if facts.get('command') else ''
    print('rotate %s: stopped: %s%s' % (address, why, hint))
    return 1


def rotate(address: str, dry=False, compact=True, ack_wait=1800, step_wait=900, pickup_wait=600) -> int:
    info = detail(address)
    agent = next((t.get('agent') for t in terminals() if t.get('address') == address), '')
    if agent not in LAUNCHER or not info:
        print('rotate %s: not a live Claude Code or Codex terminal' % address)
        return 1
    if not shell_hosted(info):
        print('rotate %s: its program is the agent itself (an hc run worker), so it cannot restart in place; '
              'hand its work to a fresh worker through its checkpoint instead' % address)
        return 1
    if address == os.environ.get('HC_TERMINAL_ID'):
        print('rotate %s: a session cannot rotate itself from inside its own turn; use start-due' % address)
        return 1
    if dry:
        print('rotate %s: would ask for a checkpoint, %s%s, then type `%s` and send the pickup brief' % (
            address, '/compact, ' if compact else '', EXIT[agent], relaunch_command(info, agent, '<session id>')))
        return 0
    birth, machine = info.get('created_ms'), machine_of(address)
    row = latest().get(address) or {}
    if row.get('step') in TERMINAL_STEPS or row.get('birth') != birth:
        row = {}
    note, session = row.get('note'), row.get('session')
    if not row:
        clear_ack(address)
        hc('send', address, instruction(address))
        row = record(address=address, step='asked', birth=birth, agent=agent)
    if row['step'] == 'asked':
        seen = ['']

        def acked():
            seen[0] = ack_text(address) + '\n' + hc('read', address).stdout
            return bool(READY.search(seen[0]) or DEFERRED.search(seen[0]))
        if not wait_until(acked, ack_wait, address):
            return stop(address, 'no ROTATE-READY ack within %d s; agent left running' % ack_wait, birth=birth)
        ready, deferred = READY.findall(seen[0]), DEFERRED.search(seen[0])
        if deferred and not ready:
            why = deferred.group(1).strip()[:200]
            record(address=address, step='deferred', reason=why, birth=birth)
            print('rotate %s: deferred by the agent: %s' % (address, why))
            return 0
        note, session = ready[-1]
        row = record(address=address, step='ready', note=note, session=session, birth=birth, agent=agent)
    command = relaunch_command(info, agent, session)
    facts = dict(note=note, session=session, birth=birth, agent=agent)
    if row['step'] == 'ready':
        if compact:
            wait_until(lambda: idle(address), step_wait, address)
            hc('send', address, compact_focus(note))
            if not wait_until(lambda: idle(address), step_wait, address):
                return stop(address, 'compaction did not finish within %d s; agent left running' % step_wait, **facts)
        row = record(address=address, step='compacted', **facts)
    if row['step'] == 'compacted':
        current = detail(address)
        if current.get('created_ms') != birth or state_of(current) not in ('idle', 'done'):
            return stop(address, 'the agent is busy again (Simon or a worker sent it work); retry after its turn',
                        **facts)
        hc('send', address, EXIT[agent])
        if not wait_until(lambda: foreground_is_shell(detail(address)), step_wait, address):
            return stop(address, '%s did not return the terminal to its shell' % EXIT[agent], command=command,
                        **facts)
        row = record(address=address, step='exited', command=command, **facts)
    if row['step'] == 'exited':
        hc('send', address, command)
        if not wait_until(lambda: not foreground_is_shell(detail(address)), step_wait, address):
            return stop(address, 'the relaunch did not start', command=command, **facts)
        row = record(address=address, step='relaunched', command=command, **facts)
    if row['step'] == 'relaunched':
        wait_until(lambda: idle(address), step_wait, address)
        hc('send', address, pickup_brief(note))
        if not wait_until(lambda: file_exists(machine, note + '.picked-up'), pickup_wait, address):
            return stop(address, 'the resumed session did not confirm pickup of ' + note, command=command, **facts)
        record(address=address, step='confirmed', **facts)
    print('rotate %s: rotated in place, session %s resumed from %s' % (address, session, note))
    return 0


def locked(fn):
    """fn() under state/quota/switch.lock, shared with subscription migrations; None when another run holds it."""
    lock = open(quota_resume.state() / 'switch.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return None
    try:
        return fn()
    finally:
        lock.close()


def start_due():
    """(address, pid, reason) of one detached rotation started for the first due agent, or None. Never blocks."""
    if os.environ.get('AGENT_ALLOCATOR_PROBE_FIXTURE') or os.environ.get('AGENT_HOST_LOAD_FIXTURE'):
        return None
    if quota_resume.home().resolve() != (Path.home() / '.agents').resolve() and not os.environ.get('SESSION_ROTATE_HC'):
        return None  # an isolated home (a test) never rotates the real terminals
    try:
        rows = locked(due)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not rows:
        return None
    target = rows[0]
    with (quota_resume.state() / 'rotate.log').open('a') as log:
        log.write(json.dumps({'at': int(quota_resume.now()), 'start': target}) + '\n')
        log.flush()
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'rotate', target['address']],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                env={k: v for k, v in quota_resume.child_env().items() if k != 'HC_TERMINAL_ID'})
    return target['address'], proc.pid, target['reason']


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    d = sub.add_parser('due')
    d.add_argument('--json', action='store_true')
    r = sub.add_parser('rotate')
    r.add_argument('address')
    r.add_argument('--dry-run', action='store_true')
    r.add_argument('--no-compact', action='store_true')
    r.add_argument('--ack-wait', type=int, default=1800)
    r.add_argument('--step-wait', type=int, default=900)
    r.add_argument('--pickup-wait', type=int, default=600)
    sub.add_parser('start-due')
    args = parser.parse_args(argv)
    if args.cmd == 'due':
        rows = due()
        print(json.dumps(rows, indent=2) if args.json else '\n'.join(
            '%s %s: %s' % (r['address'], r['agent'], r['reason']) for r in rows) or 'rotate: nothing due')
        return 0
    if args.cmd == 'start-due':
        got = start_due()
        print('rotation: %s rotating in place (pid %s): %s' % got if got else 'rotation: nothing due')
        return 0
    if args.dry_run:
        return rotate(args.address, dry=True, compact=not args.no_compact)
    result = locked(lambda: rotate(args.address, compact=not args.no_compact, ack_wait=args.ack_wait,
                                   step_wait=args.step_wait, pickup_wait=args.pickup_wait))
    if result is None:
        print('rotate: another rotation or migration holds state/quota/switch.lock')
        return 0
    return result


if __name__ == '__main__':
    sys.exit(main())
