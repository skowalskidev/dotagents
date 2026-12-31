# Remote machine setup — an agent box that does real work

How `/sk:setup-remote-machine-copilot` turns a fresh remote machine (a VPS, a cloud VM, a spare
box, a Mac given to agents) into one that runs Claude Code and Codex sessions on this config: GitHub, both agents on their
subscriptions, this config and its skills, the project runtimes, and a verified pass over each.
Simon's own Mac is README § Agent setup; a cloud container is `dotfiles/cloud-setup.sh`. This file
covers what a remote machine adds and owns § Setup learnings for any multi-step setup.

WHY: each step below failed once when it was done by hand, with a later session wrongly reporting
the box ready (the fix for a server that was called ready while its config files differed by mode
bits, its third-party skills were missing and a SSH check-mode re-auth was due every 12 hours).

## Ground rules

**DO prepare the human-only steps in ONE named native terminal and the needed browser tabs.** Run
authorized SSH/setup commands yourself until their verified human gate: Simon types the sudo
password, completes the browser/device login or approves the native permission. Tell him the prepared
tab name and exact action; never ask him to copy-paste an agent-doable command. Keep command text,
checksums and expected results as reviewable evidence and agent recipes. Watch the existing terminal
for login URLs and open the right approval page yourself; never type a password, approve as Simon,
copy a credential or start a duplicate prompt. A blocked installer or permission widening keeps its
native human approval; preparing its step does not authorize the agent to submit it.
**DON'T copy production keys, a repo's root `.env` or any `~/.config` credential directory to the
box.** Least privilege: the box writes code, runs tests and opens PRs; production reads stay on the
machine that already holds the routes (`rules/connectors.md`). A task needing them stays there.
**DO keep every agent task on the box in its own Herdr space** (`references/parallelization.md`
§ Herdr spaces). Bare `ssh` is for these setup and admin steps only.
TEST: the box holds no `.env`, no `~/.config/gcloud*`, no `firebase-keys`; every human action is ready
in the named setup window, no password was typed by an agent and no command-pasting ask was sent.

## Setup learnings

Simon's words, 2026-12-14: "ensure to foldin all the learnings into config when you're all done and successfully setup
everything but not before then".

DO record config learnings from a multi-step setup as `open` in `.context/config-lessons.md`.
This applies to remote machines, connectors and toolchains. Keep their repairs unlanded while any
required setup verification is red, partial or missing, even when one finding's own check passes.
Fix and verify the setup first, then fold its learnings into one coherent config update after the
whole setup verifies end to end. A later finding joins that batch; it never starts a per-finding
landing during setup. Preserve explicit holds; a needed draft fix stays in the setup batch until
end-to-end verification passes.
TEST: two individually fixed findings stay open while a final setup row fails; after the full pass
table is green, one config update covers both. A separately requested config change keeps its own scope.

## Startup detection

Simon's words, 2026-12-14: "can you setup [server] so that it comes online after restart and doesnt require a restart and
update config to do that from the begining?"

DO detect a pending reboot before handing over the one-time root step. If the setup changes boot
configuration, coordinate the required reboot and post-boot checks as part of that setup, while the
machine stays in `setup`. Stop only owned work and confirm leases/stacks are clear before the
authorized reboot. A runtime setting is not proof that the boot configuration persisted; retain the
pre-boot result and record the boot command line plus the effective setting after reboot. This adds
no root access by itself and never authorizes rebooting a machine with another owner's live work.

DO detect login-dependent startup at the START of every new machine setup, before the one-time
human root block. Inspect the active network renderer/profile, encrypted-root unlock path, SSH key
login and the native Herdr/user-service boot mechanism. Accept the platform's existing SSH socket
activation (`ssh.socket` enabled/active on Ubuntu) as a boot mechanism; a disabled `ssh.service`
alone is not a defect, and never enable a duplicate listener. Distinguish a changed DHCP address from a
boot failure before changing networking: a healthy Ubuntu Server Wi-Fi connection can receive a
different address after reboot. Join every remote to Tailscale at setup start and use its verified
MagicDNS name for later access and allocator registration (§ 1). A cloud/VPS netplan+networkd configuration
or working boot-scoped wired DHCP needs no network change or blanket reboot test. Prefer an existing
usable Ethernet profile when a laptop's current network depends on login.
([Netplan renderer examples](https://netplan.readthedocs.io/en/stable-0.106/examples/)).

For a detected NetworkManager Wi-Fi user/keyring dependency, empty
`connection.permissions`, enabled autoconnect and system-owned secret flags are necessary, but flag
0 alone is not proof that the existing PSK was persisted. Keep the actual secret in the owning
service's protected system store, never in logs, command arguments, chat or a world-readable copy.
Use NetworkManager's supported persistent API/client to preserve property types and escaping;
never invent a PSK or replace the connection merely to clear flags.
([NetworkManager properties](https://networkmanager.dev/docs/api/latest/nm-settings-nmcli.html),
[system keyfiles](https://www.networkmanager.dev/docs/api/latest/nm-settings-keyfile.html)).

DO inspect and enable Herdr's existing native boot mechanism and user linger where needed, retaining
package ownership and existing services; do not create a parallel custom daemon. When the installed
native CLI has no boot-start installer, run `bash ~/.agents/dotfiles/herdr-startup.sh` after its
installation. The enabled user oneshot `agents-herdr-start.service` invokes only `hc server start`;
Herdr retains its native transient service, worker lifecycle and update ownership. It adds no serve
loop or restart policy. Its explicit PATH includes stable user `.local/bin`, `.cargo/bin` and
`.deno/bin` plus system paths; do not rely on login-shell profiles or a mutable fnm-default alias.
Install the existing pinned-runtime links before enabling it. Unit updates apply to the next native
start; the installer never restarts a live core or workers to adopt environment changes. The initial
root script enables user linger. Prove the native core already
exists before the first post-boot SSH/Herdr probe, so that probe cannot create its own evidence
by identifying the server's native `hc-serve` user unit, MainPID/cgroup and boot-relative start or
journal receipt. A later SSH transport/helper may use the same `herdr-core` executable; never count
every matching executable PID as the server or reject boot startup from a transport's later start.
Inspect that identity before deciding another reboot is needed
([Herdr start behavior](https://github.com/herdrdev/herdr-core),
[systemd oneshot services](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)). Only a machine with
an actual login-dependent startup risk needs the authorized unattended reboot proof after its fix:
fresh SSH key login, Herdr reachability and agent user services return with no console/graphical
login. Keep that proof pending until observed, even when networking works before reboot.
If the box does not return, use the existing physical console/recovery route with the human owner;
an agent never types a login password or retries reboots blindly. Record that recovery and rerun the
unattended proof after the owning network/service defect is fixed.

DO report an encrypted-root human-unlock risk when Linux LUKS lacks a verified TPM/network unlock
path or a Mac has FileVault startup authentication. Never disable encryption to make a worker boot.
For a specifically planned supported Mac restart, check `fdesetup supportsauthrestart` first;
`fdesetup authrestart` authorizes one restart, needs root and the human's FileVault authentication,
and is not a guarantee for arbitrary future restarts. Apple Silicon remote SSH unlock, where
supported/configured, still requires valid credentials. Leave Mac settings unchanged unless asked.
([Ubuntu encryption boundary](https://ubuntu.com/server/docs/reference/security-architecture/kernel-hardware-boundary/),
[Apple deployment guidance](https://support.apple.com/en-ae/guide/deployment/dep0a2cb7686/web),
[Apple remote unlock](https://support.apple.com/guide/security/sec8447f5049/web)).
TEST: boot-scoped VPS/wired hosts get no speculative network change, reboot or sudoers grant;
an affected worker's receipt proves its authorized startup fix without human login. Encryption
needing human authentication remains an explicit risk and is never disabled.

## Run order: one list for the owner, one sitting for Simon

DO derive the box's full capability profile before Simon's block, and cover all of it in that block:
every task kind the platform can run (on Linux: the browser stack, launchers, never-sleep and screen-off,
console password, performance mode, Docker with its memory cap, Android libraries and `/dev/kvm`, the
`docker` and `kvm` groups, the user manager restart). `dotfiles/remote-box-sudo.sh` is the ONE root
script for all of it, one `# cap: <id>` section per row; a capability found missing later is a defect
in that script, fixed there and re-run whole, never a new sudo step for Simon. (Simon, 2026-12-11:
"the asus one shoule also be ready and not require me to do this bs and pasting", after six separate
sudo and login steps over one night.)
DO run the setup in this order: a person's part comes once, the owner's (step 1) before everything, the human's logins when the rest is ready (step 5).
1. **The owner's list, before anything else.** `python3 ~/.agents/bin/machine_onboard.py owner --os macos|linux [--xcode] [--own] --key <public key>`
   prints everything only the machine's owner can do, in one message: user, key, `AllowUsers` and administrator rights in one paste block, sleep and power-cut
   start, the macOS that today's Xcode needs, Tailscale, FileVault or automatic login, what else runs there. It goes out with Simon's word.
2. `machine_onboard.py check <user@host> [--xcode]` as soon as SSH answers: it names what is left for the owner and for you, and changes nothing.
   Linux: `bin/remote-box-preflight.sh <user@host> [key]` too (§ 1); each `FIX (Simon):` line becomes a prepared step.
3. **Our whole part, one run.** Register it (§ 2, last points), then, in the background:
   `python3 ~/.agents/bin/machine_onboard.py setup <name> --profile <profile> --repo <the project's folder here> [--off-limits "<what others run there>"]`
   It brings this config with its links, what the machine may know of us (that side's names alone, never another's), Herdr with its start entry, the programs and browsers in
   the versions the project pins, and the skill packs. It says each part's time, goes on when one fails, and ends with what is left. Nothing of it is done by hand.
   It also tries our key for that machine in an ssh agent that holds nothing, as after a restart of the Mac here: it opens, or `not checked yet` behind a locked
   screen, or the keychain was read and has no passphrase for it. Only then the sitting of step 5 begins with that one line, typed into macOS' own `ssh-add`.
   Measured from an empty home on the Mac mini (31 Dec 2026, two rounds): 2 to 3 minutes here, 1 to 5 in step 6, under one when all is there.
4. **Linux, the one root script:** open a terminal tab with the preflight's checksum-pinned `Simon's line` and leave its password prompt for him.
   It pins the home copy; a box whose clone differs stops before any sudo. It joins Tailscale: open its approval page yourself, and
   set **Disable key expiry** for that machine through a capable API or the signed-in admin page.
5. **Simon's one sitting, last:** open a tab with `python3 ~/.agents/bin/machine_onboard.py signin <name> --profile <profile> [--repo Org/repo]`
   and bring it to the front when he says he is ready. Each page opens by itself in the browser profile of that side, one-time codes are in
   his clipboard, and each sign-in is read back from the machine. `--repo` makes a GitHub key for that one repository, for a machine that is not
   his own. `--test-payments '~/<checkout>/.env'` adds one optional step: test keys of a Stripe sandbox named after the machine, typed hidden into that machine
   (`bin/set_secret.py --on`). The project's own local start makes its test prices in the empty sandbox; one that has no such script gets it first. Never a copy of another machine's keys, never `stripe login` there, whose [session can reach live mode](https://docs.stripe.com/cli/login).
   Then one typed yes: the machine gets a login of its own for the shared work database, only what a worker needs. It is asked where the side has a database here and the
   machine none yet; Enter leaves it, and `check` names it as what is left. An agent never types it (§ 7 row 7e).
   The last step is Claude's first start: its style and security pages are his Enter, no documented setting finishes them, and until then
   every Claude job stops there. On a server the `additionalDirectories` approval of § 4 belongs to the same sitting.
6. The line of step 3 once more: what is done stays, and now the project opens there, so it is cloned to the same place as here with its packages, its Git hooks and
   the programs only it needs, and the machine learns which plans are signed in. Then § 7 with every job placed `--setup`.
   Every row passes: `machine_allocator.py set-state --name <name> --state ready --pass-table <table.md>`.
TEST: `check` on a finished machine shows no OWNER and no AGENTS line, and `signin` on it says `Already done.` at every step and asks nothing.

**A Mac for agents.** `machine_onboard.py owner --os macos` is its whole list; what a person gives there comes first and once:
- **Administrator rights by their own hand:** the paste block writes the same `sudo` rule as `dotfiles/set-up-once.py`, read by `visudo` first. Afterwards we do the rest
  ourselves: `sudo xcode-select -s /Applications/Xcode.app/Contents/Developer`, `sudo xcodebuild -license accept`, `sudo xcodebuild -runFirstLaunch`,
  `sudo xcodebuild -downloadPlatform iOS`, `sudo DevToolsSecurity -enable`, `sudo dseditgroup -o edit -a <user> -t user _developer` (each done on the shared Mac mini, 2026-12-31).
- **Coming back after a restart:** automatic login for the agents' user, which needs that user's password and FileVault off ([Apple](https://support.apple.com/en-us/102316)).
  FileVault is the owner's choice, never switch it off for us; from macOS 26.4 its first setup
  [turns it on by default](https://support.apple.com/guide/deployment/manage-filevault-with-device-management-dep0a2cb7686/web), and a person's password then brings the Mac back
  (`man apple_ssh_and_filevault`). The open-source `tailscaled` starts before any login, and our connection then starts Herdr's core (98 s after a boot);
  [Tailscale recommends it](https://tailscale.com/kb/1065/macos-variants) for unattended Macs. Its app and Herdr's start entry, a LaunchAgent, wait for the login.
- **What others run there:** with `sudo`, leaving it alone is only a rule. Write it as one sentence into `offLimits` of that machine's `identity.local.json`, before
  the first job; every chat and worker there gets it at its start. TEST: a fresh Claude and a fresh Codex chat name it.
- **What stays a person's, for good:** a macOS update, which a [volume owner](https://support.apple.com/guide/deployment/use-secure-token-bootstrap-token-and-volume-dep24dbdcf9e/web)
  authorizes with their password (it need be no administrator), a login that ended, a real iPhone, and FileVault.

Name the machine after its tailnet name; `hostname -s` can be just `Mac`. Write `configHomeHost` into its `identity.local.json` first, else that Mac counts as the config's home.
Work folders stand under `~/.herdr/worktrees/` there too (`references/parallelization.md` § Worktrees): Spotlight leaves a hidden folder out, and else a folder
whose name ends in `.noindex`; `.metadata_never_index` no longer does anything (each tried on macOS 27.3.1). TEST: `mdfind 'kMDItemFSName == "<a file's name>"'` finds nothing.

### After setup: agents work without a password

Simon's words, 2026-12-14: "you need to fix the config if anytime I have to use the [server] remote. I need to type in a
password because that's just non-practical at all."

DO keep SSH key-based, install root prerequisites in the one-time root script, and run every § 7
verify row as the ordinary user. `remote-box-sudo.sh --check` only reads installed packages, launcher
paths, groups and root-owned setup files. Preflight calls that audit before any sudo probe; a passing
box prints `root setup already complete` and emits no new sudo line. Neither a verification run nor
an unrelated user-space update is a reason to rerun the root installer.

DO keep Herdr, Node, Deno and agent CLI updates in their user-owned installations. The Herdr updater
needs no apt command, sudoers entry or system service restart. Normal remote tasks and verification
need no sudo permission. A changed OS prerequisite is a new setup change, not routine agent work.
The root Codex entry delegates to the existing launcher native-binary discovery instead of pinning
a versioned fnm path, so later user-space runtime updates need no root launcher rewrite. It identifies
its own wrapper path for exclusion; missing native installs fail explicitly instead of recursing.

DO grant passwordless root access only for an evidenced recurring root action. Without one, add no
`/etc/sudoers.d/agents` entry and ask for no new password. When one is needed, use root-owned command
paths and exact arguments in that drop-in, validate it with `visudo -c`, and test both the allowed
operation and rejected extra arguments. Never grant `NOPASSWD: ALL`, arbitrary apt options, a shell,
wildcard service units or a user-writable helper. Sudo matches command arguments separately; omitted
arguments permit any arguments, and wildcards can span words
([sudoers manual](https://github.com/sudo-project/sudo/blob/main/docs/sudoers.man.in)). Ubuntu separates
ordinary accounts from privileged administration
([Ubuntu user management](https://ubuntu.com/server/docs/how-to/security/user-management/)).
TEST: preflight on a provisioned fixture uses only read-only policy listing, never sudo credential
refresh or a privileged action, and prints no root-script line when the exact reboot grant is present;
`remote-box-sudo.sh --check` never invokes sudo, even when a prerequisite is missing.

**The one exception is a person's own hand: `dotfiles/set-up-once.py`, which only the human runs, or the owner's paste block gives the agents' account
`sudo` without a password (`/etc/sudoers.d/90-agent-all`, checked by `visudo` first), because each password asked for later stopped work
there.** DON'T write, copy or widen that file from an agent's run. Such a machine holds no copy of members' data, no key that changes
production and none of the human's private logins, since whoever takes over an agent there owns it. The key that only reads production stays:
agents there work with it. TEST: `python3 dotfiles/set-up-once.py --check` names a server
without it, and undo is deleting the file.

An affected Linux worker's authorized unattended-reboot proof is one such narrow action. After the
startup detection finds that risk, run preflight with `--startup-risk`; it selects the first root
step's `--with-agent-reboot` capability. Default safe VPS/wired setup adds no reboot grant. At the
start of the affected one-time root script, install `/etc/sudoers.d/90-agent-reboot` as root:root, mode 0440, containing
`<user> ALL=(root) NOPASSWD: /usr/bin/systemctl reboot`. Validate the candidate and the full policy
with `visudo -c`; retain the prior rule if validation fails. `--enable-agent-reboot` installs only
this rule, without packages, service restarts or an automatic reboot. An already provisioned box
needs this one-time step only if the exact authorization is absent. Verify with `sudo -n -l
/usr/bin/systemctl reboot`; reboot only after draining owned work and checking the other owners.
Preserve any existing custom policy; the installer refuses to replace a differing file. Preflight
checks the exact NOPASSWD entry before the affected human block, including on a provisioned box.
No apt or service permission is delegated. This is an explicit safeguard change, not authority for
an agent to grant any other privileged operation.

## 1 · Reach it: SSH key login over the tailnet

- **DO join every remote to the existing tailnet at setup START.** The one-time root script installs
  the official stable Linux client and applies only `tailscale set --ssh=false`. A supported non-running
  state uses bare `tailscale up`, which preserves existing preferences and resumes an authenticated
  stopped profile. A fresh profile inherits the OS hostname; record its actual DNSName. Never reset
  an existing hostname/routes, logout or rejoin merely because the client is stopped. Unknown states
  stop for inspection. Preserve existing OpenSSH keys. Open the printed login URL yourself; Simon
  completes only a required login/consent gate. Apply the authorized key-expiry setting for the exact
  trusted unattended worker through a resolved capable API or signed-in admin **Machines** UI.
  No auth key is invented or copied. Revoke the device if lost or retired
  ([Linux installation](https://tailscale.com/docs/install/linux),
  [unattended devices](https://tailscale.com/docs/how-to/run-unattended)).
- **DO verify and register the MagicDNS name**, never the raw DHCP address. Read the joined machine's
  DNS name from `tailscale status --json`, prove `ssh -o BatchMode=yes <user>@<name> true`, and use
  that same name in Herdr and the allocator. MagicDNS names survive an underlying LAN address change
  ([MagicDNS](https://tailscale.com/docs/features/magicdns)). Preserve trusted host-key verification
  across transport changes; authenticate the host before associating a new route with its key.
- **DO keep optional SSH transport settings in the private machine registry** as an `ssh_options`
  object when no approved `~/.ssh/config` route exists. `machine_allocator.ssh_argv` is the shared
  owner for allocator probes/holds, worker launches, config sync/evidence and cleanup transports.
  `register --ssh-option KEY=VALUE` writes only `HostKeyAlias`, `UserKnownHostsFile`, `IdentityFile` and `Port`; host-key checks,
  BatchMode and timeouts remain mandatory. Use an absolute user-owned non-shared-writable regular
  trust file under the private `~/.config/agents/ssh/` directory, populated only from an already
  authenticated host key. Do not place durable trust in prunable state or encode options in the
  `ssh` destination string. The registry and trust file remain untracked
  ([OpenSSH options](https://man.openbsd.org/ssh_config#HostKeyAlias)).
  Reject ambiguous registry identifiers and mark only an invalid route unavailable, retaining failed
  writebacks and checking healthy machines. Never retry without its declared trust options. Evidence
  listing and rsync copying resolve and reuse the same strict route
  ([rsync remote shells](https://download.samba.org/pub/rsync/rsync.1#opt--rsh)).
- **DO turn Tailscale SSH off on the box when its check mode would re-prompt:** `sudo tailscale set
  --ssh=false`, so plain OpenSSH key login runs over the tailnet. Tailscale's check mode re-asks for
  authentication "for the next 12 hours or for a specified check period"
  ([Tailscale SSH](https://tailscale.com/kb/1193/tailscale-ssh)); an agent cannot answer that prompt.
- **DO run `bin/remote-box-preflight.sh <user@host> [key]` before anything else.** It checks the key
  is in the agent or opens from the keychain (`LATER:` when that can't be read now), logs in with BatchMode, and names a
  changed host key (a reinstalled box or a reused IP) with the exact `ssh-keygen -R` line. Agents may
  not edit `~/.ssh`; prepare any required human-owned change in the named window without asking him
  to paste it or bypassing its native approval.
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
  (`--via 'ssh -C -o BatchMode=yes -o IdentitiesOnly=yes -i ~/.ssh/<key> <user>@<MagicDNS-name>'`), so no
  `~/.ssh/config` edit is needed. `-C` packs what Herdr repeats at every change (440 kB of its list became 26 kB with gzip); it can't be added later
  without cutting the line. `hc exec --on <name>` stops at about 60 s: run longer steps with
  `hc run --on <name> --bg` or over ssh in the background.
- **DO enable native Herdr startup after installation:** run
  `bash ~/.agents/dotfiles/herdr-startup.sh` as the ordinary user and verify
  `systemctl --user is-enabled agents-herdr-start.service` prints `enabled`. Its oneshot starts the
  native core without replacing or restarting an already running one. Check user linger from the
  initial root setup; retain its post-boot start timestamp before probing `hc`.
  On a Mac given to agents it installs the LaunchAgent `dev.dotagents.herdr-core` (§ Run order, A Mac for agents), never on the config home machine.
  Both entries call `~/.local/bin/hc` and name no version: an update puts the new program behind that path and restarts the running core
  itself, so the entry needs no change and starts the new one next time.
- **DO start each task's agent on the box as a child of the agent that launches it, setup and verify
  runs included:** `python3 ~/.agents/bin/worker_launch.py --name <slug> --on <name> --cwd
  /home/<user>/... --boundary <b> "<brief>"` (`references/parallelization.md` § Herdr spaces). It runs
  `hc run --bg --on`, whose parent defaults to the launching terminal, so the row nests under that agent
  in Herdr's Agents sidebar. An absolute folder is required: `~/...` fails with "cannot start sh".
  DON'T start an agent with `herdr-app do space.new`: a space's terminal has `parent: null`, so it lands
  as a top-level row (the fix for "verify asus (server)", 2026-12-11, which sat under Working, then
  Done, instead of under the Orchestrator).
- **DO read the new terminal's screen before sending the task** (`hc read <name>/t<N>`): a new
  folder shows the folder-trust prompt and a repo with project MCP servers shows the MCP prompt.
  Answer both, then `hc send` the task; resend it when the prompts swallowed it. Every other question that can stand there: § 4, the table.
- **DO register it with the allocator** so tasks get placed there: `~/.agents/bin/machine_allocator.py
  register --name <name> --ssh <alias> --herdr <name> --boundary work|personal|shared --sub
  claude:<boundary> --sub codex:<boundary> --role worker|orchestrator`, with Simon's answer for the
  boundary, each login and the role (a new remote machine is a `worker` unless he names it the
  orchestrator), on both the home machine's registry and the machine's own (`--local` there)
  (`references/parallelization.md` §§ Place tasks across machines, Machine roles).
- **DO mark a machine nobody works at `dedicated`** (an agent/build box, a home laptop given to agents):
  `machine_allocator.py profile --name <name> --dedicated on` on both registries (or `register
  --dedicated`). It runs flat out the way CI runners and build farms do: every core for
  each build (`local-capacity.py jobs`), no CPU-idle gate (references/dev-server-hygiene.md
  § Machine-wide capacity). Leave Simon's daily laptop off it. On a laptop on mains power, also set
  `powerprofilesctl set performance` when `power-profiles-daemon` runs; thermald and the firmware keep
  their own thermal limits either way. Simon, 2026-12-11: "this is a laptop in my house that I have
  dedicated to doing this ... just max it out".
- **DO give a burstable VPS its provider CPU budget at registration** (`--cpu-budget`, § CPU budget on a
  burstable VPS below), then cap the box to the same number.
TEST: `hc machine ls` and `machine_allocator.py status` both list the machine under its `hostname -s`; `hc ls` shows the `<name>/t<N>` terminal with `parent` set to the launching agent, at its prompt. `machine_allocator.py status` lists the
machine with its live load.

### Automatic Herdr updates

Simon's words, 2026-12-14 (spoken; "herder" is Herdr): "it all updates automatically by itself so that those herder, um,
Libraries don't go out of date."

DO run `python3 ~/.agents/bin/herdr_update.py inventory` on each machine after installing Herdr.
DEFAULT: stage core from Herdr's stable manifest with its SHA-256 check and signed Mac bundle, then
use `hc update --from` (the `hc` CLI is the same binary). Use the [vendor app installer](https://releases.herdr.dev/app/install.sh) for a closed
desktop app. Headless boxes install core only. Stock app mods ship with the app and refresh on its
next start; personal mods stay with their source repo, per [Herdr mods](https://github.com/herdrdev/herdr-app/blob/master/docs/mods.md).
DO preserve install ownership: a legacy `herdr` or non-native install raises a failure for migration,
never overwrite a package manager's files. Inventory npm, pip, brew and cargo packages plus custom
mods at setup; register an owner's documented update route before adding one to a machine.

DO use the existing schedulers only. Every cleanup pass (`bin/session-reaper.py tick`) calls `bin/herdr_update.py`, whoever starts
it: `agents-session-reaper.timer` on Linux (§ 5), the nightly launchd job on the home Mac, and on a Mac that others own, which has
neither, the hourly pass the home Mac starts there. A successful release check lasts 24 hours, while a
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

Simon's words, 2026-12-15: "i think we need to use what we paid for and not be too conservative".

Hostinger currently permits short full-CPU bursts and applies adaptive temporary limits after sustained
high usage. Its CPU-use-limit article publishes no fixed sustained entitlement or recovery duration
([CPU use limit](https://www.hostinger.com/support/6899741-what-is-the-cpu-use-limit-for-vps-at-hostinger/),
checked 2026-12-14). Its [plan-limits page](https://www.hostinger.com/support/6976044-parameters-and-limits-of-hosting-plans-in-hostinger/)
mentions 20% capacity when credits run out; the CPU-use-limit article describes limits that can tighten.
Neither establishes a fixed sustainable budget. CPU steal can reflect a provider limit or shared-host contention
([CPU steal](https://www.hostinger.com/support/9615642-understanding-cpu-steal-and-its-impact-on-vps-at-hostinger/)).

- **DO register the requested CPU share with `--cpu-budget`** (a full-capacity worker uses
  `profile --name <name> --cpu-budget 1`). Keep its existing hosting plan and readiness/memory guards.
- **DO name the provider in the server's own row, on the server** (`machine_allocator.py profile --name <name> --provider hostinger`). Its module
  `bin/provider_hostinger.py` then answers in every live reading: how much of the machine our work may use, and `full, try again about HH:MM`. New workers, queue
  rows and the landing suite go to the next machine on that answer, a heavy step that is already there waits, and the module sets the server's user slice itself, so work that asks nobody is held too.
  It keeps the balance that [AWS](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html) and
  [Azure](https://learn.microsoft.com/en-us/azure/virtual-machines/b-series-cpu-credit-model/b-series-cpu-credit-model) publish. Its figures stand in the module only.
  The lowest share, 30%, holds only during a limit and while little is saved. One quota for the whole user is right: a second one for heavy steps alone
  hardly helped a small program to start (46 ms beside six heavy steps, 74 without), and what starves the hooks at a low share is what the chats
  run themselves (338 ms; 31 Dec 2026, one run each).
  WHY: the rule of 14 Dec 2026 was taken out of the decision a day later, and 22 to 25 Dec brought three limits, 34 h at 27% use.
  **DO fit the figures again after a limit** (`cpu-pace` rows beside `sar -u`): lower `BURST_HOURS` when saved time was left at its start.
- **DO cap the user's whole slice to the same number on the box**, from its own registry entry:
  `~/.agents/bin/machine_allocator.py cpu-slice --apply` runs `sudo systemctl set-property user-<uid>.slice
  CPUQuota=<budget x vCPUs x 100>%` (`200%` on 4 vCPU), covering Herdr and ssh jobs. This is kernel CPU
  bandwidth control ([systemd.resource-control](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html));
  `nice` only orders work within the VM.
- **DO share the placement and heavy-build health policy** in `references/parallelization.md`
  § Place tasks across machines: CPU steal discounts throughput, refusing only above 60% for at least
  five minutes; load and swap occupancy never refuse. A partial CPU budget is kept by the slice's quota above. Unknown current full-budget CPU/memory samples wait.
  Running workers are not killed. Verify the requested slice quota, then exercise live placement and
  an explicit `worker_launch.py --on <registry-or-Herdr-alias> --reason 'use idle capacity'` with either
  the caller's home-relative path or the remote path. The launcher translates before reading origin.
TEST: `machine_allocator.test.py ThroughputRegression FullCpuBudget` and
`local-capacity.test.py FullBudgetAdmission` cover discount, severe contention, memory and recovery.

## 3 · GitHub and git identity

- The git identity is the project folder's own here; `machine_onboard.py setup` writes it there when the machine has none. Never print the email into chat.
- **DO install `gh` from GitHub's own apt repository** ([gh Linux install](https://github.com/cli/cli/blob/trunk/docs/install_linux.md))
  through `dotfiles/remote-box-sudo.sh`, and sign it in through `bin/machine_onboard.py signin` (§ Run order).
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
- **DO put every tool the repo's git hooks call (e.g. `npm`, `deno`) on that same non-login PATH.** TEST:
  `ssh <host> 'command -v <tool>'` prints a path for each (the fix for commits whose hooks failed on two
  servers because only a login shell found the tools).
- **DO sign both in on the subscription, never an API key:** `bin/machine_onboard.py signin` (§ Run order) starts both logins
  there and skips one that is done. Keep each
  authentication store local; never copy `auth.json` or credential directories to avoid a login
  ([Codex device authentication](https://developers.openai.com/codex/auth)).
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
- **DO prepare one human-only approval that lets Claude sessions on the box read across worktrees and
  `/tmp` without a prompt.** It adds Claude Code's `permissions.additionalDirectories`
  ([Claude Code settings](https://code.claude.com/docs/en/settings)) to the box's untracked machine settings
  file, which `bin/claude-launch.py` passes with `--settings`. Agents never apply it: widening a permission
  is Simon's own action. Stage this reviewable recipe in the appropriate native approval/input surface,
  with the box's worktrees root filled in; Simon submits it himself. Never auto-submit or apply the
  widening as an agent, and never ask him to paste the recipe:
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

### Questions that can stand over a chat's input

A message typed into such a question answers it, so each one that has a switch is off for every machine. Read on 31 Dec 2026 in the
[settings reference](https://code.claude.com/docs/en/settings-reference) for Claude Code 2.1.358 and in the source of
[Codex 0.180](https://github.com/openai/codex/tree/rust-v0.180.0/codex-rs/tui/src).

| Question | When | Its switch | Here |
|---|---|---|---|
| Claude: "Try the new fullscreen renderer?" | the first three starts, "Yes" chosen; a newer install can start in it unasked | [`tui`](https://code.claude.com/docs/en/fullscreen#fullscreen-by-default) | `default` in `settings.json` |
| Claude: "How is Claude doing?", then "Can Anthropic look at your session transcript?" | any chat, by chance | [`feedbackSurveyRate`](https://code.claude.com/docs/en/data-usage#session-quality-surveys) | `0` in `settings.json` |
| Claude: style, sign-in, security notes | a user's very first start | none documented | his one sitting |
| Claude: trust this folder | the first start in a repository; its worktrees count with it | none; kept in `~/.claude.json` | `claude-launch.py` for our own repositories, else by hand |
| Claude: MCP servers of the project | a repository with `.mcp.json` | `enableAllProjectMcpServers` | not set: it would start a repository's programs unasked |
| Claude: files that `CLAUDE.md` takes from outside | the first start in such a project | none | by hand |
| Claude: auto mode, bypass mode, Chrome extension | gone since 2.1.353; only in that mode; only in a Chrome with the extension | `skipDangerousModePermissionPrompt`; `claudeInChromeDefaultEnabled` in `~/.claude.json` | none comes on a machine for agents |
| Codex: "Update now?" | a newer version and a start without a brief, yes chosen | `check_for_update_on_startup` | `false` in `dotfiles/codex/config.toml` |
| Codex: trust this folder, trust these hooks | the first start in a repository | `projects.<root>.trust_level`; `--dangerously-bypass-hook-trust` | `codex-launch.py` for our own repositories; a repository's own hooks stay a question |
| Codex: a newer model | the chat's model has a successor | `notice.model_migrations`, one entry a model | by hand |
| Codex: which folder | a resume from another folder than the chat's | `tui.resume_cwd` | we resume in the chat's own |

Update notes, tips and Codex's year recap are lines beside the input: a typed message passes them.

## 5 · This config and its skills

`machine_onboard.py setup` does this section (§ Run order, step 3); its parts and why:
- `dotfiles/cloud-setup.sh` clones `~/.agents` and runs `bin/agents-link.sh install`, which links `~/.claude/CLAUDE.md`,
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
- `core.fileMode false` for `~/.agents`: tools that chmod files make every file
  read as modified with zero content change, and `git pull --ff-only` then refuses.
- `identity.local.json`, mode 600: the untracked overlay naming the work/personal boundary, which the guard hooks need. It is made for that machine and never
  copied: it holds the names of the machine's own side alone. What somebody wrote into it there stays.
- `bin/install-third-party-skills.sh --setup-gstack`; on Linux run `setup` again after the sudo script (gstack's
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
- **DO link `node`, `npm` and `npx` into `~/.local/bin` from the selected repo pin's installed bin**
  (`process.execPath` resolves its native location; `remote-box-userspace.sh` does it). Do not point
  these links at the mutable fnm default alias. Link the existing global `bun` and `bunx` executables
  from `$(npm prefix -g)/bin` into `~/.local/bin` for the same minimal boot PATH. A boot user manager
  and native child commands can run without fnm's shell initialization, so helpers hit
  `npm: command not found` despite a working login shell. Verify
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
- **DO run `python3 ~/.agents/bin/machine_needs.py fill <machine>` from the home machine once the box is registered,** and end its set-up on a
  `check` that names nothing: it links the programs an agent's shell cannot find, fetches the test database image and the browsers, and brings Codex to
  the release that the home machine runs. The nightly job repeats it. TEST: the check prints only "every machine has all it needs" and the Mac-only list.
- **DO install `dotfiles/apt-packages.txt` on every Linux box** (the Brewfile's Linux counterpart: `ruby`,
  `python3-pil`, `ffmpeg`, `zsh`, `bubblewrap`, each with the criterion it serves):
  `sudo apt-get install -y $(sed 's/#.*//' ~/.agents/dotfiles/apt-packages.txt)`. `dotfiles/cloud-setup.sh`
  runs it where passwordless sudo exists. Without them a server cannot land a config change (the fix for
  a pr-ci-wait fix that could not land from the server for lack of Pillow and Ruby, 2026-12-03).
  Outside apt: Node Playwright with Chromium
  (`npm install -g playwright && npx playwright install --with-deps chromium`:
  `test-browser-tabs-stay-labelled-and-swept`), `ffmpeg` (videos), `uv` and the Python Playwright
  binding (browser assertions), plus `libatomic1` for Playwright 1.65+'s bundled Node 26
  ([Playwright Python installation](https://playwright.dev/python/docs/intro)). The user-space script installs uv from its official installer and
  populates the matching Python environment through `uv run --with playwright==<Node version>`.
  The config dashboard criterion uses cached uv dependencies offline and requires browser assertions;
  a missing Python binding is a setup failure, not a platform skip. An upstream-SHA-verified ripgrep
  binary in `~/.local/bin` satisfies the native `rg` dependency without root.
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
- **DO keep every Docker-published port off the box's public and LAN interfaces, at the host.** Docker
  publishes a port through nat-table DNAT, so the packet takes FORWARD and never meets ufw's INPUT rules
  ([packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/)).
  `dotfiles/agents-docker-firewall.sh` fills Docker's documented `DOCKER-USER` chain
  ([iptables](https://docs.docker.com/engine/network/firewall-iptables/)), IPv4 and IPv6, through one jump
  to `AGENT-PUBLISHED`: RELATED,ESTABLISHED, `lo`, `tailscale0` and Docker bridges return; every other
  new connection into `docker0`/`br-+` drops. Other forwarding, ufw's INPUT rules (SSH) and Tailscale's
  `ts-*` chains stay untouched. No unit and no new service: the existing hourly reaper tick
  (`bin/session-reaper.py` `docker_firewall`, timer `OnBootSec=10min`, `OnCalendar=hourly`) runs its
  `ensure` from this checkout through `sudo -n`, so the rule is back within 10 minutes of a boot and an
  hour of anything removing it. A box without passwordless sudo applies nothing; the tick warns on
  stderr and fleet health reports `docker-firewall` when a container port binds `0.0.0.0` or `::` there,
  so that box relies on the repo's own `127.0.0.1` binds. Rollback, both families:
  `sudo bash ~/.agents/dotfiles/agents-docker-firewall.sh remove` plus `AGENT_DOCKER_FIREWALL=off` in the
  tick's environment. It fails loud on Docker's nftables firewall backend (no `DOCKER-USER` chain).
  (Simon, 2026-12-17: local test stacks on a public VPS and a home-LAN box answered on every interface,
  Postgres included.)
TEST: § 7 row 7d passes.
- **DO run a stub that a local stack's containers call as a container on that stack's own network,** and call it by name. A host
  firewall (ufw) can drop container-to-host traffic; DON'T open it for a stub. Containers on one user-defined network reach each other
  by name on every port ([Docker, bridge networks](https://docs.docker.com/engine/network/drivers/bridge/)).
  TEST: a request to the stub from inside a stack container answers before the walk starts.
  Source: 2026-12-17, a model stub on the host was out of reach.
- **A Mac given to agents runs containers without an administrator:** `mac-worker-userspace.sh` puts Colima, Lima and a `docker` command into the home
  folder. A command that needs the engine starts its virtual machine (4 GiB), the last `stack-release` or 10 minutes without a container stop it
  (`docker_vm` in `bin/local-capacity.py`). It sees the home folder and `/private/tmp` only. TEST: `docker info` answers; 15 minutes later no `limactl` runs.
- **DO restart the box's systemd user manager after a group change, in the same sudo pass:** a new
  ssh login gets `docker` and `kvm` at once, but Herdr terminals and `hc exec` run under the lingering
  user manager, which keeps the groups it started with (`hc machine update` restarts hc inside it and
  does not help). `remote-box-sudo.sh` ends with `systemctl restart user@$(id -u).service` when it
  added a group and no claude or codex process runs on the box; otherwise it prints the reboot line
  for an idle moment. (The fix for asus, where `docker run` worked over
  ssh and failed with `permission denied` in `hc exec`, 2026-12-11.)
TEST: § 7 rows 7b and 7c pass.

## 7 · Verify before calling it ready

Run each as the ordinary user, and hand back one pass table, one row per check, its number first (`| 7e database | PASS | <evidence> |`). A check that the
platform or the machine's place does not have says so in its row: `PASS (not on a Mac)`, `PASS (absent on purpose)`. Verify root-owned
prerequisites by reading their state; do not install packages or restart system services in this stage.
Initialize the prerequisites of an isolated verification clone before testing them, including
`core.hooksPath=.githooks` in that standalone clone. Do not rewrite shared Git config from a linked
worktree or change the live checkout to make a fixture pass.
1. **The repo's CI gate list** (lint, typecheck, format, unit tests, build) on a fresh clone.
2. **An agent end-to-end check**, in a child terminal on the box (`worker_launch.py --on <box> --setup --needs linux`, § 2): `gh` reads a PR, a throwaway commit passes the
   repo's hooks, `git push --dry-run` succeeds, a subagent runs, `codex exec` answers, and headless
   Chromium saves a screenshot. Drop the throwaway commit after. A first Claude start on the box shows
   the theme and security screens before the trust and MCP prompts: answer them all, then send the
   brief. Start the brief with "no product work, no plan, no PR": the Stop hooks offer the open PR
   queue. `codex exec` from that session needs `AGENT_DELEGATED_WORKER=1` (the launcher's guard), and
   the screenshot uses the global Playwright install.
3. **Online research proof**, in that interactive child terminal: one genuine WebSearch result URL
   and one WebFetch page title. Check the CLI's supported tool-exposure controls before declaring a
   tool unavailable; on Claude Code, explicitly select `--tools WebSearch,WebFetch` when needed.
   This changes tool exposure only, never permission or authentication policy. Preserve the tool-call
   receipt and response status. DON'T use `claude -p` for it: the Stop hooks replace its final text.
4. **Subscriptions:** `agent_runtime.py subscriptions` prints nothing.
4b. **What only this machine can show of the config:** GitHub runs the whole suite with every landing, but not with this machine's own shell, Python, paths and hooks. So here run
   the criteria that start what a chat uses there, chosen by the words of their names, so that a new one of these kinds comes along by itself:
   `python3 hooks/config-contract.test.py $(for w in guard hooks- prompt- parts-pass worker-reports unwatched native-codex native-slot port-registry own-python fresh-clone host-platform; do echo --only $w; done)`
   through `local-capacity.py`; 25 criteria in 10 min 21 s on the busy Mac mini, longer is a finding. It ends with 0 fail; every SKIP names a capability from § Host platform. The whole suite is no setup step: beside other work the Mac mini got through 12 of its 151 criteria in an hour (31 Dec 2026).
5. **Config current:** the `~/.agents` HEAD and clean-status test from section 5.
6. **CPU speed:** `machine_allocator.py audit --name <machine>` prints what it packs on one core and on all, and `status` names no machine
   without a speed (`references/parallelization.md` § Place tasks across machines). Verify physical cores versus SMT threads and guest vCPUs.
6b. **CPU budget:** the § CPU budget TEST passes on a burstable VPS.
6c. **Never sleeps:** `systemctl is-enabled suspend.target` prints `masked` and
   `/sys/module/kernel/parameters/consoleblank` prints `60` after the next reboot (§ 1b).
   70 s idle, `cat /sys/class/drm/card*-eDP-1/dpms` prints `Off` on a laptop box (§ 1b).
6d. **Console asks for a password:** `loginctl list-sessions` has no `tty1` row and `ps -t tty1` shows
   `agetty`; `grep TMOUT /etc/profile.d/99-console-tmout.sh` prints the scoped line (§ 1b).
6e. **Non-login PATH:** `hc exec --on <name> 'for b in node npm npx codex claude; do command -v $b; done'`
   prints five paths, `codex` as `/usr/local/bin/codex` (the launcher; §§ 4, 6).
   Repeat through native `hc exec` after the authorized boot proof, not only a login shell; also
   verify `hc` and the runtimes installed for this box's capability profile.
6f. **Startup risk check:** record the network, encrypted-root and user-service findings. A verified
   joined tailnet, trusted MagicDNS OpenSSH route and disabled trusted-worker key expiry are required
   for every remote. A boot-scoped cloud/wired path needs no speculative network change or reboot.
   For an actual startup risk or a required boot-setting persistence check, record the
   authorized post-fix reboot receipt: fresh SSH key login, Herdr and agent services return without
   console/graphical login. A live pre-boot connection is insufficient for that affected class;
   unresolved user-owned secrets, login-only services or human encryption unlock remain explicit.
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
7d. **Docker ports stay off public and LAN** (§ Host platform): with passwordless sudo,
   `~/.agents/state/session-reaper/docker-firewall.json` is under 2 hours old with `rule` `present` or
   `applied`, and `sudo -n bash ~/.agents/dotfiles/agents-docker-firewall.sh ensure` prints `present`.
   Without it, the record's `public_binds` is empty (the repo binds `127.0.0.1`). Probe: `docker run -d --name fwprobe -p 0.0.0.0:18089:8080
   busybox httpd -f -p 8080` (any served file); `curl 127.0.0.1:18089` on the box and
   `curl <tailnet ip>:18089` from the home machine answer, `curl -m 5 <public or LAN ip>:18089` from
   the home machine (IPv4, and IPv6 when the box has a global address) times out; a container still
   reaches the internet; `docker rm -f fwprobe` after. SSH over the public address, Tailscale, Herdr
   (`hc exec`) and any running stack still answer.
   A Mac has no such rule, and its owner's firewall can be off: its virtual machine binds each port to 127.0.0.1 (`dotfiles/mac-worker-userspace.sh`). The same probe there:
   from another machine nothing answers, on the Mac itself it does, and `lsof -nP -iTCP -sTCP:LISTEN -a -u <user>` shows no `*:` from `ssh` or `limactl`.
7e. **The shared work database:** `python3 ~/.agents/bin/config_db_setup.py check <profile>` on the box prints `PASS` for `each login connects`. Its login is a
   step of the human's one sitting (`machine_onboard.py signin`, and `dotfiles/set-up-once.py` for all machines at once; the way itself: `references/config-database.md` § Logins of its own for each machine).
   A message and a task from the box arrive in seconds.
7f. **What other pages ask of each machine:** the plans signed in there (`~/.config/agents/subscriptions.local.json`: only those, with no reset time, since
   `subscription_balance.py status` there reads it live; without the list its workers know no 95 % line, `references/usage-limits.md`); `machine_needs.py check` (program
   links, browsers, test image, Codex release); the machine in the fleet view (`references/machine-monitoring.md`) and in `login_ends.py list` with its logins.
   Only on a machine of the human's own, with an encrypted disk: the role that reads production (`references/connectors-setup.md`), the key of forwarded words
   (`decision_ledger.py relay-key-sync`), and the shared record and queue (`references/config-database.md`), which need the whole set of logins.
   A shared machine has none of the three: it asks the home machine with a `DATA REQUEST:`. The table names each as absent on purpose.
7g. **The hourly check finished once:** `python3 ~/.agents/bin/config_checks.py status` on the box shows a run, and `far` on the home machine names no such box.
   A server's timer starts it. A Mac's chats do, and once an hour the home machine's own check (`session-reaper.py fleet --no-timer`), so a Mac needs no second start entry.
7h. **Test payments (optional):** the project's env file there holds test keys of a Stripe sandbox of this machine's own, made in the human's sitting (§ Run order,
   step 5), and one test payment on the local stack goes through with its event back from `stripe listen`. Without keys the row says `NOT DONE` and blocks nothing.
8. **One real job of each kind, last:** `hc run --on <name> -- python3 ~/.agents/bin/machine_prove.py <repo dir>` runs a web, a functions and a database
   test, the local stack, the browser and the iPhone on it, a film and one question to Claude and to Codex there, and prints the rows of this check and of 7b.
   First give the machine the repo's own walks, `rsync -a ~/.config/agents/walks/ <name>:.config/agents/walks/` (no secret in them): with one the row signs in
   and does the real thing, without one it only opens a page. A walk on a fresh stack meets what nobody's own phone shows any more, so write it for that:
   - every switch stands at its default, so a feature can be missing for everybody: `prepare` switches on what the walk shows;
   - a member's first visit brings screens that come once, some seconds after the screen they cover (questions, an update notice, a tip, an offer): answer
     or close each as a person does, and look once more before the picture;
   - no payment stands behind a member until the machine has its own test keys (7h): say beside the pictures what therefore can't show (prices, an
     upgrade, a purchase). It is no fault of the change.
   On a Mac make the small phone once, `xcrun simctl create agent-small "iPhone SE (3rd generation)"`, and run `DEVICE=agent-small … --only stack,iphone` too:
   the two heights of `references/screenshot-review.md` (375x667, 402x874).
   Then `machine_allocator.py audit --name <name>`, or no job is sent there for what is new.
   A new walk is tried first on a wiped stack: a second visit hides faults. "took" counts waiting for a place too (`capacity waiting` in the row's log): write both, `4 min of work, 9 waiting`.
TEST: every row has evidence from this run; a row without it is "not ready", never "ready".

DO save raw receipts before deleting a verification checkout: exact source HEAD, command, exit code,
raw success/failure log and any coverage manifest/bundle. Copy them to a durable user-owned evidence
directory and record their SHA256 plus path in the pass table. Keep original failures and scoped
retries. A summary, counts alone or an agent's assertion never replaces a missing raw gate receipt.
Only clean the scratch checkout after verifying every table link resolves to its preserved evidence.

**DO keep a new machine in `setup` until every row above passes, and give it no regular work before.**
`register` sets `state: setup`; `place` refuses a setup machine for every task but a `--setup` job
(this verify run, a re-run of a row). Mark it ready only from the saved pass table:
`machine_allocator.py set-state --name <name> --state ready --pass-table <table.md>`, which refuses
any FAIL, PARTIAL or missing row and a machine with no capability audit. A row fixed later (a RAM cap,
Docker, Android) is re-run and the table saved again before `ready`. TEST: `place` without `--setup`
exits 3 with `machine in setup` until `set-state ready` succeeds (the fix for a box that took four
PRs' heavy checks mid-verify, before its RAM cap landed, and OOM-killed its own CI gate row, 2026-12-11).
