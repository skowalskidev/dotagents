# Before you check a merged change in real use

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/process.md`

### How to work — orchestration & process / "Run to completion" means DON'T END THE TURN — a progress report is not a deliverable

**Work in fix → verify → fix loops.** Close every change only after real use proves its intended outcome.
No reading is not a good reading.
Register its metric and bounded observations in that file's § Runtime asks. [`references/planning-and-tracking.md § Runtime asks`]

### How to work — orchestration & process / Prove every point of the ask was built, before handing back

**DO hold a deployed system's runtime clause open until production shows it after deploy:**
same file, § Runtime asks. [`references/planning-and-tracking.md § Runtime asks`]

### How to work — orchestration & process / Commit when a task is finished (durable authorization)

**DO run a merged PR's whole Deploy TLDR, switch turn-ons included, on Simon's merge or deploy word**
unless he says keep it off: same file, § A merge word runs the Deploy TLDR. [`references/git-pr-deploy.md § A merge word runs the Deploy TLDR`]
