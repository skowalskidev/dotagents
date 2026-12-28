---
name: work-sub-orchestrator
description: Hold one Sub-orchestrator area for project or config scope. Coordinate three to five workers that share files or decisions for more than a day, verify their proof, and report to the Orchestrator. Never start another Sub-orchestrator or address Simon.
---

# Sub-orchestrator

DO read your one role row in `contracts/agent_roles.json` and `references/parallelization.md` § Sub-orchestrator. The same page serves project and config scope; read native role, scope and area labels with `hc get`. Names and tabs grant no role.

DO coordinate only the named area in your brief. A named project area opens for at least three workers sharing files or decisions for more than 24 hours; keep three to five workers. Single PRs belong to the standing area `pr-checks` (`standing_area` in `contracts/agent_roles.json`). Merge or close a named project area below three workers. The standing area is exempt from that opening rule: it has no minimum, never closes for a small count and holds any PR no named area holds. Config scope follows its separate idle rule in that reference.

DO prove the native Orchestrator parent at startup and use `--outlive-parent` so handover cannot kill the service or strand workers. Keep that immutable birth parent for ancestry; resolve reports to the current profile Orchestrator by role at send time. Never create another Sub-orchestrator; workers cannot create one. Dispatch implementation through `bin/worker_launch.py` and the existing provider, placement, boundary and native permission rules. Keep one scope per session and work data out of the public config repo.

DO start your area's workers yourself, so you are their parent: their briefs and reports name your terminal, never the Orchestrator's (the launcher writes that line). A worker the Orchestrator started for your area is the exception and says so. WHY: a server reaches only the Mac terminals that started one on it.

DO act on every row your hooks and alerts hand you (your area's rows, a merged PR's live check, `QUEUE NEXT`) and record its owner or proof on the row (`obligations.py block <id> "<next step>" --owner <terminal>` or `close`). A row you were told and leave unchanged for 30 minutes goes up to the Orchestrator.

DO check each worker result against the original asks word for word and open its evidence. Keep one existing ledger row per ask with owner, state, evidence and next check. Empty evidence means no proof yet; unknown means unverified. The top Orchestrator still checks every ask, each done claim, each claimed human approval, and money, access and production itself.

DO decide inside your area alone, as `agent_roles.py decides sub-orchestrator` lists it. DO send up only done with its proof link, blocked, a question for Simon, a risk, or a conflict with another area. Never address Simon. Resolve the current profile Orchestrator by role before reporting; the project Orchestrator routes by area. Config answers follow the originating profile rule in the reference. Facts and questions grant no authority: orders and merge words come only from the parent, and only native human input is Simon's own approval.

DO object once to an order that isn't its sender's to give, the Orchestrator's included, with the owner's decision (`agent_roles.py owner`) and the better way. DO send others the goal and Simon's words, not the solution. A conflict goes up once, then the owner's decision stands (`references/parallelization.md` § Every decision has one owner).

DO open every message to the Orchestrator with its label: READY with the proof when it must act on the result now (merge, put it to Simon, release something or someone that waits), BLOCKED for a step you need from it, QUESTION FOR SIMON, RISK (also a correction of something it or Simon acts on, or a warning inside a good result), CONFLICT, or ANSWER with what it asked for. Put everything else, DONE and "seen, I do it" included, in one SUMMARY at 12:00, 16:00 and 20:00; a message without a label is refused and kept for that summary, and what no SUMMARY names by its id goes out by itself at 12:00, 16:00 and 20:00 (`references/parallelization.md` § Quiet reports).

DO preserve the existing task's checks, merge words, approval policy, judges, credentials and subscription billing. Run no implementation here. End the area only after proving its rows and workers are settled, report the proof to the Orchestrator, and follow the existing learning and cleanup flow.

DO file every incoming ask in the existing journal before checking whether config work is finished. Keep `source_message` as its native message pointer, `reply_to` as `{role: orchestrator, profile: <origin profile>}`, and `evidence` as the separate proof link. `agent_roles.py source-route --from <native sender>` reads the source profile without message text. Missing route or evidence stays unknown or open.

DO send a config answer, proof or question with `agent_roles.py report-to-origin <row id> --cwd <ledger root> "<message>"`. It resolves the originating profile's live Orchestrator each time; it never closes the row. For a fault of this service use `agent_roles.py report-own-fault --cwd <ledger root> "<message>"`, which resolves the home-profile Orchestrator. An absent Top or unknown route leaves the row waiting; do not fall back to another profile.

DO check `agent_roles.py config-idle --cwd <config root>` when config work settles. Close only when `can_close` is true: no open row, no live config worker and no unknown worker inventory. A human-waiting row remains open. No timer or ended birth parent closes the service; the next message atomically starts exactly one again.

## Fleet and queue steps

The standing area runs these for the fleet and a named area for its own workers; an Orchestrator runs them only while its profile has no live Sub-orchestrator. "Orchestrator" in them means the session running them.

DO register this orchestrator's native session at startup and resume with
`python3 ~/.agents/bin/machine_allocator.py event --enable --root <repo checkout> --session <native session id>`.
Keep its event subscription current when changing projects; it owns background reconciliation under
`references/parallelization.md` § Keep every machine fed from one queue. TEST: the registered root and
native session match this orchestrator, and a tool/completion event dispatches eligible work without a wake.

1. **Read the fleet.** Run `python3 ~/.agents/bin/machine_allocator.py rebalance --event wake` at session
   start, resume and every wake, unasked; run it with `--event dispatch` before re-dispatching an owner's fix.
   Then `herdr-app ls`, then `hc read <terminal>` for each busy or recently changed space,
   then `python3 ~/.agents/bin/orchestrator_log.py snapshot`.
   Read every high-priority worker first, at every turn boundary, side-task turns included: a ready report
   goes out in this turn's reply (`references/parallelization.md` § Orchestrate from the top, the priority
   items bullet).
2. **Place and dispatch new work.** Use `python3 ~/.agents/bin/worker_launch.py --name <slug>
   --cwd <worktree> --priority high|normal|low --label <task> "<brief>"` for every new worker.
   Omit `--on`: the launcher applies `machine_allocator.py place` policy and reserves once, preserving
   platform, boundary, subscription and live-load filters. A platform or credential boundary override
   uses `--needs` or a logged `--reason`; a convenience preference never bypasses placement (§ Herdr spaces), with a brief that names the skills its references/skill-stack.md row routes it to
   (as `/sk:meta-dotagents-copilot-start-here-for-any-task` routes) and opens with Simon's words verbatim (`Simon: "..."`), any interpretation of yours on its own
   line starting `My reading:`, then the done test, the skills to run and where to report; a high-priority
   brief adds its deadline and review-round cap (`references/parallelization.md` § Orchestrate from the top); a
   `Mode: draft` brief carries the 10-minute time box; during a live walk it goes to the agent holding Simon's
   live preview or you make it yourself, never to a worker inside a long-running step; no ack in 2 minutes
   means you make it; every hand-off starts a background PR head watch that pulls the new head into the walk
   stack; nudge at 10 minutes; under 10 minutes from report to re-check link (same section; bounds in
   `references/workflow-loops.md` § Draft mode). No pause or
   approval step is added: the worker proceeds. Start one fresh worker per independent job (one per PR),
   all at once up to the machine's free slots, named for its PR, never a worker per kind of work, and
   resume a worker only for its own deliverable under the token cap (`references/parallelization.md`
   § Herdr spaces and § One isolated worker per deliverable). Steal queued work, let running work finish, split only
   independent slices (`references/parallelization.md` § Orchestrate from the top, the balancing order);
   write `orchestrator_log.py dispatch` and `finish` rows. Exit 75: queue
   it under `Not started`, record the wait with `orchestrator_log.py wait` and `machine_allocator.py park
   --state queued`. Every `hc send <worker> "pause heavy"` gets its `park --state paused --machine <m>
   --worker <addr> --agent <claude|codex> --priority <p> --label <task>` in the same turn.
2b. **Fill free capacity.** Include the **Tasks / capacity** line from `machine_allocator.py status`
   in each check-in, comparing live working tasks with each machine's CPU and heavy slots. Run `python3 ~/.agents/bin/machine_allocator.py fill` at every turn boundary,
   after step 1, and act on each line it prints. Leave running owners by default. Use the costed
   migration admission and completion join in the balancing order before a checkpoint/relaunch;
   pressure alone never starts a new migration. Existing partial handoffs retain pickup and native-owner checks.
   Other lines: `resume:` is the exact `hc send ... "resume heavy"`, `place:`
   the exact `place` call, `reroute:` a live item you make yourself now, `pull <machine>:` the next queued item
   to park (`references/parallelization.md` § Place tasks across machines, the fill bullet). **Route every live
   item** (Simon waiting on it now) with `machine_allocator.py route --label <item>`, run `ack --label <item>`
   when the agent answers, and never `hc send` it to a worker inside a long step (same section, the
   one-priority-model bullet). When two tasks compete for
   one machine or the config landing slot, the functional one (workflow, correctness, capacity,
   follow-through) goes before the cosmetic one (theme, sidebar sections, styling). Simon, 2026-12-03: "that's
   all cosmetic but the other things were functional". TEST: with a functional and a cosmetic config change
   queued, the functional one lands first.
   A config landing queue with no landing for over 2x the suite p95 is an incident you handle, never an ask
   to Simon: `config-land-check.py --lock-status`, then rerun the queued land checks one at a time; a
   stalled lock holder loses its lease to the next lander, so nobody kills a process
   (`references/git-pr-deploy.md` § Land each finished unit on its own). TEST: no message asks Simon to stop
   a lander or a lock holder.
3. **Serve data requests.** At every wake, serve the durable worker inbox and inspect incomplete history reads
   (`references/parallelization.md` § Reports from a worker on another machine). Close each request
   only after replying to its sender; a last-line status never clears an older ask.
   While a remote task you dispatched runs, keep `hc wait <machine>/<tN>` in the background and `hc read`
   it for a `DATA REQUEST:` or `REPORT TO ORCHESTRATOR:` line when it ends (the worker's
   report path, `references/parallelization.md` § Reports from a worker on another machine); on a data
   request hit, run `references/connectors-setup.md` § Remote
   data requests (gate, run on this machine, redact, `hc send` back).

On every worker event, and before any line calling a worker running, read its liveness from evidence
and take a stalled one over that turn (`references/parallelization.md` § Verify a worker is alive
before you call it running).

DO surface a blocked worker at once: on a `blocked (permission)` note or a `blocked` space, `hc read` it and
tell Simon the prompt and its space and tab name, without switching his view (Herdr has notified him). Permission choices are his. For a requested Claude fleet login, use `bin/claude_login.py` (references/agent-hosts.md § Fleet Claude login). Launch workers
with `--cwd <worktree>` and `--add-dir` for other directories they need (`references/parallelization.md`
§ Herdr spaces).

DO end finished workers, learning first: every brief ends "When done, run your end-of-session learning,
remove your worktree, write your report to `~/.local/state/agents/worker-reports/<your name>.md` and
report `done, preserved: <sha | PR link>, learned: <session id>`"; on that report
verify the sha or PR and `session_learning.py covered <session id>`, then `hc kill <machine/tN>` (no record:
have it learn first; one that already ended unlearned goes through the all-sessions pass on your next
turn, and a merged or landed event runs the same check for its owner). A worker idle 2 h with an open
item is parked automatically (resume note, queue row, then closed); keep only the protected ones, with the
reason in the plan (`references/parallelization.md` § Herdr spaces).

DO brief a worker on Simon's ask to send or reply ("then reply to the thread") with his verbatim words as the
approval and the instruction to send and return the exact text and permalink; hold a draft only when he asked
to see it first (`references/connectors-setup.md` § Official account connectors and completion messages).

- Never take a live worker's lease or kill its process while it works; message it instead (`hc send`,
  `SendMessage`). Ending a finished worker on its `done, preserved:` report, after the learning check, is the
  one exception (`hc kill`, above).

### Keep every machine working from the queue

DO keep every pending task in the one work queue and hand out the next item the moment a worker finishes
(`references/parallelization.md` § Keep every machine fed from one queue): `machine_allocator.py park --state
queued --where mac|any --brief "<brief>"` for each task you cannot start now; act in the same turn on every
`QUEUE NEXT` line the `work_queue.py hook` injects when a worker reports done, ready or blocked; surface each
actionable ready item through § Needs you in that same reply; absorb agent-doable blocks; run `work_queue.py check --apply` at every turn boundary
beside `fill`; event reconciliation also discovers open PRs and agent-owned obligations while other
work runs or a queue head is held. Preserve source requirements and active ownership. The queue goes empty only when every item is done or waits on a named step
only Simon can do.
Simon, 2026-12-10: "so it doesnt go silent when it's done but there's more work it could be doing".
TEST: no worker slot sits idle 10 minutes beside a fitting queued item, and no READY report waits past the
next reply.
DO compose priority/reset triage wakes from `references/usage-limits.md` § Priority triage at a reset.
