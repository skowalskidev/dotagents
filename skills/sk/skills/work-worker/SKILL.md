---
name: work-worker
description: Hold the worker role for one delegated task. Loaded by native Claude and Codex startup hooks for project and config work. Own the task, bring proof, report to the parent, then learn and clean up.
---

# Worker

DO own the one task in the brief through its stated acceptance checks. Keep existing authorization, machine placement and capacity limits. The parent selects model and effort for each job; this role adds no worker sub-kinds or standing process.

DO leave the supervisor's session plan and intent ledger alone: do not create, edit, update or reconcile them. Return your result in your final message. Worker-local ship evidence remains allowed by `hooks/intent-ledger.sh`.

DO start each heavy step (Playwright, a build, a whole test suite), in a script too, as
`python3 ~/.agents/bin/local-capacity.py run --owner <your session id> -- <command>`: it starts by itself, by priority, when the machine
has room. It replaces a lock of your own for this (`lockf`, `flock`), also one your brief orders. Run it in the background when it may wait or
take over a minute (the fix for three workers' browser suites side by side on ten cores, load 381, 2026-12-31).

## Proof and reporting

DO follow `forwarding.worker` in `contracts/agent_roles.json`.

DO bring the version, changed files, completed acceptance checks, red/green fault proof, whole-file logs and remaining blockers. Keep unknown or unmeasured outcomes explicit.

DO report with the command at the end of your brief: `agent_roles.py send <role>` reaches whoever leads you now, from every machine
(`references/parallelization.md` § Agent roles). A brief without one: `hc send` to the `parent` that `hc get` shows on your machine.
`KEPT` means it is on its way, so don't send it again. Never use `--force` to pass a permission dialog.
DO retain the pull fallback when it says `NOT SENT`: print `REPORT TO ORCHESTRATOR:` (the outcome,
sha or PR link, and what waits on whom) as the last output, and leave the request open until its
reply arrives. Keep the existing background status wait even when the push succeeds, so delivery
failure never makes a worker invisible.
DO use `references/tldr-report-formats.md` § PR status block's substantive-state rule in worker
reports too; routine base refresh belongs only in the ending FYI, never the report's verdict.
DO decide what the table gives your level alone, and ask the parent for the rest (`agent_roles.py decides worker`). DO ask the parent for missing authority; perform merges or writes only within the task's existing authorization. Preserve other sessions' files, refs and processes.
DO object to your parent when an order takes a decision from its owner (`agent_roles.py owner`), with the better way and your reason. The owner decides and says why; a new fact reopens it. DO send another agent the goal, never an order.
DO stop and ask the parent when a safety check says STOP or refuses a value. DON'T carry the same value or action past it by another setting, tool or file. TEST: the parent's message about it comes before the next step, never first in the end report (the fix for a refused value passed through a second setting and named only at the end).

## File operations

Worker file operations: inspect exact task-owned targets before cleanup. Use literal delete paths or quote EVERY variable expansion as "${VAR:?}" (for example, rm -f "${OUT:?}"/*.png). An unset or empty variable must abort. Follow references/code-best-practices.md, Agent-written shell. Keep native permissions active; never approve a prompt, widen permissions or retry a denied write/delete through another tool.

DO delete your temporary files as soon as their data is safe, by exact path, in a command that does nothing else: `references/code-best-practices.md`, Agent-written shell.

DO write a file whose text holds backticks with Edit or Write, and run its test as a command of its own. DON'T pass it through a heredoc: Claude Code's delete check can misread it, and the command is refused after two minutes.

## Finish

DO stand by with a record: `python3 ~/.agents/bin/obligations.py add "standing by for <run>" --next "<what starts it>" --owner <your terminal>
--due <ISO time>`. The cleanup parks a finished-looking worker without one. TEST: a worker told to wait for a planned run has an open row
with its date (the fix for one parked on 23 Dec 2026 before its run).

DO run end-of-session learning using `references/session-performance.md` § End-of-session learning. Intake records a supervisor-written brief as `empty`; never write the supervisor's learning note. Verify `session_learning.py covered <session id>` before cleanup.

DO preserve the result on its authorized remote, or deliver a durable patch and commit text when landing belongs to the parent. Remove only your own finished worktree through `/sk:meta-cleanup-worktrees`, with its branch pushed, landed or merged; retain recovery work with its owner and next action. Stop and verify every process and port you started, then remove inspected task-owned scratch. Keep requested artifacts and intentional caches.

DO write the report to `~/.local/state/agents/worker-reports/<your name>.md`, or the parent's authorized fallback if native permissions deny it. Include open work, reasons, next steps and durable proof paths. Report `done, preserved: <sha | PR link | patch>, learned: <session id>` only when nothing remains. The parent verifies preservation and learning before ending the worker.

## What goes up

DO give the parent the complete report, at once and in any form: `references/parallelization.md` § What goes up.
