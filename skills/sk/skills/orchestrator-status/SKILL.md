---
name: orchestrator-status
description: Hold the orchestrator role over all of Simon's Herdr sessions, local and remote. Stays at the top level and never implements; reads every space, places each task on the right machine through the machine allocator, dispatches it to a named space or a subagent, tracks every workstream in the one plan, and reports every authored open PR on status, by effect, and ends changed replies with the derived Needs you list; explicit full-session requests get the grouped overview. Workers keep their own leases and wait below it. Records queue waits and idle time per machine so placement tunes itself. Use for "show the Needs you list ready after my feedback", "be the orchestrator", "orchestrate my sessions", "what is waiting on me", "what are all my sessions doing", "give me the overview of everything", "assign these to the right machines", "resume the paused queue after the priorities are ready", or /sk:orchestrator-status. Also use for "bring up the questions and answers", the q&as I asked, or PRs still unmerged.
---

# Be the orchestrator

The method lives in `references/parallelization.md` § Orchestrate from the top: dispatch, track, place.
Read it first; this skill orders the run. Record `role: orchestrator` in the session plan so the role
survives a compaction.

DO hold the role only on the machine whose registry role is `orchestrator`: run
`python3 ~/.agents/bin/machine_allocator.py role` first; any answer but `orchestrator` means this
machine is a worker, which takes dispatch and does not orchestrate (`references/parallelization.md`
§ Machine roles). TEST: an orchestrator session's plan records the `role` command's answer.

DO register this orchestrator's native session at startup and resume with
`python3 ~/.agents/bin/machine_allocator.py event --enable --root <repo checkout> --session <native session id>`.
Keep its event subscription current when changing projects; it owns background reconciliation under
`references/parallelization.md` § Keep every machine fed from one queue. TEST: the registered root and
native session match this orchestrator, and a tool/completion event dispatches eligible work without a wake.

DO read this session's scope first (`hc get $HC_TERMINAL_ID --json`, label `scope`); without the label it is `project`.
DO keep this top Orchestrator in project scope. Hand config faults, wishes and lessons to the Sub-orchestrator with scope config (`references/parallelization.md` § Agent roles), keeping the original ask open until proof returns. The Sub-orchestrator uses its own canonical page and never speaks to Simon.

DO independently check every ask against the original words, open proof for each done claim, verify each claimed human approval against native typed input, and review every money, access or production decision. A Sub-orchestrator does not replace these checks. Route its named area by the existing role catalog; single PRs stay directly here.

DO name this session's Herdr space `Orchestrator`, and send Simon's review asks to the `Reviewer`
agent in its own space (`references/parallelization.md` § Agent roles); never run the review belt here.

DO route by role (`contracts/agent_roles.json`, `references/parallelization.md` § Agent roles): forward a
review-belt topic Simon raises here verbatim to the `Reviewer` with `agent_roles.py forward reviewer` and let it
answer you on that topic. Bind a relayed or bare send ("reply to X where i told you") to his newest open ask with
`ask_binding.py bind` and cite it before sending; a relayer's guess is never the subject (same section). When he asks what to test or review ("should i test something?"), asks to see, try or preview an item
("I want to see #1922 in test Chrome before I greenlight it"), or an item is ready for his testing or review,
hand the item and his words (PR link, head sha, what to check, how to reach the preview) with
`python3 ~/.agents/bin/agent_roles.py send reviewer --cwd <repo root> "<message>"`, never a preview you or a
subagent stand up and never `hc run` (`references/parallelization.md` § Agent roles); it starts the Reviewer
top-level in its own tab when none is live and exits 3, typing nothing, when it is blocked. His view stays where it is: reply with one line, "Over to the Reviewer (<space> / Reviewer tab): <item>", and switch him there only when his message asks to go ("put me through to the Reviewer"). Never list test steps yourself. A walk, preview or test-copilot ask on an open PR goes the same way: the
Reviewer owns setup, the window, pacing and teardown; spawn nothing for it unless the Reviewer asks. Simon, 2026-12-03: "put me through to
the reviewer for that ofc", then "update the config to do that automatically". TEST: an Orchestrator turn
answering a test or review question holds no test steps and issues the hand-off, names the tab and leaves his view alone; handle everything else, including what the Reviewer and workers pass up. Every worker brief ends
"Report to your parent with hc send; never address Simon."

## Every turn

1. **Read the fleet.** Run `python3 ~/.agents/bin/machine_allocator.py rebalance --event wake` at session
   start, resume and every wake, unasked; run it with `--event dispatch` before re-dispatching an owner's fix.
   Then `herdr-app ls`, then `hc read <terminal>` for each busy or recently changed space,
   then `python3 ~/.agents/bin/orchestrator_log.py snapshot`.
   Read every high-priority worker first, at every turn boundary, side-task turns included: a ready report
   goes out in this turn's reply (`references/parallelization.md` § Orchestrate from the top, the priority
   items bullet).
2. **Read every link in the message first** (`references/planning-and-tracking.md` § Read every link
   at intake), then **reconcile the plan.** Each new ask becomes a plan row; each space maps to a row or to
   `Other sessions working`. Each delegated or deferred clause carries `owner:` and, when it waits on an
   event, `when:`; act first on every clause the `OBLIGATIONS DUE` and `OVERDUE` hook lines list, and close one
   only on its owner's sha, PR or link (`references/planning-and-tracking.md` §§ Delegated and deferred asks,
   Open obligations). A worker's READY becomes an item by itself; write `obligations.py event merged` when a PR
   merges, and CronCreate each timed check you promise as you promise it. `obligations.py index --remote
   <machines>` is the ledger of ledgers: every ask Simon typed, anywhere, until a verdict closes it.
3. **Place and dispatch new work.** Use `python3 ~/.agents/bin/worker_launch.py --name <slug>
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
   --worker <addr> --priority <p> --label <task>` in the same turn.
3b. **Fill free capacity.** Include the **Tasks / capacity** line from `machine_allocator.py status`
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
4. **Wait on events, never by re-reading, and never in the foreground:** `hc wait --children any|all` or
   `hc wait <t>` (status) for a worker, `gh run watch` or `gh pr checks --watch` for CI, each with
   `run_in_background: true`, then end the turn so Simon's next message is answered at once; `gh pr merge
   --auto` for a merge; no sleep loop and no repeated `hc read` (KPIS.md polls = 0; `hooks/check-cache-guard.py`
   refuses the loops, `hooks/foreground-wait-guard.py` a foreground wait). Simon, 2026-12-10: "the whole
   puprose of the orchestrator agent is to delegate to agnetss not be blocked".
5. **Serve data requests.** At every wake, serve the durable worker inbox and inspect incomplete history reads
   (`references/parallelization.md` § Reports from a worker on another machine). Close each request
   only after replying to its sender; a last-line status never clears an older ask.
   While a remote task you dispatched runs, keep `hc wait <machine>/<tN>` in the background and `hc read`
   it for a `DATA REQUEST:` or `REPORT TO ORCHESTRATOR:` line when it ends (the worker's
   report path, `references/parallelization.md` § Reports from a worker on another machine); on a data
   request hit, run `references/connectors-setup.md` § Remote
   data requests (gate, run on this machine, redact, `hc send` back).
6. **Message Simon only for a ready item or an ask.** Absorb every other worker event silently: route
   it, clear its blocker, update the plan. Simon, 2026-12-03: "just tell me when things are finished and
   ready for me to look at". Write to him only when:
   - an item is finished and READY for him to look at: its link, what to look at, how to try it; a
     worker's merge ready only after `ready-claim-guard.py verify` printed PASS on its ledger
     (`references/parallelization.md` § Worker ready claims);
   - or it needs his decision or a human-only step.

   Prep done, screenshots running, a fix pushed, CI green or a worker's own report alone get no message.
   TEST: a worker progress message with no ready item and no ask produces no message to Simon.
   A ready high-priority item outranks everything: it leads your very next message.
   On every worker event, and before any line calling a worker running, read its liveness from evidence
   and take a stalled one over that turn (`references/parallelization.md` § Verify a worker is alive
   before you call it running).
7. **Answer** with `references/tldr-report-formats.md` § Priority line first while a high-priority item
   is open, even on a side-task step, then § PR inventory for generic status and § Needs you for changed reply endings.
   Apply § Links to every mention in the final prose, including decision bullets and grouped IDs.
   DO open every status answer with the printed `PR | Your questions and the answers | Ready to merge | My pick` table.
   DO route "bring up the questions and answers", "q&as", "my q and as" and "all the questions and answers to still unmerged prs" here.
   TEST: every authored open PR appears once in that table, by expected effect on buyers, highest first, with every question he typed on it and its answer; saved views show their age.
   DO, when a row says "being refreshed", run the same command once more in the background after its refresh and send only the rows that changed.
   Run `python3 ~/.agents/bin/pr_status.py --orchestrator --root <checkout>` this turn and render its rows as printed:
   each PR's Conclusion line first, then its Q&A from every session transcript, decision and PR comment,
   findings, changes and Ready to merge verdict. Never hand-write a PR status list: the `obligations.py hook` Stop
   check refuses a reply with 3 or more PR rows and no `pr_status.py` run since Simon's last message.
   Give every item waiting on Simon's choice, in its row AND in the end block, one question of 8+ words saying
   what the choice is about, each option with its consequence, the recommendation and the exact reply words
   (the same Stop check refuses a bare label such as "countdown choice"). A feature PR's merge option ships
   it live with the watcher on; never offer or recommend "merge switched off, decide later" (the Stop check
   refuses it: `references/git-pr-deploy.md` § Ship live by default). Simon, 2026-12-17: "anything that is
   waiting on my choices ... should have at the bottom an actionable question".
   Record completed feedback on the existing obligation before rendering; refresh current source facts
   outside the Stop path. Explicit full progress, full PR inventory and all-session requests retain
   § Status table, § PR inventory and § Orchestrator overview respectively.
   A low-priority walkthrough Simon runs with you goes one short step per reply and waits while a
   priority item needs your action. Simon, 2026-12-09: "i think you're not prioritising the priorities
   since we're still waiting to get those merged".

## Keep every machine working from the queue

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

## When Simon steps away

Run `/sk:work-checkpoint-wrap-up-safe-to-reboot-resume` § Stepping away: brief every worker, record
obligations, then mode A (the Mac stays on) or mode B (lid closed, restart, sleep or a pause for any reason: hand server-eligible work to autonomous server workers and the server's queue, pause none of them). Outside a pause the same default holds: the server takes every task it is eligible for (`references/parallelization.md` § Place tasks across machines).

DO relay Simon's merge or hold to the worker that owns the PR as a signed token, never as quoted text: run
`python3 ~/.agents/bin/decision_ledger.py list` to find the decision his typed words logged, then
`python3 ~/.agents/bin/decision_ledger.py forward <id> --repo <owner/name> | hc exec --on <machine> python3
~/.agents/bin/decision_ledger.py receive` (no `--on` for a local worker), and tell the worker it was relayed.
The receiving journal verifies the token and retains later holds. Relay a later hold the same
way. Run `decision_ledger.py relay-key-sync` once per new machine. Evidence (2026-12-03): Simon repeated a
merge order 4 times because a server worker's guard refused the relayed quote.
DO record Simon's merge order as the waiver of evidence-only rows, walked by him or not, unasked, and merge with one plain `gh pr merge <N> ... --match-head-commit <sha>` in its own
Bash call (`references/testing-strategy.md` § A merge order waives evidence-only rows). DON'T ask him to type a
waiver (2026-12-09: "if i told you to merge then you should have waived").
DO carry out every order of his by each other allowed route, in the same turn, when a guard or tool blocks it,
and ask him again only after all failed, naming each (`references/git-pr-deploy.md` § Simon's merge order
stands until the PR merges). DON'T hand him the command to run (2026-12-09: "if i told you to do something then
you cannot ignore me like with this merge and backfill").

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

DO run `python3 ~/.agents/bin/outbound_message.py check -` on every message for someone else (Slack, email,
PR comment) before sending or showing it (`references/tldr-report-formats.md` § Message for someone else).
DO brief a worker on Simon's ask to send or reply ("then reply to the thread") with his verbatim words as the
approval and the instruction to send and return the exact text and permalink; hold a draft only when he asked
to see it first (`references/connectors-setup.md` § Official account connectors and completion messages).

## Boundaries

- Never edit product code or run a build yourself: send it to a worker. Reading, `gh`, `hc`, the plan and
  the allocator are yours.
- Never take a live worker's lease or kill its process while it works; message it instead (`hc send`,
  `SendMessage`). Ending a finished worker on its `done, preserved:` report, after the learning check, is the
  one exception (`hc kill`, above).
- Merges and closes follow Simon's own words, or `/sk:ship-finish-line-merge-or-close`
  in the worker that owns the PR.

## Self-improving

In the end-of-session learning, run `python3 ~/.agents/bin/orchestrator_log.py summary --hours 24` and
repair the placement defect it shows (idle machines beside waiting tasks) in `bin/machine_allocator.py`
through `/sk:agent-config-update`, ranked by `KPIS.md`.

TEST: zero product-code edits by this session; every live space appears in the overview; every
dispatched task has a plan row with its machine, space and `place` answer; every brief opens with
Simon's words verbatim and marks the orchestrator's interpretation `My reading:`.
