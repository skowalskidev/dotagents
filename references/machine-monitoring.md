# Machine status and health

DO use `bin/machine_status.py` as the one collector for the local macOS machine and every machine
from `hc machine ls`. The probe streams over `hc exec --on <name> -i python3 -`; it installs nothing
and makes no remote writes. SSH identity and target come from Herdr, as in
`references/remote-machine-setup.md`. Project cloud data stays in `references/production-monitoring.md`.
Resolve a provider connector before any provider comparison; monitoring machines grants no cloud write.

## Status and history

Simon's words, 2026-12-12: "produce a status like mem usage cpu usage disc usage (how full) etc and produce a nice table in
the terminal".

DO run `python3 ~/.agents/bin/machine_status.py`; `--json` exposes safe metadata, `--cached` reads
saved results, `--no-save` disables local persistence. Linux headline CPU is the latest fresh sysstat
10-minute interval, or a sample lasting at least 5 seconds after startup settles. Print its source,
window and timestamp; retain the 0.5-second instant sample with that label. A stale/missing average
never becomes a zero. Load is 1/5/15-minute with the vCPU count beside it,
RAM used is total minus Linux MemAvailable or macOS free+inactive+speculative pages, and sizes are GiB.
DO count local live native Herdr agent sessions for the headline and allocator. Keep the raw
executable-name count labelled as a lower bound: version-named Claude binaries (for example
`2.1.346`) cannot be found by matching `claude` alone. Attribute agent RSS only to native
foreground PIDs; never classify every `MainThread` or version number as an agent. An unreadable
Herdr listing is unknown in status; the allocator's pre-existing native-name fallback stays a
lower bound when Herdr is unavailable. TEST: host_platform.test.py and machine_status.test.py.
RSS totals overlap shared memory; they are process attribution, not physical RAM accounting.
The table shows agent/build/container RSS, agent count, idle >=2h candidates, uptime, last observed OOM,
inodes, zombies and failed units. JSON includes process PID/name/age/RSS/owner terminal, pressure,
network rates where measured, Docker disk/cache summaries when its local daemon is already available,
authentication alerts and native Claude account identity. Codex account identity stays unknown when
its native status only confirms ChatGPT. Never read out token or keychain values to fill that gap.

DO read existing sysstat `sar` records on Linux for the last 24 hours. Hourly bars show maxima on a
fixed 0-100 scale, with dots for missing hours. Filesystem history requires sysstat filesystem collection;
without it disk history begins with these snapshots. Mac history begins with these snapshots too.
No historical bar is inferred from a current value. Local state under `state/machine-health/` is private:
latest snapshot, seven days of metric samples, thirty days of bounded sanitized log metadata.
No process argv, environment or raw log MESSAGE is printed or saved. Unknown probes stay unknown.

DO cross-check a native reading with `free -m`/`vm_stat`/`sysctl vm.swapusage` and `df` at the same time.
For provider charts compare the same timestamps, timezone, unit and RAM definition. Hostinger's official
metrics endpoint supplies CPU, RAM, disk and traffic series; daily resolution is five minutes, while the
installed sysstat collector here is ten minutes. No Hostinger route was resolved on 2026-12-12, so provider
matching is unverified. A similar baseline or spike is corroboration, not exact provider equality.

## Cadence and findings

Simon's words, 2026-12-12: "periodic logs checkings etc are crucial".

DO use `bin/machine_health.py run --root <workspace> --owner <terminal>` for a read-only pass with
local records, or `--cleanup` to delegate cleanup to the existing reaper. The orchestrator's existing
`obligations.py heartbeat` calls `start_due` only for a driving session: its first event at least two
hours after the previous attempt starts one detached pass. This is event-driven, not a promise to
sample while the orchestrator is inactive. DO let the five-minute watch start a read-only pass too when
none ran for two hours (`bin/scheduled_tasks.py health_pass`; none ran for seven hours on 25 Dec 2026). The allowed `nightly_learning.py run` launchd event also
starts a forced read-only pass before learning, even if quotas skip learning; its existing cleanup
still runs after learning. No new background service is installed.

DO keep one machine-health obligation in the driving workspace, addressed to its orchestrator. New
or changed findings refresh that item; a quiet next window does not erase an unresolved OOM incident.
The owner closes it after triage. Report low available memory, native pressure, swap >=95% used,
disk >=85% (the reaper's 15% free floor, `bin/state_retention.py` FLOOR_FREE), inodes >=95%, new OOM/Jetsam events, errors, failed units, zombies, login gaps and idle
candidates. CPU utilization alone is not an error on a dedicated box. Admission remains owned by
machine_allocator.py/local-capacity.py, separate from these diagnostic thresholds.
`AGENT_MACHINE_HEALTH=off` disables triggers for offline tests and explicit holds.

DO acknowledge a reviewed idle/zombie finding with `machine_health.py acknowledge --machine <name>
--kind idle-candidates|zombies --evidence <private-report.md> --reason "<retention reason>"
--verdict benign|retained --hours 6`. Expect `reviews.json` with an exact identity key and expiry.
Use `retained` for unresolved lifecycle gaps, never a healthy verdict. The snapshot must be at most
15 minutes old; expiry is at most 24 hours. Changed owners, process births, candidate sets, unknown
reads and expiry restore the finding. Raw snapshots and `observed_findings` remain visible;
`suppressed_findings` carries the review evidence. Reviews grant no cleanup authority.
TEST: unchanged reviewed identities do not reopen the obligation before expiry; changed identities,
missing metadata, unknowns, OOM, errors and failed services still alert. This follows time-bounded
matcher [silences](https://prometheus.io/docs/alerting/latest/alertmanager/#silences), without installing Alertmanager.

The existing orchestrator heartbeat starts a detached pass on its first event at least two hours
after the prior attempt, with cleanup delegated to the reaper. The existing nightly job starts a
forced read-only health pass even if learning is skipped; its existing post-learning cleanup remains
separate.

## Periodic triage and cleanup

Simon's words, 2026-12-12: "so you can keep both servers always cleaned out, fresh and at full capacity for current tasks
instead of getting clogged up".

DO compose the collector with the existing reaper's owner rules. A done label or age alone never grants
cleanup. Current agents, pinned roles, live prompts, live task outputs and capacity leases remain
protected; an idle open-PR resume point, obligation owner or dirty-work worker is parked with a resume note
and a queue row, never discarded. Keep transcripts and worktrees recoverable. Orphaned processes
without proven owner ancestry are findings only. Use the guarded orphan path in
`references/dev-server-hygiene.md` § Killing an orphaned worker without minting a new one when its
launch and ended-task evidence exist; the existing cleanup tick runs it on the process's own machine.
DO complete authorized cleanup yourself and verify the next process/zombie snapshot. A denied
cleanup reports its exact action and permission blocker for authorization, never a script to paste.
Never kill by executable name or age.

DO inspect new kernel and systemd OOM events, failed units and journal errors since the last successful
check, plus Mac Jetsam reports and memory pressure. Jetsam can represent a per-process limit; never
attribute it to system-wide exhaustion from the filename alone. Permission failures and truncated logs
are explicit gaps. Reuse `references/production-monitoring.md`'s onset, corroboration and root-cause method.
An incident needing a new config rule runs `/sk:agent-config-update` then `/sk:agent-config-sync`.
Do not add an agent daemon, LaunchAgent or package as an incidental repair.

DO distinguish an empty `journalctl --grep` result (exit 1) from an unreadable journal by probing
the same scope without grep. Keep a denied scope unknown. Query Mac unified logs with explicit
start/end only; retain sandbox denial, permission failure and timeout as separate gaps.
A timeout of the Mac error count alone is no finding, since nothing acts on that count: it stays in the reading and the status table.
TEST: an empty readable user journal creates no unknown finding; sandbox denial never becomes zero.

DO use Jetsam victim/reason metadata, not the largest process, to name the killed process. A recovered
OS daemon's `per-process-limit` event is benign for worker availability only after its replacement PID
is observed. Preserve the incident; an agent victim or `vm-pageshortage` still requires incident triage.
DO classify vanished virtual-interface lookups as benign only with same-time container teardown and
healthy network services. A rejected console login name needs no repair when isolated; repeated login
failures require access triage. Keep event counts and failed-unit checks, including for classified events.
TEST: physical-interface errors, unknown victims and failed services retain their findings; idle age and
zombie state never prove an owner ended. Keep zombies under a live owner until its lifecycle permits cleanup.

## The config's own checks

`bin/config_checks.py run` reads what the config's watchers already know (broken parts, stale background tasks, the night run,
outcomes past their date, the machines, branches waiting to land, commits behind, disk, the database) in about 2 seconds, by
script. It runs the known repairs (new SQL files, a checkout behind main) and keeps one row of open work for a fault that
stands an hour and one for each chat with a refused action that nobody did later. `status` shows the last run without a new one, `list` the commands.
Its `timers` check is red when the hourly cleanup timer of that machine is enabled and not running
(`references/dev-server-hygiene.md`); a Mac, a machine under a sleep order and one without the timer are skipped.
Every machine runs it once an hour by itself: the supervisor's pass (`bin/supervisor.py`, `watch_pass`) starts it in the background,
on a server from the hourly tick that is there already, on another Mac also from the home machine's hourly check
(`session-reaper.py fleet --no-timer`). No timer of its own.
The tick moves into a systemd scope of its own first, since the timer's unit ends every process it leaves behind. The home
machine reads the last check of each server (`far`); none, or one older than 3 hours, is red by the server's name. A server
whose own config folder has no database can't hand its faults over: the home machine puts them into the queue and the open work
in that server's name. `file-rows` is red while a profile's queue, promises, lists and notes stand only in files of a machine
where that profile's record is in its database already.

What still stands goes into one queue for all machines, `bin/config_repair.py` (`task` rows of area `config-repair`, one row per fault):
1. It only watches until a whole day has passed and it wrote down three different faults, 7 days at most. After that `work` starts one agent on the oldest fault, at home, for at most 5% of the week's limit.
   The config's own login pays first. With `"configRepairLogins": ["<profile>"]` in `identity.local.json` that profile's login pays while
   the own one is at its stop or its share: each has its own 5%, and a fault that names another profile's work never goes to it.
   The nightly learning of that profile's chats counts in the same 5% (`references/session-performance.md` § Nightly learning).
2. The agent finds the cause first, repairs it on a branch `config-update/repair-*` with its test, adds the fault to
   `contracts/past_faults.json` and stops. The live config Sub-orchestrator is told
   in one line, once per head (`state/config-repair/ready.json`). It or the nightly run lands it under the usual checks.
3. After 2 tries the fault stands as an open row with its reason. After two harmful changes in 7 days nothing starts until somebody looked.
4. An idea is a trial: `trials/<name>.json` names its question, measure, days and cases before `trial start`; no better at the end = taken back.

Refused work is read from the transcripts by `bin/blocked_work.py report`. DO close its row with one of four ends: `done:` the same result by an
allowed way, `not needed:` why, `right:` the refusal was right, `repaired:` its cause. DON'T get a refused action done with another tool.
TEST: `python3 bin/config_repair.py numbers` and the nightly line name what was found, repaired, open and refused.
The hourly check `refused` opens a row only for a chat that stopped right at a refusal, and closes it when the chat goes on: who is refused
reads why and takes another way or says so (31 Dec 2026: 37 rows waited for a person; in the 31 read one by one no work was lost).
A reply held at its end and a call paused for a lookup refuse nothing.

DO read `unknown` as "nobody knows": look at its reason, repair the reading, and take no other step on it.
DO let a job that must run once per profile take its turn first (`turn_take` in `supabase/SCHEMA.md`) and write its result with
the number it got. A function that changes something under a turn calls `config.hold_turn` first, so a machine that slept past
its end is refused where the change happens.
DON'T remove an older timer because this runs. NUMBER: 3 days side by side with zero things missed here, then Simon's word on
the timer that replaces them. TEST: `state/checks/changes.jsonl` holds every item the older watcher reported in those days.

## Practice check, 2026-12-12

The choice is native probes and existing history versus a new monitoring service or terminal dependency.

| Source | Adoption signal | History / display | Use here |
| --- | --- | --- | --- |
| [Linux procfs](https://www.kernel.org/doc/html/latest/filesystems/proc.html) | Kernel owner | Native counters | Live Linux data |
| [Apple Activity Monitor](https://support.apple.com/en-ie/guide/activity-monitor/actmntr34865/10.14/mac/15.0) | Platform owner | Memory pressure | Mac admission/triage |
| [sysstat](https://github.com/sysstat/sysstat) | 3.4k stars; installed on both boxes | sar/sadf history | Reuse sar |
| [node_exporter](https://github.com/prometheus/node_exporter) | Prometheus; 14k stars | Exporter; needs time-series storage | No new service |
| [Netdata](https://github.com/netdata/netdata) | 81.9k stars | Agent and dashboards | No new service |
| [Glances](https://github.com/nicolargo/glances) | 34.1k stars | Cross-platform terminal/server | Broad alternative |
| [Rich](https://github.com/Textualize/rich) | 58.1k stars; Textualize | Terminal tables | stdlib text suffices |
| [Hostinger metrics](https://github.com/hostinger/mcp/blob/main/types.d.ts) | Provider's own API | Daily 5m CPU/RAM/disk/traffic | Exact chart source, access unverified |

Five product rows describe five different roles, not a vote for interchangeable tools. Three collection
products (sysstat, node_exporter, Netdata) separate collection from historical storage. Native probes plus
existing sysstat meet this task without a new service. Glances is the mainstream interactive alternative;
Rich is the mainstream rendering alternative. Their extra installation is unnecessary for a static table
and Unicode bars. A requirement for continuous sub-minute history would change this choice and need an
explicit service/setup decision. Independent judges remain queued during draft mode.

DO reserve memory before work grows, as [Bazel local resources](https://bazel.build/reference/command-line-reference#flag--local_resources)
and [Kubernetes node pressure admission](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)
do. [systemd resource control](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html)
uses MemoryHigh for throttling and MemoryMax as the final bound. Existing dedicated-box caps and per-job
scopes remain in place; new work waits only while available memory is under 1 GiB. No finite
admission policy guarantees that an arbitrary unmanaged process can never be killed.

DO read usage over days with `python3 ~/.agents/bin/usage_history.py summary [--days 7]`: per machine per UTC day,
ten-minute bins, CPU/RAM/load p50/p90/p99, idle/band/saturated/starved shares, a CPU histogram, admitted and
queued counts and queue wait. The nightly run saves it to `state/machine-health/usage-summary.json`.

DO use `host_platform.linux_cpu_average` for both the headline and allocator input. The allocator's
existing conservative smoothing consumes that average, not probe startup noise. A Linux queue at
or above 1.5 load per vCPU for one minute and 1.0 for five minutes refuses another launch,
including on full-budget workers; productive 100% CPU with a queue near its cores still runs.
TEST: `host_platform.test.py`, `machine_status.test.py` and allocator FullCpuBudget replay a 38%
10-minute average versus a synthetic 98.7% short-sample contrast, load 15.8/8.9/5.3 on four vCPUs, and the settled fallback.
Provider charts must be compared at the same timestamp; a delayed panel cannot corroborate now.

Corroboration on 2026-12-14: the supplied 60-second CPU average was 98.7% busy while the latest
sysstat ten-minute value was 38% (the preceding values were 65, 12, 30, 19, 47 and 36%). These are
different windows, not contradictory readings. The provider's day chart lagged about 45 minutes;
its historical agreement did not corroborate the current instant. Keep that distinction in reports.
