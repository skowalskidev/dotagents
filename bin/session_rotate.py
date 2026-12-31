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
  session_rotate.py restart-all [--dry-run] [--foreground] [--only NAME,...] [--model ALIAS] [--grace S]
                                                 every Claude terminal on every machine onto the installed Claude, the
                                                 configured model and effort (/sk:meta-restart-all-sessions)

  session_rotate.py by-itself [--dry-run] [--off [WHY] | --on]
                                                 one pass of the automatic start, which is off until --on
  session_rotate.py after-landing --before SHA --head SHA
                                                 bin/config-land-check.py starts it, detached, once a landing is green
  session_rotate.py here <json>                  one machine's own readings for the pass, run there over `hc exec`

by-itself (Simon, 2026-12-25: a restart happens by itself wherever a config change needs it): restarts exactly the Claude
sessions whose process holds an older version of a part only a start renews (bin/rules_reread.py PARTS and needs()), one at
a time, workers first, then leads and the Reviewer, the Orchestrator and the caller last. It waits 10 minutes after the last
landing, 60 at most; `run-due` tries again what waited and the machines that came back. An update alone and Codex restart
nothing. Before each stop it checks that session (unsafe()), and reads state, records, dialog and box once more right before
the signal. Not safe, or not readable, means that one waits with its reason and the next one goes. It never interrupts.
The session comes back with its own model, effort, permission mode and added folders. After each restart two checks (the
session's own, and a new reading of the five-minute observer), else no other is started until --on. Once per config version,
at most once in 6 hours, a failed one repeated once; one left at its shell is finished first, also by the five-minute tick.
While it is there, no message is typed to it (restart_door()). A machine ruled out or under his sleep order is left alone.
state/quota/restart-by-itself.json holds what waits and what was tried.

restart-all (Simon, 2026-12-22: "make a skill, so that next time it happens immediately without any mistakes"):
one detached driver updates Claude on each machine, then restarts all terminals in parallel, the caller and the
Orchestrators last, each in its OWN terminal on its OWN session id, so address, name, parent and conversation stay.
  shell-hosted   signal the agent; its shell returns; type the relaunch.
  hc run worker  `hc keep`, then SIGKILL: Herdr revives the terminal in place as a shell; type the relaunch.
A working agent gets --grace seconds to finish its atomic step and write a note; then it is interrupted. An idle or
dialog-blocked one restarts at once: its transcript is the checkpoint. There is no deferral, because the order is
Simon's. --model is always passed (a resumed session otherwise keeps its saved model:
code.claude.com/docs/en/model-config) and so is --effort. Done means the new process answered: each row's version,
model and effort are read from transcript lines written after the restart, never from the screen or an exit code.
state/quota/restart-all.json holds the work queue meanwhile, so no worker is relaunched twice. A re-run finishes a
terminal left at its shell from the command in rotations.jsonl. Codex terminals and Claude processes outside Herdr
are listed, never touched.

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

Standard library only. SESSION_ROTATE_HC overrides the hc binary, SESSION_ROTATE_CHECKOUT the folder whose unchecked
landings are read, SESSION_ROTATE_PS the process table,
SESSION_ROTATE_TRANSCRIPTS the Claude projects folder, SESSION_ROTATE_PROBE the restart-all machine probe, for tests.
"""
# Closest checked: Claude Code's own `--resume` and `/compact` do the restart and the context work (used here); its
# `/restart` is documented as applying an installed update (code.claude.com/docs/en/commands), not as a plain restart;
# tmux-resurrect (tmux-plugins/tmux-resurrect, 12k stars) restores panes after a reboot, not an agent's checkpoint
# handshake; bin/subscription_switch.py migrate moves an agent to a NEW terminal and session, which would orphan
# every session-keyed record, so this extends its ack-file pattern for an in-place restart.
from __future__ import annotations

import argparse
import fcntl
import inspect
import json
import os
import pwd
import re
import secrets
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_setup  # noqa: E402
import quota_resume  # noqa: E402
import rules_reread  # noqa: E402

# Thresholds. Claude Code warns at a 2.5 GB heap (troubleshooting page above); rotate well before it. Three days
# is where the measured orchestrator was already past 1 GB resident.
ROTATE_AGE_H = 72
ROTATE_RSS_MB = 1536
COOLDOWN_H = 6             # a deferred, stopped or finished rotation is not retried sooner
STALE_S = 2 * 3600         # an unfinished attempt older than every default wait combined is resumed
SCAN_EVERY_S = 600         # start-due spawns at most one discovery child per 10 minutes
TAKEN_S = float(os.environ.get('SESSION_ROTATE_TAKEN_S') or 20)  # a message that was taken starts a turn within seconds
QUIET_S = 600              # Simon's last typed message must be this old before a send that ends a turn
TRANSCRIPT_WARN_MB = 1024  # resume reads the whole transcript (anthropics/claude-code#111197): about 1 min per GB here
SHELLS = {'zsh', 'bash', 'sh', 'fish', 'dash'}
LAUNCHER = {'claude-code': 'claude-launch.py', 'codex': 'codex-launch.py'}
EXIT = {'claude-code': '/exit', 'codex': '/quit'}
# Every option a session may have been started with. A restart carries all of them: dropping a tool or settings limit
# would bring a restricted session back with more permission. An option missing here refuses the restart by name.
FLAGS = {
    'claude-code': dict(
        one={'--model', '--permission-mode', '--effort', '--agent', '--agents', '--name', '-n', '--append-system-prompt',
             '--append-system-prompt-file', '--system-prompt', '--system-prompt-file', '--system-prompt-snapshot', '--settings',
             '--setting-sources', '--fallback-model', '--plugin-dir', '--plugin-url', '--permission-prompts',
             '--permission-prompt-tool', '--max-budget-usd', '--debug-file', '--autocompact'},
        many={'--add-dir', '--allowedTools', '--allowed-tools', '--disallowedTools', '--disallowed-tools', '--tools',
              '--mcp-config', '--betas'},
        bare={'--dangerously-skip-permissions', '--allow-dangerously-skip-permissions', '--verbose', '--chrome', '--no-chrome',
              '--ide', '--restricted', '--safe-mode', '--bare', '--strict-mcp-config', '--disable-slash-commands', '--brief',
              '--exclude-dynamic-system-prompt-sections', '--ax-screen-reader'},
        drop={'--resume', '-r', '--continue', '-c', '--session-id', '--fork-session', '--from-pr'}),
    'codex': dict(one={'--model', '-m', '--profile', '-p', '--sandbox', '-s', '--ask-for-approval', '-a', '--config', '-c',
                       '--cd', '-C', '--add-dir', '--enable', '--disable'}, many=set(),
                  bare={'--full-auto', '--search', '--no-alt-screen', '--dangerously-bypass-approvals-and-sandbox'}, drop=set())}
LEFT_AT_SHELL = ('exited', 'stopping', 'stopped')  # with the relaunch command recorded
TERMINAL_STEPS = ('confirmed', 'checked', 'refused', 'deferred', 'stopped')


def left_alone(machine=None) -> str:
    """Why nothing may look at or act on this machine now ('' when it may): ruled out, or under his sleep order
    (machine_allocator.left_alone). None is this machine."""
    import machine_allocator as alloc
    try:
        registry = alloc.read_registry()
        out = alloc.left_alone(registry)
        names = [machine] if machine else [m.get('name') for m in registry.get('machines', []) if m.get('local')]
        return next((out[n] for n in names if n in out), '')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SystemExit):
        return 'the machine registry cannot be read' if machine else ''


def other_machine(words: list):
    """The other machine an hc command goes to, None for one that stays here (`ls`, `machine ls`)."""
    if '--on' in words:
        return words[words.index('--on') + 1]
    return None if words[0] == 'exec' else machine_of(next((w for w in words[1:] if not w.startswith('-')), ''))


def hc(*args, timeout=60, raw=False, stdin=None):
    """Run hc; a command to a machine that is left alone is not sent and comes back failed (exit 125).
    raw drops HC_TERMINAL_ID: hc wraps a send from inside a terminal in `<hc from=...>`, so a slash
    command arrives as message text ("I can't run /exit myself") and a shell command breaks zsh (2026-12-22)."""
    on = other_machine([str(a) for a in args])
    why = left_alone(on) if on else ''
    if why:
        return subprocess.CompletedProcess(args, 125, '', 'skipped: ' + why)
    env = dict(quota_resume.child_env(), AGENT_RESTART_TYPES='1')  # the restart's own typing passes its own door
    if raw:
        env.pop('HC_TERMINAL_ID', None)
    import herdr
    return herdr.run_process([os.environ.get('SESSION_ROTATE_HC') or 'hc', *args], capture_output=True, text=True,
                                    timeout=timeout, env=env, input=stdin)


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
    """Latest row per terminal address, with the worker environment an earlier row of the same terminal recorded."""
    rows = {}
    try:
        for line in ledger().read_text().splitlines():
            row = json.loads(line)
            before = rows.get(row['address']) or {}
            if 'env' in before and before.get('birth') == row.get('birth'):
                row.setdefault('env', before['env'])
            rows[row['address']] = row
    except (OSError, ValueError, KeyError):
        pass
    return rows


def first_name(argv) -> str:
    return Path(argv[0]).name.lstrip('-') if argv else ''


def shell_hosted(info: dict) -> bool:
    return first_name(info.get('argv') or []) in SHELLS


def claude_inside(info: dict) -> bool:
    """A terminal Herdr does not label as Claude although the Claude launcher runs in it. WHY: 2026-12-25 a worker
    started through `env` was listed as "env" with no state, so a restart of everything would have left it behind."""
    return bool(info) and not foreground_is_shell(info) and Path(launch_parts(info, {})[1]).name == LAUNCHER['claude-code']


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
        address, agent = term['address'], term.get('agent')
        if term.get('state', 'live') != 'live' or left_alone(machine_of(address)):
            continue
        last = rows.get(address) or {}
        age = now - last.get('at', 0)
        if last and last.get('step') not in TERMINAL_STEPS and age < STALE_S:
            continue  # a rotation of it is in flight
        if last and last.get('step') in TERMINAL_STEPS and age < COOLDOWN_H * 3600:
            continue
        info = detail(address)
        agent = 'claude-code' if claude_inside(info) else agent
        if agent not in LAUNCHER or not shell_hosted(info) or foreground_is_shell(info):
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
            out.append({'address': address, 'agent': agent, **got, 'reason': '; '.join(reasons)})
    return out


def ack_path(address: str) -> str:
    return '~/.agents/state/quota/acks/' + address.split('/')[-1]


def instruction(address: str, nonce: str) -> str:
    ack = ack_path(address)
    return ('[from session-rotate] SESSION ROTATION (bin/session_rotate.py, Simon\'s standing order to keep long sessions lean): this '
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
    return ('/compact [from session-rotate] Keep every open obligation, live worker, PR, scheduled task, reply watch and the next action; '
            'the full checkpoint is ' + note)


def pickup_marker(note: str, nonce: str) -> str:
    return '%s.%s.picked-up' % (note, nonce)


def pickup_brief(note: str, nonce: str) -> str:
    return ('[from session-rotate] This session was rotated in place to a fresh process (same conversation). Read %s, '
            'run `python3 ~/.agents/bin/obligations.py status`, re-check live workers with hc ls and re-arm the '
            'background jobs the note lists; then run `touch %s` and continue from the note\'s next action.'
            % (note, shlex.quote(pickup_marker(note, nonce))))


def split_flags(args: list, agent='claude-code') -> tuple:
    """(options to carry over, options this file does not know) of a launcher's arguments, never a prompt or a resume."""
    known, out, unknown, i = FLAGS[agent], [], [], 0
    while i < len(args) and args[i] != '--':
        arg = args[i]
        name, i = arg.split('=', 1)[0], i + 1
        if not arg.startswith('-') or re.search(r'\s', name):
            continue  # the prompt, or the value of a dropped option
        values = 0
        if '=' not in arg and name in known['one']:
            values = 1
        elif '=' not in arg and name in known['many']:
            while i + values < len(args) and not args[i + values].startswith('-'):
                values += 1
        if name in known['one'] | known['many'] | known['bare']:
            out += [arg, *args[i:i + values]]
        elif name not in known['drop']:
            unknown.append(name)
        i += values
    return out, unknown


def shell_join(argv: list) -> str:
    """shlex.join that leaves a leading ~/ to the receiving machine's shell: its home is not this one's."""
    return ' '.join('~/' + shlex.quote(a[2:]) if a.startswith('~/') else shlex.quote(a) for a in argv)


def relaunch_argv(info: dict, agent: str, session: str, home=None) -> list:
    if agent == 'claude-code':
        return restart_argv(restart_plan(info, latest().get(info.get('address')) or {}, home=home), session)
    fg = (info.get('foreground') or {}).get('argv') or []
    at = next((i for i, a in enumerate(fg) if a.endswith('-launch.py')), None)
    launcher = fg[at] if at is not None else '~/.agents/bin/' + LAUNCHER[agent]
    return [launcher, *(split_flags(fg[at + 1:], agent)[0] if at is not None else []), 'resume', session]


def relaunch_command(info: dict, agent: str, session: str, home=None) -> str:
    return 'clear && ' + shell_join(relaunch_argv(info, agent, session, home))


def resumed(info: dict, agent: str, session: str) -> bool:
    """The terminal's foreground is a launcher resuming exactly this session."""
    fg = (info.get('foreground') or {}).get('argv') or []
    if agent == 'claude-code':  # the launcher execs Claude itself when it has no settings to merge
        return restarted(info, session)
    return (any(a.endswith(LAUNCHER[agent]) for a in fg)
            and any(fg[i:i + 2] == ['resume', session] for i in range(len(fg) - 1)))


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


def login_homes() -> list:
    """Every profile's own Claude login folder (bin/boundaries.py), beside the default one."""
    import boundaries
    return boundaries.claude_homes()


def transcript(session: str):
    """The session's record in whichever login folder holds it: the default one or a profile's own."""
    named = os.environ.get('SESSION_ROTATE_TRANSCRIPTS')
    roots = [Path(named)] if named else [Path(h).expanduser() / 'projects' for h in ['~/.claude', *login_homes()]]
    return next((path for root in roots for path in sorted(root.glob('*/%s.jsonl' % session))), None)


def home_of(session: str):
    """The login folder this machine's session runs from: '' the default one, None when no record says."""
    path = transcript(session)
    if not path:
        return None
    folder = path.parent.parent.parent
    own = folder != Path.home() / '.claude' and any(folder == Path(h).expanduser() for h in login_homes())
    return str(folder) if own else ''


def on_home(env: list, home) -> list:
    """env naming the login folder the session runs from: --resume finds the conversation only there, on that login."""
    if home is None:  # not read: what the terminal was started with stands
        return env
    kept = [a for i, a in enumerate(env) if not a.startswith('CLAUDE_CONFIG_DIR=')
            and a != 'CLAUDE_CONFIG_DIR' and not (a == '-u' and env[i + 1:i + 2] == ['CLAUDE_CONFIG_DIR'])]
    if home:
        return [*kept, 'CLAUDE_CONFIG_DIR=' + home]
    # A shell that runs another login would hand it to the resume.
    return ['-u', 'CLAUDE_CONFIG_DIR', *kept] if login_homes() else kept


def last_typed(session: str):
    """When Simon last typed into this session: 0 never, None when its transcript cannot be read."""
    path = transcript(session)
    if not path:
        return None
    try:
        import typed_messages
        from datetime import datetime
        times = [t for t in typed_messages.typed_messages(str(path))[0].times if t]
        return datetime.fromisoformat(times[-1].replace('Z', '+00:00')).timestamp() if times else 0
    except Exception:  # noqa: BLE001 - a reader failure never forces a rotation
        return None


def simon_typed_recently(session: str, now=None) -> bool:
    """True when Simon typed into this session within QUIET_S; an unreadable transcript counts as quiet."""
    return (now or time.time()) - (last_typed(session) or 0) < QUIET_S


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


def send_first_message(address: str, text: str) -> bool:
    """Codex can swallow the first input after a resume: its prompt is empty and no turn starts (2026-12-24, with a worker
    page and without). So look once; only an empty prompt gets the same text again, a filled one never does."""
    before = detail(address).get('turn')

    def taken():
        now = detail(address)
        return state_of(now) not in ('idle', 'done') or now.get('turn') != before or (now.get('status_ms') or 0) > sent_ms
    sent_ms = int(time.time() * 1000)
    hc('send', address, text)
    if wait_until(taken, TAKEN_S, address):
        return True
    from worker_liveness import prompt_is_empty
    lines = [line for line in hc('read', address).stdout.splitlines() if line.strip()]
    if taken() or not prompt_is_empty('\n'.join(lines[-6:])):
        return False
    print('rotate %s: the first message was swallowed (empty prompt, no turn); sent once more' % address)
    hc('send', address, text)
    return wait_until(taken, TAKEN_S, address)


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


UNSENT = 'text in its prompt box that was not sent'


def _rotate(address, dry, compact, ack_wait, step_wait, pickup_wait) -> int:
    away = left_alone(machine_of(address))
    if away:
        print('rotate %s: its machine is %s; not looked at' % (address, away))
        return 1
    info = detail(address)
    agent = 'claude-code' if claude_inside(info) else next((t.get('agent') for t in terminals() if t.get('address') == address), '')
    silent = not state_of(info)  # Herdr shows no state: its answer is the only sign that its turn ended, as in quiesce()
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
    unknown = split_flags(launch_parts(info, latest().get(address) or {})[2], agent)[1]
    if unknown:
        return stop(address, 'started with %s, which a relaunch would drop; agent left running' % ', '.join(unknown))
    if dry:
        print('rotate %s: would ask for a checkpoint, %s%s, then type `%s` and send the pickup brief' % (
            address, '/compact, ' if compact else '', EXIT[agent], relaunch_command(info, agent, '<session id>')))
        return 0
    birth, machine = info.get('created_ms'), machine_of(address)
    row = latest().get(address) or {}
    if row.get('step') in TERMINAL_STEPS or row.get('birth') != birth or not row.get('nonce'):
        row = {}
    if row.get('step') in (None, 'asked', 'ready', 'compacted') and typed_text(address, agent) == 'text':
        return stop(address, UNSENT + '; agent left running', birth=birth)  # his words are in no transcript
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
    command, watched = relaunch_command(info, agent, session, None if machine else home_of(session)), ''
    facts = dict(note=note, session=session, **base)
    if row['step'] == 'ready':
        time.sleep(ACK_END_S if silent else 0)
        if not silent and not wait_until(lambda: idle(address), step_wait, address):
            return stop(address, 'the agent stayed busy after its ack; agent left running', **facts)
        if compact and not silent:
            if typed_text(address, agent) == 'text':
                return stop(address, UNSENT + '; agent left running', **facts)
            sent_ms = int(time.time() * 1000)
            hc('send', address, compact_focus(note), raw=True)
            if not wait_until(lambda: settled_after(address, sent_ms), step_wait, address):
                return stop(address, 'compaction did not finish within %d s; agent left running' % step_wait, **facts)
        row = record(address=address, step='compacted', turn=detail(address).get('turn'), **facts)
    if row['step'] == 'compacted':
        current = detail(address)
        if (current.get('created_ms') != birth or state_of(current) not in ('idle', 'done', *[''] * silent)
                or current.get('turn') != row.get('turn')):
            return stop(address, 'new input reached the agent after compaction; retry after its turn', **facts)
        if simon_typed_recently(session):
            return stop(address, 'Simon typed to it in the last %d minutes; retry later' % (QUIET_S // 60), **facts)
        if migration_running():
            return stop(address, 'a subscription migration holds switch.lock; it goes first', **facts)
        if typed_text(address, agent) == 'text':
            return stop(address, UNSENT + '; agent left running', **facts)
        watched = observer_root(session, current.get('cwd') or '')
        hc('send', address, EXIT[agent], raw=True)
        if not wait_until(lambda: foreground_is_shell(detail(address)), step_wait, address):
            return stop(address, '%s did not return the terminal to its shell' % EXIT[agent], **facts)
        row = record(address=address, step='exited', command=command, **facts)
    if row['step'] == 'exited':
        current = detail(address)
        if not foreground_is_shell(current):
            if not resumed(current, agent, session):
                return stop(address, 'its shell runs another program; not typing into it', command=command, **facts)
        elif not type_relaunch(address, command, session, min(step_wait, RELAUNCH_WAIT_S), birth, lambda now: resumed(now, agent, session)):
            return stop(address, 'the relaunch did not start', command=command, **facts)
        row = record(address=address, step='relaunched', **facts)
    if row['step'] == 'relaunched':
        if not wait_until(lambda: idle(address), step_wait, address):
            return stop(address, 'the resumed session did not become idle; pickup brief not sent', **facts)
        if asks_to_resume(address):
            return stop(address, ASKS_RESUME + '; pickup brief not sent', **facts)
        marker = pickup_marker(note, nonce)
        send_first_message(address, pickup_brief(note, nonce))
        if not wait_until(lambda: file_exists(machine, marker), pickup_wait, address):
            return stop(address, 'the resumed session did not confirm pickup of ' + note, **facts)
        record(address=address, step='confirmed', **facts)
        if (info.get('labels') or {}).get('role') == 'orchestrator' and not machine and not isolated():
            why = rearm_observer(address, session, watched or info.get('cwd') or '')
            if why:
                print('rotate %s: rotated, but %s' % (address, why))
                return 1
    print('rotate %s: rotated in place, session %s resumed from %s' % (address, session, note))
    return 0


def rotation_lock(name='rotate.lock'):
    """The rotation's own lock in state/quota, open and held, or None when another process holds it."""
    lock = open(quota_resume.state() / name, 'a')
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
        down = by_itself() if down_sessions() else 0
        rows = due()
        if not rows:
            print('rotation: nothing due')
            return max(down, by_itself())
        print('rotation: %s due (%s)' % (rows[0]['address'], rows[0]['reason']))
        return max(down, rotate(rows[0]['address']), by_itself())
    finally:
        lock.close()


# ---------- restart-all: the whole fleet onto the installed Claude, the configured model and effort ----------
GRACE_S = 180              # a working agent's time to finish its atomic step and write a note
SHELL_WAIT_S = float(os.environ.get('SESSION_ROTATE_SHELL_WAIT_S') or 25)          # the agent's exit to its shell being back
ACK_END_S = float(os.environ.get('SESSION_ROTATE_ACK_END_S') or 10)  # the turn that wrote the answer still ends
SETTLE_S = 1.5             # a revived shell reads its rc files before it takes a line
RELAUNCH_WAIT_S = 45       # typing the relaunch to the resumed process being the foreground
VERIFY_S = int(os.environ.get('SESSION_ROTATE_VERIFY_S') or 300)  # resume plus one reply; a 550 MB transcript took 31 s to resume at load 100
LOCK_WAIT_S = int(os.environ.get('SESSION_ROTATE_LOCK_WAIT_S') or 120)  # a rotation or migration in progress
OBSERVER_WAIT_S = 240      # a watch that lived on ends its reading (50 s), waits for the gap (scheduled_tasks.EVENT_GAP) and reads again (50 s)
RESTART_HOLD_S = 1800      # the queue hold lapses by itself if the driver dies
FAMILY = re.compile(r'(opus|sonnet|haiku|fable)')

# ---- what a terminal shows: the stop probe carries these four as source, so each stands on its own
def working_records(info: dict) -> list:
    """The background shells and helpers Herdr lists as at work (`hc get` records)."""
    records = (info or {}).get('records') or {}
    rows = records.items() if isinstance(records, dict) else enumerate(records)
    return sorted(str(key) for key, row in rows if isinstance(row, dict) and row.get('state') == 'working')


def box_of(screen: str) -> tuple:
    """(the prompt box's lines, None when no box is drawn; the footer under it; a stashed draft is announced above it)."""
    import re
    lines = screen.splitlines()
    rules = [i for i, line in enumerate(lines) if re.match(r'^\s*[─━]{20,}', line)][-2:]
    box = lines[rules[0] + 1:rules[1]] if len(rules) == 2 else []
    if not box or not box[0].lstrip().startswith('❯'):
        return None, '', False
    # Claude Code 2.1.358: "draft stashed" above the box. A stash is gone after exit and resume (tried 2026-12-25).
    stashed = any(re.search(r'draft stashed|[›>] *Stashed', line) for line in lines[max(0, rules[0] - 6):rules[0]])
    return box, '\n'.join(lines[rules[1] + 1:]), stashed


def screen_mode(footer: str) -> str:
    """The permission mode the footer shows now."""
    import re
    found = re.search(r'(auto mode|accept edits|plan mode|bypass permissions|don.t ask) on', footer)
    named = {'auto mode': 'auto', 'accept edits': 'acceptEdits', 'plan mode': 'plan', 'bypass permissions': 'bypassPermissions'}
    return named.get(found.group(1), 'dontAsk') if found else 'default'


def glance_of(info: dict, screen: str):
    """[state, turn, its time, records at work, box, mode, stash] of one read; None with no box (a dialog hides it). The box
    is kept as a hash only: his words are never held."""
    import hashlib
    box, footer, stashed = box_of(screen)
    if box is None:
        return None
    status = info.get('status')
    return [(status.get('state') if isinstance(status, dict) else status) or '', info.get('turn'), info.get('status_ms'),
            working_records(info), hashlib.sha256('\n'.join(box).encode()).hexdigest()[:16], screen_mode(footer), stashed]


# Runs on each machine as `python3 -I - <json>`, sent over stdin, so a machine whose config checkout is behind
# behaves the same. Modes: facts (sessions under these terminal pids), stop (signal one), verify (wait for its reply).
PROBE = """
import glob, hashlib, json, os, re, shutil, signal, subprocess, sys, time
from datetime import datetime
q = json.loads(sys.argv[1])
default = os.path.expanduser('~/.claude')
# Each login keeps its own sessions and records: the default folder, the caller's, and every profile's own.
bases = [default, os.environ.get('CLAUDE_CONFIG_DIR') or ''] + [os.path.expanduser(h) for h in q.get('homes', [])]
bases = list(dict.fromkeys(os.path.normpath(b) for b in bases if b))
def records(*parts):
    return [p for b in bases for p in glob.glob(os.path.join(b, *parts))]
__INSTALLED____GLANCE__def table():
    kids = {}
    for line in subprocess.run(['ps', '-Ao', 'pid=,ppid=,uid=,comm='], capture_output=True, text=True).stdout.splitlines():
        pid, ppid, uid, name = (line.split(None, 3) + [''])[:4]
        kids.setdefault(int(ppid), []).append(int(pid))
        names[int(pid)] = os.path.basename(name.strip()).lstrip('-')
        if int(uid) == os.getuid():
            mine.add(int(pid))
    return kids
def busy(kids, pid, sid):
    # A shell below Claude is a background command; a subagent writes its own transcript beside the session's.
    logs = glob.glob(os.path.splitext(transcript(sid) or '/none')[0] + '/subagents/*.jsonl')
    return (any(names.get(k) in ('zsh', 'bash', 'sh', 'fish', 'dash') for k in kids.get(pid, []))
            or any(time.time() - os.path.getmtime(p) < 600 for p in logs))
def alive(pid):
    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith('Z')
def signal_to(pid, sig):
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass
def tree(kids, root):
    out, todo = [], [root]
    while todo:
        pid = todo.pop()
        out.append(pid)
        todo += kids.get(pid, [])
    return out
def session(pid):
    # A killed Claude leaves its file behind and the system reuses the pid (2026-12-22: 894), so a process that
    # started after the file was last written is another program: never listed, never signalled.
    found = []
    for base in bases:
        path = os.path.join(base, 'sessions', '%d.json' % pid)
        try:
            with open(path) as fh:
                row = json.load(fh)
            found.append((os.path.getmtime(path), dict(row, home='' if base == default else base)))
        except (OSError, ValueError):
            continue
    if not found:
        return None
    written, row = max(found, key=lambda f: f[0])
    age = subprocess.run(['ps', '-o', 'etime=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    try:
        days, _, clock = age.rpartition('-')
        seconds = int(days or 0) * 86400
        for i, part in enumerate(reversed(clock.split(':'))):
            seconds += int(part) * 60 ** i
    except ValueError:
        return None
    return row if time.time() - seconds <= written + 5 else None
def transcript(sid):
    hits = records('projects', '*', sid + '.jsonl')
    return max(hits, key=os.path.getmtime) if hits else ''
def under(kids, root):
    return next(((p, row) for p, row in ((p, session(p)) for p in tree(kids, root)) if row), (None, None))
out, names, mine = {}, {}, set()
if q['mode'] == 'facts':
    if q.get('update'):
        try:
            r = subprocess.run([os.path.expanduser('~/.local/bin/claude'), 'update'], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=150)
            out['update'] = 'ok' if r.returncode == 0 else ((r.stderr or r.stdout).strip().splitlines() or ['failed'])[-1][:200]
        except Exception as exc:
            out['update'] = str(exc)[:200]
    kids, seen = table(), set()
    out.update(installed=installed_claude(), home=os.path.expanduser('~'), sessions={})
    for root in q['pids']:
        pid, row = under(kids, root)
        if row:
            seen.add(pid)
            out['sessions'][str(root)] = {'pid': pid, 'session': row.get('sessionId'), 'version': row.get('version'),
                                          'home': row['home'], 'busy': busy(kids, pid, row.get('sessionId') or '')}
    others = []
    for path in records('sessions', '*.json'):
        name = os.path.basename(path)[:-5]
        row = session(int(name)) if name.isdigit() and int(name) not in seen else None
        if not row:
            continue
        seen.add(int(name))
        if row.get('kind') == 'interactive':
            others.append({'pid': int(name), 'cwd': row.get('cwd'), 'version': row.get('version'), 'home': row['home'],
                           'session': row.get('sessionId'), 'headless': str(row.get('entrypoint') or '').startswith('sdk')})
    out['outside'] = others
    # Codex and a Claude without a session file, by process name: only the top process of each, and never one that runs
    # inside a session listed above (that run ends by itself).
    inside = {p for root in [*q['pids'], *seen] for p in tree(kids, root)}
    agent = {p: 'codex' if names[p] == 'codex' else 'claude' for p in mine
             if names.get(p) in ('codex', 'claude') or re.fullmatch(r'[0-9]+([.][0-9]+){2}', names.get(p, ''))}
    below = {k for p in agent for k in tree(kids, p)[1:]}
    out['codex'] = {str(root): next((p for p in tree(kids, root) if agent.get(p) == 'codex'), None) for root in q['pids']}
    out['unlisted'] = [{'pid': p, 'host': agent[p]} for p in sorted(agent) if p not in inside and p not in below]
elif q['mode'] == 'stop':
    # again: the first answer was lost or an earlier run stopped here, so the terminal is already a shell; make sure
    # the recorded old process is gone and nobody else resumed the session.
    again, old = q.get('again'), q.get('pid')
    pid, row = (None, None) if again else under(table(), q['root'])
    if again:
        row = session(old) if old else None
        kids, unsure = table(), old and not row and alive(old)
        if unsure and re.search(r'claude|^[0-9]+[.][0-9]+[.][0-9]+$', names.get(old, '')):
            out.update(pid_alive=True, error='process %d may still be the old Claude' % old)
        if row and row.get('sessionId') != q['session']:
            row = None
        pid = old if row else None
        live = [os.path.basename(p)[:-5] for p in records('sessions', '*.json')]
        elsewhere = [n for n in live if n.isdigit() and int(n) != pid and (session(int(n)) or {}).get('sessionId') == q['session']]
        if elsewhere:
            out.update(refused=True, error='session %s already runs as pid %s' % (q['session'], elsewhere[0]))
    if out:
        pass
    elif not again and (not row or row.get('sessionId') != q['session']):
        out.update(refused=True, changed=True, error='the terminal no longer runs session ' + q['session'])
    else:
        # The launcher above Claude can die first, so the old Claude itself must be gone before anything resumes its
        # session, and the proof starts after its last line.
        look = None if again else q.get('look')
        if look:  # state, turn, records, dialog and box once more. About 5 ms lie between this read and the signal
            began = time.time()  # (`hc get` and `hc read` took 5 ms each on the home machine): a change inside it is not seen
            hc_bin = look.get('hc') or shutil.which('hc') or os.path.expanduser('~/.local/bin/hc')
            def read(*words):
                return subprocess.run([hc_bin, *words], capture_output=True, text=True, timeout=1, stdin=subprocess.DEVNULL).stdout
            try:
                screen = read('read', look['terminal'])
                seen = glance_of(json.loads(read('get', look['terminal'], '--json')), screen)
            except (OSError, ValueError, subprocess.SubprocessError):
                seen = None
            if seen != look['was'] or time.time() - began > 1:
                out.update(refused=True, changed=True, error='it changed since the look that cleared it, or could not be read in 1 s')
        roots = [] if again or out else [q['root']]
        for p in roots:
            signal_to(p, signal.SIGKILL if q['kill'] else signal.SIGTERM)
        pid = None if out else pid
        if pid:
            signal_to(pid, signal.SIGTERM)
        for wait in (15, 5) if pid else ():
            end = time.time() + wait
            while alive(pid) and time.time() < end:
                time.sleep(0.1)
            if wait == 15 and alive(pid):
                for p in [pid, *roots]:
                    signal_to(p, signal.SIGKILL)
        if pid and alive(pid):
            out.update(pid_alive=True, error='the old Claude process %d did not exit' % pid)
        path = transcript(q['session'])
        if not out.get('changed'):
            out.update(now=time.time(), size=os.path.getsize(path) if path else 0)
elif q['mode'] == 'verify':
    deadline = time.time() + q['wait']
    while not out and time.time() < deadline:
        path = transcript(q['session'])
        size = os.path.getsize(path) if path else 0
        with open(path, 'rb') if path else open(os.devnull, 'rb') as fh:
            fh.seek(q['size'] if size >= q['size'] else 0)
            for line in fh:
                try:
                    row = json.loads(line)
                    at = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00')).timestamp()
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                model = (row.get('message') or {}).get('model') if row.get('type') == 'assistant' else ''
                if model and model != '<synthetic>' and not row.get('isSidechain') and at > q['since']:
                    out = {'version': row.get('version'), 'model': model, 'effort': row.get('effort')}
                    break
        if not out:
            time.sleep(2)
print(json.dumps(out))
""".replace('__INSTALLED__', inspect.getsource(rules_reread.installed_claude)).replace(
    '__GLANCE__', ''.join(inspect.getsource(f) for f in (working_records, box_of, screen_mode, glance_of)))


def probe(machine, timeout=90, **query) -> dict:
    """PROBE's answer on one machine ({'error': why} when it could not be read)."""
    away = left_alone(machine)
    if away:
        return {'error': 'skipped: ' + away}
    fixture = os.environ.get('SESSION_ROTATE_PROBE')
    query = dict(query, homes=login_homes())
    try:
        if fixture:
            out = subprocess.run([sys.executable, fixture, machine or '', json.dumps(query)], capture_output=True,
                                 text=True, timeout=timeout)
        elif machine:
            out = hc('exec', '-i', '--timeout', str(timeout), '--on', machine, '--', 'python3', '-I', '-',
                     json.dumps(query), timeout=timeout + 30, stdin=PROBE)
        else:
            out = subprocess.run([sys.executable, '-I', '-', json.dumps(query)], capture_output=True, text=True,
                                 timeout=timeout, input=PROBE)
        return json.loads(out.stdout) if out.returncode == 0 else {'error': (out.stderr.strip() or 'probe failed')[-200:]}
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return {'error': str(exc)[:200]}


def stranded(last: dict, info: dict) -> bool:
    """A rotation or restart stopped this Claude and its terminal still sits at the shell, however long ago."""
    return (last.get('step') in LEFT_AT_SHELL and bool(last.get('command')) and last.get('agent') != 'codex'
            and last.get('birth') == info.get('created_ms')
            and foreground_is_shell(info))


def restart_door(target: str, bound=None) -> str:
    """'' when a message to this terminal may go, else why not. While a restart holds it at its shell, zsh would run the
    words as a command, so the sender waits here, at most DOOR_S. A record older than a day holds nobody: one of 22 Dec 2026
    that never got its end made every message on the Mac ask Herdr once more, four days on."""
    held = {a: row for a, row in latest().items() if row.get('step') in (*LEFT_AT_SHELL, 'compacted')
            and time.time() - (row.get('at') or 0) < 86400}
    if not held or not target:
        return ''
    first = detail(target)
    address = first.get('address') or target  # a name
    if address not in held:
        return ''
    deadline = time.time() + (DOOR_S if bound is None else bound)
    while True:
        now, row = detail(address), latest().get(address) or {}
        if not (row.get('step') in (*LEFT_AT_SHELL, 'compacted') and foreground_is_shell(now) and now.get('created_ms') == row.get('birth')):
            return ''
        if time.time() >= deadline:
            return 'NOT SENT: %s is being restarted and stands at its shell, where your text would run as a command.' % address
        time.sleep(min(1.0, max(0.0, deadline - time.time())))


def restart_hold() -> Path:
    return quota_resume.state() / 'restart-all.json'


def restart_running() -> bool:
    """True while restart-all runs: bin/work_queue.py starts nothing then (2026-12-22: it relaunched a duplicate of
    finish-2630 while that worker was being restarted)."""
    try:
        return json.loads(restart_hold().read_text())['until'] > time.time()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def configured_model() -> str:
    """The `model` this config's settings.json names, else the top tier's alias."""
    try:
        return json.loads((HERE.parent / 'settings.json').read_text()).get('model') or ''
    except (OSError, ValueError):
        return ''


def alias(model: str) -> str:
    """The family alias of a model id, so a session pinned to an old release moves to the current one."""
    family = FAMILY.search(model or '')
    return family.group(1) + ('[1m]' if model.endswith('[1m]') else '') if family else ''


def newest_release(model: str) -> str:
    """The newest model id of an alias's family in Claude Code's own catalog, '' when the catalog is unreadable."""
    ids = [m.get('id') or '' for m in (agent_setup.claude_catalog() or {}).get('models', [])]
    return max((i for i in ids if alias(i) == alias(model).replace('[1m]', '')), key=numbers, default='')


ENV_LABEL = 'launch_env'


def launch_parts(info: dict, last: dict) -> tuple:
    """(env assignments, launcher or '', the launcher's current arguments) of a terminal. One that was restarted is a shell in Herdr's
    record, so its environment comes from the label its first start left (tab_resume.py), else from its last restart row."""
    argv, fg = info.get('argv') or [], (info.get('foreground') or {}).get('argv') or []
    at = next((i for i, a in enumerate(argv) if a.endswith('-launch.py')), None)
    before = argv[:at or 0]
    env = [x for i, a in enumerate(before) if a == '-u' and i + 1 < len(before) for x in ('-u', before[i + 1])]
    env += [a for a in before if re.match(r'[A-Za-z_]\w*=', a) and not a.startswith('AGENT_CLAUDE_FIRST_TASK=')]
    if at is None:
        kept = (info.get('labels') or {}).get(ENV_LABEL)
        env = json.loads(kept) if kept else (last.get('env') or []) if last.get('birth') == info.get('created_ms') else env
    start = next((i for i, a in enumerate(fg) if a.endswith('-launch.py') or '/claude/versions/' in a
                  or Path(a).name in ('claude', 'codex')), None)
    launcher = next((a for a in [*fg, *argv] if a.endswith('-launch.py')), '')
    return env, launcher, fg[start + 1:] if start is not None else []


def flag_value(flags: list, name: str) -> str:
    for i, arg in enumerate(flags):
        if arg == name:
            return flags[i + 1] if i + 1 < len(flags) else ''
        if arg.startswith(name + '='):
            return arg.split('=', 1)[1]
    return ''


def without(flags: list, *names) -> list:
    out, skip = [], False
    for arg in flags:
        if skip:
            skip = False
        elif arg in names:
            skip = True
        elif arg.split('=', 1)[0] not in names:
            out.append(arg)
    return out


def restart_plan(info: dict, last: dict, wanted='', home=None) -> dict:
    """Environment, launcher, flags, model and effort of one terminal's relaunch. A worker keeps the tier it was
    dispatched on; every other agent takes --model, else the configured model."""
    env, launcher, args = launch_parts(info, last)
    flags = split_flags(args)[0]
    worker = 'AGENT_DELEGATED_WORKER=1' in env
    own = alias(flag_value(flags, '--model')) if worker else ''
    model = own or alias(wanted) or alias(configured_model()) or agent_setup.CLAUDE_TIER_ALIASES['top']
    effort = (flag_value(flags, '--effort') if worker else '') or agent_setup.effort_for(model) or ''
    return dict(env=on_home(env, home), launcher=launcher or '~/.agents/bin/' + LAUNCHER['claude-code'], model=model,
                effort=effort, flags=without(flags, '--model', '--effort'))


def own_plan(info: dict, last: dict, settings: dict, home=None) -> tuple:
    """(plan, '') that brings the session back with the model, effort, permission mode and added folders it has now, or
    (None, why that cannot be passed on). Never a wider permission mode than it has."""
    env, launcher, args = launch_parts(info, last)
    flags, mode = split_flags(args)[0], settings['mode']
    bypass = {'--dangerously-skip-permissions', '--allow-dangerously-skip-permissions'}
    if mode == 'bypassPermissions' and not bypass & set(flags):
        return None, 'it is in bypass mode, which its start flags do not allow again'
    model, started = settings['model'], alias(flag_value(flags, '--model'))
    if started.endswith('[1m]') and alias(model) + '[1m]' == started:
        model += '[1m]'  # a reply names the model without its long window
    rest, dirs, adding = [], list(settings['dirs']), False
    for arg in without(flags, '--model', '--effort', '--permission-mode'):
        name, _, value = arg.partition('=')
        if name == '--add-dir':
            adding = not value
            dirs += [value] if value else []
        elif adding and not arg.startswith('-'):
            dirs.append(arg)
        else:
            adding = False
            if mode == 'bypassPermissions' or arg != '--dangerously-skip-permissions':  # that flag would widen it
                rest.append(arg)
    dirs = list(dict.fromkeys(dirs))
    rest += (['--add-dir', *dirs] if dirs else []) + ['--permission-mode', 'manual' if mode == 'default' else mode]
    return dict(env=on_home(env, home), launcher=launcher or '~/.agents/bin/' + LAUNCHER['claude-code'], model=model,
                effort=settings['effort'], flags=rest), ''


def role_skill(info: dict) -> str:
    try:
        roles = json.loads((HERE.parent / 'contracts' / 'agent_roles.json').read_text())['roles']
    except (OSError, ValueError, KeyError):
        return ''
    role = (info.get('labels') or {}).get('role')
    return next((r.get('skill') or '' for r in roles if r['role'] == role), '')


def restart_brief(info: dict, note='', report='', parts=(), before=None, why='') -> str:
    """The resumed session's first prompt: one line, because it is typed into a shell. parts names what changed when the
    restart started by itself; before is moment()'s reading, whose helpers and wake-ups died with the old process."""
    skill = '' if why else role_skill(info)
    why = why or ('This session restarted by itself, because these parts of the config only reach a new process: %s. ' % ', '.join(parts)
           if parts else 'Simon ordered every session restarted onto the current Claude and model. ')
    return (('/sk:%s ' % skill if skill else '') + '[from session-rotate] ' + why + 'This is the same conversation in a fresh process, same terminal address, '
            'files untouched. First: your last tool call may have been cut off, so check its effect before repeating '
            'it; re-arm what died with the old process, checking first that it is not still running (background shells, Monitors, '
            'subagents, and session crons '
            'per `python3 ~/.agents/bin/scheduled_tasks.py list`); show again any question or permission dialog that '
            'was open.' + (' Your checkpoint: %s.' % note if note else '')
            + lost(before or {})
            + (' Results of the other terminals: %s; the final line arrives by hc send.' % report if report else '')
            + ' Then continue where you were; with nothing left to do, reply only: restarted.')


def lost(before: dict) -> str:
    """What ended with the old process, for the brief: its helpers and its one wake-up, and after a restart of the machine
    (tab_resume.py) its background commands and its terminals."""
    named = ['%s (%s) in %s' % (h['id'], h['task'], h['folder']) for h in before.get('helpers', [])]
    wakes = [t.split(':')[0] + ':' + t.split(':')[1] for t in before.get('timers', []) if t.startswith('wakes ')]
    parts = (('Subagents that had not finished', named, 'Each keeps its history and its files: continue it with SendMessage to its id.'),
             ('Background commands that ended', before.get('shells') or [], 'Start again what is still needed.'),
             ('Your terminals that ended', before.get('ended') or [], 'Read each with `hc read` and go on with its work.'))
    return (''.join(' %s: %s%s. %s' % (what, '; '.join(names[:8]), '; and %d more' % (len(names) - 8) if len(names) > 8 else '', then)
                    for what, names, then in parts if names)
            + (' Set your next wake-up again (it %s).' % wakes[0] if wakes else ''))


def restart_argv(plan: dict, session: str) -> list:
    return [*(['env', *plan['env']] if plan['env'] else []), plan['launcher'], *plan['flags'], '--model', plan['model'],
            *(['--effort', plan['effort']] if plan['effort'] else []), '--resume', session]


def restart_command(plan: dict, session: str, brief: str) -> str:
    return 'clear && ' + shell_join([*restart_argv(plan, session), brief])


def checkpoint_ask(address: str, nonce: str, grace: int) -> str:
    ack = ack_path(address)
    return ('[from session-rotate] SESSION RESTART (bin/session_rotate.py restart-all, Simon\'s order for every terminal, no deferral): this '
            'terminal restarts in %d s at most and resumes this same conversation; files are untouched. Finish or '
            'safely stop only your current atomic step, start nothing new, write <your cwd>/.context/resume-rotate-%s.md '
            '(live workers, PRs, background jobs and crons to re-arm, uncommitted paths, exact next action), then run '
            '`mkdir -p ~/.agents/state/quota/acks && echo "ROTATE-READY <absolute note path> SESSION '
            '$CLAUDE_CODE_SESSION_ID ATTEMPT %s" > %s` and end your turn.' % (grace, address.replace('/', '-'), nonce, ack))


def restarted(info: dict, session: str) -> bool:
    fg = (info.get('foreground') or {}).get('argv') or []
    return any(fg[i:i + 2] == ['--resume', session] for i in range(len(fg) - 1))


def quiesce(address: str, info: dict, grace: int, ask: bool, busy=False):
    """Bring a working agent, or an idle one that owns background work, to rest within grace seconds and return its
    note path, '' for none. A blocked agent has a dialog open: text would answer it, so it is asked nothing.
    An agent whose state Herdr does not show may be in the middle of its work: only its own answer proves it stopped,
    so without one, or a turn seen to end after the ask, it returns None and nothing is stopped."""
    unseen = not state_of(info)
    if unseen and not ask:
        return None
    if state_of(info) != 'working' and not unseen and not (busy and ask and state_of(info) in ('idle', 'done')):
        return ''
    nonce, got, asked_ms = secrets.token_hex(4), [None], int(time.time() * 1000)
    if ask:
        clear_ack(address)
        hc('send', address, checkpoint_ask(address, nonce, grace), timeout=90)

    def resting():
        got[0] = parse_ack(ack_text(address), nonce) if ask else None
        return bool(got[0]) or settled_after(address, asked_ms)
    rested = wait_until(resting, grace, address)
    if rested:
        wait_until(lambda: state_of(detail(address)) != 'working', 20, address)  # the acking turn's last lines
    if unseen:
        time.sleep(ACK_END_S if got[0] else 0)
        return got[0][1] if got[0] else '' if rested else None  # a turn seen to start and end is an answer too
    if state_of(detail(address)) == 'working':
        hc('interrupt', address)
        wait_until(lambda: state_of(detail(address)) != 'working', 20, address)
    return got[0][1] if got[0] else ''


def type_relaunch(address: str, command: str, session: str, wait: float, birth, back=None) -> bool:
    """Both restarts type their command here: only into that terminal's own shell, twice at most. `back` tells a running
    successor from its hc record."""
    back = back or (lambda now: restarted(now, session))
    for _ in range(2):
        time.sleep(SETTLE_S)
        wait_until(lambda: foreground_is_shell(detail(address)) or back(detail(address)), SHELL_WAIT_S, address)
        now = detail(address)
        if not foreground_is_shell(now) or now.get('created_ms') != birth:  # never type into another program
            return back(now)
        hc('send', address, command, raw=True)
        if wait_until(lambda: back(detail(address)), wait, address):
            return True
        now = detail(address)
        if not foreground_is_shell(now) or now.get('created_ms') != birth:
            return False
        hc('keys', address, 'ctrl+c')
    return False


RESUME_ASK = re.compile(r'Resume this conversation\?|Resume from summary')
ASKS_RESUME = "it asks 'Resume this conversation?'; nobody answers that for you: answer it in that terminal"


def asks_to_resume(address: str) -> bool:
    """True while Claude Code asks how to resume: that question stands where the prompt box would."""
    try:
        screen = hc('read', address, timeout=30).stdout
    except subprocess.SubprocessError:
        return False
    return box_of(screen)[0] is None and bool(RESUME_ASK.search(screen))


def readable(address: str) -> dict:
    for _ in range(3):
        info = detail(address)
        if info:
            return info
        time.sleep(2)
    return {}


def back_to_work(address: str, why: str, unkeep: bool, disturbed: bool) -> bool:
    """The restart did not happen: undo hc keep and tell an agent that was asked to stop to carry on. True when an
    agent, not a shell, is seen in the terminal; an unreadable one keeps its mark, since its agent may be gone."""
    try:
        now = readable(address)
        running = bool(now) and not foreground_is_shell(now)
        if running and unkeep:
            hc('keep', address, '--off')
        if running and disturbed and state_of(now) != 'blocked' and typed_text(address) != 'text':
            hc('send', address, '[from session-rotate] The restart did not happen (%s). You are the same process as '
               'before: start what you held back and continue where you were.' % why)
        return running
    except (subprocess.SubprocessError, OSError):
        return False


def restart_one(target: dict, wanted='', grace=GRACE_S, ask=True, report='', wait=RELAUNCH_WAIT_S, auto=None) -> dict:
    """Restart one terminal in place and return its row, verified from the transcript it wrote afterwards. auto, from the
    automatic start: {'note', 'parts', 'guard'}; the session is already at rest, nothing is interrupted, and guard() is
    asked once more right before the stop: a reason means it waits."""
    address, machine, last = target['address'], target['machine'], target['last']
    look = None
    row, command, down = dict(address=address, name=target['name'], method=target['method'],
                              last=target['role'] == 'orchestrator'), '', False
    kept = disturbed = False
    try:
        if target['method'] == 'finish':  # an earlier run left it at its shell
            command, session, down = last['command'], last['session'], True
            facts, stopped = {k: v for k, v in last.items() if k not in ('address', 'step', 'at', 'reason')}, {}
            if 'since' not in facts:  # a rotation's command carries no prompt, and only a reply proves the restart
                flags = shlex.split(command)
                facts.update(model=flag_value(flags, '--model'), effort=flag_value(flags, '--effort'))
                command = facts['command'] = command + ' ' + shlex.quote(restart_brief(target['info'], last.get('note') or ''))
        else:
            session = target['session']
            first = glance(address) if auto else None  # what changes after this look holds the stop
            info = readable(address)
            disturbed = bool(auto['note']) if auto else bool(info) and state_of(info) in ('working', '') or bool(target['busy'] and ask and state_of(info) in ('idle', 'done'))
            if not auto and typed_text(address) == 'text':  # his words are in no transcript: a stop would lose them
                return dict(row, verdict='WAITS', why=UNSENT + '; left running')
            note = auto['note'] if auto else quiesce(address, info, grace, ask, target['busy']) if info else ''
            info = readable(address)
            if not info:
                back_to_work(address, 'hc could not read this terminal', False, disturbed)
                return dict(row, verdict='FAILED', why='hc could not read it; left running')
            if note is None:
                back_to_work(address, 'it did not answer in %d s' % grace, False, disturbed and ask)
                return dict(row, verdict='FAILED', why='Herdr shows no working or idle state for it and it did not answer, so it '
                            'may be busy; left running. Once its work is done: restart-all --only %s from another terminal' % address)
            before = here_on(machine, mode='moment', **known(target))
            why = auto['guard'](info, before) if auto else UNSENT if typed_text(address) == 'text' else ''
            plan = {}
            if not why:
                plan, why = (own_plan(info, last, before['settings'], target.get('home')) if auto else
                             (restart_plan(info, last, wanted, target.get('home')), ''))
            if not why and auto:
                why = '' if first else 'its prompt box cannot be read (a dialog may be open)'
                look = dict(terminal=address.split('/')[-1], was=first, hc=os.environ.get('SESSION_ROTATE_HC'))
            if why:
                back_to_work(address, why, False, disturbed)
                return dict(row, verdict='WAITS', why=why)
            command = restart_command(plan, session, restart_brief(info, note, report, auto['parts'] if auto else (), before))
            worker = target['method'] == 'worker'
            facts = dict(agent='claude-code', birth=info.get('created_ms'), session=session, note=note, command=command,
                         env=plan['env'], model=plan['model'], effort=plan['effort'], pid=target['pid'],
                         unkeep=worker and (not target['keep'] or bool(last.get('unkeep')) and last.get('step') in ('stopping', 'stopped')),
                         since=time.time(), size=0, helpers=before.get('helpers', []))
            root = info.get('pid') if worker else (info.get('foreground') or {}).get('pid')
            if worker and hc('keep', address).returncode:
                back_to_work(address, 'hc keep refused', False, disturbed)
                return dict(row, verdict='FAILED', why='hc keep refused; the agent was left running')
            kept = facts['unkeep']
            record(address=address, step='stopping', **facts)  # before the signal: a lost answer must stay recoverable
            for tries in range(2):  # a dropped connection is tried once more while Claude still holds the terminal
                stopped = probe(machine, mode='stop', root=root, session=session, kill=worker, pid=target['pid'], look=look)
                if 'now' in stopped or stopped.get('refused') and not tries:
                    break
                # The first try may have stopped it and lost the answer; the second is then refused. The screen decides.
                if wait_until(lambda: foreground_is_shell(detail(address)), SHELL_WAIT_S, address):
                    break
            here = readable(address)
            if here and not foreground_is_shell(here) and 'now' not in stopped:
                back_to_work(address, stopped['error'], kept, disturbed)
                record(address=address, step='refused', reason=stopped['error'], **facts)
                return dict(row, verdict='WAITS' if auto and stopped.get('changed') else 'FAILED', why=stopped['error'] + '; left running')
            down = True
            if not here and not readable(address):
                stop(address, 'hc cannot read it since the stop was sent', **facts)
                return dict(row, verdict='FAILED', command=command, why='hc cannot read it since the stop was sent, so it may '
                            'be stopped; run restart-all --only %s once its machine answers' % address)
            if not wait_until(lambda: foreground_is_shell(detail(address)), SHELL_WAIT_S, address):
                stop(address, 'its shell did not come back', **facts)
                return dict(row, verdict='FAILED', command=command,
                            why='its shell did not come back; ' + (stopped.get('error') or 'read its screen'))
        if 'now' not in stopped:
            stopped = probe(machine, mode='stop', root=0, session=session, kill=False, pid=facts.get('pid'), again=True)
        if stopped.get('error'):  # never a second writer on one session
            stop(address, stopped['error'], **facts)
            return dict(row, verdict='FAILED', why=stopped['error'], command=command)
        facts.update(since=stopped['now'], size=stopped['size'])
        record(address=address, step='stopping', **facts)
        if not type_relaunch(address, command, session, wait, facts['birth']):
            stop(address, 'the relaunch did not start', **facts)
            return dict(row, verdict='FAILED', why='the relaunch did not start', command=command)
        down = disturbed = False  # it restarted: an error from here on never tells it otherwise
        kept = False  # nothing to undo: it stays kept, so the next restart of its machine brings it back too (tab_resume.py)
        deadline = time.time() + VERIFY_S
        while True:
            seen = probe(machine, timeout=60, mode='verify', session=session, since=facts['since'], size=facts['size'],
                         wait=min(20, VERIFY_S))
            if foreground_is_shell(detail(address)):
                stop(address, 'Claude exited after the relaunch', **facts)
                return dict(row, verdict='FAILED', why='Claude exited after the relaunch; read its screen', command=command)
            if not seen.get('model') and asks_to_resume(address):
                record(address=address, step='checked', reason=ASKS_RESUME, **facts)
                return dict(row, verdict='CHECK', why=ASKS_RESUME)
            if seen.get('model') or time.time() > deadline:
                break
            time.sleep(1)
        row.update({k: seen.get(k) for k in ('version', 'model', 'effort')})
        why = verdict(seen, target['installed'], facts['model'], facts['effort'])
        if target['method'] != 'finish' and not before.get('error'):
            why = '; '.join(x for x in (why, prove(target, info, before, facts['since'])) if x)
        record(address=address, step='checked' if why else 'confirmed', reason=why, **facts)
        return dict(row, verdict='CHECK' if why else 'OK', why=why)
    except (subprocess.SubprocessError, OSError, KeyError, ValueError) as exc:
        running = back_to_work(address, 'an error in the driver', kept and not down, disturbed and not down)
        return dict(row, verdict='FAILED', why='error: %s' % exc, **({'command': command} if command and not running else {}))


def numbers(text: str) -> tuple:
    return tuple(int(n) for n in re.findall(r'\d+', text or ''))


def verdict(seen: dict, installed: str, model: str, effort: str) -> str:
    """'' when the answer after the restart matches, else what differs."""
    if not seen.get('model'):
        return 'no reply after the restart yet: ' + (seen.get('error') or 'read its screen')
    wrong = []
    if installed and numbers(seen.get('version')) < numbers(installed):
        wrong.append('version %s, installed %s' % (seen.get('version'), installed))
    exact = model.startswith('claude-')  # a restart by itself brings the very model back, an order only the family
    if seen['model'] != model.replace('[1m]', '') if exact else alias(seen['model']) != alias(model).replace('[1m]', ''):
        wrong.append('model %s, wanted %s' % (seen['model'], model))
    elif not exact and numbers(seen['model']) < numbers(newest_release(model)):
        wrong.append('model %s, newest %s' % (seen['model'], newest_release(model)))
    if effort and seen.get('effort') != effort:
        wrong.append('effort %s, wanted %s' % (seen.get('effort'), effort))
    return '; '.join(wrong)


def older_models(rows: list) -> None:
    """Mark a row whose model is an older release of its family than another row's: an alias resolves to one release."""
    newest = {}
    for row in rows:
        family = alias(row.get('model') or '')
        newest[family] = max(newest.get(family, ()), numbers(row.get('model')))
    for row in rows:
        if row['verdict'] == 'OK' and numbers(row['model']) < newest[alias(row['model'])]:
            row.update(verdict='CHECK', why='model %s is older than the same alias elsewhere' % row['model'])


def fleet(only=None, update=False, everyone=None) -> tuple:
    """(targets, notes): every Claude terminal with its restart method, and every line that is not restarted. With
    everyone (a dict, for the automatic start) Codex terminals are targets too and each machine's facts are put in it."""
    notes, targets, infos = [], [], {}
    machines = {None}
    try:
        listed = hc('machine', 'ls', '--json')
        if listed.returncode:
            raise ValueError('hc machine ls failed')
        for m in json.loads(listed.stdout).get('machines', []):
            if m.get('state') == 'connected':
                machines.add(m['name'])
            elif not only:
                notes.append('%s: machine %s, its terminals were NOT restarted' % (m['name'], m.get('state')))
    except (ValueError, KeyError, subprocess.SubprocessError):
        notes.append('hc machine ls failed: a machine with no listed terminal was NOT restarted')
    rows, terms = latest(), []
    live = [t for t in terminals() if t.get('state', 'live') == 'live'
            and (not only or {t['address'], t.get('name')} & set(only))]
    away = {m: left_alone(m) for m in machines | {machine_of(t['address']) for t in live}}
    for m, why in sorted((m or '', why) for m, why in away.items() if why):
        notes.append('%s: %s, its terminals were NOT restarted' % (m or 'this machine', why))
    machines = {m for m in machines if not away[m]}
    live = [t for t in live if not away[machine_of(t['address'])]]
    unlabelled = [t['address'] for t in live if t.get('agent') not in LAUNCHER]
    with ThreadPoolExecutor(16) as pool:
        hidden = {a for a, found in zip(unlabelled, pool.map(lambda a: claude_inside(detail(a)), unlabelled)) if found}
    for term in live:
        last = rows.get(term['address']) or {}
        if term.get('agent') in LAUNCHER or term['address'] in hidden or last.get('step') in LEFT_AT_SHELL and last.get('command'):
            terms.append((term, last))
            machines.add(machine_of(term['address']))
    with ThreadPoolExecutor(16) as pool:
        infos = dict(zip([t['address'] for t, _ in terms], pool.map(lambda x: detail(x[0]['address']), terms)))
        asks = {m: pool.submit(probe, m, 200, mode='facts', update=update, pids=[
            infos[t['address']].get('pid') for t, _ in terms
            if machine_of(t['address']) == m and infos[t['address']].get('pid')]) for m in machines}
        facts = {m: f.result() for m, f in asks.items()}
    if everyone is not None:
        everyone.update(facts)
    for machine, got in facts.items():
        where = machine or 'this machine'
        if got.get('error'):
            notes.append('%s: unreadable (%s), its terminals were NOT restarted' % (where, got['error']))
        if got.get('update', 'ok') != 'ok':
            notes.append('%s: claude update failed (%s); restarting on %s' % (where, got['update'], got.get('installed')))
        if not only and everyone is None:
            notes += ['%s: Claude pid %s (%s) in %s runs outside Herdr: type /restart in it' % (
                where, o['pid'], o['version'], o['cwd']) for o in got.get('outside', []) if not o.get('headless')]
    for term, last in terms:
        address, info = term['address'], infos[term['address']]
        got = facts[machine_of(address)]
        found = got.get('sessions', {}).get(str(info.get('pid'))) or {}
        target = dict(address=address, name=term.get('name') or (info.get('labels') or {}).get('role') or '-', last=last,
                      machine=machine_of(address), installed=got.get('installed') or '',
                      keep=bool(info.get('keep')), role=(info.get('labels') or {}).get('role'), info=info,
                      session=found.get('session'), busy=bool(found.get('busy')), pid=found.get('pid'), running=found.get('version'), state=state_of(info),
                      home=found.get('home'))
        target['agent'] = 'codex' if term.get('agent') == 'codex' else 'claude-code'
        target['worker'] = 'AGENT_DELEGATED_WORKER=1' in launch_parts(info, last)[0]
        if stranded(last, info):
            target['method'] = 'finish'
        elif term.get('agent') == 'codex' and everyone is not None:
            target.update(method='codex' if shell_hosted(info) else 'codex-run', pid=(got.get('codex') or {}).get(str(info.get('pid'))))
        elif term.get('agent') == 'codex':
            notes.append('%s (%s): Codex, not a Claude terminal: left running' % (address, target['name']))
            continue
        elif got.get('error'):
            continue
        elif not target['session']:
            if term.get('agent') in LAUNCHER or address in hidden:
                notes.append('%s (%s): no Claude session found under it, NOT restarted' % (address, target['name']))
            continue
        elif split_flags(launch_parts(info, last)[2])[1]:
            notes.append('%s (%s): started with %s, which this tool does not know how to carry over, NOT restarted' % (
                address, target['name'], ', '.join(split_flags(launch_parts(info, last)[2])[1])))
            continue
        else:
            target['method'] = 'shell' if shell_hosted(info) else 'worker'
        targets.append(target)
    named = {x for t in targets for x in (t['address'], t['name'])}
    notes += ['%s: not found or not a running Claude terminal, NOT restarted' % n for n in only or [] if n not in named]
    return targets, notes


def headline(rows: list, notes: list) -> str:
    """The one line that travels: a machine or terminal nobody restarted is in it, never only in the notes."""
    gaps = [n for n in notes if 'NOT restarted' in n]
    bad = ['%s %s: %s' % (r['address'], r['name'], r['why']) for r in rows if r['verdict'] != 'OK']
    return '%d of %d Claude terminals restarted and verified from their own transcripts%s' % (
        len(rows) - len(bad), len(rows), ''.join('; ' + x for x in [*bad, *gaps]))


def render(rows: list, notes: list) -> str:
    lines = [headline(rows, notes), '',
             '| Terminal | Name | Method | Version | Model | Effort | Verdict |', '|---|---|---|---|---|---|---|']
    lines += ['| %s | %s | %s | %s | %s | %s | %s |' % (
        r['address'], r['name'], r['method'], r.get('version') or '-', r.get('model') or '-', r.get('effort') or '-',
        r['verdict'] + (': ' + r['why'] if r.get('why') else '')) for r in rows]
    lines += ['', *('- ' + n for n in notes)] if notes else []
    lines += ['', *('- %s: type in its shell: `%s`' % (r['address'], r['command']) for r in rows if r.get('command'))]
    return '\n'.join(lines).rstrip() + '\n'


def observer_root(session: str, cwd: str) -> str:
    """The checkout this Orchestrator's fleet events are subscribed for. Read it before the stop: ending a session
    deletes its subscription."""
    import machine_allocator as alloc
    try:
        return (alloc.event_session(cwd, session)[1] / 'subscription').read_text()
    except (OSError, TypeError):
        return cwd


def rearm_observer(address: str, session: str, root: str) -> str:
    """'' once the five-minute fleet observer has written a new reading, else why not. WHY: 2026-12-22 it stayed dead
    for 91 minutes after a restart. Ending a session ends its observer, while the old process can keep the run lock and
    read nothing, so `event --enable` alone starts none."""
    import machine_allocator as alloc
    import orchestrator_log
    import scheduled_tasks
    if not alloc.event_leader():
        return ''
    binding = alloc.event_session(root, session)
    if not binding:
        return 'the five-minute observer was not re-armed: no valid session id'

    def state():
        try:
            return scheduled_tasks.fleet_state(scheduled_tasks.fleet_owner_directory(binding[1]))
        except (OSError, ValueError):
            return {}

    def owned(now):
        return bool(now.get('parent') and not now.get('ended') and scheduled_tasks.native_parent(now['parent'], now.get('birth')))

    def read_since(begun, now):
        path = Path(orchestrator_log.log_path())
        with path.open('rb') as fh:
            fh.seek(max(0, path.stat().st_size - 512 * 1024))
            for line in fh.read().splitlines()[1:]:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (row.get('t') in ('observation-sample', 'observation-event') and row.get('result') in ('pass', 'fail')
                        and row.get('epoch', 0) >= begun and row.get('watch') in (now.get('watch'), now.get('report_watch'))):
                    return True
        return False
    old = state()
    if old.get('watch') and not owned(old):
        for term in terminals():
            if term.get('name') == 'obs-' + old['watch'][:16]:
                hc('kill', term['address'])
    env = {k: v for k, v in quota_resume.child_env().items() if k not in (
        'AGENT_DELEGATED_WORKER', 'AGENT_PROMPT_BACKGROUND', 'CODEX_THREAD_ID', 'CODEX_SESSION_ID', 'CLAUDE_CODE_SESSION_ID')}
    env['HC_TERMINAL_ID'] = address
    enable = [sys.executable, str(HERE / 'machine_allocator.py'), 'event', '--enable', '--root', root, '--session', session]
    begun = time.time()
    subprocess.run(enable, cwd=root, env=env, capture_output=True, timeout=60)
    asked = 0
    while time.time() - begun < OBSERVER_WAIT_S:
        now = state()
        if owned(now) and now.get('started') and read_since(begun, now):
            return ''
        if time.time() - asked > (60 if owned(now) else 16):  # arming refuses a second start within 15 s
            subprocess.run([sys.executable, str(HERE / 'scheduled_tasks.py'), 'fleet-notify', root, session,
                            secrets.token_hex(32)], cwd=root, env=env, capture_output=True, timeout=60)
            asked = time.time()
        time.sleep(2)
    return 'the five-minute observer wrote no reading in %d s; from its own shell run: %s' % (OBSERVER_WAIT_S, shlex.join(enable))


def drive(rows: list, notes: list, only, wanted: str, grace: int, caller: str, report: Path, wait: float) -> None:
    """Restart everything in waves, the caller and Orchestrators last, filling rows and notes as it goes."""
    started = time.time()

    def wave(targets, final=False):
        if not targets:
            return
        restart_hold().write_text(json.dumps({'until': time.time() + RESTART_HOLD_S, 'pid': os.getpid()}))
        report.write_text(render(rows, notes) + ('\nRestarting now: %s\n' % ', '.join(t['address'] for t in targets)))
        with ThreadPoolExecutor(len(targets)) as pool:
            rows.extend(pool.map(lambda t: restart_one(t, wanted, grace, ask=t['address'] != caller,
                                                       report=str(report) if final else '', wait=wait), targets))
    restart_hold().write_text(json.dumps({'until': time.time() + RESTART_HOLD_S, 'pid': os.getpid()}))
    targets, found = fleet(only, update=True)
    notes += found
    last = [t for t in targets if t['address'] == caller or t['role'] == 'orchestrator']
    wave([t for t in targets if t not in last])
    seen = {t['address'] for t in targets}  # a launch already past its hold check when the hold was set
    try:
        again, found = fleet(only)
        notes += [n for n in found if n not in notes and ('unreadable (' in n or 'hc machine ls failed' in n)]
        late = [t for t in again if t['address'] not in seen and (
            (t['info'].get('created_ms') or 0) < started * 1000 or numbers(t['running']) < numbers(t['installed']))]
    except (subprocess.SubprocessError, OSError) as exc:
        late = []
        notes.append('second scan failed (%s): a terminal launched just before the restart may be NOT restarted' % exc)
    notes[:] = [n for n in notes if n.split(' (')[0] not in {t['address'] for t in late}]
    if not newest_release('opus'):
        notes.append('the model catalog is unreadable: releases were only compared between terminals')
    wave(late)
    bosses = {t['address']: (t['session'] or t['last'].get('session'), t['info'].get('cwd')) for t in last
              if t['role'] == 'orchestrator' and not t['machine']}
    roots = {a: observer_root(*b) for a, b in bosses.items()}
    wave(last, final=True)
    older_models(rows)
    for row in [r for r in rows if r['address'] in bosses and r['verdict'] != 'FAILED' and not isolated()]:
        try:
            why = rearm_observer(row['address'], bosses[row['address']][0], roots[row['address']])
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            why = 'the five-minute observer was not re-armed: %s' % exc
        if why:
            row.update(verdict='CHECK', why='; '.join(x for x in (row['why'], why) if x))
        else:
            notes.append('%s: five-minute observer live, new reading written after the restart' % row['address'])


def restart_all(only=None, wanted='', grace=GRACE_S, caller='', report=None, wait=RELAUNCH_WAIT_S) -> int:
    """The driver: must run outside every terminal it restarts (cmd_restart_all detaches it). Every way it ends
    reaches the report and the caller, who was told to wait for it."""
    report, rows, notes, locks = report or report_path(), [], [], {}
    try:
        deadline = time.time() + LOCK_WAIT_S
        while True:  # switch.lock too: a subscription migration must not move an agent that is being restarted
            for name in ('rotate.lock', 'switch.lock'):
                locks[name] = locks.get(name) or rotation_lock(name)
            if all(locks.values()) or time.time() > deadline:
                break
            time.sleep(min(5, LOCK_WAIT_S))
        if all(locks.values()):
            drive(rows, notes, only, wanted, grace, caller, report, wait)
            text = render(rows, notes)
        else:
            text = 'nothing was restarted: another rotation or a subscription migration is running; run it again after\n'
    except Exception as exc:  # noqa: BLE001 - a silent driver leaves every session waiting
        notes.append('restart-all stopped on an error, the rest was NOT restarted: %r; run it again' % exc)
        text = render(rows, notes)
    finally:
        if locks and all(locks.values()):  # a refused second run leaves the first run's hold alone
            restart_hold().unlink(missing_ok=True)
        for lock in locks.values():
            if lock:
                lock.close()
    report.write_text(text)
    print(text)
    ends = {r['address'] for r in rows if r.get('last')} | ({caller} if caller else set())
    for address in sorted(ends):
        tell(address, 'restart-all finished: %s. Full table: %s' % (text.splitlines()[0], report))
    return 0 if rows and all(r['verdict'] == 'OK' for r in rows) and 'NOT restarted' not in ' '.join(notes) else 1


def tell(address: str, text: str, agent=None) -> bool:
    """Send one report into a terminal; True when it went. Never into a shell, a dialog or a box that holds typed words.
    agent, from the automatic start: the box then has to be read and empty, or the report waits for the next pass."""
    try:
        now = detail(address)
        box = typed_text(address, agent or 'claude-code') if now else None
        if (now and state_of(now) != 'blocked' and box != 'text' and not (agent and box is None) and not foreground_is_shell(now)
                and not (box is None and asks_to_resume(address))):
            return hc('send', address, '[from session-rotate] ' + text, raw=True, timeout=120).returncode == 0
    except (subprocess.SubprocessError, OSError) as exc:
        print('%s: result not delivered: %s' % (address, exc))
    return False


def report_path() -> Path:
    folder = quota_resume.state() / 'restart-reports'
    folder.mkdir(exist_ok=True)
    return folder / time.strftime('%Y-%m-%dT%H%M%S.md')


def cmd_restart_all(args) -> int:
    only = [n for n in (args.only or '').split(',') if n]
    if args.model and not alias(args.model):
        print('restart-all: unknown model "%s"; use opus, sonnet, haiku or fable' % args.model)
        return 2
    caller = os.environ.get('HC_TERMINAL_ID', '')
    if args.dry_run:
        targets, notes = fleet(only)
        for t in targets:
            plan = {} if t['method'] == 'finish' else restart_plan(t['info'], t['last'], args.model)
            print('%s %s: %s, %s, Claude %s -> %s, --model %s --effort %s%s' % (
                t['address'], t['name'], t['method'], (t['state'] or ('at its shell' if t['method'] == 'finish' else 'state not shown by Herdr')) + (' with background work' if t['busy'] else ''), t['running'] or '-', t['installed'],
                plan.get('model') or t['last'].get('model'), plan.get('effort') or t['last'].get('effort') or '-',
                ', last' if t['address'] == caller or t['role'] == 'orchestrator' else ''))
        print('\n'.join(['%d Claude terminals would restart' % len(targets), *('- ' + n for n in notes)]))
        return 0
    if not os.environ.get('SESSION_ROTATE_HC'):  # not under a test's fake hc
        import config_home
        if not config_home.is_home()[0]:
            print('restart-all: run it on the home machine; the launch hold and its locks live there')
            return 2
        if args.foreground and caller:
            print('restart-all: --foreground from a Herdr terminal would interrupt its own driver; leave it out')
            return 2
    if args.foreground:
        return restart_all(only, args.model, args.grace, caller, wait=args.relaunch_wait)
    if isolated():
        print('restart-all: not started from a test or fixture environment')
        return 1
    report = report_path()
    env = {k: v for k, v in quota_resume.child_env().items() if k != 'HC_TERMINAL_ID'}
    argv = [sys.executable, str(Path(__file__).resolve()), 'restart-driver', '--report', str(report), '--caller', caller,
            '--model', args.model, '--grace', str(args.grace), '--only', args.only or '']
    with report.with_suffix('.log').open('a') as log:
        pid = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                               env=env).pid
    print('restart-all: driver pid %d restarts every terminal now, this one last.\nReport: %s\nEND YOUR TURN NOW and '
          'start nothing: this session resumes by itself and gets the result.' % (pid, report))
    return 0


# ---------- by itself: after a landing, exactly the sessions that need it ----------
LANDING_QUIET_S = 600      # several landings are one restart
BUNDLE_MAX_S = 3600        # and none waits longer than this for the next landing
ASK_AFTER_S = 3600         # a session that never rests is asked once to save its work
TELL_AFTER_S = 86400       # then its lead hears it, once
DOOR_S = float(os.environ.get('SESSION_ROTATE_DOOR_S') or 45)  # a sender waits this long, under the Bash hook's 90 s
OBSERVE_S = float(os.environ.get('SESSION_ROTATE_OBSERVE_S') or 3)  # `attach --observe` repaints at once and stays open
LEADS = ('reviewer', 'sub-orchestrator')
DOWN = '%s did not come back from its restart; no other is started until it runs'
CHECKED = 'stopped after %s: %s; no other is started until somebody looked (session_rotate.py by-itself --on)'
PLACEHOLDER = re.compile(r'Try".+"')  # flat()ed: the one hint Claude Code draws in an empty box that is known to be none of his
# A session held back for one of these is reported at once, not after a day: only Simon or the session itself can clear it.
HELD = (UNSENT, 'a question or dialog is open', 'its prompt box cannot be read', 'its background shell', 'its helper')


def by_itself_file(name='restart-by-itself.json') -> Path:
    return quota_resume.state() / name


def notebook() -> dict:
    """{landing: {first, last}, tries: {session: [{at, want, ok}]}, waiting: {session: {...}}, unknown: [name]}."""
    try:
        held = json.loads(by_itself_file().read_text())
    except (OSError, ValueError):
        held = {}
    return {'landing': {}, 'tries': {}, 'waiting': {}, 'unknown': [], **held}


def keep_notebook(note: dict, landing=False) -> None:
    """A pass takes long, and a landing writes meanwhile: only a landing's own write (landing=True) changes those two."""
    now = time.time()
    if not landing:
        note.update({k: v for k, v in notebook().items() if k in ('landing', 'unknown')})
    # One that never came back keeps its try, however old: that is how a pass knows it has to finish it.
    note['tries'] = {k: v for k, v in note['tries'].items() if v and (now - v[-1]['at'] < 30 * 86400 or not v[-1]['ok'])}
    path = by_itself_file()
    path.with_suffix('.tmp').write_text(json.dumps(note))
    os.replace(path.with_suffix('.tmp'), path)


def waiting() -> dict:
    """{terminal address: why its restart waits}, for `machine_allocator.py status`."""
    return {row['address']: row['reason'] for row in notebook()['waiting'].values()}


def typed_text(address: str, agent='claude-code'):
    """What stands in the prompt box: '' provably nothing, 'text' anything else, None when no box can be read. The words are
    never returned. Only an empty box, or the known hint drawn dim from end to end and unchanged after the watch, is
    nothing: a pasted block, an image, a stashed draft, a queued message and a suggested prompt all hold."""
    def read():
        seen = hc('read', address, timeout=30)
        return seen.stdout if seen.returncode == 0 else ''
    try:
        screen = read()
        if agent == 'codex':
            from worker_liveness import prompt_is_empty
            tail = '\n'.join([line for line in screen.splitlines() if line.strip()][-6:])
            return '' if prompt_is_empty(tail) else 'text' if re.search(r'(?:^|\n)\s*[›❯]', tail) else None
        box, _, stashed = box_of(screen)
        if box is None:
            return None
        words = flat(''.join(box))[1:]
        if stashed or words and not (PLACEHOLDER.fullmatch(words) and hint_only(painted(address), words)):
            return 'text'
        if not words:
            return ''
        again, _, stashed = box_of(read())  # typed over the hint while the watch was open
        return '' if again == box and not stashed else 'text'
    except subprocess.SubprocessError:
        return None


def glance(address: str):
    """glance_of() of this terminal now; None when it cannot be read."""
    try:
        seen = hc('read', address, timeout=30)
    except subprocess.SubprocessError:
        return None
    info = detail(address)
    return glance_of(info, seen.stdout) if info and seen.returncode == 0 else None


def flat(text: str) -> str:
    return re.sub(r'[\s\u00a0█▯▮]', '', text)


def painted(address: str) -> str:
    """The terminal's screen with its styles. `--observe` never types or resizes; it stays open, so it is ended here."""
    try:
        seen = hc('attach', '--observe', address, timeout=OBSERVE_S, raw=True).stdout
    except subprocess.TimeoutExpired as exc:
        seen = exc.stdout or ''
    except subprocess.SubprocessError:
        return ''
    return seen.decode('utf-8', 'replace') if isinstance(seen, bytes) else seen


def hint_only(paint: str, words: str) -> bool:
    """These words stand after the prompt sign and every one of them is dim (the cursor's own character apart)."""
    paint = re.sub(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]', '', paint)  # titles, links and character sets
    for part in reversed(paint.split('❯')[1:]):
        part = re.split('[─━]{20}', part)[0]
        dim = inverse = False
        styles, text = set(), ''
        for code, char in re.findall(r'\x1b\[([0-9;:?]*[A-Za-z])|(.)', part, re.S):
            if code.endswith('m'):
                nums = [int(n or 0) for n in re.split('[;:]', code[:-1])] if code != 'm' else [0]
                while nums:
                    n = nums.pop(0)
                    if n in (38, 48, 58):  # a colour: its own numbers are no styles
                        del nums[:4 if nums[:1] == [2] else 2]
                    elif n == 0:
                        dim = inverse = False
                    elif n in (2, 22):
                        dim = n == 2
                    elif n in (7, 27):
                        inverse = n == 7
            elif flat(char):
                text += char
                styles.add('dim' if dim else 'cursor' if inverse else 'typed')
        if text == words:
            return 'dim' in styles and 'typed' not in styles
    return False


# ---- read on the session's own machine
def processes() -> dict:
    """{pid: (parent, name, seconds it has run)}: names only, never arguments."""
    out = subprocess.run(['ps', '-Ao', 'pid=,ppid=,etime=,comm='], capture_output=True, text=True, timeout=30).stdout
    rows = [line.split(None, 3) for line in out.splitlines()]
    return {int(r[0]): (int(r[1]), Path(r[3].strip()).name.lstrip('-'), etime_seconds(r[2])) for r in rows if len(r) == 4}


def below(table: dict, root: int) -> list:
    out = [root]
    for pid in out:
        out += [p for p, row in table.items() if row[0] == pid and p not in out]
    return out[1:]


def bash_tool_shells(pids: list) -> set:
    """Which of these shells are Claude Code's own (a Bash call or a Monitor): its command loads a shell snapshot. An MCP
    server or a hook does not. The command is read for that one word and never kept or shown."""
    if not pids:
        return set()
    out = subprocess.run(['ps', '-o', 'pid=,command=', '-p', ','.join(map(str, pids))], capture_output=True, text=True,
                         timeout=30).stdout
    return {int(line.split(None, 1)[0]) for line in out.splitlines() if 'shell-snapshots' in line}


def running_work(table: dict, pid: int) -> list:
    """Names of the programs this session's background shells and monitors run now."""
    shells = bash_tool_shells([p for p, row in table.items() if row[0] == pid and row[1] in SHELLS])
    return sorted({table[p][1] for shell in shells for p in below(table, shell) or [shell]})


def session_settings(path) -> dict:
    """{model, effort, mode, dirs} this conversation has now, from its own transcript; {error} when one of them cannot be
    read, also after a /model, /effort, /add-dir or /permissions that no reply has followed yet."""
    model = effort = mode = dirs = None
    long_window, changed = '', ''
    try:
        with open(path, 'rb') as fh:
            for line in fh:
                if not any(k in line for k in (b'"permission-mode"', b'"assistant"', b'"model"', b'"environment"', b'local_command')):
                    continue
                try:
                    row = json.loads(line)
                    kind, extra = row.get('type'), row.get('attachment') or {}
                    if row.get('isSidechain'):
                        continue
                    if kind == 'permission-mode':
                        mode = row['permissionMode']
                    elif kind == 'assistant' and row['message']['model'] != '<synthetic>':
                        model, effort, changed = row['message']['model'], row.get('effort'), ''
                    elif extra.get('type') == 'model':
                        model = extra['identity']['modelId']
                        long_window = model.replace('[1m]', '') if model.endswith('[1m]') else ''
                    elif extra.get('type') == 'environment' and 'snapshot' in extra:
                        dirs = extra['snapshot'].get('additionalWorkingDirectories') or []
                    elif row.get('subtype') == 'local_command':
                        found = re.search(r'<command-name>/(model|effort|add-dir|permissions)<', str(row.get('content')))
                        changed = found.group(1) if found else changed
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    except (OSError, TypeError):
        return {'error': 'no transcript'}
    missing = [name for name, value in (('model', model), ('effort', effort), ('permission mode', mode), ('added folders', dirs))
               if value is None]
    if missing:
        return {'error': 'no %s on record' % ', '.join(missing)}
    if changed:
        return {'error': '/%s was used and no reply has followed' % changed}
    gone = [d for d in dirs if not os.path.isdir(d)]
    if gone:
        return {'error': 'an added folder is gone'}
    return dict(model=model + '[1m]' if model == long_window else model, effort=effort, mode=mode, dirs=dirs)


def script(name: str):
    """A bin/ script whose file name is no module name, loaded as one."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(name[:-3].replace('-', '_'), Path(__file__).resolve().parent / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def capacity_of(session: str, tree: set) -> tuple:
    """(what this session holds that a restart would break, its dev stacks, which outlive it) from local-capacity."""
    gate = script('local-capacity.py')
    root = gate.root_path(os.environ.get('LOCAL_CAPACITY_ROOT'))
    if not root.exists():
        return [], []

    def own(owner):
        return bool(session) and gate.session_prefix(str(owner)) == session[:8]
    leases = [lease for lease in (gate.read_state(root, slot=s) for s in gate.slots(root)) if lease]
    held = ['a heavy lease (build, walk or test run)'] * any(own(x['owner']) or x['pid'] in tree for x in leases)
    held += ['a simulator'] * any(own(owner) for owner in gate.read_claims(root).values())
    return held, ['a dev stack'] * any(own(x['owner']) for x in gate.read_stack_leases(root).values())


def git_out(folder: str, *args) -> str:
    done = subprocess.run(['git', '-C', folder, *args], capture_output=True, text=True, timeout=30)
    return done.stdout.strip() if done.returncode == 0 else '?'


def open_helpers(path, began: float, cwd: str) -> list:
    """[{id, task, folder, state}] of the subagents this process started that have not finished. state: 'uncommitted'
    (its own folder holds changes) or 'running'."""
    out = []
    for meta in sorted(path.with_suffix('').glob('subagents/agent-*.meta.json')) if path else []:
        try:
            log = meta.with_name(meta.name.replace('.meta.json', '.jsonl'))
            facts, wrote = json.loads(meta.read_text()), log.stat().st_mtime
        except (OSError, ValueError):
            continue
        if facts.get('finished') or wrote < began:
            continue
        own = facts.get('worktreePath') or ''
        state = 'uncommitted' if own and git_out(own, 'status', '--porcelain') not in ('', '?') else 'running'
        out.append(dict(id=meta.name[len('agent-'):-len('.meta.json')], folder=own or cwd, state=state,
                        task=' '.join(re.sub(r'[^\w .,:/#-]', ' ', str(facts.get('description') or 'no title')).split())[:60]))
    return out + workflow_agents(path, began, cwd)


def workflow_agents(path, began: float, cwd: str) -> list:
    """The agents of a Workflow this process runs: started under subagents/workflows/wf_*/, no result in its journal yet,
    and the workflow not recorded as ended. A restart would lose the run."""
    out, base = [], path.with_suffix('') if path else None
    for flow in sorted(base.glob('subagents/workflows/wf_*')) if base else []:
        try:
            ended = json.loads((base / 'workflows' / (flow.name + '.json')).read_text()).get('status')
        except (OSError, ValueError, AttributeError):
            ended = ''
        if ended in ('completed', 'failed', 'killed', 'stopped', 'cancelled'):
            continue
        done = set()
        try:
            with open(flow / 'journal.jsonl', errors='replace') as journal:
                for line in journal:
                    try:
                        row = json.loads(line)
                        done.update([row['agentId']] if row.get('type') == 'result' else [])
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
        except OSError:
            pass
        for meta in sorted(flow.glob('agent-*.meta.json')):
            key = meta.name[len('agent-'):-len('.meta.json')]
            log = meta.with_name('agent-%s.jsonl' % key)
            if key not in done and log.exists() and log.stat().st_mtime >= began:
                out.append(dict(id=key, folder=cwd, state='workflow', task=flow.name))
    return out


def carried(path, since: float) -> list:
    """The timers Claude Code brought over, from the entry it writes when it resumes, in session_park's own wording."""
    from datetime import datetime
    out = None
    with open(path, 'rb') as fh:
        fh.seek(max(0, path.stat().st_size - 32 * 1024 * 1024))
        for line in fh:
            if b'session_cron_carry' not in line:
                continue
            try:
                row = json.loads(line)
                at = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00')).timestamp()
                if at > since and row['attachment']['type'] == 'session_cron_carry':
                    out = ['%s "%s": %s' % ('once' if t.get('recurring') is False else 'repeats', t.get('cron'),
                                            ' '.join(str(t.get('prompt')).split())[:120]) for t in row['attachment']['tasks']]
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    return out


def here(q: dict) -> dict:
    """What only a session's own machine can read. needs: for each session its open parts (rules_reread.needs) and the
    config it holds. moment: whether one session can be stopped now, and what a stop would end."""
    if q['mode'] == 'needs':
        found, memo = rules_reread.behind(), {}
        if found is None:
            return {'error': 'its session records cannot be read'}
        out = dict(commit=git_out(str(HERE.parent), 'rev-parse', 'HEAD'), version=found['version'], sessions={})
        for one in q['sessions']:
            row = next((a for a in found['agents'] if one.get('session') and a['session'] == one['session']
                        or one['agent'] == a.get('host') == 'codex' and a['terminal'] == one['terminal']), None)
            if row is None and one.get('pid'):  # it ran before it had a record: its start time and git history say
                record = dict(host='codex' if one['agent'] == 'codex' else 'claude', pid=one['pid'], home=one.get('home') or '',
                              cwd=one.get('cwd') or '', worker=one.get('worker'))
                record['start'] = rules_reread.started_with(record)
                row = dict(zip(('needs', 'unknown', 'want'), rules_reread.needs(record, memo)), behind=None, holds='', session=one.get('session'))
            out['sessions'][one['address']] = row or dict(needs=[], unknown=['its process was not found'], want='', behind=None, holds='')
        return out
    session, pid, path = q.get('session') or '', q.get('pid') or 0, transcript(q.get('session') or '-')
    table = processes()
    held, stacks = capacity_of(session, set(below(table, pid)))
    began = time.time() - table[pid][2] if pid in table else 0
    status = {}
    for base in [Path.home() / '.claude', *map(Path, login_homes())]:
        try:
            status = json.loads((base.expanduser() / 'sessions' / ('%d.json' % pid)).read_text())
        except (OSError, ValueError):
            continue
    typed = last_typed(session)
    import session_park
    return dict(status=status.get('status') or '', typed_s=None if typed is None else time.time() - typed, held=held, stacks=stacks,
                session=status.get('sessionId') or '', settings=session_settings(path),
                work=running_work(table, pid), helpers=open_helpers(path, began, status.get('cwd') or ''),
                timers=session_park.pending_timers([path]) if path else [],
                carried=carried(path, q['since']) if path and q.get('since') else None)


def one_line(text: str) -> str:
    return (text.strip().splitlines() or ['no answer'])[-1].replace('|', '/')[:120]


def here_on(machine, **query) -> dict:
    """here() on that machine, from its own config checkout; {'error': why} when it does not answer or is left alone."""
    away = left_alone(machine)
    if away:
        return {'error': 'skipped: ' + away}
    if os.environ.get('SESSION_ROTATE_PROBE'):
        return probe(machine, **query)
    try:
        if not machine:
            return here(query)
        out = hc('exec', '--timeout', '120', '--on', machine, '--', 'python3', '.agents/bin/session_rotate.py', 'here',
                 json.dumps(query), timeout=150)
        return json.loads(out.stdout) if out.returncode == 0 else {'error': one_line(out.stderr)}
    except Exception as exc:  # noqa: BLE001 - an unreadable session waits, it is never guessed at
        return {'error': one_line('%s: %s' % (type(exc).__name__, exc))}


def known(target: dict) -> dict:
    info = target.get('info') or {}
    return dict(address=target['address'], terminal=target['address'].split('/')[-1], agent=target.get('agent', 'claude-code'),
                session=target.get('session'), pid=target.get('pid'), home=target.get('home') or '',
                cwd=(info.get('foreground') or {}).get('cwd') or info.get('cwd') or '',
                worker=bool(target.get('worker')))


def unsafe(target: dict, info: dict, now: dict, ready=False) -> tuple:
    """(why this session cannot be stopped now, True when asking it to save may clear that) or ('', False). ready: it said
    so. Anything unread is a reason: a wait costs minutes, a wrong stop costs work."""
    if now.get('error'):
        return 'its machine could not say what it is doing (%s)' % now['error'], False
    state = state_of(info) or {'idle': 'idle', 'shell': 'idle', 'busy': 'working'}.get(now.get('status'), '')
    if state == 'blocked':
        return 'a question or dialog is open', False
    typed = typed_text(target['address'])
    if typed is None:
        return 'its prompt box cannot be read (a dialog may be open)', False
    if typed:
        return UNSENT, False
    if now.get('session') and now['session'] != target.get('session'):
        return 'its conversation changed since the look (a /clear or a new one)', False
    if now.get('typed_s') is None or now['typed_s'] < QUIET_S:
        return ('it cannot be told when he last typed in it' if now.get('typed_s') is None else
                'typed in it in the last %d minutes' % (QUIET_S // 60)), False
    if now['held']:
        return 'it holds ' + ' and '.join(now['held']), False
    if state not in ('idle', 'done'):
        return 'it is working' if state == 'working' else 'Herdr shows no state for it', True
    # What still runs under it: its own word never clears these, only their end does.
    listed = working_records(info)
    if listed:
        return 'its background shell or helper is still at work (Herdr lists %d)' % len(listed), False
    if now['work']:
        return 'its background shell or monitor still runs %s' % ', '.join(now['work'][:4]), False
    flow = [h for h in now['helpers'] if h['state'] == 'workflow']
    if flow:
        return 'its helper %s is still at work in a workflow' % flow[0]['id'], False
    dirty = [h for h in now['helpers'] if h['state'] == 'uncommitted']
    if dirty:
        return 'its helper %s has uncommitted work' % dirty[0]['id'], not ready
    if now['helpers'] and not ready:
        return 'its helper %s is still at work' % now['helpers'][0]['id'], True
    if now['stacks'] and not ready:
        return 'it holds a dev stack', True
    settings = now.get('settings') or {'error': 'nothing read'}
    if settings.get('error'):
        return 'its model, effort, permission mode or added folders cannot be read (%s)' % settings['error'], False
    shown = glance(target['address'])
    if not shown or shown[5] != settings['mode']:
        return 'its permission mode on screen is not the one on record (%s)' % settings['mode'], False
    return '', False


def ask_to_save(address: str, parts: list) -> tuple:
    """(note path, '') once the session wrote its checkpoint and rests, else ('', why). It may decline: this restart is
    the config's, not an order."""
    nonce, ack, got = secrets.token_hex(4), ack_path(address), []
    clear_ack(address)
    hc('send', address, ('[from session-rotate] SESSION RESTART (bin/session_rotate.py by-itself): %s changed in the config and only a '
       'new process gets it. This terminal restarts in place and resumes this same conversation; files are untouched. It has waited '
       'an hour for a quiet moment. In a live walk, a payment test, a build or a talk with Simon: run `mkdir -p ~/.agents/state/quota/acks && '
       'echo "ROTATION DEFERRED ATTEMPT %s" "<why>" > %s` and carry on. Otherwise finish only your current atomic step, have each '
       'running subagent commit its work, write <your cwd>/.context/resume-rotate-%s.md (live workers, PRs, subagents with id, task and '
       'folder, background jobs and timers, uncommitted paths, exact next action), then run `mkdir -p ~/.agents/state/quota/acks && '
       'echo "ROTATE-READY <absolute note path> SESSION $CLAUDE_CODE_SESSION_ID ATTEMPT %s" > %s` and end your turn.'
       % (', '.join(parts), nonce, ack, address.replace('/', '-'), nonce, ack)), timeout=90)

    def answered():
        got[:] = [parse_ack(ack_text(address), nonce)]
        return bool(got[0])
    if not wait_until(answered, GRACE_S, address):
        return '', 'asked to save its work, no answer in %d s' % GRACE_S
    if got[0][0] == 'deferred':
        return '', 'it asked to wait: ' + got[0][1]
    wait_until(lambda: state_of(detail(address)) != 'working', 60, address)
    return got[0][1], ''


def prove(target: dict, info: dict, before: dict, since: float) -> str:
    """'' when the new process holds the current config, its timers and its parent, else what is missing and the repair."""
    machine, wrong = target['machine'], []
    query = known(target)
    query.pop('pid')  # the new process has its own
    got = here_on(machine, mode='needs', sessions=[query])
    row = (got.get('sessions') or {}).get(target['address']) or {}
    again = 'repair: restart-all --only %s' % target['address']
    if not row or 'its process was not found' in row['unknown'] or not row['holds'] and target['agent'] != 'codex':
        wrong.append('its config version was not read (%s)' % (got.get('error') or 'no record since its start'))
    elif row['needs'] or row.get('behind') or target['agent'] != 'codex' and row['holds'] != got['version']:
        wrong.append('it still holds an older config (%s); %s' % (', '.join(row['needs']) or 'rules', again))
    timers = [t for t in before.get('timers', []) if not t.startswith('wakes ')]
    if timers:
        after = here_on(machine, mode='moment', since=since, **known(target))
        due = [t for t in timers if t in after.get('timers', timers)]  # one that ran or ended meanwhile is not missing
        missing = [t for t in due if t not in (after.get('carried') or [])]
        if missing:
            wrong.append('%d of %d timers not seen after the restart (%s); repair: in it, CronList, then CronCreate what is missing from '
                         '`python3 ~/.agents/bin/scheduled_tasks.py list`' % (len(missing), len(timers), ', '.join(t.split(':')[0] for t in missing[:3])))
    now = detail(target['address'])
    if now and now.get('parent') != info.get('parent'):
        wrong.append('its parent was %s and is %s' % (info.get('parent'), now.get('parent')))
    return '; '.join(wrong)


# ---- the pass
def switch_file() -> Path:
    return by_itself_file('restart-by-itself.switch')


def stopped_file() -> Path:
    return by_itself_file('restart-by-itself.stopped')


def switched_off() -> str:
    """'' once switched on (`by-itself --on`), else why nothing is restarted by itself. It is off until somebody says on."""
    try:
        text = switch_file().read_text().strip()
    except OSError:
        text = 'never switched on'
    return '' if text == 'on' else text or 'switched off'


def landings_unchecked() -> bool:
    """A landing whose full check has not ended: its own green step starts the pass, a red one is taken back first."""
    try:
        # A test names another folder: the suite a landing runs afterwards reads while that landing's record stands.
        return bool(script('config-land-check.py').read_pending(os.environ.get('SESSION_ROTATE_CHECKOUT') or str(HERE.parent)))
    except (Exception, SystemExit):  # noqa: BLE001 - no record to read pauses nothing
        return False


def bundle_left(note: dict, now=None) -> float:
    """Seconds until the last landing is old enough, at most BUNDLE_MAX_S after the first."""
    landing, now = note['landing'], now or time.time()
    return max(0, min(landing['last'] + LANDING_QUIET_S, landing['first'] + BUNDLE_MAX_S) - now) if landing else 0


def paused(note: dict) -> str:
    if switched_off():
        return 'the automatic start is off (%s); on: session_rotate.py by-itself --on' % switched_off()
    if restart_running():
        return 'a restart of every session is running'
    if bundle_left(note):
        return 'the last landing is under %d minutes old' % (LANDING_QUIET_S // 60)
    if landings_unchecked():
        return 'a landing is still being checked'
    if migration_running():
        return 'a subscription migration is running'
    return 'the subscription is at its soft stop' if quota_resume.soft_stop('claude') else ''


def survey(caller: str, note: dict, dry=False) -> tuple:
    """(rows, notes): every live Claude and Codex process on every machine, each with needs, a verdict and a reason."""
    facts, rows = {}, []
    targets, notes = fleet(everyone=facts)
    notes = [n.replace('its terminals were NOT restarted', 'its sessions wait: tried again when it answers') for n in notes]
    outside = [dict(address='%spid %s' % (m + '/' if m else '', o['pid']), name=Path(o.get('cwd') or '-').name, machine=m, agent='claude-code',
                    method='headless' if o.get('headless') else 'outside', info={'cwd': o.get('cwd')}, last={}, role='', keep=False,
                    session=o.get('session'), pid=o['pid'], home=o.get('home')) for m, got in facts.items() for o in got.get('outside', [])]
    outside += [dict(address='%spid %s' % (m + '/' if m else '', o['pid']), name=o['host'], machine=m, agent='codex' if o['host'] == 'codex' else
                     'claude-code', method='outside', info={}, last={}, role='', keep=False, session=None, pid=o['pid'], home='')
                for m, got in facts.items() for o in got.get('unlisted', [])]
    everyone = targets + outside
    machines = {t['machine'] for t in everyone}
    with ThreadPoolExecutor(8) as pool:
        asks = {m: pool.submit(here_on, m, mode='needs', sessions=[known(t) for t in everyone if t['machine'] == m]) for m in machines}
        read = {m: f.result() for m, f in asks.items()}
    head = (read.get(None) or {}).get('commit') or git_out(str(HERE.parent), 'rev-parse', 'HEAD')
    lagging = {m for m, got in read.items() if m and (got.get('error') or got.get('commit') != head)}
    unsent = {m for m in lagging if (note.get('sent') or {}).get(m) != head}
    if unsent and not dry and not os.environ.get('SESSION_ROTATE_HC'):
        note['sent'] = {**(note.get('sent') or {}), **dict.fromkeys(unsent, head)}  # once: one that stays behind is a repair
        import settings_split
        settings_split.remotes()
        for m in lagging:
            read[m] = here_on(m, mode='needs', sessions=[known(t) for t in everyone if t['machine'] == m])
    for target in everyone:
        got = read[target['machine']]
        found = (got.get('sessions') or {}).get(target['address']) or {}
        target['session'] = target['session'] or found.get('session') or target['address']
        verdict_, why = 'due', ''
        if target['method'] == 'finish':
            mine = [t for t in note['tries'].get(target['last'].get('session'), []) if not t['ok']]
            target['session'] = target['last'].get('session')
            verdict_, why = ('due', '') if mine else ('waiting', 'left at its shell by another restart: restart-all --only ' + target['address'])
            found = {'needs': ['its restart did not finish'], 'want': mine[-1]['want'] if mine else ''}
        elif got.get('error'):
            verdict_, why = 'waiting', 'its machine did not answer: %s' % got['error']
        elif target['machine'] in lagging and got.get('commit') != head:
            verdict_, why = 'waiting', 'its machine does not have this config yet'
        elif target['method'] == 'headless':
            verdict_, why = 'not needed', 'a headless run: it ends by itself and the next one starts on the new config'
        elif not found.get('needs'):
            verdict_ = 'not needed'
            why = 'cannot tell: ' + ', '.join(found['unknown']) if found.get('unknown') else ''
        elif not set(found['needs']) - {'Claude Code version', 'Codex version'}:
            verdict_, why = 'not needed', 'an update alone restarts nothing: it is taken along with the next config change'
        elif target['method'] == 'outside':
            verdict_, why = 'waiting', 'it runs outside Herdr, where nothing can start it again: type /restart in it'
        elif target['method'] == 'codex-run':
            verdict_, why = 'not possible', 'its terminal ends with Codex: the next worker starts on the new config'
        elif target['method'] == 'codex':
            verdict_, why = 'not possible', ('its current model and approval mode cannot be read here, so nothing restarts it by itself: '
                                             'session_rotate.py rotate ' + target['address'])
        rows.append(dict(target, needs=found.get('needs') or [], want=found.get('want') or '', verdict=verdict_, why=why,
                         order=3 if target['address'] == caller else 2 if target['role'] == 'orchestrator' else 1 if target['role'] in LEADS else 0))
    return sorted(rows, key=lambda r: (r['method'] != 'finish', r['order'])), notes  # one that is down comes first


def spent(note: dict, row: dict) -> str:
    """Why this session is not restarted by itself again, '' when it may be. Not asked for one at its shell."""
    tries, now = note['tries'].get(row['session'], []), time.time()
    same = [t for t in tries if t['want'] == row['want']]
    if any(t['ok'] for t in same):
        return 'restarted for this config already and still differs: %s' % ', '.join(row['needs'])
    if len(same) >= 2:
        return 'its restart failed twice: restart-all --only %s' % row['address']
    if any(now - t['at'] < COOLDOWN_H * 3600 for t in tries):
        return 'restarted by itself in the last %d hours' % COOLDOWN_H
    return ''


def tell_about(row: dict, rows: list, text: str, itself=False) -> bool:
    """Say this about a session to its parent, else this machine's Orchestrator, else another lead: tell() types into none
    that stands at its shell. With itself, a session with nobody else hears it in its own terminal."""
    boss = [r['address'] for r in rows if r['role'] == 'orchestrator' and not r['machine']]
    others = [r['address'] for r in rows if r['role'] in ('orchestrator', *LEADS)]
    said = [a for a in dict.fromkeys([(row.get('info') or {}).get('parent'), *boss, *others])
            if a and a != row['address']]
    if itself and not said:
        said = [row['address']]
    return any(tell(a, text, agent_of(a, rows)) for a in said)


def agent_of(address: str, rows: list) -> str:
    return next((r['agent'] for r in rows if r['address'] == address), 'claude-code')


def boss_of(rows: list) -> dict:
    """This machine's Orchestrator, whose five-minute observer reads the fleet; {} with none."""
    return next((r for r in rows if r['role'] == 'orchestrator' and not r['machine'] and r.get('session')), {})


def observed_again(address: str, boss: dict, root: str) -> str:
    """The second check after a restart, '' when it holds: the five-minute observer (scheduled_tasks.py fleet-watch) writes
    a new reading, and the listing it reads shows this terminal live."""
    missing = rearm_observer(boss['address'], boss['session'], root)
    if missing:
        return missing
    if not any(t.get('address') == address and t.get('state', 'live') == 'live' for t in terminals()):
        return 'the listing the five-minute observer reads does not show it'
    return ''


def attempt(row: dict, note: dict, rows: list, wait: float) -> None:
    """One session: ask what it is doing, restart it when that is safe, and write the outcome into its row."""
    held = note['waiting'].get(row['session']) or {}
    ready, saved = False, ''

    def guard(info, now=None):
        return unsafe(row, info, here_on(row['machine'], mode='moment', **known(row)) if now is None else now, ready)[0]
    if row['method'] != 'finish':
        row['info'] = detail(row['address']) or row['info']
        why, asks = unsafe(row, row['info'], here_on(row['machine'], mode='moment', **known(row)))
        if why and asks and time.time() - held.get('since', time.time()) >= ASK_AFTER_S and held.get('asked') != row['want']:
            note['waiting'][row['session']] = dict(held, asked=row['want'])
            saved, why = ask_to_save(row['address'], row['needs'])
            ready = bool(saved)
            if not ready:
                back_to_work(row['address'], why, False, not why.startswith('it asked'))
        if why:
            row.update(verdict='waiting', why=why)
            return
    lock = rotation_lock('switch.lock')
    if lock is None:
        row.update(verdict='waiting', why='a subscription migration is running')
        return
    tries = note['tries'].setdefault(row['session'], [])
    tries.append({'at': time.time(), 'want': row['want'], 'ok': False})
    keep_notebook(note)  # before the stop: a pass that dies still counts
    try:
        restart_hold().write_text(json.dumps({'until': time.time() + RESTART_HOLD_S, 'pid': os.getpid()}))
        boss = {} if isolated() else boss_of(rows)
        root = observer_root(boss['session'], boss['info'].get('cwd') or '') if boss else ''  # before the stop can end it
        done = restart_one(row, wait=wait, auto=dict(note=saved, parts=row['needs'], guard=guard))
        if boss and done['verdict'] in ('OK', 'CHECK'):
            missing = observed_again(row['address'], boss, root)
            done.update(verdict='CHECK' if missing else done['verdict'], why='; '.join(x for x in (done.get('why'), missing) if x))
    finally:
        restart_hold().unlink(missing_ok=True)
        lock.close()
    if done['verdict'] == 'WAITS':
        tries.pop()
        row.update(verdict='waiting', why=done['why'])
        return
    tries[-1]['ok'] = done['verdict'] != 'FAILED'
    row.update({k: done.get(k) for k in ('version', 'model', 'effort', 'command')}, verdict='restarted', why='')
    if done['verdict'] != 'OK':
        row.update(verdict='CHECK' if tries[-1]['ok'] else 'FAILED', why=done['why'])
        if any(t.get('told') for t in tries if not t['ok']):
            return  # still down: said once, and taken up again at every pass
        tries[-1]['told'] = True
        note.setdefault('owed', []).append([row['address'], '%s (%s) restarted by itself for %s: %s: %s. No other '
                                            'restart starts until somebody looked: session_rotate.py by-itself --on'
                                            % (row['name'], row['address'], ', '.join(row['needs']), row['verdict'], row['why'])])


def down_sessions() -> list:
    """Terminals where a restart pass stopped a session and never got it back."""
    tries = notebook()['tries']
    return [address for address, last in latest().items()
            if any(not t['ok'] for t in tries.get(last.get('session'), []))
            and last.get('step') in LEFT_AT_SHELL and stranded(last, detail(address))]


def start_finish():
    """The five-minute tick (scheduled_tasks.py fleet-watch): a session left at its shell is taken up again, whatever
    pauses the restarts. Starts a detached pass and returns its pid, None when nobody is down."""
    if isolated() or not down_sessions():
        return None
    with (quota_resume.state() / 'rotate.log').open('a') as log:
        return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'by-itself'], stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, start_new_session=True,
                                env={k: v for k, v in quota_resume.child_env().items() if k != 'HC_TERMINAL_ID'}).pid


def by_itself(caller='', dry=False, landing=False, wait=RELAUNCH_WAIT_S, reading=False) -> int:
    """One pass; the caller holds rotate.lock, except with reading, which restarts nothing. Never raises for one session:
    that one waits and the next one goes. While it is off, a landing's pass is a dry run: it writes what it would restart
    and why. A session an earlier pass left at its shell is brought back first, whatever else pauses the restarts."""
    if not dry and not at_home():
        print('by itself: only the home machine starts restarts')
        return 0
    note, off = notebook(), switched_off()
    why = paused(note)
    if why and not dry and not (off and landing) and not down_sessions():
        print('by itself: nothing started, %s' % why)
        return 0
    if not dry and (not why or off and landing):
        note['landing'] = {}
        keep_notebook(note, landing=True)
    asked, dry = dry, dry or bool(off)
    rows, notes = survey(caller, note, dry)
    stopped = stopped_file().read_text().strip() if stopped_file().exists() else ''
    held, finished = '', []
    for row in rows:
        if row['verdict'] != 'due':
            continue
        finishing = row['method'] == 'finish'
        # For one that is down only his sleep order counts. The others: an earlier failure, a landing or --off since.
        stop_now = left_alone(row['machine']) if finishing else (
            held or stopped or left_alone(row['machine']) or spent(note, row) or ('' if dry else paused(notebook())))
        if stop_now:
            row.update(verdict='waiting', why=stop_now)
        elif asked or reading or dry and not finishing:
            reason = '' if finishing else unsafe(row, row['info'], here_on(row['machine'], mode='moment', **known(row)))[0]
            row.update(verdict='waiting' if reason else 'would restart', why=reason)
        else:
            finished += [row] if finishing else []
            try:
                attempt(row, note, rows, wait)
            except Exception as exc:  # noqa: BLE001 - one unreadable session never stops the others
                row.update(verdict='waiting', why='an error in the pass: %r' % exc)
                if foreground_is_shell(detail(row['address'])):
                    row['verdict'] = 'FAILED'
            if row['verdict'] in ('CHECK', 'FAILED'):
                now = detail(row['address'])
                down = row['verdict'] == 'FAILED' and (not now or foreground_is_shell(now))
                held = DOWN % row['name'] if down else CHECKED % (row['name'], row['why'])
                stopped_file().write_text(held + '\n')
    if not dry:
        remember(note, rows)
    elif finished:
        remember(note, finished)
    if any(r['verdict'] == 'restarted' for r in rows) and not boss_of(rows):
        notes.append('no Orchestrator is live here: the five-minute observer was not asked to read what restarted')
    text = by_itself_report(rows, notes)
    if off:
        text = 'The automatic start is off (%s): %s. On: session_rotate.py by-itself --on\n\n%s' % (
            off, 'only what a pass left at its shell was brought back' if finished else 'a dry run, nothing was restarted', text)
    if not asked or off:
        (report_path().parent / 'by-itself.md').write_text(text)
    if any(r['verdict'] in ('restarted', 'CHECK', 'FAILED') for r in rows):
        report_path().write_text(text)
    print(text)
    return 1 if any(r['verdict'] in ('CHECK', 'FAILED') for r in rows) else 0


def locked_pass(caller: str, landing=False, wait=RELAUNCH_WAIT_S, patience=0) -> int:
    """A pass under the rotation's lock. Off with nobody down it only reads, so it takes no lock and restart-all by hand
    never waits for it."""
    if switched_off() and not down_sessions():
        return by_itself(caller, landing=landing, wait=wait, reading=True)
    deadline = time.time() + patience
    lock = rotation_lock()
    while lock is None and time.time() < deadline:
        time.sleep(min(5, patience))
        lock = rotation_lock()
    if lock is None:
        print('by itself: another rotation is running; run-due starts the pass after it')
        return 0
    with lock:
        return by_itself(caller, landing=landing, wait=wait)


def remember(note: dict, rows: list) -> None:
    """Keep who waits, since when and why, and tell its lead once: at once for what only Simon or the session can clear
    (HELD), after a day for the rest."""
    now, waits = time.time(), {}
    for row in [r for r in rows if r['verdict'] in ('waiting', 'FAILED') and r['needs']]:
        key = row['session']
        held = note['waiting'].get(key) or {}
        waits[key] = dict(address=row['address'], reason=row['why'], since=held.get('since', now), asked=held.get('asked'),
                          asked_at=held.get('asked_at', 0), told=held.get('told'))
        day = now - waits[key]['since'] >= TELL_AFTER_S
        if (day or row['why'].startswith(HELD)) and not held.get('told'):
            waits[key]['told'] = tell_about(row, rows, '%s (%s) %s its restart onto the new config (%s): %s. It restarts by itself once '
                                            'that is gone.' % (row['name'], row['address'], 'has waited a day for' if day else 'is held back from',
                                                               ', '.join(row['needs']), row['why']), itself=True)
    note['waiting'] = waits
    # What a failed check has to say waits until its lead can take it.
    by = {r['address']: r for r in rows}
    note['owed'] = [[about, text] for about, text in note.get('owed', [])
                    if not tell_about(by.get(about) or {'address': about, 'info': {}}, rows, text)]
    keep_notebook(note)


def by_itself_report(rows: list, notes: list) -> str:
    count = {}
    for row in rows:
        count[row['verdict']] = count.get(row['verdict'], 0) + 1
    lines = ['%d sessions: %s' % (len(rows), ', '.join('%d %s' % (n, v) for v, n in sorted(count.items())) or 'none'), '',
             '| Terminal | Name | Needs | Verdict |', '|---|---|---|---|']
    lines += ['| %s | %s | %s | %s |' % (r['address'], r['name'], ', '.join(r['needs']) or '-', r['verdict'] + (': ' + r['why'] if r['why'] else ''))
              for r in rows]
    lines += ['', *('- ' + n for n in notes)] if notes else []
    lines += ['- %s: type in its shell: `%s`' % (r['address'], r['command']) for r in rows if r['verdict'] == 'FAILED' and r.get('command')]
    return '\n'.join(lines) + '\n'


def after_landing(before: str, head: str, caller: str) -> int:
    """Started detached once a landing's full check is green: say what the change needs, wait for a quiet spell, run a pass."""
    repo = str(HERE.parent)

    def settings(sha):
        try:
            return json.loads(git_out(repo, 'show', sha + ':settings.json'))
        except ValueError:
            return {}
    changed = [f for f in git_out(repo, 'diff', '--name-only', before, head).splitlines() if f != '?']
    means = rules_reread.effect(changed, settings(before), settings(head))
    print('landing %s: Claude %s, Codex %s%s' % (head[:12], means['claude'], means['codex'],
                                                ' (%s)' % json.dumps(means['restart']) if means['restart'] else ''))
    note, now = notebook(), time.time()
    new = [name for name in means['unknown'] if name not in note['unknown']]
    note['unknown'] += new
    note['landing'] = {'first': note['landing'].get('first', now), 'last': now}
    keep_notebook(note, landing=True)
    if new:
        print('unknown to the restart table: ' + ', '.join(new))
        if caller:
            tell(caller, 'the landing changed files the restart table does not know, so nothing restarts for them: %s. Add each to PARTS or '
                         'SETTINGS in bin/rules_reread.py.' % ', '.join(new[:8]))
    waiter = rotation_lock('restart-wait.lock')
    if waiter is None:
        print('an earlier landing already waits; it goes once, for both')
        return 0
    with waiter:
        while bundle_left(notebook()):
            time.sleep(min(60, bundle_left(notebook()) + 0.1))
    return locked_pass(caller, landing=True, patience=LOCK_WAIT_S)


def cmd_by_itself(args) -> int:
    if args.on or args.off is not None:
        switch_file().write_text(('on' if args.on else args.off or 'switched off') + '\n')
        if args.on:
            stopped_file().unlink(missing_ok=True)
        print('by itself: %s' % ('on' if args.on else 'off; restart-all by hand keeps working. Back on: session_rotate.py by-itself --on'))
        return 0
    if isolated():
        print('by itself: not started from a test or fixture environment')
        return 1
    if args.dry_run:
        return by_itself(os.environ.get('HC_TERMINAL_ID', ''), dry=True)
    if args.cmd == 'after-landing':
        return after_landing(args.before, args.head, os.environ.get('HC_TERMINAL_ID', ''))
    return locked_pass(os.environ.get('HC_TERMINAL_ID', ''), wait=args.relaunch_wait)


def at_home() -> bool:
    if os.environ.get('SESSION_ROTATE_HC'):  # a test's fake hc
        return True
    import config_home
    return config_home.is_home()[0]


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
    a = sub.add_parser('restart-all')
    a.add_argument('--dry-run', action='store_true')
    a.add_argument('--foreground', action='store_true', help='run the driver here; never from a listed terminal')
    a.add_argument('--only', default='', help='comma-separated addresses or names')
    a.add_argument('--relaunch-wait', type=float, default=RELAUNCH_WAIT_S)
    b = sub.add_parser('by-itself')
    b.add_argument('--dry-run', action='store_true')
    b.add_argument('--off', nargs='?', const='', default=None, metavar='WHY')
    b.add_argument('--on', action='store_true')
    b.add_argument('--relaunch-wait', type=float, default=RELAUNCH_WAIT_S)
    n = sub.add_parser('after-landing')
    n.add_argument('--before', required=True)
    n.add_argument('--head', required=True)
    n.set_defaults(on=False, off=None, dry_run=False)
    sub.add_parser('here').add_argument('query')
    w = sub.add_parser('restart-driver')
    w.add_argument('--report', type=Path, required=True)
    w.add_argument('--caller', default='')
    w.add_argument('--only', default='')
    for p in (a, w):
        p.add_argument('--model', default='', help='alias for every agent that is not a tiered worker')
        p.add_argument('--grace', type=int, default=GRACE_S)
    args = parser.parse_args(argv)
    if args.cmd == 'restart-all':
        return cmd_restart_all(args)
    if args.cmd in ('by-itself', 'after-landing'):
        return cmd_by_itself(args)
    if args.cmd == 'here':
        print(json.dumps(here(json.loads(args.query))))
        return 0
    if args.cmd == 'restart-driver':
        return restart_all([n for n in args.only.split(',') if n], args.model, args.grace, args.caller, args.report)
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
