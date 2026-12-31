---
name: setup-remote-machine-copilot
description: Guided co-pilot to set up a remote machine (VPS, cloud VM, spare box, a Mac given to agents) as an agent box that does real work on this config. Runs SSH steps and prepares a named terminal/browser tabs for human-only logins, sudo and approvals; no command-pasting ask. Covers tailnet SSH, Herdr, GitHub, Claude Code and Codex subscriptions, config, pinned runtimes, CI gates, end-to-end agent/research checks and a load benchmark. Use for "set up the remote server", "set up a new machine for agents", "make the server do work", "is the remote fully set up", "give the server what it needs", or "check the remote box uses my config". The deep how-to is references/remote-machine-setup.md.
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
  on Ubuntu 24.04+, reference § 4), runtime versions, and whether a Docker-published port answers on
  the public or LAN address (reference § 7 row 7d; the hourly reaper tick's Docker firewall step closes it). Mark each section done,
  partial or missing.
- With no argument, run this survey on every machine Herdr knows and report it as the pass table.

## Step 1 · One list for the owner, one sitting for Simon

- Someone else runs the machine: `bin/machine_onboard.py owner` makes the one message, sent with Simon's word before any login
  is tried. `machine_onboard.py check` then says what is still theirs, so nobody is asked twice.
- A person's part comes first and once: administrator rights by their own hand (the owner's paste block, or `dotfiles/set-up-once.py` on Simon's own
  machine). The other is his typed yes to the machine's login for the shared database, a step of the sitting below. Neither is ever typed by an agent.
- Our part is one run, `bin/machine_onboard.py setup`, before the logins and once more after them; do none of it by hand.
- Call Simon last for the logins: `machine_onboard.py signin` in a tab you opened, brought to the front when he is
  ready (reference § Run order).
- Join every remote to Tailscale at setup start (§ 1 in the reference), retaining OpenSSH keys;
  front-load its login gate, apply authorized trusted-device expiry settings yourself and register the verified MagicDNS name.
- Detect startup risks before the human block (§ Startup detection in the reference).
  Safe cloud/wired hosts need no new network repair or reboot. Only a documented affected Linux
  worker uses preflight `--startup-risk`, which front-loads its exact reboot grant; encryption
  requiring human unlock stays explicit and is never disabled. Do not assume a Wi-Fi laptop uses
  desktop NetworkManager: inspect its actual renderer first.

Follow the reference's § Run order and § Ground rules. The checksum-pinned `Simon's line` is your recipe for a tab whose
password prompt waits for him, never a paste request. Stage `additionalDirectories` for his native approval; never apply or
auto-submit that permission widening. Verify § 7 rows 6c/6d and the non-login launchers yourself. Ask the machine's role
there only if unknown (`worker` by default, `orchestrator` only to move the role) and set it with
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
