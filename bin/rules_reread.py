#!/usr/bin/env python3
# mainstream: {"capability":"reread-changed-instructions","option":"anthropics/claude-code","selected":"anthropics/claude-code","adoption":{"kind":"stars","value":160287,"source":"https://github.com/anthropics/claude-code"},"maintenance":{"at":"2026-12-24","source":"https://github.com/anthropics/claude-code/releases","event":"Claude Code v2.1.358 released 2026-12-24"},"decision":{"kind":"extend"}}
"""A running agent reads a landed change of its always-loaded text once, as the changed lines. No restart.

WHY (Simon, 24 Dec: "so do we need a restart or just reading the confgi on all agents and sub agents to update
aall? also fix the config so this doesnt't happen again on updates ie out of sync"): a session reads CLAUDE.md,
rules/*.md and its role page when it starts and never again until a compaction. What a session reads fresh by
itself and what needs a restart: references/agent-hosts.md § What a running session reads fresh.

One owner, no program of its own: bin/prompt_hook.py calls event() on each prompt, bin/quota_resume.py on a
session start and after each tool call, bin/agent_runtime.py after a Codex tool call. Each session's record under
state/prompt-hooks/rules holds the hash of every file it has loaded; the texts themselves are kept by hash, so the
changed lines need no git call. A session that started before this code gets its record from the commit the
checkout held at its start. behind() feeds `machine_allocator.py status`. Every error is logged and says nothing:
this never fails a prompt, a tool or a start. No network here: catch_up() starts a child for it, at most twice an hour. Test: bin/rules_reread.test.py.

It also owns the answer to "what does this change need" (PARTS, SETTINGS): nothing, the changed lines, or a restart.
effect() answers it for a landing, needs() for one running session, by content: what the session's process started
with against what is there now. bin/session_rotate.py restarts the sessions behind() names.
"""
import fcntl
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
# difflib, datetime, shlex and atomic_file (tempfile) load only where a text changed: the unchanged path runs on
# every prompt and tool call, and together they are half of this module's import on a loaded Linux box.

ROOT = Path(__file__).resolve().parent.parent
LIMIT = 6 * 1024        # the most changed lines one notice carries
KEEP_S = 14 * 86400     # a record untouched this long is pruned
CATCH_UP_S = 1800       # an agent at work lets this machine look for a missed landing this often, plus up to 10 min by machine name
QUIET_S = 600           # an agent with no terminal status counts as idle after this long without a hook
EVENTS = ('SessionStart', 'UserPromptSubmit', 'PostToolUse')
PAGE = 'skills/sk/skills/%s/SKILL.md'
ENTRY = 'dotfiles/global-AGENTS.md'  # the file Codex loads for itself, once per run
START_PAGE = 'worker-pages/start/CLAUDE.md'  # all a worker loads of the rules where its start is short (agent_setup.short_start)
STEP_PAGE = 'worker-pages/%s.md'
STEP_LIMIT = 8 * 1024   # a step page up to here comes whole; Claude Code shows 10,000 characters of a hook's text
EDITS = ('Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'apply_patch')
STEP_SKILLS = (('merge', r'ship-(?:check-merge|merge|finish)|agent-config-sync'), ('end', r'meta-cleanup-worktrees|agent-config-self-optimize'),
               ('review', r'ship-'), ('test', r'test-'), ('plan', r'plan-|work-does-this-make-sense|work-full-detailed'))
STEP_COMMANDS = (('after-merge', r'\bgh pr merge\b'), ('merge', r'\bgh pr ready\b|config-land-check\.py|config_land_queue\.py'),
                 ('review', r'\bgh pr create\b'), ('end', r'session_learning\.py|worker-reports/'),
                 ('test', r'\b(?:jest|vitest|pytest|xcodebuild|playwright test)\b|\b(?:flutter|cargo|go|npm|pnpm|yarn|bun|deno)(?: run)? (?:test|build)\b'
                          r'|\.test\.(?:py|sh|[cm]?[jt]sx?)\b|\bunittest\b'),
                 # an edit made in the shell: a file written, changed in place or committed
                 ('build', r'(?:^|[^0-9&>=<-])>>?\s*(?!/dev/|&|/(?:private/)?tmp/)["\'$~\w./]|\bsed\s+(?:-\w+\s+)*-i|\btee\s|\bgit commit\b|\bwrite_text\('))
UI_FILE = re.compile(r'\.(?:[jt]sx|vue|svelte|astro|css|scss|sass|less|html?|hbs|ejs|erb|jinja2?|dart|swift|storyboard|xib|kt)\b')
TEXT_FILE = re.compile(r'\.(?:mdx?|txt|rst|po|arb|strings|xcstrings)\b|/(?:locales?|i18n|l10n)/')
SENTENCE = re.compile(r'''["'`>][A-Z][\w'’]*(?: [\w'’$%&,/-]+){3,}''')  # words for a person inside code
SAYS = re.compile(r'\bgh (?:pr|issue|release) (?:create|edit|comment|review)\b|\bgit commit\b'
                  r'|^mcp__(?i:.*(?:send|draft|reply|forward|post|comment|create|update|save|publish|batch))')
SERVICE = re.compile(r'connector_registry\.py|data_broker\.py|\b(?:gh|gcloud|gsutil|bq|firebase|aws|stripe|vercel|supabase|psql|twilio|wrangler|fly|heroku|sentry-cli|eas)\s+[a-z-]'
                     r'|\bcurl\b(?!.*(?:localhost|127\.0\.0\.1))|^mcp__')
STYLES = 'output-styles'  # Claude Code puts the chosen one in the system prompt at start
HELPER_KEEP_S = 2 * 86400
NO_TEXT = ('Explore', 'Plan', 'web-fetch')  # built-in helpers that load no CLAUDE.md (code.claude.com/docs/en/sub-agents)

# What a changed part means for a session that is running. This is the one table: the page (references/agent-hosts.md
# § What a running session reads fresh) keeps the sources and the measurements, not a second copy.
# The first matching row counts; a file no row knows is reported once and restarts nothing.
NOTHING, LINES, RESTART = 'nothing', 'lines', 'restart'
PARTS = (  # part, files of this repository, Claude Code, Codex
    ('always-loaded rules', r'CLAUDE\.md|rules/[^/]+\.md', LINES, LINES),
    ('worker page', r'worker-pages/.+\.md', LINES, NOTHING),  # a worker with the short start holds these in place of the rules
    ('output style', r'output-styles/[^/]+\.md', LINES, NOTHING),
    ("Codex's entry file", r'dotfiles/global-AGENTS\.md', NOTHING, LINES),
    ("Codex's base config", r'dotfiles/codex/config\.toml', NOTHING, RESTART),
    ('plugins', r'skills/[^/]+/\.claude-plugin/plugin\.json', RESTART, RESTART),
    ('role page', None, LINES, LINES),  # the files roles() names
    ('skill page', r'skills/.+', NOTHING, NOTHING),                                 # read at its next invocation
    ('trial', r'trials/.+', NOTHING, NOTHING),                                      # read when bin/config_repair.py starts it
    ('program', r'(?:bin|hooks|contracts|apps|\.githooks|\.github/workflows)/.+', NOTHING, NOTHING),   # each run is a new process
    ('page read when needed', r'(?:references|connectors)/.+|[^/]+\.md|LICENSE|identity\.example\.json|\.gitignore',
     NOTHING, NOTHING),
    ('machine setup', r'dotfiles/.+', NOTHING, NOTHING),
    ('database files', r'supabase/.+', NOTHING, NOTHING),   # config_db_setup.py setup runs them
)
SETTINGS = {  # a top-level key of settings.json: Claude Code, Codex. Codex takes only the hook EVENTS at its start.
    'hooks': (NOTHING, RESTART), 'permissions': (NOTHING, NOTHING), 'env': (NOTHING, NOTHING),
    'model': (RESTART, NOTHING), 'effortLevel': (RESTART, NOTHING), 'modelSettings': (RESTART, NOTHING),
    'outputStyle': (RESTART, NOTHING), 'enabledPlugins': (RESTART, NOTHING), 'extraKnownMarketplaces': (RESTART, NOTHING),
    'statusLine': (NOTHING, NOTHING), 'worktree': (NOTHING, NOTHING), 'cleanupPeriodDays': (NOTHING, NOTHING),
    'skipWorkflowUsageWarning': (NOTHING, NOTHING), 'agentPushNotifEnabled': (NOTHING, NOTHING),
    'skillOverrides': (NOTHING, NOTHING),   # by the general rule of code.claude.com/docs/en/settings; its page names no time for this key
}
MCP_KEY = re.compile('mcp', re.I)  # every MCP setting: both hosts connect their servers when they start
MODEL_KEYS = ('model', 'effortLevel', 'modelSettings')
LEAD = ('CONFIG CHANGED on this machine since this session loaded it (~/.agents). Only the changed lines follow: '
        '"-" was removed, "+" was added. They replace what the session holds, from now on. No restart and no '
        'reread of whole files is needed.')


def root():
    return Path(os.environ.get('AGENT_RULES_ROOT') or ROOT)


def state():
    base = os.environ.get('AGENT_PROMPT_STATE') or str(Path.home() / '.agents/state/prompt-hooks')
    return Path(base) / 'rules'


def log(error):
    try:
        path = state() / 'errors.log'
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 65536:
            path.unlink()
        with path.open('a') as stream:
            stream.write('%s %s: %s\n' % (time.strftime('%Y-%m-%dT%H:%M:%S'), type(error).__name__, str(error)[:300]))
    except OSError:
        pass


def write(path, text):
    import atomic_file
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_file.write_text(path, text, mode=0o600, encoding='utf-8')


def roles():
    """{role: its page} from the one role list (contracts/agent_roles.json)."""
    rows = json.loads((root() / 'contracts/agent_roles.json').read_text())['roles']
    return {row['role']: PAGE % row['skill'] for row in rows if row.get('skill')}


def short():
    """This session started with the worker start page in place of the full rules (bin/claude-launch.py)."""
    return os.environ.get('AGENT_WORKER_START_TEXT') == 'short'


def tracked(role, host, page_only=False, steps=()):
    """The files a session of this role and host has always loaded, plus the step pages it was given."""
    base = root()
    if page_only and host == 'claude':
        page = roles().get(role) if role else None
        return ([START_PAGE, *steps] + [STYLES + '/' + p.name for p in sorted((base / STYLES).glob('*.md'))] + ([page] if page else []))
    rels = ['CLAUDE.md'] + sorted('rules/' + name for name in os.listdir(base / 'rules') if name.endswith('.md'))
    if host == 'codex':
        rels.append(ENTRY)
    elif (base / STYLES).is_dir():
        rels += [STYLES + '/' + name for name in sorted(os.listdir(base / STYLES)) if name.endswith('.md')]
    page = roles().get(role) if role else None
    return rels + ([page] if page else [])


def stamps(rels):
    found = {}
    for rel in rels:
        try:
            info = os.stat(root() / rel)
        except OSError:
            continue
        found[rel] = [info.st_mtime_ns, info.st_size]
    return found


def keep(text):
    """Store one version of one file by its hash and return the hash."""
    digest = hashlib.sha256(text).hexdigest()
    path = state() / 'text' / digest
    if not path.exists():
        write(path, text.decode('utf-8', 'replace'))
    return digest


def current(rels):
    found = {}
    for rel in rels:
        try:
            found[rel] = keep((root() / rel).read_bytes())
        except OSError:
            continue  # a removed file is a change: it is absent here and present in what the session holds
    return found


def record_path(sid):
    return state() / (hashlib.sha256(sid.encode()).hexdigest()[:32] + '.json')


def load(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) and isinstance(value.get('files'), dict) else None
    except (OSError, ValueError):
        return None


def save(path, record):
    write(path, json.dumps(record))


def host_of(payload):
    """Claude or Codex: what the Codex adapter says (bin/agent_runtime.py), else by the transcript's name."""
    if os.environ.get('AGENT_HOOK_HOST') or payload.get('agent_host'):
        return os.environ.get('AGENT_HOOK_HOST') or payload['agent_host']
    name = os.path.basename(str(payload.get('transcript_path') or ''))
    if name:
        return 'codex' if name.startswith('rollout-') else 'claude'
    return 'codex' if os.environ.get('CODEX_THREAD_ID') else 'claude'


def skipped(payload, host):
    """Nothing is delivered to a headless Claude run or a judge: each is one short run."""
    one_run = host == 'claude' and os.environ.get('CLAUDE_CODE_ENTRYPOINT', 'cli') != 'cli'
    if one_run:  # a terminal chat loads nothing more on this path, which every prompt and tool call takes
        import typed_messages
        one_run = typed_messages.headless()
    return bool(not payload.get('agent_id') and '/subagents/' in str(payload.get('transcript_path') or '').replace(os.sep, '/')
                or one_run or os.environ.get('AGENT_ROLE') == 'judge')


def invoked(payload):
    """The role whose page this event loads right now: its slash command in the prompt, or a Skill call."""
    if payload.get('hook_event_name') == 'UserPromptSubmit':
        said = str(payload.get('prompt') or '').lstrip()
        match = re.match(r'(?:<command-(?:message|name)>[^<]*</command-message>\s*<command-name>)?/?sk:([a-z0-9-]+)', said)
    else:
        given = payload.get('tool_input') if payload.get('tool_name') == 'Skill' else None
        match = re.match(r'/?sk:([a-z0-9-]+)', str(given.get('skill') or '')) if isinstance(given, dict) else None
    if not match:
        return ''
    return next((role for role, page in roles().items() if page == PAGE % match.group(1)), '')


def marked_role(sid, record):
    """The role when no page is being loaded now."""
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        return 'worker'
    marks = Path(os.environ.get('AGENT_ROLE_STATE_DIR') or root() / 'state' / 'agent-role')
    try:  # hooks/foreground-wait-guard.py writes this mark when the Orchestrator's page loads
        mark = (marks / re.sub(r'[^A-Za-z0-9_.-]', '_', sid)).read_text().strip()
    except OSError:
        mark = ''
    return mark or os.environ.get('AGENT_ROLE') or (record or {}).get('role') or ''


def labelled_role():
    """The role label of this terminal; read once, only for a session that was running before this code."""
    terminal = os.environ.get('HC_TERMINAL_ID', '')
    if not re.fullmatch(r't[0-9a-z]+', terminal):
        return ''
    try:
        import machine_allocator  # the one gate every hc call passes (run_hc)
        out = machine_allocator.run_hc(['hc', 'get', terminal, '--json'], capture_output=True, text=True, timeout=0.5)
        return str((json.loads(out.stdout).get('labels') or {}).get('role') or '')
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return ''


def agent_pid(host):
    """The agent's own process, so a closed session is not counted."""
    if host == 'claude':
        given = os.environ.get('CLAUDE_PID', '')
        return int(given) if given.isdigit() else 0
    pid = os.getppid()
    for _ in range(5):
        try:
            out = subprocess.run(['ps', '-o', 'ppid=,comm=', '-p', str(pid)], capture_output=True, text=True, timeout=1)
            parent, _, name = out.stdout.strip().partition(' ')
            if 'codex' in os.path.basename(name.strip()):
                return pid
            pid = int(parent)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            break
    return 0


def started_at(transcript):
    """The first time stamped in a transcript: when its session loaded its text."""
    try:
        with open(transcript, 'rb') as stream:
            for _ in range(50):
                line = stream.readline(262144)
                if not line:
                    break
                found = re.search(rb'"timestamp"\s*:\s*"([0-9T:.+-]{19,32}Z?)"', line)
                if found:
                    import datetime
                    text = found.group(1).decode().replace('Z', '+00:00')
                    return datetime.datetime.fromisoformat(text).timestamp()
    except (OSError, ValueError):
        pass
    return 0


def git(*argv, given=None):
    return subprocess.run(['git', '-C', str(root()), *argv], input=given, capture_output=True, timeout=1, check=False,
                          env=dict(os.environ, LC_ALL='C'))


def held_at(when, rels):
    """What the checkout's files held at `when`, from its reflog: (files, when) or None when git cannot say."""
    import datetime
    stamp = datetime.datetime.fromtimestamp(when, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S +0000')
    try:
        found = git('rev-parse', '--verify', 'HEAD@{%s}' % stamp)
        sha = found.stdout.decode().strip()
        if found.returncode or not sha or b'only goes back' in found.stderr:
            return None  # older than the reflog: git would answer with its oldest entry, which is a guess
        listed = [] if START_PAGE in rels else git('ls-tree', '--name-only', sha, 'rules/').stdout.decode().split()
        rels = rels + [rel for rel in listed if rel.endswith('.md') and rel not in rels]
        asked = ''.join('%s:%s\n' % (sha, rel) for rel in rels).encode()
        out, files, at = git('cat-file', '--batch', given=asked).stdout, {}, 0
        for rel in rels:
            end = out.index(b'\n', at)
            head = out[at:end].split()
            at = end + 1
            if head[-1] == b'missing':
                continue
            size = int(head[-1])
            files[rel] = keep(out[at:at + size])
            at += size + 1
        return (files, when) if files else None
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def lines_of(digest):
    if not digest:
        return []
    try:
        return (state() / 'text' / digest).read_text(encoding='utf-8').splitlines()
    except OSError:
        return []


def changed(held, now):
    """[(file, its changed lines)] between what the session holds and the files now."""
    import difflib
    blocks = []
    for rel in sorted(set(held) | set(now), key=lambda r: (r.startswith('skills/'), r)):
        if held.get(rel) == now.get(rel):
            continue
        diff = list(difflib.unified_diff(lines_of(held.get(rel)), lines_of(now.get(rel)), n=0, lineterm=''))[2:]
        lines = [line[0] + ' ' + line[1:] for line in diff if line[:1] in ('+', '-')]
        if lines:
            blocks.append((rel, lines))
    return blocks


def render(blocks, path, limit):
    """The changed lines, or past the limit the files and one command that prints the lines."""
    if not blocks:
        return ''
    body = '\n'.join('== %s\n%s' % (rel, '\n'.join(lines)) for rel, lines in blocks)
    text = LEAD + '\n' + body
    if len(text.encode()) <= limit:
        return text
    write(path, body + '\n')
    names = ['== %s (+%d -%d)' % (rel, sum(line[0] == '+' for line in lines), sum(line[0] == '-' for line in lines))
             for rel, lines in blocks]
    import shlex
    how = 'Too many to show here. Print them all now, before other work, with:  cat ' + shlex.quote(str(path))
    return '\n'.join([LEAD, how, *names])


def prune():
    """Once a day: old records, then the stored texts no record names."""
    mark = state() / 'pruned'
    now = time.time()
    if mark.exists() and now - mark.stat().st_mtime < 86400:
        return
    mark.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    mark.touch()
    named = set()
    for path in list(state().glob('*.json')):
        record = load(path) or {}
        if now - path.stat().st_mtime > (HELPER_KEEP_S if record.get('helper') else KEEP_S):
            for gone in (path, path.with_suffix('.lock'), path.with_suffix('.changes')):
                gone.unlink(missing_ok=True)
        else:
            named.update(record.get('files', {}).values(), record.get('loaded', {}).values())
    for path in (state() / 'text').glob('*'):
        if path.name not in named and now - path.stat().st_mtime > 86400:
            path.unlink(missing_ok=True)


def fresh(sid, host, role, now_files, rels, cwd=''):
    return {'session': sid, 'host': host, 'role': role, 'files': now_files, 'stamps': stamps(rels),
            'since': time.time(), 'pid': agent_pid(host), 'terminal': os.environ.get('HC_TERMINAL_ID', ''),
            'worker': os.environ.get('AGENT_DELEGATED_WORKER') == '1', 'cwd': cwd,
            'home': os.environ.get('CODEX_HOME' if host == 'codex' else 'CLAUDE_CONFIG_DIR', ''),
            **({'short': True, 'steps': []} if short() else {})}


# ---------- what needs a restart ----------
def effect(files, before=None, after=None):
    """{'claude': what a landing of these files means, 'codex': ..., 'restart': {host: [part]}, 'unknown': [name]}.
    before and after are settings.json's two contents, read when it is among the files."""
    pages, found = set(roles().values()), {'claude': NOTHING, 'codex': NOTHING, 'restart': {}, 'unknown': []}

    def add(name, claude, codex):
        for host, what in (('claude', claude), ('codex', codex)):
            if (NOTHING, LINES, RESTART).index(what) > (NOTHING, LINES, RESTART).index(found[host]):
                found[host] = what
            if what == RESTART:
                found['restart'].setdefault(host, []).append(name)
    for rel in files:
        if rel == 'settings.json':
            old, new = before or {}, after or {}
            for key in sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k)):
                if key == 'hooks' and hook_events(old) == hook_events(new):
                    continue  # another matcher or command: both hosts read it at the next event
                if key in SETTINGS or MCP_KEY.search(key):
                    add('settings.json ' + key, *SETTINGS.get(key, (RESTART, RESTART)))
                else:
                    found['unknown'].append('settings.json ' + key)
            continue
        row = next((r for r in PARTS if (rel in pages if r[1] is None else re.fullmatch(r[1], rel))), None)
        if row:
            add(row[0], row[2], row[3])
        else:
            found['unknown'].append(rel)
    return found


def hook_events(settings):
    """The hook events Codex is started with (agent_runtime.native_hooks): the events, never a matcher or a command."""
    import agent_runtime
    return sorted(set(settings.get('hooks') or {}) - agent_runtime.CLAUDE_ONLY_EVENTS)


def installed_claude():
    """The Claude Code version a start gets now, '' when no link names one. bin/session_rotate.py ships this text to
    each machine: it uses only os and re."""
    # The version names a link on the way: on a Mac versions/2.1.358 itself links into an app bundle since 2.1.356.
    path = os.path.expanduser('~/.local/bin/claude')
    for _ in range(8):
        name = os.path.basename(path)
        if re.fullmatch(r'[0-9]+([.][0-9]+)+', name) or not os.path.islink(path):
            break
        path = os.path.join(os.path.dirname(path), os.readlink(path))
    return name if os.path.exists(path) and re.fullmatch(r'[0-9]+([.][0-9]+)+', name) else ''


def running_claude(pid, home=''):
    """The version the running process says it is (its own session file)."""
    try:
        base = Path(home or Path.home() / '.claude')
        return json.loads((base / 'sessions' / ('%d.json' % pid)).read_text()).get('version') or ''
    except (OSError, ValueError, AttributeError):
        return ''


def codex_build():
    """The installed Codex: its path and the version its package names."""
    import agent_runtime
    path = Path(agent_runtime.executable())
    package = next((p / 'package.json' for p in path.parents if (p / 'package.json').is_file()), None)
    return [str(path), json.loads(package.read_text()).get('version') if package else '']


def mcp_of_claude(home, cwd):
    """The MCP servers this login gives a session in this folder. Hashed by the caller, never shown."""
    held = json.loads(Path(os.path.join(home, '.claude.json') if home else Path.home() / '.claude.json').read_text())
    return [held.get('mcpServers') or {}, ((held.get('projects') or {}).get(cwd) or {}).get('mcpServers') or {}]


def mcp_of_codex(home, cwd):
    import agent_runtime
    import tomllib
    passed = [arg for arg in agent_runtime.overrides(Path(cwd or Path.home()))[0] if arg.startswith('mcp_servers.')]
    own = Path(home or Path.home() / '.codex') / 'config.toml'
    return [passed, tomllib.loads(own.read_text()).get('mcp_servers') if own.exists() else {}]


def plugins_of(home):
    rows = Path(home or Path.home() / '.claude') / 'plugins' / 'installed_plugins.json'
    held = json.loads(rows.read_text()).get('plugins') or {} if rows.exists() else {}
    own = {str(p.relative_to(root())): p.read_text() for p in sorted((root() / 'skills').glob('*/.claude-plugin/plugin.json'))}
    return [{name: [r.get('version') for r in rows] for name, rows in held.items()}, own]


def digest_of(read):
    """A short hash of what read() returns; None when it cannot be read here, which never counts as a change."""
    try:
        return hashlib.sha256(json.dumps(read(), sort_keys=True).encode()).hexdigest()[:16]
    except Exception:  # noqa: BLE001 - an unreadable part is unknown, not different
        return None


def settings_now():
    return json.loads((root() / 'settings.json').read_text())


def from_settings(host, worker, settings):
    """{part: digest} of what settings.json gives a process at its start. A worker keeps the tier it was sent with."""
    if host == 'codex':
        return {'hook events': digest_of(lambda: hook_events(settings))}
    parts = {'output style choice': digest_of(lambda: settings.get('outputStyle')),
             'plugin settings': digest_of(lambda: [settings.get('enabledPlugins'), settings.get('extraKnownMarketplaces')])}
    if not worker:
        parts['model and effort'] = digest_of(lambda: [settings.get(key) for key in MODEL_KEYS])
    return parts


def start_state(record, memo=None):
    """{part: digest} of everything only a restart renews, as a process of this record would get it now."""
    host, home, cwd = record.get('host'), record.get('home') or '', record.get('cwd') or ''
    key = (host, home, cwd, bool(record.get('worker')))
    if memo is not None and key in memo:
        return memo[key]
    try:
        parts = from_settings(host, record.get('worker'), settings_now())
    except (OSError, ValueError):
        parts = {}
    if host == 'codex':
        parts["Codex's base config"] = digest_of(lambda: (root() / 'dotfiles/codex/config.toml').read_text())
        parts['MCP servers'] = digest_of(lambda: mcp_of_codex(home, cwd))
        parts['Codex version'] = digest_of(codex_build)
    else:
        parts['MCP servers'] = digest_of(lambda: mcp_of_claude(home, cwd))
        parts['plugins'] = digest_of(lambda: plugins_of(home))
    if memo is not None:
        memo[key] = parts
    return parts


def process_started(pid):
    """When this process started, 0 when ps cannot say."""
    try:
        text = subprocess.run(['ps', '-o', 'etime=', '-p', str(pid)], capture_output=True, text=True, timeout=2).stdout.strip()
        days, _, clock = text.rpartition('-')
        seconds = int(days or 0) * 86400
        for place, part in enumerate(reversed(clock.split(':'))):
            seconds += int(part) * 60 ** place
        return time.time() - seconds
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def started_with(record):
    """start_state() of a session that ran before this code: from its process's start time and the checkout's history.
    What history cannot tell (MCP servers, plugins, the Codex build) stays None: unknown, never a restart."""
    parts = dict.fromkeys(start_state(record))
    when = process_started(record.get('pid') or 0) if record.get('pid') else 0
    held = held_at(when, ['settings.json', 'dotfiles/codex/config.toml']) if when else None
    if held:
        text = {rel: (state() / 'text' / digest).read_text() for rel, digest in held[0].items()
                if rel in ('settings.json', 'dotfiles/codex/config.toml')}
        if 'settings.json' in text:
            parts.update(from_settings(record.get('host'), record.get('worker'), json.loads(text['settings.json'])))
        if record.get('host') == 'codex':
            parts["Codex's base config"] = digest_of(lambda: text['dotfiles/codex/config.toml'])
    return parts


def numbers(text):
    return tuple(int(n) for n in re.findall(r'[0-9]+', text or ''))


def needs(record, memo=None):
    """(parts this session's process holds an older version of, parts nobody can tell, one hash of what is there now)."""
    now, held = start_state(record, memo), record.get('start') or {}
    differ = sorted(part for part, digest in now.items() if digest and held.get(part) and held[part] != digest)
    unknown = sorted(part for part, digest in now.items() if not digest or not held.get(part))
    installed = ''
    if record.get('host') != 'codex':
        running, installed = running_claude(record.get('pid') or 0, record.get('home') or ''), installed_claude()
        if running and installed and numbers(running) < numbers(installed):
            differ.append('Claude Code version')
        elif not (running and installed):
            unknown.append('Claude Code version')
    return differ, unknown, hashlib.sha256(json.dumps([now, installed], sort_keys=True).encode()).hexdigest()[:12]


def start(payload, sid, host, path, record):
    """A session start or a compaction: the session loads today's text now. A compaction keeps the system prompt
    (the output style, and Codex's own entry file) and a role page it invoked earlier, except the worker's, which
    the start hook adds again."""
    source = payload.get('source') or 'startup'
    role = marked_role(sid, record if source in ('compact', 'resume') else None)
    steps = (record or {}).get('steps', []) if source == 'resume' else []  # a compaction drops the step pages: they come again
    rels = tracked(role, host, short(), steps)
    files = current(rels)
    if record and source in ('compact', 'resume'):
        page = roles().get(role) if role else None
        held = []
        if source == 'compact':
            held = [ENTRY] if host == 'codex' else [rel for rel in rels if rel.startswith(STYLES + '/')]
        for rel in held + ([page] if role != 'worker' else []):
            if rel and rel in record['files']:
                files[rel] = record['files'][rel]
    made = fresh(sid, host, role, files, rels, str(payload.get('cwd') or ''))
    if steps and short():
        made.update(steps=steps, due=record.get('due', []))
        files.update({rel: record['files'][rel] for rel in steps if rel in record['files']})
    made['loaded'] = files  # what this process read; its helpers get the same text, later changes included
    if source in ('clear', 'compact'):  # the same process goes on: what it started with stands
        same = [record] if record and source == 'compact' else [r for r in map(load, state().glob('*.json'))
                                                                 if r and made['pid'] and r.get('pid') == made['pid']]
        older = next((r for r in same if r.get('start')), None)
        made.update({k: older[k] for k in ('start', 'cwd', 'home', 'worker')} if older else {'start': started_with(made)})
    else:
        made['start'] = start_state(made)
    if files != current(rels):
        made['stamps'] = {}  # compare again at the next event: something here is still the old version
        made['since'] = record.get('since', made['since'])
    save(path, made)
    prune()


def first_sight(payload, sid, host, path):
    """A session with no record ran before this code (or its record was pruned): what it holds is what the
    checkout held when it started; unknown, it holds today's text and hears the next change."""
    role = invoked(payload) or marked_role(sid, None) or labelled_role()
    rels = tracked(role, host, short())
    when = started_at(payload.get('transcript_path') or '')
    held = held_at(when, rels) if when else None
    made = fresh(sid, host, role, held[0] if held else current(rels), rels, str(payload.get('cwd') or ''))
    made.update(loaded=made['files'], start=started_with(made))
    if held:
        made['since'], made['stamps'] = held[1], {}
    save(path, made)
    return made


def deliver(payload, sid, host, path, record, limit):
    loading = invoked(payload)
    role = loading or marked_role(sid, record)
    rels = tracked(role, host, record.get('short'), record.get('steps', ()))
    page = roles().get(role) if role else None
    if page and (loading or page not in record['files']):
        # the page is being loaded now, or the role became known now: the session holds today's version
        record['files'].update(current([page]))
        record['stamps'].pop(page, None)
        record['role'] = role
    elif stamps(rels) == record['stamps'] and role == record.get('role'):
        if 'start' not in record:  # recorded before restarts were worked out
            record.update({k: v for k, v in fresh(sid, host, role, {}, [], str(payload.get('cwd') or '')).items()
                           if k in ('worker', 'cwd', 'home')})
            record['start'] = started_with(record)
            save(path, record)
        elif time.time() - path.stat().st_mtime > 60:
            os.utime(path)  # seen: the status count tells a working agent from a quiet one by this
        return ''
    # a page of a role the session no longer has is not compared
    held = {rel: digest for rel, digest in record['files'].items() if rel in rels or rel.startswith(('rules/', STYLES + '/'))}
    return hand_over(path, record, rels, limit, held, role=role, terminal=os.environ.get('HC_TERMINAL_ID', ''))


def to_helper(payload, sid, host, limit):
    """A subagent gets the text its parent's process loaded, also when it starts after the change (measured, see the
    page), so it is told what changed since then: once, after its first tool call and after each later landing."""
    parent = load(record_path(sid))
    if host != 'claude' or not parent or payload.get('hook_event_name') != 'PostToolUse' or payload.get('agent_type') in NO_TEXT:
        return ''
    path = record_path('%s:%s' % (sid, payload['agent_id']))
    record = load(path)
    rels = [rel for rel in tracked('', 'claude') if not rel.startswith(STYLES + '/')]
    if record and stamps(rels) == record['stamps']:
        return ''
    if not record:
        loaded = parent.get('loaded') or parent['files']
        record = {'helper': True, 'session': sid, 'stamps': {}, 'since': 0,
                  'files': {rel: digest for rel, digest in loaded.items() if rel in rels or rel.startswith('rules/')}}
    return hand_over(path, record, rels, limit, record['files'])


def hand_over(path, record, rels, limit, held, **more):
    """The changed lines between what is held and the files now, recorded as delivered; one hook at a time."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return ''  # a parallel hook of this session is delivering it
        latest = load(path)
        if latest and latest['files'] != record['files'] and latest.get('since', 0) > record.get('since', 0):
            return ''
        now_files = current(rels)
        text = render(changed(held, now_files), path.with_suffix('.changes'), limit)
        if text or held != now_files:
            record.update(files=now_files, since=time.time())
        record.update(stamps=stamps(rels), **more)
        save(path, record)
        return text


def kinds_of(where, words):
    """An edit's pages: what it touches, and whether a person will read it."""
    text, screen = TEXT_FILE.search(where), UI_FILE.search(where)
    return ['build', *([] if text and not screen else ['code']), *(['ui'] if screen else []), *(['copy'] if text or screen or SENTENCE.search(words) else [])]


def steps_of(payload):
    """The pages a tool call needs, for a worker that started without their rules; [] when the call does not say."""
    tool, given = str(payload.get('tool_name')), payload.get('tool_input')
    given = given if isinstance(given, dict) else {}
    if tool in EDITS:
        where = str(given.get('file_path'))
        return ['end'] if '/worker-reports/' in where else kinds_of(where, ' '.join(map(str, given.values())))
    if tool == 'Skill':
        return [step for step, words in STEP_SKILLS if re.search(words, str(given.get('skill') or ''))][:1]
    command = str(given.get('command') or '') if tool == 'Bash' else tool
    steps = [step for step, words in STEP_COMMANDS if re.search(words, command)]
    if 'build' in steps:
        steps = [*dict.fromkeys(['build', 'code', *kinds_of(command, command), *steps])]
    return [*steps, *(['copy'] if SAYS.search(command) else []), *(['service'] if SERVICE.search(command) else [])]


def opened(payload):
    """The step pages this call showed the agent by itself: a Read, or a `cat` that is not piped on."""
    given = payload.get('tool_input') if isinstance(payload.get('tool_input'), dict) else {}
    shown = [str(given.get('file_path') or '')] if payload.get('tool_name') == 'Read' else re.findall(
        r'(?:^|[;&\n])\s*cat\s+([^;&|\n]*)(?=$|[;&\n])', str(given.get('command') or ''))
    return re.findall(r'worker-pages/([a-z-]+)\.md', ' '.join(shown))


def step_pages(payload, path, record, room):
    """The pages this call needs, once per session and whole: what does not fit now is named now and comes with the next calls."""
    seen = [STEP_PAGE % step for step in opened(payload)]
    wanted = [rel for rel in dict.fromkeys([*seen, *(STEP_PAGE % step for step in steps_of(payload))]) if (root() / rel).is_file()]
    if not wanted and not record.get('due'):
        return ''
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = load(path) or {}
        waiting = record.get('due', [])
        new = [rel for rel in dict.fromkeys([*waiting, *wanted]) if record.get('short') and rel not in record.get('steps', [])]
        if not new:
            return ''
        parts, due = [], []
        for rel in (rel for rel in new if rel not in seen):
            text = 'STEP PAGE (%s/%s). These rules bind you from now on:\n\n%s' % (root(), rel, (root() / rel).read_text())
            size = len(text.encode()) + 2
            if size > STEP_LIMIT:
                parts.append('STEP PAGE (%s/%s), the rules of the step you just began. Read that whole file now, before your next step.' % (root(), rel))
            elif size <= room:
                parts.append(text)
                room -= size
            else:
                due.append(rel)
        given = [rel for rel in new if rel not in due]
        record.update(steps=[*record.get('steps', []), *given], due=due)
        record['files'].update(current(given))
        record['stamps'].update(stamps(given))
        save(path, record)
    late = [str(root() / rel) for rel in due if rel not in waiting]
    if late:
        parts.append('MORE STEP PAGES for what you just began come whole with your next calls; read one yourself first when your next step needs it: ' + ', '.join(late))
    return '\n\n'.join(parts)


def catch_up(spawn=subprocess.Popen, now=None):
    """Fetch and fast-forward in a child of its own when this machine has not looked for CATCH_UP_S. A landing reaches every registered
    machine within seconds; this is for one that was away then, and for a copy nobody pushes to. No agent at work, no look. True when
    a child started. bin/settings_split.py sets the same stamp, so a session start and this never look twice."""
    git_dir = root() / '.git'
    if not git_dir.is_dir():
        return False  # a worktree is nobody's live copy
    now, stamp = time.time() if now is None else now, git_dir / '.last-config-fetch'
    spread = int(hashlib.sha256(os.uname().nodename.encode()).hexdigest(), 16) % 600
    try:
        if now - stamp.stat().st_mtime < CATCH_UP_S + spread:
            return False
    except OSError:
        pass
    state().mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state().parent / 'catch-up.log').open('w') as out:
        spawn(['python3', str(root() / 'bin/settings_split.py'), 'catch-up', '--repo', str(root())], stdin=subprocess.DEVNULL,
              stdout=out, stderr=out, start_new_session=True, close_fds=True)
    return True


def event(payload, room=LIMIT):
    """The text to add to this hook event, or ''. `room` is what the host still has for context in this event."""
    try:
        name = payload.get('hook_event_name')
        sid = payload.get('session_id')
        if name not in EVENTS or not isinstance(sid, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', sid):
            return ''
        path = record_path(sid)
        record = load(path)
        host = (record or {}).get('host') or host_of(payload)  # a session keeps the host its start named
        if skipped(payload, host):
            return ''
        if payload.get('agent_id'):
            return to_helper(payload, sid, host, max(0, min(LIMIT, room)))
        if name != 'SessionStart':  # a start looks by itself (hooks/config-status.sh)
            try:
                catch_up()
            except Exception as error:  # the look never costs the notice below it
                log(error)
        if name == 'SessionStart':
            start(payload, sid, host, path, record)
            return ''
        record = record or first_sight(payload, sid, host, path)
        room = max(0, min(LIMIT, room))
        text = deliver(payload, sid, host, path, record, room)
        if name == 'PostToolUse' and record.get('short'):
            text = '\n\n'.join(filter(None, [text, step_pages(payload, path, record, STEP_LIMIT - len(text.encode()))]))
        return text
    except Exception as error:  # a config notice never costs a prompt or a tool call
        log(error)
        return ''


def version(held=None):
    """One hash of the text every session loads, to tell a checkout that lags from the home one; with `held`, of the
    text a session holds."""
    rels = tracked('', 'claude') if held is None else sorted(rel for rel in held if rel == 'CLAUDE.md' or rel.startswith(('rules/', STYLES + '/')))
    files = [(rel, hashlib.sha256((root() / rel).read_bytes()).hexdigest() if held is None else held[rel]) for rel in rels]
    return hashlib.sha256(json.dumps(files).encode()).hexdigest()[:12]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def behind():
    """This machine's live agents: {version, agents: [{terminal, role, behind, since, seen, needs, ...}]}; None on an error.
    One agent process counts once, by its newest record (a /clear gives the same process a new session)."""
    try:
        now, agents, digests, memo = time.time(), {}, {}, {}
        for path in state().glob('*.json'):
            record = load(path)
            if not record or record.get('helper'):
                continue
            seen = path.stat().st_mtime
            pid = record.get('pid') or 0
            if (pid and not alive(pid)) or (not pid and now - seen > 3600):
                continue
            key = pid or path.name
            if key in agents and agents[key]['seen'] >= seen:
                continue
            rels = tracked(record.get('role'), record.get('host'), record.get('short'), record.get('steps', ()))
            for rel in rels:
                if rel not in digests:
                    try:
                        digests[rel] = hashlib.sha256((root() / rel).read_bytes()).hexdigest()
                    except OSError:
                        digests[rel] = None
            held = record['files']
            stale = any(held.get(rel) != digests[rel] for rel in rels) or any(
                rel.startswith(('rules/', STYLES + '/')) and rel not in rels for rel in held)
            agents[key] = {'terminal': record.get('terminal') or '', 'role': record.get('role') or '',
                           'behind': stale, 'since': record.get('since') or seen, 'seen': seen,
                           'session': record.get('session') or '', 'host': record.get('host') or 'claude', 'pid': pid,
                           'holds': version(held) if record.get('host') != 'codex' else ''}
            agents[key].update(zip(('needs', 'unknown', 'want'), needs(record, memo)))
        return {'version': version(), 'agents': list(agents.values())}
    except Exception as error:
        log(error)
        return None
