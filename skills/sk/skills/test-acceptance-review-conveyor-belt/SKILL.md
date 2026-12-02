---
name: test-acceptance-review-conveyor-belt
description: Run Simon's user acceptance testing (UAT) as a conveyor belt over every finished item waiting on his validation (open PRs, previews, decisions) across sessions and machines. Before he sees item 1, every item has passed the full work and ship harness and the automated half of /sk:test-copilot, with its stack up. Per item he gets a TLDR card of at most 5 lines (what, goal, before/after), then only the human copilot steps, one per message. His criticisms are saved verbatim, never fixed mid-walk. When he finishes an item he moves straight to the next one while a background worker fixes the previous one, so he never waits. At the end of the row it loops back to re-check only the fixed criticisms until each item is accepted or held. Use for "set up my reviews", "conveyor belt of reviews", "review queue", "UAT session", "walk me through everything that's done", "I want to test all the finished things", or /sk:test-acceptance-review-conveyor-belt.
argument-hint: "[scope, e.g. 'pointsgpt' or 'all open PRs']"
---

# Acceptance review conveyor belt

Simon is the last validation step, so his time is the bottleneck. Every
item on the belt already carries the full AI effort. He reads a short brief, walks only the steps
that need a human, and gives feedback. Fixes run behind him.

The industry term is **user acceptance testing (UAT)**: the final validation by the intended user
before release, ending in sign-off ([TechTarget](https://www.techtarget.com/searchsoftwarequality/definition/user-acceptance-testing-UAT),
[Splunk](https://www.splunk.com/en_us/blog/learn/user-acceptance-testing-uat)). Name it once in the
first reply.

## What it reuses (and does not restate)

- `/sk:ship-full-detailed-workflow` sets the admission bar. `/sk:test-copilot` supplies the machine
  pass (its `/sk:test-automated-full-matrix`), the walk method and log watching.
- `references/human-pacing.md`: one action per message, with a progress count.
- `/sk:work-preview-on-phone` for a phone walk.
- `bin/machine_allocator.py place` for preparation and fix workers.
- `rules/living-plan.md` for the one durable record.
- `references/git-pr-deploy.md` § Stated merges for an accepted item.

## Step 1 · Build the queue

DO list every item finished by agents and waiting only on Simon's validation, across sessions and
machines:
- open PRs from the orchestrator's sessions (`/sk:meta-orchestrator-all-sessions-and-machines`);
- previews;
- pending decisions.

Record each one as a row in the session plan with these fields: item, link, machine, state
(`preparing | ready | walking | fixing | recheck | merged | held`) and a criticisms list.
TEST: every open PR in scope has a row or a named reason it is out.

## Step 2 · Prepare EVERY item before Simon sees item 1

DO bring each item to `ready` in parallel, one worker per item, placed with `machine_allocator.py place`:
1. `/sk:ship-full-detailed-workflow` passes at the item's tier: review, CI, screenshots and the
   Deploy TLDR.
2. The automated half of `/sk:test-copilot` is done:
   - build, tests and the automated matrix;
   - seeded states and the lead-up;
   - logs instrumented;
   - Claude's own browser or simulator pass;
   - the stack is up and identity-verified;
   - the preview window is open at the real entry.
3. The before/after screenshot pair is ready, along with the list of human-only steps (the inputs
   the change adds, and the judgement calls).

DON'T show item 1 while any item is still `preparing`. Exception: when preparation exceeds 30 minutes, start
with the ready items in queue order, and the rest join the belt as they turn `ready`.
TEST: Simon never waits on automation between items. The next item is `ready` before he finishes
the current one.

## Step 3 · Per item: brief, then the human steps only

1. **TLDR card, at most 5 lines:**
   - what it is, with its link;
   - the goal;
   - before → after, with the screenshot pair;
   - what Simon is judging.

   No background, no journey narration.
2. **Human copilot steps:** one action per message, following `references/human-pacing.md`. Claude
   drives everything except the new inputs and the judgement calls, which stay `/sk:test-copilot`'s
   rules.
TEST: the card has at most 5 lines, and no step message asks Simon to do something Claude could do.

## Step 4 · Feedback is saved, never fixed mid-walk

DO append each criticism verbatim to the item's row as Simon says it. Acknowledge it in one line and
keep walking. A blocker that stops the walk is the one exception: fix it there.
**The moment Simon finishes an item:** in the same reply, show the next item's TLDR card, and dispatch
the previous item's criticisms to a background fix worker on its own branch, placed with the
allocator. The fix re-runs `/sk:ship-full-detailed-workflow` at its tier and sets the row to
`recheck`.
TEST: zero idle time for Simon. No reply between items waits on a fix, a build or a gate.

## Step 5 · Loop until every item is merged

DO run re-check rounds over the `recheck` items in queue order. For each, show only its fixed
criticisms (before → after) and the steps that prove them, then ask for accept or more feedback. More
feedback repeats Step 4. Keep looping round after round.
- **Accepted:** state "Merging #N (title) now" and merge Claude's own PR at its bar
  (`references/git-pr-deploy.md` § Stated merges); the row becomes `merged`. Any other owner's PR
  waits on Simon's word in the same row.
- **Held:** Simon names the hold; the row is parked as `held` with his reason.

Simon, 2026-12-03: "it should just keep looping until I am done with the reviews and all are merged".
The belt ends only when every row is `merged` or `held`, or when Simon says stop.
TEST: the belt never ends with an item that is neither merged nor explicitly held.

## Durable record

Keep the queue, the states and every verbatim criticism in a `## Review belt` section of the
session's one plan (`rules/living-plan.md`), headed by `Current: <item> · next: <step>`, and
regenerate the dashboard after each transition. The per-message plan read brings the belt back every
turn, so a long session or a compaction does not lose it. A restart or handoff
(`/sk:work-handoff-prepare-and-pickup`) resumes at the current item.
TEST: after a compaction, the next reply names the current item and its next step.
