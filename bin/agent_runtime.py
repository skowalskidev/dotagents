#!/usr/bin/env python3
"""Native Codex adapter. Read shared sources at use time; never store credentials."""
import argparse
import fcntl
import json
import os
import platform
from pathlib import Path
import re
import select
import shlex
import shutil
import socket
import stat
import subprocess
import sys


def installed_pythons():
    """Find installed interpreters even when a GUI hook inherited only Apple's system PATH."""
    dirs = ['/opt/homebrew/bin','/usr/local/bin',*os.get_exec_path(),'/usr/bin']
    seen = {os.path.realpath(sys.executable)}
    for dirname in dict.fromkeys(dirs):
        directory = Path(dirname)
        if not directory.is_absolute():
            continue
        versioned = [p for p in directory.glob('python3.*') if re.fullmatch(r'python3\.\d+',p.name)]
        for path in [directory/'python3',*sorted(versioned,reverse=True)]:
            real = os.path.realpath(path)
            if real not in seen and path.is_file() and os.access(path,os.X_OK):
                seen.add(real)
                yield str(path)


def ensure_native_python():
    if sys.version_info >= (3,11):
        return
    for executable in installed_pythons():
        try:
            probe = subprocess.run([executable,'-I','-S','-c',
                                    'import sys,tomllib;print(sys.version_info >= (3,11))'],
                                   capture_output=True,text=True,timeout=2)
            if probe.returncode == 0 and probe.stdout.strip()=='True':
                original = getattr(sys,'orig_argv',None)
                if original and original[-len(sys.argv):] == sys.argv:
                    # Native entry points execute a file. Keep its exact interpreter options.
                    flags = original[1:-len(sys.argv)]
                else:
                    flags = subprocess._args_from_interpreter_flags()
                    # Python 3.9 omits -u and -i from its subprocess flags. The original
                    # streams expose unbuffered mode even for a GUI hook with piped output.
                    if any(getattr(stream,'write_through',False) for stream in (sys.__stdout__,sys.__stderr__)):
                        flags.append('-u')
                    if sys.flags.interactive:
                        flags.append('-i')
                os.execv(executable,[executable,*flags,*sys.argv])
        except (OSError,subprocess.SubprocessError):
            continue
    raise SystemExit('Native agent hooks require Python 3.11+ with tomllib. Install a supported python3 or expose its bin directory on the hook PATH.')


if __name__ == '__main__':
    ensure_native_python()

import atomic_file
import agent_setup
from agent_setup import check_models, require_provider
import boundaries
import connector_registry
import skill_event

ROOT = Path(__file__).resolve().parent.parent
EVENTS = {'SessionStart', 'SessionEnd', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse',
          'Stop', 'PermissionRequest', 'PreCompact', 'PostCompact', 'SubagentStart',
          'SubagentStop', 'Interrupt'}
# Claude Code events Codex has no counterpart for. Their handlers serve Claude sessions only (a
# StopFailure handler), so the
# Codex dispatcher leaves them out instead of refusing to launch.
CLAUDE_ONLY_EVENTS = {'StopFailure', 'Notification', 'PostToolUseFailure', 'PermissionDenied',
                      'WorktreeCreate', 'WorktreeRemove', 'MessageDisplay'}


def read_json(path, default=None):
    if not path.exists():
        return {} if default is None else default
    return json.loads(path.read_text())


def origin(cwd):
    result = subprocess.run(['git', '-C', str(cwd), 'remote', 'get-url', 'origin'],
                            capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ''


def project(cwd):
    """(index path | None, effective manifest, boundary) through the one connector loader.

    bin/connector_registry.py owns matching: remote first, path only without a remote, two matching
    projects fail, shared-account routes of the session's boundary layer under the project's routes,
    and a project route wins a name clash. Codex is given the same connectors as Claude.
    """
    identity = read_json(ROOT / 'identity.local.json')
    roots = connector_registry.load_all(identity)
    return connector_registry.select(cwd, remote=origin(cwd), identity=identity, roots=roots)


def subscription_home(env=None):
    """~/.codex, or the CODEX_HOME already set when it is a profile's declared Codex login home (bin/boundaries.py),
    so a client worker runs on the client's subscription. Any other CODEX_HOME (an old API-key home) is ignored."""
    default = Path.home() / '.codex'
    active = (env if env is not None else os.environ).get('CODEX_HOME')
    if not active:
        return default
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import boundaries
        homes = {boundaries.login_home(name, 'codex') for name in boundaries.profiles()}
    except Exception:
        return default
    resolved = str(Path(active).expanduser())
    return Path(resolved) if resolved in homes - {''} else default


def subscription_policy(args):
    protected = {'forced_login_method', 'cli_auth_credentials_store', 'model_provider',
                 'model_providers', 'openai_base_url', 'chatgpt_base_url',
                 'preferred_auth_method', 'experimental_realtime_ws_base_url'}
    blocked_flags = {'--with-api-key', '--oss', '--local-provider', '--remote',
                     '--remote-auth-token-env'}
    remaining = iter(args)
    for arg in remaining:
        if arg == '--':
            break
        if arg.split('=', 1)[0] in blocked_flags:
            raise ValueError('Subscription-only Codex: API login and alternate providers are disabled, including reviews.')
        value = None
        if arg in ('-c', '--config'):
            value = next(remaining, '')
        elif arg.startswith('--config='):
            value = arg.split('=', 1)[1]
        elif arg.startswith('-c') and len(arg) > 2:
            value = arg[2:].lstrip('=')
        if value is not None and value.split('=', 1)[0].strip().split('.', 1)[0].strip('\"\'') in protected:
            raise ValueError('Subscription-only Codex: billing and provider overrides are disabled, including reviews.')
    settings = {'forced_login_method': 'chatgpt', 'cli_auth_credentials_store': 'file',
                'model_provider': 'openai', 'model_providers': {},
                'openai_base_url': 'https://chatgpt.com/backend-api/codex',
                'chatgpt_base_url': 'https://chatgpt.com/backend-api/'}
    return [value for key, setting in settings.items() for value in ('-c', key + '=' + toml(setting))]


# The base Codex config (dotfiles/codex/config.toml) is the one source for every session's starting
# settings: auto mode ("Approve for me": on-request + auto_review + workspace-write), network in the
# sandbox and high reasoning effort. Flattened to dotted keys for `-c` overrides.
def base_codex_config():
    import tomllib  # novm: main runs under 3.11 (ensure_native_python)
    data = tomllib.loads((ROOT / 'dotfiles/codex/config.toml').read_text())
    def expand(value):
        if isinstance(value, str) and value.startswith('~/'):
            return str(Path.home() / value[2:])
        return [expand(item) for item in value] if isinstance(value, list) else value
    data = {k: ({i: expand(v) for i, v in val.items()} if isinstance(val, dict) else expand(val)) for k, val in data.items()}
    flat = {}
    for key, value in data.items():
        if isinstance(value, dict):
            flat.update({key + '.' + inner: item for inner, item in value.items()})
        else:
            flat[key] = value
    return flat


AUTO_FLAGS = {'approval_policy': ('-a', '--ask-for-approval', '--approve-for-me',
                                  '--dangerously-bypass-approvals-and-sandbox'),
              'approvals_reviewer': ('--approve-for-me', '--dangerously-bypass-approvals-and-sandbox'),
              'sandbox_mode': ('-s', '--sandbox', '--approve-for-me', '--dangerously-bypass-approvals-and-sandbox'),
              'sandbox_workspace_write.network_access': ('--dangerously-bypass-approvals-and-sandbox',),
              'model_reasoning_effort': ()}


def _caller_config_keys(args):
    keys, remaining = set(), iter(args)
    for arg in remaining:
        if arg == '--':
            break
        value = None
        if arg in ('-c', '--config'):
            value = next(remaining, '')
        elif arg.startswith('--config='):
            value = arg.split('=', 1)[1]
        elif arg.startswith('-c') and len(arg) > 2:
            value = arg[2:].lstrip('=')
        if value is not None:
            keys.add(value.split('=', 1)[0].strip().strip('\"\''))
    return keys


def project_hooks(cwd):
    """True when the launch checkout ships its own Codex hooks (.codex/hooks.json or hooks in
    .codex/config.toml): those are a repo's code, so their trust stays a native review."""
    for folder in [Path(cwd), *Path(cwd).parents]:
        codex = folder / '.codex'
        if (codex / 'hooks.json').exists():
            return True
        config = codex / 'config.toml'
        if config.exists() and re.search(r'^\s*\[+\s*hooks', config.read_text(errors='replace'), re.M):
            return True
        if (folder / '.git').exists():
            break
    return False


def codex_defaults(path):
    """Write the base Codex config's missing keys into config.toml, so every Codex start on the machine (a Herdr space
    launching the npm binary directly, the desktop app) gets auto mode, not only launcher starts. A value
    already in the file is Simon's choice and stays. Returns the keys added; the file is validated and
    restored if the result does not parse."""
    import tomllib  # novm: main runs under 3.11 (ensure_native_python)
    path = Path(path)
    text = path.read_text() if path.exists() else ''
    current = tomllib.loads(text)
    base = base_codex_config()
    top = {k: v for k, v in base.items() if '.' not in k and k not in current}
    added = list(top)
    new = ''.join(k + ' = ' + toml(v) + '\n' for k, v in top.items()) + text
    for dotted, value in base.items():
        if '.' not in dotted:
            continue
        table, key = dotted.split('.', 1)
        if key in current.get(table, {}):
            continue
        added.append(dotted)
        line = key + ' = ' + toml(value) + '\n'
        header = re.compile(r'^(\[' + re.escape(table) + r'\]\s*\n)', re.M)
        if header.search(new):
            new = header.sub(lambda m: m.group(1) + line, new, count=1)
        else:
            new = new.rstrip('\n') + ('\n\n' if new.strip() else '') + '[' + table + ']\n' + line
    if not added:
        return []
    tomllib.loads(new)  # never write a file Codex cannot read
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.agents-tmp')
    temporary.write_text(new)
    temporary.replace(path)
    return added


def repo_root(cwd):
    """The main checkout of cwd's repository (a linked worktree resolves to its main checkout), or None."""
    result = subprocess.run(['git', '-C', str(cwd), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                            capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    common = Path(result.stdout.strip())
    return common.parent if common.name == '.git' else common


def own_root(cwd, manifest_path):
    """The repository root when it is Simon's own, else None. Own = this config repo, a repo with a
    connector-registry project, or one a profile in identity.local.json matches (bin/boundaries.py; with no
    `profiles` key, the work org). The one ownership test both agents' folder-trust writers use."""
    root = repo_root(cwd)
    if root is None:
        return None
    ident = boundaries.identity(ROOT / 'identity.local.json')
    config_root = repo_root(ROOT) or ROOT
    own = (root.resolve() == Path(config_root).resolve() or bool(manifest_path)
           or bool(boundaries.matching(origin(cwd), str(root), ident, fold=True)))
    return root if own else None


def trust_own_claude_project(cwd, manifest_path, path=None):
    """Mark Simon's own repository trusted in Claude Code's user state (~/.claude.json projects.<root>.
    hasTrustDialogAccepted), so a worker started with `hc run` in a fresh worktree, on any machine, never
    stops on the folder-trust screen (2026-12-03: a server worker sat blocked on it). Any other folder keeps
    Claude Code's own question. Read-modify-write right before the launch, replaced atomically, touching only
    that one key. Returns the root written, or None."""
    root = own_root(cwd, manifest_path)
    if root is None:
        return None
    path = Path(path or Path.home() / '.claude.json')
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        return None  # never rewrite a state file we cannot parse
    entry = data.setdefault('projects', {}).setdefault(str(root), {})
    if entry.get('hasTrustDialogAccepted') is True:
        return None
    entry['hasTrustDialogAccepted'] = True
    temporary = path.with_name(path.name + '.agents-tmp')
    temporary.write_text(json.dumps(data, indent=2))
    temporary.replace(path)
    return root


def trust_own_project(cwd, manifest_path, path=None):
    """Mark Simon's own repository trusted in the Codex config, so a fresh space never stops on Codex's
    folder-trust screen (Simon 2026-12-02: "if you can trust all, yes"). Any other folder keeps Codex's own
    trust question (own_root). Returns the root written, or None."""
    import tomllib  # novm: main runs under 3.11 (ensure_native_python)
    root = own_root(cwd, manifest_path)
    if root is None:
        return None
    path = Path(path or subscription_home() / 'config.toml')
    text = path.read_text() if path.exists() else ''
    if str(root) in tomllib.loads(text).get('projects', {}):
        return None
    new = text.rstrip('\n') + ('\n\n' if text.strip() else '') + '[projects.' + toml(str(root)) + ']\ntrust_level = "trusted"\n'
    tomllib.loads(new)
    temporary = path.with_name(path.name + '.agents-tmp')
    temporary.write_text(new)
    temporary.replace(path)
    return root


def auto_mode(args, cwd):
    """The approval, sandbox and hook-trust defaults for every launch; a caller's own choice wins.
    The config's own hooks come from this launcher (`overrides` builds them from settings.json), so
    they run with --dangerously-bypass-hook-trust, Codex's documented flag for automation that
    already vets its hook sources; a checkout with its own Codex hooks keeps the native review."""
    head = args[:args.index('--')] if '--' in args else args
    flags = {arg.split('=', 1)[0] for arg in head}
    keys = _caller_config_keys(args)
    result = []
    for key, value in base_codex_config().items():
        if key in keys or flags & set(AUTO_FLAGS.get(key, ())):
            continue
        result += ['-c', key + '=' + toml(value)]
    if not project_hooks(cwd) and '--dangerously-bypass-hook-trust' not in flags:
        result.append('--dangerously-bypass-hook-trust')
    return result


def reject_project_doc_override(args):
    """A caller must not silently undo this project's native instruction exclusion."""
    remaining = iter(args)
    for arg in remaining:
        if arg == '--':
            break
        value = None
        if arg in ('-c', '--config'):
            value = next(remaining, '')
        elif arg.startswith('--config='):
            value = arg.split('=', 1)[1]
        elif arg.startswith('-c') and len(arg) > 2:
            value = arg[2:].lstrip('=')
        if value is not None and value.split('=', 1)[0].strip().strip('\"\'') == 'project_doc_max_bytes':
            raise ValueError('ignoreProjectInstructions is enabled; project_doc_max_bytes cannot be overridden')


def subscription_environment():
    environment = dict(os.environ, CODEX_HOME=str(subscription_home()))
    for name in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_API_BASE',
                 'AZURE_OPENAI_API_KEY', 'AZURE_OPENAI_ENDPOINT', 'CODEX_BEARER_TOKEN'):
        environment.pop(name, None)
    return environment


# A delegated worker and every process it starts (tests, builds, browsers) run at this nice value, so the
# interactive role agents Simon types into (Orchestrator, Reviewer, at 0) and his apps win the CPU on a loaded host
# (Simon, 2026-12-21: "hardly able to even scroll the terminal for the orchestrator" at load 79-106 on 8 cores).
# Apple's guidance: user-interactive work at the highest QoS, background work below it (Energy Efficiency Guide,
# Prioritize Work at the Task Level); nice(1)/setpriority(2) is the portable lever on macOS and Linux. Leased heavy
# steps add bin/local-capacity.py HEAVY_NICE on top. AGENT_WORKER_NICE overrides it (0 disables).
WORKER_NICE = 5


def lower_worker_priority(environment=None):
    """Lower this process to WORKER_NICE when it launches a delegated worker; the new nice value, or None."""
    env = os.environ if environment is None else environment
    if env.get('AGENT_DELEGATED_WORKER') != '1':
        return None
    try:
        target = int(env.get('AGENT_WORKER_NICE', WORKER_NICE))
        if target <= os.getpriority(os.PRIO_PROCESS, 0):
            return None
        os.setpriority(os.PRIO_PROCESS, 0, min(target, 19))
        return min(target, 19)
    except (ValueError, OSError):
        return None  # priority is a courtesy; a launch never fails on it


def codex_command(args):
    """The existing flag-value scan shared by worker-kind and resume classification."""
    head = args[:args.index('--')] if '--' in args else args
    values = {'-C', '--cd', '-m', '--model', '-p', '--profile', '-c', '--config', '-s', '--sandbox',
              '-a', '--ask-for-approval', '--add-dir', '--enable', '--disable', '--local-provider', '-i', '--image'}
    i = 0
    while i < len(head):
        arg = head[i]
        if arg in values:
            i += 2
        elif arg.startswith('-'):
            i += 1
        else:
            return arg
    return None


def worker_environment(args, environment=None, provider='openai'):
    """Headless tasks and explicit worker launches leave the supervisor's state alone."""
    env = dict(os.environ if environment is None else environment)
    head = args[:args.index('--')] if '--' in args else args
    headless = any(a == '--print' or a.startswith('--print=') for a in head)
    headless = headless or ('-p' in head if provider == 'anthropic' else bool(head and head[0] == '-p'))
    if provider == 'openai':
        headless = headless or codex_command(head) in ('exec', 'review')
    if env.get('AGENT_WORKER_LAUNCH_ID') or (headless and env.get('AGENT_SESSION_RESUMED') != '1'):
        env['AGENT_DELEGATED_WORKER'] = '1'
    if headless and env.get('AGENT_WORKER_LAUNCH_ID'):
        # A worker's own helper run is no terminal worker: it has no parent to report to and often owes strict output.
        # Emptied, not removed, because claude-launch.py updates os.environ with this result.
        env.update(AGENT_WORKER_LAUNCH_ID='', AGENT_WORKER_BRIEF_SHA256='', AGENT_WORKER_PAGE_DELIVERY='')
    if provider == 'anthropic':
        env[agent_setup.WORKER_PAGE_DELIVERY] = ''
    if 'TMPDIR' not in env and memory_backed('/tmp'):
        env['TMPDIR'] = '/var/tmp'
    return env


def worker_page_delivery(args, cwd, environment):
    """Only a managed terminal worker at a project-hook destination needs brief delivery."""
    if not (environment.get('AGENT_WORKER_LAUNCH_ID') and environment.get('AGENT_WORKER_BRIEF_SHA256')
            and environment.get('AGENT_DELEGATED_WORKER') == '1' and project_hooks(cwd)):
        environment.pop(agent_setup.WORKER_PAGE_DELIVERY, None)
        return args
    environment[agent_setup.WORKER_PAGE_DELIVERY] = 'brief'
    # A resumed conversation already contains its original brief. Do not duplicate
    # it as new user input; compaction preservation is not guaranteed by this route.
    if codex_command(args) in ('resume', 'fork'):
        print('agent setup: worker page retained in original brief; project hook review stays native', file=sys.stderr)
        return args
    if not args or args[-1].startswith('-'):
        raise ValueError('managed worker page needs its task brief')
    result = [*args[:-1], agent_setup.worker_page_brief(args[-1], ROOT)]
    print('agent setup: worker page delivered in task brief; project hook review stays native', file=sys.stderr)
    return result


def memory_backed(path):
    """True when `path` is a memory file system (Linux tmpfs). An agent's big temp files there use up the machine's
    memory (23 Dec 2026: 4 GB on one box), and systemd's own guidance puts them in /var/tmp, on the disk."""
    try:
        mounts = [line.split()[1:3] for line in Path('/proc/self/mounts').read_text().splitlines()]
    except (OSError, IndexError):
        return False
    return [path, 'tmpfs'] in mounts


def check_subscription_auth(args):
    path = subscription_home() / 'auth.json'
    try:
        auth = read_json(path)
    except (ValueError, OSError):
        raise ValueError('Subscription-only Codex: cannot read saved login; run codex login with ChatGPT.') from None
    if not isinstance(auth, dict) or auth.get('OPENAI_API_KEY') or auth.get('auth_mode') not in (None, 'chatgpt'):
        raise ValueError('Subscription-only Codex: saved login is not ChatGPT; no API call was started.')
    if not auth.get('tokens') and not any(arg in ('login', 'logout', 'app-server', '--help', '-h', '--version', '-V') for arg in args):
        raise ValueError('Subscription-only Codex: sign in with codex login; no API fallback is allowed.')


# Subscription login check, offline and free: each CLI's own status command reads local credentials
# (code.claude.com/docs/en/cli-reference `claude auth status`; developers.openai.com/codex/auth
# `codex login status`). Prints one line per CLI that lost its subscription login, nothing otherwise.
SUBSCRIPTION_AUTH_METHODS = {'claude.ai'}
STATUS_TIMEOUT = 8


def run_status(command, env):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=STATUS_TIMEOUT,
                                env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result


def claude_subscription_alert(machine, env):
    fix = 'run `claude auth login` (or /login inside claude)'
    if env.get('ANTHROPIC_API_KEY') or env.get('ANTHROPIC_AUTH_TOKEN'):
        return (f'Claude Code on {machine}: ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN is set, so it bills '
                f'the API instead of the subscription. Fix: unset it in the shell profile, then {fix}.')
    binary = shutil.which('claude', path=env.get('PATH'))
    if not binary:
        return None
    result = run_status([binary, 'auth', 'status'], env)
    try:
        status = json.loads(result.stdout) if result else None
    except ValueError:
        status = None
    if not isinstance(status, dict):
        return f'Claude Code on {machine}: `claude auth status` gave no readable answer. Fix: {fix}.'
    method = status.get('authMethod')
    if not status.get('loggedIn') or method in (None, 'none'):
        return f'Claude Code on {machine}: logged out of the subscription. Fix: {fix}.'
    if method not in SUBSCRIPTION_AUTH_METHODS:
        return (f'Claude Code on {machine}: signed in with {method}, not the claude.ai subscription. '
                f'Fix: {fix} with the subscription account.')
    return None


def codex_subscription_alert(machine, env):
    try:
        binary = executable()
    except ValueError:
        return None
    fix = 'run `~/.agents/bin/codex-launch.py login` and sign in with ChatGPT'
    result = run_status([binary, 'login', 'status'], env)
    text = ((result.stdout or '') + (result.stderr or '')) if result else ''
    if 'Logged in using ChatGPT' in text:
        return None
    if 'API key' in text:
        return f'Codex on {machine}: signed in with an API key, not the ChatGPT subscription. Fix: {fix}.'
    return f'Codex on {machine}: logged out of the ChatGPT subscription. Fix: {fix}.'


NON_LOGIN_PATH = '/usr/local/bin:/usr/bin:/bin'


def non_login_path_alerts(machine, system=None, run=subprocess.run):
    """On a Linux agent box, `codex` and `claude` must resolve on a plain non-login PATH: `hc run` spawns workers
    without a login shell, so a CLI found only through a version manager (fnm, nvm) in ~/.profile fails with
    spawn_failed (2026-12-03: hc-spawned server workers could not start codex and fell back to claude)."""
    if (system or platform.system()) != 'Linux':
        return []
    out = []
    for name in ('codex', 'claude'):
        r = run(['/bin/sh', '-c', f'command -v {name}'], env={'HOME': str(Path.home()), 'PATH': NON_LOGIN_PATH},
                capture_output=True, text=True)
        if r.returncode != 0 or not r.stdout.strip():
            out.append(f'{name} on {machine}: not on the non-login PATH that hc-spawned workers get. Fix: install the '
                       f'launcher in /usr/local/bin (references/remote-machine-setup.md section 4, "CLIs on the '
                       f'non-login PATH").')
    return out


def subscription_alerts(env=None, machine=None):
    env = dict(os.environ if env is None else env)
    machine = machine or socket.gethostname().split('.')[0]
    codex_env = dict(env, CODEX_HOME=str(subscription_home()))
    for name in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'CODEX_BEARER_TOKEN'):
        codex_env.pop(name, None)
    alerts = [claude_subscription_alert(machine, env), codex_subscription_alert(machine, codex_env)]
    return [alert for alert in alerts if alert] + non_login_path_alerts(machine)


def launch_cwd(args):
    cwd = Path.cwd()
    for index, arg in enumerate(args):
        if arg == '--':
            break
        if arg in ('-C', '--cd') and index + 1 < len(args):
            cwd = Path(args[index + 1]).expanduser()
        elif arg.startswith('--cd='):
            cwd = Path(arg.split('=', 1)[1]).expanduser()
    return cwd.resolve()


def absolute_cwd_args(args, cwd):
    """The launcher chdirs first; prevent Codex from applying a relative --cd a second time."""
    result = list(args)
    for index, arg in enumerate(result):
        if arg == '--':
            break
        if arg in ('-C', '--cd') and index + 1 < len(result):
            result[index + 1] = str(cwd)
        elif arg.startswith('--cd='):
            result[index] = '--cd=' + str(cwd)
    return result


def expand(value):
    if isinstance(value, str):
        return str(Path(value).expanduser()) if value.startswith('~/') else value
    if isinstance(value, list):
        return [expand(item) for item in value]
    if isinstance(value, dict):
        return {key: expand(item) for key, item in value.items()}
    return value


def codex_server(connector, boundary):
    source = expand(connector.get('mcp', {}))
    transport = source.pop('type', connector.get('kind', '').removeprefix('mcp-'))
    if transport not in ('stdio', 'http'):
        raise ValueError('Unsupported MCP transport for ' + connector['name'])
    if source.get('headers'):
        raise ValueError('Use environment-backed Codex HTTP headers; literal header values are not projected')
    allowed = {'command', 'args', 'env', 'cwd'} if transport == 'stdio' else {'url'}
    unknown = set(source) - allowed
    if unknown:
        raise ValueError('Unsupported MCP fields for ' + connector['name'] + ': ' + ', '.join(sorted(unknown)))
    required = 'command' if transport == 'stdio' else 'url'
    if not source.get(required):
        raise ValueError('Missing MCP ' + required + ' for ' + connector['name'])
    source['enabled'] = (not connector.get('enabledOnDemand', False)
                         and connector.get('boundary', boundary) == boundary)
    return source


def toml(value):
    """Encode the JSON-compatible subset used by CLI TOML overrides, never through a shell."""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return '[' + ','.join(toml(item) for item in value) + ']'
    if isinstance(value, dict):
        return '{' + ','.join(toml(key) + '=' + toml(item) for key, item in value.items()) + '}'
    raise ValueError('Unsupported value in Codex configuration')


def native_hooks():
    """One native dispatcher per event; the real wiring remains in settings.json. PreCompact is there for the credit stop alone."""
    events = (set(read_json(ROOT / 'settings.json').get('hooks', {})) - CLAUDE_ONLY_EVENTS) | {'SessionStart', 'PreToolUse', 'PreCompact'}
    unsupported = events - EVENTS
    if unsupported:
        raise ValueError('Unsupported Codex hook events: ' + ', '.join(sorted(unsupported)))
    command = shlex.join([sys.executable, str(ROOT / 'bin/agent_runtime.py'), 'hook'])
    # The prompt hook saves his words first and gives the answer's part two seconds; the rest runs on behind it. The credit stop stands beside it.
    prompt = [shlex.join([str(ROOT / 'hooks/prompt-intake.sh')]), shlex.join([sys.executable, str(ROOT / 'bin/quota_resume.py'), 'credit-hook'])]
    return {event: [{'hooks': [{'type': 'command', 'command': line,
                                'timeout': 3 if event in ('SessionEnd', 'Interrupt') else 60,
                                'additionalContextLimit': 120000}
                               for line in (prompt if event == 'UserPromptSubmit' else [command + ' ' + event])]}]
            for event in sorted(events)}


def overrides(cwd):
    _, manifest, boundary = project(cwd)
    result = ['-c', 'hooks=' + toml(native_hooks())]
    if manifest.get('ignoreProjectInstructions', False):
        result += ['-c', 'project_doc_max_bytes=0']
    for connector in manifest.get('connectors', []):
        if connector.get('kind') not in ('mcp-http', 'mcp-stdio'):
            continue
        server = codex_server(connector, boundary)
        result += ['-c', server_key(connector['name']) + '=' + toml(server)]
    return result, subscription_home()


def server_key(name):
    # Codex splits override paths on dots without decoding quoted key components.
    # Quotes become literal server-name characters; reject names that require quoted paths.
    if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
        raise ValueError('MCP server names must contain only letters, digits, underscores or hyphens')
    return 'mcp_servers.' + name


def retired_overrides(cwd, home):
    """Remember ownership names only, so deleting a manifest entry masks old native registrations."""
    _, manifest, _ = project(cwd)
    current = {item['name'] for item in manifest.get('connectors', [])
               if item.get('kind') in ('mcp-http', 'mcp-stdio')}
    directory = home / '.agent-runtime'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'managed-mcp-names.json'
    with (directory / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = set(read_json(path, []))
        names = sorted(previous | current)
        if names != sorted(previous):
            atomic_file.write_text(path, json.dumps(names) + '\n')
    result = []
    for name in sorted(previous - current):
        # A complete disabled descriptor also works when no underlying config entry remains.
        result += ['-c', server_key(name) + '=' + toml({'command': 'false', 'enabled': False})]
    return result


FIXED_CODEX = ('/opt/homebrew/bin/codex', '/usr/local/bin/codex')  # Homebrew's links: a plain ssh PATH has neither


def starts_us_again(path):
    """A small wrapper on PATH that runs this launcher. Picked as the Codex program it came back here and refused its own billing settings
    (31 Dec 2026: every Codex start on the shared Mac mini, whose npm folder is none of those below)."""
    try:
        return path.stat().st_size < 4096 and b'codex-launch.py' in path.read_bytes()
    except OSError:
        return False


def executable():
    own = (ROOT / 'bin/codex-launch.py').resolve()
    excluded = {own}
    if os.environ.get('AGENT_CODEX_WRAPPER_BIN'):
        excluded.add(Path(os.environ['AGENT_CODEX_WRAPPER_BIN']).resolve())
    explicit = os.environ.get('AGENT_CODEX_BIN')
    candidates = [explicit] if explicit else [str(Path(part) / 'codex') for part in os.get_exec_path()]
    if not explicit:
        # npm installs (fnm, nvm, a global prefix): the vendored native binary, which needs no node on PATH
        # (the fix for a server whose Herdr spaces ran fnm's codex the launcher could not find).
        home = Path.home()
        vendored = []
        for root in (home / '.local/share/fnm/node-versions', home / '.nvm/versions/node'):
            vendored += root.glob('*/**/node_modules/@openai/codex/node_modules/@openai/codex-*/vendor/*/bin/codex')
        for root in (home / '.npm-global/lib', Path('/usr/local/lib'), Path('/usr/lib')):
            vendored += root.glob('node_modules/@openai/codex/node_modules/@openai/codex-*/vendor/*/bin/codex')
        vendored.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        candidates = [str(path) for path in vendored] + candidates + list(FIXED_CODEX)
    for name in candidates:
        if name and Path(name).is_file() and os.access(name, os.X_OK) and Path(name).resolve() not in excluded and not starts_us_again(Path(name)):
            return str(Path(name).resolve())
    raise ValueError('Codex executable not found; install Codex or set AGENT_CODEX_BIN to its executable')


FEATURE_KEY = re.compile(r'[A-Za-z0-9_-]+')


def feature_value(table):
    """A table-valued feature as one boolean: its `enabled` key when present, else any truthy flag."""
    if 'enabled' in table:
        return bool(table['enabled'])
    return any(feature_value(value) if isinstance(value, dict) else bool(value) for value in table.values())


def feature_overrides(binary, home, env):
    """Boolean `-c features.<key>=` overrides for table-valued features the selected Codex rejects.

    Another writer of ~/.codex/config.toml (the ChatGPT desktop app) may store a feature as a table,
    e.g. `context_management = { experimental_mode = true }`. A Codex that reads features as booleans
    then fails to load its config at all. The file is not ours to edit, so probe the selected binary
    and, only when it rejects the table form, override each table-valued key for this launch. A newer
    Codex that reads the table is left untouched. Never blocks a launch.
    """
    import tomllib  # novm: main runs under 3.11 (ensure_native_python)
    try:
        features = tomllib.loads((home / 'config.toml').read_text()).get('features')
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return []
    if not isinstance(features, dict):
        return []
    tables = {key: value for key, value in sorted(features.items())
              if isinstance(value, dict) and FEATURE_KEY.fullmatch(key)}
    if not tables:
        return []
    try:
        probe = subprocess.run([binary, 'features', 'list'], env=env, capture_output=True, text=True,
                               timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    output = probe.stdout + probe.stderr
    if probe.returncode == 0 or 'expected a boolean' not in output or 'features' not in output:
        return []
    result = []
    for key, table in tables.items():
        result += ['-c', 'features.' + key + '=' + toml(feature_value(table))]
        print(f'agent setup: this Codex reads features.{key} as a boolean; passing {result[-1]} for this launch',
              file=sys.stderr)
    return result


def first_word(args):
    """The subcommand or the prompt of a launch: '--' for a prompt after the separator, 'help' for a question about Codex, '' for none."""
    options_with_value = {'--cd', '-C', '--model', '-m', '--config', '-c', '--profile', '-p',
                          '--sandbox', '-s', '--ask-for-approval', '-a'}
    remaining = iter(args)
    for arg in remaining:
        if arg in options_with_value:
            next(remaining, None)
        elif arg in ('--help', '-h', '--version', '-V'):
            return 'help'
        elif arg == '--' or not arg.startswith('-'):
            return arg
    return ''


def codex_inference(args):
    """Keep metadata/auth tools usable from either host; guard model-capable launches."""
    return first_word(args) not in ('help', 'mcp', 'login', 'logout', 'features', 'completion')


# The subcommands that start no work by themselves (`codex --help`). An empty chat starts none either: its first prompt meets the hook.
NO_WORK = {'', 'help', 'agents', 'login', 'logout', 'mcp', 'plugin', 'app-server', 'remote-control', 'app', 'completion', 'update', 'doctor',
           'sandbox', 'debug', 'archive', 'delete', 'migrate-rollouts', 'migrate-nfs-db', 'unarchive', 'exec-server', 'features'}


def quota_guard(args):
    """Codex starts work below the one stop only, and never on an unread meter: past its limit it draws paid credits by itself."""
    if first_word(args) not in NO_WORK:
        import quota_resume
        refusal = quota_resume.codex_start_refusal(str(executable()), str(subscription_home()))   # the login the work runs on
        if refusal:
            raise ValueError(refusal)


REVIEW_VALUE_OPTIONS = {'--cd', '-C', '--model', '-m', '--config', '-c', '--profile', '-p', '--sandbox', '-s',
                        '--ask-for-approval', '-a', '--base', '--commit', '--title', '--enable', '--disable'}
SHA_WORD = re.compile(r'(?<![0-9a-f])(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![0-9a-f])')


def review_note(args, cwd):
    """What to say beside a `codex review` that may read the wrong checkout, or '' (references/research.md § Independent judges).

    A review reads the launch directory, and an agent's tool shell often sits in another checkout than
    the change, so an unpinned review can read the wrong one. It names a review with no explicit -C/--cd,
    and one whose inline brief names shas none of which is that checkout's HEAD or its --commit. The review runs either way.
    """
    head = args[:args.index('--')] if '--' in args else args
    words, values, remaining = [], {}, iter(head)
    for arg in remaining:
        if arg in REVIEW_VALUE_OPTIONS:
            values[arg] = next(remaining, '')
        elif not arg.startswith('-'):
            words.append(arg)
    if words[:1] == ['exec']:
        words = words[1:]
    if words[:1] != ['review']:
        return ''
    if not any(arg in ('-C', '--cd') or arg.startswith('--cd=') for arg in head):
        return (f'codex review reads the launch directory, here {cwd}. If the change is elsewhere, start it again with '
                '-C <the change\'s checkout>.')
    probe = subprocess.run(['git', '-C', str(cwd), 'rev-parse', 'HEAD'], capture_output=True, text=True)
    if probe.returncode != 0:
        return (f'codex review: {cwd} is not a git checkout; pass -C <the change\'s checkout>.')
    targets = [probe.stdout.strip(), values.get('--commit', '').lower()]
    named = SHA_WORD.findall(' '.join(words[1:2]).lower())
    if named and not any(t and (t.startswith(n) or n.startswith(t)) for n in named for t in targets if len(t) >= 7):
        return (f'codex review: the brief names {", ".join(sorted(set(named)))} but {cwd} is at '
                f'{targets[0][:12]}. If that is the wrong one, start it again with -C <the checkout at that sha>.')
    return ''


def close_idle_stdin(args, fd=0, wait=0.5):
    """Give a tool-shell `exec` an empty stdin when it was handed an open, silent pipe.

    `codex exec` appends piped stdin to its prompt and waits for EOF ("Reading additional input from
    stdin..."). An agent's tool shell leaves a pipe open that never closes, so the run hangs until a
    timeout (references/agent-hosts.md). A TTY, a regular file, or a pipe that already has data or EOF
    is left alone, so `cat notes | codex exec "summarize"` still works.
    """
    head = args[:args.index('--')] if '--' in args else args
    if 'exec' not in head:
        return False
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return False
    if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
        return False
    if select.select([fd], [], [], wait)[0]:
        return False
    empty = os.open(os.devnull, os.O_RDONLY)
    os.dup2(empty, fd)
    os.close(empty)
    print('agent setup: stdin was an idle open pipe; gave exec an empty stdin so it cannot hang',
          file=sys.stderr)
    return True


def read_only_sandbox(args):
    """True when the launch pins `--sandbox read-only` / `-s read-only` (the last pin wins)."""
    head = args[:args.index('--')] if '--' in args else args
    value = None
    for index, arg in enumerate(head):
        if arg in ('--sandbox', '-s') and index + 1 < len(head):
            value = head[index + 1]
        elif arg.startswith('--sandbox='):
            value = arg.split('=', 1)[1]
    return value == 'read-only'


def launch():
    try:
        args = sys.argv[1:]
        if codex_inference(args):
            require_provider('openai', read_only=read_only_sandbox(args))
        cwd = launch_cwd(args)
        note = review_note(args, cwd)
        if note:
            print(note, file=sys.stderr)
        args = absolute_cwd_args(args, cwd)
        billing = subscription_policy(args)
        check_subscription_auth(args)
        quota_guard(args)
        config, home = overrides(cwd)
        manifest_path, manifest, boundary = project(cwd)
        if manifest.get('ignoreProjectInstructions', False):
            reject_project_doc_override(args)
        env = dict(worker_environment(args, subscription_environment()), AGENT_MODEL_PROVIDER='openai', AGENT_CODEX_LAUNCH_CWD=str(cwd),
                   AGENT_CODEX_MANIFEST=str(manifest_path or ''), AGENT_CODEX_BOUNDARY=boundary)
        args = worker_page_delivery(args, cwd, env)
        if codex_inference(args):
            agent_setup.worker_context(env, ROOT)
        # Pass TOML as argv, never shell code. Caller overrides retain native precedence
        # except for the active project's instruction exclusion.
        binary = executable()
        config += retired_overrides(cwd, home)
        config += auto_mode(args, cwd)
        trust_own_project(cwd, manifest_path)
        config += feature_overrides(binary, home, env)
        try:
            model_check_lines = check_models()
        except Exception as error:  # check_models must never block a launch
            model_check_lines = ['model check failed unexpectedly: ' + str(error)]
        for line in model_check_lines:
            print('agent setup: ' + line, file=sys.stderr)
        close_idle_stdin(args)
        lower_worker_priority(env)
        os.chdir(cwd)
        os.execve(binary, [binary, *config, *billing, *args], env)
    except (ValueError, OSError, json.JSONDecodeError) as error:
        print('agent config: ' + str(error), file=sys.stderr)
        raise SystemExit(1)


def context(cwd):
    path, manifest, boundary = project(cwd)
    home = subscription_home()
    lines = ['Shared agent configuration: ' + str(ROOT),
             'Project boundary: ' + boundary, 'Expected Codex home: ' + str(home),
             'Codex inference: ChatGPT subscription only, including workers and reviews; no API fallback. '
             'rules/connectors.md governs every other model API.',
             'Connector registry: ' + (str(path) + ' (project ' + manifest.get('project', '?') + ')'
                                       if path else 'no project matched')]
    lines.append(policy_context(cwd))
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        lines.append(agent_setup.worker_context(os.environ, ROOT))
    catalog = connector_registry.catalog_context(cwd, identity=read_json(ROOT / 'identity.local.json'), remote=origin(cwd))
    if catalog:
        lines.append(catalog)
    if manifest.get('sharedFrom'):
        lines.append('Shared connector routes from: ' + ', '.join(manifest['sharedFrom']))
    for connector in manifest.get('connectors', []):
        name = connector['name']
        state = 'on-demand; disabled' if connector.get('enabledOnDemand') else 'declared; verify live tool/auth status'
        lines.append(name + ': ' + state)
        if connector.get('kind') == 'mcp-http' and 'oauth' in connector.get('auth', {}).get('how', '').lower():
            command = shlex.join([str(ROOT / 'bin/codex-launch.py'), 'mcp', 'login', name])
            lines.append('If OAuth is missing, authenticate from this workspace: ' + command)
    lines += ['Before reporting a capability unavailable, run ' + str(ROOT / 'bin/connector_registry.py') +
              ' resolve <capability> and try its routes in order (rules/connectors.md).',
              'Rules below are read from their canonical files, not a generated copy.']
    for file in [ROOT / 'CLAUDE.md', *sorted((ROOT / 'rules').glob('*.md'))]:
        lines += ['\n--- ' + str(file) + ' ---', file.read_text()]
    return '\n'.join(lines)


def policy_context(cwd):
    path, manifest, _ = project(cwd)
    if not manifest.get('ignoreProjectInstructions', False):
        return 'Project instruction policy: default; repository instructions load normally.'
    if manifest.get('homeOverride'):
        path = str(path) + ' (set by the home machine; the file here says otherwise)'
    return ('Project instructions are ignored here: ignoreProjectInstructions=true in ' + str(path) +
            ' (project ' + manifest.get('project', '?') + '). What that covers: ' +
            str(ROOT / 'references/project-instructions.md') + '.')


def command_checkout(cwd, workdir, command):
    """The folder a Codex command ran in: its `workdir`, else a leading `cd <dir> &&`, resolved against the
    session cwd. A stage receipt records that checkout's HEAD, so a worker started in the main checkout that
    runs a PR's stage from its worktree gets the receipt on the PR's head (2026-12-03: four Codex-prepped PRs
    had no stage receipt and a Claude worker re-ran the stages)."""
    base = Path(cwd or os.getcwd())
    lead = re.match(r'\s*cd\s+("[^"]+"|\'[^\']+\'|[^\s;&|]+)\s*(?:&&|;)', command or '')
    target = workdir or (lead.group(1).strip('"\'') if lead else None)
    if not target:
        return None
    path = (base / Path(target).expanduser()).resolve()
    return str(path) if path.is_dir() else None


def adapted_payloads(payload):
    tool = payload.get('tool_name', '')
    aliases = {'exec_command': 'Bash', 'spawn_agent': 'Agent',
               'request_user_input': 'AskUserQuestion'}
    result = dict(payload, tool_name=aliases.get(tool, tool))
    data = payload.get('tool_input', {})
    if tool == 'Bash' and payload.get('hook_event_name') == 'PostToolUse' and isinstance(data, dict):
        names = skill_event.native_reads(data.get('command'), payload.get('cwd'), payload.get('tool_response'))
        # Native nested Bash already reports the command's cwd. Claude's per-agent last-checkout
        # cache describes a different host's reset-cwd semantics and must not override that fact.
        skill = {key: value for key, value in payload.items() if key != 'agent_id'}
        return [result] + [dict(skill, tool_name='Skill', tool_input={'skill': name}) for name in names]
    if tool == 'exec_command':
        result['tool_input'] = dict(data, command=data.get('cmd', data.get('command', '')))
        # Codex has no Skill tool: it runs a skill by reading its SKILL.md. Map each own-skill read to
        # the Skill event too (bin/skill_event.py, the one definition both hosts share), so
        # hooks/intent-ledger.sh records the same stage receipt on both hosts.
        names = skill_event.invoked('exec_command', result['tool_input'])
        run_in = command_checkout(payload.get('cwd'), data.get('workdir'), result['tool_input']['command'])
        skill = dict(payload, cwd=run_in) if run_in else payload
        return [result] + [dict(skill, tool_name='Skill', tool_input={'skill': name}) for name in names]
    if tool == 'apply_patch':
        patch = data.get('command', data.get('patch', '')) if isinstance(data, dict) else data
        paths = re.findall(r'^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$', patch, re.M)
        if not paths:
            raise ValueError('Cannot identify apply_patch targets for the shared edit guards')
        return [dict(result, tool_name='Edit', tool_input={'file_path': str(
            (Path(payload.get('cwd') or os.getcwd()) / path).resolve())}) for path in paths]
    return [result]


def stop_diagnostic(payload, finding):
    """Adapter failures are local guidance, never another reason to refuse Stop."""
    try:
        import obligations
        obligations.queue_context(obligations._root(payload.get('cwd')), str(payload.get('session_id') or ''),
                                  'native-adapter', [finding])
    except (OSError, ValueError, ImportError):
        pass


def intake_hooks(payload):
    cwd = Path(payload.get('cwd') or os.getcwd())
    rules = read_json(ROOT / 'settings.json').get('hooks', {}).get('UserPromptSubmit', [])
    contexts = []
    event = 'UserPromptSubmit'
    # Claude runs matching intake hooks concurrently. Keep the native adapter
    # on the same bounded advisory path; a timeout must not reject the input.
    commands = [handler for group in rules for handler in group.get('hooks', [])
                if handler.get('type') == 'command']

    def intake(handler):
        try:
            completed = subprocess.run(handler['command'], shell=True, executable='/bin/bash',
                input=json.dumps(payload), text=True, capture_output=True, cwd=cwd,
                timeout=min(1.8, handler.get('timeout', 30)), start_new_session=True)
            if completed.returncode or not completed.stdout.strip():
                return ''
            try:
                output = json.loads(completed.stdout)
            except json.JSONDecodeError:
                return completed.stdout.strip()
            return output.get('hookSpecificOutput', {}).get('additionalContext', '')
        except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
            return ''

    if commands:
        contexts.extend(value for handler in commands if (value := intake(handler)))
    if contexts:
        return {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': '\n\n'.join(contexts)}}, 0
    return {}, 0


AFTER_BASH = '$HOME/.agents/hooks/bash-after.sh'
IN_PROCESS = ('$HOME/.agents/bin/obligations.py hook', '$HOME/.agents/bin/quota_resume.py hook')


def with_in_process(handlers):
    """The one hook after a Bash call, preceded by the two of its checks that hook() below runs itself, once per native
    call; AGENT_BASH_AFTER_DONE tells hooks/bash-after.sh to leave them out."""
    out = []
    for handler in handlers:
        if handler.get('command') == AFTER_BASH:
            out += [h for h in read_json(ROOT / 'contracts/bash_after.json')['handlers'] if h['command'] in IN_PROCESS]
        out.append(handler)
    return out


def hook(event, payload):
    import quota_resume
    credit = quota_resume.credit_answer(event, payload)
    if event == 'UserPromptSubmit':
        taken = intake_hooks(payload)   # his words are written down before a full plan holds them back
        return (credit, 0) if credit else taken
    cwd = Path(payload.get('cwd') or os.getcwd())
    manifest_path, _, boundary = project(cwd)
    expected = subscription_home()
    active = Path(os.environ.get('CODEX_HOME', str(Path.home() / '.codex'))).expanduser()
    launch_manifest = os.environ.get('AGENT_CODEX_MANIFEST')
    if (active.resolve() != expected.resolve() or
            os.environ.get('AGENT_CODEX_BOUNDARY', boundary) != boundary or
            (launch_manifest is not None and launch_manifest != str(manifest_path or ''))):
        message = 'Codex project/profile mismatch. Restart through ~/.agents/bin/codex-launch.py in this workspace.'
        if event == 'PreToolUse':
            return {'hookSpecificOutput': {'hookEventName': event, 'permissionDecision': 'deny',
                                           'permissionDecisionReason': message}}, 0
        if event == 'Stop':
            stop_diagnostic(payload, message)
            return {}, 0
        return {'continue': False, 'stopReason': message}, 0
    if credit and event != 'PostToolUse':
        return credit, 0
    contexts = [context(cwd)] if event == 'SessionStart' else [credit['hookSpecificOutput']['additionalContext']] if credit else []
    rules = read_json(ROOT / 'settings.json').get('hooks', {}).get(event, [])
    # The entrypoint event is authoritative; inconsistent payloads still reach their ordinary
    # guards but cannot turn a pre-hook or another event into a successful skill read.
    adapted_events = adapted_payloads(payload)
    if payload.get('hook_event_name', event) != event and payload.get('tool_name') in ('Bash', 'exec_command'):
        adapted_events = [adapted for adapted in adapted_events if adapted.get('tool_name') != 'Skill']
    if event == 'PostToolUse':  # a landed config change reaches a Codex session mid-turn too, once
        import rules_reread
        seen = next((a for a in adapted_events if a.get('tool_name') == 'Skill'), payload)
        changed = rules_reread.event(dict(seen, hook_event_name=event, agent_host='codex'))
        if changed:
            contexts.append(changed)
    quota_checked = False
    attention_checked = False
    for adapted in adapted_events:
        for group in rules:
            matcher = group.get('matcher', '*')
            if event == 'SessionStart' and matcher not in ('', '*'):
                if not re.search(matcher, payload.get('source', 'startup')):
                    continue
            if event in ('PreToolUse', 'PostToolUse', 'PermissionRequest') and matcher not in ('', '*'):
                if not re.search(matcher, adapted.get('tool_name', '')):
                    continue
            for handler in with_in_process(group.get('hooks', [])):
                if handler.get('type') != 'command':
                    raise ValueError('Only command hooks are supported by the shared Codex adapter')
                command = handler['command']
                if command == '$HOME/.agents/bin/agent_runtime.py policy-hook':
                    continue  # Native context above already supplies policy and the worker page once.
                # Claude's readiness cache and transcript analyzers describe Claude sessions only.
                # Native context above replaces its connector precheck. SessionEnd analyzers are
                # skipped until they accept Codex transcripts; never fabricate cross-host metrics.
                if 'session-connectors.sh' in command or (event == 'SessionEnd' and
                        'retro-trigger-log.sh' in command):
                    continue
                if event == 'PostToolUse' and command == '$HOME/.agents/bin/obligations.py hook':
                    # A native call may yield both Bash and Skill aliases. One advisory
                    # may supply context; a refresh failure never changes sibling decisions.
                    if not attention_checked:
                        attention_checked = True
                        try:
                            import obligations
                            raw = obligations.hook(dict(adapted, hook_event_name=event))
                            if raw:
                                notice = json.loads(raw).get('hookSpecificOutput', {}).get('additionalContext')
                                if isinstance(notice, str) and notice:
                                    contexts.append(notice)
                        except Exception as exc:
                            import syslog
                            syslog.syslog(syslog.LOG_DEBUG, 'Agent PostToolUse attention notice deferred: ' +
                                          type(exc).__name__)
                    continue
                if event == 'PostToolUse' and command == '$HOME/.agents/bin/quota_resume.py hook':
                    if not quota_checked:
                        quota_checked = True
                        try:
                            import quota_resume
                            notice = quota_resume.post_notice({'cwd': str(cwd), 'session_id': payload.get('session_id'),
                                                             'hook_event_name': event})
                            if notice:
                                contexts.append(notice)
                        except Exception as exc:
                            # Only this optional producer is advisory. Every sibling keeps its normal result.
                            import syslog
                            syslog.syslog(syslog.LOG_DEBUG, 'Agent PostToolUse quota notice deferred: ' + type(exc).__name__)
                    continue
                try:
                    completed = subprocess.run(command, shell=True, executable='/bin/bash',
                        input=json.dumps(adapted), text=True, capture_output=True, cwd=cwd,
                        env={**os.environ, 'AGENT_BASH_GUARDS_STRICT': '1', 'AGENT_HOOK_HOST': 'codex',
                             'AGENT_BASH_AFTER_DONE': 'bin/obligations.py bin/quota_resume.py'},
                        timeout=min(handler.get('timeout', 30), 1) if event in ('SessionEnd', 'Interrupt')
                        else handler.get('timeout', 30))
                except (OSError, subprocess.TimeoutExpired) as exc:
                    if event != 'Stop':
                        if isinstance(exc, subprocess.TimeoutExpired):
                            raise ValueError(f'{event}: {exc}') from exc
                        raise
                    stop_diagnostic(payload, 'Stop hook deferred: ' + type(exc).__name__)
                    continue
                if completed.returncode:
                    if event == 'Stop':
                        stop_diagnostic(payload, 'Stop hook deferred after local handler failure')
                        continue
                    which = completed.stderr.strip().rpartition('\n')[2][:300] if command.endswith(('/bash-guards.sh', '/bash-after.sh')) else ''
                    return {'continue': False, 'stopReason': ('Shared hook blocked or failed: ' + command + ' ' + which).strip()}, 2
                if not completed.stdout.strip():
                    continue
                try:
                    output = json.loads(completed.stdout)
                except json.JSONDecodeError:
                    contexts.append(completed.stdout.strip())
                    continue
                specific = output.get('hookSpecificOutput', {})
                if output.get('continue') is False or output.get('decision') == 'block' or specific.get('permissionDecision') in ('deny', 'ask'):
                    return output, 0
                for value in (specific.get('additionalContext'), output.get('systemMessage')):
                    if value:
                        contexts.append(value)
    if contexts:
        return {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': '\n\n'.join(contexts)}}, 0
    return {}, 0


def install(home, replace=False):
    """Link instructions without losing earlier local files. Never touch authentication stores."""
    target = ROOT / 'dotfiles/global-AGENTS.md'
    home.mkdir(parents=True, exist_ok=True)
    link = home / 'AGENTS.md'
    if link.is_symlink() and link.resolve() == target.resolve():
        return
    if link.exists() or link.is_symlink():
        if not replace:
            raise ValueError(str(link) + ' already exists; review it, then use install --replace to archive it')
        backup = home / 'AGENTS.md.before-shared-config'
        if backup.exists() or backup.is_symlink():
            raise ValueError('Backup already exists: ' + str(backup))
        link.rename(backup)
    link.symlink_to(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('context', 'doctor', 'policy'):
        sub.add_parser(action).add_argument('--cwd', default=os.getcwd())
    hooks = sub.add_parser('hook')
    hooks.add_argument('event', choices=sorted(EVENTS))
    sub.add_parser('policy-hook')
    sub.add_parser('subscriptions')
    sub.add_parser('codex-defaults')
    setup = sub.add_parser('install')
    setup.add_argument('--replace', action='store_true')
    args = parser.parse_args()
    try:
        if args.action == 'install':
            install(subscription_home(), args.replace)
        elif args.action == 'context':
            print(context(args.cwd))
        elif args.action == 'policy':
            print(policy_context(args.cwd))
        elif args.action == 'codex-defaults':
            added = codex_defaults(subscription_home() / 'config.toml')
            if added:
                print('codex config: set ' + ', '.join(added) + ' (auto mode)')
        elif args.action == 'subscriptions':
            alerts = subscription_alerts()
            if alerts:
                print('\n'.join(alerts))
        elif args.action == 'policy-hook':
            payload = json.load(sys.stdin)
            cwd = payload.get('cwd') or os.getcwd()
            event = payload.get('hook_event_name', 'SessionStart')
            contexts = [policy_context(cwd)] if project(cwd)[1].get('ignoreProjectInstructions', False) else []
            if event == 'SessionStart' and os.environ.get('AGENT_DELEGATED_WORKER') == '1':
                contexts.append(agent_setup.worker_context(os.environ, ROOT))
            if contexts:
                print(json.dumps({'hookSpecificOutput': {'hookEventName': event,
                    'additionalContext': '\n\n'.join(contexts)}}))
            else:
                print('{}')
        elif args.action == 'doctor':
            path, manifest, boundary = project(args.cwd)
            print('Registry project:', (str(path) + ' ' + manifest.get('project', '?')) if path else 'none',
                  '\nCodex home:', subscription_home())
            if manifest.get('sharedFrom'):
                print('Shared routes from:', ', '.join(manifest['sharedFrom']))
            print('Codex inference: ChatGPT subscription only; other model APIs follow rules/connectors.md')
            for conn in manifest.get('connectors', []):
                state = 'on-demand' if conn.get('enabledOnDemand') else 'manifest-driven; authentication unverified'
                print(conn['name'], conn['kind'], state, sep='\t')
        else:
            output, code = hook(args.event, json.load(sys.stdin))
            print(json.dumps(output))
            raise SystemExit(code)
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        # Never dump config values or hook subprocess output: either can carry credentials.
        print('agent config: ' + str(error), file=sys.stderr)
        raise SystemExit(2)


if __name__ == '__main__':
    main()
