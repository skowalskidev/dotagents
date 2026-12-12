---
name: monitor-machines-health-periodic
description: "Periodic machine health check and fix loop for every server and the local Mac. Use for 'periodic machine health', 'check machine logs', 'keep machines cleaned out', 'are processes crashing', or 'check OOM and memory pressure'. Reads the shared status collector, OOM/Jetsam/error metadata, failed units, stale workers and logins; routes findings to one orchestrator obligation and reuses owner-safe cleanup. Recurring config defects go through config-update and config-sync."
---

# Periodic machine health

Read `references/machine-monitoring.md`, `references/remote-machine-setup.md` and the onset and
corroboration method in `references/production-monitoring.md`. Reuse
`/sk:monitor-machine-status` and `bin/machine_status.py`; do not create another collector.

Run `python3 ~/.agents/bin/machine_health.py run --root <orchestrator workspace> --owner <terminal>`.
Expect a saved health report and one obligation for unresolved findings. This form reads only and
writes local records. Add `--cleanup` only when the current task authorizes owner-safe cleanup;
expect the existing reaper to decide every removal, with no direct kill by this skill.

The existing orchestrator heartbeat starts a detached pass on its first event at least two hours
after the prior attempt, with cleanup delegated to the reaper. The existing nightly job starts a
forced read-only health pass even if learning is skipped; its existing post-learning cleanup remains
separate. No new LaunchAgent, daemon or Linux timer is added.

Inspect `state/machine-health/health.json`, `latest.json` and `events.json`. Pin onset and a proven
cause for each real incident; a Jetsam report or idle count alone is not a root cause. Keep unknown
reads visible. Reap only through the existing owner gates, measure memory before/after a cleanup,
and preserve open PR resume points and human holds. Repair a recurring config defect with
`/sk:agent-config-update` then `/sk:agent-config-sync`; no paid call, credential repair or production
write is authorized by a health finding. Route anything needing Simon into the one obligation.
