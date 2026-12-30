---
name: agent-config-sync
description: Commit + push changes to Simon's ~/.agents config repo (his config source of truth — a public GitHub repo) SAFELY. Review the diff, NEVER commit secrets, write a conventional commit, push, confirm in sync. Use whenever ~/.agents has uncommitted config changes (the SessionStart hook flags them), right after editing any config under ~/.agents (CLAUDE.md, a hook, an sk/sk-work skill, settings.json), or when Simon says "sync my config" / "commit my config".
allowed-tools: 
  - Bash(git -C ~/.agents *)
---

# Sync Simon's agent config repo

**Commit drafts on any eligible machine; publish and land only at home.** Run
`python3 ~/.agents/bin/config_home.py is-home`. Off home, complete steps 1–4 in the owned
`config-update/<slug>` worktree, preserve `no_push`, and stop before step 5. Send the committed branch,
head and checkout to the Config Orchestrator for home-side `config_land_queue.py adopt` as specified
in `/sk:agent-config-update`. At home, review the imported full diff and run this flow from step 1;
no imported receipt replaces review, secret scanning, affected checks or the reviewed-hash queue.

## Resolve the checkout

DO resolve `sync_root` to the owned config-update worktree for this task, or `~/.agents` when the
owned change is already there. Verify its common Git directory matches `~/.agents` and inspect its
origin before staging. Read status, the full diff and recent commits from that same checkout.
Never stage the live checkout while the task's changes are in a worktree.

`~/.agents` is a git repo and Simon's **single source of truth** for his agent setup, mirrored to a
**public** GitHub repo. An uncommitted change there = out of sync. This
skill commits + pushes those changes safely.

## Absolute rules
- **NEVER commit a secret.** Not an API key, token, private key, password, `.env`, `*.credentials*`,
  service-account JSON, cookie, or anything that authenticates. Two automated gates exist (the allowlist
  `.gitignore` + a `gitleaks`/grep pre-commit hook), but they are a backstop, not a licence to stop
  looking — **read the diff yourself.** If anything looks secret-like, or you're unsure, **STOP and ask
  Simon** rather than commit it.
- **The remote is PUBLIC: a push publishes.** Besides secrets, STOP on any real account, org name,
  project name or email in the diff. Those belong in the untracked overlay (`identity.local.json`,
  the connector registry roots, `work/`), and tracked text stays generic ("your work org").
- **Authority:** apply `rules/self-healing-config.md`. Its standing scope authorizes validated own-config
  repairs through commit, merge, push, activation and cleanup; do not request those approvals again.
  Never force-push, rewrite published history or use this authorization for another repository.
- **Scope:** only Simon's own config (CLAUDE.md, hooks/, settings.json, contracts/, skills/sk,
  references/ (shared on-demand catalogs), rules/ (if present), dotfiles/, README/AGENTS, .githooks/).
  Never add third-party skills or runtime data — the allowlist `.gitignore` handles this; don't fight it.
  **`skills/sk-work` and `work/` are deliberately untracked** (job-specific, see README). They will
  never appear in a diff; if they ever do, something force-added them and that is a bug to report,
  not a change to commit.

## Steps
1. **See what changed:** inspect `git -C "$sync_root" status -sb` and the full owned diff.
   Account for every changed file and exclude unrelated WIP.
2. **Eyeball for secrets** in the diff (see the rules above). This step reads the REAL diff, not the
   summary — `--stat` shows names and line counts, never content, so it cannot clear a file of
   secrets. If clean, continue; if not, stop and ask.
3. **Stage only the reviewed owned paths:** `git -C "$sync_root" add -- <paths>`.
   Review the staged diff and run the secret scanner before committing.
4. **Commit with the message in a FILE, never `-m`:** write it with the Write tool, then
   `git -C "$sync_root" commit -F <file>`. The shell interprets `-m` and heredocs (a backtick runs, a
   `$VAR` expands) and it fails SILENTLY, which is why `~/.agents/references/git-pr-deploy.md` makes
   `-F` absolute at any length. That catalog also owns the subject and body shape — read it there
   rather than composing a message from scratch. Two hooks gate the result: `.githooks/commit-msg`
   rejects a non-conforming subject, and the pre-commit hook runs `gitleaks` (or the grep fallback)
   and **blocks on any secret**. If either blocks, surface the reason to Simon and fix it; never
   bypass with `--no-verify`, which skips the secret gate too.
5. **Land:** follow the worktree flow below for a config-update branch. For an already integrated
   live change, push its verified destination without changing another branch by assumption.
6. **Confirm in sync:** verify the landed branch and `origin/main` have zero commits on either side,
   then activate and clean up as below. Apply `rules/config-repo.md` § Return to main after completed
   work and record the final local/origin head inventory. Preserve unrelated WIP.

**A branch from a worktree:** inspect the full `origin/main..<branch>` diff, its evidence and owner.
For a validated repair within standing scope, commit with `-F` if needed, then land it automatically,
with no repeated confirmation:
1. `/usr/bin/python3 ~/.agents/bin/config-land-check.py --root <literal worktree path> --diff`; read
   the whole diff it prints (the change since the branch left `origin/main`). DO run
   `/usr/bin/python3 <worktree>/bin/config-land-check.py --root <literal worktree path> --check` in the
   background before it: private details, secret scan and the affected criteria on the branch itself. Fix everything it names in
   one batch. The queue refuses a head with no recorded pass, and the landing reuses that pass only when
   the merged tree is the one checked.
2. `python3 ~/.agents/bin/config_land_queue.py --root <path> enqueue --reviewed <diff-sha256>`, then hand off:
   the session does not wait. ONE marshal per machine (bin/config_land_queue.py, the merge-queue owner, as
   GitHub's merge queue, bors and Zuul run one) lands queued branches serially by derived priority (live reported faults, standing orders, other maintenance),
   FIFO within a priority: per
   entry it runs that branch's `config-land-check.py --reviewed` (landing lock, merge of `origin/main`,
   affected suite, range secret scan, push), records the landed sha, removes the merged worktree and branch,
   and keeps going. A head that moved after review, or a failed check, becomes a `config_branches.py block`
   record with the log path and the marshal moves on. The land check still takes the machine-wide landing
   lock, so a direct lander and the marshal never race: a waiter exits 75 naming the holder after
   `--lock-wait SECONDS`, and the marshal retries an exit 75 twice, 5 min apart. Fix a blocked
   branch in its worktree, then steps 1-2 again. `config_land_queue.py status` shows the queue and landings;
   `kick` restarts a marshal after a reboot. Run `config-land-check.py --reviewed` directly only to land
   while the marshal is broken.
A rejected push means something landed outside the lock: run steps 1-2 again; never force-push. Ask
Simon only for an excluded decision under `rules/self-healing-config.md`. Verify
`git rev-list --left-right --count origin/main...<branch>` returns `0 0`.
DO run that check as its own command and remove the worktree and branches only after it prints `0 0`.
DON'T pipe the landing through `tail`/`head` or chain cleanup behind it with `&&`: the pipe masks a
rejected push (the fix for a non-fast-forward push whose worktree and remote branch were deleted anyway
and had to be recovered from a dangling merge). TEST: no cleanup command runs in the same shell line as
the landing. Use the normal queue for the reviewed config head; never force-push.

DO activate in `~/.agents` only with a clean tracked tree and no merge/rebase in progress. Preserve its
branch: fast-forward to `origin/main` when possible; otherwise merge it without discarding unrelated
commits. On a conflict, preserve all work and record the exact activation blocker. Re-read current
rules and verify the changed files are present in the live checkout before claiming active.

DO remove the owned temporary worktree and its merged local branch after the commit is on
`origin/main` and activation is verified. If this task published its temporary branch, delete that
owned remote ref after verifying its tip is on main. Check Git registration and disk absence. Keep only
intentional report artifacts; never delete another session's workspace or unmerged unique work.
A pending branch is resumed against evidence and ownership, not blindly landed because it exists.
TEST: a completed sync has a remote commit, verified live files and no owned temporary worktree;
a blocked sync names its exact blocker without another generic commit/merge question.

## Notes
- Manual one-shot equivalent: `bash ~/.agents/dotfiles/sync-config.sh` (stages, secret-scans, commits with
  a timestamp message, pushes). Prefer a descriptive commit via the steps above for real changes; the
  script is the catch-all.
- If `gitleaks` flags a genuine false positive (e.g. a detection pattern in a scanner file), add a narrow
  allowlist to a repo `.gitleaks.toml` rather than disabling the gate.
- If a secret was *already* committed, don't just delete it — tell Simon; it needs history rewrite +
  rotation of the exposed credential.
