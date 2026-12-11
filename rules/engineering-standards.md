# Engineering standards

## Versions — start with the latest stable

**Default to the latest stable versions** of the runtime and deps when scaffolding or adding tooling,
not whatever a template pins. For a managed platform (Firebase / Google Cloud, Vercel, AWS), pick the
newest version it **actually supports** — verify against its current docs, don't assume. Prefer current
LTS for runtimes.

**Before adding or upgrading a major dependency** (React, Node, Firebase, Next.js, Tailwind,
TypeScript), **research the latest-stable version online first**, then encode it in the repo and verify
each bump: `references/code-best-practices.md` § Pin versions in the repo.

## Choose mainstream, widely-adopted tools

When proposing or picking a tool, library, service, or approach, **default to the option with the
widest adoption and clearest community consensus** — official or large-org backing, high adoption
(stars / downloads / market share), active maintenance, and abundant docs. **Avoid niche / low-star
projects unless I explicitly ask for one**; a clever tool with 23 GitHub stars is a maintenance and
security risk, not a recommendation.

- **Cite the adoption signal** when you recommend: who backs it, rough stars/downloads, that it's
  actively maintained — from primary sources (the project's own repo/docs), per `process.md`.
- **Name the mainstream alternative you rejected and why**, so I can judge the call.
- **DO name the mainstream option and its adoption signal before writing a new utility, adding a
  dependency or starting a heavy run;** a deviation is justified there: `references/code-best-practices.md`
  § Mainstream first. `hooks/mainstream-first-guard.py` asks.
- **The same bar applies to a SOLUTION adopted from research**, not just to a tool:
  `references/research.md` § Source order.
- **DO research the name before the first new artifact exists,** naming from the majority vendor
  term with the tally in the plan: `references/code-best-practices.md` § Use the industry's name.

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
hits** (usage data, a reported bug, platform docs) or to prevent money or data loss, a security hole or a
real cost; security and payments keep their sections. TEST: each new guard names the usage or cost it
protects. How: `references/code-best-practices.md` § Build for realistic use.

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

When a value, piece of state, or behaviour is used in more than one place, give it **one authoritative
source** and derive every other use from it — never copy it into a second location that then has
to be kept in sync, because it inevitably drifts. Design so things **cannot** get out of sync,
rather than adding code to re-sync them.

**"Centralise", "extract", "share and reuse", "make it DRY", "SRP" — I mean the same thing by all of
these.** Find every place re-implementing that logic, behaviour or component; move it into ONE
authoritative owner with a single responsibility; rewire every site to draw from it; delete the
copies. The shared owner takes the STATEFUL logic too, not just the presentational shell — a partial
extraction that leaves each call site re-wiring its own state has not done the job.

- **Derive over store.** Don't persist state you can compute from an existing source. Store a
  value only when it genuinely must be recorded (can't be recomputed, or recomputing is too
  costly) — a stored copy is one more thing that drifts.
- **One source per fact.** A number shown in several surfaces (an SMS, a landing page, a call
  script) must all read the SAME source.
- **Single responsibility.** Each module/function/document owns one concern; put a piece of state
  where that concern lives, under a name that says what it is.
- **Share BEHAVIOUR, not just values.** A convenience — debounced autosave, optimistic update,
  retry, undo, a keyboard handler — is extracted to one shared owner the moment it appears a SECOND
  time. When extracting, port the most COMPLETE existing implementation's edge cases into that owner,
  never the newest copy's: a reimplementation silently drops the details that made the original
  correct, and nothing fails loudly.
- **A new guard belongs on every path that needs it, in the same change.** SSOT governs ADDITIONS,
  not just extractions: after adding a rule, check, constraint or validation to one path, grep for the
  sibling paths doing the same job and either fix them too or say why they're exempt — better still,
  put it in the shared owner both paths already read. A guard living on one path only is a defect the
  other paths keep reproducing.
- **Read the current setting.** When a setting changes, in-flight and derived behavior must read
  the UPDATED value, not a snapshot taken earlier — and account for race conditions when the
  setting can change while work is running.
- **DO apply a rule many current and future consumers need (test traffic, permissions, prices,
  eligibility) at one shared boundary the moment a second consumer needs it:** a view, default scope,
  middleware, write-time trigger or base class, fed at the source event, plus a drift-guard test.
  TEST: a new consumer gets the rule with zero code of its own; "remember to filter" is never it.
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
- **Lock in ONE variant the moment it's picked; never ship the A/B toggle.** A toggle, flag, persisted
  setting, two live paths, or mockup options all count. Build the chosen one (undecided → STOP and ask
  me). The instant it ships — chosen, defaulted, or dev-panel-picked and merged — hardcode it and delete
  every loser AND the selection mechanism (toggle, branch, dead CSS/storage, persisted setting + its
  strip-migration, loser-only test) in THAT change, never a later pass. TEST: a grep for the switch or
  any dropped variant returns only the kept value.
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
