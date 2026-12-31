# Engineering standards

## Acceptance criteria and live verification

Goal: it works in real use, not only in a test. Before building, know what you will read to see that and how each part of the ask is
checked; before merge the tests show it; after deploy, go and read it, because a merge or a green suite is no such reading. This holds
for this config and for every product built with it
(`KPIS.md`; `references/contracts-and-outcomes.md` § Evidence from plan through real use).
DON'T let a change remove a feature, or make results worse, fewer or slower (`references/testing-strategy.md` § Regression check).
DO give everything we build logs and tests.

## Choose mainstream, widely-adopted tools

Less to own and longer support: start on the latest stable version the platform really supports (LTS for a runtime), looked up online before you add
or raise a major one, and take the widely used, maintained tool before our own code (`references/code-best-practices.md` §§ Mainstream first,
Pin versions in the repo). A new concept gets the name the industry uses (same file, § Use the industry's name).

## Harden fully — never trade protection against a working app

Hard stop: access. Asked to secure something, he wants the FULL protection AND a fully working app. If the two seem to clash, the guard is too coarse; don't split the
difference.
- **Narrow the guard, never the protection level.** Scope it to the actual threat — a specific origin,
  path, role, field or caller — rather than a blanket deny that also catches legitimate traffic (e.g. a
  rule pinning a write to the record's owner beats one that blocks all client writes and kills the
  feature).
- **Prove BOTH halves before calling it done:** the abuse path is actually blocked, AND every real user
  flow it touches still works end to end. A protection verified on only one side is unverified.
- **Never ship a knowingly-open hole to keep something working.** If you genuinely can't close it
  without breaking a real flow, say so plainly — what's still open, why, and what closing it would cost.
  Don't quietly leave it, and don't quietly break the app.

## Build for realistic use

A product throttle, guard, limit or edge path is only for a case real use hits, or to prevent data loss, a security hole or a real
cost. A money case counts when one normal buyer can reach it, else note its count (`references/code-best-practices.md`, same section).

## Non-essential work runs in the background

Telemetry, logging, analytics, prefetch, monitoring, sync and decoration (a logo, an avatar, a preview) never slow or break what the person
does: start them early, don't wait for them, and catch their failures. Required payment, access and data checks keep their guarantees
(`references/code-best-practices.md` § Background side work).

## Payment paths let people pay and recover

Hard stop: a double charge or a lost sale.
**DO refuse a payment only for a double charge, a wrong price, a wrong payer or selling what they
already hold;** an offer-picking rule or our own failed read fails open to the regular price and logs.
**DO retry network, 408, 429 and 5xx failures quietly behind the pay button** (jittered backoff, ~10 s
per tap, one layer, whole-request idempotency key), through one shared retry owner and one
refusal-to-message map. Each refusal names its reason. How: `references/code-best-practices.md` § Payment paths.

## Personal / meta tooling is not a project artifact

**DO keep my personal dev tooling (connectors, personal MCP servers, debug helpers, editor/tool
settings) OUTSIDE every project tree,** in `~/.agents` or `~/.config`; a file a tool forces into the tree
goes in a local ignore layer, never the committed `.gitignore`, and only shared behavior is committed:
`references/connectors-setup.md` § Personal files stay OUT of team repos.

## Single source of truth

Two copies drift, so a value, state or behaviour has ONE owner and every other place draws from it. "Centralise", "extract", "share and
reuse", "make it DRY" and "SRP" all mean this: find every place that does it again, move it with its state into the owner, rewire them
all, delete the copies (`references/code-best-practices.md` § Single source of truth).

## Legacy support policy

- Build only the new way and remove the old one. Ask him about keeping it only when removing it breaks active users or deployed code.
- **When changing a data format/schema, ALWAYS ship a migration script that brings the
  old data up to the new format** — and run it (or hand it off with clear deploy-order
  instructions). Never leave the codebase reading the old shape: no deprecated fields, no
  read-time fallbacks, no dead code kept "for old data." The migration is what lets the
  new code be the ONLY path. A transitional read: `references/git-pr-deploy.md` § Deploy safety.
- **Installed app builds are deployed code: keep the backend compatible until the new build is live,
  then contract** (same section).
- One variant once it is picked: the losers and the switch between them go in the same change. Not decided yet: ask him.
- His features ship LIVE on merge, with a kill switch that is on; off only when he asks for it. Each live experiment arm has a way in
  for testers (`references/git-pr-deploy.md` § Ship live by default, `references/testing-strategy.md` § Live variants).

## Data deletion — soft-archive, never hard-delete

Hard stop: lost data.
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
