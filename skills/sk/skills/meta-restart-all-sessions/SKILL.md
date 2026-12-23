---
name: meta-restart-all-sessions
description: "Restart every Claude terminal on every machine, the Orchestrator included, onto the updated Claude Code and the configured model and effort, with one command, no questions and no lost work: each keeps its terminal address, name and conversation, and is verified from its own transcript. Use for 'restart all sessions', 'restart every terminal including this one', 'restart the claude terminals too to update', 'switch all sessions to the new model', 'move everything to opus', 'they don't have the new model', or 'apply the Claude update everywhere'. One slow terminal is bin/session_rotate.py rotate; a reboot is /sk:work-checkpoint-wrap-up-safe-to-reboot-resume."
---

# Restart all sessions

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

TEST: the hand-back shows one row per terminal of the dry run, each `OK` or with its named reason, and every address
is the one it had before.

Mechanism and limits: `references/agent-hosts.md` § Restart the whole fleet.
