# Before your last report and the cleanup

Generated from `CLAUDE.md`, `rules/*.md` and `contracts/rule_map.json` by `python3 bin/config_text.py map --refresh`; change the rule, not this page.

## From `CLAUDE.md`

  - `session-performance.md` — after-task reports, bounded measurements, the all-sessions aggregate pass, asynchronous coordinator review, the shared native typed-message reader (`bin/typed_messages.py`), the per-session learning record every cleanup waits for, state retention (ledgers, plans and scratch compacted into an archive), the transcript index every hook reads instead of re-parsing a multi-day transcript, the config event log every scoreboard and health finding is derived from (`bin/config_events.py`), and the local-evidence stage every config change runs (`bin/config_evidence.py`; the land check refuses a landing without its `Evidence:` and `Practice:` lines).

## From `rules/process.md`

### How to work — orchestration & process / Clean up after yourself — no residual processes or scratch artifacts

Leave nothing persistent on my machine that I didn't ask for. When a task is done:
- **Track every process/server/port you start, and shut them ALL down at task end.** List anything
  backgrounded (`references/dev-server-hygiene.md` § Track what you started), then kill each and VERIFY it's gone.

  TEST at hand-back: recorded owned PIDs/groups are stopped and their ports are free.
- **Remove scratch files and each worktree, container and simulator you made** (evals, temp data) once
  used; keep intentional artifacts, build caches and the warmed `agent` simulator (released, never deleted).
  `references/dev-server-hygiene.md` § Track what you started; the learn-first net is `bin/session-reaper.py`.
- **DO close every branch, workspace and Herdr space created or adopted by this task before hand-back.** Record
  separate local-ref, remote-ref and workspace dispositions, branch-only refs included. Remote deletion
  alone never completes cleanup. Use `/sk:meta-cleanup-worktrees` and its task-owned ref-only closure;
  this is not a repo-wide purge. Preserve unique work and durable outcomes:
  `references/planning-and-tracking.md`. TEST: zero owned refs or paths lack verified removal or a
  protected/active/recovery/blocked reason, owner and next action.
- **Verify cleanup against the underlying storage, not the tool's own listing;** present-but-unlisted is
  residue. Cases: `references/dev-server-hygiene.md`.

## From `rules/self-healing-config.md`

DO run config learning once, at the session's end: unasked when nothing needs Simon, else on his go (`references/session-performance.md`
§ End-of-session learning, `/sk:agent-config-self-optimize-analysis-after-run`), never per task batch;
no cron or watcher but `references/session-performance.md` § Nightly learning. Urgent: § Two lanes.
