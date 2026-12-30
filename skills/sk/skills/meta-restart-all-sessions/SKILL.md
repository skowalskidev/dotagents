---
name: meta-restart-all-sessions
description: "Restart every Claude terminal on every machine, the Orchestrator included, onto the updated Claude Code and the configured model and effort, with one command, no questions and no lost work: each keeps its terminal address, name and conversation, and is verified from its own transcript. Use for 'restart all sessions', 'restart every terminal including this one', 'restart the claude terminals too to update', 'switch all sessions to the new model', 'move everything to opus', 'they don't have the new model', or 'apply the Claude update everywhere'. Also for 'restart so all have the new config' and 'who still needs a restart'. One slow terminal is bin/session_rotate.py rotate; a reboot is /sk:work-checkpoint-wrap-up-safe-to-reboot-resume."
---

# Restart all sessions

## When a restart is needed

Only for a part that a process reads once, at its start. Which parts those are is data: `PARTS` and `SETTINGS` in
`bin/rules_reread.py`; the sources and measurements are in `references/agent-hosts.md` § What a running session reads fresh.
Changed rules reach running sessions and their subagents as lines, without a restart.

## What happens by itself

Off until it is switched on once: `python3 ~/.agents/bin/session_rotate.py by-itself --on`. While off, a landing only writes
whom it would restart and why to `~/.agents/state/quota/restart-reports/by-itself.md`. Once on, after a landing's full check
is green:

1. It waits 10 minutes for the next landing, 60 at most, so several landings are one restart.
2. It compares what each Claude and Codex session on every connected machine started with against what is there now, and picks
   the Claude sessions that differ. An update alone restarts nothing. Codex sessions are named and left running.
3. One at a time: workers, then leads and the Reviewer, then the Orchestrator, the session that landed last.
4. Before each stop it looks at that session, and once more just before the signal. It waits on: an open dialog; anything in
   the prompt box but nothing or the dim `Try "…"` hint; a message typed in the last 10 minutes; a build, simulator or test
   run; a background shell, monitor, helper or Workflow agent that still runs; a `/clear`; settings it cannot read. That one
   is named with its reason and the next one goes. It may be asked once, after an hour, to save its work and may decline.
5. It comes back with its own model, effort, permission mode and added folders. The subagents it had are named in its first
   message. Continue each with SendMessage.
6. After each start it checks version, model, effort, the config it holds, its timers and its parent, then that the
   five-minute observer reads it again. A failed check stops the pass until `by-itself --on`.

What waited, and a machine that was away, is tried again by itself at a later turn of the Orchestrator. The session's lead
gets one line: at once for what only Simon or the session can clear, after a day for the rest. A session is restarted by
itself at most once in 6 hours. While one stands at its shell, messages to it are kept and go out by themselves once it is back.

- **See it:** `python3 ~/.agents/bin/machine_allocator.py status` prints `needs-restart=<n>` per machine with the reasons (goal
  0). `python3 ~/.agents/bin/session_rotate.py by-itself --dry-run` lists every session; the last pass is
  `~/.agents/state/quota/restart-reports/by-itself.md`.
- **Pause it:** `python3 ~/.agents/bin/session_rotate.py by-itself --off "<why>"`; back on with `--on`. While it is off the
  command below keeps working.
- **When one fails a check:** a live lead gets the reason and nothing else is started; a session left at its shell is still
  taken up again, also by the five-minute tick. Do step 4 below for it, then `by-itself --on`.
- **Undo a config that broke sessions:** `--off`, take the landing back (`/sk:agent-config-sync`), then `--on`: the sessions that
  took the bad config differ again and restart onto the good one.

## Restart all by hand

Simon's order to restart is the approval: DO run it at once, ask nothing, checkpoint nothing by hand.

1. Run from any terminal on the home machine:

   ```bash
   python3 ~/.agents/bin/session_rotate.py restart-all
   ```

   It prints the driver's pid and the report path. It updates Claude on each machine, restarts every
   terminal in parallel, then the Orchestrator and the calling terminal last. A new model family
   ("move everything to fable") adds `--model fable`; dispatched workers keep their own tier.
2. **End the turn right there.** The driver runs outside every session and restarts this one too; more
   work in this turn is cut off after 180 s.
3. The session resumes by itself with a `[from session-rotate]` prompt. Re-arm what that prompt lists.
   When `restart-all finished: N of M` arrives, read the report and give Simon its table.
4. Fix each row that is not `OK`, then report:
   - `FAILED` with a command: run `restart-all --only <name>` once; it finishes a terminal left at its shell.
   - `CHECK` naming the five-minute observer: run the command it prints from the Orchestrator's own shell, then
     confirm a new `observation-sample` row in `state/orchestrator-log.jsonl`.
   - `WAITS`: text stands in its prompt box. Send or clear nothing; run `--only <name>` once the box is empty.
   - `CHECK` naming timers: do in that session what the row says.
   - Any other `CHECK`: read that terminal; a wrong model or effort goes through `--only <name>` again.
   - `nothing was restarted`: a rotation or subscription migration was running; run the same command again.
   - A machine listed as NOT restarted: reconnect it (`hc machine ls`), then rerun with `--only` its names.
   - A Claude process outside Herdr: name it to Simon with the one step, type `/restart` in it.

5. For every Codex session resumed by hand (`restart-all` leaves Codex running): after its first message, read the
   screen once (`hc read <terminal>`). The turn runs: done. The prompt is empty and no turn started: send the same
   message once more. Text stands in the prompt: send nothing and read again. `session_rotate.py rotate` does this by
   itself. Codex can swallow the first input after a resume (seen 2026-12-24).

DO say "restarted" only for a row marked `OK`: version, model and effort there come from what the new process
wrote. DON'T close a terminal and launch a fresh worker, send `/exit` with `hc send`, or start work while the
restart runs: launches answer 75 until it ends.

Preview without touching anything: `restart-all --dry-run` lists every terminal, its method and what it moves to.

TEST: `by-itself --dry-run` names every live session, each with `not needed`, `would restart` or its reason.
TEST: the hand-back shows one row per terminal of the dry run, each `OK` or with its named reason, and every address
is the one it had before.

Mechanism and limits: `references/agent-hosts.md` § Restart the whole fleet.
