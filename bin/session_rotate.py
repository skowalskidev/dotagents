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
the fresh process reads first. The terminal address stays, so workers keep reporting to it.

  session_rotate.py due [--json]                 live shell-hosted agents over a threshold (age or memory)
  session_rotate.py rotate <address> [--dry-run] [--no-compact] [--ack-wait S] [--step-wait S] [--pickup-wait S]
  session_rotate.py start-due                    spawn the detached `run-due` child (at most one per SCAN_EVERY_S);
                                                 bin/machine_allocator.py fill calls it at every turn boundary
  session_rotate.py run-due                      under the rotation lock: pick the first due agent and rotate it

Steps (state/quota/rotations.jsonl, so a re-run continues where one stopped; each attempt carries a nonce):
  asked       the agent writes <cwd>/.context/resume-rotate.md (open obligations, live workers, PRs, scheduled
              tasks, reply watches, background jobs to re-arm, dirty paths, next action) and writes the ack file
              `ROTATE-READY <note> SESSION <id> ATTEMPT <nonce>`, or `ROTATION DEFERRED ATTEMPT <nonce> <reason>`
              during a live walk, preview or pairing with Simon, within 10 minutes of his last typed message, or
              while it owns a background job a restart would lose. Only the ack file counts, never the screen.
  ready       the note exists; the agent is idle.
  compacted   `/compact <focus>`, done once the terminal's status changed after the send and is idle again.
  exited      `/exit` (Codex `/quit`), sent only while the turn counter is unchanged since compaction, Simon has
              typed nothing for 10 minutes and no subscription migration holds state/quota/switch.lock; the
              terminal's shell must be in the foreground again.
  relaunched  `clear && <launcher> <its original flags> --resume <id>` (Codex `resume <id>`) typed into that shell;
              the new foreground must be that launcher resuming that id.
  confirmed   a `[from session-rotate]` brief; the successor touches <note>.<nonce>.picked-up after reading the note.
Only a terminal whose own program is a shell (role agents started by Herdr) rotates in place; an `hc run` worker
ends with its program, so `due` skips it and `rotate` refuses it. Nothing is ever killed: a step that does not
complete stops the rotation, records it and prints the exact resume command while the agent is down.

Standard library only. SESSION_ROTATE_HC overrides the hc binary, SESSION_ROTATE_PS the process table,
SESSION_ROTATE_TRANSCRIPTS the Claude projects folder, for tests.
"""
# mainstream: {"capability":"session-rotation","option":"anthropics/claude-code","selected":"anthropics/claude-code","adoption":{"kind":"stars","value":159601,"source":"https://github.com/anthropics/claude-code"},"maintenance":{"at":"2026-12-17","source":"https://github.com/anthropics/claude-code/releases","event":"Claude Code v2.1.352 released 2026-12-17"},"decision":{"kind":"extend"}}
# Closest checked: Claude Code's own `--resume` and `/compact` do the restart and the context work (used here); its
# `/restart` is documented as applying an installed update (code.claude.com/docs/en/commands), not as a plain restart;
# tmux-resurrect (tmux-plugins/tmux-resurrect, 12k stars) restores panes after a reboot, not an agent's checkpoint
# handshake; bin/subscription_switch.py migrate moves an agent to a NEW terminal and session, which would orphan
# every session-keyed record, so this extends its ack-file pattern for an in-place restart.
from __future__ import annotations

import argparse
import fcntl
import json
import os
import pwd
import re
import secrets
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
COOLDOWN_H = 6             # a deferred, stopped or finished rotation is not retried sooner
STALE_S = 2 * 3600         # an unfinished attempt older than every default wait combined is resumed
SCAN_EVERY_S = 600         # start-due spawns at most one discovery child per 10 minutes
QUIET_S = 600              # Simon's last typed message must be this old before a send that ends a turn
TRANSCRIPT_WARN_MB = 1024  # resume reads the whole transcript (anthropics/claude-code#111197): about 1 min per GB here
SHELLS = {'zsh', 'bash', 'sh', 'fish', 'dash'}
LAUNCHER = {'claude-code': 'claude-launch.py', 'codex': 'codex-launch.py'}
EXIT = {'claude-code': '/exit', 'codex': '/quit'}
KEEP_VALUE_FLAGS = {'--model', '--permission-mode', '--effort', '--agent', '--name', '-n', '--append-system-prompt',
                    '--add-dir', '--profile', '-m', '-p'}
KEEP_FLAGS = {'--dangerously-skip-permissions', '--verbose', '--chrome', '--ide'}
TERMINAL_STEPS = ('confirmed', 'deferred', 'stopped')


def hc(*args, timeout=60):
    return subprocess.run([os.environ.get('SESSION_ROTATE_HC') or 'hc', *args], capture_output=True, text=True,
                          timeout=timeout, env=quota_resume.child_env())


def detail(address: str) -> dict:
    try:
        out = hc('get', address, timeout=15)
        return json.loads(out.stdout) if out.returncode == 0 else {}
    except (ValueError, subprocess.SubprocessError):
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


def first_name(argv) -> str:
    return Path(argv[0]).name.lstrip('-') if argv else ''


def shell_hosted(info: dict) -> bool:
    return first_name(info.get('argv') or []) in SHELLS


def foreground_is_shell(info: dict) -> bool:
    return bool(info) and first_name((info.get('foreground') or {}).get('argv') or []) in SHELLS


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
    """The agent's age (its launcher's elapsed time) and the resident memory of the agent process itself: the
    launcher (an exec'd agent) or its direct child, never a dev server or browser further down the tree."""
    pid = (info.get('foreground') or {}).get('pid')
    own = {p: (rss, age) for p, _, rss, age in table}
    if not pid or pid not in own:
        return {}
    direct = [own[p][0] for p, pp, _, _ in table if pp == pid]
    return {'age_h': round(own[pid][1] / 3600, 1), 'rss_mb': max([own[pid][0], *direct]) // 1024}


def due(now=None, terms=None) -> list:
    """[{address, agent, age_h, rss_mb, reason}] for live shell-hosted agents over a threshold, not in cooldown."""
    now = now or quota_resume.now()
    rows, tables, out = latest(), {}, []
    for term in terms if terms is not None else terminals():
        if term.get('agent') not in LAUNCHER or term.get('state', 'live') != 'live':
            continue
        address = term['address']
        last = rows.get(address) or {}
        age = now - last.get('at', 0)
        if last and last.get('step') not in TERMINAL_STEPS and age < STALE_S:
            continue  # a rotation of it is in flight
        if last and last.get('step') in TERMINAL_STEPS and age < COOLDOWN_H * 3600:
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


def ack_path(address: str) -> str:
    return '~/.agents/state/quota/acks/' + address.split('/')[-1]


def instruction(address: str, nonce: str) -> str:
    ack = ack_path(address)
    return ('SESSION ROTATION (bin/session_rotate.py, Simon\'s standing order to keep long sessions lean): this '
            'terminal restarts its agent process in place and resumes this same conversation; files and branches '
            'are untouched. DEFER when you are in a live walk, preview or pairing with Simon, he typed to you in '
            'the last 10 minutes, or you own a background job (a run_in_background shell, Monitor or session cron) '
            'that a restart would lose: run `mkdir -p ~/.agents/state/quota/acks && echo "ROTATION DEFERRED '
            'ATTEMPT %s" "<why>" > %s` and carry on. Otherwise finish only your current atomic step, then: 1) write '
            '<your cwd>/.context/resume-rotate.md with every open obligation (`python3 ~/.agents/bin/obligations.py '
            'status`), every live worker you own (hc ls), each PR with its URL and next action, scheduled tasks, '
            'reply watches, background jobs to re-arm, uncommitted paths (do not push them) and your exact next '
            'action; 2) run `mkdir -p ~/.agents/state/quota/acks && echo "ROTATE-READY <absolute note path> '
            'SESSION $CLAUDE_CODE_SESSION_ID$CODEX_THREAD_ID ATTEMPT %s" > %s`. Then stop and start nothing new; '
            'the restart follows.' % (nonce, ack, nonce, ack))


def compact_focus(note: str) -> str:
    return ('/compact Keep every open obligation, live worker, PR, scheduled task, reply watch and the next action; '
            'the full checkpoint is ' + note)


def pickup_marker(note: str, nonce: str) -> str:
    return '%s.%s.picked-up' % (note, nonce)


def pickup_brief(note: str, nonce: str) -> str:
    return ('[from session-rotate] This session was rotated in place to a fresh process (same conversation). Read %s, '
            'run `python3 ~/.agents/bin/obligations.py status`, re-check live workers with hc ls and re-arm the '
            'background jobs the note lists; then run `touch %s` and continue from the note\'s next action.'
            % (note, shlex.quote(pickup_marker(note, nonce))))


def kept_flags(args: list) -> list:
    """The launcher's original options worth keeping (model, permission mode...), never a prompt or a resume."""
    out, i = [], 0
    while i < len(args):
        arg = args[i]
        name = arg.split('=', 1)[0]
        if name in KEEP_VALUE_FLAGS:
            out += [arg] if '=' in arg else args[i:i + 2]
            i += 1 if '=' in arg else 2
            continue
        if arg in KEEP_FLAGS:
            out.append(arg)
        i += 1
    return out


def relaunch_argv(info: dict, agent: str, session: str) -> list:
    fg = (info.get('foreground') or {}).get('argv') or []
    at = next((i for i, a in enumerate(fg) if a.endswith('-launch.py')), None)
    launcher = fg[at] if at is not None else str(HERE / LAUNCHER[agent])
    flags = kept_flags(fg[at + 1:]) if at is not None else []
    return [launcher, *flags, *(['--resume', session] if agent == 'claude-code' else ['resume', session])]


def relaunch_command(info: dict, agent: str, session: str) -> str:
    return 'clear && ' + shlex.join(relaunch_argv(info, agent, session))


def resumed(info: dict, agent: str, session: str) -> bool:
    """The terminal's foreground is a launcher resuming exactly this session."""
    fg = (info.get('foreground') or {}).get('argv') or []
    want = ['--resume', session] if agent == 'claude-code' else ['resume', session]
    return (any(a.endswith(LAUNCHER[agent]) for a in fg)
            and any(fg[i:i + 2] == want for i in range(len(fg) - 1)))


def file_exists(machine, path: str) -> bool:
    if machine:
        return hc('exec', '--on', machine, '--', 'test', '-e', path, timeout=60).returncode == 0
    return os.path.exists(os.path.expanduser(path))


def ack_text(address: str) -> str:
    local, machine = address.split('/')[-1], machine_of(address)
    if machine:
        out = hc('exec', '--on', machine, '--', 'cat', '.agents/state/quota/acks/' + local)
        return out.stdout if out.returncode == 0 else ''
    try:
        return (quota_resume.state() / 'acks' / local).read_text()
    except OSError:
        return ''


def clear_ack(address: str) -> None:
    local, machine = address.split('/')[-1], machine_of(address)
    if machine:
        hc('exec', '--on', machine, '--', 'rm', '-f', '.agents/state/quota/acks/' + local)
    else:
        (quota_resume.state() / 'acks' / local).unlink(missing_ok=True)


def parse_ack(text: str, nonce: str):
    """('ready', note, session) | ('deferred', reason) | None, for this attempt's nonce only."""
    n = re.escape(nonce)
    ready = re.findall(r'ROTATE-READY (/[^\s<>`\'"]+\.md) SESSION ([0-9A-Za-z][\w-]{7,}) ATTEMPT ' + n, text)
    if ready:
        return ('ready',) + ready[-1]
    deferred = re.search(r'ROTATION DEFERRED ATTEMPT %s\b ?(.*)' % n, text)
    return ('deferred', deferred.group(1).strip()[:200]) if deferred else None


def transcript(session: str):
    root = Path(os.environ.get('SESSION_ROTATE_TRANSCRIPTS') or Path.home() / '.claude' / 'projects')
    return next(iter(sorted(root.glob('*/%s.jsonl' % session))), None)


def simon_typed_recently(session: str, now=None) -> bool:
    """True when Simon typed into this session within QUIET_S; an unreadable transcript counts as quiet."""
    path = transcript(session)
    if not path:
        return False
    try:
        import typed_messages
        from datetime import datetime
        times = [t for t in typed_messages.typed_messages(str(path))[0].times if t]
        if not times:
            return False
        last = datetime.fromisoformat(times[-1].replace('Z', '+00:00')).timestamp()
    except Exception:  # noqa: BLE001 - a reader failure never blocks or forces a rotation
        return False
    return (now or time.time()) - last < QUIET_S


def migration_running() -> bool:
    lock = open(quota_resume.state() / 'switch.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        lock.close()


def wait_until(predicate, seconds: float, address: str) -> bool:
    """True once predicate() holds; each round blocks on the terminal's own turn end (`hc wait`), never a poll."""
    deadline = time.time() + seconds
    while not predicate():
        left = deadline - time.time()
        if left <= 0:
            return False
        started = time.time()
        try:
            hc('wait', address, '--timeout', str(max(1, min(30, int(left)))), timeout=90)
        except subprocess.TimeoutExpired:
            pass
        if time.time() - started < 1:
            time.sleep(min(1.0, max(0.0, deadline - time.time())))  # hc returned at once: an idle terminal
    return True


def idle(address: str) -> bool:
    return state_of(detail(address)) in ('idle', 'done')


def settled_after(address: str, sent_ms: int) -> bool:
    """The terminal's status changed after the send and is idle now: the sent turn ran and ended."""
    info = detail(address)
    return state_of(info) in ('idle', 'done') and (info.get('status_ms') or 0) > sent_ms


def stop(address: str, why: str, **facts) -> int:
    record(address=address, step='stopped', reason=why, **facts)
    hint = ('; resume by typing in its shell: ' + facts['command']) if facts.get('command') else ''
    print('rotate %s: stopped: %s%s' % (address, why, hint))
    return 1


def rotate(address: str, dry=False, compact=True, ack_wait=1800, step_wait=900, pickup_wait=600) -> int:
    try:
        return _rotate(address, dry, compact, ack_wait, step_wait, pickup_wait)
    except (subprocess.SubprocessError, OSError) as exc:
        return stop(address, 'error: %s' % exc)


def _rotate(address, dry, compact, ack_wait, step_wait, pickup_wait) -> int:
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
    if row.get('step') in TERMINAL_STEPS or row.get('birth') != birth or not row.get('nonce'):
        row = {}
    nonce = row.get('nonce') or secrets.token_hex(4)
    note, session = row.get('note'), row.get('session')
    base = dict(birth=birth, agent=agent, nonce=nonce)
    if not row:
        clear_ack(address)
        hc('send', address, instruction(address, nonce))
        row = record(address=address, step='asked', **base)
    if row['step'] == 'asked':
        got = []

        def acked():
            got[:] = [parse_ack(ack_text(address), nonce)]
            return bool(got[0])
        if not wait_until(acked, ack_wait, address):
            return stop(address, 'no ROTATE-READY ack within %d s; agent left running' % ack_wait, **base)
        if got[0][0] == 'deferred':
            record(address=address, step='deferred', reason=got[0][1], **base)
            print('rotate %s: deferred by the agent: %s' % (address, got[0][1]))
            return 0
        _, note, session = got[0]
        if not file_exists(machine, note):
            return stop(address, 'the acked checkpoint %s does not exist; agent left running' % note, **base)
        path = transcript(session)
        size_mb = path.stat().st_size // 2 ** 20 if path and path.exists() else None
        if size_mb and size_mb >= TRANSCRIPT_WARN_MB:
            print('rotate %s: transcript %d MB; the resume reads all of it (about 1 min per GB)' % (address, size_mb))
        row = record(address=address, step='ready', note=note, session=session, transcript_mb=size_mb, **base)
    command = relaunch_command(info, agent, session)
    facts = dict(note=note, session=session, **base)
    if row['step'] == 'ready':
        if not wait_until(lambda: idle(address), step_wait, address):
            return stop(address, 'the agent stayed busy after its ack; agent left running', **facts)
        if compact:
            sent_ms = int(time.time() * 1000)
            hc('send', address, compact_focus(note))
            if not wait_until(lambda: settled_after(address, sent_ms), step_wait, address):
                return stop(address, 'compaction did not finish within %d s; agent left running' % step_wait, **facts)
        row = record(address=address, step='compacted', turn=detail(address).get('turn'), **facts)
    if row['step'] == 'compacted':
        current = detail(address)
        if (current.get('created_ms') != birth or state_of(current) not in ('idle', 'done')
                or current.get('turn') != row.get('turn')):
            return stop(address, 'new input reached the agent after compaction; retry after its turn', **facts)
        if simon_typed_recently(session):
            return stop(address, 'Simon typed to it in the last %d minutes; retry later' % (QUIET_S // 60), **facts)
        if migration_running():
            return stop(address, 'a subscription migration holds switch.lock; it goes first', **facts)
        hc('send', address, EXIT[agent])
        if not wait_until(lambda: foreground_is_shell(detail(address)), step_wait, address):
            return stop(address, '%s did not return the terminal to its shell' % EXIT[agent], **facts)
        row = record(address=address, step='exited', command=command, **facts)
    if row['step'] == 'exited':
        current = detail(address)
        if not foreground_is_shell(current):
            if not resumed(current, agent, session):
                return stop(address, 'its shell runs another program; not typing into it', command=command, **facts)
        else:
            hc('send', address, command)
            if not wait_until(lambda: resumed(detail(address), agent, session), step_wait, address):
                return stop(address, 'the relaunch did not start', command=command, **facts)
        row = record(address=address, step='relaunched', **facts)
    if row['step'] == 'relaunched':
        if not wait_until(lambda: idle(address), step_wait, address):
            return stop(address, 'the resumed session did not become idle; pickup brief not sent', **facts)
        marker = pickup_marker(note, nonce)
        hc('send', address, pickup_brief(note, nonce))
        if not wait_until(lambda: file_exists(machine, marker), pickup_wait, address):
            return stop(address, 'the resumed session did not confirm pickup of ' + note, **facts)
        record(address=address, step='confirmed', **facts)
    print('rotate %s: rotated in place, session %s resumed from %s' % (address, session, note))
    return 0


def rotation_lock():
    """The rotation's own lock (state/quota/rotate.lock), open and held, or None when another rotation runs."""
    lock = open(quota_resume.state() / 'rotate.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock
    except OSError:
        lock.close()
        return None


def isolated() -> bool:
    """True in a test or fixture environment: never rotate the real terminals from one."""
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    if Path.home().resolve() != real_home or quota_resume.home().resolve() != real_home / '.agents':
        return not os.environ.get('SESSION_ROTATE_HC')
    return any(k.startswith('AGENT_') and 'FIXTURE' in k and v for k, v in os.environ.items())


def start_due():
    """Spawn the detached `run-due` child, at most once per SCAN_EVERY_S, and return its pid; None otherwise.
    Never scans terminals itself, so the caller (allocator fill) is never slowed."""
    if isolated():
        return None
    stamp = quota_resume.state() / 'rotate-scan.stamp'
    try:
        if time.time() - stamp.stat().st_mtime < SCAN_EVERY_S:
            return None
    except OSError:
        pass
    stamp.touch()
    with (quota_resume.state() / 'rotate.log').open('a') as log:
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'run-due'],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                env={k: v for k, v in quota_resume.child_env().items() if k != 'HC_TERMINAL_ID'})
    return proc.pid


def run_due() -> int:
    lock = rotation_lock()
    if lock is None or migration_running():
        print('rotation: another rotation or a migration is running')
        return 0
    try:
        rows = due()
        if not rows:
            print('rotation: nothing due')
            return 0
        print('rotation: %s due (%s)' % (rows[0]['address'], rows[0]['reason']))
        return rotate(rows[0]['address'])
    finally:
        lock.close()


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
    sub.add_parser('run-due')
    args = parser.parse_args(argv)
    if args.cmd == 'due':
        rows = due()
        print(json.dumps(rows, indent=2) if args.json else '\n'.join(
            '%s %s: %s' % (r['address'], r['agent'], r['reason']) for r in rows) or 'rotate: nothing due')
        return 0
    if args.cmd == 'start-due':
        pid = start_due()
        print('rotation: discovery started (pid %s)' % pid if pid else 'rotation: not started')
        return 0
    if args.cmd == 'run-due':
        return run_due()
    if args.dry_run:
        return rotate(args.address, dry=True, compact=not args.no_compact)
    lock = rotation_lock()
    if lock is None:
        print('rotate: another rotation holds state/quota/rotate.lock')
        return 0
    try:
        return rotate(args.address, compact=not args.no_compact, ack_wait=args.ack_wait, step_wait=args.step_wait,
                      pickup_wait=args.pickup_wait)
    finally:
        lock.close()


if __name__ == '__main__':
    sys.exit(main())
