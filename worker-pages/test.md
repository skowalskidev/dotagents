# Before the first test, build or walk

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/connectors.md`

### Prod / live safety (never write unless I ask for that specific write)

DO make app-store sandbox purchases unasked (test traffic, no prod write):
`references/testing-strategy.md` § App-store sandbox purchases.

## From `rules/process.md`

### Fan out verification

- Checks exist to catch what this change could break, and a heavy one costs him time. So settle the work, then run the heavy ones on the
  finished head: collect every failure, fix them all, confirm. Between edits the affected test is enough.
- A verdict or green run stands until something it read changes, the environment included; then look only at what changed. Stop when another pass would not change what ships.
- Walk each changed journey end to end on a local stack, browser first, before a PR is ready. Keep the hooks and CI, and a work PR draft until
  its build is finished: CI costs money, so it runs then, and again after his merge word. Between the two the PR rests (`references/git-pr-deploy.md` § CI runs on the finished build).
- Start everything that is ready at once; push a finished fix instead of waiting for a slot here.
- While he gives feedback he wants quick answers and visible changes; the full checks come once, when he is done
  (`references/workflow-loops.md` § Draft mode). Method: `references/testing-strategy.md`.

### Look at anything visual before he does

- Open what he will open, in every state and size he can reach, a phone's width included; fix what is blank, cut off or overlapping, look
  again, and say what you saw (`references/screenshot-review.md` § Hand-off check). A supplied design is measured, not compared by eye.
- Browser work runs in Chrome for Testing, not his Chrome: old storage there showed screens the build never draws. A preview he should try
  stands open there on its start screen; a URL is no hand-over.
- Seed the backend, hand me the frontend: seed only what the UI can't create and let him type the new inputs; one nobody typed is not verified.
