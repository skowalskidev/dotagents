---
name: work-checkpoint-wrap-up-safe-to-reboot-resume
description: Checkpoint all in-flight work so a computer RESTART (which wipes /tmp) and a later resume lose nothing — everything resume-critical moved out of /tmp and session memory into durable homes (pushed git branches, the Linear ticket, the .context plan), background agents/monitors/servers stopped cleanly, and a single RESUME BRIEF written that says exactly where to pick up. Use when stopping for the day, resuming later (e.g. Monday), about to reboot or shut down, or handing a long task across a break. Also the Orchestrator's shift handover when Simon steps away and wants to keep everything going, in two modes (the Mac stays on, or it goes offline for a lid close, restart or pause, handing server-eligible work to autonomous server workers). Triggers "I'm done for today", "resuming Monday/later", "I'll restart my computer", "wrap up so it's safe to reboot", "checkpoint this so I can resume", "I'm stepping away", "going to sleep", "closing the lid", or the explicit /sk:work-checkpoint-wrap-up-safe-to-reboot-resume.
---

# Checkpoint & wrap up — safe to reboot, clean to resume

The guarantee: after this runs, the machine can restart — wiping `/tmp` and killing every background
process — and the next session resumes with nothing lost and no guesswork. Treat `/tmp` and this
session's memory as VOLATILE; only pushed git, the Linear ticket(s), and the worktree's `.context/`
survive a reboot. Everything resume-critical must end this run in one of those three.

## Step 1 · Inventory what's in flight

DO list it before touching anything: every running background agent/task/monitor and dev server (yours,
and what the machine-wide sweep shows), every branch and worktree carrying uncommitted or unpushed work
(the main checkout AND every agent/isolated worktree), and — the load-bearing set — everything the
resume depends on that currently lives ONLY in `/tmp` or in your own memory. Name that last set
explicitly; it is the whole reason this skill exists.
TEST: you can point to where each piece of in-flight state physically lives, and which pieces are volatile.

## Step 2 · Make every piece durable

DO commit + push every branch so origin holds all progress (`rules/process.md` commit-when-done: one
logical unit per commit, build/tests green first unless docs-only, branch off `main` first, never push
master without the explicit ask).
DO resolve every agent/isolated worktree: its work committed + pushed, OR captured onto a branch, OR
discarded with a one-line why — a re-runnable stage that restarts cleanly from a pushed point is a fine
discard, an hour of uncommitted edits is not.
DO move every resume-critical note OUT of `/tmp` and memory into a durable home: the Linear ticket(s)
and the worktree's `.context/<slug>-plan.md` (`rules/living-plan.md`, `references/planning-and-tracking.md`).
A scratch file under `/tmp` is gone on reboot — if the resume needs it, it is not saved until it lives
in git, the ticket, or `.context/`.
TEST: `git status` is clean on every worktree, every branch is pushed, and no resume step cites a `/tmp` path.

## Step 3 · Write the RESUME BRIEF

DO write one glanceable brief into the durable homes (the ticket, and the top of the `.context` plan):
the exact branch + commit SHA to check out, what is DONE, the single precise NEXT ACTION to take first,
where the plan and ticket live, and the reminder that `/tmp` is wiped so nothing there survives. The
test of a good brief is that a cold reader — you on Monday, or another session — resumes from it alone,
without reconstructing context from this transcript (which they will not have).
TEST: the brief names a branch, a SHA, and a concrete first command/action — never "continue where we left off".

## Step 4 · Stop and tear down cleanly

DO stop every background agent/monitor (TaskStop) and dev server (kill, then verify the port is actually
free), release this session's port lanes (`references/dev-server-hygiene.md`: `port-registry.sh release`),
and tear down every FINISHED isolated worktree whose work is on origin.
DON'T leave a burning or idle process holding a core over the break: a reboot kills them anyway, so
leaving them is only ever mess, never necessary.
TEST: the recorded owned PIDs/groups are stopped and their ports are free; no agent/monitor you
launched is still live. Apply names-only inspection and ownership checks from `rules/process.md`.

## Step 5 · Verify the guarantee, then hand back the brief

DO prove it before saying done: every branch pushed (name each with its tip SHA), the resume brief points
ONLY to durable locations, and nothing resume-critical lives only in `/tmp` or in memory. Reconcile the
worktree's `.context/intent-ledger.md` — one verdict per in-flight ask.
DO make the RESUME BRIEF the last message, so it is the first thing seen on return.
TEST: you can restate the whole resume as "check out `<branch>@<sha>`, read `<ticket/plan>`, do `<next
action>`" — all durable, zero `/tmp`, zero memory.

## Stepping away: the Orchestrator's shift handover, two modes

When Simon says he is stepping away, sleeping or closing the lid, the Orchestrator runs this instead of
Steps 1-5 for the whole fleet. Simon, 2026-12-03: "stepping away wrap up, but the current machine stays on
or ... the current machine is going to be offline, i.e. the lid closed". Ask which mode only when he did
not say; "lid closed", "offline", "travelling", "restart", "reboot", sleep (Simon going to sleep, or the Mac
sleeping or closed overnight) or a pause of the main machine for ANY reason until a later resume means
mode B. Simon, 2026-12-05: "push off all of the work that can be pushed off to the remote server so that
it can continue finishing things off ... without requiring this orchestrator", and "pause work on my main
machine for any reason so that work continues", "my main machine when i sleep".

A verified present-tense sleep order additionally drains the designated bedroom worker. The native
intake gives the root the source-session command for `machine_allocator.py sleep-order`. Run it from
the orchestrator and confirm its result. A relay must identify the original interactive session.
The private identity's `sleepPlacement.source` and `destination` name two registered worker aliases.
A sleep order closes placement and heavy admission before the checkpoint pass. The allocator retains
this state across restarts until verified awake input or the explicitly named local morning time.
A statement about configuring the rule leaves all workers in place.

Run `subscription_switch.py sleep-handover` to resume pending transfers from their native receipts.
For each source worker, verify the pushed commit and resume note, destination eligibility and
the successor's native birth, checkout and pickup before retiring its original owner. If the
destination lacks capacity, access or the matching subscription, keep the checkpoint parked with
its owner and record the cause in the existing obligation. Retain every dirty or unverified worker.
A blocked native permission prompt belongs to the human. Preserve throughput-based running migration
for ordinary balancing. A verified sleep order is the explicit exception.

The practice is an on-call shift handover: written down, never from memory, covering active work,
pending follow-ups and what done means ([GitLab on-call handover](https://handbook.gitlab.com/handbook/engineering/infrastructure/team/ops/on-call-handover),
[incident.io handoffs](https://incident.io/blog/on-call-best-practices-guide-2026)). Each worker also keeps
a durable progress record it re-reads ([Anthropic, long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents)).

**Both modes:**
1. **Brief every live worker** with `hc send`, one brief each:
   - its full remaining scope and Simon's asks verbatim;
   - its standing authority and limits: merges per `references/git-pr-deploy.md` § Stated merges (its
     own PR at its bar, nothing in a hold), no production write or paid call without his word, reports
     to its parent;
   - what done looks like: the sha, PR link or pass table to report.
2. **Record one obligation per open item** in a reconcile:
   `-> open: <next step> | owner: <terminal> | when: <event> | within: <N>h`
   (`references/planning-and-tracking.md` § Delegated and deferred asks). On his return, answer with
   each item done with its evidence, or still open with its owner.

**Mode A, the Mac stays on:** keep it awake while each Mac worker runs, with
`caffeinate -i -w <worker pid>` per worker. Each one ends on its own when that worker exits, so it is never
a standing job.

**Mode B, lid closed, the Mac goes offline:** a closed MacBook sleeps unless it is on power with an
external display, keyboard and mouse ([Apple, closed-display mode](https://support.apple.com/en-us/102505);
[Apple Community](https://discussions.apple.com/thread/251772570)). So mode B never relies on the Mac
staying up:
- **DO pause only the work that needs the Mac; retain other always-on workers, with the verified sleep handover above for the designated bedroom worker.**
- **Move every task that does not need the Mac to the server:** `bin/host_platform.py` and
  `machine_allocator.py place --stage code` decide eligibility. Include eligible items a Mac worker holds
  (web videos, CI waits, gate recording): checkpoint and push each, then hand it over. Start one per free
  remote slot with `worker_launch.py --on <server> --boundary <b>` (it refuses a login of the other
  boundary); write the rest to the server's queue (`references/parallelization.md` § Place tasks across
  machines: `remote-queue/queued/`, claim before start), where finishing workers pull them, so the server
  stays at its slots all night.
- **DO send each server worker an autonomous brief** on top of the both-modes brief:
  - the orchestrator is offline until resume, so it never waits on a reply;
  - never merge or flip a PR ready; the production, paid-call and Simon-only gates still hold;
  - record each Mac-, Simulator- or Simon-only step as `BLOCKED: <reason>` and move on;
  - report a step blocked on a connector the server lacks at once (`DATA REQUEST:` or `BLOCKED: connector <capability>`), not at PR end;
  - append each result to the server's `remote-queue/results.md`, then claim and start the next queued item;
  - clean up its processes, spaces and worktrees at the end.
- **DO run every connector-blocked server step from the Mac before it goes offline:** sweep each server
  worker's `BLOCKED:` and `DATA REQUEST:` lines and `results.md`, run each step the Mac's routes cover
  (read-only prod read outside the quiet window, ticket create, other route-gated steps; every gate holds),
  send the result to the worker and append it to `results.md` (`references/parallelization.md` § Place
  tasks across machines). Never defer it to resume; a credential the server lacks is a question to Simon,
  never a copy.
- **Checkpoint Mac-only work** (simulator and Xcode steps) with Steps 2-3 above: commit and push, and
  record the exact resume step in its obligation.
- **Stop and release Mac stacks and the simulator** (Step 4 and `references/dev-server-hygiene.md`).

TEST: either mode sends one brief per live worker (in `hc` history) and records one obligation per open
item; mode A starts one `caffeinate -w` per Mac worker; mode B leaves no running Mac-only work, and each
Mac-only task has an obligation naming its resume step. After a pause, restart or sleep, every server-eligible
open item has a server owner or a `queued/` file with an autonomous brief, zero server workers were paused,
and every launch matched the task's work or personal login. At pause, zero server items stay blocked only on
a connector the Mac has.

**On resume:** the orchestrator still resumes later to finish Mac-only steps and reconcile the server's
`remote-queue/results.md` and `claimed/` against each obligation.

