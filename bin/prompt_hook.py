#!/usr/bin/env python3
"""Bound advisory intake work; deliver completed maintenance context on a later input.

Only UserPromptSubmit commands use this runner. Enforcement stays in PreToolUse.
Workers are bounded one-shot children, not a service, and payloads stay in memory.
"""
from __future__ import annotations

import datetime
import fcntl
import hashlib
import contextlib
import json
import os
import re
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

PROMPT_BUDGET = 1.5
# A refresh runs in the utility class (host_platform.apart), where a pass took up to 6 times as long under load: each limit is 4 times what it was.
SLOWED = 4
MAX_OUTPUT = 256 * 1024
SAVE_PATIENCE = 2
# Claude Code shows a hook's context whole up to 10,000 characters and a 2,000 character preview past it
# (code.claude.com/docs/en/hooks); the config change notice takes only what the other contexts leave.
CONTEXT_ROOM = 9500
AFTER_READY = 1500  # of it, for what dispatch adds behind the saved bundle: a quota notice, the day's line, the reply shape
AGENT_PASS_S = 300  # agents' and jobs' messages: one pass in this time for each login


def _base():
    return Path(os.environ.get("AGENT_PROMPT_STATE", str(Path.home() / ".agents/state/prompt-hooks")))


def _directory(producer, payload, create=True):
    identity = json.dumps([str(Path(payload.get("cwd") or os.getcwd()).resolve()),
                           str(payload.get("session_id") or ""), producer])
    directory = _base() / hashlib.sha256(identity.encode()).hexdigest()
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def _locked(path, patience=0):
    fd, end = os.open(path, os.O_CREAT | os.O_RDWR, 0o600), time.monotonic() + patience
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= end:
                os.close(fd)
                return None
        time.sleep(.02)


def _cut(text, room):
    """(what fits, the rest), cut between two lines; a line longer than a whole message is cut inside it."""
    if len(text) <= room:
        return text, ''
    if room <= 0:
        return '', text
    at = text.rfind('\n', 0, room + 1)
    if at <= 0:
        at = room if room >= CONTEXT_ROOM - AFTER_READY else 0
    return text[:at].rstrip('\n'), text[at:].lstrip('\n')


def _take(directory, room=MAX_OUTPUT):
    """What waits for this message, `room` characters of it at most; the rest stays for the next one."""
    fd = _locked(directory / "context.lock")
    if fd is None:
        return ""
    try:
        pending = directory / "context"
        try:
            value = json.loads(pending.read_text())
            texts = value if isinstance(value, list) else [value['hookSpecificOutput']['additionalContext']]
            chosen = []
            while texts and len(context_only('\n\n'.join(chosen + texts[:1])).encode()) <= MAX_OUTPUT:
                part, texts[0] = _cut(texts[0], room)
                chosen += [part] * bool(part)
                room -= len(part) + 2
                if texts[0]:
                    break
                texts.pop(0)
            if texts:
                _write_pending(directory, texts)
            else:
                pending.unlink()
            return context_only('\n\n'.join(chosen))
        except (OSError, UnicodeError, ValueError, KeyError, TypeError):
            return ""
    finally:
        os.close(fd)


def _write_pending(directory, texts):
    tmp = directory / ('context.' + str(os.getpid()))
    try:
        with open(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as stream:
            json.dump(texts, stream)
        os.replace(tmp, directory / 'context')
    finally:
        tmp.unlink(missing_ok=True)


def _save(directory, output, notes=()):
    """True once the text stands in the file the next message reads. A line the pass gave out before (`notes`) and that still waits there
    is left out, so no message shows it twice. Two messages' worth waits already: False, and the lines of `notes` stay untold and come later,
    as they read by then. The others are still saved, since nobody says them again."""
    output = context_only(output)
    if not output.strip() or len(output.encode()) > MAX_OUTPUT:
        return False
    fd = _locked(directory / "context.lock", patience=SAVE_PATIENCE)  # a reader holds it for a moment, and what isn't saved here is lost
    if fd is None:
        return False
    try:
        pending = directory / 'context'
        texts = []
        if pending.exists():
            value = json.loads(pending.read_text())
            texts = value if isinstance(value,list) else [value['hookSpecificOutput']['additionalContext']]
        given = {line for note in notes for text in note['lines'] for line in text.split('\n') if line.strip()}
        waiting, current = {line for text in texts for line in text.split('\n')}, []
        full = sum(map(len, texts)) >= 2 * CONTEXT_ROOM
        for line in json.loads(output)['hookSpecificOutput']['additionalContext'].split('\n'):
            if not (line in given and (full or line in waiting) or full and line in waiting):
                current.append(line)
                waiting.add(line)
        current = '\n'.join(current)
        if current.strip() and current not in texts:
            _write_pending(directory, texts + [current])
        return not (full and notes)
    finally:
        os.close(fd)


def _hand_on(directory, output, folder):
    """Save a pass's text for the next message, then mark its lines as told; in that order (bin/obligations.py mark_told says why)."""
    if not any(Path(folder).rglob('*.json')):
        _save(directory, output)
        return
    import obligations
    notes = obligations.offered(folder)
    if _save(directory, output, notes):
        obligations.mark_told(notes)


def _kill(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream:
            stream.close()


def stage_ready(producer, payload, text):
    """Publish local advice directly into the slot consumed by the next native prompt."""
    _save(_directory(producer, payload), text)


def take_ready(producer, payload, room=MAX_OUTPUT):
    """Consume a producer's completed context without starting work or creating empty state."""
    try:
        directory = _directory(producer, payload, create=False)
        return _take(directory, room) if (directory / "context").is_file() else ""
    except OSError:
        return ""


def _apart(argv):
    try:
        import host_platform
    except ImportError:  # a partial fixture install
        return list(argv)
    return host_platform.apart(argv)


def _slot(directory):
    """One of the machine's two refresh slots, held, or None."""
    return next((held for i in range(2) if (held := _locked(directory.parent / ('slot-' + str(i)))) is not None), None)


def _room(payload):
    """Whether a refresh of this chat could start now."""
    directory = _directory('advisory-bundle', payload)
    own = _locked(directory / 'worker.lock')
    slot = None if own is None else _slot(directory)
    for fd in (own, slot):
        if fd is not None:
            os.close(fd)
    return slot is not None


def deferred_context(producer, payload, worker_argv, budget=30, after_save_argv=None, *, coalesce=True):
    """Return ready context, start at most one refresh for this session/producer.

    Advisory maintenance may coalesce while a refresh runs. Durable human input must
    be recorded before calling here or recovered from native history by the worker.
    No full payload is persisted or added to process arguments.
    """
    try:
        directory = _directory(producer, payload)
        ready = _take(directory)
        fd = _locked(directory / "worker.lock")
        if fd is None:
            if coalesce:
                (directory / "dirty").touch(mode=0o600)
            return ready
        # Backpressure belongs to this one-shot dispatcher, not a new machine
        # capacity policy. At most two maintenance passes start across sessions.
        slot = _slot(directory)
        if slot is None:
            os.close(fd)
            return ready
        child = os.fork()
    except OSError:
        if "fd" in locals() and fd is not None:
            os.close(fd)
        if "slot" in locals() and slot is not None:
            os.close(slot)
        return locals().get("ready", "")
    if child:
        os.close(fd)
        os.close(slot)
        # The monitor immediately detaches; reap it without retaining the host pipe.
        try:
            os.waitpid(child, os.WNOHANG)
        except ChildProcessError:
            pass
        return ready
    try:
        os.setsid()
        # Grandchild is reparented when this short-lived child exits: no zombie in
        # a long-lived host importing the helper, and no pipe held open to Claude.
        if os.fork():
            os._exit(0)
        devnull = os.open(os.devnull, os.O_RDWR)
        for target in (0, 1, 2):
            os.dup2(devnull, target)
        if devnull > 2:
            os.close(devnull)
        env = dict(os.environ, AGENT_PROMPT_BACKGROUND="1", AGENT_PROMPT_CHAT=str(payload.get('session_id') or ''))
        deadline = time.monotonic() + SLOWED * min(60, max(.1, budget))
        for dead in directory.glob('offered-*'):  # worker.lock is ours, so its pass has ended
            shutil.rmtree(dead, ignore_errors=True)
        for attempt in range(2):
            (directory / "dirty").unlink(missing_ok=True)
            folder = tempfile.mkdtemp(prefix='offered-', dir=directory)  # its own: a child that outlived the last pass can't write here
            process = subprocess.Popen(_apart(worker_argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, text=True, env=dict(env, AGENT_PROMPT_OFFERED=folder),
                                       start_new_session=True, close_fds=True)
            try:
                output, _ = process.communicate(json.dumps(payload), timeout=max(.01, deadline-time.monotonic()))
            except subprocess.TimeoutExpired:
                _kill(process)
                break
            else:
                if process.returncode == 0:
                    _hand_on(directory, output, folder)
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            if not (directory / "dirty").exists() or time.monotonic() >= deadline:
                break
        if after_save_argv:
            # This monitor has finished its advisory job. A slow observation must
            # never hold an intake slot or prevent another refresh for the session.
            os.close(fd)
            os.close(slot)
            metadata = {key: payload.get(key) for key in ('session_id', 'hook_event_name', 'transcript_path')}
            run(after_save_argv, json.dumps(metadata).encode(), budget=2, background=True)
    except Exception:
        pass
    finally:
        os._exit(0)


def run(argv, data, budget=PROMPT_BUDGET, *, background=False, offered=None):
    """Silently abandon advisory work before the host's visible timeout."""
    started = time.monotonic()
    env = dict(os.environ)
    env["AGENT_PROMPT_BACKGROUND" if background else "AGENT_PROMPT_FOREGROUND"] = "1"
    if offered:
        env["AGENT_PROMPT_OFFERED"] = offered
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env, start_new_session=True)
        try:
            output, _ = process.communicate(data, timeout=max(.01, budget - (time.monotonic() - started)))
        except subprocess.TimeoutExpired:
            _kill(process)
            return b""
        if process.returncode == 0 and len(output) <= MAX_OUTPUT:
            return output
    except OSError:
        pass
    return b""


def context_only(output):
    """A delayed finding can supply context, never a stale blocking decision."""
    try:
        value = json.loads(output)
    except (ValueError, TypeError):
        text = output.strip()
    else:
        text = value.get('hookSpecificOutput', {}).get('additionalContext', '') if isinstance(value, dict) else ''
    if not isinstance(text, str) or not text.strip():
        return ''
    return json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': text}})


def catalog():
    return json.loads((Path(__file__).resolve().parent.parent / 'contracts/prompt_hooks.json').read_text())['handlers']


def _invoke(handler, payload, budget):
    folder = os.environ.get('AGENT_PROMPT_OFFERED')
    folder = folder and tempfile.mkdtemp(dir=folder)
    output = run(['/bin/bash', '-c', handler['command']], json.dumps(payload).encode(), budget, offered=folder)
    try:
        clean = json.loads(context_only(output.decode()))
        return clean['hookSpecificOutput']['additionalContext']
    except (ValueError, KeyError, UnicodeError):
        if folder:  # ended before it could speak: what it gave out reaches nobody
            shutil.rmtree(folder, ignore_errors=True)
        return ''


def first_transcript_prompt(payload):
    """Read the first top-level task in this native session, even on a later refresh."""
    session_id = payload.get('session_id')
    if not isinstance(session_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', session_id):
        return None
    path = Path(payload.get('transcript_path') or '')
    projects = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude') / 'projects'
    if path.name != session_id + '.jsonl' or projects.resolve() not in path.resolve().parents:
        return None
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        remaining = 2 * 1024 * 1024
        while remaining:
            line = stream.readline(remaining)
            if not line.endswith(b'\n'):
                return None
            remaining -= len(line)
            event = json.loads(line)
            if event.get('sessionId') != session_id or event.get('isSidechain') or event.get('isMeta'):
                continue
            # An enqueue and even a dequeue survive a rejected UserPromptSubmit.
            # Only an admitted, top-level user message proves the first task.
            if event.get('type') != 'user':
                continue
            from typed_messages import typed_origin
            message = event.get('message') or {}
            if event.get('isCompactSummary') or not typed_origin(event) or message.get('role', 'user') != 'user':
                return None
            content = message.get('content')
            if isinstance(content, list) and len(content) == 1 and content[0].get('type') == 'text':
                content = content[0].get('text')
            if not isinstance(content, str):
                return None
            stamp = datetime.datetime.fromisoformat(event['timestamp'].replace('Z', '+00:00'))
            return stamp.timestamp(), hashlib.sha256(content.encode()).hexdigest()
    return None


def publish_first_worker_prompt(payload):
    """Compare the first admitted task, inside the bounded observation process."""
    expected = os.environ.get('AGENT_CLAUDE_FIRST_TASK', '')
    if (os.environ.get('AGENT_DELEGATED_WORKER') != '1' or payload.get('hook_event_name') != 'UserPromptSubmit'
            or not re.fullmatch(r'[0-9a-f]{32}:[0-9a-f]{64}', expected)):
        return
    try:
        launch_id, digest = expected.split(':')
        base = _base()
        marker = base / ('first-task-' + launch_id)
        if marker.exists():
            return
        # Claude may flush its first native frame just after the first hook returns.
        for attempt in range(3):
            try:
                first = first_transcript_prompt(payload)
            except FileNotFoundError:
                first = None
            if first:
                break
            if attempt < 2:
                time.sleep(.2)
        if not first:
            return
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker.touch(mode=0o600, exist_ok=False)
        import orchestrator_log
        row = dict(t='claude_worker_first_task', epoch=first[0], launch_id=launch_id,
                   host_os=sys.platform, brief_matches=first[1] == digest,
                   start_text=os.environ.get('AGENT_WORKER_START_TEXT', 'full'))
        destination = Path(orchestrator_log.log_path())
        destination.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(destination, flags, 0o600), 'wb', buffering=0) as log:
            regular = stat.S_ISREG(os.fstat(log.fileno()).st_mode)
        if regular:
            orchestrator_log._append([row], str(destination))
    except Exception:
        pass  # An unavailable observation cannot affect the prompt or the other refresh handlers.


def _text(output):
    return json.loads(output)['hookSpecificOutput']['additionalContext'] if output else ''


def saved_file(kept):
    """The saved message (hooks/prompt-intake.sh) under its lasting name, which begins with the time it was typed; the hook starts no program
    to learn that. Two may ask at once, and a file that both readers have had is gone."""
    path = Path(kept)
    with contextlib.suppress(FileNotFoundError):
        path.chmod(0o600)
        path.rename(path.with_name(f'{int(path.stat().st_mtime)}-{path.name[4:]}'))
    return next(map(str, path.parent.glob('*-' + path.name[4:])), kept)


def _to_ledger(payload):
    import decision_ledger
    kept = os.environ.get('AGENT_PROMPT_FILE')
    if kept and not Path(kept).exists():
        return  # the program stood still for so long that another pass has given it to everybody
    decision_ledger.foreground_intake(dict(payload, kept=kept) if kept else payload)
    if kept:
        import obligations
        obligations.took(kept, 'ledger')


def read_orders(payload, patience=12):
    """What the refresh leaves of his orders is read here, under no timer. It has eight seconds for that, and shows a new order to the chat, so
    it comes first; on a busy machine it read none of ten before his next message (31 Dec 2026)."""
    import decision_ledger
    if not decision_ledger.typed_only(str(payload.get('prompt') or '')).strip():
        return  # another agent's words
    root = decision_ledger.intake_root(payload.get('cwd'))
    waits, end = lambda: any((root / '.context' / 'decision-intake').glob('*.json')), time.monotonic() + patience  # noqa: E731
    while waits() and time.monotonic() < end:
        time.sleep(.5)
    if waits():
        decision_ledger.drain_waiting(root, decision_ledger.open_prs(root))  # this root as it stands: main() asks git for one again
        decision_ledger.sync_in_background(root)


def hand_over(payload, output, late):
    """The answer's part, up to a NUL. hooks/prompt-intake.sh reads it for two seconds; once that is gone the next prompt gets it."""
    try:
        sys.stdout.write(output + '\0')
        sys.stdout.flush()
    except OSError:
        stage_ready('late', payload, late)


def answered(payload, output, late):
    """The answer goes out. Nobody waits for what follows, so it gives way to what he does."""
    hand_over(payload, output, late)
    try:
        import host_platform
        host_platform.lower()
    except (ImportError, OSError, AttributeError):  # the priority is side work
        pass


def his(payload):
    """Whether he typed this message, as bin/typed_messages.py tells it; a worker's brief, a report, a job's wake are not his."""
    try:
        import typed_messages
    except ImportError:  # a partial fixture install
        return True
    prompt = str(payload.get('prompt') or '')
    return (os.environ.get('AGENT_DELEGATED_WORKER') != '1' and not typed_messages.headless() and not prompt.startswith('SESSION WAKE [')
            and bool(typed_messages.own_text(prompt).strip()))


def full_pass(payload, receipt=None):
    stage_ready('advisory-bundle', payload, deferred_context(
        'advisory-bundle', payload, [sys.executable, __file__, 'refresh'], budget=30, after_save_argv=receipt))


def background_pass(payload, receipt=None):
    """His message starts its pass at once; agents' and jobs' share one."""
    if his(payload):
        return full_pass(payload, receipt)
    agents_pass(payload, receipt)


def agents_pass(payload, receipt=None):
    """One pass in AGENT_PASS_S for the agents' and jobs' messages of one login: a pass does nothing for another login's rows. A message
    that comes sooner, or finds no room, starts none, and only what acts on the message itself runs."""
    base = _base()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    login = os.environ.get('CLAUDE_CONFIG_DIR') or os.environ.get('CODEX_HOME') or ''
    started = base / ('agents-started-' + hashlib.sha256(login.encode()).hexdigest()[:12])
    fd, due = _locked(base / 'agents.lock', patience=SAVE_PATIENCE), False
    if fd is not None:
        try:
            due = (not started.exists() or time.time() - started.stat().st_mtime >= AGENT_PASS_S) and _room(payload)
            if due:
                started.touch()
        finally:
            os.close(fd)  # before the pass forks: it would hold the lock as long as it runs
    full_pass(payload, receipt) if due else on_the_message(payload, receipt)


def on_the_message(payload, receipt=None):
    """What acts on this very message can't wait for a pass."""
    import agent_roles
    import obligations
    agent_roles.role_hook(payload)  # a role's skill named in it
    obligations.left_prompts()  # his words whose hook or reader was ended are taken up at every message
    prompt, names = str(payload.get('prompt') or ''), []
    if prompt.startswith('SESSION WAKE [') or obligations.handoffs(prompt):  # a worker's report or a wake moves the queue
        names.append('work_queue.py hook')
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1':  # its brief is noted as a chat with nothing to learn from
        names.append('task-intake.sh')
    for handler in (h for h in catalog() if any(name in h['command'] for name in names)):
        stage_ready('advisory-bundle', payload, run(['/bin/bash', '-c', handler['command']], json.dumps(payload).encode(),
                                                    SLOWED * 8, background=True).decode())
    if receipt:  # in its own process with its own limit, as after a pass
        run(receipt, json.dumps({key: payload.get(key) for key in ('session_id', 'hook_event_name', 'transcript_path')}).encode(),
            budget=2, background=True)


def dispatch(payload, hand_over=lambda payload, output, late: None):
    """What the answer needs first; then, behind the turn, what only has to be written down. One interpreter replaces sixteen cold starts."""
    started = time.monotonic()
    try:
        import orchestrator_log
        orchestrator_log.LOCK_WAIT = 0.3  # shared by all producers, not reset at each signal
    except ImportError:
        pass  # a partial fixture install must still dispatch every other producer
    handlers = [h for h in catalog() if h.get('foreground')]
    contexts, behind = [], []
    try:
        import answer_verification
        note = answer_verification.take_notes(payload)
        if note:
            contexts.append(note)
    except Exception as error:
        try:
            import orchestrator_log
            orchestrator_log.signal('answer-note-error', phase='prompt', error=type(error).__name__)
        except Exception:
            pass
    os.environ['AGENT_PROMPT_DISPATCH'] = '1'
    for handler in handlers:
        command = handler['command']
        value = None
        # The canonical functions share this interpreter; fixture installations
        # and unknown producers retain the bounded command protocol.
        source = Path(__file__).resolve().parent
        if 'machine_allocator.py event' in command and (source / 'machine_allocator.py').exists():
            import machine_allocator
            value = machine_allocator.trigger_event(payload) or ''
        elif 'intent-ledger.sh' in command and (source / 'intent_intake.py').exists():
            from intent_intake import fast_submit, peer_transport_only
            value, words = fast_submit(payload), re.sub(r"<(task-notification|system-reminder)>.*?</\1>", "", str(payload.get('prompt') or ''), flags=re.S)
            if value is None and (not words.strip() or peer_transport_only(words)):  # no words of his: written down, and nothing for the answer
                behind.append(lambda command=handler: _invoke(command, payload, 25))
                value = ''
        elif 'decision_ledger.py' in command and (source / 'decision_ledger.py').exists():
            behind.append(lambda: _to_ledger(payload))
            value = ''
        elif 'obligations.py' in command and (source / 'obligations.py').exists():
            behind.append(lambda: __import__('obligations').capture_prompt(payload))
            value = ''
            try:
                import blocked_work
                value = blocked_work.prompt_note(payload)
            except Exception as error:
                try:
                    import orchestrator_log
                    orchestrator_log.signal('prompt-producer-error', producer='blocked-work', error=type(error).__name__)
                except Exception:
                    pass  # partial fixture installs may lack the logger too; never drop later producers
        elif 'scheduled_tasks.py' in command and (source / 'scheduled_tasks.py').exists():
            value = ''
            if os.environ.get('AGENT_DELEGATED_WORKER') != '1':
                import scheduled_tasks
                import decision_ledger
                value = scheduled_tasks.capture_prompt(decision_ledger.intake_root(payload.get('cwd')), payload)
        if value is None:
            value = _invoke(handler, payload, max(.01, 1.1-(time.monotonic()-started)))
        if value:
            contexts.append(value)
    receipt = None
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1' and os.environ.get('AGENT_CLAUDE_FIRST_TASK'):
        receipt = [sys.executable, __file__, 'first-task-receipt']
    ready = take_ready('advisory-bundle', payload, max(0, CONTEXT_ROOM - AFTER_READY - len('\n\n'.join(contexts))))
    behind.append(lambda: background_pass(payload, receipt))
    if os.environ.get('AGENT_DELEGATED_WORKER') != '1' and (Path(__file__).resolve().parent / 'decision_ledger.py').exists():
        behind.append(lambda: read_orders(payload))
    if ready:
        parts = _text(ready).split('\n\n')
        if any(p.startswith('QUOTA SOFT STOP') for p in parts):
            import quota_resume  # the bundle was made at the last prompt: its limit may have reset since
            if not quota_resume.soft_stop(quota_resume.runtime_of()):
                parts = [p for p in parts if not p.startswith('QUOTA SOFT STOP')]
        contexts.extend(filter(None, ['\n\n'.join(parts)]))
    try:
        if 'stop hook' in (payload.get('prompt') or '').lower():
            import stop_blocks  # a pasted Stop block is a report on its own; the background pass queues its repair
            contexts.extend(filter(None, [stop_blocks.report(payload)]))
    except Exception:  # an advisory line never costs the other contexts
        pass
    quota = take_ready('quota-post', payload)
    if quota:
        from quota_resume import current_notice
        notice = current_notice(quota)
        if notice and not any(notice in part.split('\n\n') for part in contexts):
            contexts.append(notice)
    try:
        import kpi  # KPIS.md 4 and 10: yesterday's ten numbers, once a day, in the Orchestrator's chat
        contexts.extend(filter(None, [kpi.first_prompt_line(payload)]))
    except Exception:  # an advisory line never costs the other contexts
        pass
    try:
        import finish_time  # a priority order he typed gets a time from measured steps, not a guess
        import typed_messages
        contexts.extend(filter(None, [not typed_messages.headless()
                                        and finish_time.priority_line(typed_messages.own_text(str(payload.get('prompt') or '')))]))
    except Exception:  # an advisory line never costs the other contexts
        pass
    try:
        import decision_owner  # an order that came past the owner of that decision says so before it is followed
        contexts.extend(filter(None, [decision_owner.arrival(payload.get('prompt') or '')]))
    except Exception:  # an advisory line never costs the other contexts
        pass
    shape = ''
    try:
        from reply_shape import context_for  # last, so it sits closest to the reply it shapes
        shape = context_for(payload.get('prompt'), payload=payload) or ''
    except Exception:  # an advisory line never costs the other contexts
        pass
    room = lambda: max(0, CONTEXT_ROOM - len('\n\n'.join([*contexts, shape])) - 2)  # noqa: E731
    last = '\n\n'.join(p for p in _text(take_ready('late', payload)).split('\n\n') if p not in '\n\n'.join(contexts))[:room()]
    contexts.extend(filter(None, [last]))
    try:
        import rules_reread  # first, inside what the host shows whole: a landed config change, once
        contexts[:0] = filter(None, [rules_reread.event(payload, room=room())])
    except Exception:  # an advisory line never costs the other contexts
        pass
    late = '\n\n'.join(contexts)
    output = context_only('\n\n'.join(filter(None, [late, shape])))
    hand_over(payload, output, late)
    for step in behind:
        try:
            step()
        except Exception as error:  # his words stay in their file, and the next pass gives them to whoever lacks them
            with contextlib.suppress(Exception):
                import orchestrator_log
                orchestrator_log.signal('prompt-producer-error', producer='behind', error=type(error).__name__)
    return output


def refresh(payload):
    import concurrent.futures
    handlers = [dict(h, command=h.get('refresh_command', h['command'])) for h in catalog()
                if not h.get('foreground') or h.get('refresh_command')]
    contexts = []
    try:
        import ask_audit
        ask_audit.watch()  # takes the left files first, then tells a message of his that is missing or late
    except Exception:  # the night's read is the net under this one
        pass
    # The background pass also avoids a sixteen-process startup stampede.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        contexts.extend(x for x in pool.map(lambda h: _invoke(h, payload, SLOWED * min(25, h.get('maintenance_timeout', 8))), handlers) if x)
    return json.dumps({'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit',
                       'additionalContext': '\n\n'.join(contexts)}}) if contexts else ''


def main(argv):
    if argv and argv[0] in ('dispatch', 'refresh', 'first-task-receipt'):
        try:
            if argv[0] == 'dispatch':  # apart from the hook, which ends before this does
                with contextlib.suppress(OSError):
                    os.setsid()
            payload = json.loads(sys.stdin.buffer.read())
            kept = os.environ.pop('AGENT_PROMPT_FILE', '')  # the refresh lists other messages too: none of them is this file's
            if kept and argv[0] == 'dispatch':
                os.environ['AGENT_PROMPT_FILE'] = saved_file(kept)
            if argv[0] == 'first-task-receipt':
                publish_first_worker_prompt(payload)
                return 0
            if argv[0] == 'dispatch':
                dispatch(payload, answered)
            else:
                print(refresh(payload))
        except Exception:
            pass
        return 0
    deferred = bool(argv and argv[0] == "--defer")
    if deferred:
        argv = argv[1:]
    if not argv or argv[0] != "--" or len(argv) < 2:
        return 0
    data = sys.stdin.buffer.read()
    if deferred:
        try:
            payload = json.loads(data)
            output = deferred_context("command:" + json.dumps(argv[1:]), payload, argv[1:]).encode()
        except (ValueError, TypeError):
            output = b""
    else:
        output = run(argv[1:], data)
    if output:
        sys.stdout.buffer.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
