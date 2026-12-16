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

For a product, register the JSON specification with `python3 ~/.agents/bin/obligations.py product-plan --session SID
--file SPEC --root CHECKOUT` on the clean baseline. Keep the returned `Acceptance plan: product-ID`
in the PR body. The specification names `owner` and `criteria`; each row names `id`, `criterion`,
`test`, distinct `isolation_test`, `signal`, production JSONL `source`, human-readable `check`,
`cadence_seconds`, `deadline_seconds` and the planned `capabilities`. Bind the original criterion IDs
and text. The gate verifies named current-head CI results or `junit:relative-report.xml#case` results
with a `git.commit` suite property. Registering after implementation never earns upfront coverage.

After deploy, the authorized smoke and observation owner emits the actual criterion result into its
existing local production evidence stream. Each record carries timestamp `at`, `environment: production`,
`repo`, `pr`, `criterion`, `signal`, `promoted_sha`, `kind: smoke|real-use` and `result: pass|fail`.
The scheduled reader consumes fresh source offsets. `python3 ~/.agents/bin/obligations.py product-observe ID --criterion ID --offset N`
uses the same owner for an explicit read. A native merged-head receipt and a passing smoke for that
promoted build precede real use. Missing external plans become existing-ledger obligations;
`product-plan --recover ID` can arm their remaining checks without rewriting history as upfront proof.

For config landings, put `Acceptance:` JSON in the commit body, one criterion per capability, naming
`id`, `capability`, `catalog`, `test`, `isolation_test`, `signal`, an allowlisted native `source`, a
read-only scalar `check`, cadence and deadline. The check names `where`, `field`, `op: eq|ge|le` and
`value`; it never executes a command. `catalog` is the exact contract criterion owning the assertion test; optional `isolation_catalog`
names a different criterion owning the isolation test. A named PASS on the validated tree is required; a zero exit with no criterion verdict fails.
The lander arms observations from the native log’s EOF. Source rotation and missing events remain
unknown until verified; the KPI keeps missing or overdue evidence in its denominator.
