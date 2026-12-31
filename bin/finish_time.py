#!/usr/bin/env python3
"""When a machine would finish a piece of work: its usual wait for a heavy step plus the run time there, times the steps.

place() ranked the machines in a fixed order, servers first. In the 24 h before 24 Dec 2026 a heavy step waited 58 s
(median) for its turn on the busiest server, 12 s on the Mac and 1 s on the smallest box, so the order cost time. Now the
machine that is expected to finish first wins, on 1 to N machines. The idea is Dask's, which places a task where it starts
soonest, queue wait included (https://distributed.dask.org/en/latest/scheduling-policies.html); Dask itself runs Python
tasks inside its own workers and cannot place agent sessions.

It learns with no job of its own: local-capacity.py writes every heavy step's wait, run time and kind on the machine it ran
on, each live load reading carries this summary, and the next placement uses it.
"""
import hashlib
import json
import math
import os
import re
import statistics
import sys
import time
from pathlib import Path

RUN_S, STEPS = 120.0, 3        # before anything is measured: the fleet's median heavy step and steps per worker, 24 Dec 2026
WAIT_WINDOW_S = 2 * 3600       # a queue changes within hours; with fewer than MIN_WAITS rows the last day counts
MIN_WAITS, MIN_RUNS = 3, 5
KEEP_S = 14 * 86400
TAIL_BYTES = 600_000
SLOW, SLOW_MIN_S = 2.0, 60     # a run counts as misjudged at over twice its expected time and at least a minute late
NEAR = 1.10                    # estimates within a tenth are the same; then headroom decides
KINDS = (('simulator', r'\b(?:xcodebuild|simctl|xcrun|maestro)\b'), ('browser-test', r'\bplaywright\b'),
         ('database', r'\b(?:supabase|psql|pg_prove)\b'), ('build', r'\b(?:next build|vite build|gradlew?|tsc|run build)\b'),
         ('unit-test', r'\b(?:vitest|jest|pytest|deno test|npm (?:run )?test)\b|\.test\.(?:py|ts|tsx|mjs|js)\b'))
WORK = {'ios': 'simulator', 'web-e2e': 'browser-test'}   # place()'s kind of work -> the heavy step that dominates it


def kind_of(command):
    """The class of a heavy command. Only this word is stored, never the command."""
    text = ' '.join(str(part) for part in command)[:2000]
    return next((kind for kind, pattern in KINDS if re.search(pattern, text)), 'other')


def place_of(cwd):
    """The folder a step runs in, the same in every worktree of a repository: the shared git folder and the path below the top. Each pull
    request here gets a new worktree, so by its folder alone no step would ever reach three runs."""
    here = Path(cwd).resolve()
    for top in (here, *here.parents):
        mark = top / '.git'
        try:
            shared = mark if mark.is_dir() else (top / mark.read_text().partition(':')[2].strip()).resolve().parents[1]
        except (OSError, IndexError):
            continue
        return [str(shared), str(here.relative_to(top))]
    return [str(here), '']


def step_of(command, cwd):
    """The mark of this very command in this place, by which its own past runs are found. The command can't be read from it."""
    words = [str(part) for part in command]
    return hashlib.sha256(json.dumps([place_of(cwd), words[words[:1] == ['--']:]]).encode()).hexdigest()[:12]


# A code file "x.sqlcheck.ts" is one test; "tsconfig.typecheck.json" and whatever follows -c or -p set up a whole run.
NAMED_TEST = re.compile(r'\S+(?:\.test\.\w+|_test\.\w+|\.spec\.\w+|\.\w*check\.(?:tsx?|mjs|js|py)(?![\w.])|::\w+)')
SETTING = re.compile(r'(?<!\S)(?:-c|-p|--config|--project)(?:=|\s+)\S+')


def said_by(command, cwd):
    """The words of a command and, one level down, of the shell script it starts."""
    words = [str(w) for w in command if w != '--']
    text = ' '.join(words)
    for word in words[:4]:
        if word.endswith('.sh'):
            try:
                text += '\n' + Path(cwd, os.path.expanduser(word)).read_text(errors='replace')[:20000]
            except OSError:
                pass
    return text


# Films and picture sets show a change to a person; they prove nothing a test or a walk does not.
SHOWS = re.compile(r'\bpr-evidence\.py\s+(?:shots|video|run|compare)\b|(?:^|[\s/])(?:record|film|screenshots?)(?:-[\w-]+)?\.(?:mjs|js|ts|sh|py)\b')


def only_shows(command, cwd):
    """Whether a step makes nothing but a film or pictures: it starts a recorder and no test."""
    text = said_by(command, cwd)
    return bool(SHOWS.search(text)) and kind_of([text]) == 'other'


# "npm test" may start vitest, tsc or deno, so those stand for each other; Gradle and pytest only run where they are named.
OWN_TOOL = (r'\bgradlew?\b', r'\bpytest\b')


def on_github(command, cwd):
    """How this pull request gets these tests or this build from GitHub anyway, or '' when they stay here: no workflow runs any for
    a pull request, the step is a walk, a simulator or a database, or it names at most three test files (a diagnosis). A shell
    script counts by what it starts. The first item's tests waited 87 of
    its 252 minutes on 24 and 25 Dec 2026, beside the pull request's own run of 8. A web build there never stands for a Gradle
    build here: on 25 Dec 2026 that left Android code with no compile anywhere."""
    text = said_by(command, cwd)
    kinds = {kind for kind, pattern in KINDS if re.search(pattern, text)}
    if not kinds or kinds - {'unit-test', 'build'} or 0 < len(NAMED_TEST.findall(SETTING.sub(' ', text))) <= 3:
        return ''
    try:
        import subprocess
        top = subprocess.run(['git', '-C', str(cwd), 'rev-parse', '--show-toplevel'], capture_output=True, text=True, timeout=5, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ''
    for flow in sorted(Path(top, '.github/workflows').glob('*.y*ml')):
        said = re.sub(r'^\s*#.*$', '', flow.read_text(errors='replace'), flags=re.M)
        if any(re.search(tool, text) and not re.search(tool, said) for tool in OWN_TOOL):
            continue
        if re.search(r'^\s+pull_request:|^on:.*\bpull_request\b', said, re.M) and any(
                kind in kinds and re.search(pattern, said) for kind, pattern in KINDS):
            return (f'{flow.name} runs them for this pull request anyway, after a push and once it is no draft; `python3 ~/.agents/bin/pr-ci-wait.py '
                    '--repo <owner/name> --pr <PR> --sha <pushed head>` waits for them')
    return ''


def rows(path):
    try:
        with open(path, 'rb') as log:
            log.seek(0, os.SEEK_END)
            start = max(0, log.tell() - TAIL_BYTES)
            log.seek(start)
            lines = log.read().decode('utf-8', 'replace').splitlines()[1 if start else 0:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get('time'), (int, float)) and row.get('event') in ('result', 'deferred'):
            out.append(row)
    return out

# ---- a heavy step in a chat's own command goes through the gate (hooks/bash-guards.py asks before each command)
GATES = {'local-capacity.py', 'native-slot.sh', 'run_there.py'}
GATE = 'python3 ~/.agents/bin/local-capacity.py run --owner %s -- '
_PM = r'(?:npm|pnpm|yarn|bun)(?: (?:--prefix|-C|-w|--workspace|--filter)[ =]\S+| --?[\w-]+)* '
_BY = r'(?:(?:npx|bunx|pnpx|(?:npm|pnpm|yarn|bun) (?:exec|x|dlx)|pnpm|yarn|bun) (?:--?[\w-]* )*)?(?:\S*/)?'
HEAVY = [(kind, re.compile(r'(?:%s)(?= |$)' % pattern)) for kind, pattern in (
    ('browser-test', _BY + 'playwright test|' + _PM + r'(?:run )?\S*(?:e2e|playwright)\S*'),
    ('unit-test', _BY + r'(?:vitest|jest|pytest|pg_prove)|(?:\S*/)?python[\d.]* -m (?:pytest|unittest)|(?:\S*/)?deno (?:test|task \S*test\S*)|'
     + _PM + r'(?:run )?(?:t|\S*test\S*)|(?:\S*/)?(?:python[\d.]*|node|tsx) (?:-\S+ )*\S+\.test\.\w+'),
    ('types', _BY + r'tsc|(?:\S*/)?deno (?:check|task \S*check\S*)|' + _PM + r'(?:run )?(?:\S*(?:typecheck|types|tsc)\S*|check\S*)'),
    ('lint', _BY + r'(?:eslint|fallow)|' + _PM + r'(?:run )?\S*lint\S*'),
    ('build', _BY + r'(?:next|vite|turbo) build|(?:\S*/)?gradlew?|' + _PM + r'(?:run )?\S*build\S*'))]
LIGHT = re.compile(r' (?:--version|--help|-h|--watch\w*|--ui|--list\w*|--showConfig|--print-config|--init|list|-v$)(?= |$)|^\S+(?: \S+)? -w(?= |$)')
MAY_BE_HEAVY = re.compile(r'\b(?:vitest|jest|pytest|pg_prove|playwright|tsc|eslint|fallow|deno|gradlew?|turbo|unittest)\b|\b(?:npm|pnpm|yarn|bun|next|vite)\b|\.test\.')
FEW = 3   # named test files; so few run in seconds and would stand in the line longer than they run
BEFORE = {'then', 'do', 'else', 'elif', 'if', 'while', 'until', '!', '{', 'time', '-p', 'exec', 'command', 'builtin'}


def simple_commands(text, inside=None):
    """The simple commands of a shell text, each as [(word without its quotes, where it starts, as typed)]. ValueError for a text this
    does not read for sure, where a quote, a bracket or a here-document stays open. What stands in $(...) or `...` belongs to its word;
    the list `inside` gets the (first, last) place of each $(...) that the shell runs."""
    out, words, at, end, texts = [], [], 0, len(text), []   # texts: the ends of the here-documents that begin after this line
    def closes(i):   # the end of $( ... ) or ( ... ), from its first inner letter
        deep, first = 1, i
        while deep:
            i = quoted(i) if text[i:i + 1] in ('"', "'") else i + 2 if text[i:i + 1] == '\\' else i + 1
            if i > end:
                raise ValueError('open bracket')
            deep += {'(': 1, ')': -1}.get(text[i - 1:i], 0) if text[i - 2:i - 1] != '\\' else 0
        if inside is not None:
            inside.append((first, i - 1))
        return i
    def quoted(i):   # the place after the quote that opens at i
        mark, i = text[i], i + 1
        while i < end and text[i] != mark:
            i = closes(i + 2) if mark == '"' and text.startswith('$(', i) else i + 1 + (mark != "'" and text[i] == '\\')
        if i >= end:
            raise ValueError('open quote')
        return i + 1
    while at < end:
        letter = text[at]
        if text.startswith('\\\n', at):
            at += 2
        elif letter in ' \t\r':
            at += 1
        elif letter in ';|()\n' or letter == '&' and text[at + 1:at + 2] != '>':
            out, words, at = out + [words], [], at + 1
            while letter == '\n' and texts:
                line, _, rest = text[at:].partition('\n')
                at = min(end, at + len(line) + 1)
                if (line.lstrip('\t') if texts[0][0] else line) == texts[0][1]:
                    texts.pop(0)
                elif not rest and at >= end:
                    raise ValueError('open here-document')
        elif letter == '#':
            at = (text + '\n').index('\n', at)
        else:
            begin, value = at, ''
            while at < end and not (text[at] in ' \t\r\n;|()' or text[at] == '&' and text[at - 1] not in '<>' and text[at + 1:at + 2] != '>'):
                here = re.compile(r'<<(-?)[ \t]*(?:\'([^\'\n]+)\'|"([^"\n]+)"|\\?([\w.-]+))').match(text, at)
                if here:
                    texts.append((here[1], here[2] or here[3] or here[4]))
                    value, at = value + here[0], here.end()
                elif text.startswith('<<', at) and not text.startswith('<<<', at):
                    raise ValueError('a here-document')
                elif text[at] in '"\'`':
                    past = quoted(at)
                    value, at = value + text[at + 1:past - 1], past
                elif text.startswith('$(', at):
                    past = closes(at + 2)
                    value, at = value + text[at:past], past
                elif text.startswith('\\\n', at):
                    at += 2
                else:
                    step = 1 + (text[at] == '\\') + 2 * text.startswith('<<<', at)
                    value, at = value + text[at:at + step], at + step
            words.append((value, begin, text[begin:at]))
    if texts:
        raise ValueError('open here-document')
    return [w for w in out + [words] if w]


def heavy_steps(text, hosts=()):
    """[(where the gate's words go in, or None when it stays as typed, kind, why it stays)] for each heavy step of a shell text."""
    out, inside = [], []
    for words in simple_commands(text, inside):
        out += [(None, step[1], 'inside `...`') for _, _, typed in words if typed[:1] != "'" for body in re.findall(r'`([^`]*)`', typed)
                if MAY_BE_HEAVY.search(body) for step in heavy_steps(body, hosts)]
        while words and (words[0][0] in BEFORE or re.match(r'\w+\+?=', words[0][0])):
            words = words[1:]
        if not words or any(Path(w).name in GATES for w, _, _ in words[:6]):
            continue
        place, goes_to = words[0][1], [bool(re.fullmatch(r'(?:\d*|&)[<>]+', typed)) for _, _, typed in words]
        words = [w for i, w in enumerate(words) if not re.match(r'(?:\d*|&)[<>]', w[2]) and not (i and goes_to[i - 1])]
        while words and re.fullmatch(r'(?:\S*/)?(?:env|nohup|nice|g?timeout|caffeinate|stdbuf)', words[0][0]):
            words = words[1:]
            while words and re.fullmatch(r'-\S*|\w+=.*|[\d.]+[smhd]?', words[0][0], re.S):
                words = words[1:]
        said = [w for w, _, _ in words]
        name, inner = Path(said[0]).name if said else '', None
        if name in ('bash', 'sh', 'zsh') and len(said) > 2 and re.fullmatch(r'-\w*c', said[1]):
            inner = words[2]
        elif name == 'ssh' or name == 'hc' and 'exec' in said[:3]:
            inner = words[-1]
        if inner:
            typed, known = inner[2], name != 'ssh' or bool(set(said[1:-1]) & set(hosts))
            whole = typed[:1] in ('"', "'") and typed[-1:] == typed[:1] and len(typed) > 1 and typed[0] not in typed[1:-1] and (typed[0] == "'" or '\\' not in typed)
            body = typed[1:-1] if whole else inner[0]
            for where, kind, why in heavy_steps(body, hosts) if MAY_BE_HEAVY.search(body) else ():
                stays = why or ('' if whole and known and name != 'hc' else 'sent by hc, whose own time limit is short' if name == 'hc' else 'its quotes or its machine')
                out.append((None if stays else inner[1] + 1 + where, kind, stays))
            continue
        line = ' '.join(said)
        kind = next((kind for kind, pattern in HEAVY if pattern.match(line)), None)
        if not kind or LIGHT.search(line):
            continue
        files = [w for w in said[1:] if re.search(r'\.(?:[mc]?[jt]sx?|py)$', w) and not re.search(r'config|^-', w)]
        few = kind in ('unit-test', 'lint') and 0 < len(files) <= FEW
        out.append((None if few else place, kind, 'few files' if few else ''))
    for first, last in inside:   # the shell runs these as commands of their own, and the gate's words go to stderr, so the answer stays what it was
        body = text[first:last]
        if body[:1] == '(' or not MAY_BE_HEAVY.search(body) or any(a < first and last < b for a, b in inside):
            continue   # a sum, nothing heavy, or a part of a longer one that is read with it
        try:
            steps = heavy_steps(body, hosts)
        except ValueError:
            steps = [(None, kind_of([body]), 'a text it does not read for sure')] if kind_of([body]) != 'other' else []
        mixed = "its answer would hold the gate's words" if re.search(r'2>&1|\|&', body) else ''
        out += [(None if where is None or mixed else first + where, kind, why or mixed) for where, kind, why in steps]
    return out


def through_the_gate(text, owner, hosts=(), held=False):
    """(the same text with the gate in front of each heavy step, [(kind, why it stays)] of the steps left as typed). Every other letter stays,
    so pipes, exit codes and the permission rules see what was typed; a text that can't be read for sure stays whole. With `held` the chat has
    a slot of this machine already: the gate gives it no second one, so a step for this machine would only wait for the chat itself and stays."""
    if not MAY_BE_HEAVY.search(text):
        return text, []
    try:
        steps = heavy_steps(text, hosts)
        if held:
            here = {where for where, _, _ in heavy_steps(text)}   # with no hosts named, a step sent to another machine has no place
            steps = [(None, kind, why or 'its chat has a step running') if where in here else (where, kind, why) for where, kind, why in steps]
    except (ValueError, IndexError, RecursionError):
        kind = kind_of([text])
        return text, [] if kind == 'other' or any(gate in text for gate in GATES) else [(kind, 'a text it does not read for sure')]
    for where in sorted({s[0] for s in steps if s[0] is not None}, reverse=True):
        text = text[:where] + GATE % owner + text[where:]
    return text, [(kind, why) for where, kind, why in steps if where is None]


def waited(path, since):
    """[[kind, from, to]] of the steps that stood in this machine's line after `since`, for the machine or for those before them; a wait for the
    chat's own earlier step is no wait for room. Those that have not started yet are no record: bin/local-capacity.py adds them."""
    out = []
    for row in rows(path):
        why = row.get('wait_breakdown') or {}
        stood, until = (why.get('slot_seconds') or 0) + (why.get('host_seconds') or 0), row['time'] - (row.get('hold_seconds') or 0)
        if stood >= 5 and until > since:
            out.append([row.get('kind') or 'other', round(until - stood), round(until)])
    return out


def summary(path=None, now=None):
    """{wait_s, run_s, runs, steps, kinds: {kind: [runs, median s]}, slow: [misjudged, judged], sim_s} of this machine; {} when
    nothing is recorded. A failed step ends early, so it teaches no run time."""
    now = now or time.time()
    path = path or Path(os.environ.get('AGENT_LOCAL_CAPACITY_STATE') or Path.home() / '.agents/state/local-capacity') / 'telemetry.jsonl'
    every = [r for r in rows(path) if now - KEEP_S <= r['time'] <= now]
    waits = [r.get('wait_seconds') or 0 for r in every if r['time'] >= now - WAIT_WINDOW_S]
    if len(waits) < MIN_WAITS:
        waits = [r.get('wait_seconds') or 0 for r in every if r['time'] >= now - 86400]
    good = [r for r in every if r['event'] == 'result' and r.get('result') == 0 and (r.get('hold_seconds') or 0) > 0]
    if not every:
        return {}
    kinds, owners = {}, {}
    for r in good:
        kinds.setdefault(r.get('kind') or 'other', []).append(r['hold_seconds'])
        owners[r.get('owner')] = owners.get(r.get('owner'), 0) + 1
    judged = [r for r in good if r.get('expected_seconds') and r['time'] >= now - 86400]
    out = {'sim_s': simulator_rest_s(Path(path).parent, statistics.median(kinds.get('simulator') or [RUN_S]), now),
           'wait_s': round(statistics.median(waits), 1) if waits else 0.0,
           'kinds': {k: [len(v), round(statistics.median(v), 1)] for k, v in kinds.items()},
           'slow': [sum(late(r['expected_seconds'], r['hold_seconds']) for r in judged), len(judged)]}
    day = [r for r in every if r['event'] == 'result' and r['time'] >= now - 86400]
    if any(r.get('place') is not None for r in day):  # the first items (machine_allocator.item_place): waited, used, all seconds
        out['first'] = [round(sum(r.get('wait_seconds') or 0 for r in day if r.get('place') == 0)),
                        round(sum(r.get('hold_seconds') or 0 for r in day if r.get('place') is not None)),
                        round(sum(r.get('hold_seconds') or 0 for r in day))]
    out['day'] = [sum(bool(r.get(k)) for r in day) for k in ('here', 'long')]  # tests kept off GitHub, steps over an hour
    if good:
        out.update(run_s=round(statistics.median(r['hold_seconds'] for r in good), 1), runs=len(good),
                   steps=statistics.median(owners.values()))
    return out


def simulator_rest_s(folder, usual, now):
    """How long the simulator there is still taken, 0 when nobody has it. One that runs longer than usual goes on for about as long as it ran."""
    since = []
    for path in (folder / 'claims.json', *folder.glob('lease*.json')):
        try:
            said = json.loads(path.read_text() or '{}') or {}
            if said and path.name == 'claims.json':
                since.append(path.stat().st_mtime)
            elif said.get('simulator'):
                since.append(said['created'])
        except (OSError, ValueError, KeyError, AttributeError):
            continue
    ran = max(0, now - min(since)) if since else 0
    return round(max(usual - ran if ran < usual else ran, 60)) if since else 0


def expected_run(command, path=None, now=None):
    """What this machine's own past says about a command's run time, or None with too few runs of its kind."""
    runs, median = summary(path, now).get('kinds', {}).get(kind_of(command), (0, None))
    return median if runs >= MIN_RUNS else None


# What a step takes before three runs of its very command are measured, in GiB of memory and busy cores: a web build 2.0, unit tests 1.1, a
# whole test matrix with its database 4.4 (11 Dec 2026). A simulator's programs are no children of its step, so its line is the least: one
# round took available memory from 7.1 to 4.5 GiB and about 2 cores for 3.5 minutes (31 Dec 2026). The sum of their rss, 28.9 GiB there,
# counts what they share many times.
FIRST_NEED = {'simulator': (2.6, 2.0), 'database': (4.5, 1.0), 'other': (2.5, 2.0)}


def need(kind, path, step=None, now=None):
    """(GiB, cores) to keep free for a step: what nine in ten of the measured runs of this very command (`step`) here stayed under. Other
    commands say nothing about it: on 31 Dec 2026 three waits of at most 0.16 GiB had set it for every step of no known kind. On Linux a run
    counts only when it says how often it was read (`samples`): for some hours of that day the reading failed there, and the records don't say so."""
    first, now = FIRST_NEED.get(kind, FIRST_NEED['other']), now or time.time()
    runs = [(r['gib'], r['cores']) for r in rows(path) if step and r.get('step') == step and r.get('gib') and r.get('result') == 0 and now - KEEP_S <= r['time']
            and ('samples' in r or sys.platform == 'darwin')]
    if len(runs) < MIN_STEPS or kind == 'simulator':
        runs.append(first)
    return tuple(sorted(column)[math.ceil(.9 * len(column)) - 1] for column in zip(*runs))


def late(expected, actual):
    return actual > SLOW * expected and actual - expected >= SLOW_MIN_S


def crowding(cores, used_cores):
    """How much longer one more busy core's worth of work takes there: 1 while the cores are not all used."""
    return max(1.0, (used_cores + 1) / max(1, cores))


def estimate(machines, work='general', size=None):
    """{name: {finish_s, wait_s, run_s, basis}}. `machines` is {name: dict(heavy=summary, single=speed or None, cores,
    used_cores, steal=0..1)}. The run time of the kind measured on the machine replaces the model as its runs add up."""
    heavy = {name: m.get('heavy') or {} for name, m in machines.items()}
    known = [(h['runs'], h['run_s']) for h in heavy.values() if h.get('runs')]
    fleet = sum(n * s for n, s in known) / sum(n for n, _ in known) if known else RUN_S
    steps = statistics.median(h['steps'] for h in heavy.values() if h.get('steps')) if known else STEPS
    steps = max(1.0, steps) * {'small': 0.5, 'big': 2}.get(size, 1)
    speeds = [m['single'] for m in machines.values() if m.get('single')] or [1]
    usual, least = statistics.median(speeds), min(speeds)  # one that is not measured counts as the slowest
    kind, out = WORK.get(work), {}
    alike = [h['kinds'][kind] for h in heavy.values() if kind in h.get('kinds', {})] if kind else []
    base = sum(n * s for n, s in alike) / sum(n for n, _ in alike) if alike else fleet
    for name, m in machines.items():
        run = base * usual / (m.get('single') or least) / max(0.1, 1 - (m.get('steal') or 0))
        basis = 'model'
        runs, median = heavy[name].get('kinds', {}).get(kind, (0, None)) if kind else (0, None)
        if runs >= MIN_RUNS:
            share = runs / (runs + MIN_RUNS)
            run, basis = share * median + (1 - share) * run, 'measured'
        run *= crowding(m.get('cores') or 1, m.get('used_cores') or 0)
        wait = heavy[name].get('wait_s') or 0.0
        taken = heavy[name].get('sim_s') or 0 if kind == 'simulator' else 0  # stood out once, by high work too: no lower step is stopped for it
        out[name] = dict(finish_s=round(steps * (wait + run) + taken), wait_s=round(wait, 1), run_s=round(run, 1), basis=basis)
    return out


# ---------- a priority order: a time from measured steps ----------
# 25 Dec 2026: "live around 13:00" for work whose tests take 8 minutes and whose deploy takes 3 to 7. Nobody had added the
# steps up, extra evidence stood among the conditions, and steps that need nothing from each other ran one after another.
FAR = 2.0                      # a promise past twice the measured sum names the step that holds it
PROMISE_SLACK_S = 15 * 60      # a time this close to the worked-out one is the same promise
PROMISE_KEPT_S = 6 * 3600
MIN_STEPS = 3                  # fewer past runs than this say nothing about a step
PRIORITY = re.compile(r"\bprio(?:rit(?:y|i[sz]e\w*))?\b|\b(?:above|before) (?:all|every)(?:thing)?(?: else)?\b|\b(?:come|goe|put)s?\b[^.?!\n]{0,40}\bfirst\b"
                      r"|\bshould(?:n['\u2019]?t| not) take (?:that|so|this) long\b|\basap\b|\burgent(?:ly)?\b", re.I)


def step_log():
    return Path(os.environ.get('AGENT_STEP_TIMES') or Path.home() / '.agents/state/step-times.jsonl')


def note_step(step, key, seconds, now=None):
    """One finished step of a pull request ('ci', 'deploy'), once per key. A failed write never costs the caller anything."""
    try:
        path = step_log()
        if not 0 < seconds < 86400 or any(r.get('key') == key and r.get('step') == step for r in step_rows(path)):
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as log:
            log.write(json.dumps({'time': now or time.time(), 'step': step, 'key': key, 'seconds': round(seconds)}) + '\n')
        return True
    except (OSError, TypeError, ValueError):
        return False


def note_promise(pr, due, total, held='', now=None):
    """The time about to be promised for a pull request, with its measured sum. True when it is the second time in a row that it
    moved to later: then the lead agent looks at the item itself instead of passing on a third guess."""
    now, before = now or time.time(), [r for r in step_rows() if r.get('step') == 'promise' and r.get('key') == str(pr)]
    row = {'time': now, 'step': 'promise', 'key': str(pr), 'seconds': round(due - now), 'sum': round(total), 'due': due, 'held': held[:200]}
    try:
        step_log().parent.mkdir(parents=True, exist_ok=True)
        with open(step_log(), 'a') as log:
            log.write(json.dumps(row) + '\n')
    except OSError:
        pass
    dues = [r['due'] for r in before if now - (r.get('time') or 0) <= 2 * 86400][-2:] + [due]
    return len(dues) == 3 and all(b - a > PROMISE_SLACK_S for a, b in zip(dues, dues[1:]))


def promised(pr, due, now=None):
    """Was this time worked out from steps within the last hours (note_promise)?"""
    now = now or time.time()
    return any(r.get('step') == 'promise' and r.get('key') == str(pr) and now - (r.get('time') or 0) <= PROMISE_KEPT_S
               and abs(r.get('due', 0) - due) <= PROMISE_SLACK_S for r in step_rows())


def far_promises(since, now=None):
    """(promises past twice their sum, all promises) since then."""
    rows = [r for r in step_rows() if r.get('step') == 'promise' and since <= (r.get('time') or 0) <= (now or time.time())]
    return sum(r['seconds'] > FAR * max(1, r.get('sum') or 0) for r in rows), len(rows)


def step_rows(path=None):
    try:
        lines = Path(path or step_log()).read_text().splitlines()[-2000:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get('seconds'), (int, float)):
            out.append(row)
    return out


def step_times(now=None):
    """{step: (runs, median seconds)} of the last 14 days: CI and deploys of pull requests, and this machine's heavy steps."""
    now, found = now or time.time(), {}
    for r in step_rows():
        if now - KEEP_S <= (r.get('time') or 0) <= now and r['step'] != 'promise':
            found.setdefault(r['step'], []).append(r['seconds'])
    out = {k: (len(v), statistics.median(v)) for k, v in found.items()}
    out.update({k: tuple(v) for k, v in summary(now=now).get('kinds', {}).items() if k != 'other' and k not in out})
    return {k: v for k, v in out.items() if v[0] >= MIN_STEPS}


def timetable(stages, now=None, times=None):
    """(lines, total seconds, steps without a time). `stages` run one after another; the steps joined by + in one run at
    the same time, so the longest counts. `name=20` gives minutes for a step nothing has measured: a guess, and said so."""
    times, lines, total, unknown = step_times(now) if times is None else times, [], 0, []
    for stage in stages:
        longest = 0
        for part in stage.split('+'):
            name, _, minutes = part.partition('=')
            if minutes:
                seconds, basis = float(minutes) * 60, 'guess'
            elif name in times:
                seconds, basis = times[name][1], 'measured, %d runs' % times[name][0]
            else:
                unknown.append(name)
                continue
            longest = max(longest, seconds)
            lines.append('%s: %d min (%s)' % (name, max(1, round(seconds / 60)), basis))
        total += longest
    return lines, total, unknown


def priority_line(prompt, times=None):
    """What the agent reads beside a priority order he typed; '' for any other prompt."""
    if not PRIORITY.search(prompt or ''):
        return ''
    times = step_times() if times is None else times
    known = ', '.join('%s %d min' % (k, max(1, round(v[1] / 60))) for k, v in sorted(times.items())) or 'nothing yet'
    return ('PRIORITY ORDER: if it names what goes first, write it now: `python3 ~/.agents/bin/work_queue.py order <PR> ... --reason "<his words>"`; every '
            'machine then lets it go before lower work. Give him a time from added-up steps: `python3 ~/.agents/bin/finish_time.py timetable '
            'ci+review=20 deploy --pr <PR> --at HH:MM` (+ joins steps that run at the same time). Measured: ' + known + '. Only what the landing gate asks at its tier holds the merge; '
            'every other proof runs beside it or after. A time past twice the sum names the step that holds it.')


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd')
    t = sub.add_parser('timetable', help='the measured time of the steps a promise rests on')
    t.add_argument('stages', nargs='+', help='in order; join steps that run at the same time with +; name=20 for a guess in minutes')
    t.add_argument('--at', help='the time you want to promise, HH:MM on this machine')
    t.add_argument('--pr', help='the pull request the promise is about')
    t.add_argument('--held-by', default='', help='the step that holds it, when the promise is past twice the sum')
    a = ap.parse_args(argv)
    if a.cmd != 'timetable':
        print(json.dumps(summary()))
        return 0
    now = time.time()
    lines, total, unknown = timetable(a.stages, now)
    print('\n'.join(lines))
    if unknown:
        print('no measured time for: ' + ', '.join(unknown) + '. Give a guess in minutes, such as %s=20' % unknown[0])
        return 2
    print('sum: %d min, so about %s' % (round(total / 60), time.strftime('%H:%M %Z', time.localtime(now + total))))
    if a.at:
        hour, minute = (int(x) for x in a.at.split(':'))
        day = time.localtime(now)
        due = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, hour, minute, 0, 0, 0, -1))
        due += 86400 if due < now else 0
        if due - now > FAR * total and not a.held_by.strip():
            print('%s is %.1f times the sum: name the step that holds it (--held-by "<step>: <why>"), or promise earlier' % (a.at, (due - now) / max(1, total)))
            return 1
        if a.held_by.strip():
            print('held by ' + a.held_by.strip())
        if a.pr and note_promise(a.pr.lstrip('#'), due, total, a.held_by.strip(), now):
            print('SLIPPED TWICE: look at #%s yourself now: which step holds it, which condition no named risk needs, what can run at the '
                  'same time or on another machine' % a.pr.lstrip('#'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
