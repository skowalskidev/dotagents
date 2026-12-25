# Contracts — state what a unit produces, and check it

Reference catalog entry — load on demand.

**The failure this prevents:** a unit is edited, the whole suite passes, and the thing the unit exists
to produce is destroyed. It happens when tests assert that a collaborator was *called* rather than
that the output is *right* — the collaborator is mocked, so nothing ever looks at what was built.
`expect(mock).toHaveBeenCalled()` proves a call happened. It does not test the unit.

This is the specific way parallel agent sessions break a pipeline. Each one reads the code, sees no
statement of what the stage must produce, changes it plausibly, and gets a green suite.

## What to do

- **At task start, find out whether the project declares outcomes** — a contract registry, acceptance
  criteria, a coverage test that fails when a criterion is untested. If one exists, it is authoritative:
  read the contract for any unit before changing it, and keep every criterion true. If changing what a
  unit produces is the actual intent, change the contract in the same commit and say so.
- **Write the contract before the code** for anything new: what it produces, then the criteria that
  must hold, then a test named after each criterion, then the implementation.
- **Assert the artifact, not the interaction.** Check the thing that was produced.
- **Make coverage mechanical.** A test that fails when a criterion has no test is what keeps this
  alive; a convention alone decays. Pin the debt list at zero so a new unit must arrive with its
  contract rather than a promise to add one later.
- **Apply to the config and every product or PR built with it**, including frontends and pure logic.
  Every new behaviour has criteria, tests, isolated telemetry and an armed real-use check before merge.
  Record justified N/A only for a behaviour the change does not introduce; missing evidence fails the gate.

**Reference implementation:** a personal project's `lib/contracts/unit-contracts.ts` with
`contract-coverage.test.ts`, and its `/new-unit` and `/cover-unit` skills for creating and retrofitting.
Read those before building anything similar elsewhere.

## Evidence from plan through real use

Simon's words, 2026-12-16: "Such that things are working as they were initially like as their acceptance criteria in the
beginning required them to work."

DO record criteria before the first implementation commit, with stable IDs. For each criterion name its
assertion test, signal and expected result, the source that produces it, and an observation owner, cadence
and deadline. Keep instrumentation under `references/code-best-practices.md` § Background side work.
One passing generic check cannot stand for unrelated criteria. Inject a telemetry failure and verify the
user still completes the flow. Reuse the existing plan, obligation ledger and native source; no parallel checklist.

DO arm checks before merge without inventing future evidence. After deploy, associate the promoted SHA
with its smoke result and separate real-use evidence for every criterion. A merged PR, successful CI run,
registration or fixture leaves the real-use obligation open. Missing opportunities have a named blocker;
missed deadlines are visible and reopen the repair. Batch, merge-queue and externally merged PRs keep
one observation obligation per original PR. Run checks read-only within their existing service authority.

DO register each running system part with its live signal, acceptance threshold and check target. The
fleet target is five minutes while work is queued or a machine is idle or overloaded. Event reads augment
that cadence. Capture CPU, load per vCPU, available RAM, current tasks and eligible work; preserve unknown
hosts. Alert on load per vCPU above 1.5 or a capable host idle over 15 minutes beside eligible work. A
parent-bound background observer ends with its owner; missing or expired check coverage remains visible.
TEST: a quiet interval still produces real checks, injected failures are detected within target, an
unreadable host stays unknown, and registrations without source evidence never count as successful checks.

### Register and consume the existing evidence

For product work, include `product_observation` in the accepted feature note captured by the workflow supervisor.
The capture returns the durable `product_plan` ID. Put `Acceptance plan: product-<id>` in the PR body.
The initial checkout must be clean at the canonical remote default branch. The gate accepts a subsequent
default-branch advance when Git verifies the new first parent. The accepted clause declares its capability
IDs; a repair with an empty list names its existing implementation as `existing_behavior: path#symbol`.
The gate also checks new dependencies in the actual PR diff.
DO expect the row to print `N/A` (never FAIL) in a repo whose default branch and PR head hold no
`.github/workflows/*.yml` and whose body cites no plan: no executed CI step exists to prove a criterion,
so the Test matrix's local suite results on that head are the proof (`obligations.product_gate_not_applicable`).
A repo with CI, a PR that adds CI, or a cited plan keeps the full row. TEST: `bin/obligations.test.py`
product_gate_without_ci_contract (the fix for an app-repo PR that passed every body row, then failed
`cite the frozen product plan ID` in a repo with no workflows).
DO expect `N/A` with its reason, too, for a PR nobody made a plan for: no frozen plan names its number or its branch, and
the branch holds no accepted criteria (`obligations.product_unplanned`). A plan that exists keeps the full row, and a store
or branch that cannot be read fails. TEST: `bin/obligations.test.py` product_unplanned_contract (the fix for a row that
failed every merged PR and so told nobody anything, 24 Dec 2026).
DO read `values.watched` in the `deploys` samples for merges that were watched in real use: the merges of the last 14 days whose
deploy and smoke passed and whose watch on production ended with at least one passing read. `real_use_verified` counts only merges
with a frozen plan, and `planned` says how many have one: with 0 plans it stays 0 whatever was watched (25 Dec 2026: never above 0 since 17 Dec).

The observation object has an agent `owner` and one entry per accepted criterion in `criteria`. Each names
`id`, original `criterion` text, `capabilities`, `workflow` (a trusted GitHub Actions workflow file),
`test` and `isolation_test` (executed `job#step` names with distinct attributable verdicts), `signal`, `smoke_owner`,
`cadence_seconds` (at least 300), and `deadline_seconds`. Its `check` is a typed object such as
`{"field":"successful_requests","op":"ge","value":1}`. Its `producers` maps `smoke` and `real-use`
to distinct query digests in the home broker's signed, registered, unmetered template set. A new or changing CI workflow can supply `workflow_plan`, a proposed YAML file under the ignored
`.context/` directory. The plan freezes its Git blob before implementation and the gate checks the
executed shipping workflow against that generation. A shared job step may serve many criteria with
distinct `test_case` and `isolation_test_case` IDs. The gate looks up the native Actions job log and
requires the exact passing runner verdict inside that step's execution times. Individually named
steps remain available for large logs. The accepted plan binds those definitions. Missing producer setup requires an agent-owned setup action before shipping.

Verified merges make the plan immediately actionable in the existing product work queue. The smoke owner
follows the PR's Deploy TLDR and retains its ordinary production authorization. The separate real-use
measurement must cover a later production window on that same deployment. Each signed broker result
contains one measured row with the deployment ID, production environment, signal, positive sample count,
window start, observation time and the actual predicate field. The signed rollout scope names the repository,
PR, original merge SHA and, for batched releases, `production_deployment.sha`. The native project-scoped
GitHub reader confirms the production deployment ID, exact promoted SHA, success time and containment of
the merged change. The observer computes the verdict from the measured value. A provider without a verified
deployment adapter remains outstanding with the smoke owner. `obligations.py product-observe` uses
the same checks as the background reader. For a PR already open when this requirement first shipped,
include its number as `existing_pr` in the plan. The reader verifies its creation time, repository, branch,
base and head against the native provider and the first confirmed config push. It still requires actual CI
and post-deploy measurements. The KPI marks that generation late and preserves the missing upfront credit.
Recovery of an external merge also retains its missing upfront history.

For config landings, put `Acceptance:` JSON in the commit body, one criterion per capability, naming
`id`, `capability`, `catalog`, `test`, `isolation_test`, `signal`, an allowlisted native `source`, a
read-only scalar `check`, cadence and deadline. The check names `where`, `field`, `op: eq|ge|le` and
`value`; it never executes a command. `catalog` is the exact contract criterion owning the assertion test; optional `isolation_catalog`
names a different criterion owning the isolation test. A named PASS on the validated tree is required; a zero exit with no criterion verdict fails.
The lander arms observations from the native log’s EOF. Source rotation and missing events remain
unknown until verified; the KPI keeps missing or overdue evidence in its denominator.

**Keep each original PR’s observation open across every merge path:** single, batch,
   merge queue and external merge detection. Before merge require the acceptance plan, current-head
   criterion tests, failure-isolated background signals and an armed real-use check with owner,
   source, cadence and deadline. After deploy, join the promoted SHA to its smoke and separate
   real-use evidence; report both. A merged GitHub state or deploy success alone cannot close it.


## Works in real use

His words and the rule: `KPIS.md` 4. One row per clause he asked stands in `state/auditor/clauses.json`
(beside the ask lists, private and never in the repo); `bin/ask_audit.py works` owns it.

- A row is works only on a passing event read by someone other than its builder.
- A landing, a test run, a registration and a `config_script_run` reading are refused as events.
- Evidence names a place: a file and line, or a time and a session id.
- DO write in a pass the promised effect that was seen, for a person outside the team, at a time after the deploy finished.
  "Installed" or "deployed" is its own state, never a pass. TEST: the note names the effect, who had it and a time later than the
  deploy (the fix for 4 of 13 stored passes that rested on a tester's tap, another store's sale or a check made before the site was live).
- A message of his that repeats a row's quoted words after its live time is a failed event.
- Live time comes from the config land history or the pull request's merge.

| Do | `python3 ~/.agents/bin/ask_audit.py works …` |
|---|---|
| Seed once from an audit table | `seed --table <file> --at <time it was read>` |
| Add a clause | `add <id> --ask "<text>" --words "<his words>" --builder <session>` |
| It went live | `live <id> --ref <sha or PR link>` |
| A reader saw it | `mark <id> pass\|fail --by <reader session> --evidence <place>` |
| Name the event it waits for | `wait <id> "<event>"` |
| The number | `score` (add `--json`) |
| Not seen yet | `mark <id> unseen --by <reader session> --evidence <place looked> --until <date>` |
| Open after a landing | `due` (add `--json`) |

The seed reads a `|` table: `| Id | Asked | His words | In live config | Practice | Verdict | Next step |`, one
row per clause, `Verdict` one of WORKS, FAILS, NOT SEEN YET, ON A BRANCH, NOT BUILT, DROPPED.
TEST: `bin/ask_audit.test.py` class Works.

A behaviour test `| # | Behaviour | Verdict | What was seen | What shows it, by when |` seeds rows `S<#>` too.

**After every config landing** its own outcome row lists what a reader must see: each clause its `Clause:` lines name,
with the event its `Observe:` line waits for, and the two rows that worked and were read longest ago. A number is the
row whose audit line lists it, else `C<number>`. So each commit that changes behaviour names its clauses.

- A reader who did not build it marks each row; a session that drafted the landing is refused. Give that reader the
  row's ask and event, never your expected result.
- A pass or fail on a listed row names the time of the event, after the landing: `--at <ISO time>`.
- `unseen` takes a date at most 14 days ahead; the row is open again when it passes.
- Unread 24 h after the landing, or past that date: one line on the health list, told to the config lead once.
- A fail on a row that worked names the landings between the two looks, newest first. Nothing is undone by itself.
- After a fail: repair it and read it again, until it does what was asked.

TEST: `bin/ask_audit.test.py` class AfterALanding; `bin/outcome_verification.test.py` class LandingBehaviourCheck.
