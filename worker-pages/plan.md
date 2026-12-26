# Before you plan or pick an approach

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `CLAUDE.md`

  - `research.md` (verify before answering: every claim, pick and human step read this turn, double-checked, with a Stop backstop) · `contracts-and-outcomes.md` · `planning-and-tracking.md` (inherited feature criteria, standing orders, current-turn answer check and next-input work context) · `planner-lessons.md` · `parallelization.md` (fleet work/capacity events, proactive queue refill, load-aware placement and measured migration admission) · `testing-strategy.md` · `dev-server-hygiene.md` · `code-best-practices.md` · `git-pr-deploy.md` (dependent PR integration before landing, guarded rollout, native rollback proof, deploy verification and task-owned temporary refs) · `ticket-lifecycle.md` · `api-empirical-iteration.md` · `browser-debugging.md` · `connectors-setup.md` (task-bound keyless data broker, bounded source readers) · `config-database.md` · `production-monitoring.md` · `skill-stack.md` · `user-journey-review.md` · `human-pacing.md` · `progress-bar.md` · `tldr-report-formats.md` · `remote-machine-setup.md` · `mainstream-audit.md`

## From `rules/communication.md`

### A pasted example shows intent, not a spec

**DO act on the rule behind a pasted example, never its specifics.** TEST: `references/tldr-report-formats.md` § Pasted example.

## From `rules/engineering-standards.md`

### Acceptance criteria and live verification

**DO apply `KPIS.md` to this config and every product or PR built with it.** Before implementation,
write criteria; before merge, prove their tests, isolate telemetry in the background and arm real-use
checks with an owner, cadence and deadline. After deploy, verify smoke and each criterion in real use.
TEST: missing tests, signals or plan proof fail the ship and landing gates; registration alone
never proves the outcome. How: `references/contracts-and-outcomes.md` § Evidence from plan through real use.

### Versions — start with the latest stable

**Default to the latest stable versions** of the runtime and deps when scaffolding or adding tooling,
not whatever a template pins. For a managed platform (Firebase / Google Cloud, Vercel, AWS), pick the
newest version it **actually supports** — verify against its current docs, don't assume. Prefer current
LTS for runtimes.

**Before adding or upgrading a major dependency** (React, Node, Firebase, Next.js, Tailwind,
TypeScript), **research the latest-stable version online first**, then encode it in the repo and verify
each bump: `references/code-best-practices.md` § Pin versions in the repo.

### Choose mainstream, widely-adopted tools

**DO use the maintained mainstream package, model or service that covers Simon’s outcome. Verify a
claimed gap in current owner docs before rejecting it. Keep the option for minor or unrequested gaps.
When our implementation misses acceptance, reopen the original rejection before another patch.**
Adoption signals, exceptions, examples and the tested decision receipt: `references/code-best-practices.md`
§ Mainstream first and `hooks/mainstream-first-guard.py`.
- **DO give the model the judgement and the vendor SDK the protocol: the plan's `## Reuse` table names,
  per component, the model feature, SDK or library covering it; own code only on a `nothing upstream
  does <X>` row:** `references/code-best-practices.md` § Reuse table.
- **The same bar applies to a SOLUTION adopted from research**, not just to a tool:
  `references/research.md` § Source order.
- **DO research the name of every new concept before it exists** (glossary first), naming from the
  majority vendor term: `references/code-best-practices.md` § Use the industry's name.

## From `rules/process.md`

### How to work — orchestration & process / Claims about third parties must come from primary sources

DO apply `references/research.md` §§ Claims about third parties, Attributing behaviour to an outsider
and Attributing a defect to a change to each claim on another product, applied practice, outside cause
or defect's change; run `/sk:meta-verify-best-most-popular-approaches-online` unasked for each product,
library, build-vs-library or UX pick and "by design" or "not possible" claim put to Simon, pick first.
TEST: each cites the owner's page or the identifiers matched.
DO decide every business, revert, A/B, price, ads or regression call on LTV:CAC and revenue per user
(`/sk:plan-corroborated-data-verdict-ltv-cac-revenue-per-user`); send each money, access or data call,
and each verdict Simon acts on, to its § Independent judges.
TEST: each judge's position is listed.

### How to work — orchestration & process / Phased execution — only when I ask for it

On an ask for phases, spacing or a stop after each stage: `references/planning-and-tracking.md` § Phased execution.

### How to work — orchestration & process / Check whether the project declares expected outcomes, before changing a unit

DO treat a project's contract registry or acceptance criteria as authoritative: its criteria stay true across
your change though a suite is green. Why: `references/contracts-and-outcomes.md`.

## From `rules/skills-workflow.md`

### Installed Skills — organised by repo source / [sk] / [sk-work] — my own skills (not enumerated here)

Third-party packs and how to call them: references/skill-stack.md § Third-party skill packs.

### Workflow Rules / Other repos' skills (manual — suggest, don't auto-run)

Which third-party skill stacks on which task shape (the design chain, `/investigate` before fixes,
brand-guardian as context) lives in `references/skill-stack.md`, not duplicated here. Never auto-run
them; when asked which to use or when listing, name the repo + how to invoke, read from the runtime
list, and show what is actually installed.
