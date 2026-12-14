---
name: setup-remote-machine-copilot
description: Guided co-pilot to set up a remote Linux machine (VPS, cloud VM, spare box) as an agent box that does real work on this config. Does every step it can over SSH and hands Simon one numbered block for the human-only ones (logins, sudo, a blocked installer). Covers SSH key login over the tailnet, Herdr remote machine and spaces, GitHub and git identity, Claude Code and Codex on their subscriptions, this config and its skills, the repo's pinned runtimes, then verifies with the CI gates, an agent end-to-end check, online research, subscription status and a load benchmark. Use for "set up the remote server", "set up a new machine for agents", "make the server do work", "is the remote fully set up", "give the server what it needs", or "check the remote box uses my config". The deep how-to is references/remote-machine-setup.md.
argument-hint: "[ssh alias or host] [repo to clone]  — no arg = check the machines Herdr already knows"
---

# Set up a remote machine as an agent box

The method, commands and per-step TESTs live in `references/remote-machine-setup.md`. Read it
first; this file only orders the run.
Apply its § Setup learnings: record findings open during setup and fold them in together after the
whole verification passes.

## Step 0 · Open the record and survey

- Apply `rules/living-plan.md`: one plan item per section of the reference, each with its TEST.
- Read the current state before changing anything: `hc machine ls`, `herdr-app ls`, and over
  `ssh <alias>`: OS, `~/.agents` HEAD and status, `~/.claude` links, `claude`/`codex`/`gh` versions,
  `gh auth status`, `agent_runtime.py subscriptions`, `codex sandbox -- /bin/echo ok` (needs `bubblewrap`
  on Ubuntu 24.04+, reference § 4), runtime versions. Mark each section done,
  partial or missing.
- With no argument, run this survey on every machine Herdr knows and report it as the pass table.

## Step 1 · Front-load Simon's block

- Join every remote to Tailscale at setup start (§ 1 in the reference), retaining OpenSSH keys;
  front-load its login URL and trusted-device key-expiry step. Register the verified MagicDNS name.
- Detect startup risks before the human block (§ Startup detection in the reference).
  Safe cloud/wired hosts need no new network repair or reboot. Only a documented affected Linux
  worker uses preflight `--startup-risk`, which front-loads its exact reboot grant; encryption
  requiring human unlock stays explicit and is never disabled. Do not assume a Wi-Fi laptop uses
  desktop NetworkManager: inspect its actual renderer first.

Follow the reference's § Run order: preflight, config clone and the user-space script first, then
Simon's two-line block, his only steps on the box (the sudo + login `ssh -t` line running the ONE root
script that covers the box's whole capability profile, whose sudo script also keeps the box from ever sleeping per reference § 1b, and the `additionalDirectories` line) plus any
preflight FIX lines. Walk the sudo line like the `additionalDirectories` step: the exact
`ssh -t` line the preflight prints as `Simon's line` (checksum-pinned; drop the login part for a box
already logged in), its expected `remote-box-sudo: done: suspend.target masked, console-tmout TMOUT=60, printk 3, profile performance, ...`,
then your own verify run of the reference's § 7 rows 6c and 6d (never sleeps, screen blanks at 60 s,
the woken console asks for a password). Collect every human-only step the survey shows is missing (the reference's § Ground rules lists the
kinds) into ONE numbered block with the exact command and its expected result. Verify `ssh <host> 'command -v codex claude'` (non-login) prints both, else install the
launchers (reference § 4). Always include the
`additionalDirectories` step from the reference's § 4 (the exact `! ssh <host> ...` line, its expected
output, then your verify run). Simon runs it himself; never apply it for him. Ask the machine's role
in the same block (`worker` by default, `orchestrator` only to move the role) and set it with
`machine_allocator.py register --role` or `set-role` (`references/parallelization.md` § Machine roles). Send it once, then
keep doing every step that does not depend on it.

## Step 2 · Run the sections in order

Reach it, register it with Herdr under the box's own `hostname -s` unless Simon names it (reference § 2), GitHub, both agents, this config, runtimes. Run each section's
TEST right after it; fix and rerun a failing one before the next section. Record each section's
evidence in the plan.

Install no production key or personal connector on the remote: a read it lacks goes to the home
machine as a `DATA REQUEST:` (`references/connectors-setup.md` § Remote data requests).

## Step 3 · Verify and hand back

Run the reference's § Verify before calling it ready, every row, in a child terminal on the machine
(`worker_launch.py --on <machine>`, reference § 2), so it nests under the launching agent in Herdr,
with every job placed as `place --setup`: the machine stays in `setup` and takes no regular work until
`machine_allocator.py set-state --state ready --pass-table <table>` accepts the all-PASS table.
Hand back the pass table, the task kinds that stay on the local machine and why, and the terminal
address. Remove throwaway commits, scratch files and `vmstat`; end the verify terminal (`hc kill`)
once its rows are recorded (`references/parallelization.md` § Herdr spaces).
TEST: the hand-back has one row per verify check with its evidence; nothing was called ready on a
row without evidence; no regular task was placed on it before `set-state ready` succeeded.
