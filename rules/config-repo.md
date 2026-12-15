# Config repo — keep ~/.agents in sync

## My ~/.agents config is a git repo — keep it in sync (source of truth)

This config lives in `~/.agents`, a git repo mirrored to your **public** GitHub repo.
Keep this single source of truth synced; verify both working-tree state and branch completion.

- **DO finish tracked config changes through `/sk:agent-config-sync`** under the standing authority
  in `rules/self-healing-config.md`. Do not leave a verified repair waiting for a commit question.
  Its land check (`bin/config-land-check.py`) pushes to main with no confirmation, one lander at a time.
  **Not `work/` or `skills/sk-work`** (untracked; the diff would be empty).
- **When the STRUCTURE changes — update the companion/manifest docs in the SAME change** so they never
  go stale: a new/renamed/removed rule, hook, skill, `bin/` script, `connectors/` template, or tooling dep
  means updating `README.md` (the inventory table + `Agent setup` + `Secrets to recreate`), `AGENTS.md` if
  affected, the `CLAUDE.md` index line, and `dotfiles/Brewfile` for a new dependency. `README.md` is the
  reproduce-on-a-new-machine manifest; a stale one silently breaks setup. This is part of "done" for a
  structural change — and if a change misses it, the `self-healing-config` rule catches it.
- A **SessionStart hook** (`hooks/config-status.sh`) surfaces uncommitted config at the start of each
  session; reconcile ownership and resume authorized repairs. No background daemon: syncing is event-driven.
- **The remote is PUBLIC. NEVER commit a secret (keys, tokens, `.env`, credentials) or a real account,
  org, project or email**; those stay in the untracked overlay. The allowlist `.gitignore` + `gitleaks`
  gate cover secrets only, so read the diff yourself; if unsure, ask.
- Keep config **only** in `~/.agents` so the repo captures everything; anything that belongs in my
  agent config goes under `~/.agents` so `git status` catches it.
- **Route EVERY `~/.agents` change through `/sk:agent-config-update` — mandatory, whenever Simon asks
  for a config change, "create a new skill" included, unprompted.** It fits the structure (thin
  `CLAUDE.md` index, one concern per `rules/*.md`, deep how-to in `references/*.md`, enforcement in
  `hooks/`, engine in `bin/`, flows in `skills/`), checks authorization, drafts in its own
  `config-update/<slug>` worktree (`hooks/worktree-path-guard.py` denies live edits) and keeps the
  contracts/routing tests in step. It is the routing and review flow, not a second approval lock.
  Existing explicit or standing authorization covers the edit; no sentinel or tool-call receipt is
  required. Native approvals, secret scanning, credential boundaries and worktree protections remain in force.

## Return to main after completed work

DO fix an activation or landing blocker FIRST, as the session that sees it (dirty tracked file, failed
fast-forward, link drift, stuck lock), then finish on clean, synced main with zero finished branches:
`references/git-pr-deploy.md` § Config repository completion. TEST: live main 0 behind at hand-back.
