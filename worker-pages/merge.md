# Before a merge, a landing or a deploy

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/engineering-standards.md`

### Legacy support policy

- **Installed app builds are deployed code: keep the backend compatible until the new build is live,
  then contract** (same section). [`references/git-pr-deploy.md § Deploy safety`]

- His features ship LIVE on merge, with a kill switch that is on; off only when he asks for it. Each live experiment arm has a way in
  for testers (`references/git-pr-deploy.md` § Ship live by default, `references/testing-strategy.md` § Live variants).

## From `rules/process.md`

### Commit when a task is finished

**DO state "Merging #N (title) now" and merge your own PR at its bar, no ask, in my own tooling repos; a product PR
waits for my `merge #N`, except monitoring-only changes;** another owner's PR, a
teammate's hold and a per-write Deploy TLDR yes still need my word; 'merge to main' is LOCAL. Never
push a remote default branch without my own 'push'. `references/git-pr-deploy.md` § Stated merges,
§ Monitoring-only changes. His later "stop" or "hold #N" is yours to read and obey: no program does it for you.
