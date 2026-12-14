# Remote machine setup — an agent box that does real work

How `/sk:setup-remote-machine-copilot` turns a fresh remote Linux machine (a VPS, a cloud VM, a spare
box) into one that runs Claude Code and Codex sessions on this config: GitHub, both agents on their
subscriptions, this config and its skills, the project runtimes, and a verified pass over each.
The Mac setup is README § Agent setup; a cloud container is `dotfiles/cloud-setup.sh`. This file
covers what a remote machine adds and owns § Setup learnings for any multi-step setup.

WHY: each step below failed once when it was done by hand, with a later session wrongly reporting
the box ready (the fix for a server that was called ready while its config files differed by mode
bits, its third-party skills were missing and a SSH check-mode re-auth was due every 12 hours).

## Ground rules

**DO run every step you can over `ssh` yourself, and hand Simon numbered copy-paste steps only for
the human-only ones:** a browser login (`gh auth login`, `claude auth login`, `codex login`), a
`sudo` password prompt, and an install the permission classifier blocks (a `curl ... | bash`
installer). Put all of them in ONE block at the first point you need them, then wait.
**DON'T copy production keys, a repo's root `.env` or any `~/.config` credential directory to the
box.** Least privilege: the box writes code, runs tests and opens PRs; production reads stay on the
machine that already holds the routes (`rules/connectors.md`). A task needing them stays there.
**DO keep every agent task on the box in its own Herdr space** (`references/parallelization.md`
§ Herdr spaces). Bare `ssh` is for these setup and admin steps only.
TEST: the box holds no `.env`, no `~/.config/gcloud*`, no `firebase-keys`; every step Simon ran is in
the one block.

## Setup learnings

DO record config learnings from a multi-step setup as `open` in `.context/config-lessons.md`.
This applies to remote machines, connectors and toolchains. Keep their repairs unlanded while any
required setup verification is red, partial or missing, even when one finding's own check passes.
Fix and verify the setup first, then fold its learnings into one coherent config update after the
whole setup verifies end to end. A later finding joins that batch; it never starts a per-finding
landing during setup. Preserve explicit holds; a needed draft fix stays in the setup batch until
end-to-end verification passes.
TEST: two individually fixed findings stay open while a final setup row fails; after the full pass
table is green, one config update covers both. A separately requested config change keeps its own scope.

## Run order: three scripts, one Simon block of two lines

DO derive the box's full capability profile before Simon's block, and cover all of it in that block:
every task kind the platform can run (on Linux: the browser stack, launchers, never-sleep and screen-off,
console password, performance mode, Docker with its memory cap, Android libraries and `/dev/kvm`, the
`docker` and `kvm` groups, the user manager restart). `dotfiles/remote-box-sudo.sh` is the ONE root
script for all of it, one `# cap: <id>` section per row; a capability found missing later is a defect
in that script, fixed there and re-run whole, never a new sudo step for Simon. (Simon, 2026-12-11:
"the asus one shoule also be ready and not require me to do this bs and pasting", after six separate
sudo and login steps over one night.)
DO run the setup in this order, so Simon's block is two lines and he types one sudo password and three
device codes in one terminal:
1. `bin/remote-box-preflight.sh <user@host> [key]` on the home machine (§ 1). Each `FIX (Simon):` line
   it prints goes first in his block; it also prints the box's `hostname -s`, the machine's name (§ 2).
2. `dotfiles/cloud-setup.sh` on the box (§ 5): no sudo needed, and it puts the scripts below on the box.
3. `bash ~/.agents/dotfiles/remote-box-userspace.sh <repo dir>` on the box, in the background
   (`run_in_background`, or `hc run --bg`; `hc exec` stops at about 60 s): Node and Deno from the
   repo's pins, Codex, Claude Code, Bun, Playwright Chromium and the PATH block (§§ 4, 6).
4. Simon's block, both lines run in a Mac terminal (the first needs a tty):
   ```
   ssh -t <host> 'cd ~/.agents && echo "<sha256>  dotfiles/remote-box-sudo.sh" | sha256sum -c --quiet && bash dotfiles/remote-box-sudo.sh && bash dotfiles/remote-box-login.sh'
   ```
   Copy it from the preflight's `Simon's line` output, which pins the home copy's checksum; a box whose
   clone differs stops before any sudo.
   Expect `remote-box-sudo: done: suspend.target masked, console-tmout TMOUT=60, printk 3, profile performance, ...`, then three logins, each printing a URL and a one-time code he
   opens on the Mac (the box has no browser or clipboard), then `github: <login>`,
   `claude: "authMethod": "claude.ai"`, `codex: Logged in using ChatGPT`. Then the
   `additionalDirectories` line from § 4. Ask in the same block which accounts he logs in with
   (work or personal), for the allocator's `--sub` (§ 2).
5. After he answers: `agents-link.sh repair`, `bin/install-third-party-skills.sh --setup-gstack` (§ 5),
   clone the repos, then § 7 with every job placed `--setup`; once every row passes, mark it ready
   yourself: `machine_allocator.py set-state --name <name> --state ready --pass-table <table.md>`.
TEST: Simon's block for a fresh box has at most the preflight FIX lines plus these two lines; a rerun
of `remote-box-login.sh` on a set-up box prints `already logged in` three times and asks nothing.

### After setup: agents work without a password

DO keep SSH key-based, install root prerequisites in the one-time root script, and run every § 7
verify row as the ordinary user. `remote-box-sudo.sh --check` only reads installed packages, launcher
paths, groups and root-owned setup files. Preflight calls that audit before any sudo probe; a passing
box prints `root setup already complete` and emits no new sudo line. Neither a verification run nor
an unrelated user-space update is a reason to rerun the root installer.

DO keep Herdr, Node, Deno and agent CLI updates in their user-owned installations. The Herdr updater
needs no apt command, sudoers entry or system service restart. Normal remote tasks and verification
need no sudo permission. A changed OS prerequisite is a new setup change, not routine agent work.

DO grant passwordless root access only for an evidenced recurring root action. Without one, add no
`/etc/sudoers.d/agents` entry and ask for no new password. When one is needed, use root-owned command
paths and exact arguments in that drop-in, validate it with `visudo -c`, and test both the allowed
operation and rejected extra arguments. Never grant `NOPASSWD: ALL`, arbitrary apt options, a shell,
wildcard service units or a user-writable helper. Sudo matches command arguments separately; omitted
arguments permit any arguments, and wildcards can span words
([sudoers manual](https://github.com/sudo-project/sudo/blob/main/docs/sudoers.man.in)). Ubuntu separates
ordinary accounts from privileged administration
([Ubuntu user management](https://ubuntu.com/server/docs/how-to/security/user-management/)).
TEST: preflight on a provisioned fixture never calls sudo or prints Simon's root-script line;
`remote-box-sudo.sh --check` never invokes sudo, even when a prerequisite is missing.

## 1 · Reach it: SSH key login over the tailnet

- **DO log in with an SSH key over the tailnet address** (`ssh <alias>` with an `~/.ssh/config`
  entry naming the tailnet IP or MagicDNS name, `BatchMode=yes` works).
- **DO turn Tailscale SSH off on the box when its check mode would re-prompt:** `sudo tailscale set
  --ssh=false`, so plain OpenSSH key login runs over the tailnet. Tailscale's check mode re-asks for
  authentication "for the next 12 hours or for a specified check period"
  ([Tailscale SSH](https://tailscale.com/kb/1193/tailscale-ssh)); an agent cannot answer that prompt.
- **DO run `bin/remote-box-preflight.sh <user@host> [key]` before anything else.** It checks the key
  is in the agent (a passphrase key that is not fails BatchMode), logs in with BatchMode, and names a
  changed host key (a reinstalled box or a reused IP) with the exact `ssh-keygen -R` line. Agents may
  not edit `~/.ssh`, so each fix is a line in Simon's block, never an agent step.
- **DO refresh `known_hosts` after any SSH server change** (`ssh-keygen -R <host>` then one
  `ssh -o StrictHostKeyChecking=accept-new <alias> true`). A "Host key verification failed" from a
  tool on top (Herdr) is this.
TEST: `ssh -o BatchMode=yes <alias> true` exits 0 twice, 13 hours apart, with no prompt.

## 1b · Keep it awake: a dedicated box never sleeps

- **DO stop every sleep path on a dedicated agent box** (`dotfiles/remote-box-sudo.sh` does all three):
  a logind drop-in `/etc/systemd/logind.conf.d/90-agent-box.conf` setting `HandleSuspendKey`,
  `HandleSuspendKeyLongPress`, `HandleHibernateKey`, `HandleLidSwitch`, `HandleLidSwitchExternalPower`,
  `HandleLidSwitchDocked` and `IdleAction` to `ignore`
  ([logind.conf](https://www.freedesktop.org/software/systemd/man/latest/logind.conf.html)); `systemctl
  mask sleep.target suspend.target hibernate.target hybrid-sleep.target`, so nothing else can start them
  ([systemd.special](https://www.freedesktop.org/software/systemd/man/latest/systemd.special.html)); and
  the screen off with the box awake: kernel `consoleblank=60` in `GRUB_CMDLINE_LINUX_DEFAULT`, then
  `update-grub` (seconds of inactivity before the console blanks:
  [kernel parameters](https://docs.kernel.org/admin-guide/kernel-parameters.html), `consoleblank=`).
  The last one fits a box with no desktop, console on tty1 only. Apply the drop-in with `systemctl
  reload systemd-logind` (`CanReload=yes` on systemd 259); no restart is needed. (The fix for a laptop box suspended by a stray press of its
  suspend key, 2026-12-11.)
TEST: `systemctl is-enabled suspend.target` prints `masked`; `systemd-analyze cat-config
systemd/logind.conf` shows the seven `ignore` lines; `cat /proc/cmdline` holds `consoleblank=60` after
the next reboot.
- **DO make a woken console ask for a password** (`dotfiles/remote-box-sudo.sh`): `readonly TMOUT=60`
  in `/etc/profile.d/99-console-tmout.sh`, set only when `tty` matches `/dev/tty[0-9]*`, so a console
  login shell exits after 60 s idle and getty shows the login prompt. This is the CIS "default user
  shell timeout" control and [DISA STIG V-270680](https://www.stigviewer.com/stigs/canonical_ubuntu_2404_lts/2026-02-06/finding/V-270680)
  (`TMOUT` in `/etc/profile.d`), scoped to the console: ssh, tmux and Herdr shells run on `/dev/pts`
  and agent processes never wait at a prompt, so no agent work ends. The script then ends any console
  login already open (`loginctl terminate-session`), which never read the file. `vlock -a` locks only
  when someone runs it, so it does not cover an idle console. (Simon, 2026-12-11: "i think password
  protection is better than no protection".)
TEST: `loginctl list-sessions` shows no `tty1` session and `ps -t tty1` shows `agetty`; a test login
shell on tty1 (`systemd-run --user bash -c 'bash --login -i <>/dev/tty1 >&0 2>&0'`, while tty1 is
yours) exits after about 61 s; an ssh shell shows `TMOUT` empty.
- **DO keep the screen off across logouts** (`dotfiles/remote-box-sudo.sh`): a getty restart (a logout or
  a `TMOUT` exit) leaves the console blank timer unarmed, so the panel stays lit. A `getty@tty1` drop-in
  `/etc/systemd/system/getty@tty1.service.d/90-blank.conf` runs `ExecStartPre=-/usr/bin/setterm --term
  linux --blank 1 --powerdown 1` each time the prompt starts, and `kernel.printk = 3 4 1 3` in
  `/etc/sysctl.d/90-quiet-console.conf` keeps kernel messages (OOM kills) from waking it
  ([setterm(1)](https://man7.org/linux/man-pages/man1/setterm.1.html),
  [sysctl kernel.printk](https://docs.kernel.org/admin-guide/sysctl/kernel.html#printk)). On a box with
  power-profiles-daemon the script also sets `powerprofilesctl set performance`. (The fix for asus's
  panel staying lit after its tty1 login ended, 2026-12-11.)
TEST: 70 s after a logout with no key pressed, `cat /sys/class/drm/card*-eDP-1/dpms` prints `Off`;
`cut -f1 /proc/sys/kernel/printk` prints `3`.

## 2 · Register it with Herdr

- **DO name the machine after its own short hostname** (`ssh <host> hostname -s`) in Herdr (`--name`),
  the allocator (`--name`, `--herdr`) and any `~/.ssh/config` alias, unless Simon names it otherwise.
  A made-up name means three names for one box. Rename a misnamed one with `hc machine rename <old>
  <hostname>`, then `hc machine update <hostname>`: the rename is local, and the box keeps the old name
  in its `~/.local/state/herdr-core/default/peers.json` (`calls_me`) and labels its exit notices with it
  until its hc restarts (its terminals keep running). Then `register` the new name on both registries
  and drop the old entry. Check: `ssh <host> 'grep -c <old> ~/.local/state/herdr-core/default/peers.json'`
  prints `0` and `grep -l <old> ~/.config/agents/machines.json` on both sides prints nothing (the fix for
  a box registered as `simon-lan` while its hostname was `asus`, whose notices still said
  `simon-lan/t8` after the rename, 2026-12-11).
- **DO add the machine once:** `hc machine add --via <ssh alias> --name <name> --install`; check with
  `hc machine ls`. With no alias, `--via` takes the whole ssh command
  (`--via 'ssh -o BatchMode=yes -o IdentitiesOnly=yes -i ~/.ssh/<key> <user>@<ip>'`), so no
  `~/.ssh/config` edit is needed. `hc exec --on <name>` stops at about 60 s: run longer steps with
  `hc run --on <name> --bg` or over ssh in the background.
- **DO start each task's agent on the box as a child of the agent that launches it, setup and verify
  runs included:** `python3 ~/.agents/bin/worker_launch.py --name <slug> --on <name> --cwd
  /home/<user>/... --boundary <b> "<brief>"` (`references/parallelization.md` § Herdr spaces). It runs
  `hc run --bg --on`, whose parent defaults to the launching terminal, so the row nests under that agent
  in Herdr's Agents sidebar. An absolute folder is required: `~/...` fails with "cannot start sh".
  DON'T start an agent with `herdr-app do space.new`: a space's terminal has `parent: null`, so it lands
  as a top-level row (the fix for "verify asus (server)", 2026-12-11, which sat under Working, then
  Done, instead of under the Orchestrator; `hooks/headless-agent-guard.py` denies it).
- **DO read the new terminal's screen before sending the task** (`hc read <name>/t<N>`): a new
  folder shows the folder-trust prompt and a repo with project MCP servers shows the MCP prompt.
  Answer both, then `hc send` the task; resend it when the prompts swallowed it.
- **DO register it with the allocator** so tasks get placed there: `~/.agents/bin/machine_allocator.py
  register --name <name> --ssh <alias> --herdr <name> --boundary work|personal|shared --sub
  claude:<boundary> --sub codex:<boundary> --role worker|orchestrator`, with Simon's answer for the
  boundary, each login and the role (a new remote machine is a `worker` unless he names it the
  orchestrator), on both the home machine's registry and the machine's own (`--local` there)
  (`references/parallelization.md` §§ Place tasks across machines, Machine roles).
- **DO mark a machine nobody works at `dedicated`** (an agent/build box, a home laptop given to agents):
  `machine_allocator.py profile --name <name> --dedicated on` on both registries (or `register
  --dedicated`). It runs flat out the way CI runners and build farms do: heavy slots min(cores, (RAM -
  reserve) / 2.5 GiB), every core shared across them (`local-capacity.py jobs`), no CPU-idle gate (references/dev-server-hygiene.md
  § Machine-wide capacity). Leave Simon's daily laptop off it. On a laptop on mains power, also set
  `powerprofilesctl set performance` when `power-profiles-daemon` runs; thermald and the firmware keep
  their own thermal limits either way. Simon, 2026-12-11: "this is a laptop in my house that I have
  dedicated to doing this ... just max it out".
- **DO give a burstable VPS its provider CPU budget at registration** (`--cpu-budget`, § CPU budget on a
  burstable VPS below), then cap the box to the same number.
TEST: `hc machine ls` and `machine_allocator.py status` both list the machine under its `hostname -s`; `hc ls` shows the `<name>/t<N>` terminal with `parent` set to the launching agent, at its prompt. `machine_allocator.py status` lists the
machine with its live load.

### Automatic Herdr updates

DO run `python3 ~/.agents/bin/herdr_update.py inventory` on each machine after installing Herdr.
DEFAULT: stage core from Herdr's stable manifest with its SHA-256 check and signed Mac bundle, then
use `hc update --from` (the `hc` CLI is the same binary). Use the [vendor app installer](https://releases.herdr.dev/app/install.sh) for a closed
desktop app. Headless boxes install core only. Stock app mods ship with the app and refresh on its
next start; personal mods stay with their source repo, per [Herdr mods](https://github.com/herdrdev/herdr-app/blob/master/docs/mods.md).
DO preserve install ownership: a legacy `herdr` or non-native install raises a failure for migration,
never overwrite a package manager's files. Inventory npm, pip, brew and cargo packages plus custom
mods at setup; register an owner's documented update route before adding one to a machine.

DO use the existing scheduler only: the nightly launchd job on macOS and `agents-session-reaper.timer`
on Linux (§ 5). Both call `bin/herdr_update.py`; a successful release check lasts 24 hours, while a
deferred or failed pass retries on the next tick. Latest stable comes from Herdr's `core/latest.json`
and `app/latest.json`; no prerelease, downgrade or forced protocol-generation change. Busy or unknown
local terminal state defers mutations; every live agent holds, including startup/idle/done agents
whose processes the reaper has not ended. Remote terminals do not hold this machine. An open desktop
app defers its installer. No terminal is killed or explicitly restarted.
DO coordinate managed launches through `worker_launch.py`: its bounded shared admission lease lasts
through native liveness; the updater takes the exclusive lease and rechecks liveness after download.
An unavailable lease returns 75 without starting a worker. Verify installed and running core versions.
An older config with no updater explicitly reports `legacy` and admits launches; SSH failures or
a present broken helper fail closed. Deploy the current config and timer on each machine after landing.

DO verify `python3 ~/.agents/bin/herdr_update.py run --force` after setup. `--force` only bypasses the
24-hour cadence. Expect `ok` with installed/latest versions equal, or `deferred` naming busy terminals.
DO inspect `state/herdr-update/latest.json` and its bounded `history.jsonl` on that machine; machine
status shows deferred checks; health reports failed or stale checks (no verification in 3 days,
counted from the first check when the machine has never completed one).
TEST: `python3 bin/herdr_update.test.py` proves busy/unknown holds, retries, version verification,
no downgrades, scheduler wiring and health findings without touching the host.

Update-method evidence, checked 2026-12-14:

| Owner | Documented update | Choice |
|---|---|---|
| [Herdr core](https://github.com/herdrdev/herdr-core#install) | `hc update` | Use installed owner |
| [Homebrew](https://docs.brew.sh/Manpage#upgrade-options-installed_formulainstalled_cask-) | `brew upgrade` | Keep manager ownership |
| [rustup](https://rust-lang.github.io/rustup/basics.html) | `rustup update` | Keep manager ownership |
| [npm](https://docs.npmjs.com/cli/v11/commands/npm-update/) | `npm update` | Keep manager ownership |
| [pip](https://pip.pypa.io/en/stable/cli/pip_install/) | `pip install --upgrade` | Keep manager ownership |
| [systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.timer.html) | `OnCalendar`, `Persistent` | Existing Linux timer |
| [Apple](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/ScheduledJobs.html) | launchd calendar job | Existing Mac job |

All five tool-owner rows prescribe an owner-specific update command; they are not a popularity vote
for interchangeable tools. The platform owners settle scheduling. Countercheck: Herdr's app already
updates its own core, but headless boxes have no app. A package-managed installation would change its
update route, not add a second installer. `hc update` preserves terminals, but this config adds the
stricter idle gate Simon requested. Managed worker admission is excluded during the native swap;
unmanaged direct `hc run` calls remain outside this config's admission protocol.

## CPU budget on a burstable VPS

Hostinger currently permits short full-CPU bursts and applies adaptive temporary limits after sustained
high usage. Its CPU-use-limit article publishes no fixed sustained entitlement or recovery duration
([CPU use limit](https://www.hostinger.com/support/6899741-what-is-the-cpu-use-limit-for-vps-at-hostinger/),
checked 2026-12-14). Its [plan-limits page](https://www.hostinger.com/support/6976044-parameters-and-limits-of-hosting-plans-in-hostinger/)
mentions 20% capacity when credits run out; the CPU-use-limit article describes limits that can tighten.
Neither establishes a fixed sustainable budget. CPU steal can reflect a provider limit or shared-host contention
([CPU steal](https://www.hostinger.com/support/9615642-understanding-cpu-steal-and-its-impact-on-vps-at-hostinger/)).

- **DO register a burstable box with a conservative local `--cpu-budget`** (`0.5` by default).
  It is our scheduling budget, not a provider guarantee. An explicit full-capacity request uses
  `profile --name <name> --cpu-budget 1 --cpu-credit-policy '{"baseline":0.6,"burst_hours":3,"reserve":0.3}'`
  in both registries, preserving readiness and memory limits. These are Simon-selected LOCAL assumptions,
  not Hostinger's published credit balance: a 60% baseline, 72 normalized CPU-minutes capacity (three hours draining
  at 100%), and a 30% reserve. Start the estimate at zero and earn credits only from measured history.
  A one-hour actual CPU-busy average at/below 60% admits; above it, admit only with estimated credits
  strictly above 30%. Actual busy excludes idle, I/O wait and steal. Missing intervals reset the credit
  lower bound; missing one-hour coverage or a sample over 15 minutes old waits. Use the latest completed
  sysstat intervals, not load average or an assumption that unknown time was idle.
- **DO cap the user's whole slice to the same number on the box**, from its own registry entry:
  `~/.agents/bin/machine_allocator.py cpu-slice --apply` runs `sudo systemctl set-property user-<uid>.slice
  CPUQuota=<budget x vCPUs x 100>%` (`200%` on 4 vCPU), covering Herdr and ssh jobs. This is kernel CPU
  bandwidth control ([systemd.resource-control](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html));
  `nice` only orders work within the VM.
- **The allocator stops placing on a partial-budget box** at 15-minute load per core at or over its
  budget, or steal over its existing 15% line. A full-budget Linux worker with the local credit policy
  uses measured actual CPU and backs off when its ten-minute interval-average steal exceeds 10%,
  or the existing memory/swap guard trips. A brief steal spike alone does not veto healthy history.
  Missing current steal or memory evidence waits. Placement and locally started heavy steps share this
  rule; lower-priority queued steps wait, running workers are not killed and the quota stays at full capacity.
  Fresh healthy evidence releases admission. The Mac and other machines keep their existing thresholds.
- **DO re-check after a heavy day:** compare `LC_ALL=C sar -u` with the provider's account limit status.
  Steal alone does not prove throttling. Preserve the cap while investigating; never remove it automatically.
TEST: `systemctl show user-$(id -u).slice -p CPUQuotaPerSecUSec` prints `2s` on a four-vCPU box with budget
0.5, `4s` at 1.0. `machine_allocator.test.py FullCpuBudget` proves baseline admission, credit reserve,
72 CPU-minute capacity, short versus sustained steal, gaps/unknowns, recovery and unchanged other-machine guards.
`local-capacity.test.py FullBudgetAdmission` proves the same health guard for local heavy steps.

## 3 · GitHub and git identity

- **DO copy the git identity from the local machine** (`git config --global user.name` and
  `user.email` read locally, written on the box). Never print the email into chat.
- **DO install `gh` from GitHub's own apt repository** ([gh Linux install](https://github.com/cli/cli/blob/trunk/docs/install_linux.md))
  through `dotfiles/remote-box-sudo.sh`, and sign it in through `dotfiles/remote-box-login.sh` (device
  flow: the box has no browser, so it prints https://github.com/login/device and a code), or
  `gh auth login --with-token` from a fine-grained token he mints.
  Verify `gh auth status` names the expected account.
TEST: `gh api user --jq .login` returns the account; `git config user.email` matches the local one.

## 4 · Claude Code and Codex on subscriptions

- **DO install Claude Code with Anthropic's native installer** and Codex with OpenAI's
  ([Claude Code setup](https://code.claude.com/docs/en/setup), [Codex CLI](https://developers.openai.com/codex/cli)).
  Both land under `~/.local/bin`; put it on `PATH` (step 6).
- **DO put `codex` and `claude` on the non-login PATH** (`/usr/local/bin`), since `hc run` spawns workers
  without a login shell. A CLI found only through a version manager in `~/.profile` (fnm, nvm) fails with
  `spawn_failed`, and workers fall back to the other agent. Make `/usr/local/bin/codex` start the config's
  launcher with the real binary pinned, so a bare `codex` gets the hooks (stage receipts, guards) as on the
  Mac, whose `codex` shell function does the same:
  `printf '#!/bin/sh\nexport AGENT_CODEX_BIN="<the version manager's codex binary>"\nexec "$HOME/.agents/bin/codex-launch.py" "$@"\n' | sudo tee /usr/local/bin/codex && sudo chmod 755 /usr/local/bin/codex`.
  Link `claude` too: `sudo ln -sf ~/.local/bin/claude /usr/local/bin/claude`. `dotfiles/remote-box-sudo.sh`
  does both, finding the native codex binary under the npm root. The PATH block of
  `remote-box-userspace.sh` puts `/usr/local/bin` back in front after `fnm env`, whose multishell dir would
  otherwise shadow the launcher in every ssh shell. Verify from your machine with a
  non-login shell: `ssh <host> 'command -v codex claude'`, which prints both `/usr/local/bin` paths.
  `agent_runtime.py subscriptions` on the box flags a missing one. Evidence (2026-12-03): hc-spawned server
  workers could not start codex; then a bare `codex` launcher skipped the hooks, so four Codex-prepped PRs had
  no stage receipts.
- **DO sign both in on the subscription, never an API key:** hand Simon `dotfiles/remote-box-login.sh`
  (`claude auth login` and `codex login --device-auth`, each skipped when already done) (or copy `~/.codex/auth.json` over `scp` at mode 600, which OpenAI
  documents for headless machines: [Codex auth](https://developers.openai.com/codex/auth)).
- **DO prove it with the offline status reads:** `~/.agents/bin/agent_runtime.py subscriptions`
  prints nothing when both are on the subscription and one fix line per CLI when not. The
  SessionStart hook `hooks/config-status.sh` runs the same check on every session, on every machine.
- **DO keep `~/.claude/settings.json` linked to `~/.agents/settings.json` on the box** (`agents-link.sh
  repair`), so `bin/repo_freshness.py` fast-forwards its project main checkouts (`~/dev/<org>/<repo>`) at
  every session start there too: `references/git-pr-deploy.md` § Main checkouts stay pulled. Prove it with
  `ssh <host> 'python3 ~/.agents/bin/repo_freshness.py sync'`; expect one line per repo, `is current` or a
  named skip reason.
- **DO install `bubblewrap` on Ubuntu 24.04 or later** (`sudo apt-get install -y bubblewrap`):
  Ubuntu's AppArmor restricts unprivileged user namespaces (`kernel.apparmor_restrict_unprivileged_userns
  = 1`) and its exception covers only `/usr/bin/bwrap`, so Codex's bundled bwrap fails with `bwrap:
  loopback: Failed RTM_NEWADDR: Operation not permitted` and every command falls back to an approval
  prompt ([openai/codex#14919](https://github.com/openai/codex/issues/14919)). DON'T turn the sysctl
  off machine-wide. Then run `bash ~/.agents/bin/agents-link.sh repair`, which writes Codex auto mode
  (`references/agent-hosts.md` § Auto mode and hook trust) into `~/.codex/config.toml`.
- **DO hand Simon one human-only step that lets Claude sessions on the box read across worktrees and
  `/tmp` without a prompt.** It adds Claude Code's `permissions.additionalDirectories`
  ([Claude Code settings](https://code.claude.com/docs/en/settings)) to the box's untracked machine settings
  file, which `bin/claude-launch.py` passes with `--settings`. Agents never apply it: widening a permission
  is Simon's own action. Give him exactly this, with the box's worktrees root filled in:
  ```
  ! ssh <host> 'umask 077; f=~/.config/agents/claude-settings.local.json; mkdir -p "${f%/*}"; [ -s "$f" ] || echo "{}" > "$f"; jq ".permissions.additionalDirectories = (((.permissions.additionalDirectories // []) + [\"<worktrees root>\", \"/tmp\"]) | unique)" "$f" > "$f.tmp" && mv "$f.tmp" "$f" && jq -c .permissions "$f"'
  ```
  Expect: `{"additionalDirectories":["<worktrees root>","/tmp"]}`, plus any keys the file already had.
  Verify it from your side: start one session in a worktree with
  `AGENT_DELEGATED_WORKER=1 ~/.agents/bin/claude-launch.py -p --model haiku --output-format json "Use the
  Read tool to read <a file in another worktree> and reply with only its first line"`. Its JSON shows that
  first line and `"permission_denials":[]`. Verified on a server 2026-12-03, where workers had stalled on
  cross-worktree reads.
TEST: `claude auth status` shows `"authMethod": "claude.ai"`; `codex login status` prints
"Logged in using ChatGPT"; `agent_runtime.py subscriptions` prints nothing; `codex sandbox -- /bin/echo
ok` prints `ok`; a fresh Codex space shows `high` in its status line and runs `gh pr list` with no prompt
(the fix for a server whose Codex spaces stalled on accept prompts, 2026-12-02).

## 5 · This config and its skills

- **DO run `dotfiles/cloud-setup.sh` on the box** (copy it over, or `curl` it from the public repo):
  it clones `~/.agents` and runs `bin/agents-link.sh install`, which links `~/.claude/CLAUDE.md`,
  `settings.json`, `rules/` and the `sk` plugin, moving a real file aside first.
- **DO confirm the hourly cleanup timer is on:** `dotfiles/cloud-setup.sh` runs `python3
  ~/.agents/bin/session-reaper.py install-timer` (systemd user timer `agents-session-reaper.timer`, the
  gated sweep of merged worktrees, refs and finished worker terminals; macOS runs it from the nightly job).
  It needs `loginctl enable-linger <user>` to run with no one logged in. TEST: `systemctl --user
  list-timers agents-session-reaper.timer` shows a next run, and `~/.agents/state/session-reaper/log.jsonl`
  gains a `"Timer"` line within the hour.
  This timer also runs the automatic Herdr update pass (§ Automatic Herdr updates). Re-run
  `install-timer` after changing its template; `OnCalendar=hourly` makes `Persistent=true` catch up
  missed runs. TEST: `systemctl --user cat agents-session-reaper.timer` includes both settings.
- **DO set `git -C ~/.agents config core.fileMode false`.** Tools that chmod files make every file
  read as modified with zero content change, and `git pull --ff-only` then refuses.
- **DO copy `identity.local.json` to the box at mode 600** (`scp`, then `chmod 600`). It is the
  untracked overlay naming the work/personal boundary; the guard hooks need it.
- **DO run `bin/install-third-party-skills.sh --setup-gstack` after the sudo script** (gstack's
  Chromium bootstrap needs Playwright's system libraries). It clones the packs, runs gstack's `./setup
  --pack full --no-destructive-guard`, then restores the tracked `~/.agents/settings.json`: setup writes
  its own Claude Code hooks into `~/.claude/settings.json`, which is linked to the config repo, and
  `--no-destructive-guard` stops only one of the two (the fix for a box whose config went dirty after
  gstack setup, 2026-12-11). gstack needs Bun; `remote-box-userspace.sh` installs it from npm
  ([Bun install](https://bun.com/docs/installation) lists npm), so no `curl | bash` installer is needed.
TEST: `git -C ~/.agents rev-parse HEAD` equals the local `origin/main`; `git -C ~/.agents status
--porcelain` is empty; `bin/agents-link.sh check` exits 0; `ls ~/.claude/skills` lists `sk`,
`gstack`, `impeccable`, `agency-agents` and the gstack skill folders.

## 6 · Project runtimes and tooling, from the repo's own pins

- **DO read each runtime's version from the repo** (`.nvmrc`, `.node-version`, `.dvmrc`,
  `.tool-versions`, `package.json` `engines`) and install that version: Node through `fnm`, Deno
  through its installer with the pinned version.
- **DO link `node`, `npm` and `npx` into `~/.local/bin` from fnm's default alias**
  (`~/.local/share/fnm/aliases/default/bin/<name>`; `remote-box-userspace.sh` does it). fnm puts Node on
  `PATH` only through `fnm env` in a shell's startup files, which Herdr terminals and `hc exec` never read,
  so helpers there hit `npm: command not found` and fell back to `bash -lc` (asus, 2026-12-11). Verify
  with a non-login shell, one name at a time (dash's `command -v` reports only its first argument):
  `hc exec --on <name> 'for b in node npm npx codex claude; do command -v $b; done'` prints five paths.
- **DO put every `PATH` line in `~/.bashrc` ABOVE its interactive guard** (`case $- in *i*) ;; *)
  return;; esac`). A non-interactive `ssh <alias> cmd` stops at the guard, so a line below it is
  invisible to every agent command.
- **DO install the repo's pinned hook tools at the pinned version with checksum verification:**
  download the release asset and its checksums file, `sha256sum --check --ignore-missing`, then
  install (e.g. gitleaks to `/usr/local/bin`). Install `lefthook` through the repo's own `npm ci`
  when it is a dev dependency.
TEST: `ssh <alias> 'node --version; deno --version; gitleaks version'` prints the pinned versions
non-interactively.

## Host platform: what a Linux box skips, and what it must install

**DO read `~/.agents/bin/host_platform.py` (one summary line) before planning work on a host, and
`host_platform.py has <cap>` before a native step.** It is the one probe; never write your own
`uname` or `xcrun` check. A missing capability is "not available on this host": skip the step with
the printed reason and hand iOS work to a Mac host as a named remaining step, never as passed.
- **Mac-only, skipped on Linux with a reason** (config-contract `REQUIRES`): the iOS simulator walks
  and captures, the capacity tests
  of `session-performance-and-capacity`, launchd jobs, Homebrew and the `dotfiles/Brewfile`, and the
  zsh snippets (`node24-shell-runtime`, `agent-setups-preserve-provider-choice`; `apt install zsh`
  makes them run). The Android emulator needs `android-emulator` (VM-x/AMD-V or `/dev/kvm`).
DO keep web verification on a capable Linux host and hand native stages to the Mac; a hybrid run is
valid. The shared `bin/local-capacity.py` gates simulator probes with `host_platform.has("ios-simulator")`
before invoking `xcrun`, so ordinary web admission needs no macOS probe or config approval. An explicit
simulator run or claim on an incapable host stops with the capability reason and Mac handoff.
TEST: `bin/local-capacity.test.py` `PlatformProbeTests` admits Linux web work without `xcrun`, rejects
Linux simulator work and still probes simulator state on a capable Mac.
- **DO install `dotfiles/apt-packages.txt` on every Linux box** (the Brewfile's Linux counterpart: `ruby`,
  `python3-pil`, `ffmpeg`, `zsh`, `bubblewrap`, each with the criterion it serves):
  `sudo apt-get install -y $(sed 's/#.*//' ~/.agents/dotfiles/apt-packages.txt)`. `dotfiles/cloud-setup.sh`
  runs it where passwordless sudo exists. Without them a server cannot land a config change (the fix for
  a pr-ci-wait fix that could not land from the server for lack of Pillow and Ruby, 2026-12-03).
  Outside apt: Node Playwright with Chromium
  (`npm install -g playwright && npx playwright install --with-deps chromium`:
  `test-browser-tabs-stay-labelled-and-swept`), `ffmpeg` (videos), `uv` (the Python Playwright tests).
TEST: on the box, `python3 ~/.agents/hooks/config-contract.test.py` ends with 0 fail and each SKIP
line names a capability above.
- **DO give a Linux box every capability Linux has: Docker and Android.** iOS alone stays on a Mac.
  `remote-box-sudo.sh` installs Docker Engine from Docker's apt repository
  ([docs.docker.com/engine/install/ubuntu](https://docs.docker.com/engine/install/ubuntu/)), puts every
  container in `docker-cap.slice` (`MemoryHigh=40%`, `MemoryMax=55%` of RAM, through `cgroup-parent` in
  `/etc/docker/daemon.json`) so a local Supabase stack cannot starve the suites beside it, and adds the
  user to `docker` and `kvm`. `remote-box-userspace.sh` installs Temurin at the app's `jvmToolchain`,
  Google's cmdline-tools, platform-tools, the emulator and an x86_64 image at `compileSdk`, plus an AVD
  named `agent`, whenever the repo has `android/gradlew` (or `REMOTE_BOX_ANDROID=1` for an Android
  branch). Docker's daemon is the one persistent service Simon's box ask covers; he runs the sudo.
  Stage any script for the box as base64 through `hc exec` and compare `sha256sum` both ends: stdin
  piped over `hc exec` writes an empty file. (Simon, 2026-12-11: "make it fully capable remote machine".)
- **DO restart the box's systemd user manager after a group change, in the same sudo pass:** a new
  ssh login gets `docker` and `kvm` at once, but Herdr terminals and `hc exec` run under the lingering
  user manager, which keeps the groups it started with (`hc machine update` restarts hc inside it and
  does not help). `remote-box-sudo.sh` ends with `systemctl restart user@$(id -u).service` when it
  added a group and no claude or codex process runs on the box; otherwise it prints the reboot line
  for an idle moment. (The fix for asus, where `docker run` worked over
  ssh and failed with `permission denied` in `hc exec`, 2026-12-11.)
TEST: § 7 rows 7b and 7c pass.

## 7 · Verify before calling it ready

Run each as the ordinary user, and hand back one pass table, one row per check. Verify root-owned
prerequisites by reading their state; do not install packages or restart system services in this stage.
1. **The repo's CI gate list** (lint, typecheck, format, unit tests, build) on a fresh clone.
2. **An agent end-to-end check**, in a child terminal on the box (`worker_launch.py --on`, § 2): `gh` reads a PR, a throwaway commit passes the
   repo's hooks, `git push --dry-run` succeeds, a subagent runs, `codex exec` answers, and headless
   Chromium saves a screenshot. Drop the throwaway commit after. A first Claude start on the box shows
   the theme and security screens before the trust and MCP prompts: answer them all, then send the
   brief. Start the brief with "no product work, no plan, no PR": the Stop hooks offer the open PR
   queue. `codex exec` from that session needs `AGENT_DELEGATED_WORKER=1` (the launcher's guard), and
   the screenshot uses the global Playwright install.
3. **Online research proof**, in that interactive child terminal: one search result URL and one
   fetched page title. Use the exposed read-only search and fetch tools; when a fetch tool is absent,
   an HTTP client may fetch the public page. Record the actual method. This fallback never bypasses
   authentication or a policy refusal. DON'T use `claude -p` for it: the Stop hooks replace its final text.
4. **Subscriptions:** `agent_runtime.py subscriptions` prints nothing.
4b. **Config suite:** `config-contract.test.py` ends with 0 fail; every SKIP names a capability from
   § Host platform.
5. **Config current:** the `~/.agents` HEAD and clean-status test from section 5.
6. **Load benchmark:** run three full test suites at once with `vmstat 5` logging; keep the box
   when average CPU steal is under 10%, ask for a refund over 15% sustained. Stop `vmstat` after. On a
   burstable VPS, a steal spike after hours at full load is the credit throttle, not a bad host
   (§ CPU budget on a burstable VPS); check the provider's usage page before asking for a refund.
6b. **CPU budget:** the § CPU budget TEST passes on a burstable VPS.
6c. **Never sleeps:** `systemctl is-enabled suspend.target` prints `masked` and
   `/sys/module/kernel/parameters/consoleblank` prints `60` after the next reboot (§ 1b).
   70 s idle, `cat /sys/class/drm/card*-eDP-1/dpms` prints `Off` on a laptop box (§ 1b).
6d. **Console asks for a password:** `loginctl list-sessions` has no `tty1` row and `ps -t tty1` shows
   `agetty`; `grep TMOUT /etc/profile.d/99-console-tmout.sh` prints the scoped line (§ 1b).
6e. **Non-login PATH:** `hc exec --on <name> 'for b in node npm npx codex claude; do command -v $b; done'`
   prints five paths, `codex` as `/usr/local/bin/codex` (the launcher; §§ 4, 6).
7. **Capabilities it lacks:** `host_platform.py` prints them (`android-emulator=no` means no
   nested virtualisation; `ios-simulator=no` means iOS stays on a Mac). Say which task kinds stay local.
7b. **Docker and the local stack** (§ Host platform), from a new ssh login: `docker run --rm hello-world`
   prints `Hello from Docker!` without sudo, and `hc exec --on <name> 'id -nG'` lists `docker` and
   `kvm` right after Simon's line, with no reboot (the user manager restart ran); `systemctl show docker-cap.slice -p MemoryMax` is set; the
   repo's local stack starts (e.g. `npm run local:up`) and its status command lists the API URL;
   stop it after (e.g. `npm run local:down`).
7c. **Android** when the repo has an Android app: `./gradlew testDebugUnitTest` in `android/` ends
   `BUILD SUCCESSFUL` under a heavy lease; with `/dev/kvm`, `emulator -avd agent -no-window -no-audio
   -no-snapshot` boots until `adb shell getprop sys.boot_completed` prints `1`, then `adb emu kill`.
TEST: every row has evidence from this run; a row without it is "not ready", never "ready".

**DO keep a new machine in `setup` until every row above passes, and give it no regular work before.**
`register` sets `state: setup`; `place` refuses a setup machine for every task but a `--setup` job
(this verify run, a re-run of a row). Mark it ready only from the saved pass table:
`machine_allocator.py set-state --name <name> --state ready --pass-table <table.md>`, which refuses
any FAIL, PARTIAL or missing row and a machine with no capability audit. A row fixed later (a RAM cap,
Docker, Android) is re-run and the table saved again before `ready`. TEST: `place` without `--setup`
exits 3 with `machine in setup` until `set-state ready` succeeds (the fix for a box that took four
PRs' heavy checks mid-verify, before its RAM cap landed, and OOM-killed its own CI gate row, 2026-12-11).
