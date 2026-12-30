# Config repo

`~/.agents` is a git repo and the one source of his agent config. Goal: it stays clean, synced and good enough to set up a new machine from.

- **The remote is PUBLIC. NEVER commit a secret (keys, tokens, `.env`, credentials) or a real account,
  org, project or email**; those stay in the untracked overlay. The allowlist `.gitignore` + `gitleaks`
  gate cover secrets only, so read the diff yourself; if unsure, ask.
- Change it through `/sk:agent-config-update`, asked or not: it knows where things go and drafts in its own worktree. Land it with
  `/sk:agent-config-sync`; a verified repair doesn't wait for a commit question. `work/` and `skills/sk-work` are untracked.
- A new, renamed or removed part changes `README.md` (inventory, setup, secrets to recreate), the `CLAUDE.md` index and
  `dotfiles/Brewfile` with it, or the next machine is set up wrong.

## Return to main after completed work

A blocked live checkout (dirty file, failed fast-forward, link drift, stuck lock) stops every session's updates, so whoever sees it repairs
it first. Finish on a clean, synced main with no finished branch left (`references/git-pr-deploy.md` § Config repository completion).
