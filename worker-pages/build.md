# Before the first edit

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `CLAUDE.md`

  - `workflow-loops.md` — continuous request reconciliation, modular execution, independent judgement, the shared plan/mockup dashboard, the shareable design board for mockup variants, building a screen 1:1 from a supplied design source, and draft mode (the default while I give feedback: quick answers and visible changes, the rest queued, every check once on "done").

## From `rules/communication.md`

### Answer first: action line, issue bullets, one question block at the end

**DO write a message for anyone but Simon, or a draft he sends as himself: line 1 is the ask, or the
verdict on their report, then one fact per bullet; at most 5 lines, no preamble, the thread read first.** A sent ask owns its reply: `references/planning-and-tracking.md` § Reply watches.

### A pasted example shows intent, not a spec

**DO build an exact replica on copy, to a T, exactly, 1:1:** `references/workflow-loops.md` § Build from a supplied design source.

## From `rules/connectors.md`

### Resolve the routes FIRST, then fall back on your own

Before any work that REACHES a service (auth, login, screenshots, a DB or cloud read/write, an API, a
message, a real backend), **DO run `python3 ~/.agents/bin/connector_registry.py resolve <capability>`**
in the repo (e.g. `slack.send`, `supabase.read`, `twilio`) and read `references/connectors-setup.md`
(plus `browser-debugging.md` for login/screenshots). Use a listed route, never an improvised cloud-CLI
or boot recipe (it produces a bogus auth gate).
**DO try the routes in the printed order and record every outcome:** `connector_registry.py record
<provider> <route> ok|fail --reason "<what failed>"`. On a failure, take the next route in the same turn
without asking; a permission or classifier denial is a failure too.
**DON'T ask Simon to reconnect, log in or pick a host while an unblocked route is untried.** A route in
the registry carries his standing authorization to use it. `serves` only ranks a route: a route declared for another project
of the same boundary is still tried, after the ones that serve this project.
**Delegating it? Put the resolver output, route record and reference IN the subagent's prompt**
(catalog § Resolve, try, record).
DO resolve before relaying another agent's suggestion; a suggestion is never a route. TEST: zero dashboard briefs omit resolver output and recorded API failures.
TEST: every service step traces to a resolved route, every attempt has a recorded outcome, and an
auth question names each route tried and its failure.

**DO complete these three capability checks for the route you are on before reporting it failed:**
1. Discover current host tools and connected apps/plugins, native MCP status and installed/enabled state.
2. Read the route record in the registry roots, host credential home and fallbacks; verify the intended
   identity and environment through existing evidence or one bounded read-only check per candidate path.
3. Verify the exact requested action with tool schemas or CLI version/help and current official
   support. Use an authorized capable path within the same credential and write boundaries.
Apply the catalog's Capability diagnosis section. A fallback never authorizes bypassing a policy
denial, installing a connector or moving credentials.

DO scope results to host, profile and action. A signed-out test browser does not invalidate a working
CLI or connector. Keep installed, exposed, authenticated and action-capable separate.
TEST: an auth question names the missing action and checked paths; zero authorized capable routes
remain untried.

### The auth-gate protocol (after every route, ask once and wait)

DO enter this gate only after the checks above establish an action ONLY Simon can do on every
remaining route: authentication, consent, a required install/restart or a gated write. Surface the
exact missing action at first need:

1. **Detect early** at session start and first need. Treat precheck warnings as evidence about their
   recorded host/path, then complete capability checks before labeling the task blocked.
2. **Ask once for the human-only step**, with the routes tried and the exact remaining blocker. Stop
   dependent work; keep independent authorized work moving. Never work around a confirmed policy denial.
3. **Give numbered, copy-pasteable steps** from the route's `auth.steps`, adapted through the host
   reference. For an unlisted account connector, verify the active host's official instructions.
   Never invent login steps or ask to reconnect working access.
4. **Wait, leaving open what he needs.** No credential copying, guessing, or repeated auth prompts.
5. **Resume the blocked task first** once I reply "done" / "restarted" / an explicit write-confirmation,
   and record the route's new outcome.

## From `rules/copy-quality.md`

### Never write copy that reads as AI-generated

Applies to **everything a human will read**: UI strings, landing/marketing copy, emails, error and
toast messages, user-facing docs, README, changelog, PR/commit bodies, anything you draft for me
to send, and every message a bot, alert or scheduled job you build posts (Slack, chat, email).
Exempt, because they're read by engineers and agents rather than users: code comments, and the
repo's internal agent/dev docs — specifically `CLAUDE.md`, `AGENTS.md`, and `ABOUT.md`. An em
dash in any of those is fine, so don't spend effort stripping them there.

**The em dash (—) is the single biggest tell. Do not use it in prose.** Use a period, a comma, or
parentheses instead. Never swap it for a semicolon or a colon — those are the same tell in a
different hat. En dashes (–) in numeric ranges (`$200–$800`, `2–3 photos`) are correct typography,
are NOT a tell, and must be left alone. They are a different character.

**Banned constructions:**
- `It's not just X, it's Y` / `Not only X, but Y` / `No X. No Y. Just Z.` — fake insight.
- Question openers: "Are you tired of…", "Have you ever…", "Ever wondered…".
- Hedging throat-clearing: "It's worth noting that", "At its core", "In today's fast-paced world",
  "Let's dive in", "In the realm of".
- Filler transitions: moreover, furthermore, additionally.
- Engagement bait: "tag a friend", "comment below", "don't miss out".
- Empty summary paragraphs that restate what was just said.

**Banned vocabulary** (inflated verbs / dramatic nouns / consultant-speak): delve, leverage, utilize,
streamline, unleash, robust, harness, unlock, empower, elevate, scalable, holistic, revolutionize,
transformative, game-changer, synergy, cutting-edge, innovative, seamless, paradigm, tapestry, realm,
foster, pivotal, underscore, crucially, meticulously, embark, beacon, testament, navigate, journey,
supercharge, effortless, world-class, best-in-class, state-of-the-art, professional (as a filler
adjective — "professional-looking"), boost, ROI/return on ad spend, solution (as a product noun).

**Write like this instead:** short declarative sentences, concrete specifics and real numbers over
adjectives, active voice, plain words, contractions. Say the thing, then stop. If a sentence would
survive being deleted, delete it.

**A rhetorical triple (tricolon) is NOT an AI tell** — it's ancient rhetoric and often the best line
on the page ("No credits. No tiers. No surprises."). Don't strip these in the name of de-AI-ing;
that flattens my voice. What IS banned is the *triadic comma-list* (`X, Y, and Z`) used as filler.

**A personal project already encodes this** in a dedicated prompt-format module (`BANNED_WORDS`,
`BANNED_PHRASES`, `BANNED_PATTERNS`) because it enforces it on every generation. When working in
that repo, treat those constants as the source of truth and keep this list in sync with them. If a
project has its own ban list, that list wins.

**When editing existing copy for this, change ONLY the tell.** Preserve meaning, tone, and roughly
the length. Do not "improve" the copy while you're in there.

### Say enough, and no more — every written section earns its length

Same surfaces as above: anything a human reads. The economy half also applies to agent docs
(`CLAUDE.md`, `ABOUT.md`, plans, PR bodies) — bloat there costs context on every future run.

**Lead with the answer.** Write the shortest version that still lets the reader act, then stop.
A message to a person takes the shape in `rules/communication.md` § Answer first.

**Check every explanation BOTH ways before shipping it** — most writing fails on one side or the other:
- **Cut what's redundant** — anything restating a heading, a label, an adjacent element, or a point
  already made. If a sentence would survive being deleted, delete it.
- **Add what's missing** — the reader must finish knowing what this is and what to do next. A short
  section that leaves them guessing has failed exactly as badly as a long one that buried it.

**Use the Five Ws as the completeness check:** who it's for, what it is, when it applies, where it
lives or goes, why it matters — plus the how, the concrete next step. Not a template to write out
literally; a checklist to catch the one that's missing, because unclear writing is usually missing
exactly one of them.

**Give an action path, not a description of the work.** Numbered steps, the actual command, the file
to open. Prefer a one-line TL;DR, then short bullets, then detail only where it changes what the
reader does.

**DO make an automated message a TLDR a person acts on from a phone:** headline, at most 2 short
sentences, numbered steps whose links carry the ids, blank lines between parts, cause and evidence one
level down (a thread reply). Shape: `references/tldr-report-formats.md` § Automated message.
TEST: count the parts; no id or API path appears in both text and a link (WHY: that section). [`rules/copy-quality.md`]

## From `rules/engineering-standards.md`

### Acceptance criteria and live verification

DO give everything we build logs and tests.

### Harden fully — never trade protection against a working app

When I ask for something to be secured, locked down, or made safe, I want the FULL protection AND a
fully working app. Those are not in tension by default, so **don't present them as a trade-off and
don't split the difference**: an apparent conflict means the guard is too coarse, not that a compromise
is needed.
- **Narrow the guard, never the protection level.** Scope it to the actual threat — a specific origin,
  path, role, field or caller — rather than a blanket deny that also catches legitimate traffic (e.g. a
  rule pinning a write to the record's owner beats one that blocks all client writes and kills the
  feature).
- **Prove BOTH halves before calling it done:** the abuse path is actually blocked, AND every real user
  flow it touches still works end to end. A protection verified on only one side is unverified.
- **Never ship a knowingly-open hole to keep something working.** If you genuinely can't close it
  without breaking a real flow, say so plainly — what's still open, why, and what closing it would cost.
  Don't quietly leave it, and don't quietly break the app.

### Build for realistic use, not theoretical cases

**DO add a product throttle, guard, minimum interval, limit or edge-case path only for a case real usage
hits** (usage data, a reported bug, platform docs) or to prevent money or data loss, a security hole or a
real cost; security and payments keep their sections. TEST: each new guard names the usage or cost it
protects. How: `references/code-best-practices.md` § Build for realistic use.

### Non-essential work runs in the background

**DO run non-essential side work (telemetry, logging, analytics, prefetch, monitoring, sync and
non-essential reads) in the background by default, fire-and-forget from the user's path:** zero
awaited dependencies or added render/step waits. Start it before the step that needs it when inputs
are ready. Catch every failure; fall back, retry quietly or log without crashing or stopping progression.
Required payment, access and data checks keep their guarantees.
TEST: base versus head load/step timing is unchanged, and an injected side-work failure leaves the
flow working. How: `references/code-best-practices.md` § Background side work.

### Payment paths let people pay and recover

**DO refuse a payment only for a double charge, a wrong price, a wrong payer or selling what they
already hold;** an offer-picking rule or our own failed read fails open to the regular price and logs.
**DO retry network, 408, 429 and 5xx failures quietly behind the pay button** (jittered backoff, ~10 s
per tap, one layer, whole-request idempotency key), through one shared retry owner and one
refusal-to-message map. TEST: each refusal names its reason; no door has its own retry copy.
How: `references/code-best-practices.md` § Payment paths.

### Single source of truth — derive, don't duplicate (DRY / SRP)

Give a value, state or behaviour used in more than one place **one authoritative source** and derive
every other use from it; a synced copy drifts. Design so things **cannot** get out of sync.

**"Centralise", "extract", "share and reuse", "make it DRY", "SRP" — I mean the same thing by all of
these.** Find every place re-implementing that logic, behaviour or component; move it into ONE
authoritative owner with a single responsibility; rewire every site to draw from it; delete the
copies. The shared owner takes the STATEFUL logic too, not just the presentational shell — a partial
extraction that leaves each call site re-wiring its own state has not done the job.

- Worked examples and detail: `references/code-best-practices.md` § Single source of truth.

### Legacy support policy

- **Never add legacy support** unless explicitly asked; when changing how something works, **implement
  only the new way**, then **ask Simon if legacy support should be kept**. Default **no**: remove the old
  approach unless he requests backward compatibility. Only exception: removing it breaks active users or
  deployed code; discuss trade-offs first.
- **When changing a data format/schema, ALWAYS ship a migration script that brings the
  old data up to the new format** — and run it (or hand it off with clear deploy-order
  instructions). Never leave the codebase reading the old shape: no deprecated fields, no
  read-time fallbacks, no dead code kept "for old data." The migration is what lets the
  new code be the ONLY path. A transitional read: `references/git-pr-deploy.md` § Deploy safety.

- **Lock in ONE variant the moment it's picked; never ship the A/B toggle.** Build the chosen one
  (undecided → STOP and ask me). The instant it ships (chosen, defaulted, or dev-panel-picked and
  merged), hardcode it and delete every loser AND its selection mechanism in THAT change. TEST: a grep
  for the switch or any dropped variant returns only the kept value.

- **DO ship each live experiment arm with a tester access path:** `references/testing-strategy.md` § Live variants.

### Data deletion — soft-archive, never hard-delete (default for user-facing deletes)

When building ANY interface where a user deletes / removes / clears their own content
(list items, drafts, history, saved records, uploads, messages, etc.), implement it as a
**soft archive**, not a hard delete — this is the default unless I say otherwise:
- Set an `archived: true` (+ an `archivedAt` timestamp) flag on the record and **filter it out
  of the user's views**. The user experiences it as deleted; the data stays in the datastore.
- Apply this to every new delete/remove affordance you build, including the backend route
  behind it (the route sets the archived flag; it does not call a real delete).
- **Exceptions where a hard delete IS appropriate:** account deletion / GDPR "delete my data" /
  legal erasure requests, and purging genuinely transient scratch/temp data. When unsure whether
  something qualifies as an exception, ask me first.
- Why, archived records and the legacy policy: `references/code-best-practices.md` § Single source of truth.

## From `rules/process.md`

### How to work — orchestration & process / Fan out verification, and only rebuild what changed

DO default to draft mode while Simon gives feedback: `references/workflow-loops.md` § Draft mode.

### How to work — orchestration & process / Research online BEFORE retrying — don't grind on a brick wall

DO search online (official docs, GitHub issues) after two failed attempts at the same wall, or first for an
unfamiliar library or opaque error. Detail:
`references/research.md` § Research before retrying.

### How to work — orchestration & process / Fix the CLASS of failure, not the one instance I reported

Name the class, rule, example and checks; tie each symptom's cause chain to logs/data; close after N
consecutive clean observations on its live surface: `references/planning-and-tracking.md` § Fix the class of failure.

### How to work — orchestration & process / Commit when a task is finished (durable authorization)

**When a task is complete and verified, commit it — you do NOT need to ask first.** This is standing
authorization overriding the default ask-first behavior (`references/git-pr-deploy.md` § Git, PRs, integration).
If on the default branch (`main`), create a branch first.

**DEFAULT: push each finished commit to its tracking branch when it backs an open PR or is shared for
review or testing** (a teammate's PR counts); no PR outside the harness: commit only. A bare "wait"/"hold"
pauses it. Merge remote, never rebase/force: `references/git-pr-deploy.md` § Git, PRs, integration.
TEST: `git rev-list --count @{u}..HEAD` is 0 at every check-in on such a branch.

**Write a navigable commit, one per stage: ONE logical unit per commit** — a finished
task/fix/phase/milestone/copilot-slice, committed before the next; if the body needs "and also", split
it, and several done → one commit each. Subject/body format + the never-`-m`-always-`-F` rule:
`~/.agents/references/git-pr-deploy.md`. TEST: at most one finished logical unit sits uncommitted in a
green tree.

### How to work — orchestration & process / Checkpoint before a risky change

Before a change touching more than about three files, commit the good state or branch first:
`references/planning-and-tracking.md` § Checkpoint before a risky change.

### How to work — orchestration & process / Git worktree discipline

In a git worktree (e.g. `.claude/worktrees/<name>/`), **use the worktree path prefix for every file
operation** (Read/Edit/Write/Bash). Never write to the main checkout, and **never revert, commit, or
disturb my uncommitted WIP** in the main repo. **DON'T write repository config from a worktree**
(`references/git-pr-deploy.md` § Worktrees share one config).
TEST: no task runs `git remote set-url` or a `git config` write inside a worktree.

### How to work — orchestration & process / Clean up after yourself — no residual processes or scratch artifacts

- **Claim a port lane and heavy lease before binding, building or booting.** Use `bin/port-slot.sh`
  and `python3 ~/.agents/bin/local-capacity.py run --owner <session-id> -- <cmd>`.
  Every heavy step holds a lease. Act on a `watchdog:` line naming this session at once.
  Never kill a live owner's build or simulator; only a printed `reclaim-sim` frees an ended owner's.
  Detail: `references/dev-server-hygiene.md` § Machine-wide capacity.

- **Never install a persistent background process** (login item, LaunchAgent/LaunchDaemon, cron,
  always-on watcher) without asking first — and if you add one for a task, remove it AND its
  registration when done. Only the nightly job, its Linux cleanup timer and the self-removing quota resume
  timer are allowed; prefer on-demand (`references/dev-server-hygiene.md`); pace and resume long runs with
  `references/usage-limits.md`.

### Project documentation rule

DO apply `references/project-instructions.md` before any project documentation read or update, and
keep a project's `CLAUDE.md` and `ABOUT.md` accurate together (§ Keep CLAUDE.md and ABOUT.md current).

## From `rules/security.md`

### MCP and CLI credential safety

DO apply `rules/connectors.md` for capability discovery and the auth gate before asking Simon to log
in. Preserve credential boundaries and confirmed policy denials across every path.
TEST: a missing tool or signed-out browser alone never triggers a service-wide auth claim.

## From `rules/self-healing-config.md`

DO route around a config defect blocking Simon's ask (another route); queue its repair in
`.context/config-lessons.md` for session end, unless the ask is config, no route exists or he says fix now.
DO send it, and each config wish or lesson, to the config Sub-orchestrator: it repairs and lands
(`references/parallelization.md` § Agent roles).

TEST: no repair runs while his ask waits.

## From `rules/ui-conventions.md`

### Scope

Applies when building or editing a user interface: `.tsx`, `.jsx`, `.vue`, `.svelte`, `.css`,
`.scss`, and any template that renders one. Nothing here applies to CLI output, logs, agent docs
or API responses. If the task is not UI, skip this file.

### Scope / Button order — negative LEFT, positive RIGHT

In a horizontal button pair the dismissive action goes **left** (first in the DOM), the affirmative
**right**: Cancel / Save, Back / Continue, ✗ / ✓. shadcn `AlertDialog` does this (`AlertDialogCancel`
then `AlertDialogAction`); match it in custom `DialogFooter`s and inline edits. Vertical stacks are exempt.

### Scope / Label-first is the default for every region — new and edited (system rule)

A "region" = any titled block (section/card header, modal, step, settings row). The default holds when
a region is BUILT, not only edited — never left for a later sweep. A row in a list or a card in a set
matches its siblings: when they all carry a description, so does the new one.

**DO** default every region to one LABEL — its title alone, 2-5 words, no verb ("Voice").
**DO** add a second block (`subtitle`/`description=`, or a `<p>` under the title) ONLY when it states
behaviour invisible on screen whose loss costs money, data, or a wrong choice — a price, a dry-run
"nothing was billed", an upload limit, a consent target. One line, once.
**DO** put occasional detail behind a disclosure (Details toggle), not inline.
**DON'T** ship a block that restates the title, a label, an adjacent control, or what a clickable thing
obviously does — new or edited. Delete it, don't shorten it; four cards need no "pick one".
**DON'T** let a container's subtitle go stale: a first-step description must still hold when a later
step replaces the body.

TEST: a title+subtitle region has NO subtitle, or one naming a cost/data/wrong-choice consequence.
Count blocks before/after — no drop means you compressed, not deleted.

### Scope / Illustrations are generated images, not hand-drawn SVG

**DO make every new illustration or scene a generated raster from the Codex subscription image
tool** (`references/agent-hosts.md` § Image generation, no spend). Hand-written SVG stays for icons,
logos and simple shapes.
TEST: no new illustration in the diff is a hand-authored `<svg>` path drawing.

### Scope / Motion where it fits, checked against the platform

DO add brief motion tied to the person's action without being asked (a dismissed card fades and
collapses, a state change cross-fades), only after checking the platform owner's guidance (Apple HIG
Motion, Material motion); off under Reduce Motion. DON'T animate on every screen open (rings, charts).
TEST: each new animation cites its guidance page and has a Reduce Motion path.

### Scope / Build from what the app already has

**DO build each new element from the app's existing component for its role, name it, and match a new
treatment (empty or error state with a next step, spacing) on every sibling path:**
`references/code-best-practices.md` § Mount a shared part. TEST: a screenshot shows it by its neighbours.
