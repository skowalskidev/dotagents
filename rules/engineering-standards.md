# Engineering standards

## Acceptance criteria and live verification

**DO apply `KPIS.md` to this config and every product or PR built with it.** Before implementation,
write criteria; before merge, prove their tests, isolate telemetry in the background and arm real-use
checks with an owner, cadence and deadline. After deploy, verify smoke and each criterion in real use.
TEST: missing tests, signals or plan proof fail the ship and landing gates; registration alone
never proves the outcome. How: `references/contracts-and-outcomes.md` § Evidence from plan through real use.

DON'T let a change remove a feature, or make results worse, fewer or slower.
How: `references/testing-strategy.md` § Regression check.

DO give everything we build logs and tests.

## Versions — start with the latest stable

**Default to the latest stable versions** of the runtime and deps when scaffolding or adding tooling,
not whatever a template pins. For a managed platform (Firebase / Google Cloud, Vercel, AWS), pick the
newest version it **actually supports** — verify against its current docs, don't assume. Prefer current
LTS for runtimes.

**Before adding or upgrading a major dependency** (React, Node, Firebase, Next.js, Tailwind,
TypeScript), **research the latest-stable version online first**, then encode it in the repo and verify
each bump: `references/code-best-practices.md` § Pin versions in the repo.

## Choose mainstream, widely-adopted tools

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

## Harden fully — never trade protection against a working app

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

## Build for realistic use, not theoretical cases

**DO add a product throttle, guard, minimum interval, limit or edge-case path only for a case real usage
hits** (usage data, a reported bug, platform docs) or to prevent data loss, a security hole or a real cost. **A
money case counts when one normal buyer can reach it** (double tap, reload, back, slow network, retry); write a
rarer one down with its count, unbuilt. Security and payments keep their sections. TEST: each new guard names
the usage or cost it protects. How: `references/code-best-practices.md` § Build for realistic use.

## Non-essential work runs in the background

**DO run non-essential side work (telemetry, logging, analytics, prefetch, monitoring, sync and
non-essential reads) in the background by default, fire-and-forget from the user's path:** zero
awaited dependencies or added render/step waits. Start it before the step that needs it when inputs
are ready. Catch every failure; fall back, retry quietly or log without crashing or stopping progression.
Required payment, access and data checks keep their guarantees.
TEST: base versus head load/step timing is unchanged, and an injected side-work failure leaves the
flow working. How: `references/code-best-practices.md` § Background side work.

## Payment paths let people pay and recover

**DO refuse a payment only for a double charge, a wrong price, a wrong payer or selling what they
already hold;** an offer-picking rule or our own failed read fails open to the regular price and logs.
**DO retry network, 408, 429 and 5xx failures quietly behind the pay button** (jittered backoff, ~10 s
per tap, one layer, whole-request idempotency key), through one shared retry owner and one
refusal-to-message map. TEST: each refusal names its reason; no door has its own retry copy.
How: `references/code-best-practices.md` § Payment paths.

## Personal / meta tooling is not a project artifact — keep it out of the shared repo

**DO keep my personal dev tooling (connectors, personal MCP servers, debug helpers, editor/tool
settings) OUTSIDE every project tree,** in `~/.agents` or `~/.config`; a file a tool forces into the tree
goes in a local ignore layer, never the committed `.gitignore`, and only shared behavior is committed:
`references/connectors-setup.md` § Personal files stay OUT of team repos.

## Single source of truth — derive, don't duplicate (DRY / SRP)

Give a value, state or behaviour used in more than one place **one authoritative source** and derive
every other use from it; a synced copy drifts. Design so things **cannot** get out of sync.

**"Centralise", "extract", "share and reuse", "make it DRY", "SRP" — I mean the same thing by all of
these.** Find every place re-implementing that logic, behaviour or component; move it into ONE
authoritative owner with a single responsibility; rewire every site to draw from it; delete the
copies. The shared owner takes the STATEFUL logic too, not just the presentational shell — a partial
extraction that leaves each call site re-wiring its own state has not done the job.

- Worked examples and detail: `references/code-best-practices.md` § Single source of truth.

## Legacy support policy
- **Never add legacy support** unless explicitly asked; when changing how something works, **implement
  only the new way**, then **ask Simon if legacy support should be kept**. Default **no**: remove the old
  approach unless he requests backward compatibility. Only exception: removing it breaks active users or
  deployed code; discuss trade-offs first.
- **When changing a data format/schema, ALWAYS ship a migration script that brings the
  old data up to the new format** — and run it (or hand it off with clear deploy-order
  instructions). Never leave the codebase reading the old shape: no deprecated fields, no
  read-time fallbacks, no dead code kept "for old data." The migration is what lets the
  new code be the ONLY path. A transitional read: `references/git-pr-deploy.md` § Deploy safety.
- **Installed app builds are deployed code: keep the backend compatible until the new build is live,
  then contract** (same section).
- **Lock in ONE variant the moment it's picked; never ship the A/B toggle.** Build the chosen one
  (undecided → STOP and ask me). The instant it ships (chosen, defaulted, or dev-panel-picked and
  merged), hardcode it and delete every loser AND its selection mechanism in THAT change. TEST: a grep
  for the switch or any dropped variant returns only the kept value.
- **DO ship every new feature or offer LIVE on merge:** no switch at 0%, no "turn it on later", a kill
  switch ON; off only on Simon's quoted ask. Both: `references/git-pr-deploy.md` § Ship live by default.
- **DO ship each live experiment arm with a tester access path:** `references/testing-strategy.md` § Live variants.

## Data deletion — soft-archive, never hard-delete (default for user-facing deletes)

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
