# KPIs: what this config optimizes

Five KPIs govern this config and every product or PR its agents build. The first three retain their
priority order; observability and reuse strengthen them. Every change is judged against all five, and none is ever
dropped, renamed or traded away silently: `hooks/config-contract.test.py` fails when this file loses one.

1. **Ask coverage.** Every clause Simon asked for is checked against the result and built, without
   him asking twice or running a journey check himself.
2. **Quality of results.** The delivered work is right the first time: verified, no regression, no
   rework he has to request.
3. **Speed of delivery.** The same result reaches him in fewer model turns, tool calls and repeated
   checks, with no wait the work did not need.
4. **Observability and monitoring.** Read real signals against acceptance criteria on a declared schedule;
   detect failures and missing or late checks, then repair and observe again.
5. **Build on giants.** Build each new capability on maintained mainstream packages or existing official
   facilities. Record primary adoption evidence and a named reason for any departure; refuse niche or
   unmaintained selections.

DEFAULT: improve speed only while ask coverage and quality hold. A change that buys speed by lowering
either is a TRADE-OFF: it lands only with Simon's yes. A change that improves none is not a repair.


DO write acceptance criteria before implementation for every changed behaviour, including frontends and pure logic.
Map each criterion to a test, a failure-isolated background signal, its real-use check, owner, cadence and deadline.
Before merge, require current-head test proof and an armed observation; after deploy, require smoke and observed
criterion results. A fixture or a registration is not real-use proof. Missing signals remain unknown or overdue,
never healthy. `references/contracts-and-outcomes.md` owns the shared evidence contract.
Server placement follows this priority order when comparing throughput and idle capacity. [Placement policy](references/parallelization.md#place-tasks-across-machines)

## Format

Each KPI is a set of indicators with a target, as Google SRE writes them: an SLI, "a carefully
defined quantitative measure", and an SLO, "a target value ... measured by an SLI", of the form
`SLI ≤ target` ([Google SRE book, Service Level Objectives](https://sre.google/sre-book/service-level-objectives/)).
Window: every session Simon typed in that started in the last 14 days, compared with the 14 before
(`bin/kpi.py trend`); delegated workers and automated pipelines are excluded. A row whose SLO is
`= 0` is an invariant a gate enforces, not a rate with an error budget.

Session wall-clock time swings with machine load (other sessions' builds and simulators share the CPU) and is
mostly model latency, so it is reported and never decides the session effort score. Counts decide: turns, tool calls, output
tokens, repeated checks. Shared machines make timings noisy ([CodSpeed: noisy neighbours in CI](https://codspeed.io/blog/benchmarks-in-ci-without-noise)),
which is why benchmarking tools prefer counted work to timers.

Migration admission uses per-task elapsed completion including handover against its recorded stay
estimate. That unit's measured stop protects completion time; it does not rank whole sessions.

| KPI | SLI | SLO | Enforced by |
|---|---|---|---|
| Observability | Landed changes with all required distinct real-use observation windows read by their deadline / landed changes whose check is due | = 100% | `kpi.py units` joins independent native config landing history and covered product merge inventory to source-offset observation results; missing registrations and uncovered intervals remain explicit |
| Observability | Scheduled slots read by the target plus 60-second probe grace / expected slots per active system part | = 100% | same → scheduled samples and maximum gaps; five-minute targets cover balancer, queue, hooks, workers and deploys, with successful empty reads counted, unavailable sources explicit, and unconfirmed owner ends capped by the sampler lease |
| Observability | Known real failure to first detection, per part | ≤ check target + 60 s | same → timestamped first-bad and detected events; unknown onset is reported separately |
| Build on giants | New acceptance capabilities with a maintained mainstream check / declared new capabilities | = 100% | existing `hooks/mainstream-first-guard.py` validates primary adoption and maintenance receipts; `kpi.py units` joins the independent landing/plan inventory, reporting legacy unknowns |
| Build on giants | Standard and deep PRs of the last 7 days with no valid `## Reuse` table (one row per component: model feature, SDK or library, owner doc, verdict) | = 0 | `bin/kpi.py reuse` → `missingTable` + `invalidTable`, one parser (`hooks/mainstream-first-guard.py reuse_errors`) shared with `bin/pr-landing-gate.py`; recorded nightly as `t=reuse-kpi`; an unread repo leaves it unknown |
| Build on giants | Custom-over-upstream review findings (hand-rolled logic a model feature, SDK or library covers) per PR, last 7 days | ≤ 0.1 | `/sk:ship-review` records each with `kpi.py reuse-finding`; `bin/kpi.py reuse` → `findingsPerPr`; `hooks/mainstream-first-guard.py` notes new protocol loops and language parsers at the edit |
| Ask coverage | Asks whose intended outcome was observed in real use before close / asks declared done | = 100% | `bin/kpi.py units` → `outcomes.observedBeforeCloseRatio`, intent-ledger per-ask verdicts joined to private `outcome`/`observe` records; the observed-outcome hand-back check in `bin/obligations.py` |
| Quality | Asks reopened after close because the intended outcome did not hold | = 0 | same → `outcomes.asksReopenedAfterClose`; missed observations reopen the repair and end-of-session learning repairs this first |
| Ask coverage | Asks closed by a reconcile without their own verdict line | = 0 | `hooks/intent-ledger.sh note reconcile` refuses fewer verdict lines than asks |
| Ask coverage | Re-ask rate: requests where Simon says an ask was missed ("you missed", "still missing", "I asked") | ≤ 0.02 | `bin/kpi.py`; the end-of-session learning repairs the cause |
| Ask coverage | Skill-routing miss rate: skills `bin/skill_match.py` matched to a request (named, description trigger, or a known-skipped shape) that were neither run, briefed to a worker nor declined in one line | ≤ 0.05 | `hooks/task-intake.sh` records matches; `bin/routing_check.py` supplies deferred context; `bin/kpi.py` measures it per session and per window |
| Ask coverage | Asks still open, not met or partly met when the archive line is given | = 0 | intent-ledger reconciliation and the close-session workflow verify each verdict; unresolved work remains in deferred next-input context |
| Ask coverage | Delegated (owned) clauses: open with no owner | = 0 | `bin/obligations.py` records ownership and supplies deferred next-input context |
| Ask coverage | Delegated clauses whose trigger fired (`when: landed\|ready\|merged`) still open at turn end | = 0 | same; the lander writes `landed` events |
| Ask coverage | Open delegated clause age, p90 hours (each overdue past its `within:`, default 4 h, is surfaced) | ≤ 8 | `obligations.py stats`, read by `kpi.py units` → `obligations` |
| Ask coverage | Delegated clauses closed with the owner's evidence (sha, #PR, link), per day | measured | same |
| Ask coverage | This session's open items (orders, hand-offs, own clauses) with no progress past 30 min, not acted on or marked blocked at turn end | = 0 | `bin/obligations.py` tracks age and supplies deduplicated deferred next-input context |
| Ask coverage | Replies promising a later check with no scheduled task or registered item that turn | = 0 | `bin/obligations.py` scheduled-task and promise tracking; deferred next-input context |
| Ask coverage | Asks closed with a verdict (done with evidence, dropped by Simon, superseded with a link) / asks typed, one row per ask in the ledger of ledgers | = 100% | `obligations.py stats` → `kpi.py units` → `obligations.askClosedRatio`; `obligations.py index` lists the open rows |
| Ask coverage | Asks open past their SLA (4 h) with no stated blocker; a `blocked` verdict pauses the timer | = 0 | same → `obligations.asksOpenPastSla` |
| Quality | Rework rate (keyword proxy, read beside the transcript): requests followed by a correction ("no", "you didn't", "still", "fix that") | ≤ 0.05 | `bin/kpi.py`; the end-of-session learning repairs the cause |
| Quality | Answer accuracy: requests whose answer was corrected after delivery (Simon's "wrong answer", "double check", "are you sure", or the agent's own "Correction:") / requests | ≤ 0.02 | `bin/kpi.py` → `quality.correctedAnswerRate`; `bin/answer_verification.py` blocks an unverified new call or step at Stop (`references/research.md` § Verify before answering); the end-of-session learning repairs the worst class |
| Quality | Human steps asked of Simon later found unnecessary ("you may not need to sign in", a step taken off his list) | = 0 | same → `quality.unneededHumanSteps`; the Stop check requires the vendor's docs or a connector resolve before the ask |
| Quality | Contract criteria failing on main | = 0 | `bin/config-land-check.py` |
| Quality | Config parts broken past 24 h with no repair or named blocker: a hook or MCP server that cannot start, crashes or is killed at its time limit, a part that runs and misses its outcome, a failed `com.agents.*` job | = 0 | `bin/config_health.py` (SessionStart line via `hooks/config-status.sh`; a scan starts every nightly run, which repairs `config` parts first) |
| Speed | Model turns per request, median / p90 | ≤ 5 / ≤ 30 | `bin/kpi.py` |
| Speed | Time-to-human-ready: Simon-blocking waits relayed without observing the deliverable's current state | = 0 | `worker_liveness.py report`; `references/parallelization.md` § Verify readiness before relaying a wait |
| Speed | Output tokens per request, median | down | `bin/kpi.py` (reported; load-independent effort) |
| Speed | Stop-hook blocks per request | ≤ 0.3 | `bin/kpi.py` counts native Stop summaries; `bin/obligations.py hook` checks missing human answers and premature done claims without observed outcomes |
| Speed | Polls of a background task's output | = 0 | `hooks/check-cache-guard.py` |
| Speed | Stale items older than 1 h: background tasks with no output and no live wait beacon, stalled queue workers | = 0 | `bin/supervisor.py` (one reconcile pass per turn, reaper tick and Linux timer) proposes each stop or re-queue to its owning session, which applies it with a visible command; its `kpi.json` feeds the SessionStart line `hooks/config-status.sh` prints when missed |
| Speed | Repeated identical checks (same command, same inputs) | = 0 | `hooks/check-cache-guard.py` (input-hash cache, as [Turborepo](https://turborepo.dev/docs/core-concepts/caching) and Nx do) |
| Speed | Config landing lag: a `config-update/*` branch's last commit to landed on origin/main, p90 minutes over 7 days | ≤ 30 | the one marshal (`bin/config_land_queue.py`) lands enqueued branches serially and records each lag; `config_land_queue.py lag` reports it; `hooks/config-status.sh` warns at SessionStart when a finished branch waits over 1 h |
| Speed | Subagents per small request (≤ 5 edits) | ≤ 0.1 | quick-path routing in `hooks/task-intake.sh` |

Baseline (7 days to 2026-11-27, 947 requests): turns median 5 and p90 33, Stop blocks 0.98 per request, 79
polls, 0.38 subagents per small request. A transcript audit of 894 requests found background
verify/test subagents held 33% of active time and full-harness requests a 71-minute median.

## Units

Each automated unit keeps its own record; `python3 ~/.agents/bin/kpi.py units [--days 7] [--with-gh]`
reads them all into one view, so the end-of-session learning judges every unit and the whole together and
never trades one unit's SLI for another's.

| Unit | SLI | SLO | Record |
|---|---|---|---|
| Whole system | PR opened to merged, median hours, finish-line merges (proxy for ask to merged and verified) | down | `kpi.py units --with-gh` |
| Finish line | Verdicts later wrong (reverted, reopened, merged after a FLAG) | ≤ 0.05 | `state/finish-line-verdicts.jsonl` |
| Post-deploy loop | Follow-up fix rounds per merged outcome; a fourth is a FLAG | ≤ 3 | follow-up verdicts, reason `follow-up of #N, round R` |
| Placement | Machines mostly idle while another machine's task waited | = 0 | `state/orchestrator-log.jsonl` |
| Rebalancing | Accepted moves whose end-to-end completion exceeds the stay estimate | ≤ 0.2 | `state/orchestrator-log.jsonl`, joined by decision ID; `machine_allocator.py rebalance-finish` |
| Rebalancing | Further running moves while an accepted move lacks its outcome, or last five completions took more total seconds than staying | = 0 | `machine_allocator.py` migration admission; queued placement remains available |
| Admission | Hours heavy steps waited for a slot, per week | down | `state/local-capacity/telemetry.jsonl` |
| Split or whole | Default chosen from at least 3 clean runs of each mode | measured | `machine_allocator.py recommend` |
| Role settings | Worker runs whose recorded model tier or effort differs from their role's setting at launch | = 0 | `kpi.py models` → `settingDrift`; recorded nightly as `t=model-kpi` |
| Role settings | Rework and incomplete rates of a changed setting against the one it replaced, same role and stratum | never worse: revert at 10+ runs a side with p ≤ 0.05, or 20+ and 10 points | same → `verdicts`; `contracts/model_policy.json` `history` keeps before, after and evidence |
| State retention | Active intent ledger bytes per repo once only protected entries remain | ≤ 1 MiB | `bin/state_retention.py`, run by every reaper sweep; `logs/state-retention.jsonl` |
| State retention | Bytes the decision hook injects per prompt with no new or ejected order | ≤ 300 | `bin/decision_ledger.py prompt_text`; `state_retention.py measure` |
| Load balancing | Seconds a live item (Simon waiting on it now) sat before an agent acknowledged it or it was re-routed, max per session | ≤ 120 | `machine_allocator.py route`/`ack`/`live-check` rows; `orchestrator_log.lb_metrics` → `kpi.py session` and `units` → `loadBalancing` |
| Load balancing | Idle-capacity minutes: a machine free with its reserve slot while work sat parked, per session | ≤ 10 | `cap` rows from `place`, `fill` and `status`; same |
| Load balancing | Overload minutes: a machine thrashing or overloaded, per session | ≤ 15 | same |
| Merge orders | Minutes from his first order for a PR to its merge as the ledger saw it, median and longest | down | the decision ledger; `kpi.py units` → `mergeOrders` |
| Merge orders | Ordered PRs with no live worker and no queue row past 10 minutes: now, and caught in the window | = 0 | `lost_machine.py` state and its `ordered-unowned` rows in `state/orchestrator-log.jsonl`; same |
| Merge orders | Orders he typed again for a PR before it merged (over 2 minutes apart, no hold between) | = 0 | the decision ledger; same |
| Review belt | Simon's idle wait between belt items (his `finished` to the next `served`), max seconds | ≤ 60 | `orchestrator_log.py belt` rows; `kpi.py units` → `reviewBelt` |
| Review belt | Priority inversions: an item served while a higher-priority one was ready | = 0 | same rows |
| Review belt | Lead time, first ready to merged, median hours: priority 1 vs the rest | top < rest, both down | same rows |
| Learning | Lag: age of the oldest ended session no learning covers, across every source (local and remote Claude, local and remote Codex, Herdr, config lessons), as [SQS ApproximateAgeOfOldestMessage](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-available-cloudwatch-metrics.html) | ≤ 2 days | `nightly_learning.py status` → `lag`; SessionStart prints `LEARNING LAG` past it; a lagging run takes catch-up caps and repeats batches until 07:00 |
| Learning | Pending: ended Claude sessions with no learning record (`session_learning.py pending`) | ≤ 50 | same line; the reaper retains each until it is covered |
| Learning | Sessions lost unlearned (deleted before a record) | = 0 | every reaper path gates on `session_learning.covered`; `LEARNING LAG` warns at 60 days, before Claude Code's 90-day `cleanupPeriodDays` |

**Flow, not utilization.** The review belt is measured as a flow, as delivery research does. DORA's
lead time for changes, commit to production, rises when "code waits in review queues"
([GitLab DORA metrics](https://docs.gitlab.com/user/analytics/dora_metrics), [dora.dev](https://dora.dev/guides/dora-metrics/)).
Kanban's flow metrics (lead time, throughput, WIP) are tied together by Little's law
([Businessmap](https://businessmap.io/continuous-flow/littles-law)), and cost of delay orders the queue,
as in WSJF ([SAFe](https://framework.scaledagile.com/wsjf/)). Machine utilization is a guardrail and
never a target: Kingman's formula shows queue wait growing without bound as utilization nears 100%
([Kingman's formula](https://en.wikipedia.org/wiki/Kingman%27s_formula)), so the placement rows
above keep headroom instead of maximising busy time.

## How the config steers toward them

- **Every landing names its KPI effect.** `bin/config-land-check.py` refuses a landing whose commits
  carry no `KPI:` line, e.g. `KPI: speed +, quality =, coverage = (one fewer Stop block per request)`.
- **The end-of-session learning measures, then repairs.** `bin/kpi.py session <sid> --record` appends
  the session to `state/kpi-history.jsonl`; `bin/kpi.py trend` shows each SLI against its SLO.
  `/sk:agent-config-self-optimize-analysis-after-run` first repairs missed intended-outcome or recurrence SLOs from `kpi.py units`, then ranks findings by KPI (coverage, then quality,
  then speed), repairs the SLO furthest from target first, and proposes nothing that worsens coverage
  or quality.
- **Size the work and the effort to the task.** A Light change or a follow-up takes the quick path:
  no spine skill, no subagent, one test run (`references/testing-strategy.md` § Quick path). Standard
  and Deep work runs the full harness; delegated checks run on the small model tier.
- **Verify once.** Checks run once on the converged head, never after every edit.

Product merge ratios use the common contiguous interval covered by every registered repository and verified viewer. The inventory reports its observed cutoff, the unread tail and stale or missing scopes. Native acquisition covers viewer-authored merges plus individually verified tracked PRs. Merges by other authors outside that tracked set have unknown coverage. Real-use timing counts source and detection time against each window deadline. `completedByFinalDeadline` separately counts landings whose required readings arrived before the overall deadline.
