#!/usr/bin/env python3
"""One plan file per session: its state block, its standing orders and its handover. It builds no page (Simon, 25 Dec 2026: "remove all of the gooey and all of the apps")."""
import argparse
import copy
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import url2pathname

BLOCK = re.compile(r'^```dashboard-state\n(.*?)\n```\s*$', re.M | re.S)
STATES = {'todo', 'doing', 'blocked', 'review', 'done'}


def _priorities():
    """The priority model lives in bin/machine_allocator.py (PRIORITIES); read it, never copy it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('_machine_allocator', Path(__file__).with_name('machine_allocator.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.PRIORITIES


PRIORITIES = _priorities()
RECORD_HEADINGS = (
    ('standing orders', 'Standing orders'),
    ('goal & user journey', 'User journey'),
    ('system journey', 'System journey'),
    ('tasks', 'Tasks'),
    ('decisions & rationale', 'Decisions'),
    ('risks & assumptions', 'Risks'),
    ('sources', 'Sources'),
    ('execution notes', 'Execution notes'),
    ('out of scope', 'Out of scope'),
    ('changelog', 'Changelog'),
)


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def require_one_of(value, allowed, message):
    """Enum check whose error names the valid values, so a caller fixes it in one step."""
    require(value in allowed, f"{message} {value!r}; expected one of: {', '.join(sorted(allowed))}")


def valid_preview_url(value):
    if not isinstance(value, str) or not re.match(r'^https?://', value, re.I):
        return False
    if re.search(r'[\s\\\x00-\x1f\x7f]', value):
        return False
    try:
        parsed = urlsplit(value)
        return bool(parsed.hostname and parsed.port != 0 and parsed.username is None and parsed.password is None)
    except ValueError:
        return False


def validate(s):
    require(s.get('schemaVersion') == 1, 'Unsupported schemaVersion')
    require(isinstance(s.get('title'), str) and s['title'].strip(), 'Missing title')
    require_one_of(s.get('engine'), ('current', 'ralph'), 'Unknown engine')
    require(type(s.get('gauntlet')) is bool, 'gauntlet must be boolean')
    require_one_of(s.get('referenceMode'), ('images', 'names', 'none'), 'Unknown reference mode')
    require(isinstance(s.get('inspiration'), str), 'inspiration must be text')
    selected = s.get('optionsConfirmedAt')
    if selected is not None:
        require(isinstance(selected, str) and dt.datetime.fromisoformat(selected).tzinfo is not None,
                'Run options need a timezone-aware confirmation timestamp')
        require(s['referenceMode'] != 'names' or s['inspiration'].strip(), 'Name the selected platforms')
    if s.get('phase') in ('running', 'complete') and (s['gauntlet'] or s['engine'] == 'ralph'):
        require(selected is not None, 'Select run options before starting work')
    require_one_of(s.get('phase'), ('planning', 'running', 'paused', 'blocked', 'complete'), 'Unknown phase')
    require(type(s.get('revision')) is int and s['revision'] >= 1, 'Invalid revision')
    require(type(s.get('iteration')) is int and s['iteration'] >= 0, 'Invalid iteration')
    require(type(s.get('maxIterations')) is int and s['maxIterations'] > 0, 'Invalid maxIterations')
    require(isinstance(s.get('updatedAt'), str), 'Missing updatedAt')
    require(dt.datetime.fromisoformat(s['updatedAt']).tzinfo is not None, 'Timestamp needs timezone')
    handoff = s.get('handoff')
    if handoff is not None:
        require(isinstance(handoff, dict), 'handoff must be an object')
        require(isinstance(handoff.get('plan'), str) and handoff['plan'].strip(), 'handoff needs a plan path')
        require(type(handoff.get('hop')) is int and handoff['hop'] >= 1, 'handoff needs a positive hop count')
    sections = s.get('sections')
    require(isinstance(sections, list) and len(sections) > 0, 'At least one section required')
    ids = set()
    for section in sections:
        require(isinstance(section, dict) and isinstance(section.get('id'), str) and section['id'] not in ids,
                'Duplicate/missing section id')
        ids.add(section['id'])
        try:
            validate_section(s, section)
        except (ValueError, KeyError, TypeError) as exc:
            # Name the section so a hand-edited block is fixed in one step, not by bisecting the JSON.
            raise ValueError(f"Section {section['id']!r}: {exc}; a new section with every required "
                             "field comes from `workflow-dashboard.py add-section`") from None
    if s['phase'] == 'complete':
        require(all(x['status'] == 'done' for x in sections), 'Complete requires every section done')
    return s


def validate_section(s, section):
    require(isinstance(section.get('title'), str), 'Missing section title')
    if section.get('previewUrl') is not None:
        require(valid_preview_url(section['previewUrl']),
                'previewUrl must be an absolute HTTP(S) URL without credentials or whitespace')
    require_one_of(section.get('status'), STATES, 'Unknown section status')
    if section.get('priority') is not None:  # read by `obligations.py status`, the default progress check
        require_one_of(section['priority'], PRIORITIES, 'Unknown section priority')
    if section.get('owner') is not None:
        require(isinstance(section['owner'], str), 'owner must be text (a Herdr address, space or session)')
    require(type(section.get('artifactRevision')) is int and section['artifactRevision'] > 0, 'Invalid artifact revision')
    checks = section.get('criteria')
    require(isinstance(checks, list) and checks, 'Each section needs criteria')
    check_ids = set()
    for c in checks:
        require(isinstance(c.get('id'), str) and c['id'] not in check_ids, 'Duplicate/missing criterion id')
        check_ids.add(c['id'])
        require(isinstance(c.get('text'), str) and c['text'].strip(), 'Missing criterion text')
        require(type(c.get('passed')) is bool, 'passed must be boolean')
        require(not c['passed'] or (isinstance(c.get('evidence'), str) and c['evidence'].strip()), 'Passed criterion needs evidence')
    analysis = section['id'] == 'after-run-analysis'
    if analysis:
        require([c['id'] for c in checks] == ['after-run-analysis-1'] and
                checks[0]['text'] == after_run_section()['criteria'][0]['text'] and
                not any(section.get(key) for key in ('before', 'target', 'current', 'previewUrl')),
                'After-run analysis is reserved for the supervisor report lifecycle')
    judge = section.get('judge', {})
    require_one_of(judge.get('verdict', 'pending'), ('pending', 'pass', 'fail', 'blocked'), 'Invalid judge verdict')
    if judge.get('verdict') == 'pass':
        require(judge.get('agentId') and judge.get('builderId') and judge['agentId'] != judge['builderId'], 'Judge must be independent')
        require(judge.get('artifactRevision') == section['artifactRevision'], 'Judge evidence is stale')
        require(judge.get('evidence') and judge.get('reference'), 'Judge pass needs evidence and named reference')
        target = section.get('target') or {}
        if target.get('origin') == 'generated':
            approval = target.get('approval') or {}
            require(approval.get('by') == 'user' and approval.get('evidence') and
                    type(target.get('targetRevision')) is int and
                    approval.get('targetRevision') == target['targetRevision'],
                    'Generated target needs explicit approval of its current revision')
    if section['status'] == 'done':
        require(all(c['passed'] for c in checks), 'Done requires every criterion')
        require(analysis or not s['gauntlet'] or judge.get('verdict') == 'pass', 'Done requires judge pass')
    if section['status'] == 'blocked':
        require(section.get('next'), 'Blocked needs next action')
    for key in ('before', 'target', 'current'):
        asset = section.get(key)
        if asset:
            require_one_of(asset.get('kind'), ('text', 'image', 'html'), 'Unknown asset kind')
            require(asset.get('label'), 'Asset needs a name')
            if asset['kind'] != 'text':
                require(asset.get('path') and asset.get('source'), 'Captured asset needs path and provenance')
    if section['status'] == 'review':
        require((section.get('target') or {}).get('kind') in ('html', 'image'),
                'A review section needs its proposal embedded as the target asset (kind html or image)')
    links = section.get('links')
    if links is not None:
        require(isinstance(links, list), 'Link needs a label and a path')
        for link in links:
            require(isinstance(link, dict) and isinstance(link.get('label'), str) and link['label'].strip() and
                    isinstance(link.get('path'), str) and link['path'].strip(),
                    'Link needs a label and a path')


REPAIR_HINT = ('repair it with `workflow-dashboard.py update <plan> --input <corrected-state.json> '
               '--expect-revision <on-disk revision>`; update validates the new state, not the broken one')


def read_raw_plan(path):
    content = Path(path).read_text()
    matches = list(BLOCK.finditer(content))
    require(len(matches) == 1, 'Plan needs exactly one dashboard-state fenced block')
    raw = json.loads(matches[0].group(1))
    require(isinstance(raw, dict), 'dashboard-state must be a JSON object')
    return content, matches[0], raw


def read_plan(path):
    content, match, raw = read_raw_plan(path)
    try:
        return content, match, validate(migrate_state(raw)[0])
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f'{exc}. On-disk plan is invalid; {REPAIR_HINT}') from None


def atomic_write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name)
    try:
        with os.fdopen(fd, 'w') as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def session_root(root):
    """The session's anchored root when this runs in a session shell (CLAUDE_CODE_SESSION_ID set), so
    `init --root .` or `link` from a nested worktree reuses the session's one plan instead of opening
    a second. bin/session-root.sh owns the rule; `root` unchanged outside a session."""
    sid = os.environ.get('CLAUDE_CODE_SESSION_ID', '')
    script = Path(__file__).with_name('session-root.sh')
    if not sid or not script.is_file():
        return root
    try:
        found = subprocess.run(['bash', str(script), sid, str(Path(root).resolve())],
                               capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return root
    return Path(found) if found and Path(found).is_dir() else root


def workspace_root(root):
    import decision_ledger
    return decision_ledger.checkout_of(root)


MISSING_BLOCK_HINT = ('restore its trailing `## Dashboard state` section with the ```dashboard-state JSON '
                      'block from the previous version of the file, then '
                      ' change state only with `workflow-dashboard.py update`; never `init` '
                      'a second plan beside it')


def lost_block_reason(path, content):
    """Why a *-plan.md without a parseable block is still a dashboard plan, or None for an unrelated file."""
    if 'dashboard-state' in content or re.search(r'^## Dashboard state\s*$', content, re.M):
        return 'dashboard-state block is missing or malformed'
    if path.with_suffix(path.suffix + '.lock').exists():
        return f'no dashboard-state block, but {path.name}.lock says this tool wrote it before'
    return None


def plan_candidates(context):
    # A *-plan.md with no dashboard-state block and no dashboard trace is not a dashboard plan and is
    # skipped. A plan that lost or mangled its block (a whole-file rewrite dropped it) or whose block fails
    # to parse or validate is reported, never skipped: skipping made `link` say "not found" and let `init`
    # create a second plan beside the broken one.
    candidates, rejected = [], []
    for path in sorted(Path(context).glob('*-plan.md')):
        try:
            content = path.read_text()
            if not BLOCK.search(content):
                reason = lost_block_reason(path, content)
                if reason:
                    rejected.append(f'{path.resolve()}: {reason}; {MISSING_BLOCK_HINT}')
                continue
            state = read_plan(path)[2]
        except (ValueError, OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
            rejected.append(f'{path.resolve()}: {exc}')
            continue
        candidates.append((path.resolve(), state))
    require(not rejected, 'Dashboard plan failed validation; fix it, then retry:\n' + '\n'.join(rejected))
    return candidates


def slugify(value):
    value = re.sub(r'[^a-z0-9]+', '-', value.lower()).strip('-')[:48]
    return value or 'session-task'


def after_run_section():
    """A supervisor lifecycle item, not a built artifact requiring a second model."""
    return {
        'id': 'after-run-analysis',
        'title': 'End-of-session learning',
        'summary': "Ask for Simon's go once every task is verified; retain this item when replacing task intake.",
        'status': 'todo',
        'artifactRevision': 1,
        'next': 'On go, apply references/session-performance.md section End-of-session learning.',
        'criteria': [{
            'id': 'after-run-analysis-1',
            'text': 'Record the session learning note (done or skipped) with the published report or the unavailable evidence.',
            'passed': False,
            'evidence': '',
        }],
        'judge': {'verdict': 'pending'},
    }


# Wording an older engine wrote into the reserved item and its skeleton task line. A plan created
# before the end-of-session learning step carries it; migrate_state rewrites it to the current wording
# so the exact-text reservation check and the retain-on-update check cannot both refuse that plan.
LEGACY_AFTER_RUN_TEXTS = (
    'Publish the local performance report or record unavailable evidence and its retry action.',
)
LEGACY_AFTER_RUN_TASK_LINES = (
    '- Retain after-run-analysis after the requested work; apply references/session-performance.md.',
)
AFTER_RUN_TASK_LINE = ("- Retain after-run-analysis: the end-of-session learning on Simon's go "
                       '(references/session-performance.md).')


def migrate_state(raw):
    """Return (state, changed): a legacy after-run-analysis item rewritten to the current wording.

    Only an item whose single criterion carries a known legacy text is touched; its status, passed
    flag, evidence and judge are kept, so the migration never marks work done or undone."""
    sections = raw.get('sections') if isinstance(raw, dict) else None
    if not isinstance(sections, list):
        return raw, False
    current = after_run_section()
    state, changed = copy.deepcopy(raw), False
    for section in state['sections']:
        if not (isinstance(section, dict) and section.get('id') == 'after-run-analysis'):
            continue
        checks = section.get('criteria')
        if not (isinstance(checks, list) and len(checks) == 1 and isinstance(checks[0], dict) and
                checks[0].get('id') == 'after-run-analysis-1' and checks[0].get('text') in LEGACY_AFTER_RUN_TEXTS):
            continue
        for key in ('title', 'summary', 'next'):
            section[key] = current[key]
        checks[0]['text'] = current['criteria'][0]['text']
        changed = True
    return state, changed


def migrate_content(content):
    """The plan prose with a legacy skeleton task line replaced by the current one."""
    for line in LEGACY_AFTER_RUN_TASK_LINES:
        content = content.replace(line, AFTER_RUN_TASK_LINE)
    return content


def initial_plan(title, plan, root):
    title = re.sub(r'\s+', ' ', title).strip()[:120] or 'Session task'
    try:
        plan_path = str(plan.relative_to(root))
    except ValueError:
        plan_path = str(plan)
    state = {
        'schemaVersion': 1,
        'title': title,
        'planPath': plan_path,
        'revision': 1,
        'updatedAt': now(),
        'phase': 'planning',
        'engine': 'current',
        'gauntlet': False,
        'referenceMode': 'none',
        'inspiration': '',
        'optionsConfirmedAt': None,
        'iteration': 0,
        'maxIterations': 1,
        'sections': [{
            'id': 'task-intake',
            'title': 'Task intake',
            'summary': 'The task record exists; replace this intake section with the approved work.',
            'status': 'todo',
            'artifactRevision': 1,
            'next': 'Record the approved task, sources and acceptance criteria.',
            'criteria': [{
                'id': 'task-intake-1',
                'text': 'The approved task and its acceptance criteria are recorded.',
                'passed': False,
                'evidence': '',
            }],
            'judge': {'verdict': 'pending'},
        }, after_run_section()],
    }
    return (
        f'# {title}\n\n'
        '## Status\n\nPLANNING (intake pending)\n\n'
        '## Goal & user journey (current trajectory)\n\nPending task intake.\n\n'
        '## System journey (current trajectory)\n\nThe session will replace this skeleton with the approved task flow.\n\n'
        + standing_view(root) + '## Tasks\n\n- Record the approved scope and acceptance criteria.\n'
        + AFTER_RUN_TASK_LINE + '\n\n'
        '## Decisions & rationale\n\n- Ordinary task tracking starts with the independent judge off.\n\n'
        '## Declined options\n\n| Option | Cost of not doing it | Re-raise when |\n|---|---|---|\n| _none yet_ | | |\n\n'
        '## Risks & assumptions\n\n- This skeleton is not an approved implementation plan.\n\n'
        '## Sources\n\n- Task intake; replace with the real prompt, tickets and references.\n\n'
        '## Execution notes\n\n- Dashboard initialized before task routing.\n\n'
        '## Out of scope\n\n- Implementation before task approval.\n\n'
        '## Changelog\n\n### rev 1 · automatic intake\n\nCreated the session record skeleton.\n\n'
        '## Dashboard state\n\n'
        'Machine-owned: keep this section and its block when rewriting the plan; change it only with '
        '`workflow-dashboard.py update`.\n\n'
        '```dashboard-state\n' + json.dumps(state, indent=2) + '\n```\n'
    )


def initialize(root, title='Session task', slug='session-task'):
    root = workspace_root(root)
    context = root / '.context'
    context.mkdir(parents=True, exist_ok=True)
    lock_path = context / '.workflow-dashboard.init.lock'
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        active = [(path, state) for path, state in plan_candidates(context)
                  if state['phase'] != 'complete']
        require(len(active) <= 1, 'Multiple active dashboard plans; reconcile one before initializing:\n' +
                '\n'.join(str(path) for path, _ in active))
        if active:
            plan, state = active[0]
            legacy = migrate_state(read_raw_plan(plan)[2])[1]
            if not any(section['id'] == 'after-run-analysis' for section in state['sections']):
                state['sections'].append(after_run_section())
                legacy = True
            if legacy:
                update(plan, state, state['revision'])
            created = False
        else:
            stem = slugify(slug)
            plan = context / (stem + '-plan.md')
            suffix = 2
            while plan.exists():
                plan = context / (stem + '-' + str(suffix) + '-plan.md')
                suffix += 1
            atomic_write(plan, initial_plan(title, plan, root))
            created = True
    return plan.resolve(), created


def standing_view(root):
    import decision_ledger
    try:
        return decision_ledger.standing_section(Path(root))
    except decision_ledger.PolicyStateUnavailable as why:
        # A view only: the merge gates read the ledger themselves and still refuse on this error.
        return ('## Standing orders\n\n<!-- generated from .context/decisions.jsonl; never hand-edit -->\n\n'
                f'Not readable now ({why}); the orders still hold. `git worktree list` names a deleted folder.\n\n')


def project_standing(content,root):
    section=standing_view(root)
    content=re.sub(r'^## Standing orders[^\n]*\n[\s\S]*?(?=^## |^```dashboard-state\b|\Z)','',content,flags=re.M)
    match=re.search(r'^## Tasks\b',content,re.M)
    if match:return content[:match.start()]+section+content[match.start():]
    # A plan without the conventional Tasks heading still keeps policies near the
    # top, after its title/introduction and before the first ordinary section.
    block=re.search(r'^## |^```dashboard-state\b',content,re.M)
    at=block.start() if block else len(content)
    return content[:at]+section+content[at:]


def update(path, replacement, expected):
    path = Path(path).resolve()
    with path.with_suffix(path.suffix + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Read the on-disk block WITHOUT validating it: a hand edit that left an invalid value (e.g. a
        # run phase written as a section status) must stay repairable here. The NEW state is validated
        # in full below, so a repair can never write an invalid block.
        content, match, old = read_raw_plan(path)
        require(type(old.get('revision')) is int and old['revision'] >= 1,
                'On-disk plan has no valid revision; restore its revision number, then retry')
        require(old['revision'] == expected, 'Revision conflict; re-read plan before updating')
        require(isinstance(replacement, dict), 'dashboard-state must be a JSON object')
        old = migrate_state(old)[0]
        new = migrate_state(replacement)[0]
        new.pop('record', None)
        new['revision'] = old['revision'] + 1
        new['updatedAt'] = now()
        old_sections = [x for x in old.get('sections') or [] if isinstance(x, dict) and 'id' in x]
        if any(section['id'] == 'after-run-analysis' for section in old_sections):
            require(any(isinstance(section, dict) and section.get('id') == 'after-run-analysis'
                        for section in new.get('sections') or []),
                    'Retain after-run-analysis when replacing task intake')
        # Artifact changes invalidate a passing judge even if an agent forgets to reset it.
        previous = {x['id']: x for x in old_sections}
        sections = new.get('sections') if isinstance(new.get('sections'), list) else []
        for section in (x for x in sections if isinstance(x, dict)):
            prior = previous.get(section.get('id'))
            if prior and section.get('artifactRevision') != prior.get('artifactRevision'):
                section['judge'] = {'verdict': 'pending'}
                if section.get('status') == 'done':
                    section['status'] = 'review'
        validate(new)
        check_files(path, new, tolerate=state_file_paths(old))
        block = '```dashboard-state\n' + json.dumps(new, indent=2) + '\n```\n'
        # Block offsets index the unmigrated text, so migrate the prose on each side of the block.
        final=migrate_content(content[:match.start()])+block+migrate_content(content[match.end():])
        atomic_write(path,project_standing(final,workspace_root(path.parent)))
        return new


def new_section(section_id, title, summary, next_step, criteria=None, status='todo', priority=None, owner=None):
    """One fully-shaped section, so a caller never discovers the required fields one error at a time."""
    require(isinstance(section_id, str) and re.fullmatch(r'[a-z0-9][a-z0-9-]*', section_id),
            'Section id must be lowercase letters, digits and hyphens')
    texts = [text for text in (criteria or []) if isinstance(text, str) and text.strip()] or [summary]
    return {
        'id': section_id,
        'title': title,
        'summary': summary,
        'status': status,
        'artifactRevision': 1,
        'next': next_step,
        'criteria': [{'id': f'{section_id}-{index}', 'text': text.strip(), 'passed': False, 'evidence': ''}
                     for index, text in enumerate(texts, 1)],
        'judge': {'verdict': 'pending'},
        **({'priority': priority} if priority else {}),
        **({'owner': owner} if owner else {}),
    }


def add_section(path, section):
    """Insert one new section ahead of the reserved after-run-analysis item and bump the revision."""
    _, _, state = read_plan(path)
    require(all(existing['id'] != section['id'] for existing in state['sections']),
            f"Section id {section['id']!r} already exists; pick another id or update that section")
    sections = state['sections']
    position = next((index for index, existing in enumerate(sections) if existing['id'] == 'after-run-analysis'),
                    len(sections))
    sections.insert(position, section)
    return update(path, state, state['revision'])


def state_file_paths(state):
    """Every asset and link path a dashboard state names, relative to its plan."""
    paths = set()
    for section in (state or {}).get('sections') or []:
        if not isinstance(section, dict):
            continue
        for key in ('before', 'target', 'current'):
            asset = section.get(key)
            if isinstance(asset, dict) and asset.get('kind') != 'text' and asset.get('path'):
                paths.add(asset['path'])
        for link in section.get('links') or []:
            if isinstance(link, dict) and link.get('path'):
                paths.add(link['path'])
    return paths


def check_files(plan, state, tolerate=()):
    """Every file the plan names is there. One it already named and that was removed since (`tolerate`) blocks nothing."""
    base = Path(plan).resolve().parent
    for name in sorted(state_file_paths(state)):
        path = (base / name).resolve()
        require(path.is_relative_to(base), 'Files must stay inside the plan directory')
        require(path.is_file() or name in tolerate, 'Missing file: ' + str(path))


def current_plan(root):
    """The one active plan, its standing orders brought up to date."""
    plan = discover_plan(root)
    content, _, state = read_plan(plan)
    if project_standing(content, workspace_root(plan.parent)) != content:
        update(plan, state, state['revision'])
    return plan.resolve()


def discover_plan(root):
    root = Path(root).resolve()
    context = next((candidate / '.context' for candidate in (root, *root.parents)
                    if (candidate / '.context').is_dir()), None)
    require(context is not None, 'No .context directory found from ' + str(root))
    candidates = plan_candidates(context)
    require(candidates, 'No dashboard plan found under ' + str(context))
    active = [(path, state) for path, state in candidates if state['phase'] != 'complete']
    if len(active) == 1:
        return active[0][0]
    if not active and len(candidates) == 1:
        return candidates[0][0]
    choices = active or candidates
    raise ValueError('Multiple active dashboard plans; reconcile one before linking:\n' +
                     '\n'.join(str(path) for path, _ in choices))


def stamp_handoff(plan, note=None, by=None):
    """Stamp a same-machine resume manifest into the plan.
    Repeatable: each call bumps the hop, so a chain A->B->C regenerates from the one living
    plan and never degrades. Returns the new state."""
    plan = Path(plan).resolve()
    _, _, state = read_plan(plan)
    root = workspace_root(plan.parent)
    previous = state.get('handoff') or {}
    new = copy.deepcopy(state)
    new['handoff'] = {
        'preparedAt': now(),
        'hop': int(previous.get('hop', 0)) + 1,
        'plan': str(plan),
        'planPath': state.get('planPath', str(plan)),
        'worktree': str(root),
        'resumeSkill': '/sk:work-handoff-prepare-and-pickup',
    }
    if by:
        new['handoff']['by'] = str(by)[:120]
    if note:
        new['handoff']['note'] = str(note)[:2000]
    return update(plan, new, state['revision'])


def resolve_handoff(target):
    """The plan a pasted path or file:// link names on THIS machine: a worktree path does not cross machines. Returns (plan_path, state)."""
    target = target.strip()
    require(target, 'resolve needs a plan .md')
    require(not re.match(r'^https?://', target, re.I), 'A plan has no web address: give its .md')
    plan = Path(url2pathname(urlsplit(target).path) if target.startswith('file://') else target).expanduser().resolve()
    require(plan.is_file(), 'No plan at ' + str(plan) + ' (same machine only)')
    require(plan.suffix == '.md', 'Give a plan .md')
    return plan, read_plan(plan)[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('validate', 'state', 'update', 'add-section', 'link', 'init', 'handoff', 'resolve'))
    parser.add_argument('plan', type=Path, nargs='?')
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--title')
    parser.add_argument('--slug', default='session-task')
    parser.add_argument('--id', help='add-section: new section id (lowercase, digits, hyphens)')
    parser.add_argument('--summary', help='add-section: one-sentence summary')
    parser.add_argument('--next', help='add-section: the next action')
    parser.add_argument('--criterion', action='append', default=[], help='add-section: acceptance criterion text; repeatable')
    parser.add_argument('--status', default='todo', help='add-section: initial status (default todo)')
    parser.add_argument('--priority', choices=PRIORITIES, help='add-section: live, high, normal or low')
    parser.add_argument('--owner', help='add-section: the worker address or space carrying it')
    parser.add_argument('--input', type=Path)
    parser.add_argument('--target')
    parser.add_argument('--note')
    parser.add_argument('--by')
    parser.add_argument('--expect-revision', type=int)
    args = parser.parse_args()
    try:
        if args.command in ('init', 'link'):
            args.root = session_root(args.root)
        if args.command == 'init':
            require(args.plan is None, 'init chooses its plan path')
            plan, created = initialize(args.root, args.title or 'Session task', args.slug)
            print('DASHBOARD_STATUS=' + ('created' if created else 'reused'))
            print('PLAN_PATH=' + str(plan))
        elif args.command == 'link':
            require(args.plan is None, 'link finds the workspace plan itself')
            print('PLAN_PATH=' + str(current_plan(args.root)))
        elif args.command == 'resolve':
            require(args.target is not None,
                    'resolve needs --target <plan.md>')
            plan, state = resolve_handoff(args.target)
            info = state.get('handoff') or {}
            print('PLAN_PATH=' + str(plan))
            print('WORKTREE=' + str(workspace_root(plan.parent)))
            print('ENGINE=' + state['engine'])
            print('GAUNTLET=' + ('true' if state['gauntlet'] else 'false'))
            print('PHASE=' + state['phase'])
            print('ITERATION=' + str(state['iteration']))
            print('MAX_ITERATIONS=' + str(state['maxIterations']))
            print('REVISION=' + str(state['revision']))
            print('HANDOFF_HOP=' + str(info.get('hop', 0)))
            print('HANDOFF_AT=' + str(info.get('preparedAt', '')))
        else:
            require(args.plan is not None, args.command + ' needs a plan path')
        if args.command == 'handoff':
            result = stamp_handoff(args.plan, note=args.note, by=args.by)
            print('HANDOFF_HOP=' + str(result['handoff']['hop']))
            print('PLAN_PATH=' + str(Path(args.plan).resolve()))
            print('Updated revision', result['revision'])
        elif args.command == 'update':
            require(args.input is not None and args.expect_revision is not None, 'update needs --input and --expect-revision')
            result = update(args.plan, json.loads(args.input.read_text()), args.expect_revision)
            print('Updated revision', result['revision'])
        elif args.command == 'add-section':
            require(all(isinstance(value, str) and value.strip() for value in (args.id, args.title, args.summary, args.next)),
                    'add-section needs --id, --title, --summary and --next; --criterion TEXT is repeatable and --status defaults to todo')
            result = add_section(args.plan, new_section(args.id, args.title.strip(), args.summary.strip(),
                                                        args.next.strip(), args.criterion, args.status,
                                                        args.priority, args.owner))
            print('ADDED_SECTION=' + args.id)
            print('Updated revision', result['revision'])
        elif args.command == 'state':
            print(json.dumps(read_plan(args.plan)[2], indent=2))
        elif args.command == 'validate':
            check_files(args.plan, read_plan(args.plan)[2])
            print('Plan and its files valid')
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(1, str(exc) + '\n')


if __name__ == '__main__':
    main()
