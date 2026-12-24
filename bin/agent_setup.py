#!/usr/bin/env python3
"""Inherit the current chat provider before launching a delegated workflow.

Every delegated worker's model resolves to the current model of its TIER by a live check at
dispatch time (resolve_tier), never a pinned version or family name. Claude resolves by CLI alias;
OpenAI resolves by rank in the live Codex model cache. This is the one resolver both providers use.
"""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

# Complexity mapping (the only place this is decided):
#   small  - mechanical, high-volume fan-out: one unambiguous rule, no judgement required.
#   mid    - substantive implementation edits: the default worker tier.
#   top    - orchestration and judgement only: never implements.
#   design - GPT-orchestrated design discovery, mockups and visual judgement; routed to Claude's
#            design tier regardless of which provider is orchestrating.
TIERS = ('top', 'design', 'mid', 'small')


# Frozen parser data for historical launch briefs, never injected as instructions.
LEGACY_WORKER_PREAMBLE = 'Worker file operations: inspect exact task-owned targets before cleanup. Use literal delete paths or quote EVERY variable expansion as "${VAR:?}" (for example, rm -f "${OUT:?}"/*.png). An unset or empty variable must abort. Follow references/code-best-practices.md, Agent-written shell. Keep native permissions active; never approve a prompt, widen permissions or retry a denied write/delete through another tool.'
MANAGED_WORKER_MARKER = 'AGENT_WORKER_LAUNCH_ID'
WORKER_PAGE_DELIVERY = 'AGENT_WORKER_PAGE_DELIVERY'
WORKER_PAGE_OPEN = '<agent-worker-role>\n'
WORKER_PAGE_CLOSE = '\n</agent-worker-role>\n\n'


def worker_page(root=None):
    """Validate the canonical role page; callers must check it before native exec."""
    root = Path(root or Path(__file__).resolve().parent.parent)
    try:
        roles = json.loads((root / 'contracts/agent_roles.json').read_text())
        workers = [row for row in roles['roles'] if row['role'] == 'worker']
        if len(workers) != 1:
            raise ValueError('expected one worker role')
        skill = workers[0]['skill']
        if not isinstance(skill, str) or not re.fullmatch(r'[a-z][a-z0-9-]+', skill):
            raise ValueError('worker role needs a canonical skill')
        page = (root / 'skills/sk/skills' / skill / 'SKILL.md').read_text()
        lines = page.splitlines()
        if lines and lines[0] == '---':
            try:
                end = lines.index('---', 1)
            except ValueError:
                raise ValueError('worker page has unclosed front matter') from None
            page = '\n'.join(lines[end + 1:])
        if not page.strip():
            raise ValueError('worker page has no instructions')
        routing = 'DO follow `forwarding.worker` in `contracts/agent_roles.json`.'
        if routing in page:
            forwarding = roles['forwarding']['worker']
            if not isinstance(forwarding, str) or not forwarding.strip():
                raise ValueError('worker forwarding is empty')
            page = page.replace(routing, forwarding)
        return page.strip()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise ValueError('worker page unavailable or invalid: ' + str(error)) from None


def worker_context(environment=None, root=None):
    """Terminal workers get the role; other delegated calls retain their ownership notice."""
    env = os.environ if environment is None else environment
    if env.get('AGENT_DELEGATED_WORKER') != '1':
        return ''
    page = worker_page(root)
    notice = ('DELEGATED WORKER (AGENT_DELEGATED_WORKER=1): your supervisor owns the session plan, '
              'dashboard and intent ledger. Do not create, edit, update or reconcile any of them; '
              'return your result in your final message.')
    try:
        safeguard = page.split('## File operations\n', 1)[1].lstrip().split('\n\n', 1)[0]
        if not safeguard.strip():
            raise IndexError
    except IndexError:
        raise ValueError('worker page has no file operations rule') from None
    if env.get(MANAGED_WORKER_MARKER) and env.get(WORKER_PAGE_DELIVERY) != 'brief':
        return 'Session role: delegated worker (AGENT_DELEGATED_WORKER=1).\n' + page
    return notice + '\n\n' + safeguard


START_SWITCH = '~/.config/agents/worker-start-pages'  # this machine's switch; no file = every worker loads all rules, as before
START_SWITCH_AT = 'AGENT_WORKER_START_SWITCH'  # another path for it, for tests
START_TEXT = 'AGENT_WORKER_START_TEXT'  # 'short' in a session that started with worker-pages/start, 'full' when the switch is on and it did not
START_FOLDER = 'worker-pages/start'
EXTRA_MEMORY = 'CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD'
WORKER_JOBS = ('implementer', 'verifier', 'mechanic', 'lead', 'designer')  # a reviewer needs other rules


def short_starts_on(environment):
    return Path(environment.get(START_SWITCH_AT) or START_SWITCH).expanduser().is_file()


def short_start(args, cwd, environment, root):
    """What Claude Code needs to start this worker with worker-pages/start in place of CLAUDE.md and rules/, or None.

    Its own settings do it (https://code.claude.com/docs/en/memory): claudeMdExcludes drops the full pages, --add-dir with
    EXTRA_MEMORY loads the start page, also in the worker's subagents. The deny keeps that folder as closed as before."""
    env, root = environment, Path(root).resolve()
    folder, own = root / START_FOLDER, '--add-dir=' + str(root / START_FOLDER)
    args = [a for a in args if a != own]  # a restarted session brings its flags along
    head = args[:args.index('--')] if '--' in args else args
    if not short_starts_on(env) or not env.get(MANAGED_WORKER_MARKER) or env.get('AGENT_ROLE') == 'judge':
        return None
    if (env.get('AGENT_WORKER_ROLE') not in WORKER_JOBS or not (folder / 'CLAUDE.md').is_file()
            or any(a == '--add-dir' or a.startswith('--add-dir=') for a in head)):  # EXTRA_MEMORY would load that folder's rules too
        return None
    homes = {Path.home() / '.claude', Path(env.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')}
    homes |= {home.resolve() for home in homes}
    pages = [str(home / name) for home in sorted(homes) for name in ('CLAUDE.md', 'rules/**')]
    pages += [str((home / name).resolve()) + tail for home in sorted(homes) for name, tail in (('CLAUDE.md', ''), ('rules', '/**'))]
    checkout = subprocess.run(['git', '-C', str(cwd), 'rev-parse', '--show-toplevel'], capture_output=True, text=True).stdout.strip()
    for tree in filter(None, (str(root), checkout)):
        if (Path(tree) / START_FOLDER).is_dir():  # work on this config: its own CLAUDE.md is the same index once more
            pages += [str(Path(tree) / name) for name in ('CLAUDE.md', 'AGENTS.md', 'rules/**')]
    return {'folder': str(folder), 'args': [own, *args], 'excludes': list(dict.fromkeys(pages)), 'deny': 'Edit(/' + str(folder) + '/**)'}


def start_page_loads(binary, short, settings, environment):
    """Whether this Claude Code build really loads the start page and none of the full rules: its own /context list,
    read once per build and page without a model call. A worker never starts on a page nobody saw load."""
    page = Path(short['folder']) / 'CLAUDE.md'
    state = Path(environment.get('AGENT_PROMPT_STATE') or Path.home() / '.agents/state/prompt-hooks') / 'worker-start'
    config = environment.get('CLAUDE_CONFIG_DIR') or ''
    key = hashlib.sha256('\0'.join([str(Path(binary).resolve()), config, str(page), page.read_text(), *short['excludes']]).encode()).hexdigest()[:24]
    record = state / (key + '.json')
    try:
        seen = json.loads(record.read_text())
        if seen['loads'] or time.time() - seen['at'] < 3600:
            return seen['loads']
    except (OSError, ValueError, KeyError):
        pass
    env = {k: v for k, v in environment.items() if k not in (MANAGED_WORKER_MARKER, 'AGENT_CLAUDE_FIRST_TASK')}
    env.update({EXTRA_MEMORY: '1', 'AGENT_DELEGATED_WORKER': '1'})
    probe = json.dumps({'claudeMdExcludes': settings['claudeMdExcludes'], 'disableAllHooks': True})
    try:
        with tempfile.TemporaryDirectory(prefix='agent-start-page-') as empty:
            said = subprocess.run([binary, '--add-dir=' + short['folder'], '--settings', probe, '--strict-mcp-config', '--no-session-persistence',
                                   '-p', '/context all'], cwd=empty, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        said = ''
    pages = re.findall(r'^\| \w+ \| (/\S.*?\.md) \| [\d.]+k? \|$', said, re.M)
    loads = pages == [str(page)]
    try:
        import atomic_file
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_file.write_text(record, json.dumps({'loads': loads, 'at': time.time(), 'pages': pages}), mode=0o600)
    except OSError:
        pass
    return loads


def worker_role_envelope(text):
    """An intact, cut-off or altered machine envelope is agent text, never human authority."""
    return text.lstrip()[:48].casefold().startswith(('<agent-worker-role', '</agent-worker-role'))


def worker_brief_task(text):
    """Remove complete generated envelopes without consulting the current page."""
    while text.startswith(WORKER_PAGE_OPEN):
        _, end, task = text.partition(WORKER_PAGE_CLOSE)
        if not end:
            break  # preserve an unreadable task; the delivery owner refuses it
        text = task
    return text.strip()


def worker_task_text(text):
    """Inference reads task words, including historical recovery briefs."""
    return worker_brief_task(text).replace(LEGACY_WORKER_PREAMBLE, '').strip()


def worker_page_brief(text, root=None):
    """Recovery replaces its old envelope, never stacking copies or storing role wording."""
    task = worker_task_text(text)
    if worker_role_envelope(task):
        raise ValueError('worker page brief envelope is incomplete or altered')
    page = worker_page(root)
    # Validate the same file-operations requirement as native delivery.
    worker_context({'AGENT_DELEGATED_WORKER':'1'}, root)
    return WORKER_PAGE_OPEN+page+WORKER_PAGE_CLOSE+task

# The ONLY model-ish names allowed in engine code: Claude's own CLI tier aliases, which Anthropic
# keeps pointed at the recommended current model per tier. No version is pinned here. OpenAI has no
# such alias, so its tiers resolve live from the ranked Codex model cache (see resolve_tier).
CLAUDE_TIER_ALIASES = {'top': 'opus', 'design': 'fable', 'mid': 'sonnet', 'small': 'haiku'}
SETUPS = ('full-claude', 'full-astra', 'full-openai')  # full-astra: OpenAI top-tier orchestrator
STALE_CACHE_DAYS = 7


def codex_home():
    return Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')


def claude_catalog_dir():
    override = os.environ.get('CLAUDE_MODEL_CATALOG_DIR')
    return Path(override) if override else Path.home() / '.claude/cache/model-catalog'


def model_provider(model):
    if not isinstance(model, str):
        return None
    if re.fullmatch(r'claude-[A-Za-z0-9.-]+', model) or model in CLAUDE_TIER_ALIASES.values():
        return 'anthropic'
    if re.fullmatch(r'(?:gpt-[A-Za-z0-9.-]+|o[1-9][A-Za-z0-9.-]*)', model):
        return 'openai'
    return None


def openai_cache():
    """Read and validate the Codex-maintained, account-scoped model cache."""
    path = codex_home() / 'models_cache.json'
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        raise ValueError('No OpenAI model cache at ' + str(path) +
                         '; launch Codex once to refresh it.') from None
    if not isinstance(data, dict) or not isinstance(data.get('models'), list):
        raise ValueError('OpenAI model cache at ' + str(path) +
                         ' is malformed; launch Codex once to refresh it.')
    return data


def openai_ranked_models():
    """Listed (visibility == 'list'), non-retiring (upgrade falsy) OpenAI models, sorted by
    priority (lower = earlier in Codex's own picker)."""
    models = openai_cache()['models']
    listed = [m for m in models
             if isinstance(m, dict) and m.get('visibility') == 'list' and not m.get('upgrade')]
    listed.sort(key=lambda m: m.get('priority', 0))
    ranked = [m['slug'] for m in listed if m.get('slug')]
    if not ranked:
        raise ValueError('No listed OpenAI models in the Codex model cache; launch Codex once to refresh it.')
    return ranked


def claude_catalog():
    """The newest Claude model-catalog cache file's models, or None if none is readable."""
    directory = claude_catalog_dir()
    try:
        candidates = [p for p in directory.glob('*.json')
                     if p.name.endswith('-cc.json') and 'headless-failed' not in p.name]
    except OSError:
        return None
    if not candidates:
        return None
    path = max(candidates, key=lambda p: p.stat().st_mtime)
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    models = raw.get('catalog', {}).get('config', {}).get('models')
    if not isinstance(models, list):
        return None
    return {'path': path, 'fetchedAt': raw.get('fetchedAt'), 'models': models}


def effort_policy(settings):
    """The declared default level: settings.json's top-level effortLevel, else high."""
    return settings.get('effortLevel') or 'high'


def effort_gaps(settings, catalog=None):
    """Current catalog models a session would run at the vendor default instead of the declared policy.

    Claude Code ignores a top-level effortLevel in USER settings for Opus 5.5, Sonnet 5.5, Haiku 5.5,
    Fable 5.2 and newer (https://code.claude.com/docs/en/model-config#adjust-effort-level); only a
    modelSettings.<model>.effortLevel entry holds there. Each release therefore needs its own entry, and
    this names the missing ones from the live catalog. [] when no catalog is readable (check_models warns).
    """
    catalog = claude_catalog() if catalog is None else catalog
    saved = settings.get('modelSettings')
    saved = saved if isinstance(saved, dict) else {}
    gaps = []
    for entry in (catalog or {}).get('models') or []:
        if not isinstance(entry, dict) or entry.get('section') != 'main':
            continue
        if not (entry.get('runtime') or {}).get('default_effort'):
            continue  # the model has no effort control
        name = re.sub(r'-\d{8}$', '', str(entry.get('id') or ''))  # settings match on the canonical name
        if name and not (saved.get(name) or {}).get('effortLevel'):
            gaps.append(name)
    return gaps


POLICY_FILE = Path(__file__).resolve().parent.parent / 'contracts' / 'model_policy.json'
EFFORTS = ('low', 'medium', 'high', 'xhigh')


def model_policy(path=None):
    """Role -> tier + effort, the one source every launcher and `kpi.py models` reads."""
    return json.loads(Path(path or POLICY_FILE).read_text())


OUT_OF_SCOPE = re.compile(r"(?i)\b(never|not|don't|without)\s+(?:to\s+)?(?:touch|chang|edit|modify|alter)\w*\s[^.\n]{0,40}$")
NO_CHANGE = re.compile(r'(?i)\b(no|without|zero)\s+(?:[\w-]+(?:,| and| or)?\s+){0,4}$')
CHANGE_NOUN = re.compile(r'(?i)(?:,?\s+(?:(?:and|or)\s+)?[\w-]+){0,3}?\s+(?:changes?|edits?|writes?)\b')


def deep_text(text, policy=None):
    """The first phrase naming money, access or stored-data work (the Deep triggers), or None.

    A phrase the text puts out of scope ("no price change", "never touch the paywall") does not count. A bug report
    that only contains a "not" ("the app does not restore purchases") does."""
    for m in re.finditer((policy or model_policy())['deep']['text'], text or ''):
        before, after = text[max(0, m.start() - 80):m.start()], text[m.end():m.end() + 60]
        if OUT_OF_SCOPE.search(before) or (NO_CHANGE.search(before) and CHANGE_NOUN.match(after)):
            continue
        return m[0]
    return None


def deep_role(role, policy=None):
    """The role a Deep task gets instead of `role`: lead, unless the role already runs on the top or design tier."""
    policy = policy or model_policy()
    return role if policy['roles'][role]['tier'] in ('top', 'design') else policy['deep']['role']


def infer_role(name, brief='', policy=None):
    """The role of a launch that named none: the first `infer` row matching its name or brief, else the default;
    lead when the text names money, access or stored-data work (references/testing-strategy.md, Deep tier)."""
    policy = policy or model_policy()
    role = named_role(name, brief, policy)
    return deep_role(role, policy) if deep_text(f'{name or ""}\n{brief or ""}', policy) else role


def named_role(name, brief, policy):
    for row in policy['infer']:
        if (row.get('name') and re.search(row['name'], name or '')
                or row.get('brief') and re.search(row['brief'], (brief or '')[:4000])):
            return row['role']
    return policy['defaultRole']


def launch_flags(provider, role, policy=None):
    """CLI flags that start a worker at its role's model and effort.

    Claude only: a Codex worker keeps its native config, which check_models holds at the mid tier and
    dotfiles/codex/config.toml at high effort.
    """
    if provider != 'anthropic':
        return []
    setting = (policy or model_policy())['roles'][role]
    return ['--model', current_model(setting['tier']), '--effort', setting['effort']]


def current_model(tier):
    """The exact ID of the tier's current Claude model, from the live catalog; its alias when no catalog says.

    A bare alias ran the previous release for the first turns of a fresh session (2026-12-22, two machines)."""
    alias = resolve_tier('anthropic', tier)
    ids = [m['id'] for m in (claude_catalog() or {}).get('models', [])
           if isinstance(m, dict) and m.get('section') == 'main' and str(m.get('short_name')).lower() == alias and m.get('id')]
    return ids[0] if len(ids) == 1 else alias


def tracked_settings():
    return json.loads((Path(__file__).resolve().parent.parent / 'settings.json').read_text())


def effort_for(model, settings=None):
    """The configured level for a tier alias ('opus') or full Claude id: its saved entry, else the policy.

    Pass it to `claude --effort` when a launcher names a model: the flag outranks settings on every release.
    An alias reads the newest main catalog model of its family; with no catalog, the policy level.
    """
    settings = tracked_settings() if settings is None else settings
    if model in CLAUDE_TIER_ALIASES.values():
        model = next((m.get('id') for m in (claude_catalog() or {}).get('models') or []
                      if isinstance(m, dict) and m.get('section') == 'main'
                      and (m.get('short_name') or '').lower() == model), model)
    name = re.sub(r'(\[1m\])?$', '', str(model))
    name = re.sub(r'-\d{8}$', '', name)
    return ((settings.get('modelSettings') or {}).get(name) or {}).get('effortLevel') or effort_policy(settings)


def effort_sync(path, apply=False):
    """(gaps, level). With apply, add the missing entries at the policy level; existing levels stay."""
    path = Path(path)
    settings = json.loads(path.read_text())
    gaps, level = effort_gaps(settings), effort_policy(settings)
    if apply and gaps:
        saved = settings.setdefault('modelSettings', {})
        for name in gaps:
            saved.setdefault(name, {})['effortLevel'] = level
        path.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + '\n')
    return gaps, level


def resolve_tier(provider, tier):
    """The one resolver every default-model decision calls. Claude: the CLI tier alias. OpenAI:
    the model at that rank in the live, priority-sorted Codex cache, clamped to the last available
    rank when fewer models are listed."""
    if tier not in TIERS:
        raise ValueError('Unknown tier: ' + str(tier))
    if provider == 'anthropic':
        return CLAUDE_TIER_ALIASES[tier]
    if provider == 'openai':
        if tier == 'design':
            raise ValueError('OpenAI has no design tier; GPT-orchestrated design routes to the Claude Fable tier.')
        rank = {'top': 1, 'mid': 2, 'small': 3}[tier]
        ranked = openai_ranked_models()
        return ranked[min(rank, len(ranked)) - 1]
    raise ValueError('Unknown provider: ' + str(provider))


def tier_of(model):
    """The tier `model` currently resolves to, or None if it matches none.

    Anthropic: a bare alias matches directly; a full id is matched through the Claude catalog's
    short_name for that id, lowercased; failing that, through the id containing one of
    CLAUDE_TIER_ALIASES' own values as a fallback family word (never a separate hardcoded list).
    OpenAI: whichever tier resolve_tier currently resolves to this model's rank.
    """
    provider = model_provider(model)
    if provider == 'anthropic':
        reverse = {alias: tier for tier, alias in CLAUDE_TIER_ALIASES.items()}
        if model in reverse:
            return reverse[model]
        catalog = claude_catalog()
        if catalog:
            for entry in catalog['models']:
                if isinstance(entry, dict) and entry.get('id') == model:
                    short = (entry.get('short_name') or '').lower()
                    if short in reverse:
                        return reverse[short]
        for alias, tier in reverse.items():
            if alias in model:
                return tier
        return None
    if provider == 'openai':
        try:
            ranked = openai_ranked_models()
        except ValueError:
            return None
        if model not in ranked:
            return None
        for tier in ('top', 'mid', 'small'):
            if resolve_tier('openai', tier) == model:
                return tier
        return None
    return None


def current_provider():
    """Use native process evidence, never a saved plan, to constrain launches."""
    providers = set()
    if os.environ.get('CODEX_THREAD_ID') or os.environ.get('CODEX_SESSION_ID'):
        providers.add('openai')
    if os.environ.get('CLAUDECODE') == '1':
        providers.add('anthropic')
    inherited = os.environ.get('AGENT_MODEL_PROVIDER')
    if inherited:
        if inherited not in ('openai', 'anthropic'):
            raise ValueError('Unknown inherited AGENT_MODEL_PROVIDER.')
        providers.add(inherited)
    if len(providers) > 1:
        # Under an explicit cross-provider override, a worker launched from the other host legitimately
        # carries both signals (its own AGENT_MODEL_PROVIDER plus the launching chat's native marker).
        # The inherited AGENT_MODEL_PROVIDER is then authoritative; without the flag this still fails closed.
        if inherited and os.environ.get('AGENT_ALLOW_CROSS_PROVIDER') == '1':
            return inherited
        raise ValueError('Conflicting native provider signals; start the matching chat before delegation.')
    return next(iter(providers), None)


PROVIDERS = ('openai', 'anthropic')


def worker_provider_order():
    """Simon's standing worker-provider order from the identity overlay (`workerProviderOrder`, e.g.
    ["openai", "anthropic"]): an ordered list tried first to last with fallback, like a model router's
    provider `order` with fallbacks allowed (OpenRouter provider routing; LiteLLM router fallbacks).
    It is his named-host ask written down once, so a worker or delegated review on a listed provider needs
    no per-dispatch AGENT_ALLOW_CROSS_PROVIDER=1 (2026-12-03: "use openai sub where possible because claude
    quota is lower"; delegated reviews were refused and ran on Claude). Empty: inherit the chat."""
    path = Path(os.environ.get('AGENT_IDENTITY_FILE') or Path(__file__).resolve().parent.parent / 'identity.local.json')
    try:
        order = json.loads(path.read_text()).get('workerProviderOrder') or []
    except (OSError, ValueError):
        return []
    return [p for p in order if p in PROVIDERS]


def cross_provider_allowed(provider):
    """True when a worker on provider may start from another provider's chat: the per-dispatch override, or
    the provider is in Simon's standing order. The subscription-billing guard is separate and unaffected."""
    return os.environ.get('AGENT_ALLOW_CROSS_PROVIDER') == '1' or provider in worker_provider_order()


def require_provider(provider, read_only=False):
    """Fail closed on a cross-provider launch; a read-only judge is the one role that passes.

    rules/process.md § Independent judges allows one judge per provider. AGENT_ROLE=judge grants that
    and nothing more: it is honoured only for a read-only sandbox launch, so a worker or reviewer that
    can write still needs the explicit AGENT_ALLOW_CROSS_PROVIDER=1 override.
    """
    active = current_provider()
    if active and active != provider:
        if os.environ.get('AGENT_ROLE') == 'judge' and read_only:
            print('agent setup: cross-provider JUDGE allowed (read-only, chat=' + active + ', judge=' + provider +
                  '); workers and reviewers stay on the chat provider.', file=sys.stderr)
            return
        if cross_provider_allowed(provider):
            print('agent setup: cross-provider worker allowed by ' +
                  ('AGENT_ALLOW_CROSS_PROVIDER=1' if os.environ.get('AGENT_ALLOW_CROSS_PROVIDER') == '1'
                   else 'the standing workerProviderOrder') + ' (chat=' + active + ', worker=' + provider +
                  '); subscription-billing guard is unaffected.', file=sys.stderr)
            return
        raise ValueError('Current chat provider is ' + active + '; no cross-provider worker or reviewer is allowed.')


def matches_model(setup, model):
    return model_provider(model) == ('openai' if setup in ('full-openai', 'full-astra') else 'anthropic')


def matches_orchestrator(setup, model):
    if not matches_model(setup, model):
        return False
    if setup == 'full-astra':  # OpenAI top-tier orchestrator
        return tier_of(model) == 'top'
    return True


def matches_implementation_model(setup, model):
    return matches_model(setup, model) and tier_of(model) in ('mid', 'small')


def is_design_route(item):
    return item.get('model_route') == 'design'


def named_worker_provider(spec, orchestrator_provider):
    """The worker provider Simon named for this run, or the orchestrator's own.

    A named provider that differs from the orchestrator's is his named-host ask, so it needs the
    explicit override; without it the run fails closed like any other cross-provider switch.
    """
    named = spec.get('worker_provider') or next(iter(worker_provider_order()), None)
    if named is None:
        return orchestrator_provider
    if named not in PROVIDERS:
        raise ValueError('Unknown worker_provider; name openai or anthropic.')
    if named != orchestrator_provider and not cross_provider_allowed(named):
        raise ValueError('worker_provider ' + named + ' differs from the orchestrator; set '
                         'AGENT_ALLOW_CROSS_PROVIDER=1 only on Simon\'s named-host ask, or list it in '
                         'workerProviderOrder.')
    return named


def resolve(spec):
    orchestrator = spec.get('orchestrator_model')
    orchestrator_provider = model_provider(orchestrator)
    if not orchestrator_provider:
        raise ValueError('Record the actual orchestrator_model from the current chat before dispatching.')
    require_provider(orchestrator_provider)
    provider = named_worker_provider(spec, orchestrator_provider)
    named_host = provider != orchestrator_provider
    setup = spec.get('agent_setup')
    if setup is None:
        setup = ('full-claude' if provider == 'anthropic' else
                 'full-astra' if not named_host and tier_of(orchestrator) == 'top' else 'full-openai')
    if setup not in SETUPS:
        raise ValueError('Unknown agent_setup; derive it from the current chat provider.')
    inherited = os.environ.get('AGENT_SETUP')
    if inherited and inherited != setup:
        raise ValueError('The requested setup differs from this workflow\'s AGENT_SETUP; '
                         'reconcile the stale plan with the current chat before dispatching.')
    if named_host:
        if not matches_model(setup, resolve_tier(provider, 'mid')):
            raise ValueError('agent_setup must match worker_provider ' + provider + '.')
    elif not matches_orchestrator(setup, orchestrator):
        raise ValueError('orchestrator_model must match ' + setup +
                         '; reconcile the stale plan with the actual current chat.')
    model = spec.get('model') or resolve_tier(provider, 'mid')
    if not matches_implementation_model(setup, model):
        raise ValueError('Implementation worker must use a smaller ' +
                         ('OpenAI' if provider == 'openai' else 'Claude') +
                         ' model under ' + setup + '; top orchestration and design models do not implement.')
    if 'reviewer_model' in spec and not matches_model(setup, spec['reviewer_model']):
        raise ValueError('Reviewer model does not match ' + setup)
    design_model = spec.get('design_model', resolve_tier('anthropic', 'design'))
    if setup in ('full-openai', 'full-astra') and tier_of(design_model) != 'design':
        raise ValueError('GPT-orchestrated design work must use the Claude Fable tier.')
    if setup not in ('full-openai', 'full-astra') and 'design_model' in spec:
        raise ValueError('design_model only applies to a GPT-orchestrated workflow.')
    slices = spec.get('slices')
    if not isinstance(slices, list) or not slices:
        raise ValueError('Declare at least one slice before dispatching.')
    names = set()
    for item in slices:
        name = item.get('name', '')
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', name) or name in names:
            raise ValueError('Slice names must be unique letters, digits, underscores or hyphens.')
        names.add(name)
        if 'model' in item or 'agent_setup' in item:
            raise ValueError('Set model and agent_setup once at the workflow level, not per slice.')
        route = item.get('model_route', 'general')
        if route not in ('general', 'design'):
            raise ValueError('Slice model_route must be general or design.')
        if is_design_route(item) and setup not in ('full-openai', 'full-astra'):
            raise ValueError('model_route design only applies to a GPT-orchestrated workflow.')
    resolved = dict(spec, agent_setup=setup, model=model, model_provider=provider)
    if setup in ('full-openai', 'full-astra'):
        resolved['design_model'] = design_model
    return resolved


def _parse_iso_timestamp(value):
    return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()


def _maybe_update_codex_config(home):
    """If CODEX_HOME/config.toml's TOP-LEVEL `model = "..."` names an OpenAI model that is not in
    openai_ranked_models(), rewrite just that value to the resolved mid tier, in place, preserving
    every other byte, comment and section and the file's mode. Leaves the file alone when there is
    no top-level model line, or when the current value is still listed. Returns (old, new) or None.
    """
    config_path = home / 'config.toml'
    if not config_path.is_file():
        return None
    ranked = openai_ranked_models()  # may raise ValueError; caller decides what that means
    text = config_path.read_text()
    section = re.search(r'^[ \t]*\[', text, re.M)
    top = text[:section.start()] if section else text
    rest = text[section.start():] if section else ''
    found = re.search(r'(?m)^([ \t]*model[ \t]*=[ \t]*")((?:\\.|[^"\\])*)("[ \t]*(?:#.*)?)$', top)
    if not found:
        return None
    current = re.sub(r'\\(.)', r'\1', found.group(2))
    if current in ranked:
        return None
    new_model = resolve_tier('openai', 'mid')
    escaped = new_model.replace('\\', '\\\\').replace('"', '\\"')
    new_top = top[:found.start()] + found.group(1) + escaped + found.group(3) + top[found.end():]
    mode = config_path.stat().st_mode
    config_path.write_text(new_top + rest)
    os.chmod(config_path, stat.S_IMODE(mode))
    return current, new_model


def check_models():
    """Warn about stale model caches, pinned aliases and catalog tier drift; auto-repair the native
    Codex default model when it names an unlisted/retired one. Never raises."""
    warnings = []
    now = time.time()
    home = codex_home()

    codex_cache_path = home / 'models_cache.json'
    try:
        codex_data = json.loads(codex_cache_path.read_text())
        age_days = (now - _parse_iso_timestamp(codex_data.get('fetched_at'))) / 86400
        if age_days > STALE_CACHE_DAYS:
            warnings.append('OpenAI model cache is %.1f days old; launch Codex once to refresh it.' % age_days)
    except (OSError, ValueError, TypeError, AttributeError):
        warnings.append('OpenAI model cache is missing or unreadable at ' + str(codex_cache_path) +
                        '; launch Codex once to refresh it.')

    catalog = claude_catalog()
    if catalog is None:
        warnings.append('No Claude model catalog cache found under ' + str(claude_catalog_dir()) +
                        '; launch Claude once to refresh it.')
    else:
        fetched_ms = catalog.get('fetchedAt')
        if isinstance(fetched_ms, (int, float)):
            age_days = (now - fetched_ms / 1000) / 86400
            if age_days > STALE_CACHE_DAYS:
                warnings.append('Claude model catalog cache is %.1f days old; launch Claude once to refresh it.' % age_days)
        main_short_names = {(m.get('short_name') or '').lower() for m in catalog['models']
                            if isinstance(m, dict) and m.get('section') == 'main' and m.get('short_name')}
        alias_values = set(CLAUDE_TIER_ALIASES.values())
        for name in sorted(main_short_names - alias_values):
            warnings.append('Claude catalog main section lists "' + name +
                            '", which is not a known tier alias; a new tier may exist.')
        for alias in sorted(alias_values - main_short_names):
            warnings.append('Claude catalog main section has no model for the "' + alias +
                            '" alias; that tier may have been retired.')

    for alias in ('OPUS', 'SONNET', 'HAIKU', 'FABLE'):
        var = 'ANTHROPIC_DEFAULT_' + alias + '_MODEL'
        if os.environ.get(var):
            warnings.append(var + ' is set; it silently pins the ' + alias.lower() + ' alias.')

    try:
        update = _maybe_update_codex_config(home)
        if update:
            warnings.append('Codex config.toml top-level model updated: %s -> %s' % update)
    except ValueError:
        pass  # cache unreadable; nothing to validate the current value against, so leave it alone

    picks = ['anthropic top=%s mid=%s small=%s design=%s' % tuple(
        resolve_tier('anthropic', t) for t in ('top', 'mid', 'small', 'design'))]
    try:
        picks.append('openai top=%s mid=%s small=%s' % tuple(
            resolve_tier('openai', t) for t in ('top', 'mid', 'small')))
    except ValueError:
        warnings.append('OpenAI tiers unavailable: launch Codex once to refresh the model cache.')
    warnings.append('tiers: ' + '; '.join(picks))
    return warnings


def effort_main(argv):
    """agent_setup.py effort [--settings FILE] [--apply]: exit 1 while a current model has no entry."""
    parser = argparse.ArgumentParser(prog='agent_setup.py effort', description=effort_main.__doc__)
    parser.add_argument('--settings', type=Path, default=Path(__file__).resolve().parent.parent / 'settings.json')
    parser.add_argument('--apply', action='store_true', help='add the missing entries at the policy level')
    args = parser.parse_args(argv)
    if claude_catalog() is None:
        print('effort: no Claude model catalog under ' + str(claude_catalog_dir()) + '; launch Claude once',
              file=sys.stderr)
        return 2
    gaps, level = effort_sync(args.settings, args.apply)
    for name in gaps:
        print(('added ' if args.apply else 'missing ') + name + ': ' + level)
    if not gaps:
        print('effort: every current model has an explicit level')
    return 1 if gaps and not args.apply else 0


def main():
    if sys.argv[1:2] == ['effort']:
        return effort_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('spec', type=Path)
    args = parser.parse_args()
    try:
        lines = check_models()
    except Exception as error:  # check_models must never block a launch
        lines = ['model check failed unexpectedly: ' + str(error)]
    for line in lines:
        print('agent setup: ' + line, file=sys.stderr)
    try:
        print(json.dumps(resolve(json.loads(args.spec.read_text()))))
        return 0
    except (OSError, ValueError, TypeError, AttributeError) as error:
        print('agent setup: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    sys.exit(main())
