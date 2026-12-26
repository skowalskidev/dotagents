# Before the first edit

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `CLAUDE.md`

  - `workflow-loops.md` — continuous request reconciliation, modular execution, independent judgement, the shared plan/mockup dashboard, the shareable design board for mockup variants, building a screen 1:1 from a supplied design source, and draft mode (the default while I give feedback: quick answers and visible changes, the rest queued, every check once on "done").

## From `rules/engineering-standards.md`

### Acceptance criteria and live verification

DO give everything we build logs and tests.

### Legacy support policy

- **DO ship each live experiment arm with a tester access path:** `references/testing-strategy.md` § Live variants.

## From `rules/process.md`

### How to work — orchestration & process / Fan out verification, and only rebuild what changed

DO order every task, config and code alike, by `references/parallelization.md` § Order the work; its plan names the bottleneck first.

DO default to draft mode while Simon gives feedback: `references/workflow-loops.md` § Draft mode.

### How to work — orchestration & process / Research online BEFORE retrying — don't grind on a brick wall

DO search online (official docs, GitHub issues) after two failed attempts at the same wall, or first for an
unfamiliar library or opaque error. Detail:
`references/research.md` § Research before retrying.

### How to work — orchestration & process / Fix the CLASS of failure, not the one instance I reported

Name the class, rule, example and checks; tie each symptom's cause chain to logs/data; close after N
consecutive clean observations on its live surface: `references/planning-and-tracking.md` § Fix the class of failure.

### How to work — orchestration & process / Commit when a task is finished (durable authorization)

**When a task is complete and verified, commit it — you do NOT need to ask first.** This is standing
authorization overriding the default ask-first behavior (`references/git-pr-deploy.md` § Git, PRs, integration).
If on the default branch (`main`), create a branch first.

**DEFAULT: push each finished commit to its tracking branch when it backs an open PR or is shared for
review or testing** (a teammate's PR counts); no PR outside the harness: commit only. A bare "wait"/"hold"
pauses it. Merge remote, never rebase/force: `references/git-pr-deploy.md` § Git, PRs, integration.
TEST: `git rev-list --count @{u}..HEAD` is 0 at every check-in on such a branch.

**Write a navigable commit, one per stage: ONE logical unit per commit** — a finished
task/fix/phase/milestone/copilot-slice, committed before the next; if the body needs "and also", split
it, and several done → one commit each. Subject/body format + the never-`-m`-always-`-F` rule:
`~/.agents/references/git-pr-deploy.md`. TEST: at most one finished logical unit sits uncommitted in a
green tree.

### How to work — orchestration & process / Checkpoint before a risky change

Before a change touching more than about three files, commit the good state or branch first:
`references/planning-and-tracking.md` § Checkpoint before a risky change.

### How to work — orchestration & process / Git worktree discipline

In a git worktree (e.g. `.claude/worktrees/<name>/`), **use the worktree path prefix for every file
operation** (Read/Edit/Write/Bash). Never write to the main checkout, and **never revert, commit, or
disturb my uncommitted WIP** in the main repo. **DON'T write repository config from a worktree**
(`references/git-pr-deploy.md` § Worktrees share one config).
TEST: no task runs `git remote set-url` or a `git config` write inside a worktree.

### How to work — orchestration & process / Clean up after yourself — no residual processes or scratch artifacts

- **Claim a port lane and heavy lease before binding, building or booting.** Use `bin/port-slot.sh`
  and `python3 ~/.agents/bin/local-capacity.py run --owner <session-id> -- <cmd>`.
  Every heavy step holds a lease. Act on a `watchdog:` line naming this session at once.
  Never kill a live owner's build or simulator; only a printed `reclaim-sim` frees an ended owner's.
  Detail: `references/dev-server-hygiene.md` § Machine-wide capacity.

- **Never install a persistent background process** (login item, LaunchAgent/LaunchDaemon, cron,
  always-on watcher) without asking first — and if you add one for a task, remove it AND its
  registration when done. Only the nightly job, its Linux cleanup timer and the self-removing quota resume
  timer are allowed; prefer on-demand (`references/dev-server-hygiene.md`); pace and resume long runs with
  `references/usage-limits.md`.

### Project documentation rule

DO apply `references/project-instructions.md` before any project documentation read or update, and
keep a project's `CLAUDE.md` and `ABOUT.md` accurate together (§ Keep CLAUDE.md and ABOUT.md current).

## From `rules/self-healing-config.md`

DO route around a config defect blocking Simon's ask (another route); queue its repair in
`.context/config-lessons.md` for session end, unless the ask is config, no route exists or he says fix now.
DO send it, and each config wish or lesson, to the config Sub-orchestrator: it repairs and lands
(`references/parallelization.md` § Agent roles).

TEST: no repair runs while his ask waits.
