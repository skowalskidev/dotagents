# Before the first test, build or walk

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `CLAUDE.md`

  - `testing-strategy.md` — the Hotfix/Light/Standard/Deep tiers, scenario preconditions checked by `bin/scenario_preconditions.py` before every walk step, Deep-tier connector gap hunts and scenario rounds, reproduce-first bug fixes with a control case, test gates, the project's CI gate list, live production variants with the tester access path each ships and default listed-account targeting without added loading cost, the proof steps for a paced human walk, production compatibility gates with production incident replay and the sibling symptom sweep for a fix PR, a seen failure (base or mutant) behind every covered test, the four value-safety answers for a money or access PR, source fidelity, isolated previews and immediate existing-stack phone sharing, recompute verification, local time-driven simulations, the pre-merge end-to-end walk on a local stack, the old app build walked against the new backend, browser first, simulator for phone parts, and the resource preflight that sizes a heavy run's workers to the box's memory.
  - `screenshot-review.md` — final-batch screenshot refresh, what counts as a visible surface (server-rendered answers and bot posts included) and the no-surface `Checked outputs:` line, evidence and report schema, the PR evidence template (`bin/pr-evidence.py`), the single step-aligned base/head review video with chapters and written per-scenario verdicts, plus the hand-off check (pass table over every state) for any visual artifact.

  - `ios-simulator.md` — simulator preflight, staged execution, local-backend safety, Claude opening the GUI and driving/capturing with XCUITest, preview evidence, bounded hand-back and recovery, deleting the devices a session created (`agent` and `for <name>` devices kept).

## From `rules/connectors.md`

### Prod / live safety (never write unless I ask for that specific write)

DO make app-store sandbox purchases unasked (test traffic, no prod write):
`references/testing-strategy.md` § App-store sandbox purchases.

## From `rules/engineering-standards.md`

### Acceptance criteria and live verification

DON'T let a change remove a feature, or make results worse, fewer or slower.
How: `references/testing-strategy.md` § Regression check.

## From `rules/process.md`

### How to work — orchestration & process / Fan out verification, and only rebuild what changed

DO start each heavy check (builds, full suites, typecheck, device walks, captures, judges, stages,
CI) ONCE, after every build item and review/fix round lands on one head; a plan or handoff order never
moves one earlier. Between edits only the affected test file and analyze on touched files; allow a
concrete diagnostic or Simon's ask. Keep hooks/CI: `references/testing-strategy.md` § Verify once, at convergence.
DO double-tap a suite: settle the design and expected outcomes, run it once collecting every failure,
fix all, rerun once (same file, § Double tap). [`references/testing-strategy.md § Double tap`]

DO size each check to the change's tier, then walk each changed journey e2e on a local stack, browser
first, before PR-ready: `references/testing-strategy.md` §§ Size the checks to the
change, Defects first, Pre-merge end-to-end on a local stack and Native simulator suites.
DO skip Mac-only work with `bin/host_platform.py`'s reason: `references/remote-machine-setup.md` § Host platform.

DO push a finished fix rather than wait on a local slot, name the real blocker in every status and
launch every ready stage at once: `references/parallelization.md` §§ Parallelize
verification, across tasks AND stages.
TEST: no routine per-edit/feature/commit/feedback runs; each heavy check names its head, which equals
the pushed head or records why; at most 1 full judge round plus 2 delta passes per PR; at most 2
full runs of a suite per batch.

### How to work — orchestration & process / Self-verify every visual deliverable before handing back — the default

**DO open the exact artifact a human will open (web UI in Chrome for Testing, `browser-debugging.md`;
or the built mockup, board, dashboard, report, image, PR media) and check every
state he can switch to for blank and clipped content,** viewing one screenshot per view type. On any
failure fix and re-run the WHOLE check until every row passes; hand off with the pass table and
screenshots path. Thresholds and tool: `references/screenshot-review.md` § Hand-off check. DO apply § Refresh after the follow-up batch
by default for UI ticket work.
**DO view a phone-width screenshot of every changed section from this build before handing over a preview link, and name its path;** § Hand-off check.
**DO measure a supplied-design build** (`references/workflow-loops.md` § Build from a supplied design
source); hand off its report, never an eye comparison.
TEST: a visual hand-off with no pass table over every switchable state of the file actually opened, a
visible overlap/overflow/cutoff, or a design build with no PASS report broke the rule.

**Seed the backend, hand me the frontend.** For new UI, seed only what the UI can't create and walk me
through entering the data myself; never report verified past a new input:
`references/screenshot-review.md` § Seed the backend, hand me the frontend.
**DO open any preview Simon asks to try in the test browser yourself, unprompted; a URL is never the
hand-over:** `references/browser-debugging.md` § The test browser. TEST: each preview mention, repeats
too, names the tab and start screen seen that turn.
