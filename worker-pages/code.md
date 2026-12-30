# Before the first edit of code

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/engineering-standards.md`

### Harden fully — never trade protection against a working app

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

### Build for realistic use

A product throttle, guard, limit or edge path is only for a case real use hits, or to prevent data loss, a security hole or a real
cost. A money case counts when one normal buyer can reach it, else note its count (`references/code-best-practices.md`, same section). [`rules/engineering-standards.md`]

### Non-essential work runs in the background

Telemetry, logging, analytics, prefetch, monitoring and sync never slow or break what the person does: start them early, don't wait for
them, and catch their failures. Required payment, access and data checks keep their guarantees
(`references/code-best-practices.md` § Background side work).

### Single source of truth

Two copies drift, so a value, state or behaviour has ONE owner and every other place draws from it. "Centralise", "extract", "share and
reuse", "make it DRY" and "SRP" all mean this: find every place that does it again, move it with its state into the owner, rewire them
all, delete the copies (`references/code-best-practices.md` § Single source of truth).

### Legacy support policy

- Build only the new way and remove the old one. Ask him about keeping it only when removing it breaks active users or deployed code.
- **When changing a data format/schema, ALWAYS ship a migration script that brings the
  old data up to the new format** — and run it (or hand it off with clear deploy-order
  instructions). Never leave the codebase reading the old shape: no deprecated fields, no
  read-time fallbacks, no dead code kept "for old data." The migration is what lets the
  new code be the ONLY path. A transitional read: `references/git-pr-deploy.md` § Deploy safety.

- One variant once it is picked: the losers and the switch between them go in the same change. Not decided yet: ask him.

### Data deletion — soft-archive, never hard-delete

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
