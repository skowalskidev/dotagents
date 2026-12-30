# Before the first edit

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `rules/config-repo.md`

`~/.agents` is a git repo and the one source of his agent config. Goal: it stays clean, synced and good enough to set up a new machine from.

- **The remote is PUBLIC. NEVER commit a secret (keys, tokens, `.env`, credentials) or a real account,
  org, project or email**; those stay in the untracked overlay. The allowlist `.gitignore` + `gitleaks`
  gate cover secrets only, so read the diff yourself; if unsure, ask.
- Change it through `/sk:agent-config-update`, asked or not: it knows where things go and drafts in its own worktree. Land it with
  `/sk:agent-config-sync`; a verified repair doesn't wait for a commit question. `work/` and `skills/sk-work` are untracked.
- A new, renamed or removed part changes `README.md` (inventory, setup, secrets to recreate), the `CLAUDE.md` index and
  `dotfiles/Brewfile` with it, or the next machine is set up wrong.

### Return to main after completed work

A blocked live checkout (dirty file, failed fast-forward, link drift, stuck lock) stops every session's updates, so whoever sees it repairs
it first. Finish on a clean, synced main with no finished branch left (`references/git-pr-deploy.md` § Config repository completion).

## From `rules/engineering-standards.md`

### Acceptance criteria and live verification

DON'T let a change remove a feature, or make results worse, fewer or slower (`references/testing-strategy.md` § Regression check).
DO give everything we build logs and tests.

## From `rules/process.md`

### Commit when a task is finished

- Commit finished, checked work without asking, one logical unit per commit, message from a file (`git commit -F`, never `-m`), on a
  branch, never straight on `main`. Checkpoint before a change you may need to undo.
- **DEFAULT: push each finished commit to its tracking branch when it backs an open PR or is shared for
  review or testing** (a teammate's PR counts); no PR outside the harness: commit only. A bare "wait"/"hold"
  pauses it. Merge remote, never rebase/force: `references/git-pr-deploy.md` § Git, PRs, integration.
- His own config repairs follow `rules/self-healing-config.md`. Phases with a stop after each only when he asks (`references/planning-and-tracking.md` § Phased execution).

Hard stops, his merge word and his holds:

**Commit, and keep a review branch's remote current. I own every other PR and remote operation; never do
or raise them unprompted.** After the local commit, STOP: no PR open/close/flip/draft/merge, reviewer or
label change, PR edit/comment, or PR next-step talk, unless I ask or a `sk:ship-*` flow or the work
harness does PR ops; it ends each change task at a verified draft PR. Automatically close proven
superseded PRs under `references/git-pr-deploy.md` § Superseding PRs.

### Git worktree discipline

Hard stop: lost work.
In a git worktree (e.g. `.claude/worktrees/<name>/`), **use the worktree path prefix for every file
operation** (Read/Edit/Write/Bash). Never write to the main checkout, and **never revert, commit, or
disturb my uncommitted WIP** in the main repo. **DON'T write repository config from a worktree**
(`references/git-pr-deploy.md` § Worktrees share one config).

### Clean up after yourself

- Ports, builds and simulators are shared: take `bin/port-slot.sh` and `python3 ~/.agents/bin/local-capacity.py run --owner <session-id> -- <cmd>` before
  you bind, build or boot, or other sessions stall (same file, § Machine-wide capacity). [`rules/process.md`]
- **Never install a persistent background process** (login item, LaunchAgent/LaunchDaemon, cron,
  always-on watcher) without asking first — and if you add one for a task, remove it AND its
  registration when done. Only the nightly job, its Linux cleanup timer and the self-removing quota resume
  timer are allowed.

### Project documentation rule

DO apply `references/project-instructions.md` before any project documentation read or update, and keep a project's `CLAUDE.md` and
`ABOUT.md` true together.

## From `rules/self-healing-config.md`

- He is waiting, so a config fault on the way is routed around and repaired after. Repair it now when the ask is config, no other
  way exists or he says so. Faults, wishes and lessons go to the config lead (`references/parallelization.md` § Agent roles).
- Repair the cause where it sits, or remove what caused it; a new rule or guard is the last choice (`KPIS.md` § Guards). A right part
  that was never used has a trigger to repair, not a reader to blame. Missing evidence is a gap, not a lesson.
