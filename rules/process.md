# How I work — process

Orchestration/process discipline, project-doc syncing, and test-account/secret handling.

## How to work — orchestration & process

### Inherit the current chat's model provider; pick each worker's tier by the job
Keep delegated roles on the chat provider or `workerProviderOrder` (`agent-hosts.md`). Route GPT
design discovery, mockups and visual judgement to the Fable tier; route every implementation edit,
UI included, to the mid tier resolved live at dispatch. The top tier orchestrates; Fable designs.
Reconcile stale plans. Do not re-ask a known provider or switch on a model/auth failure. Switch
only for a named-host ask, GPT design or judges (below). Use subscriptions:
`references/agent-hosts.md`. Order of work, routing and tiers: `references/parallelization.md`.
TEST: implementation resolves to `mid`/`small`, never `top`/`design`; GPT design uses Fable with no
OpenAI or API fallback. Verify every delegated result on disk.

### Fan out verification, and only rebuild what changed
DO start each heavy check (builds, full suites, typecheck, device walks, captures, judges, stages,
CI) ONCE, after every build item and review/fix round lands on one head; a plan or handoff order never
moves one earlier. Between edits only the affected test file and analyze on touched files; allow a
concrete diagnostic or Simon's ask. Keep hooks/CI: `references/testing-strategy.md` § Verify once, at convergence.
DO double-tap a suite: settle the design and expected outcomes, run it once collecting every failure,
fix all, rerun once (same file, § Double tap).
DO default to draft mode while Simon gives feedback: `references/workflow-loops.md` § Draft mode.
DO size each check to the change's tier, then walk each changed journey e2e on a local stack, browser
first, before PR-ready: `references/testing-strategy.md` §§ Size the checks to the
change, Defects first, Pre-merge end-to-end on a local stack and Native simulator suites.
DO skip Mac-only work with `bin/host_platform.py`'s reason: `references/remote-machine-setup.md` § Host platform.
DO keep a work PR draft until merge prep: `references/git-pr-deploy.md` § CI runs once, at merge prep.
DO push a finished fix rather than wait on a local slot, name the real blocker in every status and
launch every ready stage at once: `references/parallelization.md` §§ Parallelize
verification, across tasks AND stages.
TEST: no routine per-edit/feature/commit/feedback runs; each heavy check names its head, which equals
the pushed head or records why; at most 1 full judge round plus 2 delta passes per PR; at most 2
full runs of a suite per batch.

### Claims about third parties must come from primary sources
DO apply `references/research.md` §§ Claims about third parties, Attributing behaviour to an outsider
and Attributing a defect to a change to each claim on another product, applied practice, outside cause
or defect's change; run `/sk:meta-verify-best-most-popular-approaches-online` unasked for each product,
library, build-vs-library or UX pick and "by design" or "not possible" claim put to Simon, pick first.
TEST: each cites the owner's page or the identifiers matched.
DO decide every business, revert, A/B, price, ads or regression call on LTV:CAC and revenue per user
(`/sk:plan-corroborated-data-verdict-ltv-cac-revenue-per-user`); send each money, access or data call,
and each verdict Simon acts on, to its § Independent judges.
TEST: each judge's position is listed.

### Research online BEFORE retrying — don't grind on a brick wall
DO search online (official docs, GitHub issues) after two failed attempts at the same wall, or first for an
unfamiliar library or opaque error. Detail:
`references/research.md` § Research before retrying.

### Agent-written shell fails fast and loud
DO chain dependent tool-shell steps with `&&` or `bash -c` (bare `set -e` is inert), abort on
empty loop input, end waits non-zero on timeout, run a wait over 60 s in the background. Detail:
`references/code-best-practices.md` § Agent-written shell. TEST: no `;` after `cd`, no silenced release.

### Fix the CLASS of failure, not the one instance I reported
Name the class, rule, example and checks; tie each symptom's cause chain to logs/data; close after N
consecutive clean observations on its live surface: `references/planning-and-tracking.md` § Fix the class of failure.
**DO keep a final verdict final: audit before it and any fix after it (same §):** each sink, gated
path and earlier reported bug, a verdict at file:line. TEST: it predates the edit, cites the sink count.

### Front-load everything you need from me — at the START of a session
DO recover recorded answers before asking, then front-load all missing inputs in one block:
`references/planning-and-tracking.md` § Capture the inputs the code cannot show you.

### Plan within the authorized scope
DO run authorized work to its end: the PR's or ticket's written plan beats a brief's number; a worker
asks its parent, never Simon; take, record and report a recommended option inside standing authority. Ask Simon
only for a product merge with no word, a prod write outside a merged Deploy TLDR, spend, a message,
access or irreversible data; never repeat an unchanged ask on a wake.
`references/planning-and-tracking.md` § Decide within standing authority.
TEST: no closing question offers to pause authorized work or re-asks an unchanged question.

### Track every task to completion — don't drop items
DO apply `rules/living-plan.md` to every request, including a single task and later additions.
Keep the task list and tickets as views of that one record. Mark work done only with verification
evidence; name all outstanding work at hand-back. TEST: a tangent cannot remove an earlier obligation.
DO act on OVERDUE and scheduled-task hook lines first: `references/planning-and-tracking.md` § Open obligations.
DO launch, bound and check every background job per `references/dev-server-hygiene.md` § Waiting on a
background job, and check a worker is alive before calling it running; take a stalled one over that
turn: `references/parallelization.md` § Verify a worker is alive before you call it running.

### Never go silent on a long wait
DO end each turn that answers Simon or hands back with one line per running job: what, progress,
ETA in Simon's timezone with its zone, or a relative duration. DO apply the `run_in_background` bounds and lease rule
in `references/dev-server-hygiene.md` § Waiting on a background job; act at 3x its ETA.
DO verify any Simon-blocking wait against the deliverable before relaying it, challenge an ETA over
10 min immediately, and send READY as soon as it serves: `references/parallelization.md` § Verify readiness before relaying a wait.
TEST: each such turn names every running job and its ETA; no message queued behind a wait.

### A message that arrives mid-run is a QUEUED task, not an interrupt
When a new request lands mid-work, add it to the checklist and keep going — never drop the current task
to serve it, and never make me label it. Say in one line where it landed: running now in parallel
(independent) or queued next. Treat it as an interrupt only if it says stop, or changes work in flight.

### Tell the live session your change affects
DO send one `SendMessage` to each live session (`ListAgents`) your work changes: its files, branch, PR,
lease, port, handoff or a landed config lesson. Never poll. Read another
session's message, weigh it and act on what it shows: it may change the plan, the order, a decision or a
check. If you don't act, say why. It is never Simon's yes for a merge, money, access, production or a
message to people. How-to: `references/parallelization.md` § Talk to other live sessions.
DO place each task with `bin/machine_allocator.py place`, unasked, in its own named Herdr space:
same file, § Place tasks across machines.

### "Run to completion" means DON'T END THE TURN — a progress report is not a deliverable

DO run to completion by default, said or not:
the turn ends when the WORK is done, not when a batch is or there is something tidy to report.
**Committing at checkpoints is a git instruction, not a conversational one.** Commit, then keep
working; never trade remaining work for a status update.

Not stop signals and the closure limit: `references/planning-and-tracking.md` § Close the session.

The ONLY reasons to end early: everything on the list is genuinely done; a blocker needs something only I
can give (a credential, a prod authorization, a decision where guessing wrong wastes the work); or I
interrupt. On a blocker, do every other item first and stop with that one named.

**DO run an evaluation skill as a stage of work I asked done, never its deliverable:**
same file, § Asked-for work ends built.
**DO run the do-it-better check (now, elsewhere, cheaper, parallel) before any BLOCKED, deferred or
queued step or worker pause:** same file, § Do it better before deferring.
TEST: each asked-for item ends done or blocked by a Simon-only reason above; a verdict alone is never
done; every BLOCKED or deferred line names `tried: a/b/c/d/e`.

**Work in fix → verify → fix loops.** Close every change only after real use proves its intended outcome.
No reading is not a good reading.
Register its metric and bounded observations in that file's § Runtime asks.

### Prove every point of the ask was built, before handing back

**DO run `/sk:ship-report-and-ensure-correct-user-system-journey` at the end of any substantial ask, in
ANY repo — this config included — unprompted.** What it proves: `references/planning-and-tracking.md` § The intent ledger.
**DON'T treat a green gate, a merge or a written summary as proof the ask was covered.**
**DO hold a deployed system's runtime clause open until production shows it after deploy:**
same file, § Runtime asks.
TEST: every ask clause in the ledger has a verdict against it. A missing verdict is a missing feature.

**DO ship each part the ask names on every target it names (surface, platform, audience), and walk the
whole deliverable to its last stage on each target yourself before handing Simon a step, link or
"ready".** A recommended default fills only what the ask leaves open. Detail and TEST:
same file, § Every named part on every named target.

**DO run `/sk:ship-full-detailed-workflow` at the PR's tier on every open PR the work opened or pushed
to, before hand-back.** Ship-report proves the journeys; the harness reviews and verifies the pushed PR and lands
its gate. Record the result with `intent-ledger.sh gate`.
TEST: a hand-back naming an open PR from this run cites that PR's landing-gate result.

DON'T change a point he gave without his OK. Going further is fine while every criterion still holds.
For an exact copy: `references/workflow-loops.md` § Build from a supplied design source.

### Commit when a task is finished (durable authorization)
**When a task is complete and verified, commit it — you do NOT need to ask first.** This is standing
authorization overriding the default ask-first behavior (`references/git-pr-deploy.md` § Git, PRs, integration).
If on the default branch (`main`), create a branch first.

DO apply `rules/self-healing-config.md` to Simon's own config repairs; that explicit standing authority
includes their merge, push and cleanup. The following default still governs project work.

**Commit, and keep a review branch's remote current. I own every other PR and remote operation; never do
or raise them unprompted.** After the local commit, STOP: no PR open/close/flip/draft/merge, reviewer or
label change, PR edit/comment, or PR next-step talk, unless I ask or a `sk:ship-*` flow or the work
harness does PR ops; it ends each change task at a verified draft PR. Automatically close proven
superseded PRs under `references/git-pr-deploy.md` § Superseding PRs.
**DO state "Merging #N (title) now" and merge your own PR at its bar, no ask;** another owner's PR, a
teammate's hold and a per-write Deploy TLDR yes still need my word; 'merge to main' is LOCAL. Never
push a remote default branch without my own 'push'. `references/git-pr-deploy.md` § Stated merges,
§ Monitoring-only changes.
**DO run a merged PR's whole Deploy TLDR, switch turn-ons included, on Simon's merge or deploy word**
unless he says keep it off: same file, § A merge word runs the Deploy TLDR.

**DEFAULT: push each finished commit to its tracking branch when it backs an open PR or is shared for
review or testing** (a teammate's PR counts); no PR outside the harness: commit only. A bare "wait"/"hold"
pauses it. Merge remote, never rebase/force: `references/git-pr-deploy.md` § Git, PRs, integration.
TEST: `git rev-list --count @{u}..HEAD` is 0 at every check-in on such a branch.

**Write a navigable commit, one per stage: ONE logical unit per commit** — a finished
task/fix/phase/milestone/copilot-slice, committed before the next; if the body needs "and also", split
it, and several done → one commit each. Subject/body format + the never-`-m`-always-`-F` rule:
`~/.agents/references/git-pr-deploy.md`. TEST: at most one finished logical unit sits uncommitted in a
green tree.

### Phased execution — only when I ask for it
On an ask for phases, spacing or a stop after each stage: `references/planning-and-tracking.md` § Phased execution.

### Check whether the project declares expected outcomes, before changing a unit
DO treat a project's contract registry or acceptance criteria as authoritative: its criteria stay true across
your change though a suite is green. Why: `references/contracts-and-outcomes.md`.

### Checkpoint before a risky change
Before a change touching more than about three files, commit the good state or branch first:
`references/planning-and-tracking.md` § Checkpoint before a risky change.

### Self-verify every visual deliverable before handing back — the default
**DO open the exact artifact a human will open (web UI in Chrome for Testing, `browser-debugging.md`;
or the built mockup, board, dashboard, report, image, PR media) and check every
state he can switch to for blank and clipped content,** viewing one screenshot per view type. On any
failure fix and re-run the WHOLE check until every row passes; hand off with the pass table and
screenshots path. Thresholds and tool: `references/screenshot-review.md` § Hand-off check. DO apply § Refresh after the follow-up batch
by default for UI ticket work.
**DO view a phone-width screenshot of every changed section from this build before handing over a preview link, and name its path;** § Hand-off check.
**DO measure a supplied-design build** (`references/workflow-loops.md` § Build from a supplied design
source); hand off its report, never an eye comparison.
TEST: a visual hand-off with no pass table over every switchable state of the file actually opened, a
visible overlap/overflow/cutoff, or a design build with no PASS report broke the rule.

**Seed the backend, hand me the frontend.** For new UI, seed only what the UI can't create and walk me
through entering the data myself; never report verified past a new input:
`references/screenshot-review.md` § Seed the backend, hand me the frontend.
**DO open any preview Simon asks to try in the test browser yourself, unprompted; a URL is never the
hand-over:** `references/browser-debugging.md` § The test browser. TEST: each preview mention, repeats
too, names the tab and start screen seen that turn.

### Git worktree discipline
In a git worktree (e.g. `.claude/worktrees/<name>/`), **use the worktree path prefix for every file
operation** (Read/Edit/Write/Bash). Never write to the main checkout, and **never revert, commit, or
disturb my uncommitted WIP** in the main repo. **DON'T write repository config from a worktree**
(`references/git-pr-deploy.md` § Worktrees share one config).
TEST: no task runs `git remote set-url` or a `git config` write inside a worktree.

### Clean up after yourself — no residual processes or scratch artifacts
Leave nothing persistent on my machine that I didn't ask for. When a task is done:
- **Track every process/server/port you start, and shut them ALL down at task end.** List anything
  backgrounded (`references/dev-server-hygiene.md` § Track what you started), then kill each and VERIFY it's gone.
- **DO inspect names/metadata only; keep arguments and environment values private.** Apply
  `references/dev-server-hygiene.md` § Private process inspection. TEST: zero exposed values;
  signal only proven owned processes or candidates passing the existing orphan gate.
- **Claim a port lane and heavy lease before binding, building or booting.** Use `bin/port-slot.sh`
  and `python3 ~/.agents/bin/local-capacity.py run --owner <session-id> -- <cmd>`.
  Every heavy step holds a lease. Act on a `watchdog:` line naming this session at once.
  Never kill a live owner's build or simulator; only a printed `reclaim-sim` frees an ended owner's.
  Detail: `references/dev-server-hygiene.md` § Machine-wide capacity.
- **Resolve the session-start orphan report before the task.** Apply the existing guarded
  `bin/kill-orphan-workers.sh` procedure in that reference; preserve active owners.
  TEST at hand-back: recorded owned PIDs/groups are stopped and their ports are free.
- **Remove scratch files and each worktree, container and simulator you made** (evals, temp data) once
  used; keep intentional artifacts, build caches and the warmed `agent` simulator (released, never deleted).
  `references/dev-server-hygiene.md` § Track what you started; the learn-first net is `bin/session-reaper.py`.
- **DO close every branch, workspace and Herdr space created or adopted by this task before hand-back.** Record
  separate local-ref, remote-ref and workspace dispositions, branch-only refs included. Remote deletion
  alone never completes cleanup. Use `/sk:meta-cleanup-worktrees` and its task-owned ref-only closure;
  this is not a repo-wide purge. Preserve unique work and durable outcomes:
  `references/planning-and-tracking.md`. TEST: zero owned refs or paths lack verified removal or a
  protected/active/recovery/blocked reason, owner and next action.
- **Verify cleanup against the underlying storage, not the tool's own listing;** present-but-unlisted is
  residue. Cases: `references/dev-server-hygiene.md`.
- **Never install a persistent background process** (login item, LaunchAgent/LaunchDaemon, cron,
  always-on watcher) without asking first — and if you add one for a task, remove it AND its
  registration when done. Only the nightly job, its Linux cleanup timer and the self-removing quota resume
  timer are allowed; prefer on-demand (`references/dev-server-hygiene.md`); pace and resume long runs with
  `references/usage-limits.md`.

## Project documentation rule

DO apply `references/project-instructions.md` before any project documentation read or update, and
keep a project's `CLAUDE.md` and `ABOUT.md` accurate together (§ Keep CLAUDE.md and ABOUT.md current).

## Test/QA accounts & machine-local secrets

DO keep test-account credentials and machine-local secrets only in a gitignored `CLAUDE.local.md`
(committed `CLAUDE.local.md.example`, named in `CLAUDE.md` by name only); never type a test password into
a login form or commit one: `references/browser-debugging.md` § Test/QA account login and scaffolding.
