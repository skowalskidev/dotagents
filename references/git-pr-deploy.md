# Git, PRs, integration, and deploy tracking

Reference catalog entry — load on demand. Source harness: `full-detailed-workflow`.

## ALWAYS write the commit message to a file. No exceptions, no length threshold.

`git commit -F <file>`, with the file written by the Write tool first. Never `-m`, never a heredoc,
regardless of how short the message looks.
Give the file a unique name (`mktemp`): `references/code-best-practices.md` § Agent-written shell.

The shell interprets both `-m "…"` and a heredoc body: backticks run as command substitution, `$VAR`
expands, braces and unmatched quotes break the parse. It fails SILENTLY — the commit succeeds with
the content missing, and you only notice on `git log`.

**This is a recidivism rule, not a style preference.** It happened twice, the rule was written, and
then it happened a THIRD time in the same session — on a message that felt too short to bother with,
which contained one backticked word. Every instance needed an `--amend`, and an amend after a push
needs `--force-with-lease`.

The trap is "this message is short enough to inline". There is no such message. Write the file.

**DO chain a commit after its checks with `&&`: `npm test && npm run build && git commit -F msg.txt`.**
**DON'T join them with `;` or a newline in one command.** `;` runs the commit when a check fails, and
the red commit then needs an `--amend` (the fix for a commit that landed with a failing config test).
TEST: no `git commit` in a command is reachable after a failed check.

**DO compare `git diff --cached --name-only` with the commit's intended file list immediately before
every `git commit`, and stop when any other path is staged.** An earlier `git rm`, merge or conflict
resolution leaves paths staged that `git add <paths>` never resets. TEST: no commit contains a path
outside its intended list (the fix for deletions staged by an earlier `git rm` landing in an
unrelated commit).

**DO stage only the paths this task changed or owns: `git add -- <paths>`, never `git add -A`, `git add .`
or `git commit -a`.** Another worker's scratch file, a generated artifact or Simon's WIP sits untracked
in a shared tree, and a whole-tree add sweeps it in. Before the commit, `git diff --cached --name-only`
lists exactly those paths; leave every other untracked or modified file alone and report it in the
hand-back. TEST: no commit holds a path its author did not change (the fix for a scratch capture test
from another worker committed with a one-line label fix, then amended out).

## The shape of the message

`~/.agents/.githooks/commit-msg` enforces the subject line in the config repo and rejects anything
that fails it. Everywhere else the same standard applies without a hook to catch you.

**Subject:** `<type>(<scope>): <imperative description>`

- Types: `feat` `fix` `docs` `chore` `refactor` `test` `perf` `build` `ci` `style` `revert`.
- Scope is the area, lower-case: `rules`, `skills`, `connectors/firebase`, `api-routes`. Optional,
  but include it whenever the repo has more than one obvious area.
- Imperative and lower-case after the colon: "make ui-conventions load", not "Made" or "Makes".
- No trailing period. Under 72 characters, so `git log --oneline` stays scannable.
- `!` before the colon for a breaking change.

**Body: say WHY, because the diff already says what.** A body that narrates the change is dead
weight; `git show` does it better and never goes stale. Write the body to answer what the diff
cannot:

- What was wrong, and how it actually presented. "The gate armed and could never be disarmed" beats
  "fixed the gate".
- Why this fix and not the obvious alternative. This is the line that saves the next person from
  re-litigating a decision you already thought through.
- What it cost or what it does not cover. A known gap recorded here is a gap; the same gap unrecorded
  is a trap.
- Anything load-bearing that is invisible in the diff: a version floor, an ordering constraint, a
  platform bug you are working around, the issue number that documents it.

**A commit is one logical unit.** If the body needs "and also", it is two commits. This is what makes
`git log` navigable later: a bisect lands on one intent, and a revert takes one thing with it.

## Git, PRs, integration

### Native typed orders

DO recognize Simon's own input in any Herdr worker terminal through its native typed transcript,
not only this chat. Verify native human origin and terminal identity, then read `bin/human_record.py`'s
verified shared record; use its native-transcript backfill before re-asking a merge word. The existing
`typed_messages`/`typed_origin` checks own provenance. Keep relay, launch-brief and tool-output exclusions:
screen text or another agent's claim alone grants nothing.
TEST: `bin/draft_mode.test.py` verifies cross-session typed orders and rejects relays and briefs.

DO treat a headless chat's prompts (`claude -p`, an Agent SDK run: entrypoint `sdk*`) as a program's words: they order
nothing and sign nothing, though a hold in them holds. His own one-off `claude -p` words are no order either.
TEST: `bin/decision_ledger.test.py` `test_a_headless_chat_orders_nothing`.

DO treat a merge word as Simon's only when `bin/agent_sends.py` finds no agent behind it (Orchestrator, 23 Dec 2026: a
worker's "#2706 accepted ..." had lost its sender label and became his order). It refuses text that was noted as an
agent's send to this session in the 15 minutes before, on any reachable machine, a wake-up an agent scheduled, and text that names a PR with a result (PASS, FAIL,
READY, a sha). The refused words are shown to the session at once. DO check who sent them; if they are his, ask him one
question he can click, never to type it again. A hold in refused text still holds.
**The limit: this does not prove that Simon typed something, and nothing on the Mac does.** It stops lost labels and
mistakes. It does not stop an agent that fakes his words on purpose, and a send that skips our hook leaves no note.
TEST: `bin/agent_sends.test.py` refuses the 22 Dec message and keeps his own orders.

DO apply `rules/self-healing-config.md` for the explicit standing authorization covering Simon's own
config repairs. The project-repository restrictions below do not cancel that scoped authorization.

DO use the batch's final verification evidence before the completion commit (`rules/process.md`
§ Commit when a task is finished); an intermediate checkpoint commit does not trigger extra checks.

- **I own PR and remote operations — never do or raise them unprompted (the trigger is in
  `rules/process.md`), with one default exception: pushing finished commits to the branch you are on
  when it backs an open PR or is shared for review (below).** After the local commit, do NOT open, close,
  flip ready/draft or merge a PR, request or add reviewers, add/remove labels, edit a PR body, comment on
  a PR, or push anything else — UNLESS I ask for that exact op, or a skill whose defined flow performs PR
  ops is running (e.g. `/sk:ship-pr`, `/sk:ship-screenshot-changes`, `/sk:ship-resolve-pr-comments`,
  `/sk:ship-full-detailed-workflow`, and `/sk:work-full-detailed-workflow`, the default spine of every
  change task, whose stages 9-10 push, open and ready the PR), which I authorized by invoking it or by
  asking for the change. And DON'T talk about PRs to
  me — no ready-flip prompts, held-for-you PR next-steps, or reviewer nudges — unless I ask about the PR;
  I run PR ops on my own cadence or tell you to. Merge is separately gated below (never without an
  explicit ask). TEST: a hand-back reports what was built and stops, carrying no PR next-step,
  ready-flip prompt, or reviewer ask I didn't request.
- **Keep a review branch's remote current — push each finished commit to the same remote branch.**
  Applies when `git rev-parse --abbrev-ref @{u}` names a branch that backs an open PR (`gh pr view
  --json state`) or one shared for testing, including someone else's PR branch. No upstream or no open PR:
  commit only. Per commit: `git fetch origin <branch>`; if `git rev-list --count HEAD..@{u}` is above 0,
  merge it in (fast-forward or a merge commit, never a rebase of a shared branch, per § Force-pushing a
  shared PR branch); `git push origin HEAD:<branch>`, never `--force`; then say in one line that the
  remote has the new head (`<short sha>`). Stop pushing on a bare "wait"/"hold" (§ Read hold and wait in context). TEST: `git rev-list --count
  @{u}..HEAD` prints 0 right after each commit on such a branch (the fix for a reviewer testing a stale
  draft PR head while seven finished commits sat local).
- **DO check the pushed range covers every file the change touched, before every push.** List the files
  the task modified (code, tests, workflows, docs), then read `git diff --stat <remote-tip>..HEAD`
  (`@{u}..HEAD`, or `origin/<base>..HEAD` on a first push; `git show --stat HEAD` for one commit).
  One listed file absent from the stat: STOP, commit it, rerun the check, then push.
  **DO set uncommitted work aside across a rebase with a temporary WIP commit**, then `git reset --soft
  HEAD~1` after the rebase; when a stash is unavoidable, restore it with `git stash apply --index <sha>`.
  **DON'T restore with a plain `git stash apply` or `pop` and commit straight after:** it brings modified
  files back unstaged and only new files staged, so the commit holds the new files alone (the fix for a
  rebased branch pushed without its core code, workflow and docs changes).
  TEST: a push whose range omits a file the change modified is stopped before `git push` runs.
- Apply `references/project-instructions.md` before project docs. When allowed, read the project's CLAUDE.md AND CLAUDE.local.md and relevant plan docs at the start of the task — the
  local file carries machine-local setup, test accounts and secrets-by-reference the committed one omits.
- Read what the default branch changed before working (`git log HEAD..origin/<default>`) and re-evaluate the plan against it (e.g., redesigns that must now be used); merge it in only per § Refresh a PR branch only for a reason.
- Resolve all merge conflicts by merging the default branch into the feature/base branch before merging the PR.
- Fix all PR review comments: fix the code, reply inline, and resolve the threads.
- **Keep the ticket, branch, and PR in lockstep — the routine is `references/ticket-lifecycle.md`.**
  Set the ticket In Progress on start, name the branch from the ticket code + title slug (auto-links it),
  match the PR title to the ticket title, put the ticket link in the PR body, and link only the tickets
  the PR delivers. That reference owns the routine; apply it on any task that carries a ticket.
- When adopting someone else's branch: check whether it reinvents logic that already exists; run full review tooling on it and fix all findings with no loose ends; verify none of it breaks existing behavior; compare it against the reference implementation for missing parts (tests, error handling, logging) and add them.
- Build and run with allowed project commands; when project instructions are ignored, derive them from source, executable config and CI.
- When finished: fix everything with no loose ends, commit, then tear down all processes and clean up the environment for other testing. Open/flip a PR only when I ask or a `sk:ship-*` skill does it (see the PR-ops rule at the top of this section).

**DO enumerate every open PR before claiming a sequential number** — a migration, ADR or numbered
manifest entry. Page the PR list with `gh api --paginate "repos/{owner}/{repo}/pulls?state=open&per_page=100"`,
then each PR's files with `gh api --paginate "repos/{owner}/{repo}/pulls/<n>/files?per_page=100"`.
Read that PR's `changed_files`, `base.sha` and `head.sha` before and after; require the full file count
and unchanged SHAs. A nested `gh pr list --json files` result alone does not prove completeness.

DO use a complete `git diff --name-status <base>...<head>` of fetched, verified SHAs when the API
cannot return every file; recheck the PR's SHAs afterwards. GitHub's [file endpoint](https://docs.github.com/en/rest/pulls/pulls#list-pull-requests-files)
caps results at 3000 files even with pagination. A failed request, changed SHA or incomplete inventory
stops number selection until refreshed. Select above the default branch and every open PR's new
numbered files in the same directory, then recheck before publishing the reservation.
TEST: a reservation in a PR's 101st file is found; incomplete results never prove a number free
(the fix for two open PRs both adding migration 197).

## Worktrees share one config

`rules/process.md` § Git worktree discipline holds the rule; this section holds the detail.

DO prefix every path with the worktree's own root. Exploration agents often report the *main* repo's
absolute paths; using those silently edits the wrong checkout. New npm deps may need a plain
`npm install` in the worktree.

**DON'T write repository config from a worktree:** `git remote set-url`, `git remote add`, a
`git config` write, or turning on `extensions.worktreeConfig`. [git-worktree](https://git-scm.com/docs/git-worktree#_configuration_file)
shares one config file across every checkout, so the write lands in the main checkout and every
sibling. [git-config](https://git-scm.com/docs/git-config#Documentation/git-config.txt---worktree)
`--worktree` isolates only when that extension is already on; otherwise it equals `--local`.
**DO sandbox one process with process-only config:** `git -c <key>=<value> <cmd>`, or for a whole
script `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.pushurl GIT_CONFIG_VALUE_0=/nonexistent/push-disabled`,
which fails every push from that process while fetch and the shared config stay untouched.
TEST: no task runs `git remote set-url` or a `git config` write inside a worktree; `git config --get
remote.origin.url` in the main checkout is unchanged after the task (the fix for a sandbox setup that
repointed the shared origin of every checkout).

**DO run the repo's hooks yourself in a worktree where `lefthook` is not found:** `npx --no-install lefthook run pre-commit` before the
commit, `npx --no-install lefthook run pre-push` before the push. By default its hook script only prints a line and lets the commit through
([lefthook, hook template](https://raw.githubusercontent.com/evilmartians/lefthook/master/internal/templates/hook.tmpl)).
TEST: no commit or push output says lefthook was not found without that run beside it. Source: 2026-12-07, skipped in two worktrees.

### Main checkouts stay pulled

Simon, 2026-12-08: "also herdr repo is behind update the config to keep repos updated ie main pulled".
DO keep every main checkout agents use on its current remote default branch through
`bin/repo_freshness.py`, wired to SessionStart and UserPromptSubmit on every machine (one `settings.json`):
the hook fast-forwards the session repo's main checkout to the already-fetched `origin/<default>` with no
network (budget 2 s), then starts one detached `git fetch` (60 s timeout) plus the same fast-forward for
each due repo, at most every 5 min per repo. Repos are derived, never listed: main checkouts under `~/dev`
(depth 1-2) used in the last 14 days and the main checkout behind each `~/.herdr/worktrees/<repo>/<name>`;
`~/.agents` stays with § Every machine keeps the current config.
DO fast-forward only a checkout that is on its default branch (`origin/HEAD`), has no tracked changes,
no operation in progress and no commits missing from origin, with `git merge --ff-only`
([git-merge](https://git-scm.com/docs/git-merge): refuses and exits non-zero when not a fast-forward).
Every other state prints one SessionStart line, `repo-freshness: <repo> is N behind origin/<branch>;
skipped: <reason>`. DON'T stash, reset, rebase or pull over WIP to clear it. `git maintenance` prefetch is
no substitute: it writes only `refs/prefetch/` and leaves `@{u}` where it was
([git-maintenance](https://git-scm.com/docs/git-maintenance)).
`python3 ~/.agents/bin/repo_freshness.py sync` does the same for every repo now, one line each;
`status` reads without fetching; `AGENT_REPO_FRESHNESS=off` turns it off.
TEST: `bin/repo_freshness.test.py`: a clean behind main ends 0 behind, a dirty, feature-branch or
diverged one is skipped with its reason and left byte-identical, a Herdr worktree session updates its
main checkout, and the hook returns in under 2 s with an unreachable remote (the fix for the Herdr main
checkout and a server project main 320 behind, on 2026-12-08).

## Force-pushing a shared PR branch

Applies to every rewrite push (`--force-with-lease`, `--force`) on a branch another session, workspace
or reviewer can push to.

**DO check for a competing sweep before a ship or rebase sweep starts on a PR.** Run `git worktree list`
and `git branch -a --list '*<ticket-or-branch-slug>*'`, and read the PR's newest commits and comments.
When another live worktree or session already sweeps that PR, hand off to it instead of competing.

**DO pin the lease to the SHA this session last fetched or pushed for that branch:**
`git push --force-with-lease=<branch>:<pinned-sha>`. Record `<pinned-sha>` at that fetch or push.
**DON'T read the lease value from `git ls-remote` or a fetch in the push step.** A freshly read remote
SHA always matches, so the lease protects nothing (the fix for a rebase push that overwrote another
session's three newer commits on the same PR branch).

**DO run `git fetch origin <branch>` and `git log --format='%h %an %s' <pinned-sha>..origin/<branch>`
immediately before the force push.** Zero lines: push. One or more commits this session did not write:
STOP. Another session or a reviewer owns them; rebase onto them or hand off, never overwrite. This
fetch is the check, never a new pin.

TEST: a force push whose lease value came from `ls-remote` or fetch output in the same step, or one that
drops a commit authored by another session, broke the rule.

## CI runs once, at merge prep

**DO keep a work PR in draft, with its CI off, through development and every review round.** Push
each finished commit to the draft branch for review as `rules/process.md` already directs. Mark it
ready (`gh pr ready <n>`), which starts CI, at final merge prep under Simon’s merge order or the named finish-line flow. The base is merged in, a Deep change has finished `references/testing-strategy.md`
§ Deep-tier discovery rounds, and the gate list passed locally in one pass on the head being marked
(`references/testing-strategy.md` § Defects first). The same local pass on the final head precedes
a merge-queue enqueue, a `gh pr merge` and a deploy.
For whole test, type and build rows the pull request's own run on GitHub is that pass
(`references/testing-strategy.md` § Defects first). Source: 25 Dec 2026, the same tests ran on both sides.
**DON'T fix CI or mark a PR ready mid-development to see what CI says.** CI fixes belong to merge prep.
TEST: a PR's first CI run starts at merge prep, on a head carrying a full local gate-list pass (or,
for a base-merge-only head, the scoped pass of `references/testing-strategy.md` § Defects first).
A repo with no CI workflow has no CI to start: its recorded local gate list on the final head stands in
(`references/testing-strategy.md` § Defects first, `note gatelist`).
**DO leave the branch as it is when `hooks/merge-record-guard.py` says "Too early":** main was joined into an open PR, or its CI
started, with no logged merge word of Simon's for it. A repair he asked for on that PR goes on. It tells, it never refuses.
Simon's words, 2026-12-27, for references/git-pr-deploy.md: "told you not to keep up to date because that happens at merge time".

DO distinguish merge prep from completed validation: a draft's green PR-metadata job never proves
its code checks ran. Use `pr-ci-wait.py --sha <head>` and name required validation jobs with
`--require "<workflow> / <job>"`; each must finish SUCCESS. Nonapplicable skipped jobs can remain.
The default rejects known PR-metadata-only and all-skipped/neutral results; arbitrary job names
cannot establish full verification scope. Its output names the successful checks it observed.
Keep the exact-head tiered ship gate before READY; an empty or metadata-only run never creates PASS.
**DO read a job named after `skipped, so NOT run` as missing proof when it holds this PR's own tests:** name it with `--require`
and get its result. Source: 2026-12-22, a head with a skipped and a failed workflow passed as green.
TEST: `bin/pr-ci-wait.test.py` rejects metadata success beside skipped tests, while successful
required checks, unchanged draft development and no-workflow local gate lists retain their paths.

**DO run merge prep for independent PRs, stacked ones included, in parallel: one worktree and one
capacity owner per PR** (`--owner <session-id>-pr<n>`, `references/dev-server-hygiene.md`
§ Machine-wide capacity), so each PR's heavy rows take a free heavy slot. A stacked child never waits
for its parent: retarget it to the default branch and start its prep at once (§ Stacked PRs verify in parallel).
**DON'T run two PRs' gate lists under one owner, or hold a PR's prep until a sibling's gate list ends.**
**DO push each PR, and flip or enqueue it where merge prep does, the moment its own local pass is
green.** A sibling PR's pass, push or CI never holds it.
NUMBER: every PR in the run starts its prep within 10 minutes of the first PR's start, and is pushed
within 10 minutes of its own pass going green.
TEST: no PR's leased row waits on a sibling PR's owner while `local-capacity.py status` shows a free
heavy slot, and no PR with a green local pass sits unpushed behind another PR (the fix for a two-PR
stack prepped serially under one owner: the first PR sat 2 h unpushed with its base merge done and
one of three heavy slots free).

**DO let a failing CI run finish before acting on it, then fix every failure in one batch.** List
every run for the head sha (`gh run list --commit <sha>`), wait until all are `completed`, read each
failed job's log at once (`gh run view <id> --log-failed`), fix every failure, rerun the whole local
gate list and push once.
**DON'T push on the first red check, and DON'T fix one job and wait on a full rerun to find the next.**
TEST: each red CI run is followed by one push that fixes every job it failed, made after a full local
gate-list pass (the fix for a first CI run that failed on a secret-scan false positive on a test
fixture token and an i18n coverage gate the base had added, both with local commands).

**DO merge the base into an open PR once, at merge prep, after every review and fix round has
converged** (zero BLOCKING findings and the stage evidence written), then renumber its migrations and
run CI and the stage receipts on that one head. A base that moves mid-review is no reason to merge:
each merge is a new head, so it resets every stage receipt and the CI run, and the next base move
makes it stale again. Apply a needed stacked dependency through its named parent head. A conflict in the PR’s own files does not start merge prep. Until merge prep, check the assembly with a trial merge that
writes nothing (`git merge-tree --write-tree --name-only origin/<default> HEAD`); a BEHIND merge state,
a SessionStart "N behind" note or a migration number below the base's newest is never a reason to
merge (renumber migrations only in the merge-prep merge).
NUMBER: one base merge per PR per merge prep. After one completed remerge pass over a migration
batch, hand back "merge in order now" with the PR order and the heads checked. Hold further remerge
passes until Simon merges that batch or explicitly requests another pass. A new main migration alone
never restarts the batch, even when its ordering manifest conflicts again; report that changed fact
without claiming the old heads still merge cleanly. Resume for a new regression or needed code change
with its evidence, then check only the affected PRs.
TEST: a second main migration after the hand-back produces no automatic remerge dispatch (the fix for
an hourly migration change invalidating every prepared PR before the previous batch was merged).
TEST: no PR in a run has a base merge between two review rounds solely because main moved (the fix for a two-PR stack whose base, 13 merges in a day with 6 new migrations, was merged
in four times mid-review, each time renumbering migrations and rerunning all nine stages and CI on a
PR whose own diff had not changed).

### Refresh a PR branch only for a reason

Simon's words, 2026-12-10: "there is a disgusting amount of update merges for no good reason, I think. And I think it's just
redundant".

**DO merge main once at the final preparation step for Simon’s merge order or the named finish-line flow.**
For stacked work, integrate the named parent head when the child requires it. DIRTY, BEHIND and a failed
Select work check reporting only “main is not an ancestor” start no refresh, refill or worker nudge.
Keep “needs main merge at merge time” in status. Inspect unknown failures without merging main;
repair genuine code, permission or CI defects under the existing workflow. The merge queue builds and tests
the real merge result itself ([GitHub, Managing a merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)),
and git's own workflow guide forbids merging upstream into a topic "habitually"
([gitworkflows](https://git-scm.com/docs/gitworkflows)).
**DO run `python3 ~/.agents/bin/refresh_merges.py check <source>` before every such merge** and skip
the merge when it prints REFUSE. When a parent moves several times, merge it once, at the point the
child needs it, never once per parent push; once a child targets the default branch, it stops taking
its old parent’s updates unless the child still requires an identified dependency.
**DON'T fold churn by rebasing or force-pushing a pushed branch** (§ Force-pushing a shared PR branch).
GitHub's stacked PRs, Graphite, ghstack and Sapling restack by rebase; git-town defaults to merge.
Allowing a rebase on a branch nobody has reviewed yet is Simon's call, not a default.
NUMBER: at most 2 clean refresh merges per PR branch per day while its CI is green.
TEST: `python3 ~/.agents/bin/refresh_merges.py audit --day <date> <branch>...` exits 0 for every
PR branch the run touched (the fix for a 9-PR stack that gained 70 merge commits in one day, 5 clean
parent re-merges per branch at every parent push, each restarting full CI).

**DO bring the default branch into a stack through its bottom, when a reason above holds:** merge it into the bottom PR's
branch, then each PR's branch into its child, in stack order, once per stack. A child merged with the default branch
directly carries every default-branch commit its base PR's branch lacks in its own PR diff.
**DON'T merge `origin/main` straight into a stacked child**, even when only the child's CI needs it.
TEST: after a default-branch merge in a stack, `git diff <base-branch>...<child>` lists only the
child's own files (the fix for a stacked child whose PR diff grew from 8 files to 51 after a direct
default-branch merge).
This applies while a child still targets its parent's branch; once retargeted to the default branch
(below), merge the default branch into it directly.

### Stacked PRs verify in parallel

Simon's words, 2026-12-15: "why are you waiting on things to merge, this is slowing us down fix the config and don't wait".

**DO start dependent work immediately from an approved or queued dependency's head, even before it
merges.** Fetch and record PR A's current head; in PR B's own worktree merge A's head and the default
branch, apply B's adaptation, test and push B. Keep both PRs in the merge queue in dependency order
under their existing merge authority; the queue owns landing order, not worker start order.
For a child still targeting A, bring the default branch through A as above; otherwise merge it into B
directly. A changed dependency head requires one new integration and affected checks before B lands;
coalesce intermediate pushes, then re-merge the latest head, never wait for A to land.
**DON'T dispatch or hand back “wait for #N to merge” when that dependency is approved or queued.**
Wait for A's design only while it is undecided, recording the exact unresolved decision.
NUMBER: zero merge-completion waits for code already available on an approved or queued branch.
TEST: B's brief names A's head and the immediate integration, adaptation, test and push; an approved
parent queued for 40 minutes adds zero start delay (the fix for treating available code as unavailable
until its PR merged).

**DO point every finished PR in a stack at the default branch the moment its own work is done**
(`gh pr edit <n> --base main`), so its diff carries the commits below it, then mark it ready
(`gh pr ready <n>`) so CI runs on its head. Run every PR's stages at once across idle workers and
machines (`references/parallelization.md`), one owner per PR, and record each gate at its own head.
Merge in stack order. After a lower PR merges, an upper PR merges main and runs only the delta check:
the scoped pass on a base-merge-only head (`references/testing-strategy.md` § Defects first) and the
carry of § Follow-up pushes and waivers in that file.
**DON'T hold a stacked PR's CI, stages, ready flip or gate for the PR below it to merge**, and DON'T
record "stacked under unmerged #N", "no CI because stacked" or "full checks after #N lands" as a
blocker: `intent-ledger.sh gate` refuses it and prints the fix. A lower PR that changes the same
lines still verifies in parallel; only the merge order is serial.
NUMBER: every finished PR in a stack is retargeted and ready within 10 minutes of its own work ending.
TEST: no gate record names an unmerged lower PR as its blocker, and no finished stacked PR sits draft
or CI-less while the PR below it is open (the fix for a 10-PR stack held BLOCKED for hours on its
unmerged bottom PR, freed in one minute by retargeting all nine to main and marking them ready).

## After a push, and after merging the base in

Applies once a push is authorized (Simon asked, or a `sk:ship-*` flow that pushes is running).

**DO wait on PR CI after every push only through `~/.agents/bin/pr-ci-wait.py --repo <owner/name> --pr <n>
--sha <pushed sha> --require <job>`**, in the background with its default 50-minute timeout. Expect
exit 0 and one `PASSED <sha>: N checks (...)` line. Name for `--require` a required job with no
`needs:` that starts at push time (e.g. `preflight`), so a fast side workflow cannot pass the wait early.
**DO act on its exit code before anything else:** 3 (`CONFLICTING`) records “needs main merge at merge time”; under final merge prep, merge the base once and verify the new head;
4 (no run for the sha in 10 minutes) means read the printed merge state and the workflow triggers;
1 means read every failed job's log at once (§ above); 5 means wait on the new head.
**DON'T write an ad-hoc `gh pr checks` or `gh run list` loop, and DON'T `gh run rerun`, `gh run cancel`
or push an empty commit at a conflicting PR:** "no checks reported" ends such a loop at once, and
GitHub starts no `pull_request` run on a conflicting PR, so none of them starts CI.
**DO wait on a deploy, a queue run or several runs and merges at once with one call:** `~/.agents/bin/pr-ci-wait.py --repo
<owner/name> --any run:<run id> merge:<pr> ...`, in the background. It asks one question for all of them every 90 seconds (1 point of
GitHub's GraphQL limit), ends when the first is over and prints what is left; start it again with those.
**DON'T run `gh run watch`, nor `gh pr checks --watch` faster than every 60 seconds:** `hooks/foreground-wait-guard.py` refuses both.
One round of `gh run watch` made 171 requests on a deploy, 141 of them for single jobs again, every 3 seconds by default, and all agents
of the account share 5,000 an hour. TEST: 0 sessions stopped by GitHub's request limit in a week. Source: measured 25 Dec 2026, when nine watchers
emptied that limit twice; the default interval is in the [gh manual](https://cli.github.com/manual/gh_run_watch).
**DO confirm within 1 minute of marking a PR ready that a run for the head sha is `in_progress`**, and
`gh run cancel <id>` an older run it is queued behind.
TEST: every CI wait after a push is a `bin/pr-ci-wait.py` call with its exit code recorded, and no
rerun, cancel or empty commit follows an exit 3 (the fix for an ad-hoc loop that read a conflicting
PR's "no checks reported" as done, then an empty commit that started nothing, twice; and for required
checks left at "waiting for status" for ten minutes behind a superseded run).

**DO run the repo's own ordering and migration checks before pushing a merge of the base** (the CI gate
list from `references/testing-strategy.md` § Defects first; e.g. a rule that a new migration is numbered
above every migration on the base). TEST: the first CI run after a base merge fails on no gate that has
a local command.

**DO finish five steps after merging the base, before the next commit:**
1. Reinstall dependencies with the project's lockfile command. List the lockfiles the merge changed
   (`git diff --name-only ORIG_HEAD HEAD -- '*package-lock.json'`, plus any other lockfile) and run
   `npm ci` in each affected app before any heavy check; `npm ls --depth=0` must list nothing invalid.
   TEST: no heavy check after a base merge ran on packages the lockfile does not name (the fix for a
   full unit suite, a preview build and an e2e run repeated after stale packages, a framework one patch
   behind and a test-DOM matcher one major behind, surfaced only when an admin suite failed).
2. Re-download the test browsers and pinned binaries (a base dependency bump can change the browser a
   test tool needs).
3. After any migration rename, compare the local stack's applied migrations with the files by name and
   number, and state which files are applied (a stale record of the old name hides a base migration
   that took its number).
4. Read `git status` for tracked files a tool rewrote, and revert or explain each.
5. Re-read the CI workflow files and refresh the gate list (`references/testing-strategy.md` §
   Defects first).
TEST: the hand-back names the install, the browser download, the applied-migration comparison, the
`git status` result and the base sha the gate list was refreshed at.
DO rewrite an open PR's body and re-shoot its evidence after a base merge that changes code it
touches or renumbers a migration: `/sk:ship-pr` § Rewrite the body when the PR changes.

## Merging to the default branch — a general instruction is never a yes for a specific merge

Simon's words, 2026-12-08: "wait i didn't tell you to merge them all".

### Relayed merge orders: a verified token, never quoted text

DO bind an unnamed merge only when code finds one open PR from the describing words in his own quote,
or, for a line that is only the order ("merge it", "yes"), the saved message he answered asks to merge
exactly one PR in a question ("Merge #N now?") and names no other number. A number only mentioned, two
named, a question in a quote or code fence, or anything else named ("the bot") between the start of his message and the end of
that sentence binds nothing. A model paraphrase or its chosen number supplies no scope.
Plural, conflicting, non-unique or do-not-merge titles stay unbound.
DO answer an unbound order, in the next reply of the session he typed it in, with your best guess as
one question, "Merge #N now?" (several PRs: ask for `merge #N` naming each).
DO hold at once, with no question and no model step, on a stop word that names no PR ("hold it", "stop",
"wait", "cancel it", "don't merge it"): the newest order of that chat and every order its last reply
names; with "merging", "merges", "anything" or "all" it holds every merge of the project. A line that
names another thing ("stop using that word") holds nothing by this rule. The same words with a reason
behind them hold the same way ("stop merging, I want to check something first", "hold it, the price looks
wrong"; a condition like "until" or "if" is no reason). "pause #N", "stop #N" and "wait with #N" hold #N;
"hold both" holds every order of the chat. A clause aimed at
merging with no object, or "prs", holds every merge ("don't merge before I tell you"). It also holds each
PR a sentence of the last reply says it is merging, order or none.
A hold that waits only for passed checks ("until CI is green"), and a number's hold with its merge
ordered after it ("wait for CI then merge #7"), sets orders aside like any hold, and the guard passes a
passed check over it.
DO refuse, in the merge guard and over a passed check, each hold of his that names the PR (a link names its
own repository, and the hold is read from whichever project he typed it in), and each stop on
every merge written since that mark exists (older ones are told, not enforced). His newest word per PR
decides: a later "merge #N", his "merge it" after a bare word, his "go" or "continue" under a reply that
names the held number, a hold or the merging of pull requests, or the day his words name
("today") ends it. "go" gives back only an order the word alone set aside: one a typed hold dropped for
good is given again with "merge #N". "go" or "continue" lifts nothing when the last reply asks him about something else,
and no word an agent sent lifts anything;
"resume merging" or "you can merge again" ends every stop on all merges. A stop on all merges also puts his pull requests with auto-merge
armed, or in a merge queue, into draft until it ends. A machine that holds only his signed hold refuses on it. The refusal says which words, how old and how it is lifted. Words not proven his
never stop every merge, and a headless chat's words hold none.
DO keep descriptive/reply-bound authority in the parent session. Only his own words naming the PR
may produce a finite worker merge token or instruction; existing carried-head and standing proofs
keep their own checks. Existing bound journal rows remain readable, without migration.
DO withdraw a merge already told to a worker when cancellation or a hold ends it: replace the token
with a hold and tell that same worker once, "[from decision ledger] The merge order for #N is withdrawn:
do not merge it." Record delivery only on success; retry an unreachable machine/worker next sync.
Never send that withdrawal when no merge instruction was delivered.

A worker on another session or machine never sees the message Simon typed to the Orchestrator, and a
quote of it (`<hc from=...>`) is not his word: anyone could have written it. DO carry the order as a token
the decision journal verifies. The Orchestrator forwards the decision his typed prompt logged
(`bin/decision_ledger.py forward <id> --repo <owner/name>`, signed with the relay key every machine of his
holds at mode 600, synced by `relay-key-sync`). The worker's machine takes it with `receive`. Its journal retains the PR and repository scope,
24-hour expiry and later holds. A relayed hold supersedes it.
This runs by itself: after each typed prompt `bin/decision_ledger.py sync` sends every open order and later hold to
each worker machine of the repo's boundary (`hc exec -i` carries the token on stdin), retries a machine it could not
reach, tells the live worker of that PR once to merge at the bar itself, puts Simon's own held PR in draft (GitHub
never merges a draft) and marks it ready again on his new order. `sync --dry-run` prints it without sending.
A typed hold always wins: it needs no model step, takes the PR its own message names, and a plain "don't merge
before I tell you" ends every open order of that session. An order that names no PR ("merge when ready v") takes the
bare PR link of his next message, or the one PR the reply before it asked to merge (`pair_orders`). Still unnamed
after 24 h it lapses and is shown once with his words; "merge it when you're done" waits 7 days for the PR its work
opens. `decision_ledger.py cancel <id> --reason "<why>"` closes a row that is done or was no order. Agent text writes nothing: a message opening with a
worker's name, a scheduled task's prompt or a relay is not his. The provenance rule stands: relayed TEXT still allows nothing.
TEST: `bin/decision_ledger.test.py` test_a_typed_hold_always_wins_and_agent_text_orders_nothing and test_each_order_and_hold_reaches_the_worker_machines_once cover those rules; 3b verifies repository scope, token signatures, expiry and later holds.

### Read hold and wait in context

DO read "hold" and "wait" from their context before parking anything. A pause is a bare "hold"/"wait", or
one naming what to stop ("hold the merge", "wait on #N until the reviewer replies"). With a time or accuracy
qualifier ("hold on, take the time you need", "wait, do it properly"), or inside a "take it to the finish
line" ask, the word means keep working carefully: no parking, no hold label, no held-until comment. When
unsure, keep working and say which reading you took in one line, per his proceed-with-the-recommended
preference. Never park work on the word alone. Respect any explicit hold on merging. Evidence (2026-12-03): a finish-line worker parked a PR on "hold", and Simon corrected it:
"hold did NOT mean pause. He meant please complete it accurately and take the time you need". The
session had to undo the parking and the held-until comment.
TEST: a "hold on, take your time" message in a finish-line task leaves the work running with a one-line
reading, and no hold label or parked state is written.

### After Simon's merge order: the merge lane

Simon, 2026-12-21: "the PRs, I've already greenlit and told you to merge. I think they're getting merged
like quite slowly". Eight orders given 10:00-11:10 UTC; at 11:30 four had merged (40-70 min each), one
was on its fourth push with CI restarting after every main merge, and three had never started.
**DO launch every merge-ordered PR at once, one worker each, ahead of normal queue work, on any machine
with a slot:** `work_queue.py check --apply` puts each queued row naming a live merge order
(`machine_allocator.merge_order_prs`) in the merge lane (priority `high`) and dispatches each one that
places (`MERGE LANE:` lines), idle slot or not; a `held:` reason names the machine refusal.
A row leaves the lane once its order is carried out. **DO act on a `MAKE ROOM:` line:** every machine is full, so tell one
of the workers it names (none has a merge order) to push and stop at its next commit, then park it.
**DO right-size the post-order work.** The worker merges main once, runs the local gate list, the tests
the merge touched and CI, then checks `python3 ~/.agents/bin/pr-landing-gate.py --repo <o/r> --pr <N>
--rerun-plan <head of the last recorded PASS>`: `CARRY` re-runs no harness stage (evidence carries,
`references/screenshot-review.md` § Evidence carries once Simon ordered the merge); `RERUN` names the
first commit changing product files, and only the stages reading those files re-run. A pure catch-up
never re-runs the Deep tier.
**DO enable auto-merge (or enqueue) right after that one main merge's head passes, and stop merging
main again:** the merge queue builds and tests the PR against the current main itself
([GitHub, Managing a merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)).
A later main move is no reason to remerge; a queue ejection for a real conflict or failing check is.
The landing gate's plan-ID row reads N/A for a merge-ordered PR that cites no frozen plan
(`obligations.product_plan_waiver`), so no supervisor capture holds it.
It reads N/A too for a PR nobody made a plan for (`obligations.product_unplanned`).
NUMBER: one main merge and one CI run per merge-ordered PR, unless the queue ejects it.
TEST: `bin/work_queue.test.py` merge-lane case launches both ordered rows while unrelated rows wait;
`bin/pr-landing-gate.test.py` gives CARRY for a pure main merge and RERUN naming the file for a product
change; `bin/obligations.test.py` product_plan_waiver_contract.

### Stated merges: say which PR you are merging and merge it

Simon, 2026-12-02: "maybe instead of asking me, just state which ones you're merging and merge them, so
I just see the thing you're doing and intervene only if I want".
DO merge a PR the session itself shipped or finished once it is at its bar (ready, CI green on the head,
the ship gate passed, no regression, recommended merge): write "Merging #N (title) now" in the message,
then run `gh pr merge <N> -R github.com/<owner>/<name> --match-head-commit <head sha>`. No merge ask,
no wait; Simon stops it by saying hold. Check ownership, open/non-draft status, CLEAN mergeability,
review requests, hold labels and the pinned head before merging.
DO merge a PR on Simon's own personal tooling repos at its bar with no merge word and no stated line, the
same standing authority his `~/.agents` config repairs have. These are repos kept like the config, read from the private file
`identity.local.json` (`keptLikeConfig`) by `bin/public_repo_scan.py`; add a repo there only on Simon's word, never a work repo. Each listed repo's
own `CLAUDE.md` owns its ship steps (tests, install, deploy); this section keeps the shared verification bar.
Simon's words, 2026-12-26, for references/git-pr-deploy.md: "herdr is auto merge so you shouldn't have waited and installs and
updates are also auto because they don't disrupt herdr so never need to ask".
DO install and update such a repo on his machine too, in the same run as the merge, and tell him in one line. TEST: no reply asks him
to approve a review, merge, install or update of a listed repo (the fix for Herdr pull request 24, ready for 8 hours behind two asks).
Work there on a branch plus a PR, never a direct push or force push to its main. The bar,
in order:
1. Close every review finding on the head (no open blocker, no changes-requested review).
2. Run the repo's own checks from its `CLAUDE.md`.
3. Run `python3 ~/.agents/bin/public_repo_scan.py --repo <owner/name> --pr <N>`. It runs the repo's
   tests (every tracked `*.test.py` and `*.test.mjs`) on the head in a throwaway worktree, the secret
   and identity scan over its commits, and checks for this machine's home path and hostname, every
   registry machine name and ssh host, and private or Tailscale IPs, in the diff and in every changed
   image's bytes and metadata. A hold names each hit or failing test file; fix the PR, rescan.
4. Merge with `gh pr merge <N> -R github.com/<owner>/<name> --match-head-commit <head sha> --squash`,
   one plain command. Check the PR is the authenticated user's own, open, not draft, CLEAN, free of
   changes-requested reviews and hold labels; pin the head the scan passed. Respect Simon's holds.
TEST: `bin/public_repo_scan.test.py` flags a home path, private IP or failing test file.
DO use `python3 ~/.agents/bin/public_repo_scan.py merge --repo <owner/name> --pr <N> --clone <checkout>`
to perform steps 3 and 4 together. It requires an exact private policy entry, an own open non-draft PR
whose head belongs to that same repo, with no hold in either native session or any registered worktree's
signed journal, including unnumbered holds, and no hold label or changes-requested review, the existing passing local gate on this exact head, current landing
checks and a fresh scan, then pins the squash merge. A listed repository may itself be a fork.
When both native session IDs differ, read both; an unreadable session refuses. Running sessions apply
regardless of their repository; other sessions stay scoped to the target repository. Holds have no expiry.
Only Simon's later native merge word naming this PR (`merge #N`) releases a numbered or unnumbered hold.
Codex releases require session_meta source `cli`; exec, sub-agent and unknown sources grant none.
Claude holds use the shared broad typed-message reader, including its accepted own words and queued human
messages after a directory change. The final pre-merge check also reads this running session's visible
`queue-operation` / `enqueue` rows (`sessionId`, `content`, `timestamp`) as hold candidates, before their
normal frames exist; queue rows never release a hold. Input arriving after that check is outside its snapshot.
A running Claude session's release keeps native human-origin checks
and drops only folder comparison; SDK prompts, relays and first messages grant no release. Standing-grant
readers keep their existing folder checks. The two merge checks share native byte cursors, reverify source
frames, and read new pages after the scan; the broad typed reader uses its existing transcript index.
The refusal quotes his words and date and names the exact reply "in this session, or in a session of this
repository you already typed in". An agent's journal entry grants no release; the existing `agent_sends.not_his` check also rejects a recorded
unlabelled agent send, using the native message time and source transcript.
Codex acknowledges input before [rollout persistence](https://github.com/openai/codex/blob/main/codex-rs/core/src/session/turn_input.rs#L1-L5); this file-backed check cannot see input still unpersisted during a command.
With `-R`, head-branch deletion covers GitHub only; remove the local branch and worktree through the
usual task-owned cleanup. A missing, empty or
malformed policy refuses this route even with an old scan receipt; never fall back to an unscanned
merge. A repo without CI requires the PASS record to name its passed exact-head local gate list. Ordinary merges elsewhere
are unchanged; plain `gh pr merge` is not intercepted by this command.
Do not push or force-push that repo's main.
DON'T use it for another owner's PR or one under a teammate's hold (e.g. a teammate holding pay-page
changes), or for a Deploy TLDR production write or switch that needs a per-write yes: those still take
Simon's word. The own-config exception (`bin/config-land-check.py`) and § Monitoring-only changes are
unchanged. TEST: every merge without Simon's word has a "Merging #N" line in the message before it and
meets the stated-merge bar, or is on a listed own repo and passes its scan; a hold he types afterwards
stops the next one.
Outside those paths, **DO get the user's explicit yes for THIS PR before `gh pr merge` or any push to
the remote default branch.** A reply to a hand-back that asked merge words (a `merge #N` anywhere in it,
asks since his previous message adding up) orders exactly those PRs: "merge both", "merge them", "I told
you to merge the 2 PRs", and a bare "yes" right after the ask; a PR asked about before his previous
message is not covered. A general "merge everything", "proceed", or "continue" authorizes the direction,
never the specific irreversible merge.
DO read a leaning with his question about a PR as his merge word (24 Dec 2026: "I think maybe it's worth merging in", then
"I already told you to merge that"): answer first. The answer bears him out: merge at once, both in one message. It goes
against him, or shows a risk or cost he has not heard: say that and ask. A leaning with no question is the word as it
stands. A wish with no leaning ("should we merge?"), "maybe later", a condition or another person's view is no word, and
a hold wins. TEST: `bin/decision_ledger.test.py` logs his leaning and none of the look-alikes.
DO give every clear merge word its row: a link on either side of "merge", two links in one sentence, an order with a
condition, "merge all four" answering the one list of the last reply, and an order only the transcript holds (queued
mid-turn, or the hook cut off). The nightly count `lost-orders` lists each typed order that left none, with its time.
TEST: `bin/decision_ledger.test.py test_every_clear_merge_word_gets_a_row`; `bin/noticed.py` reads 0.
DO prove the condition of a conditional merge word first ("make sure ... and if so then merge", "if this doesn't regress ...
then merge"): the ledger keeps his words for it, says "conditional, prove first", and it is no leave to merge before the
landing gate passes on the final commit. That gate checks its own rows and never reads his words, so name on the pull request
what shows his condition (the walk, the test, the yes he waits for) before the merge.
**A forward or descriptive order is a decision, logged and carried out (28 Nov):** "merge it when you're done", "the one you're working on now" or "the new rule" orders the PR that work becomes. `bin/decision_ledger.py` (UserPromptSubmit, Stop, PostToolUse Bash) logs it from Simon's typed prompt to `.context/decisions.jsonl` with one Haiku step, binds it to the PR that matches (never one he excluded with "not N"), and surfaces it so the agent merges once the ship gate passes and CI is green, without being told twice; a later hold supersedes it. When a hook says "Logged decision", act on it.
DO use a pinned `gh pr merge <N> -R github.com/<owner>/<name> --match-head-commit <head sha>`
with the repository's merge method. Keep Simon's authorization and later holds attached to the PR;
ask before merging another owner's PR or overriding a teammate's hold. Existing authorization stands.

**DON'T admin-override a required review, and DON'T merge for the user when handing them the PR is the
safer move.** The fix for the incident where 8 PRs (two on red CI) went into remote master off "merge
everything, no loose ends."

**DO verify CI is genuinely GREEN on the exact head commit before any merge** — read the actual
per-check conclusions (`gh pr view <n> --json statusCheckRollup`): every required check SUCCESS, none
FAILURE/PENDING/incomplete.
**DON'T trust a truncated summary.** A `SKIPPED:3,SUCC…` glance hid a `test-unit-serverless FAILURE`
and the red PR merged; a merge on red CI breaks the default branch for everyone.
**DO re-read three facts per PR on the SAME turn as any merge or readiness claim** ("you can merge",
"ready to deploy", "nothing will break"): `gh pr view <n> --json mergeable,mergeStateStatus,headRefOid`
reads `MERGEABLE`; `bin/pr-ci-wait.py --repo <owner/name> --pr <n> --once` exits 0 on that head; and
after `git fetch origin`, `git rev-list --count <headRefOid>..origin/<default>` is 0, or every
default-branch commit the head lacks was checked against the repo's ordering gates (e.g. a base
migration timestamped after the PR's, so the deploy refuses the PR's older one).
**DON'T answer from a read made on an earlier turn:** the default branch moves and a PR goes
`CONFLICTING` with no push of its own. Any fact not re-read this turn is UNKNOWN, and the claim names it.
TEST: each readiness claim cites the three reads, all made this turn (the fix for "nothing will
break" said from a 3-day-old read while one PR conflicted and the base carried newer migrations).

**DO merge a PR Simon authorized the moment its required gates pass, and run every self-added check
beside or after the merge, never in series before it.** Required gates: the required CI checks, the
three reads above, the PR's landing-gate stages for its tier and any condition Simon's merge word
names. A self-added check is any other one chosen on your own (a local walk after CI is green, an
extra judge, a fresh capture). Start it in parallel with the merge queue; a defect it finds becomes a
fix PR or a revert proposal to Simon. NUMBER: 0 minutes of serial wait on a self-added check; a wait
on a required gate past 10 minutes is reported to Simon with what it waits on and its bound. A
self-added check that already returned red stops the merge and goes to Simon. TEST: for each
authorized merge, the merge command follows the last required gate, and no self-added check's run
sits between the two (the fix for authorized merges held behind a local walk started after CI was
green).

**DO re-verify the ASSEMBLED result when several PRs touching the same file merge together.** Each
PR's own CI is green against its base, not against the others: a textual auto-merge can duplicate a
symbol (two PRs each adding the same `const` or object key → a TS "cannot redeclare"/TS1117 that fails
the whole build), and no individual PR's CI catches it.

**DO treat "merge into main"/"land"/"propagate"/"integrate" as a LOCAL merge, and read the MAIN
CHECKOUT's actual main before integrating — not the worktree's `origin/main`.** A worktree's
`origin/main` (and the SessionStart freshness hook's "N behind main" comparison) can be stale while the
main checkout's LOCAL main is far ahead with unpushed work.
**DON'T "fast-forward" origin/main from a worktree to land work.** It only fast-forwards the STALE
remote ref, silently diverging origin from the real integration point and forcing a conflicting
`git pull` on the user (the fix for a worktree that pushed its branch to origin/main while the main
checkout held 53 unpushed commits of other work — the pull then hit merge conflicts). Merge locally and
hand back; push only on an explicit "push" for that action. TEST: after an integration task the only ref
that moved is a local branch; origin is untouched unless the user said "push".

**DO integrate a branch by MERGING it — a merge commit that keeps the branch tip as an ancestor of the
target — so `git branch --merged` and `git merge-base --is-ancestor <branch> main` later PROVE it landed.**
The user wants to SEE, unambiguously, that a branch was merged in.
**DON'T rebase, squash, cherry-pick, or re-implement a branch's work into the target when the source
branch will outlive the merge.** Each one puts NEW commits on the target, so `git branch --merged` and
`--is-ancestor` both report the source branch as UNMERGED even though its work is in — the exact ambiguity that made two finished feature branches look like
unmerged work at cleanup time. If a squash, rebase or cherry-pick is genuinely wanted, run the deletion gate below on the source
branch and put its deletion to the user in the SAME hand-back, so no ref is left behind claiming to be
unmerged. Skip `cherry-pick -x` when picking from a private agent branch: git documents `-x` for
publicly visible branches only.
**DO use the merge method the repo's default branch already uses** (read its last 20 subjects: `(#NNN)`
on every one means squash). Where the repo squashes, squash, run the deletion gate below on the source
branch, and put its deletion to the user in the same hand-back. Squash fits a short-lived one-change
branch and breaks a branch that keeps going (GitHub and GitLab both document this), so commit nothing
more to a squashed branch. TEST: after a squash merge the hand-back names the leftover branch and its
gate result.

### Superseding PRs

Simon's words, 2026-12-14: "did you superseeded the prior prs? which you merged? if not then fix the config".

Close a superseded PR as soon as its verified replacement contains its entire change and stays within
approved scope, or the repository’s default branch already contains the fix. This includes an original
folded into a release bundle. Keep the source branch. Link the destination and record the compared
revisions and zero-unique-change evidence in the closure comment. Ask Simon only about losing unique
work or adding unapproved scope. Refresh missing evidence yourself and honor an explicit hold on closure.

Use `python3 ~/.agents/bin/decision_ledger.py supersede --root <repo> --from <A> --to <N>`
from the pushed replacement checkout. Repeat `--from` for each input listed in the replacement’s
`Supersedes: #A, #B` line. Use `--to-main` instead of `--to <N>` to compare against the live default
branch. The command verifies each original’s Git delta at immutable revisions and rechecks the
destination before closing. Conflicts, missing objects and ambiguous or collapsed baselines need
fresh evidence. An exact union establishes scope. A larger replacement requires a signed approval
bound to its current head. Another author’s original needs native approval at its exact head.
No body marker grants approval.

Verified closed inputs retain their branches. Evaluate Git objects with standard merge drivers. A
custom merge attribute leaves containment unproven. Recheck both revisions after closing. A detected
destination change blocks order transfer. Reopen only a verified closure this operation just made
on its own unchanged original. Carry existing signed merge orders only from approved source heads
across exact scope, preserve holds and retractions, and require the replacement’s own ship gate and CI.
Default-branch closure grants no merge order. Retry partial closures after resolving their cause.
TEST: zero unique change in a verified destination closes the PR with evidence and removes it from
Needs you. Unique work or unapproved new scope leaves it open. `bin/decision_ledger.test.py` exercises
containment, scope, closure retries and native order transfer.

**A merge closes what it replaced, by itself.** Simon's words, 14 Dec 2026: "did you superseeded the prior prs?
which you merged? if not then fix the config"
DO name every PR a new one replaces on one `Supersedes: #A, #B` line in its body. When GitHub reports it merged,
`bin/decision_ledger.py close-replaced --pr <N>` starts in the background and runs the command above with `--to-main`
for each named PR, and for each open PR of ours whose whole change the default branch already holds.
A delegated worker's merge is recorded, and the next prompt or merge of a home session on that machine runs it.
A merge made in another clone or on another machine starts it at the regular merge check of the home checkout.
DO read its note when one stays open: it names the PR and the reason once, and the next merge tries it again.
DON'T close a refused one by hand: another author's PR, unique work, a hold on closing and missing evidence stay refused.
A reference to another repository (`owner/repo#50`) is ignored. A number that is no PR here gets one note and no retry.
EXAMPLE: #201 merges with `Supersedes: #101, #102`. #101 closes with its evidence comment; #102 still has a file
the default branch lacks, so it stays open and the note says so.
TEST: `python3 ~/.agents/bin/decision_ledger.py close-replaced --pr <N> --root <repo>` prints no `closed` number for a
merge that was already handled.

### Simon's merge order stands until the PR merges

Simon, 2026-12-08: "fix the config because I've already told you to merge ... look through all of the times
... that I've asked you to merge things and you didn't merge them". Audit: `.context/merge-guard-audit-2026-12-08.md`
in the project (5 PRs ejected from the queue and never re-queued, 10 refusals of orders he had typed).
DO treat his order as standing until GitHub reports the PR MERGED: "merge #N", "merge #a #b #c", "merge if
ready <url>", "once it's ready, just merge it", "when you're done, merge this in".
DO re-queue an ejected merge after updating the base and waiting for CI on the pinned head.
`bin/decision_ledger.py follow_queue` reports an ejection until it is addressed. Carry the existing
order across the commits required to finish the work, and verify each condition Simon named.
DO merge an authorized follow-up that finishes review findings at its own green ship bar; cite its parent.
DO write `Replaces #N` in the body of a PR that replaces a closed PR (same author, same title ticket ids): the
decision ledger uses that reference to find the candidate. It transfers an order only when the approved source
head matches and its whole change equals the replacement scope. A carried order and its evidence waiver
cover only the verified replacement head. Missing proof stays with the agent for investigation. A typed
hold on either number still wins. His numberless re-confirmation ("merge the
ones that I've asked you to merge") re-arms his open and carried orders and creates none. TEST:
`bin/decision_ledger.test.py` merge_orders_not_lost (the 10 Dec #2004 to #2128 and #1997 to #2116 re-cuts).
DO ask before merging another owner's PR, overriding a teammate's hold or performing a production
write outside the authorized Deploy TLDR. A later hold or cancel stands until Simon clears it.
DO ask which PR when a numberless order has no clear link, referent or scope.
DO return a remote worker's result to the supervising session, with its verified ship evidence.
DO keep delegated ship receipts and gates in the worker checkout's ignored
`.context/worker-ship-evidence.md`, through the existing `intent-ledger.sh skill|receipt|stages|gate`
commands. The supervisor's asks, plan and intent ledger stay untouched. A completed stage whose
receipt was suppressed can use the existing `receipt <stage> <checkout>` recovery path only after
checking that stage actually ran on that head; `gate ... PASS <tier> ...` still checks required
receipts, fetched PR landing rows and exact-head CI. No blanket MERGE verdict replaces these checks.
A delegated worker records PASS or BLOCKED; the parent owns every waiver and the actual merge.
TEST: the delegated #2072 pattern records a full-head PASS without any intent-ledger write, while
missing stages, a newer head, lower tier, later BLOCKED or worker waiver fails.
**DO carry out an order of his by every other allowed route, in the same turn, when a guard or tool blocks
it; ask him again only after each route failed, naming each one and its failure.** For a merge, in order:
rerun the same pinned command once (a timeout never voids his order), hand it to the session holding the
order (`hc send <session> "queue #N at <head>"`), forward his logged decision as a verified relay token
(§ Relayed merge orders), then diagnose the failed service or command. DON'T hand him a command to run himself.
The decision ledger retains his logged order; a decision-extract that timed out is kept for extraction
on a later input
(`bin/decision_ledger.py retry_unextracted`). `bin/obligations.py` flags each merge or approve order of his
that has made no progress for 30 min, a queued merge included, as OVERDUE.
TEST: no hand-back asks Simon to rerun or retype an order while an untried route remains (the fix for
#2043, ordered at 18:11 and refused for 5 hours as "the merge check ran out of time", 2026-12-09).

## Monitoring-only changes — merge at the bar, no merge word

Simon's words, 2026-12-23: "the [repair bot] needs a fix to auomerge more prs and only hold off on merging critical ones which
could affect payment or happy path negatively".

Simon's standing authorization (2026-11-18): a monitoring-bot fix is like a config fix, automatic
unless it needs something from him. A PR whose every file sits inside the paths the project's overlay
declares for its monitoring bot merges without his merge word once it meets the monitoring-only bar.

- **Class:** `bin/monitoring_only.py` owns it. The project's registry entry, which must list the
  repository's exact `owner/name` in `match`, declares `monitoringOnly.paths`, `offlineTests` and
  `requiredChecks` (fields: `references/connectors-setup.md` § Registry schema). **DO declare only paths the bot alone owns:** no app, database, function, site
  or iOS path, and no workflow that holds the product's secrets, environments or deploys. A bot skill
  path is instruction text an agent later follows, so the judges confirm a skill change grants the bot
  no new authority. A workflow counts only when listed by its literal path. The classifier reads its
  path, never its content, so a change adding a product secret, environment or deploy target is outside
  the class and takes Simon's merge word.
- **DO pick these PRs up unasked:** on the session's first prompt in a repo whose overlay declares the paths `hooks/task-intake.sh` names the
  open monitoring-only PRs among the newest 100 (one gh call per session, silent when none). Add each
  to the living plan as "run the monitoring-only bar on #N and merge when it passes". Skip a PR another live session owns.
- **DO run the bar on the PR's final head:** `references/testing-strategy.md` § Size the checks to the
  change, monitoring-only bar. Mark a draft ready only once the bar passes. Whoever wrote the PR (the bot or
  a session fixing the bot), a PASS at light or above (and at or above every tier recorded for the branch)
  recorded by an overlay `gateOwners` machine (the remote worker that ran the stages) counts as this
  session's bar PASS (2026-12-07: #1918, #1920 and #1921 refused with the PASS on the remote worker;
  2026-12-10: a Light-sized SRE PR's light PASS was refused as "below standard"). Verify complete changed-file and base-rename inventories before merging.
- **DO record the gate last, then at once run exactly `gh pr merge <N> -R github.com/<owner>/<name>
  --match-head-commit <full head sha> --squash`** (`-R <owner>/<name>` is accepted the same) (`-s` is the same; never `--merge`, whose merge commit
  makes an ancestor PR's head part of main so GitHub marks that PR merged too, nor `--rebase`, which
  replays commits the file list does not show), and no `--delete-branch` (it switches and pulls the local
  checkout, and a queued merge returns before merging so it deletes nothing; the repo's own branch
  deletion runs instead and § Merged-branch sweep clears the rest), as its own Bash command. The flag is required
  when the base has no merge queue; a queue on the base must squash. A PR GitHub
  would not merge or enqueue at once (merge state other than CLEAN or HAS_HOOKS: behind, blocked, a review outstanding)
  declines, since `gh pr merge` would turn on auto-merge instead; update the branch and rerun the bar.
  A skipped check passes, as branch protection reads it (a path-filtered product job skips on a bot
  PR), but every `requiredChecks` entry must succeed.
  Any failed, cancelled or neutral check on the head declines, a rerun gone green included (two jobs can share a
  name), so after a rerun the PR waits for Simon's merge word or a fresh push. One exception: a cancel that a
  later-created run of the same workflow on the head replaced, all green and running the same job name to
  success (concurrency `cancel-in-progress` starts two runs and cancels the first), passes with no rerun. A check outside
  `requiredChecks` that turns red between the read and the merge is not seen; GitHub enforces the rest. **With a
  queue, stay with the PR until it merges:** the base can move while it waits; dequeue it
  (`gh api graphql` `dequeuePullRequest`) when Simon says to. Verify any deploy the
  merge triggers (§ Shipping is not done until the deploy is verified) and report in one line:
  `#N merged at <sha>; deploy <verified|none>`.
- **DON'T merge anything else on this path.** A PR with one file outside the paths, or one that fails
  the bar, takes the bot fix path below when it is the bot's own PR, and otherwise waits for Simon's
  merge word as before.
- **DO merge the bot's own fix PR that reaches past its paths once the full ship gate passes at its
  tier, with no merge word** (Simon, 2026-12-07: "sre bot fixes should me auto merged"). The overlay's
  `monitoringOnly.botPrs` names the bot's PRs: its GitHub App author login (`app/<slug>`, which no
  person holds) and its head branch prefix, from the same repository (no fork). The bar, in order:
  1. Run `/sk:ship-full-detailed-workflow` at the PR's tier on its final head: both judges SHIP or every
     finding fixed, the prod check or replay where the change reads production data, the tests.
  2. Mark it ready; wait for every check on the head to finish SUCCESS or SKIPPED (a draft skips CI).
  3. Record the gate PASS with its tier (`intent-ledger.sh gate`), then run the same plain
     `gh pr merge <N> -R github.com/<owner>/<name> --match-head-commit <full head sha> --squash`.
  When a remote worker runs the stages and records the gate on its own machine, the overlay's
  `botPrs.gateOwners` names that machine and ledger path; the merging session runs step 3's merge only
  (Simon, 2026-12-07: "it can just ask this here machine to do the merges").
- **DO merge main into a bot's PR that is behind it, and run its suites on that tree, before you merge it by hand.** Green checks on an
  old base prove nothing about main
  ([GitHub, protected branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)).
  TEST: the tested base equals the tip of main. Source: 2026-12-19, a bot PR 37 commits behind, all green, broke main.
- **DO include session/worker-authored bot fixes under the verified standing SRE order only when**
  the project's overlay explicitly declares `monitoringOnly.workerPaths`. Every changed file must
  match both that narrower list and `monitoringOnly.paths`; keep application, database and function
  paths outside the worker list. List bot-owned synthetic test directories and workflow files
  explicitly. Match the PR's GitHub author to the current authenticated session account, with a
  same-repository branch; a PR title, body, label or branch name never proves worker provenance.
  Require not draft, CLEAN, all CI green with the named required checks successful, a real tiered
  landing-gate PASS on the exact pinned head (newest across local and every readable declared gate
  owner, after the commit, at the highest recorded branch tier), no hold label
  and no later native hold. Another author's PR stays excluded, even when its body claims to be a
  worker. The class exclusion is final before the ordinary monitoring merge fallback. Run the merge
  in the parent session. Preserve the App bot's existing path separately.
  TEST: a worker's bot-only PR at its exact-head PASS qualifies; a teammate's PR, a mixed app/database
  change, a fork, draft, hold, missing/older gate or whole-gate N/A does not.
- **A delegated subagent never merges on this path; it hands the merge back to the parent session.**
  Report the verified result to the parent, which performs the merge under the existing authority.
- **The bot keeps opening draft PRs and never merges its own.** WHY: nothing inside the bot reviews
  its fixes, and the bar's second judge is what caught their defects (`references/testing-strategy.md`).
  Deferred, not built: bot self-merge after N clean cycles in which both judges found nothing.
TEST: each monitoring-only merge traces to a gate PASS whose reason ends with the bar phrase, on that exact head, and
the hand-back reports it in one line; no hand-back asks Simon for a merge word his session already gave.

DO watch the current merge attempt through `RemovedFromMergeQueueEvent` (reason and beforeCommit),
`mergeQueueEntry` and `mergeStateStatus`. A current removal or queued DIRTY returns repair work to
the work queue under the same human holds and merge authority; a later reentry retires the old removal.
Never retry a manual dequeue against a human hold. Follow the matching `merge_group` Actions run,
not only the PR-head check or a merged-PR listener. Use
`gh run list --event merge_group --json databaseId,headBranch,headSha,status,conclusion,createdAt`
to identify the current `gh-readonly-queue/<base>/pr-<number>-...` run, then `bin/pr-ci-wait.py --repo <owner/name> --any run:<databaseId>`
in the background under the existing bounded-wait protocol. Reread queue/removal state afterwards;
use this read path when an event listener is unavailable too. A failed current group run creates
repair work; a newer in-progress attempt replaces an older failed run. Ordinary draft/base drift
still waits for merge prep. The queue tests a different commit from the PR head
([GitHub merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)).

## Merging several PRs at once — one batch, one CI run, one deploy

Simon's words, 2026-12-14: "so i can test at onceand just make 1 pr out of them".

DO prepare dependent PRs before their parents land (§ Stacked PRs verify in parallel).

Owned here; `/sk:ship-merge-batch` drives it. Applies when 2+ approved PRs wait on a default branch
that requires branches to be up to date (ruleset `strict_required_status_checks_policy: true`): each
merge puts every other PR behind, so N PRs cost N rounds of update + full CI + deploy.

**DO get Simon's own yes naming EACH PR in the set before batching it.** "Merge these all" names the
direction; the PR numbers he lists are the set. Respect the existing merge authority for every PR in the batch.
**DON'T batch a PR whose `statusCheckRollup` is not all SUCCESS/SKIPPED on its current head, or a
draft.** GitHub marks a PR merged indirectly "even if branch protection rules on that pull request
were not satisfied" ([About pull request merges § Indirect merges](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/incorporating-changes-from-a-pull-request/about-pull-request-merges)),
so the per-PR green check is the only protection left. TEST: every batched PR has a recorded yes and
a green rollup on the head sha that went into the batch.

**DO pick the mechanism in this order, reading the repo's settings, never changing them:**
1. **Merge queue**, when `gh api graphql -f query='{repository(owner:"O",name:"R"){mergeQueue(branch:"main"){id}}}'`
   returns non-null: `gh pr merge <n>` adds each PR to the queue and GitHub merges the group in one
   operation ([Managing a merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)).
   It is available "in any public repository owned by an organization, or in private repositories
   owned by organizations using GitHub Enterprise Cloud" (same page), and every required check must
   also run `on: merge_group`, or the queue waits forever on that check.
2. **Batch PR** otherwise. It needs no settings change.

**DO build a batch PR this way:**
1. Check numbered files first: list every new migration or numbered manifest entry across the set.
   Numbers must be unique and above the base's newest, and no open PR outside the set may hold one.
   Renumber on the ORIGINAL PR's branch, push, and wait for it to go green again.
2. `git worktree add -b batch/<yyyy-mm-dd>-<slug> <scratch-path> origin/<default>`, never a `git switch`
   in a checkout the user, an agent or another session uses; then, inside it, for each PR in dependency order
   (stack bases first): `git fetch origin pull/<n>/head`, check the sha equals `headRefOid`, and
   `git merge --no-ff <sha>`. Resolve a conflict inside that merge commit only (two appended
   manifest lines: keep both).
3. Run the repo's local ordering and migration checks, push the batch branch, and open the batch PR
   with `/sk:ship-pr`: a title carrying every ticket id the repo's title check needs, "Batches #A,
   #B, #C" in the body, and one Deploy TLDR merging each PR's steps in order.
4. Wait for ONE green CI run on the batch head (the wait in § After a push), then merge it with
   `--merge`. When the ruleset's `allowed_merge_methods` lacks `merge`, squash, then close each
   original with a comment linking the batch PR.
5. Watch the one deploy run for the merge sha and run each PR's post-deploy smoke
   (§ Shipping is not done until the deploy is verified).
6. Read `gh pr view <n> --json state,mergedAt` for each original PR and the ticket status per
   `references/ticket-lifecycle.md`.

**DON'T rebase, squash or amend a PR head on the batch branch, and DON'T squash-merge the batch PR.**
A merge commit keeps every PR head reachable from the base, which is what marks each original PR
merged (same Indirect merges section) and keeps `git revert -m 1 <that PR's merge commit>` able to
undo one PR alone. A squash leaves the originals open and loses that revert.
**DON'T fix a red PR inside the batch.** Drop it, rebuild the batch from the default branch without
it, and hand it back on its own branch.

**DO put a settings change to Simon as a decision, with both halves stated, never apply it:**
- **Loose required checks** (untick "Require branches to be up to date before merging",
  [Available rules for rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)):
  each PR merges without re-running CI, and back-to-back deploys coalesce because a newer pending run
  in a concurrency group cancels the older pending one ([Control the concurrency of workflows and jobs](https://docs.github.com/en/actions/writing-workflows/choosing-what-your-workflow-does/control-the-concurrency-of-workflows-and-jobs)).
  It needs the default-branch push run to re-validate the combined tree before deploying, and the
  migration-order check to run on push too, since a PR-time check sees only its own base.
- **Merge queue**: a plan that includes it, plus `merge_group` triggers on every required check.

TEST: one batch yields exactly one default-branch push, one deploy run, and every original PR in
state MERGED, or a named reason for each that is not.

## Config repository completion

Simon's words, 2026-12-23: "ensure you finish all config fixes ie i see many leftover branches".

DO apply `rules/config-repo.md` to Simon's own config repository only. This is standing authority
to finish reviewed, validated config work and retire its merged branches without another cleanup
question. Other repositories keep their existing remote-operation and confirmation rules.

DO inventory all local heads, origin heads and worktrees at session start and before hand-back.
Finish ready authorized work and remove its merged refs in the same task, including branch-only
leftovers. Review and validate pending dependency PRs before merging ready patch updates and
removing their branches. Do not merge merely to empty the branch list.

DO retain another session's active work, unique unreviewed changes, protected recovery and concrete
blockers with an owner, evidence and next action in the plan. Resume ready owned work at the next
task boundary. Never delete work to manufacture a main-only result or weaken required checks.
No daemon or blind automatic merge. Keep GitHub's `delete_branch_on_merge` enabled.
TEST: only main or evidenced active/protected/blocked refs remain.

### Land each finished unit on its own (trunk-based)

Simon's words, 2026-12-24 when finished changes were to wait for a fixed hour: "we just do them as, as soon as they're ready,
right?" and "there's no need to artificially wait till any time."

Simon, 2026-12-03: "i feel like the config is getting a waterfall update not an agile one ie once one
config part is landed it should merge so fix that". DO land each finished, tested unit (one logical
commit, or a few for one concern) the moment it passes, on its own branch. DON'T hold a done unit for
another, fold units into a combined landing to save suite time, or queue behind unrelated work.
The practice is trunk-based development: small batches merged to trunk as each is done
([trunkbaseddevelopment.com](https://trunkbaseddevelopment.com/), [DORA, working in small batches](https://dora.dev/capabilities/working-in-small-batches/)).
The gate before the merge runs only the tests the change affects, and the full suite runs on trunk after
it ([Google TAP](https://research.google/pubs/taming-google-scale-continuous-testing/),
[Nx affected](https://nx.dev/ci/features/affected)).
- **Before landing:** `bin/config-land-check.py` runs `config-contract.test.py --affected <changed files>`:
  each criterion whose check names a changed file, plus the cross-file ones. A change to the suite file adds the criteria
  whose statement, check or helper changed; only a change to the code that runs the suite runs them all (28 Dec 2026: four
  changed lines ran all 187 before a landing).
- **Where the suite runs:** on GitHub's runners first, so a landing waits for no machine of ours (free for a public
  repository, [standard runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)). The lander
  scans every commit it would publish (secrets and private names), pushes only `suite/<sha>`, never a `by-hand-*` branch,
  waits for `.github/workflows/suite.yml`, reads each job's one verdict line from its log and deletes the branch. The logs
  are public, so it scans them too and deletes them on a hit. No start in 3 minutes, no end in 20, an API error, a lost
  part or such a hit is no result, and a registered machine takes over, never a pass. A `suite/*` branch a killed lander
  left goes at the next run, with its logs, once it is 2 hours old (25 minutes for the same commit). GitHub's run takes no
  priority turn; work that then starts on this machine waits in place while a priority is held, with no lock held, and
  GitHub's whole result is reused for a day for the same commit and criteria. A criterion the runner skips or fails runs on a machine
  of ours and is named in the output; one skipped everywhere makes the landing wait (exit 75), never pass.
  `AGENT_LAND_SUITE_HOST` names one place (`github`, a machine, `local`); `AGENT_LAND_SUITE_GITHUB=off` leaves GitHub out.
- **After landing, coalesced:** each landing records its sha in `<git-common-dir>/agent-config-postmerge-pending.json`;
  one full suite (`config-land-check.py --post-merge-pending`, one at a time, at low priority: the suite's own
  utility QoS clamp on macOS, `nice` on Linux) covers every pending landing on the newest sha. The marshal
  (`bin/config_land_queue.py`) runs it inline when its queue empties, or before the next landing once 5
  landings or one 2 h old wait unverified, so a queue of N drains in N affected runs plus one full suite per
  5 landings. A direct lander starts one detached, which leaves the batch to a marshal that has entries queued.
  On a repeat failure the failing criteria alone (`--only`) run on the range's base and at each landing,
  oldest first, each failure confirmed once; only the landing that first fails one is reverted (its own
  before..sha), and a criterion already red on the base reverts nothing (`red-before`). Every verdict goes
  to `<git-common-dir>/agent-config-postmerge.jsonl` and the lander's terminal. Re-land a fix as a new unit.
- **DO bring back every commit an automatic revert undid, not only the one its subject names:** list them with
  `git log --no-merges --oneline <sha before>..<landed sha>` (both are in the revert's message), then re-land each
  one, or record why it is dropped, once the failing check is explained. TEST: every listed commit's change is on
  main or has a drop reason (the fix for 12 changes lost after December reverts whose failing check had nothing
  to do with them).
- **Land the most important repair first:** `config_land_queue.py enqueue` derives P1 from the required
  Evidence block's dated current-session report of a live symptom and the actual changed files
  (chat/Stop/prompt errors and machine overload included); P2 covers standing instructions and merge
  orders; P3 covers other maintenance. No manually typed rank or branch-name keyword grants priority.
  The ready queue lands lowest rank first and FIFO by enqueue time within a rank. `status` shows the
  rank and reason; already-queued legacy entries are classified on read. Retry backoff leaves ready
  higher-priority entries runnable. A running check is never killed or preempted.
  The marshal re-executes its live script between landings when a landing changed it, so a queue fix
  takes effect without a hand restart. TEST: a later-enqueued P1 lands before an earlier P3 in the
  offline real-Git/fake-lander suite; standing rules get P2, and old incidents or rank words alone do
  not gain live priority.
  Practice: GitHub merge queue batching ([managing a merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)),
  Bors-NG batch and bisect ([bors docs](https://bors.tech/documentation/)), Actions concurrency
  coalescing ([concurrency](https://docs.github.com/en/actions/using-jobs/using-concurrency)).
  Evidence (2026-12-11/12): 24 landings each waited 14.1 min on average (5.6 h in all) for the previous
  landing's full suite to free the suite lock, and nine landings were reverted in a row for one criterion
  that was red before all of them.
- **A running post-merge is never preempted:** it holds the suite lock to the end. Killing the ssh client
  leaves the remote suite running on the host, the parallel load that made a post-merge revert a correct
  landing (2026-12-03); scheduling it only when the queue is empty keeps landings from waiting behind it.
- **One suite at a time, off the Mac:** every pre-land and post-merge suite takes `agent-config-suite.lock`
  in the shared Git directory, and runs on a registered remote Linux machine (`AGENT_LAND_SUITE_HOST`, default
  the first in the machine registry; `local` runs here). Probe the pinned target commit first: when it
  already exists remotely, use a detached worktree at that sha with no transfer. Otherwise a checked
  Git bundle transfers missing objects for a temporary worktree there; the criteria that host skips or fails run here and decide (the Mac is the reference environment: the
  server's Ruby and fonts differ); an unreachable host falls back to local. A source packaging error
  stops verification without substituting a local full suite. Log the path that ran.
  Evidence (2026-12-03): six or seven suites at once on the Mac, at load 235 and 12.8 of 14 GB swap, made
  timing tests fail, and a post-merge run reverted a correct landing.
- **A landing goes first:** the lander holding the landing lock re-checks a moved main ahead of every queued
  validation (`agent-config-suite-first.lock`), so it waits for at most the one suite already running.
  Evidence (2026-12-10): a lander held the landing lock 2 h waiting for the suite lock, which flock hands to
  any waiter, while six finished branches validated one by one; nothing landed after 23:09.
- **A lock is a lease; a stalled holder loses it, nobody kills it:** every lock (landing, suite,
  post-merge) records holder pid, branch, root, `since` and `progress`; a heartbeat renews `progress` only
  while the holder's process tree burns CPU or it waits on another lock. A waiter treats the lock as stale
  when the pid is dead or `progress` is older than N, the p95 suite wall time
  (`<git-common-dir>/agent-config-suite-times.jsonl`, default 127 min measured 2026-12-11 over 18
  post-merge runs), takes it over by atomically replacing the lock file, and logs who and why to
  `agent-config-lock-takeovers.jsonl`; the old holder's heartbeat sees its inode gone and exits 75. Every
  caller yields to Simon's priority or host load BEFORE it takes a lock, never under one.
  `config-land-check.py --lock-status` prints each holder, its last progress and the stale verdict.
  Practice: the Kubernetes Lease ([leases](https://kubernetes.io/docs/concepts/architecture/leases/)),
  etcd lease TTL ([lease API](https://etcd.io/docs/v3.5/learning/api/#lease-api)) and Consul session
  ([sessions](https://developer.hashicorp.com/consul/docs/dynamic-app-config/sessions)) model, over
  flock(2) and an atomic rename(2).
  Evidence (2026-12-11): two land checks yielding on host load held the suite lock 4 h each on under 2 s of
  CPU; six landers queued, one gave up after 14,400 s, and the stop went to Simon after an agent's kill was
  denied. Simon: "the config shouls be handling that not askign me so update the config".
- **A stalled landing queue is the marshal's incident, never Simon's ask:** when nothing has landed for
  over 2x the suite p95 while branches queue, run `config-land-check.py --lock-status`; a stale holder is
  taken over by the next lander on its own, so rerun the queued land checks one at a time. DON'T ask Simon
  to stop a process and DON'T kill another session's process; a live, progressing holder is waited on.
- **Land at the next turn boundary, not the session's end:** a branch whose last commit is over 10 min old,
  in a clean worktree, with no lander or process working in it, is landable (`bin/config_branches.py
  landable`). The prompt hook `hooks/config-branch-gate.py` gives the owner its land command,
  and SessionStart lists every landable branch; the end-of-session pass only catches leftovers.
  A repair whose cited task check is red stays held: record it with `config_branches.py block`.
  Simon, 2026-12-08, on a repair in the way of his ask: "act on what I said, and the fix comes as a follow-up".
TEST: two independent finished units land within one affected-only pre-land run each, three marshal landings
get one post-merge, and a failing range reverts only the landing that first fails (`bin/config-land-check.test.py`,
`bin/config_land_queue.test.py`); a finished owned branch
appears in the next prompt with its land command (`bin/config_branches.test.py`); a holder with no progress past
N loses the lock while a progressing one keeps it (`bin/config-land-check.test.py`).

### Test a change to Simon's live tools in a throwaway instance

DO test a config change to a tool Simon is using (Herdr mods, theme, layout or settings, Claude Code
settings, sounds, shell setup) in a throwaway instance. Nothing touches his live environment before the
change lands:
- **Herdr:** a separate test home, `HERDR_APP_HOME=/tmp/h-<slug>`, kept short because of the socket path
  limit, driven with `herdr-app do` and captured there in one session per batch
  (`screenshot-review.md` § One capture session per batch).
- **Claude Code:** a throwaway session with `--settings <file>`.
- **A macOS default or sound:** read the current value first, and test against a copy or another key.

A live test that happens by mistake is reverted at once and named in the hand-back. Landing, then
`bin/agents-link.sh` install or repair, is the only way a change reaches his live tools. Evidence
(2026-12-03): a theme session's test role mapping put a crown and eyes on workers in his live sidebar,
and silenced built-in sounds went live before the change landed.
TEST: no write under `~/.config/herdr-app`, `~/.claude/settings.json` or his defaults domains happens
before the landing that carries it, outside `agents-link.sh`.

### Blockers first: the live checkout is activatable at every session start

Simon, 2026-12-02: "fix that so there are not blockages, and blockages get dealt with first to remove
them, i.e. solve them". DO fix a blocker on activation or landing before any other config work, in the
session that sees it: a dirty tracked file, a failed fast-forward, link drift, a stuck landing lock.
The SessionStart hook (`hooks/config-status.sh`) runs `bin/settings_split.py session-start`: it moves
keys a tool wrote into the tracked `settings.json` (keys the committed file lacks, e.g. Claude Code's
`autoMode`) to the untracked per-machine file `~/.config/agents/claude-settings.local.json` (mode 600),
restores the tracked file, fast-forwards live main and runs `agents-link.sh repair`. That file is the
untracked user-level layer: Claude Code reads no user-level `settings.local.json`, allows `autoMode` only
in user or managed settings ([settings](https://code.claude.com/docs/en/settings)), and
`bin/claude-launch.py` passes the file with `--settings`. This is the dotfile managers' split of shared
tracked files from per-machine values ([chezmoi](https://github.com/twpayne/chezmoi) keeps machine data
in its own untracked config; the `~/.gitconfig.local` pattern). A changed committed key is ambiguous:
the hook prints one `BLOCKER (fix first)` line with the exact fix and never moves or commits it.
`bin/config-land-check.py` activates the live checkout after every landing (fast-forward plus link
repair) and fails loudly when it cannot.

### Every machine keeps the current config

Simon's words, 2026-12-24 (spoken; "conflict" and "convict" are the config): "when you're finished with the conflict updates,
et cetera. Make sure that, um, Everything has the new convict. Like all of the machines."

Simon, 2026-12-02: "add a versioning or simple pull-and-check system so that all machines keep the
up-to-date config, i.e. they keep pulling to stay up to date". The model is chezmoi's `update`, pull and
apply as one step, run often, applied only as a fast-forward of a clean tree
([chezmoi](https://github.com/twpayne/chezmoi)); event-driven, no cron or daemon.
**DO push at the landing, and pull slowly as the net under it.** Simon's words, 2026-12-26: "ensure the syncs ie updates to the config
across machines and agents and sub agents etc are done in the best way" and "not too aggressive and resource consuming checks or not
too lax". Argo CD and Flux do the same: an event brings the change, a slow pull catches what the event missed, and
[Argo CD](https://argo-cd.readthedocs.io/en/stable/faq/) names 15 min to 1 h for the pull once events are on.

| Who | How the change arrives | NUMBER |
|---|---|---|
| Registered machines | the lander pushes it over SSH | median 7 s (39 landings, 24 to 26 Dec 2026) |
| A machine that was away, a copy nobody pushes to | an agent at work there starts one fetch in the background | every 30 to 40 min, spread by machine name |
| A session that starts | fetch and fast-forward | at most once in 10 min per machine |
| A running agent | the changed lines, once, at its next prompt or tool call | no network call; one look at file times |
| A sub-agent, a headless helper | reads the files when it starts | nothing between: it is short |

DON'T add a timer, a daemon or a shorter pull: a machine where no agent works needs no config. DON'T remove the slow pull because the
push works: on 25 Dec one server got a landing 32 minutes late.
DO keep both halves: every session start on every machine fetches (at most once per 10 min per machine,
6 s cap, a stamp in the Git dir), fast-forwards a clean `main`, repairs links and prints one version line,
`config <sha> (N behind origin/main)` (before and after when it moved); a dirty or diverged checkout is a
blocker fixed first (above). After every landing the lander also runs `bin/settings_split.py remotes`:
each remote machine in the allocator registry (`bin/machine_allocator.py register`) fast-forwards
`~/.agents` over ssh and repairs its links, one line per machine; a machine it cannot reach is named and
catches up at its next session start. One Simon ruled out prints `skipped: ruled out` and gets no command and no copy;
the first landing after he allows it brings it up to date. `bin/settings_split.py version` prints the line on demand.
Simon, 2026-12-26: "ensure that the config keeps up to date eg if someone downloads it and i make an update or my separate server
machines need to update their config instances." Someone else's clone runs the same session start. DO tell a fork's owner how many
changes wait and the command, and merge nothing for them: the fork holds their choices, and hooks run by themselves
([syncing a fork](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/working-with-forks/syncing-a-fork)).
TEST: `bin/settings_split.test.py`: a behind clean checkout fast-forwards; a dirty one is not touched and
is reported; a second fetch inside 10 min does not run; a remote that fails is named (the fix for a server
29 commits behind with a clean tree, 2026-12-02).
TEST: no session ends with live main behind origin or a known blocker unreported;
`bin/settings_split.test.py` moves an injected `autoMode` block and leaves live main 0 behind (the fix for
live main 22 commits behind for hours behind a tool-written `autoMode` block, 2026-12-02).

DO apply the task-owned ref-only closure below when a finished config workspace stays open.

TEST: after fetching origin, `git for-each-ref refs/heads` and `git ls-remote --heads origin` show
only main or individually evidenced active/protected/blocked exceptions; live main has clean status
and `git rev-list --left-right --count main...origin/main` prints `0 0`. Verify every retired ref's
absence separately from any worktree removal.

## Deleting a merged branch safely — the gate is the seatbelt, not `-d`

`git branch -d` decides "merged?" against the CURRENT HEAD (or the branch's upstream), NOT against the
default branch. So in a stale worktree — HEAD sitting behind `master` — `-d` REFUSES a branch that is
already merged to `origin/master`, and the refusal reads exactly like a real "unmerged." Observed: a
252-commit-behind worktree refused six branches whose tips WERE `origin/master`; the branches were
genuine merged leftovers and `-d` could not clear them.

**First, resolve authority.** Own-config closure uses the standing authority above. Reuse explicit
task/repository cleanup authorization for the reviewed candidates it covers; ask only for an action
outside that scope. Record the exact refs, ownership and proof before removing them. A cleanup
request never authorizes merging, another session's checkout or an unrequested shared-remote purge.
The user may veto any item. The cleanup flows carry the authorization check —
`/sk:meta-cleanup-worktrees` (Step 4) and `/sk:work-hyperspeed` (Step 6).

Then prove the merge yourself, and force:

1. **Gate on the refreshed default branch, not HEAD.** Record the exact candidate tip, repository and
   `origin/<default>` SHA. `git merge-base --is-ancestor <tip> origin/<default>` passing proves ancestry.
   For a squash/rebase merge, read the matching PR's `state`, `baseRefName`, `headRefOid` and
   `mergeCommit` by its recorded number. Require `MERGED`, the intended repository/default base,
   the merge commit reachable from current `origin/<default>`, and
   `git merge-base --is-ancestor <tip> <merged-pr-head>` passing. This accepts the exact merged head
   or an older local tip contained in it; a branch name or `MERGED` status alone proves neither.
   DO fetch a missing head before judging it: `git fetch origin refs/pull/<N>/head:refs/cleanup/<N>`,
   then delete `refs/cleanup/<N>`. DON'T read an absent object as "not merged": a merged PR's head
   is often no longer local (the fix for two merged branches reported as unproven). If the objects
   still cannot be resolved after that fetch, retain the ref with that evidence gap.
   For commits cherry-picked or re-applied, require full content proof:
   `git merge-tree --write-tree origin/<default> <tip>` exits 0 and prints `origin/<default>`'s own
   tree id (merging would change nothing). `git cherry` is diagnostic only: it skips merge commits
   and cannot prove unique conflict-resolution content disposable. Resolve `<default>` with
   `git symbolic-ref --short refs/remotes/origin/HEAD`.
2. **Prove the entire current tip, including post-merge work.** A deleted upstream does not invalidate
   verified merged-PR-head containment. Conversely, a fully pushed tip can contain post-merge commits:
   upstream equality never substitutes for merge proof. Retain a tip outside the proven merged head
   unless the ancestry or full content gate independently passes. Apply the gate separately to a
   remote counterpart's actual tip before any authorized remote deletion.
3. **Recheck tip and ownership immediately before removal.** Changed tips or another session's claim
   invalidate the recorded decision; refresh the proof. Only once a gate holds, delete with
   `git branch -D <branch>`. The gate is the seatbelt, so
   `-D` here is safe and correct, and it is the only form that works from a stale worktree. `-d` is not
   a safety upgrade over this; it is an unreliable HEAD-relative check that produces false negatives.
4. **Never `-D` a branch no gate passed.** Without the ancestry, merged-PR-head containment, or content proof, `-D`
   really can drop unmerged commits — the proof is what makes it safe, not the flag.

DO read each authorized remote counterpart with `git ls-remote --heads origin refs/heads/<branch>`
and prove that actual tip; a default-only fetch leaves other cached refs stale. Fetch missing objects,
then require the remote still names the proven tip. Bind deletion to that SHA with
`git push --force-with-lease=refs/heads/<branch>:<proven-tip> origin :refs/heads/<branch>`.
This expected-tip condition guards deletion; it never authorizes rewriting remote history. If the
remote moved, retain it and refresh ownership/merge proof; never renew the lease without that review.
TEST: a remote advanced after proof is retained, even when its old cached tip passed the merge gate.

### Merged-branch sweep: clear what GitHub's auto-delete leaves

Simon's words, 2026-12-08: "after my branches are merged, they are not automatically cleaned up and deleted, the merged
branches, so fix that in my config".

GitHub's **Automatically delete head branches** (`delete_branch_on_merge`) deletes the remote head at
merge ([GitHub docs](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-the-automatic-deletion-of-branches)).
It never deletes a local branch or a closed-unmerged PR's head, and a push after the merge re-creates
the deleted head. `--delete-branch` on the merge command deletes both only when the merge happens in
that call ([gh manual](https://cli.github.com/manual/gh_pr_merge)); a merge queue merges later.
- **DO run `python3 ~/.agents/bin/merged_branches.py check-push <branch>` before pushing to a PR branch
  you did not just create;** exit 1 means its PR is merged or closed: branch from `origin/<default>`
  and open a new PR. TEST: no push lands on a merged PR's head (the fix for a head re-created two
  minutes after its queue merge deleted it).
- **DO run `python3 ~/.agents/bin/merged_branches.py sweep --apply` in each project repo the session
  pushed to, at session end** (`references/planning-and-tracking.md` § Close the session). It covers
  only the GitHub user's own PRs, applies § Deleting a merged branch safely's proofs, tags a closed
  PR's tip that its `refs/pull/<N>/head` lacks as `archive/<branch>` before deleting, keeps any branch
  with an open PR (any author), checked out in a worktree or carrying post-merge commits, then runs
  `git fetch --prune`. Simon's 2026-12-08 ask is the standing authorization for these deletions.
  TEST: a second `sweep` prints no `delete` row; every `keep` row names its reason.
- **DO keep `fetch.prune=true` globally** (`dotfiles/bootstrap.sh` sets it): every fetch then drops
  `origin/*` refs deleted upstream ([git-fetch PRUNING](https://git-scm.com/docs/git-fetch#_pruning)).
- **DON'T change a team repo's `delete_branch_on_merge`;** it is an admin setting. Report it when off,
  with the toggle (Settings → General → Pull Requests → Automatically delete head branches).

### Task-owned ref-only closure

DO use this path in any repository when authorized cleanup covers this task's finished current local
branch but its workspace must stay open. Require recorded ownership, no other active session on that
checkout, a clean tracked/index state and the entire tip's merge proof above. Keep main/default,
backup/recovery refs and the explicit keep-list excluded. Another session's attached branch remains
retained even when its PR merged; never detach it on that evidence alone.

DO record the branch, exact HEAD and status before changing refs. Recheck them, run
`git switch --detach <recorded-head>` in the owned checkout, verify HEAD is unchanged, then delete
only the proven merged local ref. Preserve all workspace files, ignored/untracked data and the Git worktree registration.
Verify the ref is absent and HEAD, status and workspace paths remain unchanged. If the ref moved or ownership changed, stop before deleting it.
WHY: a workspace that must stay open does not require retaining an independently disposable local Git ref.

DO create a fresh branch from current `origin/<default>` before further edits; never develop on the
detached closure commit. Report local ref, remote counterpart and workspace as separate outcomes,
including absent remotes. Never infer local deletion from remote auto-delete
or claim workspace storage reclaimed by deleting a ref.
TEST: a merged current task branch can disappear while its workspace stays intact; another session's
branch and any post-merge unique work remain protected, and every scoped ref has a disposition.

### Task-owned temporary refs

DO create each local temporary ref through `python3 ~/.agents/bin/task_refs.py --repo <checkout>
--owner <task-id> create <full-ref> <pinned-sha>` before using it for review, a train or verification.
The helper creates only an absent exact ref, enables its reflog and records its owner and expected
OID outside the project. Linked worktrees share the same repository receipt; an existing ref is
never adopted by matching its prefix, name or current OID. Git's private `refs/worktree`,
`refs/bisect` and `refs/rewritten` namespaces are excluded from this shared-receipt path.

The receipt also records the creating Claude Code session: the cleanup tick retires the refs of a session proven ended
(`references/dev-server-hygiene.md` § Track what you started).
DO retire those refs with the same repo/owner and `cleanup`; review `list` first. Keep every
`retained:` result open with its reason. The helper deletes only successfully created receipts at
their recorded OIDs with Git's expected-old check. A moved, locked or incomplete-creation ref stays,
as does a symbolic ref observed at precheck. Git's atomic check covers the OID, not a same-OID
direct-to-symbolic replacement between precheck and delete; `--no-deref` preserves that ref's target.
Do not renew a receipt from the current tip to make deletion pass.
DON'T feed `for-each-ref`, `refs/tmp/*`, a namespace glob or another task's inventory into deletion.
A prefix is shared storage, not ownership. Older unrecorded refs remain for a separately authorized
exact-ref review; branch and remote disposal retain their gates above.
TEST: `bin/task_refs.test.py` preserves 15 other owners' refs, an unrecorded ref, a changed tip and
a racing writer while removing only the task's unchanged temporary ref and preserving its workspace.
Sources: [Git update-ref](https://git-scm.com/docs/git-update-ref),
[Azure expected-old ref updates](https://learn.microsoft.com/en-us/rest/api/azure/devops/git/refs/update-refs?view=azure-devops-rest-7.1).

## Deployment tracking

Simon's words, 2026-12-08: "make sure that the, um, PR has, All of the correct deploy, TLDR instructions for, All parties
involved".

- Keep a running list of everything that must be applied at deploy time — prod configs, indexes, rules, functions, env vars — so nothing is missed when shipping.

## Deploy safety — merge train, migration order, live-traffic cutover, installed app builds

Simon's words, 2026-12-07: "Is this safe to merge before deploying the new app? So when [the new version] gets released, will
the old app builds still work?"

Owned here; `/sk:ship-full-detailed-workflow` runs it on every PR before hand-back. Proves that
merging and deploying the set, in the intended order, causes no regression and no outage. Each PR's
green CI proves only that PR against its own base.

**DO run five checks per PR and post each result on the PR**, recording a named doesn't-apply
reason for a part the diff does not touch (no migration, no traffic move, no surface a shipped app
build calls, no long-running route). Checks 4 and 5 run at every tier, Light included.

### 1. Merge train

**DO build a local `train/<slug>` branch from current `origin/<default>` in its own `git worktree`,
never by switching a checkout someone else reads, and remove both at hand-back (the fix for a train
switched in the shared workspace while a screenshot agent captured from it). Merge, in the intended
merge order, every open or draft PR this work depends on or that touches the same files, tables,
functions or provider resources.** Use the batch-branch merge loop in § Merging several PRs at once
(fetch each head, check its sha, `git merge --no-ff`), landing each PR the way the repo lands it: a
squash train (`git merge --squash` then commit) when the merge queue or the repo's merge method squashes.
Run the repo's ordering and migration checks, then the affected suites for the union of the PRs' diffs, ONCE.
**DON'T call a conflict real until it reproduces under the repo's merge method.** A `--no-ff` merge of
two PRs that share several merge bases can conflict where the squash merges clean (the fix for a false
train conflict between two PRs that each merged the default branch).
**DON'T resolve a conflict only on the train branch.** A conflict means the set does not compose in
that order: fix it on the owning PR's branch (cross-owner gaps follow `/sk:ship-check-merge-readiness`),
then rebuild the train. Never push the train; delete it at hand-back.
TEST: the PR records the train's PR list and order, the default-branch sha, the suites run and their
result; a conflict or red suite is fixed before hand-back, never reported as a caveat.

### 2. Migration safety

**DO check that a feature is live before proposing handling for its existing users or data**
(a migration, a backfill, a compatibility path, a re-ask for permission already granted): read
the production branch and the newest store build for it first. A feature that never reached
production has no existing users or data, so it gets none of that handling and no question to
Simon about it. TEST: every proposed existing-user or old-data step cites the production commit
or store build carrying the feature (the fix for a migration estimate and a permission question
raised for a never-released import feature).

**DO record five facts per migration:**
1. **Number.** Above every migration on the default branch and every open PR's
   (§ Git, PRs, integration, the open-PR numbering check), timestamps included.
   In a repo with no merge queue, repeat that check against the current default branch right before the
   merge: green CI only proves the number against the branch as it was when the run started.
2. **Real apply order.** Read the deploy workflow and scripts, not a README, and state with file:line
   whether migrations apply before, after or independently of the code deploy.
3. **Compatibility both ways.** Each schema or database-function change works with the code live today
   AND the new code, so either deploy order causes no outage: expand first, backfill, switch readers,
   contract in a later release (`rules/engineering-standards.md` § Legacy support policy). A drop,
   rename, new NOT NULL without a default, tightened constraint or policy, or changed function
   signature that live code reads splits into releases; the contract step is a later-release ticket.
   If a zero-downtime migration genuinely needs a transitional read (expand→migrate→contract across a
   deploy), say so explicitly and schedule the contract step; the end state still has zero legacy or
   dead code. "Live code" includes every installed app build in check 4's version table.
4. **Backfill reach.** Count, read-only against production through the provisioned path
   (`rules/connectors.md`), the rows each backfill or data migration changes, by class, and record the
   query and the counts.
5. **Runtime at production volume.** For every migration that rewrites or backfills existing rows,
   measure before merge, read-only: `EXPLAIN` (never `EXPLAIN ANALYZE`) on production, or time its
   SELECT part on production read-only or on a production-sized local copy. Read the deploy
   pipeline's statement timeout from the repo (workflow, migration runner or role setting) with
   file:line and record both figures. At or above half the timeout, rewrite it into bounded batches
   (per owner, thread or id range) before merge.
   **DON'T raise the timeout for a rewrite of a user-facing table:** the statement then holds its row
   locks on user data for minutes. A row count and a size limit are not a runtime.
   WHY: a timed-out statement rolls back, the deploy step fails, later code deploys skip, and every
   later merge fails the same step until the file changes (the fix for a one-statement JSON rewrite of
   about 1,400 rows that hit a 2-minute pipeline timeout and needed a hotfix PR).

**DO prove compatibility mechanically when the repo has a local database:** apply the train's
migrations in order to a fresh local stack, then run the DEFAULT branch's affected database suites on
that schema (old code, new schema). Run the new code on the old schema too when the pipeline can ship
code first.
TEST: every migration has a number, apply-order, compatibility and reach verdict, and each
data-rewriting one names its measured runtime and the pipeline timeout; a migration that breaks the
live code under either order, or runs at half the timeout or more, has been split before hand-back.

**DO run five more checks on every change that deletes, purges or expires stored rows, or adds or
moves a scheduled job, migration or not** (a database cron, a worker, a CI schedule). It is a Deep
trigger (stored data, `references/testing-strategy.md` § Size the checks to the change).
1. **Readers.** `git grep` the table or collection across the repo, its agents' skills and workflows
   and Simon's config; post `Reader | Lookback it needs | Source` under `## Prod data` with the grep that
   found no other. Set the retention at 2x the longest reader's lookback or more, and name it.
2. **Kept rows.** Count read-only on production each cohort the change deletes and keeps, at the chosen
   window and its neighbours, plus the table's size and the rows that must stay: each entity's latest
   row and every row still in flight (no end time). NUMBER: 0 must-stay rows deleted.
3. **Run and locks.** Cap each run (the first run carries the whole backlog) and time the capped run at
   production volume on the CI database image. Name the lock each statement takes and every writer
   taking a conflicting one; set a lock timeout and a statement timeout on the job.
4. **Role and slot.** Prove the job's role reaches every target row (grants, row policies) and no
   client role can call it. Read the live schedule (e.g. `select jobname, schedule from cron.job`)
   and pick a slot no other job uses, outside the product's peak hours.
5. **Rollback and first run.** Ship a rollback the tests apply twice and a forward change that leaves
   one job when re-applied; add a Deploy TLDR step after the first scheduled run whose `Smoke:` reads
   that run's status and the retention bound.
TEST: such a PR's body names every reader with its lookback, the deleted, kept and must-stay counts,
the capped run's measured time, the slot read and a tested rollback (e.g. a scheduled-job log purge
PR, which Simon named as the bar for every such change).

### 3. Live-traffic cutover

Applies to any change that moves live traffic: a messaging sender, number or provider SID, a webhook
URL, DNS, a feature flag, a payment or email route. Also applies, with or without a PR, to any change
of a value already-shipped clients read: a store price or product id, remote config, a feature flag,
a server-side enum.

**DO map what carries live traffic today from the provider's read-only API before writing a step**:
one row per resource with its live value, the query and a timestamp. Read it through the provisioned
path (`rules/connectors.md`).
**DO gate every traffic move on its prerequisite confirmed live from that API** (a registration
approved, a domain verified, a sender active), and make the code deploy itself move nothing: the
current live path stays the default until a separate step switches it.
**DO move one step at a time; each step names its rollback** as the command or setting that restores
the recorded live value.
**DON'T write a cutover from a ticket, a plan or memory of the provider state, and DON'T run a
cutover step as part of this check.** Provider writes are production writes: they run on Simon's
merge word as Deploy TLDR steps (§ A merge word runs the Deploy TLDR), else wait for his
per-write yes (`rules/connectors.md` § Prod / live safety), and any billable step for
`rules/spend-approval.md`.
TEST: every traffic-moving step cites a live-state row and a confirmed prerequisite, and has a
rollback; merging and deploying with no cutover step run leaves every live-state row unchanged.

**DO grep the client code for hard-coded checks or assumptions on an external value before changing
it** (a price compared to a constant, a product id list, an enum switch with no default). On one or
more hits, ship a client release that accepts the new value first, or add a new key or product only
the new client reads and keep the old one live for old clients; change the external value after that.
**DON'T walk a console change to its final confirm before the grep runs.** Many such changes (a store
price) have no review step and reach every installed build on their start date.
TEST: every external-value change step names its client grep result and the release that accepts the
new value (the fix for a store price change that old builds would have rejected).

**DO write the result into the Deploy TLDR** with the per-step shape `/sk:ship-pr` owns: order,
precondition check, post-step smoke with its expected result, rollback.
(the fix for a consent change shipped across several PRs and two repos while live messaging traffic
sat on an older approved sender; the safe order, the per-step rollback and the merge-train run were
only written after the user asked.)

**DO write a tester access path's code-set as its own Deploy TLDR step**
(`references/testing-strategy.md` § Live variants): the production write that sets the code, a smoke
that the coded link reaches the arm on a fresh signed-out device while the bare link shows today's
screen, and the rollback that clears the code. Simon's merge word for the PR runs it (§ A merge word
runs the Deploy TLDR).
TEST: a PR shipping a tester access path names its code-set step, smoke and rollback in its Deploy TLDR.

**DO name a `Smoke:` signal only after tracing its writer to the code path production takes for the
changed behaviour** (grep the writer of the row, log line or field). Prefer the changed side effect
itself (a paid run no longer starts, a field now set) over an audit row one branch writes.
TEST: every `Smoke:` signal cites the function that writes it on the path the change affects (the fix
for a smoke keyed on skip-audit rows only an older reply path wrote, so a 2-hour watch saw nothing).

### 4. Installed app builds

Applies to every PR whose diff changes a server route, API, database function or policy, hosted web
page or shared contract (schema, enum, remote config value) that a shipped native app build (iOS,
Android, desktop) calls or renders. **DO list a project's paths no installed build calls or loads in its
registry entry's `installedBuilds.pathsIgnore` globs** (e.g. `"marketing/**"` for a separate
marketing-site Worker; `references/connectors-setup.md` § Registry schema): a diff inside them skips this
check. Name follows GitHub Actions' `paths-ignore` filter, the mainstream term for paths a check skips
([workflow syntax](https://docs.github.com/en/actions/writing-workflows/workflow-syntax-for-github-actions#onpushpull_requestpull_request_targetpathspaths-ignore)). The backend goes live at merge; the matching app build reaches
users days later through store review and a phased rollout, and some users never update.

**DO treat every app version still in use as a client of the new backend, from deploy until the new
version runs on at least 50% of active installs.** Read each version's share of the last 30 days'
active installs read-only from the project's own version telemetry (e.g. a per-install `app_version`
column); with none, take the store's current live version. Record the table: version, share, query.

**DO keep the change backward compatible with every version in that table** (expand and contract):
1. **Additive only.** Add fields, values and endpoints. Never remove, rename or retype a field an old
   build sends or reads, or change its meaning or default.
2. **Tolerate old requests.** Accept every request shape an old build sends; never make a field required
   that an old build omits, and never tighten a validation, enum or limit it reaches.
3. **Gate on the new client's signal.** Switch new behaviour on a value only the new build sends (its
   app version or a capability field in the request), never on the deploy date; old builds keep
   today's behaviour.
4. **Contract later.** Remove old support in a later release, once old versions fall below 5% of active
   installs or a minimum-supported-version gate (forced update) covers them; that step is a ticket.
5. **Count who is already in the state.** Before a new client skips a server call for people in some state,
   count the accounts an older build put there without it, and keep the call for them (the fix for a skip
   rule that left accounts asked the same question twice, found only by a read after deploy).
**DON'T reach for a new API version or a forced update first.** A version is for a break that cannot
be made additive; a forced update blocks people mid-task and is the last resort.

**DO walk the old build against the new backend before the PR is called ready**, per
`references/testing-strategy.md` § Old app builds against the new backend, whenever the diff changes a
contract an old build calls: a native-web bridge call, a server route or function, a database schema or
migration, or a shared schema file.
**DO replace the walk with a code read and one batched pre-release test when no such contract changes**
(Simon, 17 Nov 2026: per-version walks are "excessive"; the iPhone PRs merge on the code read
and are tested together on one TestFlight build). Record in `## Deploy safety`: `Installed builds: code
read, no <bridge call or server contract> change (<what the read covered>); batched <TestFlight or
internal test> of <which PRs> before release`. That line stands in for the version table, old-build and
waits-for lines; `bin/pr-landing-gate.py` refuses it when a changed file matches its `CONTRACT_PATH`.

**DO record in the PR's `## Deploy safety` section, unprompted:**
- the version table;
- `Old build <version> against the new backend: PASS` per walked version with its evidence path,
  `Installed builds: not reached, <why>`, or, with no contract change, the code-read line above;
- `Waits for the new build:` each behaviour old builds must not get yet and the signal gating it, or `none`.
**DO order the Deploy TLDR backend first, then the app build's release;** never release an app build
that needs a backend change not yet live.
**DO put the app build line above step 1 of the Deploy TLDR on every Standard or Deep PR in a repo that
ships a native app, a PR that changes only web or only native files included, and on a Light PR whose
diff reaches an installed build:** `No app build needed: <why>` (e.g.
every changed file is hosted web, so installed builds load it on the next page load) or `Needs an app
build: <which parts wait for it>`, consistent with the `Waits for the new build:` line. Every chat
hand-back naming the PR repeats it (`references/tldr-report-formats.md` § App build line).
`bin/pr-landing-gate.py` fails a Deploy TLDR with neither line in a repo with a top-level `ios/` or
`android/` directory, a Light PR reaching no installed build excepted.
**`bin/pr-landing-gate.py` enforces these lines:** in a repo with a top-level `ios/` or `android/`
directory, a PR that changes any other runtime file fails the gate without the version table, an
old-build line per version (or the not-reached line) and the waits-for line, and an
`Old build <version> against the new backend: BLOCKED, <why>` line fails it too, so the harness
records the gate BLOCKED rather than PASS. A Light PR (`references/testing-strategy.md` § Size the checks to the
change) records the not-reached line alone, with no version table or waits-for line, and only when its
diff reaches an installed build; it has no merge-train or rollback row.
TEST: every PR touching a surface a shipped build calls carries the version table, one PASS line per
walked version or a not-reached reason (or, with no contract change, the code-read line alone; a bridge
or server contract change with only a code read fails), the waits-for list and a backend-first Deploy TLDR; every PR in
a native-app repo carries the app build line in its Deploy TLDR and its hand-back; a removed,
renamed or newly required field an in-use build relies on is a finding fixed before hand-back.
Sources (checked 2026-11-16). Term tally, "backward compatible": Google AIP-180, Stripe, Fowler (3);
"expand and contract" / "parallel change": Fowler. Store rollout: "phased release" (Apple), "staged
rollout" (Google Play), "immediate update" (Android in-app updates).
[AIP-180 Backwards compatibility](https://google.aip.dev/180) ("New required fields must not be added";
"Changing the default value is considered breaking"),
[Stripe API versioning](https://docs.stripe.com/api-versions) (new optional request parameters and new
response properties are backward-compatible),
[Parallel change](https://martinfowler.com/bliki/ParallelChange.html),
[Tolerant reader](https://martinfowler.com/bliki/TolerantReader.html),
[Apple phased release](https://developer.apple.com/help/app-store-connect/update-your-app/release-a-version-update-in-phases)
(1% to 100% of automatic-update users over 7 days; anyone can update manually),
[Google Play staged rollout](https://support.google.com/googleplay/android-developer/answer/6346149)
(the percentage "won't increase automatically"),
[Android in-app updates](https://developer.android.com/guide/playcore/in-app-updates) (immediate
updates block the app until installed).

### 5. Long-running routes fit the platform limit

**DO prove, before merge, that every new or changed admin, backfill, replay or bulk route that walks
provider data finishes inside the platform's request limit at production volume, or make it chunk.**
Count the production rows it walks (read-only), time it on a local or preview run, and scale: per-item time
x count, divided by its concurrency. A route whose estimate passes 50% of the limit takes chunking instead:
`since`/`until` windows or a cursor, each call well inside the limit, plus a bounded concurrency
(a fixed number of provider calls in flight, never unbounded `Promise.all` over the whole set). Name the
limit from the platform's own docs (e.g. a 150 s request idle timeout on an edge-function host).
Record one line in Deploy safety:
`Platform limit: <route> <N> s of <limit> s at <count> production <items> (measured|estimated)` or
`Platform limit: <route> runs in <since/until|cursor> windows, <provider> calls at concurrency <N>`.
`bin/pr-landing-gate.py` fails a PR changing a backfill, replay, reprocess, resync, reindex or bulk-import
file with no such line, at every tier; an admin route outside those names carries the line by this rule.
TEST: every PR adding such a route carries the line, and its first production run ends without a platform
timeout (the fix for 10 Dec 2026: a backfill route hit the host's 150 s idle timeout on its first real run,
hours before a deadline, and needed a hotfix PR adding windows and eight-at-a-time provider reads).

### Merge before the key is there; the reminder follows it

Simon's words, 2026-12-21: "maybe we should make it a general rule that we can merge stuff in, and then the [monitoring] bot
will just keep reminding whoever needs the key" and "And we just merge those in now, and then wait for the keys to become
available."

**DO merge a finished PR whose only missing part is a key, token or account someone else must add.** It merges at its normal
bar, never below it.
**DO prove first that the code is quiet without the key:** the feature stays off, the old path works as before, one log line
names the missing key. No key, no error for a user.
**DO add the key to the project's own list of awaited keys when its docs name one (name, store, owner, what it turns on,
since);** that list is what the project's monitoring bot reads: it looks every hour and reminds the owner once a day, later once a week.
**Only a project without such a list writes one line in the Deploy TLDR: `Missing key: <name> | <who adds it> | <where> | <what
works once it is there>`,** and opens a reply watch for that person (`references/planning-and-tracking.md` § Reply watches).
The merge check opens one row from that line, owned until the key works (`bin/obligations.py` tldr_steps).
**DON'T hold the PR open for the key, and DON'T close the row when the PR merges:** it closes when the key works.
**DO hold a PR whose merge would itself start using an existing key or access in a new place until Simon says yes:** that is a
permission, not a missing key, and an earlier "merge when ready" does not cover it. EXAMPLE: a second job that would read a bot's
key waits for his yes, with the exact question in his list.
WHY: the practice is a release toggle, unfinished parts shipped switched off ([Fowler, feature toggles](https://martinfowler.com/articles/feature-toggles.html)).
EXAMPLE: a new data source needs a supplier's key. The PR merges on Monday, the page shows the old source, the owner of the
key gets a reminder each day, and on Thursday the key is added and the source switches on.
TEST: 0 finished PRs wait only for a key; every missing key has one open row with a name and a last reminder, and in a project
with a list of awaited keys that row is in the list.

## Release preflight before building or uploading

**DO fill a store or privacy form with what the product really does, each item read from the code or the data.** DON'T
declare a collection, use or feature the product lacks, and DON'T leave out one it has. TEST: each declared item names the
code that does it.

**DO tag the exact commit of every store upload before it leaves the machine:** `git tag
<platform>-<marketing version>-<build number>` (e.g. `ios-1.4.11-119`) on the commit the archive was
built from, then `git push origin <tag>`. The old-build walk (`references/testing-strategy.md` § Old
app builds against the new backend) builds each installed version from its tag; without one the walk
is BLOCKED. TEST: every build number in the store's live and phased versions has a pushed tag.


**DO read the provider's current publication state before the first release-only build, archive,
package or export in each release attempt.** Apply `rules/connectors.md` to resolve the provisioned
read path and account. Match the remote app/package and environment to the intended artifact, then
check version eligibility, release-channel state and the build/release identifier strategy.
For Android, compare the certificate fingerprint of the selected keystore and alias with the
registered upload certificate before the release build. With Play App Signing, compare the upload
key rather than Google's app-signing key; a direct APK distribution checks its registered signing
certificate. Use the existing signing tool without exposing key or password values. A mismatch or
unknown target blocks release packaging. TEST: the preflight names both matching fingerprints and
the package; a mismatched-key control starts no release build. See [Android app signing](https://developer.android.com/studio/publish/app-signing).
Ordinary development builds and tests do not need this publication check.

**DO record one timestamped preflight result in the living plan:** source command or console URL,
account/team and app identity, remote version/channel states, chosen candidate and eligibility
evidence. Reuse a fresh provider response when it covers these constraints; label conclusions
derived from that response and current provider rules. Do not require a second API or credential
for evidence the supported release tool already supplies.

**DO either check consumed identifiers before manually choosing one, or use the provider's documented
automatic allocation.** For manual selection, inspect complete relevant results, including pagination
and processing uploads; empty or incomplete results do not prove availability. For automatic selection,
record the enabled mode and retain the actual assigned identifier from the export/upload receipt.
Do not report the archive's original build number as the uploaded number when the provider changed it.
A build number named in a ticket or plan is an example, not a reservation: before the archive starts, find
the highest identifier already uploaded (the store's API when a key is provisioned, else ask the user once)
and build the next one. TEST: the archive's identifier is above the highest uploaded one, read before the
build began (the fix for an archive built as "99" because a ticket said so, refused as a duplicate after ten
minutes of build time).

**DO check App Store Connect before a TestFlight/App Store archive:** match team, app record and
bundle ID; read approved and submitted marketing versions (including approved versions awaiting
release) and the candidate version's release-train state. Choose a version eligible for another
upload and apply the identifier strategy above. When approval or a closed train prevents more uploads,
advance the marketing version; increasing only the build number does not resolve that constraint.
For a new train, establish eligibility from the app's current state and Apple's current requirements;
absence of a train record alone proves neither eligibility nor failure.

Apple associates uploads by bundle ID and version and identifies each build by its build string.
Check [Upload builds](https://developer.apple.com/help/app-store-connect/manage-builds/upload-builds/),
[Create a new version](https://developer.apple.com/help/app-store-connect/update-your-app/create-a-new-version/)
and [View builds and metadata](https://developer.apple.com/help/app-store-connect/manage-builds/view-builds-and-metadata/)
for the current rules and available status evidence. Xcode's `manageAppVersionAndBuildNumber=true`
can manage the build number during distribution; confirm support with installed `xcodebuild -help`
and [Preparing your app for distribution](https://developer.apple.com/documentation/xcode/preparing-your-app-for-distribution).
This does not replace the marketing-version/train check. Keep project version numbers out of this catalog.

**DO recheck eligibility after a resume or candidate/target change and immediately before upload.**
Use current provider evidence or supported validation; query again when existing evidence no longer
covers the candidate. Compare the artifact's identity, marketing version and selected identifier
strategy with that evidence, then verify the actual identifier in the distribution receipt. Resolve
changed remote state before publishing; reuse an artifact only while its metadata remains eligible.

**DO stop release packaging/upload when required state is unavailable or ambiguous**, record the
exact missing evidence and use the connector's documented fallback or auth gate. Continue independent
local work. **DON'T infer eligibility from source metadata, old archives or a prior successful release,
or deliberately use a rejected upload as the discovery step.** This check grants no publication permission.

**DO check the Mac's login session before a long native release build that ends in an upload, and ask
once at the start, never at the upload step.** `-allowProvisioningUpdates` signs in through the Xcode
account stored in the login keychain unless an App Store Connect key is passed
(`-authenticationKeyPath` with `-authenticationKeyID` and `-authenticationKeyIssuerID`, per
`xcodebuild -help`); a locked screen makes that keychain read fail with "User interaction is not
allowed" (errSecInteractionNotAllowed, -25308). Before the archive starts: when no provisioned key route
exists, read `ioreg -n Root -d1` and treat `"CGSSessionScreenIsLocked"=Yes` as locked (the key is absent
while unlocked). Then ask Simon once, in the run's first message, to keep the screen unlocked for the ETA
or provision an App Store Connect key, and hold only the upload step on his answer.
**DO run archive and export/upload as separate steps** (`xcodebuild archive` to a kept `.xcarchive`,
then `xcodebuild -exportArchive`), so a failed upload reruns the export alone against the same archive.
TEST: every unattended release run records the lock check or the key route before its archive, and a
failed upload's retry starts at `-exportArchive` with no new archive (the fix for an overnight export
that failed on a locked screen after a 20-minute archive).

**DO merge a QA or tester build's app PRs into the integration branch (e.g. `dev`) in the same step
as the hand-off, or ask Simon once for that merge word inside the hand-off message.** A "don't merge
without my word" holds production merges; it never leaves a build testers already run sitting on an
unmerged PR branch. Merge under § Stated merges, then name the merged PR beside the build number.
TEST: every QA hand-off names each app PR as merged into the integration branch or carries one
merge ask for it (the fix for a tester build shipped from a draft PR branch that Simon then had to
ask about).

TEST: each release attempt has live-state evidence predating its first release-only build/archive
and an artifact/identifier-strategy match before upload; unknown version eligibility causes zero
release archives or uploads. Closed trains and wrong app/team are resolved before expensive work;
identifier collisions are prevented by live manual checks or documented automatic allocation.

## Shipping is not done until the deploy is verified

Simon's words, 2026-12-15: "deploy -> verify deploy and test it -> make followup fixes-> verify deploy and test it -> make
followup fixes and loop till it works well so update the config".

A merge is a request to deploy, not a deployment. After merging and pushing, **watch the autodeploy
through to a running state and prove the thing works in the deployed environment**, then loop:
Keep the same project-instruction policy active before consulting a deploy runbook in this loop.

1. Merge, push, and watch the pipeline to completion. A green pipeline is not proof; it means the
   artifact built.
2. Exercise the actual change against the deployed environment (§ Prod check after every production
   deploy). Hit the endpoint, load the page, check the logs for the error rate after traffic arrives.
3. **Keep each original PR’s observation open**: `references/contracts-and-outcomes.md` § Evidence from plan through real use.
   The verified merge immediately makes the existing post-deploy obligation actionable for the smoke owner.
   The background merged-PR reader also checks authorized repository scopes during quiet periods.
   Read the signed measurements and native production deployment status documented in `references/contracts-and-outcomes.md`.
4. **Observe the intended outcome,** not only the smoke: write one row per merged PR in the plan's live
   acceptance list (`references/planning-and-tracking.md` § Runtime asks), whether or not Simon's ask
   named a runtime clause: the outcome the PR exists for, the next real production event that shows it
   (a bot PR that should self-merge merges, a scheduled run posts, a metric moves) and its window. An
   event more than 30 min away gets a timed resume (§ Timed resumes in the same reference), never a wait.
5. **On a failed smoke or observation, act in this order, unprompted:** for a switched rollout, apply
   § Guarded rollout before attributing the failure or running its rollback. Run the PR's `Rollback:`
   when the failure harms users or data and the line exists; then open a follow-up fix PR at once with the root
   cause, a regression test that fails on the deployed code, and its own Deploy TLDR, and take it
   through `/sk:ship-finish-line-merge-or-close`; then go back to 1 on its deploy. A follow-up of a
   finish-line PR carries `Follow-up fix for #N` and merges under that finish-line order, at most 3
   (`/sk:ship-finish-line-merge-or-close` § Authority); any other fix PR asks `merge #<fix>` the moment
   it is green, never later.
6. Stop when every row reads `observed` with a production event after the last deploy and every
   guarded-rollout checkpoint has a verdict or a durable watcher owner and next run.
   This ends the watch; the ask closes by `references/planning-and-tracking.md` § Runtime asks.

The order follows canary practice: judge a release on production evidence, roll back on a failed
analysis, then fix forward ([Google SRE Workbook, Canarying Releases](https://sre.google/workbook/canarying-releases/);
Flagger rolls back automatically on failed metric analysis, [Flagger, Metrics Analysis](https://docs.flagger.app/usage/metrics)).
NUMBER: at most 3 fix rounds per intended outcome; the fourth failure is a FLAG to Simon naming the
outcome, each round's PR and the failure it showed.
The ask stays open; the flag does not close it.
TEST: every merged PR has an intended-outcome row; every failed row has a fix PR opened in the same
turn the failure was seen (the fix for a bot whose self-merge ability merged, then a CI permission error
no test met blocked every self-merge in production until Simon noticed and fixed it himself).

### Ship live by default

Owned by `rules/engineering-standards.md` § Legacy support policy (the lock-in and ship-live lines);
this is the how. Simon, 2026-12-21, on PRs shipping a feature at 0%: "fix the config not to do that".

**DO build and ship every new feature or offer LIVE on merge.** Pick the shape in this order:
1. **No switch.** The merged code is the feature; the guarded rollout below is the safety net.
2. **A kill switch that defaults ON**, when a fast off path without a deploy is worth one row (a paid
   provider call, a pay path, a message send). Its default and its Deploy TLDR value are ON.
3. **An A/B split at the share Simon asked for** ("merge 50 50"), only when he asked for a test. The
   Deploy TLDR step sets that share on his merge word (§ A merge word runs the Deploy TLDR).
A migration that seeds a switch row at 0 is allowed only when the same Deploy TLDR sets the live share
as a numbered step of the merge. A switch left at 0%, a dark launch, or "turn it on later" ships only
on Simon's quoted ask, written on that step as `Keep-off: Simon, <date>: "<his words>"`. A teammate's
PR keeps the rollout its author wrote.
One exception: a new video or sound for the iPhone merges with its switch at 0 until it has played on a real one
(`references/testing-strategy.md` § Pre-merge end-to-end on a local stack, step 2); its Deploy TLDR names that play, then the live share.
**DO carry the risk with checks, never by shipping dark:** the tests at the change's tier, § Prod check
after every production deploy, the live request path read (§ Shipping is not done until the deploy is
verified) and the § Guarded rollout watcher with its scoped auto-rollback (§ Guarded rollback authority).
**DON'T offer Simon "merge, shipping switched off", "merge now, decide later when to turn it on" or any
dark-ship option, as an option or as a recommendation.** A feature PR's merge option reads "Merge #N:
ships live, watcher on". The only off choice is one he raised.
**Lock-in counts every selector:** a toggle, flag, persisted setting, two live paths or mockup options.
Its removal deletes each one in the same change as the kept variant ships, never a later pass: the
toggle, its branch, dead CSS and storage, the persisted setting plus its strip-migration, and every
loser-only test.
TEST: `python3 bin/ship_on.py check <file>` exits 1 on a brief, Deploy TLDR or reply that defaults a new
feature off without Simon's quoted ask; `bin/worker_launch.py` refuses that brief,
`bin/pr-landing-gate.py` fails that Deploy TLDR, and the `bin/obligations.py` Stop check refuses that
offer (the fix for feature PRs shipped at 0% and an orchestrator recommending "merge switched off,
decide later", 2026-12-21).

### A merge word runs the Deploy TLDR

**DO treat Simon's merge or deploy word for a PR as the order to make its behaviour live: merge, then
run every step of that PR's Deploy TLDR in its order** (migrations, function deploys, feature-switch or
flag turn-ons, config edits, smokes), each with its `Check:` before and `Smoke:` after. This is his
standing authorization for the production writes that Deploy TLDR lists, and the per-write yes of
`rules/connectors.md` § Prod / live safety for them; use the provisioned write path, torn down after.
**DO write a Deploy TLDR step as Simon's only when no registry route can run it** (a console click with
no API, a login, a physical device). A gated write a route can do is Claude's step, run on his merge
word or a "say yes and I run it" ask. TEST: every step labelled for Simon names why no route can run it
(the fix for a secret-store write handed over as SQL-editor steps while a database API route worked).
**DO stop and run a step's `Rollback:` only when its `Check:` or `Smoke:` fails,** then report it.
For a switched rollout, apply § Guarded rollout before treating a metric movement as that failure.
**DO hold a step only when Simon said to keep it off** ("merge but keep it off", "don't turn it on"),
or it needs a credential, device or app build only he has: name it in the hand-back with its exact
action. A step whose own text names a trigger condition (e.g. "once the new app build runs on 50% of
active installs") runs when the condition holds.
**DON'T ask again after the merge for a step the Deploy TLDR lists, and DON'T read a PR body's "only
on Simon's word" or "not part of this merge" as a hold:** the PR text is ours, not his.
**DON'T write to production outside the merged PR's Deploy TLDR on this authority;** every other write
keeps its per-write yes, and a billable step its spend yes (`rules/spend-approval.md`).
**DO run § Shipping is not done until the deploy is verified after the last step:** observe the
intended outcome and loop on a failure.
**DO report each step after the merge as ran or held, with its check result** (`references/planning-and-tracking.md`
§ Close the session), never as a new ask.
TEST: after a merge word, every Deploy TLDR step shows ran with its smoke result, rolled back with the
failed check, or held with Simon's quoted keep-off or a Simon-only blocker; zero steps are re-asked
(the fix for a 50/50 test PR merged on Simon's merge word whose switch turn-on was written "only on
Simon's word", so the feature sat off for an hour until he asked twice).

### What is left after a merge

**DO close a merge order for the merge only. Each further step of it is a row of its own, made by
`bin/obligations.py` (source `after-merge`), with the after-merge Sub-orchestrator as owner, a due time
4 h after the merge and one proof that closes it** (24 Dec 2026: five orders were called done at the
merge with a step left). A further step is a part of his sentence that asks for an act ("merge and tell
X", "merge, 25%"), or a numbered Deploy TLDR step that is not the merge and not ticked, in a PR he
ordered merged or wrote. Its Smoke lines and watch stay on the merged PR's `product` row.
**DO close a step with `obligations.py close <id> --evidence <its proof>`;** "merged" closes none, and a
message in his name still needs its own yes.
What falls due goes to that role in one message (`agent_roles.py send sub-orchestrator --area
after-merge`; none live: the Orchestrator is told to start it), never into the Orchestrator's own work.
30 min after due it shows on the `deploys` health reading, as does a merge of the last 3 days with a
further step that has no row or no proof. Goal 0. TEST: `bin/obligations.test.py` after_merge_contract.

### Guarded rollout

**DO attach a named watcher to every user-facing feature deploy: switched, split, or live with no
switch (control = the same-hour baseline before the deploy, plus any unchanged platform).** Record
its task owner, PR and deployed SHA, switch, control, exposure time, read templates, rollback route and
Simon's exact rollback authority. Schedule durable checkpoints at +15 min, +1 h, +2 h, +4 h and +8 h
from exposure; keep the task open through the last verdict. Schedule reads outside the SRE quiet
window; defer an overlapping checkpoint to the first permitted time and record both times. Reuse the
existing task scheduler and data broker; a sleeping human or busy orchestrator is not a scheduler.
**DO let the confirmed merge start this watch: never open it by hand or wait for a reminder.**
Simon's words, 15 Dec 2026: "remember that the post deploy smoke and watch should be able to revert automatically if it reports a regression so when im sleeping eg now and the video pr i deployed for example causes a regression that you auto revert it instead of causeing a loss"
- `obligations.py note_product_merges` opens one row per merged PR in the project's `.context/obligations.jsonl`.
  The five-minute check adds the watch to that row once the deploy succeeds: owner, the five check times counted
  from the deploy, a deadline 30 minutes after the last one, and the session whose native merge is on record.
- `work_queue.py` hands each due check to a worker with its commands. The worker reads production and records
  `python3 ~/.agents/bin/obligations.py product-watch <PR> --result pass|fail|not-enough-data --source "<query or
  log>" --window "<from>/<to>" --evidence "<counts and baseline>"`, on a fail with `--class
  hard|srm|soft|shared` from steps 1-4 below. The row stores the reader: the terminal and session of the shell, checked against that session's own transcript before anything is reverted, so write each value out, no shell variables. One read covers
  every check due before it. A thin sample never clears a failed read.
- A failed read is reported at the next five-minute check, an unread one 30 minutes after it was due. The row
  closes after the last check, with the smoke passed and no hard or SRM fail standing.
- No watch: a PR by another author, a PR that changes only docs, tests, CI or agent config, or a PR merged before
  this rule. A PR with a frozen acceptance plan gets the watch on a row beside that plan's own checks.
- **A hard or SRM fail wakes a second reader.** CONFIRMED means two reads, each hard or SRM, by another reader AND
  from another source. The same reader or source again is stored and confirms nothing. A retry (same reader,
  source, window and verdict) is kept once. A pass, soft or shared read
  ends the fail. A soft or shared fail (a provider outage, an equal drop in the control) is reported once and
  never leads to a revert.
- **Ask for holds before any write:** `obligations.py product-hold <PR>` asks `bin/guarded_rollback.py` itself: its
  manual latch, its proof of who merged and its hold check. It runs at the confirming read, and again directly
  before the switch and before the merge. Any answer but `no hold`, an unreadable state included, stops the revert and is reported.
- **Who acts.** The queue worker takes the second read and prepares the revert PR, no more. The session that merged
  the PR, or the Orchestrator when one of our sessions merged it, sets the switch to 0, else merges that revert at
  once through the normal queue under Simon's standing rollback order. No native proof of the merge: the row says
  so, and only the Orchestrator may act, after it reads `merged_by` on GitHub.
Simon's words, 25 Dec 2026: "there should be regression protection after deployment eg if people cannot get past or click certain
buttons compared with prior data".

- **DO count at every check, for each button and step on the screens the change touched, how many of the people who saw it got
  past it,** beside the same hours before the deploy. EXAMPLE: 200 people open the pay screen and 60 press Pay before the deploy; after
  it 190 open it and 4 press Pay. That is a fail, though no error was logged. TEST: each check's evidence names the button, both
  counts and both windows, or says that nothing on a screen changed.
**DON'T count the smoke as the watch,** don't record a check nobody read, and don't revert on one reading.
EXAMPLE: a PR deployed at 23:10 is due at 23:25, 00:10, 01:10, 03:10 and 07:10. Nobody reads 00:10: it is reported at 00:40.
TEST: `bin/obligations.test.py` deploy_watch_contract.
**DO keep every observation read-only** through `rules/connectors.md`, with no paid call or synthetic
production conversion. Record numeric hard-error count/rate floors, funnel-collapse thresholds,
minimum mature sample per arm, conversion delay and expected allocation before observing results.
Missing thresholds or telemetry yield `not enough data`, never an inferred healthy rollout.

**DO evaluate the following in order at each checkpoint, before any rollback:**
1. **Validate the evidence.** Exclude test traffic at its shared source; deduplicate assignment units,
   align platform, exposure and maturity windows, and confirm the metric writer and complete reads.
   Compare new arm, concurrent control and the same-hour baseline. Check provider outages and every
   other deploy in the window. If control drops equally, record `no rollback: shared decline`; the
   change is not established as the cause. A provider outage or overlapping deploy needs evidence of
   additional harm confined to this change before attributing a regression. Missing evidence stays
   `not enough data`; it is never permission to write.
2. **Check allocation.** A confirmed sample-ratio mismatch (SRM), against the planned allocation and
   its predeclared statistical test, is a rollout failure: invalidate conversion comparisons and
   mitigate under the scoped authority below. Missing exposure logs alone do not establish SRM.
3. **Check HARD breaks.** Roll back an attributed, unambiguous failure immediately, without waiting
   for conversion significance: new-arm error/5xx spikes above both the same-hour baseline and the
   concurrent control with the predeclared minimum error count and rate excess; funnel volume
   collapse beyond its floor; or client errors traced to the new code with a failed real path.
   An arm with zero conversions while control converts is hard only after the declared mature
   exposure floor and expected-conversion floor are met and a failed conversion path corroborates
   it. A lone error or a thin zero-conversion sample is not a hard break.
4. **Check SOFT metrics.** Report a negative conversion difference only after each arm meets its
   predeclared minimum mature sample and `p < 0.01` under a sequentially valid test (or a correction
   covering all five looks and monitored comparisons). Below minimum, or without a valid test,
   record `not enough data`; without a significant negative difference, record `no rollback`.
   SOFT signals never authorize an automatic rollback, including a significant conversion difference.
   Do not promote an inconclusive soft result to HARD to bypass the sample or significance gate.

**DO mitigate a confirmed HARD break or SRM by setting the named switch/arm to 0% first**, then
verify real requests stop reaching it. Confirm tester overrides, cached assignments and code that
executes before flag evaluation. With no switch, or an observed failure still running at 0%, open a
revert PR and merge it at once through the normal queue, after its pinned-head checks, preserving
unrelated newer work. Run the existing deploy verification procedure for the revert.
**DO use Simon's standing rollback order for a PR one of our sessions actually merged or deployed**, even
while he sleeps, without another merge word or an orchestrator relay. Bind the original PR, session,
deployed SHA and confirmed watch evidence to the revert's pinned head under § Guarded rollback
authority. SOFT, unconfirmed and equally declining control signals authorize no write. A template,
PR-body label or agent-created authorization flag alone cannot grant a merge. This standing order
covers only the switch-off and necessary revert of that release, by the session that merged it or by the
Orchestrator; every other write
keeps its existing approval, and every observation stays read-only.
**DO verify switch-off/revert recovery and notify the owner with the evidence.** Send a morning
summary in Simon's timezone with each arm's exposures, mature denominators, conversions, errors,
allocation check, baseline/control deltas, sample threshold, test/p-value, confounder checks and the
rollback/recovery receipts. Summarize insufficient data as such, never as success.

DO use controlled canary analysis rather than a before/after-only alarm
([Google SRE, Canarying Releases](https://sre.google/workbook/canarying-releases/)).
[LaunchDarkly regression detection](https://launchdarkly.com/docs/home/releases/regression-detection)
supports concurrent-control comparisons, sequential testing and minimum samples;
[its rollback rules](https://launchdarkly.com/docs/home/releases/managing-guarded-rollouts) include SRM.
[Argo Rollouts analysis](https://argo-rollouts.readthedocs.io/en/stable/features/analysis/) also
separates Failed from Inconclusive and aborts failed canaries to zero weight.
The five checkpoints, `p < 0.01`, hard-break handling and insufficient-data verdict above are Simon's
policy, not a claim about LaunchDarkly defaults.

TEST: keep these policy fixtures in the watcher/checkpoint review; each uses valid, test-free reads
and scoped rollback authority. They test the instructions, not a live watcher's runtime.

| Fixture | Evidence | Expected decision |
|---|---|---|
| Equal control drop | Both arms fall from 10% to 5%, 1,000 mature exposures each; no arm-specific errors | no rollback: shared decline |
| New-arm hard 5xx | New 40/200 vs control 0/200 and same-hour baseline 0/200; declared floor 5 errors and 5 percentage points; provider/deploy checks clear | rollback: switch to 0% first |
| Under-minimum sample | New 0/9 vs control 3/9 conversions; declared minimum 100 per arm; no hard-path failure | not enough data |
| Confirmed SRM | Planned 50/50, observed 900/100 unique assignments; declared allocation test fails; telemetry verified complete | failure: invalidate comparisons and switch to 0% |

### Prod check after every production deploy

Simon's words, 2026-12-08: "smoke test prod ot ensure that nothing broke after it was deployed".

**DO run these four steps after any merge whose push deploys and after any explicit deploy command,
before reporting done.** "Merged" is not "live".
1. **Deploy run.** Resolve the deploy run for the exact merge commit sha from its check runs and wait
   for it to end. Expect `success` with the deploy jobs run. A green merge queue does not prove it:
   the run can fail, or skip every deploy job (the fix for a merge reported done while its deploy run
   skipped every deploy job).
   DO follow the newer run when the next merge cancelled yours, once `git merge-base --is-ancestor <your sha> <its sha>` exits 0.
   TEST: the report names the run that deployed your sha. Source: 2026-12-19, a deploy run cancelled by the next merge;
   [GitHub, concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).
2. **New build live.** Read a build id, version endpoint or changed asset from production. Expect it
   to match the merge commit or the changed file.
3. **Changed behaviour.** Run the PR's Deploy TLDR `Smoke:` line on production. Keep it read-only: no
   production write without Simon's per-write yes (`rules/connectors.md`), no paid call without a yes
   (`rules/spend-approval.md`), outside every shared vendor rate window (`references/testing-strategy.md`
   § Production source fidelity).
   The window covers page loads and the run before the change too: read `date -u` before each, and wait it out.
   TEST: each run names its UTC start. Source: 2026-12-23, a lesson from a payment fix.
   When the change launches or switches on a member-facing feature, the smoke also opens its entry
   point as a signed-in member on each landing screen (`references/user-journey-review.md`); a public
   endpoint answering is not that proof. A switch flipped after the deploy runs § Live request path
   after every switch flip.
4. **Verdict.** Report pass or fail with the evidence (run url, build id, smoke output). On a fail,
   report it with the PR's `Rollback:` line and diagnose per step 3 above.
   Record it, or the PR stays open: `python3 ~/.agents/bin/obligations.py product-smoke <PR> --result
   pass|fail --evidence "<what was read on production and what it showed>"`, run in the project's checkout.
   With several Smoke lines name the ones this reading covers (`--line 1 2`): the check closes when every line has a pass.
   The row stands on the machine that recorded the merge: a worker elsewhere reports what it read and saw, and its parent records it.
   A row exists for our own merged PRs, whoever pressed merge, and for merges he ordered; another author's own PR is theirs.
   The five-minute check reads each merged PR's deploy run and its Deploy TLDR `Smoke:` lines, and reports a
   failed deploy or smoke at once, a deploy with no result after 2 h, and a smoke not recorded after 36 h.
   The same row then runs the watch of § Guarded rollout, so a passing smoke alone no longer closes it.
   A production deploy that stopped half way, red or cancelled with no run after it, is a `deploy-failed-<sha>` row of its
   project's after-merge lead, whoever started it, until a later deploy succeeds. The config reads deploys and starts none.
5. **Real failure or a fault in our logging?** (Simon, 2026-12-24.) DO turn a harmful change off first
   (§ Guarded rollout), then answer this before naming a cause: read the failing person's own events
   around the error, a second signal the logging code does not write (the server's or provider's record,
   what the person did next), and the same error on people without the change. Report `real`, `logging
   fault` or `not known yet`, with what was read. A logging fault gets its fix and the change goes back on
   by its own rollout; a real one keeps the change off until the fix is seen working in production.
   TEST: no report of a switched-off change names a cause without one of the three words and two signals.
   `obligations.py product-smoke --result fail` refuses evidence without one of the three words.

**DO hand Simon only the step that needs a device or account only he has** (e.g. a real phone), after
running every mechanically checkable step, with that step's expected result.
TEST: a deploy hand-back cites the deploy run url and conclusion for the merge sha, the live build
evidence, and the smoke result (one per landing screen for a switch-on); a hand-back with only
"merged" or "queue green" fails.

The loop exists because the interesting failures only appear here: environment variables that are not
set, a runtime that differs from local, a build step that drops an asset, a permission that was never
granted. None of them can fail locally. If a loose end is left, say which one plainly rather than
reporting the deploy as done.

### Live request path after every switch flip

Simon's words, 2026-12-15: "the post deploy smoke and watch should be able to revert automatically if it reports a
regression".

**DO read the live request path within 10 minutes of every production switch, flag, arm or rollout
percentage change** (a Deploy TLDR switch step, an arm moved to 100%, a remote-config value), before
calling the feature live or telling anyone it is done. Read production read-only:
1. **Status codes.** Count each new or changed endpoint, server action or function the switched path
   calls, by status code, since the flip. Expect no 401, 403 or 5xx share above the same-length window
   before the flip; a new endpoint's baseline is zero.
2. **The feature's own records.** Count the rows, events or log lines the feature writes on success
   since the flip, from the writer traced under § Live-traffic cutover's `Smoke:` rule. Expect at
   least 1 once 20 requests reached the path, or name why none arrived.
3. **Verdict.** A new 401, 403 or 5xx, or zero records past 20 requests, is a FAIL: report it at once
   and start `/sk:work-investigate-and-fix`. A flip that was a Deploy TLDR step runs its `Rollback:`
   under § A merge word runs the Deploy TLDR, after the evidence/attribution checks in § Guarded
   rollout; the scoped rollback order there also authorizes switch-off, otherwise it waits for Simon's yes.
4. **Again.** Repeat steps 1-2 once at 30 minutes or 100 requests, whichever comes first; a
   percentage rollout repeats them at every step.
**DON'T rest a switch-on on the pre-flip prod check, a green deploy or a page that loads:** the flip
moves traffic onto a path no earlier check ran, for cohorts a local walk did not cover.
WHY: a rollout is judged by the switched traffic's error rate against a control, and a feature flag
is canaried like a binary ([Google SRE workbook, Canarying Releases](https://sre.google/workbook/canarying-releases/)).
TEST: every switch-on hand-back names, per new endpoint or action, its status-code counts with the
window and the feature's record count; a "live" or "done" with neither fails (the fix for a switched-on
feature whose new server action answered 403 to every call for about 20 minutes, found only when Simon
asked whether it was all done).


### Guarded rollback authority

Simon's words, 2026-12-15: "the [feature] pr i deployed for example causes a regression that you auto revert it".

DO run `bin/guarded_rollback.py` from the home-side watcher after its signed broker observation.
Simon's standing rollback order covers a confirmed HARD break or SRM on a PR the owning session
merged or deployed. It grants the named switch-off, then an exact revert when no switch exists or
the broken path still runs at zero; it grants no write on a soft, incomplete or shared signal.
The broker remains read-only. The separate rollback executor holds this narrowly scoped write path.

DO bind its home-owned `rollout_scope` to `repo`, `original_pr`, `original_merge_sha`, the owning
`session_id`, and `switch` (an explicit null records no switch). The signed broker result retains
that scope, `exposed_at`, the immutable query/template digest, aggregate rows and thresholds. The runtime validates
the signature and the source window (after exposure, ending at most 1 hour ago), then computes HARD/SRM itself. A watcher-written
`confirmed` boolean, PR body, branch name or copied approval is never proof or authority.
DO retain `rollout_scope.mitigation_mode=manual` while the operator hold or any source-validation gap
is open. This hold always prevents switch-off and revert authorization, even with complete metrics.
It holds the agent of § Guarded rollout too: the scope does not say whether an operator or a source gap set it, so
`product-hold` treats each signed manual observation of that merge as a hold and sends it to the Orchestrator.
A signed manual observation latches that veto for the same immutable rollout across later callbacks
and checkpoints. A later `auto` marker cannot release it. Use a new validated rollout scope; an
in-place release requires a native operator-proof path, which this runtime does not provide.

DO retain native execution proof with `decision_ledger.py hook` PostToolUse or
`guarded_rollback.py capture --file <native hook payload>`: the runtime re-reads the actual successful
native tool event, checks GitHub reports the original PR MERGED at the bound SHA, and checks every
later native hold, including Codex holds. An already-merged or already-queued retry proves nothing.
Existing signed pre-state receipts remain valid source evidence. Without one, the successful native
result must prove the transition; an empty output alone supplies no proof.
A command that only queued is insufficient until GitHub reports MERGED.
For a PR this session deployed after another session merged it, retain the native GitHub workflow
dispatch and its returned run URL. Signed scope `production_deployment` names its exact `workflow`
and `environment`; GitHub must show that dispatch completed at the bound SHA and a successful
deployment of that environment links to the same run. A lint run or push-triggered run is insufficient.
Unmerged previews and other deployment mechanisms lack this exact default-branch revert proof and
remain blocked until an equivalent immutable proof exists; an agent claim does not substitute for it.

DO measure HARD errors with `new_errors/new_requests`, `control_errors/control_requests` and
`baseline_errors/baseline_requests`; require both rate excesses and the error count floor recorded
in the home template's `thresholds.min_rate_excess` and `thresholds.min_errors`. For SRM, retain
`new_assignments`, `control_assignments`, `expected_new_fraction` and `srm_alpha` (at most 0.001),
with `thresholds.srm_min_samples` at least 200 and both expected counts at least 5; the runtime recomputes the allocation test. Every flat row asserts
`test_traffic_excluded`, `telemetry_complete`, `provider_outage` and `other_deploy` from its source.
Missing fields, a mismatched threshold or a confounder prevent automatic mitigation. Other HARD
metrics retain the evidence review in § Guarded rollout until their source-bound evaluator exists.
The nested checkpoint adapter recomputes three-arm SRM from `checkpoint.srm` counts and the home
template's `allocation`, `srm_min_samples` and `srm_alpha`. It requires matching day-zero arm totals,
no duplicate platform rows, executed test-traffic exclusions, no other config changes and the expected
switch percent unchanged throughout the source window. It ignores supplied `fails` or `p` booleans.
Nested counts lacking arm/build/baseline and confounder attribution do not prove a HARD break.
Every automatic SRM mitigation also requires source-derived `telemetry_complete=true`,
`provider_outage=false` and `other_deploy=false`; the allocation diagnosis alone grants no write.
Do not add SQL-literal status flags to satisfy this check. The overnight watch's three registered
checkpoint/switch/log templates currently lack these source checks, so they are diagnostic only.
Completing that evidence is a prerequisite for the first live validation; registration is inactive
while its PR remains unmerged and unexposed. Do not describe that watch as operational mitigation.

DO say that the script does not revert by itself yet: a failed watch is confirmed and reverted by an agent
(§ Guarded rollout). Read on the home machine on 24 Dec 2026, each of these alone blocks the script:
1. **Source checks.** No registered template derives `telemetry_complete`, `provider_outage` and `other_deploy`
   from its source, and no supported reader exists for `rollout-telemetry-coverage`, `rollout-config-coverage` and
   `rollout-audit-capture`, which the one checkpoint template requires.
2. **Error counts.** No registered template returns the `hard_errors` counts with `min_errors` and
   `min_rate_excess`. The six registered templates all belong to one feature; no other PR has one.
3. **Ownership.** Proven for each merge since `gh pr merge` success is read from the native transcript: exit code 0 and
   no output, since `gh` prints its merge line only to a terminal and `was already merged` always. The PostToolUse
   hook signs session, PR and head at the merge. Each machine keeps its own records and answers `product-hold`,
   with the holds typed there. DO merge with the one pinned command: another form leaves no record.
4. **Manual mode.** `mitigation_mode` stays `manual` while 1 is open, and the watch hands out its scope that way.
   A signed result with that scope also holds the agent for that PR.

DO use the newest relevant assessment for each template in the same rollout. Rank by source-window
end, then fetch time: re-reading an old failing window cannot revive it after a newer healthy window.
A newer malformed assessment is a conservative veto. Switch-state and offset-log detail templates
are observations, not complete health verdicts; they do not cancel the qualifying assessment alone.

DO declare additional source checks in the home primary template's `requires_companions` list.
The runtime joins signed broker receipts by immutable rollout scope and the exact source window,
ending at most 1 hour ago. The latest role verdict wins; a newer failed, partial or malformed read
vetoes older clear evidence. A signature or returned `read_complete` alone is insufficient: the
home template role and owning adapter must match a supported source predicate. Every mitigation
write rechecks the primary verdict and its required companions, including before publishing a revert.

DO use `rollout-deploy-history` only with `github-deploy-history`: require the home reader's complete
timeline, zero source gaps, zero other deployments and zero other code changes. Use
`rollout-provider-history` only with `provider-status-history`: require complete named-provider
incident and maintenance history, zero source gaps and zero overlapping incident/maintenance counts.
Its immutable `providers` inventory names unique allowed hosts and nonempty component/region IDs;
the observed expected/checked counts must equal that inventory. A green current status cannot clear
a historical window. Source readers remain bounded GETs through their verified read route, with
quiet-window and deadline checks; the shared GitHub runner refuses mutation arguments on a read route.

DO keep `rollout-telemetry-diagnostic`, `rollout-config-diagnostic` and `rollout-audit-diagnostic`
diagnostic only. They cannot satisfy required `rollout-telemetry-coverage`, `rollout-config-coverage`
or `rollout-audit-capture`; those unknown coverage predicates fail closed. Best-effort client events,
HTTP 204 ingestion responses, untagged aggregate gateway requests and positive log volume do not
establish arm request denominators, durable delivery, audit-warning capture or environment coverage.
Unknown provider region/components remain a source gap. The actual watch stays manual until these
sources and affected-path attribution exist and are validated; product instrumentation is separate work.

DO feed every signed scoped source receipt, including incomplete reads, back to `dispatch_result`.
A later companion re-evaluates the newest required primary assessment directly, so it needs no
orchestrator turn. A healthy primary supersedes older harm from the same metric template. Keep
different metric assessments separate; healthy assignment counts do not erase an attributed error spike.

DO set `switch` to an approved connector adapter, never arbitrary shell or SQL. The supplied
`supabase-flag` adapter uses `provider`, `route`, `table`, `key`, `value`, `field` and `zero_value`
(only 0 or false), on the resolved project's Supabase host. It checks one matching row, uses
`handling=strict,max-affected=1`, refuses redirects and respects the route's read-only, on-demand,
credential and quiet-window gates. An unavailable write route or unsupported adapter reports its
blocker; it never copies a key to a server or guesses a different write. Canonical boolean row keys
remain booleans. Retain a signed home zero time; do not PATCH an already-zero flag or reset that time
for cumulative pre-zero evidence. After zero, a fresh source window must start after that time and
prove both the zero state and the qualifying HARD break in the same row before a revert is eligible.
An allocation test from pre-zero exposure cannot prove a persisting post-zero failure.

DO create the revert in its own named worktree and verify its tree is exactly the original change
applied backwards to the current default branch, preserving newer unrelated work. Prove the entire
landed delta equals the original PR's full source delta first; a final rebase commit alone does not
prove a multi-commit PR's inverse. Verify the candidate tree before pushing or creating a PR. A conflict or
extra change fails that proof and preserves the worktree for recovery. Open the revert PR and run
its actual ship tier, current-head landing gate and required CI. If they are not ready, dispatch one
named subscription verifier for that exact head; it owns the remaining checks, merge and recovery.
DO hand the revert to the existing verifier. It checks that evidence, runs the ship workflow and
queues the pinned revert under the standing rollback authority; no --admin, auto-merge or waiver bypasses the ship workflow. Use the named write-capable GitHub login,
excluding ambient tokens, and check its identity before these operations. The separate executor
records a signed mitigation outcome and replies directly to the requesting worker; the verifier owns
the existing verification, merge and recovery workflow. Retain the morning
summary and recovery event.

Practice: [GitHub merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue)
and [PostgREST maximum affected rows](https://docs.postgrest.org/en/stable/references/api/preferences.html#max-affected).
TEST: `bin/guarded_rollback.test.py` proves confirmed HARD reaches the revert verifier; soft and
equal-control signals do nothing; changed heads, holds, fake ownership, extra revert changes and a
missing source proof decline. Fixtures touch no production service.
