---
name: monitor-machine-status
description: "Show machine status for every server and the local Mac: CPU usage, RAM, swap, disk usage, load, uptime, agents and stale sessions in one terminal table, with 24 hour sparklines. Use for 'server status table', 'machine status', 'how full are the machines', 'show CPU RAM disk', or 'show the histogram'. Uses native macOS/Linux probes and existing sysstat history; missing data stays unknown. Read-only; never kills a terminal."
---

# Machine status

Read `references/machine-monitoring.md`. Run `python3 ~/.agents/bin/machine_status.py` on the
orchestrator. Expect one row per Herdr machine plus the local Mac, followed by four 24-hour sparklines.
Use `--json` for metadata, `--cached` for the saved snapshot, and `--no-save` for a read without local records.

Show the table and sample time. CPU is a short raw sample; RAM is total minus available/reclaimable,
GiB is binary, and native sysstat history may differ from provider definitions or aggregation windows.
Never infer zeros from missing data or claim provider parity without a time-aligned provider reading.
Stale sessions are candidates, not authorization to kill. Route incidents to
`/sk:monitor-machines-health-periodic`; the shared reference owns triage and cleanup.
