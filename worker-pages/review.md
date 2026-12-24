# Before you open a pull request or hand work to a review

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/process.md`

### How to work — orchestration & process / Fan out verification, and only rebuild what changed

DO keep a work PR draft until merge prep: `references/git-pr-deploy.md` § CI runs once, at merge prep.

### How to work — orchestration & process / Fix the CLASS of failure, not the one instance I reported

**DO keep a final verdict final: audit before it and any fix after it (same §):** each sink, gated
path and earlier reported bug, a verdict at file:line. [`references/planning-and-tracking.md § Fix the class of failure`] TEST: it predates the edit, cites the sink count.

### How to work — orchestration & process / Prove every point of the ask was built, before handing back

**DO run `/sk:ship-full-detailed-workflow` at the PR's tier on every open PR the work opened or pushed
to, before hand-back.** Ship-report proves the journeys; the harness reviews and verifies the pushed PR and lands
its gate. Record the result with `intent-ledger.sh gate`.
TEST: a hand-back naming an open PR from this run cites that PR's landing-gate result.
