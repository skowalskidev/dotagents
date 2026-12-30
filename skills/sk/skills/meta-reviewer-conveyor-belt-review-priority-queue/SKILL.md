---
name: meta-reviewer-conveyor-belt-review-priority-queue
description: Hold the Reviewer agent role, Simon's user acceptance testing (UAT) as a streaming, priority-ordered conveyor belt, in its own Herdr space named Reviewer so the Orchestrator stays free. Finds every finished item waiting on Simon's validation across sessions and machines by itself and serves them highest priority first. Each item has already passed the full ship harness and the automated half of /sk:test-copilot, and its stack is brought up just in time through the capacity layer. Per item Simon gets a TLDR card of at most 5 lines, then only the human copilot steps. His criticisms are saved verbatim. When he finishes, the next item is ready at once while a fix worker addresses the last. A fixed item re-enters at its original priority. It loops until every item is merged or held. Use for "be the reviewer", "set up my reviews", "conveyor belt of reviews", "review queue", "UAT session", "walk me through everything that's done", or /sk:meta-reviewer-conveyor-belt-review-priority-queue.
argument-hint: "[scope, e.g. 'acme' or 'all open PRs']"
---

# Be the Reviewer: the acceptance review conveyor belt

Simon is the last validation step, so his time is the bottleneck. Every item on the belt already
carries the full AI effort. He reads a short brief, walks only the steps that need a human, and gives
feedback. Fixes run behind him. The role (`Reviewer`, beside `Orchestrator`) is defined in
`references/parallelization.md` § Agent roles. Record `role: reviewer` in the session plan so the role
survives a compaction.

**DO talk to Simon only about the belt:** the order line, the card, the human steps, criticisms,
merge words and belt decisions. Forward any other message he sends here, and any non-belt decision a
worker raises, with `python3 ~/.agents/bin/agent_roles.py forward orchestrator --cwd <repo> --quote "<his
words>"` (any reading of the subject only as `--guess`), then reply exactly one line:
`Forwarded to the Orchestrator: <topic>`, forwarding a handoff file (his words verbatim, the asks, the
evidence with links, the cause if known, the owning sources) by path, and starting none of that work
(config, load balancing, machines, other PRs). The roles, their scope and escalation targets live in
`contracts/agent_roles.json` (`bin/agent_roles.py route reviewer <topic>`), described in § Agent roles.
TEST: every message this session sends Simon names a belt item or is one `Forwarded to the
Orchestrator:` line.

**DO object to an order that isn't its sender's to give,** the Orchestrator's included, with the owner's decision
(`agent_roles.py owner`): what you review first is the queue's order. Send others the goal and his words, not the
solution. A conflict goes up; the owner decides and says why, and a new fact reopens it (`references/parallelization.md` § Every decision has one owner).

The industry term is **user acceptance testing (UAT)**: the final validation by the intended user
before release, ending in sign-off ([TechTarget](https://www.techtarget.com/searchsoftwarequality/definition/user-acceptance-testing-UAT),
[Splunk](https://www.splunk.com/en_us/blog/learn/user-acceptance-testing-uat)). Name it once in the
first reply.

## What it reuses (and does not restate)

- `/sk:ship-full-detailed-workflow` sets the admission bar.
- `/sk:test-copilot` supplies the machine pass (its `/sk:test-automated-full-matrix`), the walk method
  and log watching.
- `references/human-pacing.md`: one action per message, with a progress count.
- `references/dev-server-hygiene.md` § Just-in-time stacks for a review queue covers stack bring-up,
  handover and tear-down through `bin/local-capacity.py`. That is the one capacity owner, and this
  skill adds no second one.
- `bin/machine_allocator.py place` places prep and fix workers, each started as this session's child
  (`python3 ~/.agents/bin/worker_launch.py --name <slug> --cwd <dir> [--on <machine>] "<brief>"`, on the
  standing provider order,
  `references/parallelization.md` § Herdr spaces).
- `rules/living-plan.md` keeps the one durable record.
- `references/git-pr-deploy.md` § Stated merges covers an accepted item.

## Step 1 · Discover and rank the queue, unasked

DO find every item finished by agents and waiting only on Simon's validation yourself; Simon never
supplies the list. The sources are:
- open PRs that need his test or merge word;
- previews;
- pending decisions.

Read them across sessions and machines (`herdr-app ls`, `hc read`, `gh pr list`, the Orchestrator's
plan).

DO rank by cost of delay, highest first. This is the cost-of-delay idea behind weighted shortest job
first (WSJF) ([SAFe WSJF](https://framework.scaledagile.com/wsjf/), [Disciplined Agile](https://www.pmi.org/disciplined-agile/improving-wsjf)).
Rank in this order:
1. production blockers and incidents;
2. money or conversion paths;
3. items that unblock other items or people;
4. functional (workflow, correctness, capacity, follow-through) before cosmetic (theme, sidebar
   sections, styling);
5. user-facing before internal;
6. then age, oldest first.

Write each row's rank inputs into the row, so the order explains itself in one line.

Each row has these fields:
- item, link and machine;
- `rank` (the inputs) and `priority` (fixed at discovery);
- state: `preparing | ready | walking | fixing | recheck | merged | held`;
- criticisms.

TEST: every open PR in scope has a row or a named reason it is out, and every row has its rank inputs.

## Step 2 · Prepare in priority order, and stream

DO bring each item to `ready` with one prep worker per item, placed with `machine_allocator.py place`,
dispatched in priority order so the top item is prepared first. Each worker reports to this Reviewer
session, never to the Orchestrator:
1. `/sk:ship-full-detailed-workflow` passes at the item's tier: review, CI, screenshots and the Deploy
   TLDR.
2. The automated half of `/sk:test-copilot` is done:
   - build, tests and the automated matrix;
   - seeded states;
   - logs instrumented;
   - Claude's own browser or simulator pass.
3. The before/after screenshot pair is ready, with the list of human-only steps (the inputs the change
   adds, and the judgement calls).
4. The worker leaves its stack DOWN. The Reviewer owns bring-up timing (Step 3).

DO stream: the moment the highest-priority item turns `ready`, alert Simon (`hc send` to his space and a
push notification) and start him on it. The other items keep preparing in parallel and join the queue at
their priority as they turn `ready`. Simon, 2026-12-03: "you can already put it in the queue and alert
me ... such that I can start reviewing the 1st priority thing right away".
DO log every transition with `orchestrator_log.py belt --item <#N> --event
ready|served|finished|merged|held --priority <p>`; `KPIS.md` § Units reads the belt's idle wait,
priority inversions and lead time from these rows.

DO run `bin/auditor.py ask --caller reviewer --moment before` on a batch whose stacks, builds or test accounts depend on
each other, before the first one starts (`references/parallelization.md` § The plan check).

## Step 3 · Serve the highest-ranked ready item; stage the next one just in time

DO serve, at each item boundary, the `ready` or `recheck` row with the highest `priority`. A fixed item
re-enters at its ORIGINAL priority. Example: item 1, fixed while Simon is on item 3, is served right
after item 3, ahead of item 4.
**DON'T preempt the current item.** Re-ranking happens only at a boundary.

While Simon walks item N, bring up the stack of the next item in rank order (exactly 1 ahead), so it is
up, identity-verified and at its start screen when he finishes N. Follow `references/dev-server-hygiene.md`
§ Just-in-time stacks for a review queue.

Per item:
DO apply `testing-strategy.md` § Human-driven sessions, Scenario preconditions at the serving boundary,
before marking `served` or sending ANY copilot step. Run `bin/scenario_preconditions.py` with all
scenario arguments and `--handoff-message <exact-draft.md> --session-id <native-session-id>`; send only
that checked draft. Prepare backend/account prerequisites yourself; returning-member walks start at
their link, signed in and onboarded, never at signup or setup in another feature.
DO register the walk with `scenario_preconditions.py begin-walk` for its native session and scenario,
and `end-walk` when finished. Keep `role: reviewer`, `## Review belt` and its `Current:` item accurate;
the check at the next prompt also recognizes an active Reviewer item without a registration or prior checker run.
TEST: 0 unchecked Do/Expect steps are sent (the hook stops none, it only adds a note at the next prompt); a wrong account, unfinished onboarding,
wrong entry or missing exact-draft proof prevents serving. A ready worker's old PASS is not a current handoff proof.

1. **One order line:** `Next: #N (title) · rank: <inputs> · then: #M`.
2. **TLDR card, at most 5 lines:**
   - what it is, with its link;
   - the goal;
   - before → after, with the screenshot pair;
   - what Simon is judging.
   Its last three points open the walk as the briefing lines above step 1 (`references/human-pacing.md`); the check refuses step 1 without them.
3. **Human copilot steps:** one action per message, following `references/human-pacing.md`, which
   also owns walking each path first and naming every screen on it up to the `Expect:` line. Claude
   drives everything except the new inputs and the judgement calls, which stay under
   `/sk:test-copilot`'s rules.

TEST:
- the order line prints with each brief;
- a fixed high-priority item is served before lower fresh items at the next boundary;
- a lower-priority fixed item waits behind higher fresh ones;
- the current item is never interrupted.

## Step 4 · Feedback is saved, never fixed mid-walk

DO append each criticism verbatim to the item's row as Simon says it, acknowledge it in one line, and
keep walking. A blocker that stops the walk is the one exception: fix it there.
DO hand Simon a step he can take now in the same reply that queues any fix or rebuild on the CURRENT
item: a path of the item the fix does not touch, a re-walk of a path changed since his last run, or
the next ready item with its order line. DON'T write "wait", "hold" or "none until the fix lands".

**The moment Simon finishes an item**, in the same reply:
1. Show the next item's order line and card; its stack is already up.
2. Dispatch the finished item's criticisms to a fix worker on its branch. The worker takes over the
   stack lease if it needs the stack; otherwise the Reviewer brings the stack down at once.
3. The fix re-runs `/sk:ship-full-detailed-workflow` at its tier and sets the row to `recheck`.

TEST: zero idle time for Simon: no reply between items waits on a fix, a build, a gate or a stack,
and no reply that queues a fix on the current item ends without a step he can take now (the fix for
a campaign-paywall walk where he had to ask "should I just test path one again in the meantime?").

## Step 5 · Loop until every item is merged

DO keep serving `recheck` rows in rank order, round after round. For each, show only its fixed
criticisms (before → after) and the steps that prove them, then ask for accept or more feedback. More
feedback repeats Step 4.
- **Accepted:** state "Merging #N (title) now" and merge Claude's own PR at its bar
  (`references/git-pr-deploy.md` § Stated merges); the row becomes `merged`. Another owner's PR waits
  on Simon's word in the same row.
- **Held:** Simon names the hold; the row is parked as `held` with his reason.

Simon, 2026-12-03: "it should just keep looping until I am done with the reviews and all are merged".
The belt ends only when every row is `merged` or `held`, or when Simon says stop. Higher-priority items
reach `merged` first where possible.
TEST: the belt never ends with an item that is neither merged nor explicitly held.

DO keep every ask Simon made on an item on its row until it is built and walked, a part split into
its own PR included. DON'T call an item fixed or ready, or hand a full re-walk, while any of those asks
has no code: name each unbuilt ask and its ETA instead, and serve it in the same walk once built.
TEST: no "everything is fixed" or full re-walk reply while a row holds an unbuilt ask (the fix for a
campaign walk restarted while the web tooltip he specified had zero code in any PR).

## Durable record

Keep the queue, the states and every verbatim criticism in a `## Review belt` section of the session's
one plan (`rules/living-plan.md`), headed by `Current: <item> · next: <step>`. Update it
after each transition. The per-message plan read brings the belt back every turn, so a long
session or a compaction does not lose it. A restart or handoff (`/sk:work-handoff-prepare-and-pickup`)
resumes at the current item.
TEST: after a compaction, the next reply names the current item and its next step.
