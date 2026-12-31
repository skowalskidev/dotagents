#!/usr/bin/env python3
"""Launch Claude with the selected project's private instruction policy."""
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

import agent_setup

from agent_runtime import (ensure_native_python, lower_worker_priority, project, trust_own_claude_project,
                           worker_environment)

ROOT = Path(__file__).resolve().parent.parent
TERMINATION_GRACE_SECONDS = 10
MAX_SETTINGS_BYTES = 2 * 1024 * 1024
WORKER_SKILL_OVERRIDES = {'auto-mode-setup': 'off'}
# Connectors that agents' chats didn't call, yet whose texts and tool names every step carried. Not loaded in a chat an agent
# started; they stay in the account and in his own chats. AGENT_ALL_CONNECTORS=1 brings them back (bin/connector_fresh.py).
# --settings denies count: https://code.claude.com/docs/en/managed-mcp#how-a-server-is-evaluated
UNUSED_CONNECTORS = ('claude.ai Gmail', 'claude.ai HubSpot', 'claude.ai Google Drive', 'claude.ai Claude Docs')


def agents_chat(environment):
    """A worker (1) or a lead a program started (0); his own chats carry no mark."""
    return environment.get('AGENT_DELEGATED_WORKER') in ('0', '1') and environment.get('AGENT_ALL_CONNECTORS') != '1'


def without_unused(settings):
    settings['deniedMcpServers'] = [*(settings.get('deniedMcpServers') or []), *({'serverName': name} for name in UNUSED_CONNECTORS)]
    return settings


def launch_cwd():
    return Path.cwd().resolve()


def instruction_root(cwd):
    result = subprocess.run(['git', '-C', str(cwd), 'rev-parse', '--show-toplevel'],
                            capture_output=True, text=True)
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else cwd


def exclusion_patterns(cwd):
    """Cover native project memory at launch and on demand without hiding personal files."""
    root = instruction_root(cwd)
    patterns = []
    names = ('CLAUDE.md', 'CLAUDE.local.md', 'AGENTS.md')
    for directory in [root, *list(root.parents)]:
        if directory == Path.home() or directory == Path(directory.anchor):
            break
        for name in names:
            patterns.append(str(directory / name))
        patterns.extend((str(directory / '.claude/CLAUDE.md'),
                         str(directory / '.claude/AGENTS.md'),
                         str(directory / '.claude/rules/**')))
    for name in names:
        patterns.append(str(root / '**' / name))
    patterns.extend((str(root / '**/.claude/CLAUDE.md'),
                     str(root / '**/.claude/AGENTS.md'),
                     str(root / '**/.claude/rules/**')))
    return list(dict.fromkeys(patterns))


def native_worker_layer(binary, settings, source_text):
    """Use Claude's own schema before adding anything to a formerly pass-through flag layer."""
    if not isinstance(settings, dict):
        return {}
    with tempfile.TemporaryDirectory(prefix='agent-claude-validation-') as private_dir:
        # No credentials, user/project settings, user message, or model request.
        env = {'HOME': private_dir, 'CLAUDE_CONFIG_DIR': str(Path(private_dir) / 'config'), 'PATH': os.defpath,
               'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1', 'DISABLE_AUTOUPDATER': '1',
               'ANTHROPIC_BASE_URL': 'http://127.0.0.1:1'}
        options = dict(cwd=private_dir, env=env, text=True, capture_output=True, timeout=5)
        try:
            # Diagnose the original document. Indentation and escape expansion count
            # against the text validator's byte limit, independently of JSON semantics.
            result = None
            if len(source_text.encode('utf-8')) <= MAX_SETTINGS_BYTES:
                result = subprocess.run([binary, '--check-settings-text'], input=source_text, **options)
            if result is not None and result.returncode == 0:
                loads = json.loads(result.stdout).get('loads')
            elif result is None or "unknown option '--check-settings-text'" in result.stderr:
                # Earlier native builds expose the same validation via the SDK. Start the
                # process empty and send only the settings control, never a user turn.
                request = dict(type='control_request', request_id='validate-layer',
                               request=dict(subtype='apply_flag_settings', settings=settings))
                result = subprocess.run([binary, '--bare', '--safe-mode', '--setting-sources', '',
                                         '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                                         '--no-session-persistence', '-p', '--input-format', 'stream-json',
                                         '--output-format', 'stream-json', '--verbose'],
                                        input=json.dumps(request) + '\n', **options)
                loads = None
                for line in result.stdout.splitlines():
                    response = json.loads(line).get('response', {})
                    if response.get('request_id') == 'validate-layer':
                        if response.get('subtype') == 'success':
                            loads = True
                        elif 'Fix or remove these invalid settings' in response.get('error', ''):
                            loads = False
            else:
                loads = None
            if loads is False:
                print('agent config: native Claude ignored the invalid worker settings layer', file=sys.stderr)
                return {}
        except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
            pass  # An unavailable diagnostic never discards a caller's permission settings.
    return settings


def merged_settings(args, cwd, excludes, delegated=False, native_single=None):
    """Merge caller settings with the instruction and skill overrides for this launch."""
    merged = {}
    overrides = {}
    forwarded = []
    iterator = iter(args)
    for arg in iterator:
        if arg == '--':
            forwarded.extend([arg, *iterator])
            break
        if arg == '--settings':
            value = next(iterator, None)
            if value is None:
                raise ValueError('--settings requires a JSON file or object')
        elif arg.startswith('--settings='):
            value = arg.split('=', 1)[1]
        else:
            forwarded.append(arg)
            continue
        if value.lstrip().startswith('{'):
            source_text = value
            settings = json.loads(value)
        else:
            path = Path(value).expanduser()
            if not path.is_absolute():
                path = cwd / path
            if native_single:
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), 'rb') as source:
                    info = os.fstat(source.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SETTINGS_BYTES:
                        raise ValueError('--settings requires a regular file of at most 2 MiB')
                    try:
                        raw = source.read(MAX_SETTINGS_BYTES + 1)
                        if len(raw) > MAX_SETTINGS_BYTES:
                            raise ValueError('--settings file exceeds 2 MiB')
                        # Native Claude replaces undecodable bytes. A label saved in a
                        # legacy encoding must not discard otherwise enforced policy.
                        source_text = raw.decode(json.detect_encoding(raw), errors='replace')
                        settings = json.loads(source_text)
                    except (UnicodeError, json.JSONDecodeError):
                        print('agent config: native Claude ignores malformed worker settings files', file=sys.stderr)
                        settings = {}
            else:
                settings = json.loads(path.read_text())
        if native_single and settings:
            settings = native_worker_layer(native_single, settings, source_text)
        if native_single and not isinstance(settings, dict):
            settings = {}
        if not isinstance(settings, dict):
            raise ValueError('--settings must contain a JSON object')
        if delegated and 'skillOverrides' in settings:
            if not isinstance(settings['skillOverrides'], dict):
                raise ValueError('skillOverrides must be a JSON object')
            overrides.update(settings['skillOverrides'])
        merged.update(settings)
    if delegated:
        merged['skillOverrides'] = {**overrides, **WORKER_SKILL_OVERRIDES}
    if native_single and not excludes:
        return merged, forwarded  # The native loader owns validation of all other keys.
    existing = merged.get('claudeMdExcludes', [])
    if not isinstance(existing, list) or any(not isinstance(value, str) for value in existing):
        raise ValueError('claudeMdExcludes must be a list of strings')
    if excludes or 'claudeMdExcludes' in merged:
        merged['claudeMdExcludes'] = list(dict.fromkeys([*existing, *excludes]))
    return merged, forwarded


def ask_for_all(pause=15):
    """A launcher lives as long as its chat, so on a worker machine one of them asks the config databases for all programs (bin/config_db_line.py):
    the first with the lock, and when it ends the next. What fails goes to the log, never to the chat's screen. A chat runs for hours, so code that
    changed is loaded anew."""
    known = set(sys.modules)

    def ours():
        return {name: file for name, module in list(sys.modules.items()) if name not in known
                and (file := getattr(module, '__file__', None) or '').startswith(str(ROOT / 'bin'))}

    def as_loaded(began):
        try:
            return all(os.stat(file).st_mtime < began for file in ours().values())
        except OSError:
            return False
    while True:
        try:
            began = time.time()
            import config_db_line
            import orchestrator_log
            config_db_line.keep_asking(lambda: as_loaded(began), say=lambda why: orchestrator_log.signal('config-db-line', why=why))
        except Exception:  # noqa: BLE001, S110 - side work beside a running chat; a file that a landing writes just now is read whole next time
            pass
        for name in ours():
            sys.modules.pop(name, None)
        time.sleep(pause)


def run_with_settings(binary, args, settings, cwd):
    """Keep caller settings out of argv; remove the private overlay after Claude exits."""
    with tempfile.TemporaryDirectory(prefix='agent-claude-settings-') as private_dir:
        path = Path(private_dir) / 'settings.json'
        encoded = json.dumps(settings, separators=(',', ':')).encode('ascii')
        if len(encoded) > MAX_SETTINGS_BYTES:
            # UTF-8 can fit where ASCII escapes exceed the limit. JSON-escape
            # isolated surrogates, which have no UTF-8 representation.
            encoded = json.dumps(settings, ensure_ascii=False, separators=(',', ':')).encode('utf-8', 'backslashreplace')
            if len(encoded) > MAX_SETTINGS_BYTES:
                raise ValueError('combined --settings exceed Claude’s 2 MiB limit; cannot launch with all caller settings')
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, 'wb') as output:
            output.write(encoded)
        when_the_terminal_answers(args)
        child = subprocess.Popen([binary, '--settings', str(path), *args], cwd=cwd,
                                 env=dict(os.environ))
        threading.Thread(target=ask_for_all, daemon=True).start()
        previous = {}
        termination_deadline = None
        def forward(number, _frame):
            nonlocal termination_deadline
            if child.poll() is not None:
                return
            if number in (signal.SIGTERM, signal.SIGHUP) and termination_deadline is not None:
                return
            child.send_signal(number)
            if number in (signal.SIGTERM, signal.SIGHUP):
                termination_deadline = time.monotonic() + TERMINATION_GRACE_SECONDS
        try:
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                previous[number] = signal.signal(number, forward)
            while True:
                try:
                    return child.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    if termination_deadline is not None and time.monotonic() >= termination_deadline:
                        child.kill()
                        return child.wait()
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=TERMINATION_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def start_with_page(binary, args, cwd, excludes):
    """The worker start text of worker-pages/ when this machine's switch is on (agent_setup.short_start); else, and on
    any doubt, None: the worker then starts with every rule, as without the switch."""
    given = os.environ.pop(agent_setup.START_TEXT, None)
    if given == 'short':  # inherited from the worker that starts this one
        os.environ.pop(agent_setup.EXTRA_MEMORY, None)
    if not agent_setup.short_starts_on(os.environ):
        return None
    os.environ[agent_setup.START_TEXT] = 'full'
    try:
        short = agent_setup.short_start(args, cwd, os.environ, ROOT)
        if not short:
            return None
        settings, args = merged_settings(short['args'], cwd, [*excludes, *short['excludes']], True)
        permissions = settings.setdefault('permissions', {})
        deny = permissions.setdefault('deny', []) if isinstance(permissions, dict) else None
        if not isinstance(deny, list):
            raise ValueError('permissions.deny must be a list')
        permissions['deny'] = [*deny, short['deny']]
        if not agent_setup.start_page_loads(binary, short, settings, os.environ):
            raise ValueError('this Claude Code build does not load it alone')
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print('agent config: worker start page skipped, all rules load: ' + str(error), file=sys.stderr)
        return None
    os.environ.update({agent_setup.START_TEXT: 'short', agent_setup.EXTRA_MEMORY: '1'})
    return settings, args


def executable():
    own = Path(__file__).resolve()
    explicit = os.environ.get('AGENT_CLAUDE_BIN')
    candidates = [explicit] if explicit else []
    if not explicit:
        # The native install's ACTIVE build first: the ~/.local/bin/claude symlink the installer points at its
        # chosen version, so a channel pin or rollback holds and a half-downloaded cached version is never run.
        # A non-interactive ssh shell's PATH lacks that folder.
        candidates = [str(Path.home() / '.local' / 'bin' / 'claude')]
        candidates.extend(str(Path(part) / 'claude') for part in os.get_exec_path())
    for name in candidates:
        if name and Path(name).is_file() and os.access(name, os.X_OK) and Path(name).resolve() != own:
            return str(Path(name).resolve())
    raise ValueError('Claude executable not found; install Claude or set AGENT_CLAUDE_BIN')


def print_mode(args):
    """A -p/--print run is a headless worker; interactive and streaming sessions never pass it."""
    for arg in args:
        if arg == '--':
            return False
        if arg in ('-p', '--print') or arg.startswith('--print='):
            return True
    return False


def when_the_terminal_answers(args):
    """A chat on a screen starts once its Herdr terminal answers at once (tab_resume.wait_for_terminal)."""
    if not sys.stdin.isatty() or print_mode(args):
        return
    try:
        import tab_resume
        waited = tab_resume.wait_for_terminal()
        if waited and waited > 1:
            import orchestrator_log
            orchestrator_log.signal('tab-wait', address=os.environ.get('HC_TERMINAL_ID', ''), seconds=waited)
    except Exception as error:  # noqa: BLE001 - it starts without a status rather than not at all
        print('agent config: ' + str(error), file=sys.stderr)


def launch():
    try:
        cwd = launch_cwd()
        manifest_path, manifest, _ = project(cwd)
        trust_own_claude_project(cwd, manifest_path)
        args = sys.argv[1:]
        os.environ.update(worker_environment(args, provider='anthropic'))
        if sys.stdin.isatty() and not print_mode(args):
            os.environ.pop('CLAUDE_CODE_ENTRYPOINT', None)  # inherited from a program's shell, it would mark his own words as the program's
        lower_worker_priority()
        binary = executable()
        # This machine's untracked settings (tool-written keys such as autoMode, moved out of the tracked
        # settings.json by bin/settings_split.py): the one untracked user-level layer Claude Code reads.
        machine = Path(os.environ.get('AGENT_MACHINE_SETTINGS',
                                      Path.home() / '.config/agents/claude-settings.local.json'))
        if machine.is_file():
            args = ['--settings', str(machine), *args]
        options = args[:args.index('--')] if '--' in args else args
        caller_settings = sum(arg == '--settings' or arg.startswith('--settings=') for arg in options)
        informational = any(arg in ('-h', '--help', '-v', '--version') for arg in options)
        delegated = os.environ.get('AGENT_DELEGATED_WORKER') == '1' and not informational
        if delegated:
            agent_setup.worker_context(os.environ, ROOT)
        excludes = exclusion_patterns(cwd) if manifest.get('ignoreProjectInstructions', False) else []
        lean = agents_chat(os.environ) and not informational
        paged = start_with_page(binary, args, cwd, excludes) if delegated else None
        if paged:
            status = run_with_settings(binary, paged[1], without_unused(paged[0]) if lean else paged[0], cwd)
            raise SystemExit(128 - status if status < 0 else status)
        if excludes or caller_settings > 1 or ((delegated or lean) and caller_settings):
            native_single = binary if delegated and caller_settings == 1 and not excludes else None
            settings, args = merged_settings(args, cwd, excludes, delegated, native_single)
            status = run_with_settings(binary, args, without_unused(settings) if lean else settings, cwd)
            raise SystemExit(128 - status if status < 0 else status)
        own = {'skillOverrides': WORKER_SKILL_OVERRIDES} if delegated else {}
        if lean:
            without_unused(own)
        if own:
            args = ['--settings', json.dumps(own), *args]
        os.chdir(cwd)
        when_the_terminal_answers(args)
        os.execve(binary, [binary, *args], dict(os.environ))
    except (ValueError, OSError, json.JSONDecodeError) as error:
        print('agent config: ' + str(error), file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    ensure_native_python()
    launch()
