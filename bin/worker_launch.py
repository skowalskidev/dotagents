#!/usr/bin/env python3
"""Start a worker as a native Herdr terminal on the first provider in Simon's standing order, falling back.

    worker_launch.py --name SLUG (--cwd DIR | --repo PROJECT) [--on MACHINE|here] [--needs macos|linux|any] BRIEF

Every launch uses machine_allocator.place to choose and reserve from live load, platform and boundary.
Native tools and home-machine config infer macOS; --needs overrides inference. Explicit --on is checked
against placement too; a different pick needs a platform or boundary reason and still passes every hard filter.

The order is agent_setup.worker_provider_order() (identity overlay `workerProviderOrder`, e.g. ["openai",
"anthropic"], written by the balance); with none, the chat's own provider. Only a program that continues a session, a
role one provider does and Simon's own typed words name another (choose()); a line in a brief does not. Each provider starts through its launcher (codex-launch.py,
claude-launch.py) with `hc run --bg --outlive-parent`, so the worker gets the same Team row, role mark, hc
send/read/wait and learning-before-cleanup as any other. A start counts once `hc ls` shows the terminal with
that provider's agent kind within --wait seconds; otherwise the terminal is closed and the next provider is
tried. Every fallback is recorded in agent-worker-provider.jsonl in the config repo's Git directory with its
reason (2026-12-03: codex was off the server's non-login PATH, `hc run` failed with spawn_failed, and workers
fell back to Claude with no record, while Simon had asked for OpenAI first).

Billing boundary at launch: the worker's repo boundary (its git origin on the machine that runs it, read
over ssh for --on; work when it contains the overlay's workOrgMatch, else personal; --boundary must agree)
must equal each provider's login boundary there, or that provider is skipped with the reason. Claude is
checked live (`claude auth status` email against workEmail + workClaudeLogins or personalEmail); Codex
by the machine registry's declared logins (machine_allocator.py). The email is compared, never printed.
"""
import argparse
import copy
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import select
from pathlib import Path
import shlex
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_setup  # noqa: E402
import machine_allocator  # noqa: E402
import boundaries  # noqa: E402
import connector_fallback  # noqa: E402

LAUNCHER = {'openai': 'codex-launch.py', 'anthropic': 'claude-launch.py'}
AGENT_KIND = {'openai': 'codex', 'anthropic': 'claude'}  # hc ls `agent` begins with this
LOG = 'agent-worker-provider.jsonl'
# A worker's chat, and its helpers', compacts before the default near 400k: each step sends the whole chat again.
# The flag wins over every settings file (https://code.claude.com/docs/en/model-config). Leads keep the default.
WORKER_COMPACT = ['--autocompact', '250k']
LEAD_ROLES = ('orchestrator', 'lead', 'reviewer')

MACOS_JOB = re.compile(r'\b(?:simulator|simctl|xcode|xcodebuild)\b|\bios[ -]build\b|'
                       r'\bhome[ -]machine config landing\b|\bagent-config-sync\b', re.I)
CATALOG_MARKER = '\n\n<!-- connector-catalog -->'
PLATFORM_NEEDS = ('macos', 'linux', 'any')


def task_brief(brief):
    return brief.partition(CATALOG_MARKER)[0]


# A brief that points at a file ("Read and do the brief in ~/.local/state/agents/briefs/x.md") names a path
# only the dispatcher has. A remote worker gets the file's text inline (2026-12-21: two Linux workers got a
# Mac-only brief path, stopped at once, and one asked to ssh back to the Mac).
BRIEF_FILE = re.compile(r"""(?<![\w/.-])(~?/[^\s'"`<>()]+\.(?:md|txt))""")
BRIEF_FILE_MAX = 48 * 1024  # one argv string stays well under Linux's 128 KiB MAX_ARG_STRLEN
INLINE_MARK = '\n\n--- inlined brief file '
HC_READ_S = 10   # one native read on a busy machine: the 1 s default read as "no such terminal" (load 104, 24 Dec 2026)
BIRTH_WAIT_S, BIRTH_LOOK_S = 60, 2   # how long a started worker's identity is looked for again
# 24 Dec 2026: a named log's "Dark launch" about old work and a large plan named in passing each refused a launch.
# Every named file is judged, except one that is plainly evidence and that nothing hands over. In doubt it is judged.
EVIDENCE = r'(?:log|transcript|output|report|history|ledger|evidence|proof)s?'
EVIDENCE_NAME = re.compile(r'(?<![a-z])' + EVIDENCE + r'(?![a-z])', re.I)
# The words beside the path: "the old log is in X", "Log: X", "X is the transcript", "X as evidence".
EVIDENCE_BEFORE = re.compile(r'(?:(?:^\W*|\b(?:the|a|an|its|this|that|old|earlier|previous|last)\s+(?:[\w-]+\s+){0,2}?)' + EVIDENCE +
                             r'(?:\s+file)?(?:\s+(?:is|are))?(?:\s+(?:in|at|from))?|\bas (?:proof|evidence)\b[^/]*?)\s*[:(]?\s*$', re.I)
EVIDENCE_AFTER = re.compile(r'\s*(?:\)?\s*(?:for|as) (?:proof|evidence)\b|(?:is|,)?\s*(?:the|a|an)\s+(?:[\w-]+\s+){0,2}?' + EVIDENCE + r'\b)', re.I)
HANDS_OVER = re.compile(r'\bbrief\b|\b(?:do|follow|execute|carry out) (?:it|them|that file|this file)\b|'
                        r'\b(?:read|open) and (?:do|follow|execute|carry out)\b|\byour (?:task|instructions)\b|'
                        r'\b(?:task|instructions) (?:in|at)\b|\bwork (?:only )?(?:from|off)\b|\bper\b', re.I)
ONLY_A_POINTER = re.compile(r'\W*(?:provider:\s*\w+)?\W*(?:(?:please|read|do|run|follow|start|the|file|in|at|now|then|and|it)\b\W*)*', re.I)


def handed_over(head, written):
    """True when the file at this written path is the brief itself: it lies with the briefs, the brief says nothing but
    where to read, or its sentence hands it over."""
    path = Path(written)
    if path.parent.name == 'briefs' or 'brief' in path.name.lower() or ONLY_A_POINTER.fullmatch(BRIEF_FILE.sub(' ', head)):
        return True
    return any(written in part and HANDS_OVER.search(BRIEF_FILE.sub(' ', part))
               for part in re.split(r'(?<=[.!?])\s+|\n', head))


def only_evidence(head, written):
    """True when the named file is plainly evidence: its name, or the words beside its path, call it a log, a
    transcript, output, a report, history, a ledger, evidence or proof, and nothing hands it over."""
    if handed_over(head, written):
        return False
    if EVIDENCE_NAME.search(Path(written).stem):
        return True
    sides = [part.split(written, 1) for part in re.split(r'(?<=[.!?])\s+|\n', head) if written in part]
    return bool(sides) and all(EVIDENCE_BEFORE.search(re.split(r'[,;]|\b(?:and|then)\b', before)[-1]) or EVIDENCE_AFTER.match(after)
                               for before, after in sides)


def brief_files(brief, too_large=None):
    """[(path as written, text)] for each local text file under $HOME the brief names.
    A file over the limit refuses the launch when it is handed over as the brief. Another one is listed in too_large."""
    found, home = [], Path.home().resolve()
    head = task_brief(brief or '').split(INLINE_MARK)[0]
    for written in dict.fromkeys(BRIEF_FILE.findall(head)):
        path = Path(written).expanduser()
        try:
            real = path.resolve()
            real.relative_to(home)
            if not real.is_file():
                continue
            if real.stat().st_size > BRIEF_FILE_MAX:
                if handed_over(head, written):
                    raise ValueError(f'brief file {written} is over {BRIEF_FILE_MAX // 1024} KiB; shorten it '
                                     'or place the worker on this machine')
                if too_large is not None:
                    too_large.append(written)
                continue
            found.append((written, real.read_text(errors='replace')))
        except (OSError, RuntimeError):
            continue
        except ValueError as exc:
            if 'brief file' in str(exc):
                raise
    return found


def inline_brief_files(brief):
    """The brief with each named local file's text appended, for a worker on another machine."""
    if INLINE_MARK in brief:
        return brief
    head, marker, catalog = brief.partition(CATALOG_MARKER)
    too_large = []
    for written, text in brief_files(head, too_large=too_large):
        head += (f'{INLINE_MARK}{written} (that path exists only on the dispatching machine; this is its full '
                 f'text, so do not look for the file) ---\n{text.rstrip()}\n--- end {written} ---')
    for written in too_large:
        if not only_evidence(head, written):   # in doubt the worker may need it, and it cannot travel
            raise ValueError(f'brief file {written} is over {BRIEF_FILE_MAX // 1024} KiB; shorten it '
                             'or place the worker on this machine')
        note = (f'\n\n({written} exists only on the dispatching machine and is over {BRIEF_FILE_MAX // 1024} KiB, '
                'so its text is not here.)')
        head += '' if note in head else note
    return head + marker + catalog


LINUX_JOB = re.compile(r'\blinux\b|\bsystemd\b|\bjournalctl\b|\bapt(?:-get)?\b|\bcgroups?\b|/var/log/|\bvps\b', re.I)


def bare_linux_preference(args):
    """True when --needs linux names no reason: nothing in the brief or --reason is Linux work, so it is a wish to
    spare another machine, and that is the allocator's decision. Setup of a named box is a real need."""
    return (getattr(args, 'needs', None) == 'linux' and not getattr(args, 'setup', False) and not getattr(args, 'on', None)
            and not LINUX_JOB.search(task_brief(args.brief) + ' ' + (getattr(args, 'reason', None) or '')))



def macos_operation(text):
    """One shared recognition of a real native operation, including Swift and device tooling."""
    native = (r'\bxcode(?:build)?\b|\bsimctl\b|\bproject generation\b|'
              r'\bagent-config-sync\b|\bconfig land(?:ing|s)?\b|'
              # Swift and iPhone work (t17y, 23 Dec 2026): one job too many on the Mac costs less than an iPhone job on a server.
              r'\bxcui\w*|\bxctest\w*|\bswift(?:ui|lint)?\b|\.swift\b|\bstorekit\w*|\.xc(?:odeproj|workspace|config|result|assets)\b|'
              r'(?:^|[\s`\'"(/])ios/|\bpod install\b|\bcocoapods\b|\bfastlane\b|\bcode-?sign\w*|\bnotari[sz]\w*|\.ipa\b|\bdevicectl\b|'
              r'\b(?:physical|real|connected|plugged-in|his|simon\W?s) (?:iphone|ipad)\b|'
              r'\b(?:build|archive|upload)\b[^.\n]{0,60}\b(?:iphone|ipad|ios|testflight|app store)\b|'
              r'\b(?:iphone|ipad|ios)\b[^.\n]{0,30}\b(?:build|archive)\b|'
              r'(?:^|\n)\W*(?:\d+[.)]\s*)?(?:create|boot|drive|run|use|test)\b[^.\n]{0,100}\bsimulators?\b')
    return bool(re.search(native, text, re.I))


def bare_macos_preference(args):
    """A Mac-only request needs a native operation or an explicitly home-only credential, not fleet load."""
    if getattr(args, 'needs', None) != 'macos' or getattr(args, 'setup', False):
        return False
    constraints = getattr(args, 'queue_constraints', None) or {}
    if constraints.get('kind') == 'ios' or constraints.get('stage') == 'native':
        return False
    reason = getattr(args, 'reason', None) or ''
    if re.search(r'\b(?:login|keychain|credentials?)\b', reason, re.I) and re.search(
            r'\bonly (?:on|this|here)|\b(?:mac|home|local)[ -]only\b', reason, re.I):
        return False
    brief = getattr(args, 'brief', None) or ''
    text = '\n'.join(native_parts(brief))
    return not (macos_operation(reason) or MACOS_SOURCE.search(text) or
                requires_macos(brief) and macos_operation(text))


MACOS_SOURCE = re.compile(
    r'\bswift(?:ui|lint)?\b|\.swift\b|\bstorekit\w*|\.xc(?:odeproj|workspace|config|assets)\b|'
    r"(?:^|[\s`'\"(/])ios/|\bpods?\b|\bcocoapods\b|\bfastlane\b|\bcode-?sign\w*|\bsigning\b|"
    r'\bnotari[sz]\w*|\.ipa\b|\bdevicectl\b|'
    r"\b(?:physical|real|connected|plugged-in|his|simon\W?s) (?:iphone|ipad)\b", re.I)

CONFIG_JOB = machine_allocator.CONFIG_JOB
CONFIG_DRAFT = re.compile(r'\bagent-config-update\b|\bconfig draft(?:ing)?\b|\bhome[ -]machine config\b', re.I)
CONFIG_STEP = ('\n\nConfig draft on this server: use an owned config-update/<slug> worktree and run affected checks. '
               'Review and secret-scan before committing locally. Keep the remote push URL no_push; never push, '
               'land or activate here. Report the committed branch, exact head and checkout to your Config Orchestrator. '
               'At home it uses config_land_queue.py adopt, claims the branch, reviews --diff and runs --check '
               'before the normal reviewed-hash queue. Keep all native approvals and credential boundaries.')

MAC_STEP = ('\n\nComplete the source edits and non-native checks here. The assigned native step remains pending: '
            'preserve the source head and report its exact native command to your parent. '
            'The parent places only that step with `machine_allocator.py place --kind ios --stage native`, '
            'retaining native leases, credentials and existing approval gates. Do not call the whole job verified '
            'until that native result comes back.')


def config_draft(args):
    if CONFIG_DRAFT.search(task_brief(args.brief or '')):
        return True
    cwd=getattr(args,'cwd',None)
    if not cwd:
        return False
    def origin(folder):
        try:
            p=subprocess.run(['git','-C',str(folder),'remote','get-url','origin'],capture_output=True,text=True,timeout=3)
            return p.stdout.strip() if p.returncode==0 else ''
        except (OSError,subprocess.SubprocessError):
            return ''
    actual=origin(cwd); expected=origin(Path(__file__).resolve().parent.parent)
    return bool(actual and expected and same_origin(actual,expected))


# "No iPhone simulator." sent a browser job to the Mac at load 66 (24 Dec 2026). "Not only", "do not skip" and a ban that ends
# ("not before", "until") still ask for it.
RULED_OUT = re.compile(
    r"\b(?:no|not|never|without|don['’]?t)\b(?:[ \t]+(?!(?:only|just|skip|forget|miss|omit|drop|leave|stop|but)\b)[\w-]+){0,4}?[ \t]+"
    r"(?:simulators?|simctl|xcode(?:build)?)\b(?![^.\n]{0,60}\b(?:until|before|unless|yet|without)\b)", re.I)


def native_parts(brief):
    """Primary task and inlined task-file evidence, without the injected filesystem preamble or catalog, and without the
    simulator or Xcode a brief rules out."""
    task = agent_setup.worker_task_text(task_brief(brief or ''))
    try:
        files = [text for _, text in brief_files(task)]
    except ValueError:
        files = []
    return [RULED_OUT.sub(' ', text) for text in (task, *files)]


def native_line(text):
    return bool(MACOS_JOB.search(text)) or macos_operation(text)


def requires_macos(brief):
    """Native source always stays home. Only an earlier portable task can hand off a later native step."""
    parts = native_parts(brief)
    if any(CONFIG_JOB.search(text) or MACOS_SOURCE.search(text) for text in parts):
        return True
    portable = re.compile(r'(?:^|[.!?]\s+|\n)\s*(?:fix|build|write|refactor|edit|implement|repair|add|update)\b|'
                          r'(?:^|\n)\s*run (?:the )?(?:web|server|unit|python|node) tests?\b', re.I)
    for text in parts:
        step = MACOS_JOB.search(text)
        if step is None and not macos_operation(text):
            continue
        if step is None:
            return True
        prefix = text[:step.start()]
        # A distinct source-work instruction must precede the native step, not a verb in its own clause.
        clauses = re.split(r'(?<=[.!?])\s+|\n', prefix)
        if not any(portable.search(clause) for clause in clauses[:-1]):
            return True
    return False


def has_mac_step(brief):
    return any(native_line(text) for text in native_parts(brief))


def platform_need(args):
    """An explicit platform wins; otherwise native tools and home config require macOS."""
    if (getattr(args, 'placement_on', getattr(args, 'on', None)) and (getattr(args, 'reason', None) or '').strip()
            and not (getattr(args, 'needs', None) or getattr(args, 'placement_needs', None))):
        return 'any'  # Only the word-based guess yields; place_worker_once still checks the named target.
    if bare_macos_preference(args):
        return 'any'
    return (getattr(args, 'needs', None) or getattr(args, 'placement_needs', None)
            or ('macos' if requires_macos(args.brief) else 'any'))


REASON_WORDS = ('capacity', 'balance', 'throughput', 'idle', 'boundary', 'credential', 'login', 'keychain')  # each names a reason for another machine
SYSTEM_WORDS = {'macos': ('macos', 'xcode', 'simulator'), 'linux': ('linux',)}


def override_reason(args, target):
    """Only a platform requirement or named credential boundary justifies a different machine."""
    needs = getattr(args, 'needs', None)
    os_name = (target.get('audit') or {}).get('os')
    if needs in ('macos', 'linux') and needs == os_name:
        return '--needs ' + needs
    reason = (getattr(args, 'reason', None) or '').strip()
    named = re.search(r'\b(?:%s)s?\b' % '|'.join(REASON_WORDS + SYSTEM_WORDS.get(os_name, ())), reason, re.I)
    return reason if named else None


def reason_help(target):
    """What to add to `--on` for a machine the allocator did not pick, ready to use."""
    words = REASON_WORDS + SYSTEM_WORDS.get((target.get('audit') or {}).get('os'), ())
    return "omit --on, or add a --reason with one of the words %s, for example --reason 'capacity: its plan has more left'" % ', '.join(words)


def place_worker(args, boundary):
    """Wait up to --wait-min for a machine with room, reading every machine again each time, outside the reservation lock."""
    started = time.monotonic()
    deadline = started + max(0, getattr(args, 'wait_min', 0.5)) * 60
    while True:
        remaining = deadline - time.monotonic()
        result = place_worker_once(args, boundary)
        if result[0] != machine_allocator.BUSY or remaining <= 0:
            return result
        print('waiting for headroom (%ds elapsed): %s' % (max(0, int(time.monotonic() - started)), result[2]),
              file=sys.stderr)
        time.sleep(min(machine_allocator.PLACE_RETRY_S, max(0, deadline - time.monotonic())))


def place_worker_once(args, boundary):
    """Use the allocator's policy and reservation lock, never an implicit local fallback."""
    data = machine_allocator.read_registry()
    path = machine_allocator.reservations_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    needs = platform_need(args)
    priority = getattr(args, 'priority', None) or machine_allocator.classify_priority(
        getattr(args, 'label', None), machine_allocator.merge_order_prs(os.getcwd()))[0]
    providers = provider_choice(args)   # before the lock: the search through what he typed takes seconds
    with open(str(path) + '.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        loads, _ = machine_allocator.live_loads(data)
        machines = [m for m in data['machines'] if not machine_allocator.platform_refusal(m, needs, args.brief, getattr(args, 'setup', False))]
        if getattr(args, 'fallback_on', None):
            target = machine_allocator.machine_alias({'machines': machines}, args.fallback_on)
            if target is None:
                return machine_allocator.REFUSED, None, 'explicit fallback machine is not eligible'
            machines = [target]  # the verified explicit machine stays; all ordinary admission checks still run
        now_ts = time.time()
        machine_allocator.apply_reservations(data, loads, now_ts)
        # A native task has only its platform eligible; CPU saturation does not send it to Linux.
        # The allocator retains its memory/thrash, subscription, readiness and boundary guards.
        task = {'boundary': boundary, 'kind': 'general', 'size': getattr(args, 'job', None) or machine_allocator.job_size(args.brief),
                'stage': 'native' if needs == 'macos' else 'all', 'priority': priority,
                'setup': bool(getattr(args, 'setup', False)), 'worker_name': args.name, 'role': getattr(args, 'role', None)}
        task['profile'] = getattr(args, 'placement_profile', None)
        replaced = os.environ.get('WORKER_SUCCEEDS')  # the terminal this one takes over from frees its place
        if replaced:
            source = (machine_allocator.machine_alias(data, replaced.split('/')[0]) if '/' in replaced
                      else next((m for m in data['machines'] if m.get('local')), None))
            task['succeeds_on'] = source and source['name']
        constraints = getattr(args, 'queue_constraints', None)
        if constraints:
            for key in ('kind','size','stage','needs','priority'):
                if constraints.get(key):
                    task[key] = constraints[key]
            if isinstance(task.get('needs'),str):
                task['needs'] = machine_allocator.parse_needs(task['needs'])
        if getattr(args, 'job', None):
            task['size'] = args.job
        unavailable = []
        wanted = machine_allocator.machine_alias({'machines': machines}, getattr(args, 'placement_on', getattr(args, 'on', None)) or '')
        among = [wanted] if wanted and override_reason(args, wanted) else machines
        def on_offer(provider):
            return (machine_allocator.place(among, loads, dict(task, agent=AGENT_KIND[provider]), held=machine_allocator._held(now_ts),
                                            queue_row=constraints)['placements'] or [{}])[0].get('balance_plan') or {}
        judged, left = False, list(providers)
        while left:
            provider = left.pop(0)
            task['agent'] = AGENT_KIND[provider]
            result = machine_allocator.place(machines, loads, task, held=machine_allocator._held(now_ts), queue_row=constraints)
            named = machine_allocator.machine_alias({'machines': machines}, getattr(args, 'placement_on', getattr(args, 'on', None)) or '')
            if not result['placements'] and named and (override_reason(args, named) or not any(
                    loads.get(m['name']) for m in machines if m is not named)):   # no other machine answers: the named one takes it
                result = machine_allocator.place([named], loads, task, held=machine_allocator._held(now_ts), queue_row=constraints)
            if result['placements'] and left and not judged:
                judged, better = True, by_offer(args, [provider, *left], on_offer)
                if better[0] != provider:
                    left = better
                    continue
            if result['placements']:
                pick = result['placements'][0]
                requested = getattr(args, 'placement_on', getattr(args, 'on', None))
                exception = None
                if requested is not None:
                    target = machine_allocator.machine_alias({'machines': machines}, requested)
                    if target is None:
                        return machine_allocator.REFUSED, None, 'explicit --on is not a registered eligible machine'
                    if target['name'] != pick['name']:
                        exception = override_reason(args, target)
                        if not exception:
                            return machine_allocator.REFUSED, None, (
                                f'explicit --on {requested} differs from allocator pick {pick["name"]}; ' + reason_help(target))
                        forced = machine_allocator.place([target], loads, task, held=machine_allocator._held(now_ts), queue_row=constraints)
                        if not forced['placements']:
                            unavailable.append((provider, forced))
                            continue  # another allowed provider may run on this legitimate target
                        chosen = forced['placements'][0]
                        saved = record({'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),
                                        'kind': 'placement-override', 'name': args.name, 'from': pick['name'],
                                        'to': chosen['name'], 'reason': exception, 'boundary': boundary})
                        if not saved:
                            return machine_allocator.REFUSED, None, 'could not record placement override; omit --on'
                        pick = chosen
                if getattr(args,'launch_id',None):
                    task['launch_id'] = args.launch_id
                    args.owns_reservation = True
                args.placed_provider = provider
                args.placement_evidence = dict(
                    getattr(args, 'value_evidence', {}), task={k: task.get(k) for k in ('boundary', 'kind', 'size', 'stage', 'priority', 'needs', 'agent')},
                                               load_before=machine_allocator.load_snapshot(loads), first=result['placements'][0]['name'],
                                               refused=result['refused'], busy=result['busy'])
                machine_allocator.reserve([pick], now_ts, task, getattr(args, 'label', None))
                args.box_stops = box_stops(machines, loads, pick['name'], task)
                why = ('macOS required' if needs == 'macos' else 'allocator capacity and live load')
                why += f'; needs={needs}, boundary={boundary}, score={pick["score"]}, full={pick.get("full")}'
                if exception:
                    why += '; override=' + exception
                return 0, pick, why
            unavailable.append((provider, result))
        why = '; '.join(f'{provider}/{name}: {reason}'
                        for provider, result in unavailable
                        for name, reason in {**result['refused'], **result['busy']}.items())
        busy = any(result['busy'] for _, result in unavailable)
        return (machine_allocator.BUSY if busy else machine_allocator.REFUSED), None, (
            why or f'no registered {needs} machine')


# Which subscription runs a worker is the balance's answer. A brief line that names one ("Codex only", "Provider: claude")
# counts only inside a quote of his that he really typed: 28 Dec 2026, every launch of a day ran on Claude while Codex,
# first in the order, stood idle, because each lead had written its own provider into its briefs.
ONLY_RE = {
    'openai': re.compile(r"\b(?:codex|openai|gpt)[ -]only\b|\bonly (?:on )?(?:codex|openai)\b|^\s*provider:\s*(?:openai|codex)\b",
                         re.I | re.M),
    'anthropic': re.compile(r"\b(?:claude|anthropic)[ -]only\b|\bonly (?:on )?(?:claude|anthropic)\b"
                            r"|^\s*provider:\s*(?:anthropic|claude)\b", re.I | re.M),
}


def named_provider(brief):
    """The one provider a brief names, or None (none, or both named)."""
    hits = [p for p, rx in ONLY_RE.items() if rx.search(brief or '')]
    return hits[0] if len(hits) == 1 else None


NAMES = {'openai': r'(?:codex|openai|chatgpt|gpt)', 'anthropic': r'(?:claude|anthropic)'}
# Why a start has one provider. A queue row keeps a provider only with one of these beside it (row_pin).
HIS_WORDS = 'his words'
ROLE_NEEDS = 'the role needs it'
CONTINUES = 'it continues a session on that provider'
PROGRAM = 'a program continues work bound to it'


def order():
    """The standing order of the balance, else the chat's own provider."""
    listed = agent_setup.worker_provider_order()
    if listed:
        try:  # a long turn or a queue can start after his word has ended and before the next reading writes the new order
            import subscription_balance
            return (subscription_balance.load_subs() and subscription_balance.decide()['order']) or listed
        except Exception:  # noqa: BLE001 - the order on file is the last good answer; a start never stops for this
            return listed
    try:
        return [agent_setup.current_provider() or 'anthropic']
    except ValueError:
        return ['anthropic']


# A quote orders a provider only when a whole clause of it is one of these, and the same whole clause stands in a message he
# typed. Anything looser needs --provider with --his-words.
ORDER_FORMS = (r'provider: ?{x}', r'{x}[ -]only', r'only {x}',
               r'use {x}(?: only)?(?: (?:for|on) (?:this|it|that)(?: (?:one|task|job))?)?',
               r'(?:run|start|do|put|build|make) (?:it|this|that|this one|this task|this job) (?:on|with) {x}(?: only)?')
ORDER_RE = {provider: re.compile('|'.join(form.format(x=name) for form in ORDER_FORMS)) for provider, name in NAMES.items()}
# A clause of --his-words that negates, asks or reports names no provider.
NO_ORDER_RE = re.compile(r"\b(?:not|never|no|stop|without|instead|rather|except|less|off|away|both|neither|nor|avoid|why|if|whether|"
                         r"should|is|are|was|were|it'?s|that'?s|have|has|takes|runs|goes|sits|uses|gets?|getting|got|been|being|used|"
                         "did|does|dont|isnt|arent|cant|wont)\\b|n['\u2019]t\\b")
SEARCH_BUDGET_S = 15                              # one start's whole search through what he typed


def clauses(text):
    """[(as written, bare)] for each clause, lower case; bare: without please, now and the marks around it."""
    parts = (' '.join(part.split()).strip(' "\'`()*>-:\u201c\u201d\u2018\u2019') for part in re.split(r'[.!?;,\n]+', (text or '').lower()))
    return [(part, ' '.join(re.sub(r'\b(?:please|now)\b', ' ', part).split())) for part in parts if part]


def ordered(clause):
    """The provider a bare clause orders by its form, or None."""
    return next((provider for provider, rx in ORDER_RE.items() if rx.fullmatch(clause)), None)


def typed_message(words, deadline, accept=None):
    """The message he typed in the last day that holds these words, '' when none does. An order in one of the forms counts
    although it is short. TimeoutError past the deadline."""
    import decision_owner
    import human_record
    if time.monotonic() >= deadline:
        raise TimeoutError
    whole = any(ordered(bare) for _, bare in clauses(words))
    try:
        return decision_owner.within(deadline - time.monotonic(),
                                     lambda: human_record.typed_message(words, whole_words=whole, accept=accept))
    except TimeoutError:
        raise
    except (Exception, SystemExit):  # noqa: BLE001 - the balance decides then; a launch never stops for this
        return ''


def quoted_orders(text):
    """[(as written, bare)] for each quoted clause of the text that is an order in one of the forms."""
    import decision_owner
    found = [next(filter(None, m.groups())) for m in decision_owner.QUOTE.finditer(text)]
    found += [m[0] for m in decision_owner.LINES.finditer(text)]
    return [(raw, bare) for quote in found for raw, bare in clauses(quote) if ordered(bare)]


def quoted_provider(text, deadline):
    """The one provider that a quote of his in the text orders, or None. A quote he never typed counts for nothing, and
    neither does a piece of a longer clause of his."""
    said = {provider for raw, bare in quoted_orders(text) if (provider := ordered(bare))
            and typed_message(raw, deadline, lambda message, bare=bare: bare in (his for _, his in clauses(message)))}
    return said.pop() if len(said) == 1 else None


def his_words_name(provider, words, deadline):
    """Whether words he typed name the provider (--provider with --his-words): each clause of his message that holds them
    and names it has no negation, question, report or "from X"."""
    name = re.compile(rf'\b{NAMES[provider]}\b')
    wanted = [raw for raw, _ in clauses(words) if name.search(raw)]
    held = [raw for raw, _ in clauses(typed_message(words, deadline)) if any(w in raw for w in wanted)] if wanted else []
    return bool(held) and not any(NO_ORDER_RE.search(c) or re.search(rf'\bfrom (?:the )?{NAMES[provider]}\b', c) for c in held)


def role_provider(role):
    """The one provider a role can run on: the design tier is Claude's alone (agent_setup.resolve_tier)."""
    setting = agent_setup.model_policy()['roles'].get(role or '')
    return 'anthropic' if setting and setting['tier'] == 'design' else None


def balance_why(provider, selected_plan=None):
    """'first in the balance: 3% used', without the figure when no meter says it."""
    try:
        import subscription_balance
        selected = selected_plan if selected_plan and selected_plan.get('provider') == provider else None
        used = (round(selected['used']) if selected.get('used') is not None else None) if selected is not None else subscription_balance.used_percent(provider)
        assumed = selected.get('assumed', False) if selected else subscription_balance.leading_row(provider).get('assumed', False)
        asked = subscription_balance.preferred().get('provider') == provider
    except Exception:  # noqa: BLE001 - the figure is a word in a record, never a reason to stop a start
        used, asked, assumed = None, False, False
    return 'first in the balance' + (' and asked for first' if asked else '') + ('' if used is None else ': %d%% used' % used) + (' (assumed)' if assumed else '')


def by_offer(args, providers, on_offer):
    """The balance's order as a pair with the machine: judged by the plan each provider would really start on, where there is room now."""
    if not str(getattr(args, 'provider_why', '') or '').startswith('first in the balance'):
        return providers
    try:
        import subscription_balance
        return subscription_balance.order_offers(providers, {p: on_offer(p) for p in providers})
    except Exception:  # noqa: BLE001 - the order as it is still starts the worker
        return providers


def choose(brief='', required=None, required_why='', role=None, provider=None, his_words=''):
    """The one owner of which subscriptions a start tries, in order, and why: (providers, why, unused). In this order:
    what a program requires, what the role needs, what he typed (--his-words with --provider, or a quote in the brief),
    else the balance. unused: why a provider that was asked for does not count, or ''. It reads his messages, so no caller
    holds a shared lock around it."""
    if required:
        return [required], required_why or PROGRAM, ''
    if role_provider(role):
        return [role_provider(role)], ROLE_NEEDS, ''
    task = agent_setup.worker_task_text(task_brief(brief or ''))
    unused, said = '', None
    deadline = time.monotonic() + SEARCH_BUDGET_S
    try:
        if provider:
            if his_words_name(provider, his_words, deadline):
                said = provider
            else:
                unused = ('%s, asked for, is not used: it needs --his-words, words he typed that name it, with no "not", '
                          '"from" or report' % provider)
        said = said or quoted_provider(task, deadline)
    except TimeoutError:
        said, unused = None, 'what he typed was not searched within %d s, so no name in the launch is used' % SEARCH_BUDGET_S
    if said:
        return [said], HIS_WORDS, ''
    named = named_provider(task)
    if named and not unused:
        unused = 'the brief names %s, which is not used: it is no order in words he typed' % named
    providers = order()
    why = balance_why(providers[0]) if agent_setup.worker_provider_order() else "no standing order: the chat's own provider"
    return providers, why, unused


def box_stops(machines, loads, name, task):
    """{provider: why} for each subscription the box's own login takes no more work on (machine_allocator.account_reason)."""
    machine = next((m for m in machines if m.get('name') == name), None)
    return {provider: why for provider, kind in AGENT_KIND.items()
            if (why := machine_allocator.account_reason(loads.get(name) or {}, dict(task, agent=kind), machine))}


def provider_choice(args):
    """choose() once for one start. A queue start also names the providers its pick passed over."""
    if getattr(args, 'providers', None) is None:
        providers, why, unused = choose(args.brief, getattr(args, 'required_provider', None), getattr(args, 'provider_why', ''),
                                        getattr(args, 'role', None), getattr(args, 'provider', None), getattr(args, 'his_words', ''))
        passed = [p for p in providers if p in getattr(args, 'passed_over', ())]
        if passed and len(passed) < len(providers):
            providers = [p for p in providers if p not in passed]
            why = '%s passed over: no room or quota for it now' % ', '.join(passed)
        if unused:
            print('worker_launch: %s; the balance decides' % unused, file=sys.stderr)
        args.providers, args.provider_why = providers, why
        # The words that pinned it stand beside it, so that a reader can judge whether they were an order.
        args.provider_words = (getattr(args, 'his_words', '') or '; '.join(raw for raw, _ in quoted_orders(args.brief or ''))
                               ) if why == HIS_WORDS else None
    return args.providers


def row_pin(row):
    """(agent kind, why) that a queue row keeps, or (None, ''): a session it continues, a role one provider does, or a
    reason stored beside the agent. A stored agent alone was the parking lead's own provider and decides nothing, and a
    session's provider lasts only as long as the row has the session."""
    if row.get('session_agent'):   # what the live session this row would go to runs on (work_queue.take_next)
        return row['session_agent'], CONTINUES
    if row.get('state') == 'paused' or row.get('worker'):
        agent = row.get('agent') or AGENT_KIND.get(named_provider(row.get('brief')))
        if agent:
            return agent, CONTINUES
    role = row.get('role') or agent_setup.named_role(row.get('label') or '', row.get('brief') or '', agent_setup.model_policy())
    if role_provider(role):
        return AGENT_KIND[role_provider(role)], ROLE_NEEDS
    if row.get('agent') and row.get('agent_why') and row['agent_why'] != CONTINUES:
        return row['agent'], row['agent_why']
    return None, ''


def remote_home(on, run):
    """The machine's home over ssh: `hc run --on` takes the program path literally, so ~ is not expanded."""
    try:
        r = run(machine_allocator.ssh_argv(on, timeout=8) + ['printf %s "$HOME"'],
                capture_output=True, text=True, timeout=20)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ''
    return (r.stdout or '').strip() if r.returncode == 0 else ''


def identity():
    path = Path(os.environ.get('AGENT_IDENTITY_FILE') or Path.home() / '.agents' / 'identity.local.json')
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def on_machine(on, command, run):
    """Run a shell command here or, with on, over ssh in a login shell (the non-login PATH misses CLIs)."""
    try:
        cmd = (machine_allocator.ssh_argv(on, timeout=8) + ['bash -lc ' + shlex.quote(command)]
               if on else ['bash', '-lc', command])
        r = run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return r if r.returncode == 0 else None


def where_workers_start(machine, command, run):
    """Run a login-shell command over Herdr, the way a worker starts there. 2 Jan 2027: a Mac keeps the Claude login in its
    keychain, which an ssh session cannot open, so ssh called a signed-in Mac signed out and no Claude worker started there."""
    try:
        r = machine_allocator.run_hc(['hc', 'exec', '--on', machine, '--timeout', '25', '--', 'bash', '-lc', command],
                                     run, capture_output=True, text=True, timeout=30)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return r if r.returncode == 0 else None


def checkout_origin(cwd, on, run, strict=False):
    r = on_machine(on, 'git -C %s remote get-url origin' % shlex.quote(cwd), run)
    if strict and (not r or not (r.stdout or '').strip()):
        raise ValueError(f'cannot read git origin at {cwd} on {on or "here"}; prepare that checkout before launch')
    said = (r.stdout or '').strip() if r else ''
    return re.split(r'[\s\x00-\x1f\x7f]', said)[-1]  # a login shell may print a greeting or a window title first, also with no line break


def repo_profile(cwd, on, ident, run, strict=False):
    return boundaries.profile_of(checkout_origin(cwd, on, run, strict), cwd, ident)


def repo_boundary(cwd, on, ident, run, strict=False):
    """The work|personal class of the worker's repo: its profile's class (work when its origin matches the work
    profile, which with no `profiles` overlay is workOrgMatch; else personal)."""
    return boundaries.profiles(ident)[repo_profile(cwd, on, ident, run, strict)]['class']


def profile_env(profile, agent, on, ident, run):
    """The `env` pairs that start `agent` on the profile's own login home; a remote home replaces this machine's."""
    pairs = boundaries.login_env(profile, agent, ident)
    if pairs and on:
        home = remote_home(on, run)
        local = str(Path.home())
        pairs = [pair.replace('=' + local, '=' + home, 1) if home else pair for pair in pairs]
    return pairs


def default_login(provider):
    """The `env` arguments for a start on this machine's default login: a login folder the caller itself runs on is not
    passed on, so work started from a personal session is not billed there, nor the other way round."""
    variable = boundaries.LOGIN_ENV['claude']
    return ['-u', variable] if provider == 'anthropic' and os.environ.get(variable) else []


def login_boundary(email, ident):
    email = (email or '').strip().lower()
    work = {e.lower() for e in [ident.get('workEmail')] + list(ident.get('workClaudeLogins') or []) if e}
    if email and email in work:
        return 'work'
    if email and email == (ident.get('personalEmail') or '').lower():
        return 'personal'
    return ''


def registry_machine(on):
    try:
        machines = machine_allocator.read_registry().get('machines', [])
    except (OSError, ValueError):
        return None
    if not on:
        return next((m for m in machines if m.get('local')), None)
    return machine_allocator.machine_alias({'machines': machines}, on)


def targets(on, run):
    """(ssh, herdr) addresses for --on: the registry entry matching it by name, Herdr name or ssh alias gives the ssh
    alias, and Herdr's own machine list gives the name `hc run --on` accepts (machine_allocator.herdr_name), so a
    registry name that differs from Herdr's never fails the launch with machine_unknown."""
    if not on:
        return None, None
    machine = registry_machine(on)
    if why := machine_allocator.closed(machine or {}):
        raise machine_allocator.RuledOut(f'{on} {why}')
    listing = machine_allocator.herdr_machines(run)
    machine = dict(machine or {'name':on,'herdr':on}, ssh=(machine or {}).get('ssh') or on)
    name, _ = machine_allocator.herdr_name(machine, listing, run=run)
    if not name or sum(m.get('name')==name for m in (listing or []))!=1:
        raise ValueError(f'no verified Herdr machine for registered target {on}')
    return machine.get('ssh') or on, name or on


def login_problem(provider, boundary, on, ident, run, profile=None, selected_plan=None, herdr_on=None):
    """'' when the provider's login on that machine bills the task's boundary (and profile), else why not."""
    where = on or 'this machine'
    agent = AGENT_KIND[provider]
    machine = registry_machine(on)
    if machine is not None:
        logins = {s.get('boundary') for s in machine.get('subscriptions', []) if s.get('agent') == agent}
        # 24 Dec 2026: this machine's entry listed the Claude login as work only, so personal work could not start on
        # the personal one kept beside it. Only Claude: its account is read below; a Codex account is not.
        if not on and provider == 'anthropic' and profile and boundaries.own_login_here(profile, ident):
            logins.add(boundaries.profiles(ident)[profile]['class'])
        if boundary not in logins:
            return f'{where} registers no {boundary} {agent} login; {boundary} work never runs on another boundary\'s subscription'
    if provider != 'anthropic':
        return ''
    missing = boundaries.unwired(profile, ident) if profile and not on else []
    if missing:
        return (f'the Claude home for profile {profile} lacks the shared config ({", ".join(missing)}); '
                f'run `boundaries.py prepare {profile}`')
    pairs = profile_env(profile, 'claude', on, ident, run) if profile else []
    env = ' '.join(shlex.quote(pair) for pair in (pairs if pairs or on or not profile else default_login('anthropic')))
    ask = (f'env {env} ' if env else '') + 'claude auth status'
    r = where_workers_start(herdr_on, ask, run) if herdr_on else on_machine(on, ask, run)
    try:
        status = json.loads(r.stdout) if r else None
    except ValueError:
        status = None
    if not isinstance(status, dict) or not status.get('loggedIn'):
        return f'could not read a signed-in Claude login on {where}'
    if selected_plan and selected_plan.get('provider') == provider:
        import quota_resume
        if not quota_resume.login_matches(quota_resume.login_fields(status), selected_plan):
            return f'the selected quota plan changed on {where}; place this new worker again'
    emails = boundaries.profiles(ident).get(profile, {}).get('emails') if profile else []
    if profile:
        import quota_resume
        if not quota_resume.profile_login_matches(quota_resume.login_fields(status), profile, ident):
            return f'the Claude login on {where} is on another or an unknown organization for {profile}'
    if emails:
        if (status.get('email') or '').lower() not in emails:
            return (f'the Claude login on {where} is not {profile}; export `boundaries.py env {profile}` there, '
                    f'then `claude auth login`')
        return ''
    found = login_boundary(status.get('email'), ident)
    if found != boundary:
        return (f'the Claude login on {where} is {found or "not in the identity overlay"}, not {boundary}; '
                f'switch it with `claude auth login` there')
    return ''


def launcher_path(provider, on, run=subprocess.run):
    """The launcher in ~/.agents/bin on the machine that runs it."""
    name = LAUNCHER[provider]
    if not on:
        return str(Path(__file__).resolve().parent / name)
    home = remote_home(on, run)
    return f'{home}/.agents/bin/{name}' if home else f'~/.agents/bin/{name}'


def provider_available(provider, launcher, machine, environment, run, *, reasons=None):
    """Test the actual wrapper and its existing binary resolver in the native execution environment."""
    probe = """import os,runpy,stat,sys
from pathlib import Path
wrapper=Path(sys.argv[1])
try:
    mode=wrapper.stat().st_mode
except FileNotFoundError:
    print('missing')
else:
    if not stat.S_ISREG(mode) or not os.access(wrapper,os.X_OK):
        print('missing')
    else:
        sys.path.insert(0,str(wrapper.parent))
        resolver=wrapper if sys.argv[2]=='anthropic' else wrapper.with_name('agent_runtime.py')
        executable=runpy.run_path(str(resolver))['executable']
        try:
            executable()
        except ValueError:
            print('missing')
        else:
            try:
                import agent_setup
                agent_setup.worker_context({'AGENT_DELEGATED_WORKER':'1','AGENT_WORKER_LAUNCH_ID':'readiness'}, wrapper.parent.parent)
            except (ImportError, AttributeError, ValueError, OSError) as error:
                print('worker-page-unavailable: '+str(error))
            else:
                print('available')"""
    cmd = ['hc','exec'] + (['--on',machine] if machine else []) + [
        '--timeout','8','--','env',*environment,'python3','-B','-c',probe,launcher,provider]
    try:
        result = machine_allocator.run_hc(cmd,run,capture_output=True,text=True,timeout=12)
    except (OSError,subprocess.TimeoutExpired):
        return None
    status = result.stdout.strip() if result.returncode == 0 else ''
    if status.startswith('worker-page-unavailable: '):
        if reasons is not None:
            reasons.append(status)
        return False
    return {'available':True,'missing':False}.get(status)


def remote_parent(parent, run, *, scope=None):
    """Authorize native reverse parenting through the caller's verified local ancestry."""
    import worker_liveness as wl
    core = wl.hc_json(['server', 'status'], run).get('core', {}).get('name')
    caller = os.environ.get('HC_TERMINAL_ID', '')
    def local(address):
        prefix, sep, tail = str(address or '').rpartition('/')
        return tail if not sep or prefix == core else ''
    target, current = local(parent), local(caller)
    seen = set()
    while core and target and current and current not in seen and len(seen) < 32:
        seen.add(current)
        entry = wl.hc_json(['get', current], run)
        if local(entry.get('address')) != current or not entry.get('created_ms') or entry.get('state')!='live':
            break
        if current == target:
            return core + '/' + target, entry['created_ms'], target
        current = local(entry.get('parent'))
    if core and target and isinstance(scope,tuple) and len(scope)==2:
        import scheduled_tasks
        root,session=scope
        # Only the real shared observer and the target's independently signed live subscription
        # can bridge separate orchestrators. A CLI parent name or an environment flag is insufficient.
        if scheduled_tasks.observer_parent(Path(root),session)==target:
            entry=wl.hc_json(['get',target],run)
            if local(entry.get('address'))==target and entry.get('state')=='live' and entry.get('created_ms'):
                return core+'/'+target,entry['created_ms'],target
    raise ValueError('remote worker supervisor is outside the verified local caller ancestry')


def find_terminal(name, run):
    r = run(['hc', 'ls', '--json'], capture_output=True, text=True, timeout=30)
    try:
        terminals = json.loads(r.stdout or '{}').get('terminals', [])
    except ValueError:
        return None
    return next((t for t in terminals if t.get('name') == name), None)


def bound_terminal(name, machine, launch_id, run):
    """Return the exact birth on the selected native machine, using its core-qualified inventory address."""
    import worker_liveness as wl
    entries = wl.hc_json(['ls'], run, timeout=HC_READ_S).get('terminals', [])
    for entry in entries:
        address = entry.get('address', '')
        host, _, local = address.rpartition('/')
        if entry.get('name') != name or host != (machine or '') or not re.fullmatch(r't[0-9a-z]+',local):
            continue
        native = wl.hc_json(['get', address], run, timeout=HC_READ_S)
        if (native.get('address') in (local,address) and native.get('name') == name and native.get('created_ms')
                and (native.get('labels') or {}).get('launch_id') == launch_id):
            return dict(native, address=address, agent=entry.get('agent'))
    return {}


def same_parent(recorded, expected):
    """hc lists a parent on this core bare (`t19q`) and remote_parent names it `<core>/t19q`: one terminal, two
    spellings (24 Dec 2026: every remote start with --parent read as unverified). Another core's `x/t19q` never matches."""
    return recorded == expected or bool(expected) and recorded == expected.rpartition('/')[2]


def unverified_part(native, provider, expected_parent, parent_birth, parent_id, run):
    """The part of the started worker's identity that does not hold, or ''."""
    import worker_liveness as wl
    if not native:
        return 'no terminal with this launch id is listed'
    if not str(native.get('agent') or '').startswith(AGENT_KIND[provider]):
        return f'its agent is {native.get("agent") or "not named yet"}'
    if native.get('state') != 'live':
        return f'its state is {native.get("state")}'
    if expected_parent:
        if not same_parent(native.get('parent'), expected_parent):
            return f'its parent is {native.get("parent")}, not {expected_parent}'
        if wl.hc_json(['get', parent_id], run, timeout=HC_READ_S).get('created_ms') != parent_birth:
            return 'the birth of its parent did not read'
    return ''


def maybe_started(name, machine, why):
    """A start that may exist: a queue row it claimed is held, so nothing starts a second one."""
    return {'name': name, 'maybe_started': True,
            'error': f'maybe started, do not launch again: look at {machine} first ({why}; reconcile existing claim)'}


def started(name, provider, wait, run, sleep=time.sleep, lookup=None):
    """(ok, reason): the terminal shows provider's agent kind within wait seconds."""
    deadline = time.monotonic() + wait
    seen = None
    while True:
        seen = lookup() if lookup else find_terminal(name, run)
        agent = (seen or {}).get('agent') or ''
        if agent.startswith(AGENT_KIND[provider]):
            return True, ''
        if seen and seen.get('state') in ('exited', 'ended', 'dead'):
            return False, f'terminal ended before {AGENT_KIND[provider]} started (agent={agent or "none"})'
        if time.monotonic() >= deadline:
            return False, (f'no {AGENT_KIND[provider]} agent within {wait} s (agent={agent or "none"})' if seen
                           else f'no terminal named {name} within {wait} s')
        sleep(2)


def record(entry):
    git = Path.home() / '.agents' / '.git'
    path = (git if git.is_dir() else Path.home() / '.agents') / LOG
    try:
        with open(path, 'a') as f:
            f.write(json.dumps(entry) + '\n')
        return True
    except OSError:
        return False


def worker_level(args):
    """The worker's priority: --priority, else its --label's class, else None."""
    label = getattr(args, 'label', None)
    return getattr(args, 'priority', None) or (
        machine_allocator.classify_priority(label, machine_allocator.merge_order_prs(os.getcwd()))[0] if label else None)


def record_priority(args, boundary, now_ts=None):
    """Record the started worker's priority for its machine's hold file (machine_allocator.py hold-sync), matched there by its
    checkout path. Its heavy steps know it from its start (AGENT_TASK_PRIORITY)."""
    level, label = worker_level(args), getattr(args, 'label', None)
    if not level:
        return None
    now_ts = now_ts or time.time()
    name = (registry_machine(args.on) or {}).get('name') or 'here'
    rows = machine_allocator.set_worker_priority(machine_allocator.read_worker_priorities(now_ts), args.name, name,
                                                 level, now_ts, cwd=args.cwd, label=label, boundary=boundary)
    path = machine_allocator.worker_priorities_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    machine_allocator._write_rows(path, rows)
    return level


def receipt_path(name):
    import hashlib
    return Path.home() / '.agents' / 'state' / 'worker-launches' / (hashlib.sha256(name.encode()).hexdigest() + '.json')


def remember_launch(args, provider, run):
    """Private recovery context, bound to a native terminal birth and the actual dispatcher's address."""
    import atomic_file
    native = args.verified_terminal
    address = native['address']
    receipt = dict(name=args.name, address=address, created_ms=native.get('created_ms'),
                   caller=os.environ.get('HC_TERMINAL_ID'), native_parent=native.get('parent'),
                   launch_id=getattr(args,'launch_id',None),
                   parent=args.parent or os.environ.get('HC_TERMINAL_ID'), cwd=args.cwd,
                   on=args.on, provider=provider, brief=args.brief, boundary=getattr(args, 'boundary', None),
                   profile=(native.get('labels') or {}).get('profile'),
                  provider_why=getattr(args, 'provider_why', None), provider_words=getattr(args, 'provider_words', None),
                   project_cwd=getattr(args, 'project_cwd', args.cwd),
                   queue_constraints=getattr(args, 'queue_constraints', None),
                   needs=platform_need(args), placement_reason=getattr(args, 'reason', None),
                   session=os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('CODEX_THREAD_ID'),
                   recovery_root=getattr(args, 'recovery_root', args.name))
    if getattr(args, 'job', None):
        receipt['job'] = args.job
        receipt['queue_constraints'] = dict(receipt.get('queue_constraints') or {}, size=args.job)
    receipt['role'] = getattr(args, 'role', None) or agent_setup.infer_role(args.name, task_brief(args.brief))
    receipt['deep'] = getattr(args, 'deep', None)
    receipt['setting'] = agent_setup.model_policy()['roles'][receipt['role']] if provider == 'anthropic' else None
    receipt['task_tier'] = getattr(args, 'task_tier', None) or ('deep' if receipt['deep'] else None)
    path = receipt_path(address)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(receipt), mode=0o600)
    try:
        captured = capture_cleanup_receipt(args, receipt, run)
    except Exception:
        # Optional process evidence cannot invalidate the dispatcher's completed atomic write.
        captured = False
    if not captured:
        side = 'target' if '/' in address else 'local'
        print(f'worker_launch: {side} cleanup receipt unavailable; retain unproven orphan processes', file=sys.stderr)
    return receipt['needs']


def restore_launch(context,native,run):
    """Recover an admitted native start that preceded the dispatcher's receipt write."""
    from types import SimpleNamespace
    labels = native.get('labels') or {}
    if (not native.get('created_ms') or native.get('name') != context['name']
            or native.get('cwd') != context['cwd'] or not same_parent(native.get('parent'), context['native_parent'])
            or native.get('agent') != AGENT_KIND[context['provider']] or native.get('state') != 'live'
            or labels.get('launch_id') != context['launch_id'] or labels.get('profile') != context['profile']
            or native['address'].rpartition('/')[0] != context['native_target'][1]):
        raise ValueError('native terminal differs from the admitted launch context')
    args = SimpleNamespace(**context,verified_terminal=native)
    remember_launch(args,context['provider'],run)
    return json.loads(receipt_path(native['address']).read_text())


def capture_cleanup_receipt(args, receipt, run):
    """Capture process identity only on the machine that owns those PIDs."""
    if '/' not in receipt['address']:
        return store_local_receipt(receipt, run)
    ssh_on, herdr_on = getattr(args, 'native_target', None) or targets(args.on, run)
    home = remote_home(ssh_on, run)
    if not home:
        return False
    result = machine_allocator.run_hc(['hc', 'exec', '--on', herdr_on, '-i', 'python3',
                                       home + '/.agents/bin/worker_launch.py', 'receipt-store'], run,
                                      input=json.dumps(receipt), capture_output=True, text=True, timeout=15)
    return result.returncode == 0


def store_local_receipt(receipt, run=subprocess.run):
    """Capture only native, process-bound identity metadata on the machine that owns the PIDs."""
    import worker_liveness as wl
    import atomic_file
    if not isinstance(receipt, dict):
        return False
    address = str(receipt.get('address') or '').rsplit('/', 1)[-1]
    native = wl.hc_json(['get', address], run)
    if not address or not receipt.get('created_ms') or native.get('created_ms') != receipt['created_ms']:
        return False
    receipt = dict(receipt, address=address)
    evidence = local_process_evidence(native)
    if not evidence and (not receipt.get('launch_id') or (native.get('labels') or {}).get('launch_id') != receipt['launch_id']
                         or native.get('cwd') != receipt.get('cwd') or native.get('parent') != receipt.get('native_parent')):
        return False
    receipt.update(evidence)
    path = receipt_path(address)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(path, json.dumps(receipt), mode=0o600)
    return True


def local_process_evidence(native):
    import importlib.util
    import machine_status
    import supervisor
    pid = (native.get('foreground') or {}).get('pid') or native.get('pid')
    if not isinstance(pid, int) or pid <= 1:
        return {}
    processes = supervisor.ps_table()
    family = [pid, *[p['pid'] for p in supervisor.descendants(processes, pid)]]
    evidence = {'process_births': {str(p): birth for p in family if (birth := machine_status.process_birth(p))}}
    spec = importlib.util.spec_from_file_location('_launch_reaper', Path(__file__).with_name('session-reaper.py'))
    reaper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reaper)
    status = native.get('status') or {}
    agent = status.get('app') if isinstance(status, dict) else ''
    evidence['transcripts'] = [str(p) for p in reaper.worker_transcripts(native, agent)]
    return evidence


def recovery_source_matches(on, address, needs, run):
    """Prove the saved placement names the native source and admits its audited OS."""
    try:
        machine = machine_allocator.machine_alias(machine_allocator.read_registry(), on or 'here')
        if not machine or machine_allocator.audit_stale(machine):
            return False
        source_os = (machine.get('audit') or {}).get('os')
        if source_os not in ('macos', 'linux') or needs not in ('any', source_os):
            return False
        host = address.rpartition('/')[0]
        if machine.get('local'):
            return not host
        if not host:
            return False
        native, _ = machine_allocator.herdr_name(machine, machine_allocator.herdr_machines(run), run=run)
        return native == host
    except (OSError, ValueError, TypeError):
        return False


def recover_dispatch(address, message, run=subprocess.run):
    """Relaunch an owned, unchanged terminal, preserving the original task and new instruction.

    Never infer ownership from a short id or terminal age. Older unrecorded workers need explicit adoption.
    """
    import worker_liveness as wl
    native = wl.hc_json(['get', address], run)
    if '/' in address:
        if native.get('address') not in (address, address.rsplit('/', 1)[-1]):
            return {'relaunched': False, 'next': 'verify the native terminal address before recovery'}
    else:
        address = native.get('address') or address
    try:
        saved = json.loads(receipt_path(address).read_text())
    except (OSError, ValueError):
        saved = {}
    parent = os.environ.get('HC_TERMINAL_ID')
    session = os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('CODEX_THREAD_ID')
    if not (session and saved.get('session') == session and parent and saved.get('parent') == parent and native.get('parent') == parent and saved.get('created_ms')
            and saved.get('created_ms') == native.get('created_ms') and saved.get('name') == native.get('name')):
        return {'relaunched': False, 'next': 'relaunch after verifying the owner and original task; no matching owned launch receipt'}
    if native.get('state') != 'live':
        return {'relaunched': False, 'next': 'terminal already ended; inspect its existing successor before relaunch'}
    needs = saved.get('needs')
    if needs not in PLATFORM_NEEDS:
        return {'relaunched': False, 'next': 'verify the platform requirement before relaunching this worker'}
    if not recovery_source_matches(saved.get('on'), address, needs, run):
        return {'relaunched': False, 'next': 'verify the original machine and its platform against the saved requirement'}
    import supervisor
    import atomic_file
    recovery_root = saved.get('recovery_root') or saved['name']
    counter = receipt_path('restarts:' + parent + ':' + recovery_root)
    try:
        attempts = json.loads(counter.read_text())
    except (OSError, ValueError):
        attempts = []
    at = time.time()
    attempts = [t for t in attempts if at - t < supervisor.RESTART_PERIOD_H * 3600]
    if len(attempts) >= supervisor.RESTART_MAX:
        return {'relaunched': False, 'next': 'restart limit reached; take over the task and inspect the worker failure'}
    # A turn may have advanced during confirmation/retry. Recheck before terminating anything.
    screen = wl.hc_json(['read', address], run).get('text', '')
    status = native.get('status') or {}
    terminal = dict(native, agent=status.get('app') if isinstance(status, dict) else native.get('agent'))
    observed = wl.terminal_observation(terminal, screen)
    if observed['verdict'] in ('RUNNING', 'UNKNOWN'):
        return {'relaunched': False, 'next': 'worker is busy now; observe its turn before another dispatch'}
    counter.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(counter, json.dumps(attempts + [at]), mode=0o600)
    stopped = machine_allocator.run_hc(['hc', 'kill', address], run, capture_output=True, text=True, timeout=5)
    if stopped.returncode:
        return {'relaunched': False, 'next': 'relaunch blocked: owned terminal could not be stopped'}
    brief = (task_brief(saved['brief']) + '\n\nRecovery: resume the unfinished task from its checkout; inspect git status and '
             'existing results before repeating any step. Latest instruction: ' + message)
    args = argparse.Namespace(name=saved['name'] + '-resume-' + str(time.time_ns()), cwd=saved['cwd'],
                              on=saved.get('on'), parent=parent, boundary=None, brief=brief, wait=5,
                              recovery_root=recovery_root, placement_needs=needs,
                              role=saved.get('role'), task_tier=saved.get('task_tier'))
    if saved.get('provider_why') == HIS_WORDS:
        args.required_provider, args.provider_why = saved.get('provider'), HIS_WORDS
    rc, result = launch(args, run=run)
    return {'relaunched': rc == 0, 'successor': result.get('name'), 'next': 'observe successor progress and update the obligation owner'}


def sync_worker_catalog(on, boundary, run):
    if not on or boundary != 'work':
        return True
    docs = connector_fallback.registry.export_catalogs()
    if not docs:
        return True
    command = 'python3 ~/.agents/bin/connector_registry.py catalog-import'
    try:
        result = run(machine_allocator.ssh_argv(on, timeout=8) + [command], input=json.dumps(docs),
                     capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            connector_fallback.registry.record_delivery(on, docs)
        return result.returncode == 0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


REPORT_STEP = '\n\nWhere you report: '


def report_step(run, to=None):
    """Where a worker of an area lead or of the Orchestrator reports, as the last line of its brief: the role, never a terminal, so a lead
    that was replaced still gets it. A finding that changes the plan, a risk or a lead that doesn't answer goes to the Orchestrator too.
    `to` (work_queue.report_to) names who hears from a worker the queue starts by itself, which can be another than its parent."""
    import agent_roles

    def step(area, more=''):
        labels = dict(role=agent_roles.SUB, area=area, scope='config' if area == 'config' else '') if area else dict(role='orchestrator')
        return (REPORT_STEP + (f'the lead of area {area}' if area else 'the Orchestrator') + f', with `{agent_roles.way_to(labels)} "<text>"`, the same '
                f'on every machine. It reaches whoever holds that role now; KEPT means it is on its way.{more}'
                + (f' A finding that changes the plan, a risk, or no answer in 10 minutes also goes to the Orchestrator '
                   f'(`{agent_roles.way_to(dict(role="orchestrator"))}`).' if area else '') + ' Never to Simon.')
    if to:
        return step(to['area'])
    live = agent_roles.seats(run=run) if os.environ.get('HC_TERMINAL_ID') else None
    me = (live or {}).get('me') or {}
    if me.get('role') not in ('orchestrator', agent_roles.SUB):
        return ''
    if me['role'] == agent_roles.SUB:
        return step(me['area'])
    if not any(s['profile'] == me.get('profile') for s in live['subs'].values()):
        return ''
    return step('', ' It started you itself, an exception to each area starting its own workers: say so in your first report.')


def connector_brief(args):
    """The task, and the way to a service for a worker whose start gave none. 31 Dec 2026: the catalog's 13 kB stood in every launch
    command, Herdr holds that twice per worker and sends its whole list at each change: 250 kB a time from eight workers."""
    return task_brief(args.brief) + CATALOG_MARKER + ('\nBefore you reach a service: `python3 ~/.agents/bin/connector_registry.py '
                                                      'resolve <capability>` in the project folder.')


@contextlib.contextmanager
def update_admission(ssh_on, launcher):
    """Hold a bounded shared lease on the target until native worker liveness is established."""
    helper = str(Path(launcher).with_name('herdr_update.py'))
    # An older target has no updater and therefore no maintenance mutation to exclude.
    # Accept only that explicit absence; transport errors and broken helpers remain closed.
    bootstrap = ('import os,sys\np=os.path.expanduser(sys.argv[1])\n'
                 'if not os.path.isfile(p):\n print("legacy", flush=True)\n sys.exit(0)\n'
                 'os.execvp("python3", ["python3", p, "admission-lease"])')
    argv = ['python3', '-c', bootstrap, helper]
    proc = None
    ready = False
    try:
        if ssh_on:
            argv = machine_allocator.ssh_argv(ssh_on, timeout=8) + [shlex.join(argv)]
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True)
        ready = bool(select.select([proc.stdout], [], [], 15)[0]) and proc.stdout.readline().strip() in ('ready', 'legacy')
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    try:
        yield ready
    finally:
        if proc is not None:
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()  # only this launch's bounded helper, never a terminal or worker
                proc.wait(timeout=5)
            proc.stdout.close()


def destination_cwd(cwd, on, run, *, ssh_on=None):
    """Translate the caller's home-relative layout before reading a remote origin."""
    if not on:
        return str(Path(cwd).expanduser())
    if ssh_on is None:
        ssh_on, _ = targets(on, run)
    home = remote_home(ssh_on, run)
    if not home:
        raise ValueError(f'cannot resolve home on {on}')
    return home_relative_cwd(cwd, home)


def home_relative_cwd(cwd, home):
    if cwd == '~' or cwd.startswith('~/'):
        return str(Path(home) / cwd[2:]) if cwd != '~' else home
    try:
        relative = Path(os.path.abspath(cwd)).relative_to(Path.home())
    except ValueError:
        try:
            relative = Path(cwd).resolve().relative_to(Path.home().resolve())
        except ValueError:
            return cwd
    return str(Path(home) / relative)


def foreign_checkout(cwd):
    if Path(cwd).exists():
        return None
    return re.fullmatch(r'/home/[^/]+/(dev/(?:[^/]+/)?([^/]+))/?',cwd)


def registered_origin(name):
    """Resolve only exact project names or origin slugs from the private connector registry."""
    import monitoring_only
    roots = connector_fallback.registry.load_all()
    found = []
    for root in roots:
        for project, record in ((root.get('index') or {}).get('projects') or {}).items():
            origins={}
            for value in record.get('match',[]):
                if not isinstance(value,str):continue
                slug=monitoring_only.repo_slug(value) or value
                if re.fullmatch(r'[\w.-]+/[\w.-]+',slug):
                    origins.setdefault(slug.casefold(),value if monitoring_only.repo_slug(value) else 'https://github.com/'+slug)
            matches = [value for slug,value in origins.items() if slug.casefold()==name.casefold() or
                       ('/' not in name and name.casefold() in (project.casefold(),slug.split('/')[1].casefold()))]
            found.extend(matches)
    if len(found)!=1:
        raise ValueError('repository must identify one exact registered GitHub project')
    return found[0]


def same_origin(left, right):
    import monitoring_only
    slug = monitoring_only.repo_slug(left)
    other = monitoring_only.repo_slug(right)
    return bool(left and (left == right or slug and other and slug.casefold() == other.casefold()))


def registered_checkout(origin, ssh_on, run):
    """Inspect the chosen host's existing main checkouts under its normal ~/dev layout."""
    import monitoring_only
    slug = monitoring_only.repo_slug(origin)
    if ssh_on:
        command = 'python3 -B ~/.agents/bin/repo_freshness.py locate '+shlex.quote(slug)
        reply = on_machine(ssh_on, command, run)
        cwd = (reply.stdout or '').strip() if reply else ''
        if not cwd or not Path(cwd).is_absolute() or '\n' in cwd:
            raise ValueError(f'expected one verified checkout of {slug} on the selected machine')
        return cwd
    import repo_freshness
    return str(repo_freshness.locate(slug))


def release_launch_reservation(args, force=False):
    """Release only this logical launch's charge, before a proven-not-started provider is placed again."""
    if not getattr(args, 'owns_reservation', False) and not force:
        return
    path = machine_allocator.reservations_path()
    if path.exists():
        with open(str(path)+'.lock','a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            rows = machine_allocator._rows(time.time())
            kept = [r for r in rows if (r.get('task') or {}).get('launch_id') != args.launch_id]
            if len(kept) != len(rows):
                machine_allocator._write_rows(path,kept)
    args.owns_reservation = False


def launch(args, run=subprocess.run, sleep=time.sleep, *, placement=None, before_start=None, parent_scope=None):
    args = copy.copy(args)
    import session_rotate
    if session_rotate.restart_running():  # every terminal keeps its own worker: a launch now is a duplicate
        return 75, {'name': args.name, 'error': 'session_rotate.py restart-all is restarting every terminal; retry '
                                                'when state/quota/restart-all.json is gone'}
    args.brief = agent_setup.worker_brief_task(args.brief)
    args.launch_id = getattr(args, 'launch_id', None) or uuid.uuid4().hex
    args.owns_reservation = False
    args.__dict__.pop('placed_provider', None)
    args.parent_scope=parent_scope
    def starting():
        if before_start:
            before_start()
        args.owns_reservation = False  # A native start may now exist; retain its charge.
    try:
        return launch_worker(args,run,sleep,placement,starting)
    finally:
        release_launch_reservation(args)


PR_NAMED = re.compile(r'https://github\.com/[\w.-]+/[\w.-]+/pull/\d+|(?<![\w/#])#\d{2,5}\b|\bPR[ -]?\d{2,5}\b')
PR_IN_NAME = re.compile(r'(?<=-)\d{3,5}\b')
PR_READS = 6
STORED_DATA_PATH = re.compile(r'(^|/)(migrations?|db)/|\.sql$', re.I)


def deep_pr(args, text, run):
    """'<PR>: <path>' for a PR the task names that changes money, access or stored-data code, else None.

    The path patterns are the landing gate's own. A PR gh cannot read counts as deep: quality comes before cost.
    A number that is no PR in this repository does not. The repository is the launch's own, never the launcher's
    checkout: --repo and a remote launch have no local folder."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('pr_landing_gate', Path(__file__).resolve().parent / 'pr-landing-gate.py')
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    cwd = args.cwd if args.cwd and Path(args.cwd).is_dir() else None
    slug = repo_slug(getattr(args, 'repo', None)) or repo_slug(getattr(args, 'project_origin', None))
    named = [pr if '/' in pr else '#' + re.sub(r'\D', '', pr)
             for pr in PR_NAMED.findall(text) + PR_IN_NAME.findall(args.name or '')]
    named = list(dict.fromkeys(named))
    for pr in named[:PR_READS]:
        if '/' not in pr and not cwd and not slug:
            return f'{pr}: files unread (no repository to read it from)'
        where = ['-R', slug] if slug and '/' not in pr else []
        try:
            got = run(['gh', 'pr', 'view', pr.lstrip('#'), *where, '--json', 'files', '--jq', '.files[].path'],
                      capture_output=True, text=True, timeout=15, cwd=cwd)
        except (OSError, subprocess.SubprocessError) as exc:
            return f'{pr}: files unread ({type(exc).__name__})'
        if got.returncode:
            if 'Could not resolve to a PullRequest' in (got.stderr or ''):
                continue
            return f'{pr}: files unread'
        for path in got.stdout.splitlines():
            if not gate.NOT_SERVED.search(path) and (
                    gate.PAYMENT_PATH.search(path) or gate.AUTH_PATH.search(path) or STORED_DATA_PATH.search(path)):
                return f'{pr}: {path}'
    return f'{len(named)} PRs named: files unread past the first {PR_READS}' if len(named) > PR_READS else None


def repo_slug(value):
    """'owner/repo' from a GitHub origin URL or an owner/repo argument; None for a registered project name."""
    m = re.fullmatch(r'(?:(?:https://|ssh://)?(?:[^@/\s]+@)?github\.com[:/])?([\w.-]+/[\w.-]+?)(?:\.git)?/?', value or '')
    return m[1] if m else None


def worker_role(args, run):
    """(role, deep reason). --role wins; else name and brief decide (contracts/model_policy.json), and money, access
    or stored-data work goes to the lead tier by itself: named in the text or a brief file, by --task-tier deep, or
    by the files of a PR the task names."""
    if getattr(args, 'role', None):
        return args.role, None
    text = agent_setup.worker_task_text(task_brief(args.brief))
    try:
        text += ''.join('\n' + body for _, body in brief_files(text))
    except ValueError:
        pass  # an oversized brief file: the launch itself refuses or keeps it local
    policy = agent_setup.model_policy()
    role = agent_setup.named_role(args.name, text, policy)
    lifted = agent_setup.deep_role(role, policy)
    if lifted == role:
        return role, None
    reason = ('--task-tier deep' if getattr(args, 'task_tier', None) == 'deep'
              else agent_setup.deep_text(f'{args.name}\n{text}', policy) or deep_pr(args, text, run))
    return (lifted, reason) if reason else (role, None)




def launch_worker(args, run, sleep, placement, before_start):
    original = copy.copy(args)  # restore source checkout, explicit target and task text before another provider's placement
    args.role, args.deep = worker_role(args, run)
    if bare_macos_preference(args):
        args.needs = 'any'
        print('worker_launch: --needs macos names no Mac-only operation or home-only login; use normal fleet placement', file=sys.stderr)
    args.placement_needs = platform_need(args)
    requested_repo = getattr(args,'repo',None)
    cwd = str(Path(args.cwd or '.').expanduser())
    args.cwd = cwd
    args.project_cwd = cwd
    if args.on in ('local', 'mac') and not machine_allocator.machine_alias(machine_allocator.read_registry(), args.on):
        args.on = 'here'   # this computer, unless a registered machine has that name
    explicit = args.on is not None
    args.placement_on = args.on
    if args.on == 'here':
        args.on = None
    ident = identity()
    fallback_source = getattr(args, 'fallback_source', None)
    try:
        requested_dest = placement is not None or (explicit and args.on and Path(cwd).is_absolute())
        # A destination-only Linux path identifies a registered checkout without a local Git probe.
        remote_layout = None if requested_dest or fallback_source else foreign_checkout(cwd)
        foreign_home = remote_layout is not None
        if fallback_source:
            expected_origin, boundary = fallback_source
        elif requested_repo or foreign_home:
            expected_origin = registered_origin(requested_repo or remote_layout[2])
            boundary = boundaries.profiles(ident)[boundaries.profile_of(expected_origin,'',ident)]['class']
        else:
            if not requested_dest:
                args.cwd = os.path.abspath(cwd)
            initial_ssh = ((registry_machine(args.on) or {}).get('ssh') or args.on) if requested_dest and args.on else None
            if requested_dest and args.on and placement is None:
                args.cwd = destination_cwd(args.cwd,args.on,run,ssh_on=initial_ssh)
            expected_origin = checkout_origin(args.cwd,initial_ssh,run,strict=True)
            boundary = boundaries.profiles(ident)[boundaries.profile_of(expected_origin,args.cwd,ident)]['class']
    except (ValueError,OSError) as exc:
        return 2, {'name': args.name, 'error': str(exc)}
    if getattr(args, 'boundary', None) and args.boundary != boundary:
        return 2, {'name': args.name, 'error': f'--boundary {args.boundary} but the repo at {args.cwd} is {boundary}'}
    args.placement_profile = boundaries.profile_of(expected_origin, args.cwd, ident)
    if placement is None:
        by_name(args)
        rc, pick, reason = place_worker(args, boundary)
    else:
        # Supplied only by work_queue's locked, freshly scored claim. The CLI cannot inject a pick.
        rc, pick, reason = 0, placement, 'fresh queue placement and reservation'

    def not_placed(rc, reason):
        print(f'placement: none reason={reason}', file=sys.stderr)
        result = {'name': args.name, 'error': reason}
        if rc == machine_allocator.BUSY:
            providers = provider_choice(args)
            if args.provider_why in (HIS_WORDS, ROLE_NEEDS):
                result['pin'] = {'agent': AGENT_KIND[providers[0]], 'agent_why': args.provider_why}
            try:
                source = (registered_checkout(expected_origin, None, run) if requested_repo or foreign_home else requested_cwd)
            except (OSError, ValueError):
                result['queue_error'] = 'verified source checkout unavailable; capacity remains busy'
            else:
                if source:
                    result['queue_context'] = dict(cwd=source, boundary=boundary, project_origin=expected_origin)
        return rc, result

    requested_cwd = args.cwd   # args.cwd moves to the picked machine below; a queued row keeps the source
    if rc:
        return not_placed(rc, reason)
    args.on = None if pick['local'] else pick['name']
    print(f'placement: {pick["name"]} reason={reason}', file=sys.stderr)
    try:
        # A queue claim or reservation can precede a sleep order.
        current = machine_allocator.machine_alias(machine_allocator.read_registry(), pick['name'])
        if current and machine_allocator.quiet_active(current.get('_quiet_order')):
            return machine_allocator.BUSY, {'name': args.name, 'error': 'machine quiet by verified sleep order'}
        ssh_on, herdr_on = targets(args.on, run)
        args.native_target = (ssh_on,herdr_on)
        if fallback_source or requested_repo:
            args.cwd = registered_checkout(expected_origin,ssh_on,run)
        elif foreign_home:
            args.cwd = destination_cwd('~/'+remote_layout[1],args.on,run,ssh_on=ssh_on)
        elif not requested_dest:
            args.cwd = destination_cwd(args.cwd,args.on,run,ssh_on=ssh_on)
        actual_origin = checkout_origin(args.cwd,ssh_on,run,strict=True)
        if not same_origin(expected_origin,actual_origin):
            raise ValueError('selected checkout origin differs from the requested project')
        # Keep the selected registry identity for routing after proving that the actual
        # checkout is the same GitHub repository, including SSH/HTTPS origin spellings.
        profile = boundaries.profile_of(expected_origin,args.cwd,ident)
    except (ValueError,OSError) as exc:
        return 2, {'name': args.name, 'error': str(exc)}
    if getattr(args,'required_profile',None) and profile != args.required_profile:
        return 2, {'error':'source and destination credential profiles differ'}
    target_boundary = boundaries.profiles(ident)[profile]['class']
    if target_boundary != boundary:
        return 2, {'name': args.name, 'error': f'placed {boundary} task but the repo at {args.cwd} is {target_boundary}'}
    boundary = target_boundary
    args.boundary = boundary
    args.project_origin = expected_origin
    if fallback_source or requested_repo or foreign_home:
        args.project_cwd = args.cwd
    if getattr(args, 'boundary', None) and args.boundary != boundary:
        return 2, {'name': args.name, 'error': f'--boundary {args.boundary} but the repo at {args.cwd} is {boundary}'}
    if not sync_worker_catalog(ssh_on, boundary, run):
        return 2, {'name': args.name, 'error': 'work connector metadata sync failed; no worker started'}
    if ssh_on:
        try:
            args.brief = inline_brief_files(args.brief)
        except ValueError as exc:
            return 2, {'name': args.name, 'error': str(exc)}
    if ssh_on and platform_need(args) == 'any' and has_mac_step(args.brief) and MAC_STEP not in args.brief:
        args.brief += MAC_STEP
    if ssh_on and config_draft(args) and CONFIG_STEP not in args.brief:
        args.brief += CONFIG_STEP
    if REPORT_STEP not in args.brief:
        args.brief += report_step(run, getattr(args, 'report_to', None))
    args.brief = connector_brief(args)
    if not os.environ.get('WORKER_SUCCEEDS'):
        # hc keeps a name unique per machine only, so a second launch could start a twin on another one.
        import worker_liveness as wl
        twin = next((t for t in wl.hc_json(['ls'], run, timeout=HC_READ_S).get('terminals', [])
                     if t.get('name') == args.name and t.get('state') == 'live'), None)
        if twin:
            return 2, {'name': args.name, 'error': f'a live terminal already has this name ({twin.get("address")}); '
                                                   'do not launch again, message it with hc send'}
    tried = list(getattr(args, 'prior_provider_failures', []) or [])
    stops, waiting = getattr(args, 'box_stops', None) or {}, []
    providers = provider_choice(args)
    placed = getattr(args, 'placed_provider', None) or next((p for p, agent in AGENT_KIND.items()
              if agent == (pick.get('login') or {}).get('agent')), None) or providers[0]
    for provider in [placed]:
        if provider in stops:   # this box's own login is at its stop: a fall-through never starts there
            waiting.append(stops[provider])
            tried.append({'provider': provider, 'reason': stops[provider]})
            print(f'worker_launch: {provider} skipped for {args.name}: {stops[provider]}', file=sys.stderr)
            continue
        launcher = launcher_path(provider, ssh_on, run)
        environment = profile_env(profile, AGENT_KIND[provider], ssh_on, ident, run)
        readiness_reasons = []
        available = provider_available(provider, launcher, herdr_on, environment, run, reasons=readiness_reasons)
        if available is None:
            return 2, {'name':args.name,'error':'cannot verify provider executable on selected native machine'}
        selected_plan = pick.get('balance_plan') or {}
        admission_key = pick.get('account_login') or {}
        checked_plan = selected_plan if selected_plan.get('provider') == provider else (
            dict(admission_key, provider=provider) if admission_key and (pick.get('login') or {}).get('agent') == AGENT_KIND[provider] else {})
        problem = login_problem(provider, boundary, ssh_on, ident, run, profile, selected_plan=checked_plan, herdr_on=herdr_on) if available else (
            readiness_reasons[0] if readiness_reasons else 'provider executable or launcher missing on selected machine')
        if problem:
            tried.append({'provider': provider, 'reason': problem})
            print(f'worker_launch: {provider} skipped for {args.name}: {problem}', file=sys.stderr)
            continue
        if provider == 'anthropic':
            digest = hashlib.sha256(args.brief.encode()).hexdigest()
            environment.append(f'AGENT_CLAUDE_FIRST_TASK={args.launch_id}:{digest}')
        cmd = ['hc', 'run', '--bg', '--name', args.name, '--cwd', args.cwd]
        if args.on:
            cmd += ['--on', herdr_on]
        client_env = {}
        expected_parent = None
        if args.parent and ssh_on:
            try:
                expected_parent, parent_birth, parent_id = remote_parent(args.parent, run,scope=args.parent_scope)
            except ValueError as exc:
                return 2, {'name': args.name, 'error': str(exc)}
            if os.environ.get('HC_TERMINAL_ID') != parent_id:
                client_env['env'] = dict(os.environ, HC_TERMINAL_ID=parent_id)
        elif args.parent:
            cmd += ['--parent', args.parent]
        import agent_door
        mine, lead = os.environ.get('HC_TERMINAL_ID', ''), (getattr(args, 'report_to', None) or {}).get('address')
        other = bool(lead) and lead not in (mine, args.parent)   # who leads is a label: Herdr sets a parent only at the start (agent_roles.led_by)
        scope = ['--label', 'lead=' + lead] if other else ['--label', 'scope=config'] if agent_door.who(mine).get('scope') == 'config' else []
        named = any(pair.startswith(boundaries.LOGIN_ENV['claude'] + '=') for pair in environment)
        unset = [] if ssh_on or named else default_login(provider)
        # A kept worker comes back after a restart of its machine (tab_resume.py). Codex reports no command on a login of its own, so it
        # would come back as an empty shell and its lead would never hear that it ended.
        cmd += ['--label', 'launch_id=' + args.launch_id, '--label', 'profile=' + profile, *scope,
                *(['--keep'] if provider == 'anthropic' else []), '--outlive-parent', 'env', *unset, 'AGENT_DELEGATED_WORKER=1',
                'AGENT_WORKER_LAUNCH_ID=' + args.launch_id, 'AGENT_WORKER_ROLE=' + args.role,
                'AGENT_WORKER_BRIEF_SHA256=' + hashlib.sha256(' '.join(args.brief.lower().split()).encode()).hexdigest(),
                *(['AGENT_TASK_PRIORITY=' + level] if (level := worker_level(args)) else []),
                *environment, launcher, *agent_setup.launch_flags(provider, args.role),
                *(WORKER_COMPACT if provider == 'anthropic' and args.role not in LEAD_ROLES else []),
                args.brief]
        with machine_allocator.start_order_guard(pick['name']) as allowed, update_admission(ssh_on, launcher) as admitted:
            if not allowed:
                return 75, {'name':args.name,'error':'machine quiet before native start'}
            import session_rotate
            if session_rotate.restart_running():  # it began while this launch was choosing a machine
                return 75, {'name': args.name, 'error': 'session_rotate.py restart-all started; retry when it ends'}
            if not admitted:
                return 75, {'name': args.name, 'error': 'Herdr maintenance or admission unavailable; retry placement later'}
            if getattr(args,'persist_start',None):
                args.persist_start(dict(name=args.name,cwd=args.cwd,parent=args.parent,native_parent=expected_parent,
                                        parent_birth=parent_birth,on=args.on,provider=provider,profile=profile,
                                        boundary=boundary,brief=args.brief,needs=platform_need(args),
                                        queue_constraints=args.queue_constraints,launch_id=args.launch_id,
                                        native_target=args.native_target,reason=args.reason))
            if before_start:
                before_start()
            try:
                r = machine_allocator.run_hc(cmd, run, capture_output=True, text=True, timeout=60, **client_env)
            except (OSError, subprocess.TimeoutExpired):
                return 1, maybe_started(args.name, pick['name'], 'native start outcome unavailable')
            if r.returncode != 0:
                ok, reason = False, ('hc run failed: ' + ((r.stderr or r.stdout or '').strip().splitlines() or ['?'])[-1])[:200]
            else:
                ok, reason = started(args.name, provider, args.wait, run, sleep,
                                     lambda: bound_terminal(args.name, herdr_on if ssh_on else None, args.launch_id, run))
        native = bound_terminal(args.name, herdr_on if ssh_on else None, args.launch_id, run)
        if r.returncode or not ok:
            # A native spawn rejection proves the process did not start. Any ambiguous response
            # keeps this claim outstanding and cannot authorize closing a same-name terminal.
            try:
                error = json.loads(r.stderr or r.stdout or '{}').get('error', {})
            except (ValueError, AttributeError):
                error = {}
            if not isinstance(error,dict):
                error = {}
            if error.get('kind') == 'spawn_failed' and not native and getattr(args, 'required_provider', None):
                return 1, {'name':args.name,'error':reason,'spawn_refused':True}
            if error.get('kind') != 'spawn_failed' or native:
                return 1, maybe_started(args.name, pick['name'], reason or 'native start unverified')
        if ok:
            deadline = time.monotonic() + BIRTH_WAIT_S
            for look in range(BIRTH_WAIT_S // BIRTH_LOOK_S + 1):
                if look:   # the same worker again, never a second start
                    sleep(BIRTH_LOOK_S)
                    native = bound_terminal(args.name, herdr_on if ssh_on else None, args.launch_id, run)
                wrong = unverified_part(native, provider, expected_parent, parent_birth if expected_parent else None,
                                        parent_id if expected_parent else None, run)
                if not wrong or time.monotonic() >= deadline:
                    break
            if wrong:
                return 1, maybe_started(args.name, pick['name'], 'native worker birth unverified: ' + wrong)
            if tried:
                args.provider_why = '; '.join('%s skipped: %s' % (t['provider'], t['reason']) for t in tried)
                if checked_plan.get('provider') == provider:
                    args.provider_why += '; ' + balance_why(provider, checked_plan)
            elif checked_plan.get('provider') == provider and str(args.provider_why).startswith('first in the balance'):
                args.provider_why = balance_why(provider, checked_plan)
            args.verified_terminal = native
            receipt_needs = None
            try:
                receipt_needs = remember_launch(args, provider, run)
            except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
                print('worker_launch: worker started; recovery receipt could not be saved; observe this terminal before any retry', file=sys.stderr)
            result = {'name': args.name, 'on': args.on or 'here', 'provider': provider, 'provider_why': args.provider_why,
                      'balance_plan': selected_plan if selected_plan.get('provider') == provider else {},
                      'boundary': boundary, 'profile': profile, 'role': args.role, 'deep': args.deep,
                      'fallback_from': tried}
            result['address'] = native['address']
            if result['address']:
                print('worker address: ' + result['address'], file=sys.stderr)
            level = record_priority(args, boundary)
            if level:
                result['priority'] = level
            if tried:
                record(dict(result, at=dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')))
            try:
                machine_allocator.log_rows([dict(t='placement', phase='started', at=machine_allocator.now(),
                    epoch=time.time(), machine=pick['name'], os=pick.get('os'),
                    expected_throughput=pick.get('expected_throughput'), free_cores=pick.get('free_cores'),
                    finish_s=pick.get('finish_s'), soonest_s=pick.get('soonest_s'),
                    boundary=boundary, provider=provider, provider_why=args.provider_why, launch_id=args.launch_id,
                    balance_plan=selected_plan if selected_plan.get('provider') == provider else {},
                    selected_plan_eligible=True if selected_plan.get('provider') == provider else None,
                    placement_needs=args.placement_needs, receipt_needs=receipt_needs,
                    platform_receipt_matches=receipt_needs == args.placement_needs,
                    **getattr(args, 'placement_evidence', {}))])
                machine_allocator.schedule_outcome_scan()
            except Exception as exc:
                print('worker_launch: worker is live; outcome recording needs repair: '+type(exc).__name__,file=sys.stderr)
            return 0, result
        tried.append({'provider': provider, 'reason': reason})
        print(f'worker_launch: {provider} did not start {args.name}: {reason}; trying the next provider',
              file=sys.stderr)
    remaining = providers[providers.index(placed)+1:] if placed in providers else []
    if remaining:
        # No worker may exist on this path: ambiguous native starts already returned above.
        release_launch_reservation(args, force=True)
        following = copy.copy(original)
        following.providers = remaining
        following.provider_why = args.provider_why
        following.provider_words = getattr(args, 'provider_words', None)
        following.prior_provider_failures = tried
        if placement is None and explicit:
            following.fallback_on = pick['name']
        elif placement is not None:
            following.on = (getattr(args, 'queue_constraints', None) or {}).get('machine')
            following.fallback_on = following.on
            following.fallback_source = (expected_origin, boundary)
        return launch(following, run=run, sleep=sleep, before_start=before_start, parent_scope=args.parent_scope)
    if waiting:   # nothing else started either: the work waits for quota, as when no box has any
        return not_placed(machine_allocator.BUSY, '; '.join('%s: %s' % (t['provider'], t['reason']) for t in tried))
    record({'name': args.name, 'on': args.on or 'here', 'provider': None, 'fallback_from': tried,
            'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')})
    return 1, {'name': args.name, 'provider': None, 'fallback_from': tried}



def by_name(args):
    """Notes and says where a start by name stands in the order of value; it never waits. A restart, a takeover and machine setup
    are no new work."""
    if not getattr(args, 'by_name', None) or getattr(args, 'setup', False) or os.environ.get('WORKER_SUCCEEDS'):
        return
    import work_queue
    args.value_evidence, args.past_queue, note = work_queue.start_by_name(
        dict(label=args.label or args.name, name=args.name, brief=args.brief, cwd=args.cwd, priority=args.priority),
        args.by_name['terms'], args.past_queue, args.by_name['claim'])
    if args.past_queue in work_queue.BREAKS:
        args.priority = 'live'
    if note:
        print('worker_launch: ' + note, file=sys.stderr)


def queue_when_full(args, result, brief, claimed=None):
    """Accept BUSY as queued only after the launch verified its source identity. Refusals are never queued."""
    if getattr(args, 'setup', False) or os.environ.get('WORKER_SUCCEEDS'):
        return None
    import agent_roles
    import work_queue
    caller = os.environ.get('HC_TERMINAL_ID')
    live = agent_roles.seats() if caller else None
    lead = live['subs'].get(agent_roles.area_of(caller, live)) if live else None   # its area, while it lives: a later lead gets the report
    asked = dict(asked_by=caller, asked_area=(lead or {}).get('area', ''), not_started=str(result.get('error') or 'capacity busy')[:300],
                 past_queue=getattr(args, 'past_queue', None), **result.pop('pin', {}))
    if claimed:
        return dict(label=claimed, state=work_queue.mark_asked(claimed, asked), created=False)
    context = result.get('queue_context')
    if not isinstance(context, dict) or not context.get('cwd') or not context.get('boundary'):
        return None
    pin = getattr(args, 'placement_on', None)
    pin = None if pin == 'here' else pin
    try:
        text = inline_brief_files(brief)
    except ValueError:   # a named file too large to travel: the row waits for this machine, where it can be read
        here = machine_allocator.machine_alias(machine_allocator.read_registry(), 'here')
        if pin or not here:
            raise
        text, pin = brief, here['name']
    return work_queue.enqueue_busy_launch(dict(
        asked, label=args.label or args.name, cwd=context['cwd'], project_root=context['cwd'],
        boundary=context['boundary'], project_origin=context.get('project_origin'),
        brief=text, size=getattr(args, 'job', None) or machine_allocator.job_size(agent_setup.worker_task_text(task_brief(brief))),
        platform=platform_need(args), where='mac' if platform_need(args) == 'macos' else 'any',
        priority=args.priority or machine_allocator.classify_priority(args.label or args.name)[0],
        kind='general', role=getattr(args, 'role', None),
        task_tier=getattr(args, 'task_tier', None),
        **({'machine': pin} if pin else {})))

def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ['receipt-store']:
        try:
            saved = store_local_receipt(json.load(sys.stdin))
        except (OSError, ValueError, TypeError):
            saved = False
        print(json.dumps({'saved': saved}))
        return 0 if saved else 1
    if argv[:1] == ['relaunch']:
        p = argparse.ArgumentParser(description='Recover a worker after unconfirmed delivery; recheck ownership first.')
        p.add_argument('address')
        p.add_argument('--message', required=True)
        a = p.parse_args(argv[1:])
        result = recover_dispatch(a.address, a.message)
        print(json.dumps(result))
        return 0 if result['relaunched'] else 1
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--name', required=True)
    source=p.add_mutually_exclusive_group(required=True)
    source.add_argument('--cwd',help='source checkout or absolute checkout path on the requested host')
    source.add_argument('--repo',help='registered project name or owner/repository; resolve its checkout on the selected host')
    p.add_argument('--on', help='requested machine, checked against allocator placement; default: omit')
    p.add_argument('--reason', help='why --on names another machine than the pick, with one of the words %s; logged' % ', '.join(REASON_WORDS))
    p.add_argument('--setup', action='store_true', help='setup/verification work may run before a machine is ready')
    p.add_argument('--needs', choices=PLATFORM_NEEDS,
                   help='a real platform requirement, never a way to spare a machine (a bare linux is ignored); default '
                        'inferred from the brief (native tools/home config need macOS)')
    p.add_argument('--parent')
    p.add_argument('--wait', type=int, default=60)
    p.add_argument('--wait-min', type=float, default=0.5,
                   help='placement headroom wait in minutes before cool-orchestrator spill (default: 0.5)')
    p.add_argument('--boundary', choices=('work', 'personal'),
                   help="the placement's login boundary; refused when the repo's own boundary differs")
    p.add_argument('--priority', choices=machine_allocator.PRIORITIES,
                   help="the task's class from place; a capped machine's heavy-step hold lets higher classes go first")
    p.add_argument('--past-queue', help='why this goes before waiting work worth more, in a few words; logged. production-break and money-fault go first of all')
    p.add_argument('--his-words', default='', help='with --provider: his own typed words, found again in his messages')
    p.add_argument('--provider', choices=('openai', 'anthropic'),
                   help='only with --his-words that name it: else the balance between the subscriptions decides')
    p.add_argument('--required-provider', choices=('openai', 'anthropic'), help=argparse.SUPPRESS)  # subscription_switch.py's successor
    p.add_argument('--label', help='the task label (classified when --priority is absent; merge orders count)')
    p.add_argument('--role', choices=sorted(agent_setup.model_policy()['roles']),
                   help='sets model and effort (contracts/model_policy.json); default inferred from name and brief')
    p.add_argument('--job', choices=('small', 'big'), help='declared execution size; default: infer from brief')
    p.add_argument('--task-tier', choices=('hotfix', 'light', 'standard', 'deep'),
                   help="the task's change tier, so kpi.py models compares like with like")
    p.add_argument('brief')
    args = p.parse_args(argv)
    args.brief = agent_setup.worker_brief_task(args.brief)
    if not os.environ.get('WORKER_SUCCEEDS'):
        args.required_provider = None   # only a start that takes over from a session is bound to one
    args.provider_why = CONTINUES if args.required_provider else ''
    if bare_macos_preference(args):
        args.needs = 'any'
        print('worker_launch: --needs macos names no Mac-only operation or home-only login; use normal fleet placement', file=sys.stderr)
    if bare_linux_preference(args):
        args.needs = 'any'   # never None: the brief would be read again and could turn a job said to be Linux into Mac-only
        print('worker_launch: --needs linux ignored: the brief names no Linux work, so any machine with room and quota '
              'takes it (add --reason "<the Linux need>" when there is one)', file=sys.stderr)
    # A hand launch of queued work claims that queue row, so the queue never starts a second copy; an owned row
    # refuses (2026-12-21: team-testers-split parked, launched by hand, then launched again from the queue).
    import work_queue
    terms = work_queue.agent_terminals(timeout=10, every_label=True, unread=None)
    try:
        token, row = work_queue.claim_for_hand_launch(args.name, args.label, args.brief, terms,
                                                       cwd=args.cwd and os.path.abspath(os.path.expanduser(args.cwd)),
                                                       succeeds=os.environ.get('WORKER_SUCCEEDS'),
                                                       parent=os.environ.get('HC_TERMINAL_ID'))
    except ValueError as exc:
        print(json.dumps({'name': args.name, 'error': str(exc)}))
        return 2
    if row:
        print(f'worker_launch: claimed queue row "{row}" for {args.name}', file=sys.stderr)
    rc, result = 1, {'name': args.name, 'error': 'launch interrupted'}
    original_brief = args.brief
    args.by_name = dict(terms=terms, claim=token)
    try:
        rc, result = launch(args)
    finally:
        if token:
            work_queue.finish_hand_launch(token, result.get('address') if rc == 0 else None,
                                          result['error'] if result.get('maybe_started') else None)
    said = None
    if rc == machine_allocator.BUSY:
        said = 'nothing will start it by itself; run this launch again'
        try:
            queued = queue_when_full(args, result, original_brief, row if token else None)
        except (OSError, ValueError, RuntimeError) as exc:
            result['queue_error'] = str(exc)[:200]
        else:
            if queued:
                result.update(queued=queued['label'], queue_state=queued['state'])
                result.pop('queue_context', None)
                result['capacity_reason'] = result.pop('error', 'capacity busy')
                rc, said = 0, None
                if queued['state'] == 'queued':
                    minutes = work_queue.late_minutes(args.priority or machine_allocator.classify_priority(args.label or args.name)[0])
                    said = ('it is in the work queue, which starts it by itself once its turn comes and a machine has room, '
                            'also while the queue is paused' + (f'; you get one message if it has not started in {minutes} min'
                                           if os.environ.get('HC_TERMINAL_ID') else ''))
                else:
                    result['next'] = 'accepted in the work queue; its row is already ' + queued['state']
    if said:
        why = result.get('capacity_reason') or result.get('error') or 'capacity busy'
        result.update(started=False, next=f'NOT STARTED: {why}; {said}')
    print(json.dumps(result), flush=True)
    if said:   # on stderr, after the JSON: callers read the last stdout line as the result
        print(f'NOT STARTED: {args.name}: {why}; {said}', file=sys.stderr, flush=True)
    return rc


if __name__ == '__main__':
    sys.exit(main())
