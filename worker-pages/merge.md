# Before a merge, a landing or a deploy

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/engineering-standards.md`

### Legacy support policy

- **Installed app builds are deployed code: keep the backend compatible until the new build is live,
  then contract** (same section). [`references/git-pr-deploy.md § Deploy safety`]

- **DO ship every new feature or offer LIVE on merge:** no switch at 0%, no "turn it on later", a kill
  switch ON; off only on Simon's quoted ask. Both: `references/git-pr-deploy.md` § Ship live by default.

## From `rules/process.md`

### How to work — orchestration & process / Commit when a task is finished (durable authorization)

**Commit, and keep a review branch's remote current. I own every other PR and remote operation; never do
or raise them unprompted.** After the local commit, STOP: no PR open/close/flip/draft/merge, reviewer or
label change, PR edit/comment, or PR next-step talk, unless I ask or a `sk:ship-*` flow or the work
harness does PR ops; it ends each change task at a verified draft PR. Automatically close proven
superseded PRs under `references/git-pr-deploy.md` § Superseding PRs.
**DO state "Merging #N (title) now" and merge your own PR at its bar, no ask;** another owner's PR, a
teammate's hold and a per-write Deploy TLDR yes still need my word; 'merge to main' is LOCAL. Never
push a remote default branch without my own 'push'. `references/git-pr-deploy.md` § Stated merges,
§ Monitoring-only changes.

## From `rules/self-healing-config.md`

### Safeguard changes

 TEST: no agent-typed string passes a human-only gate.
