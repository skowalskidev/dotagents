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
this never fails a prompt, a tool or a start. No network. Test: bin/rules_reread.test.py.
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
    """A helper loads fresh text and needs nothing: an in-process subagent, a headless Claude run, a judge."""
    return bool(payload.get('agent_id')
                or '/subagents/' in str(payload.get('transcript_path') or '').replace(os.sep, '/')
                or (host == 'claude' and os.environ.get('CLAUDE_CODE_ENTRYPOINT', '').startswith('sdk'))
                or os.environ.get('AGENT_ROLE') == 'judge')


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
        if now - path.stat().st_mtime > KEEP_S:
            for gone in (path, path.with_suffix('.lock'), path.with_suffix('.changes')):
                gone.unlink(missing_ok=True)
        else:
            named.update((load(path) or {}).get('files', {}).values())
    for path in (state() / 'text').glob('*'):
        if path.name not in named and now - path.stat().st_mtime > 86400:
            path.unlink(missing_ok=True)


def fresh(sid, host, role, now_files, rels):
    return {'session': sid, 'host': host, 'role': role, 'files': now_files, 'stamps': stamps(rels), **({'short': True, 'steps': []} if short() else {}),
            'since': time.time(), 'pid': agent_pid(host), 'terminal': os.environ.get('HC_TERMINAL_ID', '')}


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
    made = fresh(sid, host, role, files, rels)
    if steps and short():
        made.update(steps=steps, due=record.get('due', []))
        files.update({rel: record['files'][rel] for rel in steps if rel in record['files']})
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
    made = fresh(sid, host, role, held[0] if held else current(rels), rels)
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
        if time.time() - path.stat().st_mtime > 60:
            os.utime(path)  # seen: the status count tells a working agent from a quiet one by this
        return ''
    with path.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return ''  # a parallel hook of this session is delivering it
        latest = load(path)
        if latest and latest['files'] != record['files'] and latest.get('since', 0) > record.get('since', 0):
            return ''
        now_files = current(rels)
        # a page of a role the session no longer has is not compared
        held = {rel: digest for rel, digest in record['files'].items()
                if rel in rels or rel.startswith(('rules/', STYLES + '/'))}
        text = render(changed(held, now_files), path.with_suffix('.changes'), limit)
        if text or held != now_files:
            record.update(files=now_files, since=time.time())
        record.update(stamps=stamps(rels), role=role, terminal=os.environ.get('HC_TERMINAL_ID', ''))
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


def version():
    """One hash of the text every session loads, to tell a checkout that lags from the home one."""
    files = [(rel, hashlib.sha256((root() / rel).read_bytes()).hexdigest()) for rel in tracked('', 'claude')]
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
    """This machine's live agents: {version, agents: [{terminal, role, behind, since, seen}]}; None on an error.
    One agent process counts once, by its newest record (a /clear gives the same process a new session)."""
    try:
        now, agents, digests = time.time(), {}, {}
        for path in state().glob('*.json'):
            record = load(path)
            if not record:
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
                           'behind': stale, 'since': record.get('since') or seen, 'seen': seen}
        return {'version': version(), 'agents': list(agents.values())}
    except Exception as error:
        log(error)
        return None
