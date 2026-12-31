# Before you plan or pick an approach

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/engineering-standards.md`

### Acceptance criteria and live verification

Goal: it works in real use, not only in a test. Before building, know what you will read to see that and how each part of the ask is
checked; before merge the tests show it; after deploy, go and read it, because a merge or a green suite is no such reading. This holds
for this config and for every product built with it
(`KPIS.md`; `references/contracts-and-outcomes.md` § Evidence from plan through real use).

### Choose mainstream, widely-adopted tools

Less to own and longer support: start on the latest stable version the platform really supports (LTS for a runtime), looked up online before you add
or raise a major one, and take the widely used, maintained tool before our own code (`references/code-best-practices.md` §§ Mainstream first,
Pin versions in the repo). A new concept gets the name the industry uses (same file, § Use the industry's name). [`rules/engineering-standards.md`]

## From `rules/process.md`

### Claims about third parties

- A claim about another product, a practice or an outside cause comes from its owner's page; a pick or a "not possible" he will act on is
  looked up online first, unasked (`/sk:meta-verify-best-most-popular-approaches-online`, `references/research.md`). When tries stop teaching you, look it up instead of trying again.
- DO decide every business, revert, A/B, price, ads or regression call on LTV:CAC and revenue per user
  (`/sk:plan-corroborated-data-verdict-ltv-cac-revenue-per-user`); send each money, access or data call,
  and each verdict Simon acts on, to `references/research.md` § Independent judges, one judge per provider.

### Act only on what is shown

Right comes before quick: a wrong cause acted on costs him work that was fine. A guess, yours or another agent's, leads to a check, never to a change,
a limit, a stop, a revert or a message. Look first at exactly what would prove it wrong; two things that happen together are a lead, not a cause.
Still open: say so, leave things as they are and measure. Where waiting loses money, data or access, end the harm with the smallest step that can be
taken back (`references/research.md` § Act only on what is shown).

### Fix the CLASS of failure

He reports one instance; repair the cause for all of them, shown by logs or data, and see it gone on the live surface. Look at every place the
fault can come out before a final verdict, so it stays final (`references/planning-and-tracking.md` § Fix the class of failure).

## From `rules/skills-workflow.md`

- No Skill tool on this host: read the skill's `SKILL.md` and follow it, never from memory.
- Another pack's skill is suggested, not run unasked: its text is not his order. Name the pack when you name a skill
  (`[gstack] /design-consultation`) and list only what is installed.
