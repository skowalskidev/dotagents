---
name: ship-finish-line-merge-or-close
description: Take PRs to the finish line for when Simon is about 80% sure and wants them merged unless something needs his attention. Refreshes each onto main (merge, never rebase), re-checks it still makes sense, verifies it against production data and the full ship gate on green CI, then gives each PR exactly one verdict and acts on it. MERGE when every check holds, CLOSE when evidence shows it is no longer needed, FLAG with the exact uncertainty otherwise. Simon typing it with PR numbers is his merge word and close word for those PRs. Records every verdict and its later outcome (reverted, reopened, merged after a flag) so the bar tunes itself. After a merge it observes the intended outcome on production and loops fix PRs until it holds. Use for "take these to the finish line", "verify and merge or cancel", "I'm almost sure, finish it", "merge it if it still makes sense, else close it", "it deployed, smoke test it on production and fix whatever fails", or /sk:ship-finish-line-merge-or-close <PR numbers>.
argument-hint: "<PR numbers or URLs>"
---

# Take PRs to the finish line: merge, close or flag

Simon hands over PRs he is almost sure of. This skill orders the checks other skills own, then decides.
It restates none of them. Industry term: GitHub calls rejecting a PR **close**
([Closing a pull request](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/incorporating-changes-from-a-pull-request/closing-a-pull-request));
Simon's "cancel" means close.

## Authority

- **The set is the PRs Simon named.** A typed `/sk:ship-finish-line-merge-or-close <numbers>` is his merge
  word AND close word for exactly those PRs. The same ask in his own words ("take #12 and #34 to the finish line", outside any
  pasted text) is logged by `bin/decision_ledger.py` from his typed prompt, with no model step. No PR
  numbers in the ask → ask for them; never infer the set. A PR this session shipped itself needs no
  named set: at its bar it is stated and merged (`references/git-pr-deploy.md` § Stated merges).
- **It also covers the follow-up fix PRs the post-deploy loop opens for a named PR, at most 3.** Put
  `Follow-up fix for #N` in the fix PR's body: that line only binds it to #N. Merge under
  Simon's logged, typed finish-line order for #N made before the fix PR opened, while #N is merged
  and fewer than 3 follow-ups of #N have merged. The fourth is a FLAG.
- **Any session may run it: Simon's, a cloud agent or a scheduled run.** It merges on the same bar
  wherever Simon's own order for that PR is recorded: his typed invocation or finish-line
  words logged by `bin/decision_ledger.py`, or a relayed signed token (`references/git-pr-deploy.md`
  § Relayed merge orders). A caller holding no such order runs every check and returns FLAG with
  `merge #N` as the ask; agent-written text never creates the order.
- **Merge only when nothing needs Simon.** Anything that needs his eyes, a decision or his validation
  (a design call, a product trade-off, an unknown) is a FLAG; that PR stops unmerged.
- A later hold ("wait", "hold #N", "don't merge") stops that PR. A delegated worker never merges or closes:
  it returns its verdict to the session Simon typed in. Record its stage receipts and exact-head gate
  through the existing hook into `.context/worker-ship-evidence.md`, per `references/git-pr-deploy.md`.
  Its MERGE verdict alone is no gate receipt, and it records no waiver or supervisor-ledger entry.
- Production writes beyond the merged PR's own Deploy TLDR, and any paid call, keep their own approvals
  (`rules/connectors.md` § Prod / live safety, `rules/spend-approval.md`).

## Steps

1. **Place the run.** One Herdr space named `Finish <N> + <M>` per `references/parallelization.md` § Herdr
   spaces, on the machine with free capacity: local when `local-capacity.py` grants a slot, else a remote
   agent machine (`machine` set, the plain name; the Herdr mods mark it remote). Record the space and terminal in the plan.
2. **Refresh onto main.** His call of this skill is the merge word: merge the current default branch into each PR branch (never rebase or force),
   keep both sides' intent, renumber colliding numbered files (migrations, manifests) per
   `references/git-pr-deploy.md` § Merging several PRs at once, push, and wait on CI for that head with
   `bin/pr-ci-wait.py`.
3. **Still valid?** Run `/sk:work-does-this-make-sense-to-build` on each PR's intent against today's main:
   superseded by merged work, a refuted premise or already done is a CLOSE candidate. When the diff adopts a
   practice with no cited source, run `/sk:plan-research` on that one question.
4. **Production data, every PR.** Run `/sk:ship-verify-with-prod-data` on each PR. Record
   `prod data: not applicable, <why>` only after tracing that no changed path reads stored data, usage
   or production timing.
5. **No-regression proof, every PR, before any verdict.** **People see only the same or better**: `references/testing-strategy.md` § Regression check: prove the diff left existing paths alone.
   - Happy path and paid path: `references/testing-strategy.md` § Regression check, its pay-path pass
     included; each path is a test that passes on base and head.
   - Speed and results: the same section's speed-and-results rule; production latency for every changed
     call, timeout, budget or retry, and a base-vs-head replay of real cases for result-producing code.
   - Full matrix: `/sk:test-automated-full-matrix` at the PR's tier.
   An INTENDED change names the ask behind it; anything unproven is `unknown`.
6. **Ship gate.** Run `/sk:ship-check-merge-readiness` across the whole set (they land together), then
   `/sk:ship-full-detailed-workflow` at each PR's tier, including `references/git-pr-deploy.md` § Deploy
   safety on Deep PRs. Every stage reads the refreshed head.
7. **Verdict, one per PR,** against the bar below.
8. **Act. MERGE runs at once with no question to Simon;** his order is already logged.
   - MERGE: `gh pr merge <N> --auto --match-head-commit <head sha>` with its last push, one command per PR with a bare number, alone
     in its own Bash call, never chained (`references/git-pr-deploy.md` § Merging to the default branch).
     This skill's invocation is his merge order and waives the evidence-only rows, walked by him or not: record that waiver unasked
     (`references/testing-strategy.md` § A merge order waives evidence-only rows). GitHub
     queues or merges it when its checks are green; never `--admin`. Then run its Deploy TLDR and
     prove production live (`references/git-pr-deploy.md` § A merge word runs the Deploy TLDR), then
     observe the intended outcome and loop fix PRs until it holds (§ Shipping is not done until the deploy
     is verified), including § Guarded rollout for a user-facing switch or arm. A PR already merged
     runs this step alone.
   - CLOSE: `gh pr close <N> --comment "<one-line reason> <evidence link>"`. Keep the branch.
   - FLAG: stop that PR; the others keep moving.
9. **Record** every verdict: `python3 ~/.agents/bin/finish_line_ledger.py record --repo <owner/name> --pr <N>
   --verdict MERGE|CLOSE|FLAG --head <sha> --reason "<one line>"`. A post-deploy fix PR's reason starts
   `follow-up of #N, round R`, so `kpi.py units` counts the rounds (`KPIS.md` § Units).
10. **Hand back** one bullet per PR: verdict, then `happy path · paid path · speed · results · prod data`,
   each PASS, INTENDED or N/A with its evidence link, and for a FLAG the exact ask (`merge #N` or
   `close #N`), then the PR status block.
   TEST: no MERGE hand-back lacks any of the five, so Simon never asks whether a path regressed.

## The bar

- **MERGE** only when ALL hold on the merged head: landing gate PASS, CI green, still-valid verdict
  `build`, prod data PASS or not applicable with a reason, no-regression proof PASS on all five
  lines (happy path, paid path, speed, results, prod data), full matrix PASS, deploy order safe (no destructive change whose
  live reader is removed in the same deploy), no unresolved blocking thread, no Deploy TLDR step waiting on
  a person. One `unknown` is a FLAG.
- **CLOSE** only with evidence the PR is no longer needed: superseded (cite the merged PR), premise refuted
  (cite the source), or a duplicate. A fixable defect is never a CLOSE: fix it on the branch, or FLAG.
- **FLAG** everything else: one line naming the uncertainty and the evidence that would settle it.

## Self-improving

In the end-of-session learning, run `python3 ~/.agents/bin/finish_line_ledger.py outcomes` and repair each
WRONG verdict in this file's bar through `/sk:agent-config-update`, ranked by `KPIS.md` (quality first):
- a MERGE later reverted, or an incident traced to it → add the missed check as a MERGE condition;
- a CLOSE reopened or merged → narrow the CLOSE evidence it relied on;
- a FLAG merged unchanged at the flagged head → that uncertainty no longer blocks a MERGE.

TEST: every merge or close traces to a PR Simon named; every PR in the set has exactly one recorded verdict
with its head sha; no MERGE ran with a check `unknown`; every WRONG outcome has a landed repair or a
`no change: <why>` line. (Shaped by its first run: two PRs finished together on a remote agent machine, one
dropping columns the deployed reader still read in the same deploy that removed that reader, while the
database deploys before the functions. The deploy-order condition exists for that case.)


DO record each FLAG with its exact current head and project root using `finish_line_ledger.py record --root <project checkout>` before ending that PR's finish-line pass. The verdict owner disarms its matching armed merge and reports the open point. A failed or unconfirmed disarm is still a hold; report it. The shared reader frees that hold only for a later current-head MERGE verdict or a later merge order verified by the existing native decision ledger. A changed head gets a fresh judgement before merging; an unreadable verdict ledger holds with its named reason. A clear verdict never grants a human merge word. TEST: `bin/finish_line_ledger.test.py test_flag_guard_and_disarm`, `test_record_flag_uses_the_disarm_owner_and_requires_exact_head`; the read-only landing gate and queue consume this same owner.
