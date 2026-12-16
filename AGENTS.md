# AGENTS.md

Simon's personal agent config (Claude Code and Codex) (`~/.agents`), version-controlled in this config repo.

**To set up / reproduce this on a machine:** follow **[README.md](README.md) § "🤖 Agent setup"** —
execute the steps in order; they're idempotent.

**Hard rules for any agent working in this repo:**
- **Never commit a secret.** An allowlist `.gitignore` + a `*.key|pem|p12|pfx|env|token|credentials|id_rsa`
  belt guard it — still scan staged content before any push.
- **Stop and ask Simon** for anything under README.md § "Secrets to recreate". Never invent, guess, or
  fabricate a credential, token, key, UID, or URL.
- Only push to this config repo (Simon's own account).
- Track **only Simon's own** config. Do not add third-party skills (gstack / impeccable / agency-agents)
  or runtime data — they're excluded on purpose.
- When Simon's config changes, commit it here via the **`/sk:agent-config-sync`** skill (reviews the diff +
  secret-scans first), or `git -C ~/.agents add -A && git -C ~/.agents commit && git -C ~/.agents push`.
  A `gitleaks` pre-commit hook + the allowlist `.gitignore` block any staged secret. No background daemon or LaunchAgent.

## Native host adapters

Keep shared rules and hook wiring in their existing sources. Read `references/agent-hosts.md`
before changing native adapters. `bin/agent_runtime.py` projects connector metadata at Codex
launch and dispatches shared hooks; `dotfiles/global-AGENTS.md` is the global entry `bin/agents-link.sh` links into every installed host.
Run `python3 bin/agent_runtime.test.py` plus the config contract suite after adapter changes.
Use the existing Codex ChatGPT subscription for all roles. Never select the retired work API home
or copy credentials between stores. Preserve work/personal service boundaries independently of model billing.

## Shared workflow dashboard

Read `ABOUT.md` for the user-facing overview and `references/workflow-loops.md` for the protocol.
Keep the thin entry skills `work-full-detailed-workflow` (the composite harness, gauntlet included) and
`work-ralph-loop` in the `sk` plugin.
Keep shared runtime in `bin/workflow-dashboard.*`; plan and mockup skills compose the same catalog.
Run `python3 hooks/config-contract.test.py` after changes; it includes the dashboard runtime tests.
Use the test-only intake state override in that suite so verification cannot clear live session gates.

## Herdr maintenance

Use `bin/herdr_update.py` from the existing nightly job and Linux cleanup timer; see
`references/remote-machine-setup.md` § Automatic Herdr updates. Preserve live workers and package
ownership. Run `python3 bin/herdr_update.test.py` after changing updater, scheduler or health wiring.

## Temporary Git refs

Use `bin/task_refs.py` and `references/git-pr-deploy.md` § Task-owned temporary
refs. Run `python3 bin/task_refs.test.py` after changes. Preserve other tasks' refs in shared clones.

## Native worktree lifecycle

Use `bin/native_worktrees.py` for Claude's paired WorktreeCreate/WorktreeRemove hooks. Run
`python3 bin/native_worktrees.test.py` and `python3 bin/agent_runtime.test.py` after adapter changes.
Keep native trust and approval policy intact; Codex omits these Claude-only events.

## Shell runtime

Use `bin/node-runtime.zsh` through the shell wiring in README.md. Run
`python3 bin/node-runtime.test.py` after changes to Node selection.
