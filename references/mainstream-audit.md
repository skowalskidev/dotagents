# Mainstream audit: our scripts against the packages and OS facilities that do the same job

The standing inventory behind `references/code-best-practices.md` § Mainstream first. Read it before
writing or extending a script in `bin/` or `hooks/`: if the job is listed, start from the verdict.
Audited 2026-12-11 (Simon: "make my config do an audit and use libs and packages ... mainstream popular
ones not niche virus ones"), after a 7.3 GB Linux box ran out of memory because `bin/local-capacity.py`
checked memory only when a job started. Adoption numbers were read that day from each project's GitHub
API (stars, last push) and from pypistats.org / api.npmjs.org (downloads).

Constraint that decides most rows: config Python runs stdlib-only under whatever `python3` the host has
(`dotfiles/Brewfile` is the dependency list), and every hook must start in well under a second. A pip
package is therefore cited, not imported, unless the row says otherwise.

DO update a row when its script changes job or a follow-up lands. TEST: every row names a primary link.

## Table

Simon's words, 2026-12-11: "make my config do an audit and use libs and packages to but mainstream popular ones not niche
virus ones".

| Our script | What it does | Mainstream option | Adoption | Verdict |
|---|---|---|---|---|
| `bin/local-capacity.py` (heavy leases) | Admits heavy jobs by a memory and load check at start | cgroup v2 limits via `systemd-run -p MemoryMax=` [1]; GNU parallel `--memfree` / `--memsuspend` [2] | systemd 17.1k stars, the init system of every major Linux distro; GNU project | **Wrap** on Linux, owned by the `config-update/dedicated-box` branch (cgroup limits). A start-time check cannot stop a job growing later; the kernel limit can. Not touched here. |
| `bin/pr-ci-wait.py` | Waits on a PR's CI for one head sha | `gh pr checks --watch --fail-fast` (exit 8 = pending) [3] | cli/cli 47.6k stars, GitHub official | **Keep.** It exists for the cases `--watch` reads as done or waits on forever: a CONFLICTING PR (no run starts), no run yet for the sha, a moved head, a late-registering workflow. Follow-up: call `gh pr checks --watch` for the steady pending phase instead of its own sleep. |
| Retries in `bin/pr-ci-wait.py` `gh_json`, `bin/health-pulse.py` `http` | Retry transient 5xx/429 with linear backoff | tenacity [4]; urllib3 `Retry` | tenacity 8.8k stars, 437M PyPI downloads/month, Apache 2.0 | **Keep** (stdlib-only). Follow-up: one shared stdlib retry helper with tenacity's semantics (exponential backoff, jitter, honour `Retry-After` per RFC 9110) instead of two copies. |
| Validators in `bin/connector_registry.py`, `bin/workflow-dashboard.py`, `bin/mockup-build.py`, `bin/screenshot-report.py`, `bin/monitoring_only.py`, `bin/machine_allocator.py` | Check the shape of JSON records | python-jsonschema [5] | 5.0k stars, 726M PyPI downloads/month | **Keep.** Most checks are cross-field policy (boundary, scope, route rules) that JSON Schema states badly; a pip dep in every hook breaks the stdlib constraint. Follow-up: a `*.schema.json` for the plain shape checks if a second consumer (an editor, CI) needs them. |
| File locks in 12 `bin/*.py` (`fcntl.flock`) | Serialise writers of a shared state file | `flock(2)` itself; py-filelock [6] | OS facility; filelock 994 stars, 653M downloads/month | **Keep**: already the OS facility. Follow-up: one shared `with locked(path)` helper instead of 12 inline copies. |
| `bin/scheduled_tasks.py` | Survives a session restart for a promised timed resume | launchd `StartCalendarInterval` / systemd timers `Persistent=true`; anacron | OS facilities | **Keep.** `rules/process.md` forbids new persistent background processes; it already copies the anacron/`Persistent=true` catch-up semantics and cites them. |
| `bin/port-slot.sh`, `bin/port-registry.sh` | Gives each worktree a stable lane of dev ports | Bind to port 0; get-port [7]; portfinder | get-port 38M npm downloads/week; portfinder 20M/week | **Keep.** A random free port changes every boot, and the lane must stay stable for a browser tab and Simon's phone. Reconciles against `lsof`, the OS truth. |
| `bin/kill-orphan-workers.sh`, process-group teardown | Finds and stops orphaned framework workers | Process groups (`setsid`, `kill -- -PGID`); tini / dumb-init in containers [8] | POSIX; tini 11.3k stars, dumb-init 7.3k | **Keep.** Already uses process groups; tini/dumb-init are PID-1 shims for containers, not a fit for a dev Mac. |
| `bin/state_retention.py` | Compacts closed records of state files into a gzip archive | logrotate [9] (Linux), newsyslog (macOS) | logrotate 1.6k stars, shipped by every major distro | **Keep.** logrotate rotates whole files by size or age; this keeps open records live and moves closed ones, a semantic logrotate lacks. It cites logrotate and Kafka compaction. |
| `bin/session-reaper.py`, `bin/merged_branches.py` | Remove finished worktrees and merged branches | `git worktree prune`, `git fetch --prune`, GitHub "Automatically delete head branches" | git and GitHub official | **Keep**: both already call these and add the gates git lacks (open PR, live session, unique commits, squash merges `git branch --merged` cannot see). |
| `bin/repo_freshness.py` | Fast-forwards idle main checkouts | `git fetch` + `git merge --ff-only`; `git maintenance` | git official | **Keep**: a thin wrapper over the git commands, with their docs cited. |
| `bin/transcript_index.py` | Reads a growing transcript from the last byte offset | Filebeat / Fluent Bit tail registry semantics | Elastic and CNCF projects | **Keep**: a 244-line stdlib port of the registry idea; running a log shipper per hook call would cost more than it saves. |
| `bin/health-pulse.py` statistics | z-scores and Poisson tests on daily signals | `statistics.NormalDist` (stdlib), SciPy | Python stdlib; SciPy | **Keep**: `math.erfc` is the textbook two-sided p-value and matches `NormalDist`; no SciPy for two formulas. |
| `bin/machine_allocator.py`, `bin/work_queue.py` | Place and queue agent tasks across a few machines | Nomad, Kubernetes, Celery / RQ | large, official-backed | **Keep**: a cluster scheduler for 2-3 personal boxes is heavier than the job; out of scope for this change (load logic owned elsewhere). 2026-12-25: [Pueue](https://github.com/Nukesor/pueue) has group limits and a hand-set order on one machine, [Kueue](https://kueue.sigs.k8s.io/docs/overview/) quota and priority inside a Kubernetes cluster; neither counts open PRs over the machines. |

## Evidence

1. systemd.resource-control: `MemoryMax=` "Specify the absolute limit on memory usage of the executed processes in this unit" (https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html); repo https://github.com/systemd/systemd
2. GNU parallel `--memfree`: "If less than size bytes are free, no more jobs will be started"; below half, "the youngest job will be killed ... and put back on the queue" (https://www.gnu.org/software/parallel/parallel.html)
3. `gh pr checks`: `--watch` "Watch checks until they finish", `--fail-fast`, exit 8 "Checks pending" (https://cli.github.com/manual/gh_pr_checks)
4. tenacity: "an Apache 2.0 licensed general-purpose retrying library" (https://tenacity.readthedocs.io/en/latest/; https://github.com/jd/tenacity)
5. python-jsonschema (https://github.com/python-jsonschema/jsonschema; https://pypistats.org/packages/jsonschema)
6. py-filelock (https://github.com/tox-dev/filelock; https://pypistats.org/packages/filelock)
7. get-port (https://github.com/sindresorhus/get-port; https://www.npmjs.com/package/get-port); portfinder (https://github.com/http-party/node-portfinder)
8. tini (https://github.com/krallin/tini); dumb-init (https://github.com/Yelp/dumb-init)
9. logrotate (https://github.com/logrotate/logrotate)

## Top findings

1. The one real failure (the OOM) came from admission by a start-time check where the OS offers a hard
   limit (cgroups) and GNU parallel offers a running check; that fix is on `config-update/dedicated-box`.
2. Nothing else replaces cleanly: most scripts already wrap the official tool (git, gh, flock, lsof) and
   add the gates it lacks, and the stdlib-only rule keeps tenacity and jsonschema as cited semantics.
3. The duplication is ours, not missing packages: two retry loops and 12 inline flock blocks each want one
   shared stdlib helper (follow-ups above).

## A ready-made orchestrator instead of ours, or beside it? (asked 20 Dec 2026, read 27 Dec 2026)

**Verdict: none now, neither instead nor beside.** Two that hand out work at once would give one task to two agents.
| Tool | Stars, last push | What its own page offers | What its page does not name |
|---|---|---|---|
| [Orchestrator.inc](https://github.com/OrchestratorInc/agent-orchestrator) | 16.2k, 26 Dec 2026 | One main agent, a worker per piece in its own worktree, failed checks go back to that worker, one board | Work and personal kept apart, a balance over several subscriptions, several machines as one pool |
| [Gas Town](https://github.com/gastownhall/gastown) | 19.2k, 18 Dec 2026 | A coordinator, mailboxes, handovers, 20 to 30 agents, work kept in Git | the same three; new work now lands in its successor Gas City |
| [Symphony](https://github.com/openai/symphony) | 28.7k, 15 Sep 2026 | Runs per ticket with proof of work | the same three; it calls itself an engineering preview |

Taken from them: the worker per worktree, the check that goes back to its owner, and work kept outside the chat are here already.
**DO look again when one of them names several machines and several subscriptions on its own page,** or when keeping our own costs more
than three repairs a week. TEST: the reading is newer than the last time somebody asked.
