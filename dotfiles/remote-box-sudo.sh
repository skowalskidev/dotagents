#!/usr/bin/env bash
# remote-box-sudo.sh — every sudo step of a remote agent box in one pass, one password prompt
# (references/remote-machine-setup.md §§ 3, 4, Host platform). Run AFTER remote-box-userspace.sh:
#
#   bash ~/.agents/dotfiles/remote-box-sudo.sh
#
# Installs gh from GitHub's apt repository, dotfiles/apt-packages.txt, Playwright's Chromium
# libraries, Docker Engine (memory-capped, published ports kept off public and LAN interfaces; the user joins docker and kvm), the Android emulator's
# libraries, keeps the box from ever sleeping (screen blanks, box stays up), and puts claude, codex (the config launcher with user-space native discovery) and any
# user-installed gitleaks on the non-login PATH in /usr/local/bin. Idempotent.
#
# It is the ONE root script of a Linux box: it covers every capability row of the box's profile
# (references/remote-machine-setup.md § Run order, capability profile), each section tagged `# cap: <id>`,
# and ends by restarting the user manager when it added a group, so Herdr terminals and hc exec get it.
# Simon runs it once, checksum-verified, in the one ssh -t line; nothing else on the box needs root.
#   cap ids: reboot-permission, tailnet, boot-services, apt-tools, browser-deps, launchers, never-sleep, console-password, screen-off,
#            performance, docker, docker-memory-cap, docker-firewall, groups, android-libs, user-manager
set -euo pipefail
DOT="${AGENT_HOME:-$HOME/.agents}"
[ -r "$DOT/dotfiles/apt-packages.txt" ] || { echo 'remote-box-sudo: apt package manifest missing' >&2; exit 1; }
base_packages=(gh $(sed 's/#.*//' "$DOT/dotfiles/apt-packages.txt"))
docker_packages=(docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin)
android_packages=(libpulse0 libnss3 libxcomposite1 libxcursor1 libxdamage1 libxi6 libxtst6 libgl1 libegl1 libxkbfile1 libbsd0)

# remote-box-root-check-v1: read-only audit, also used by preflight on a provisioned box.
# Keep this before sudo: ordinary verification must never refresh a sudo credential or prompt.
check_root_setup() {
  local missing=0 package target group
  need() { if ! "$@" >/dev/null 2>&1; then echo "missing: $*" >&2; missing=1; fi; }
  for package in "${base_packages[@]}" "${docker_packages[@]}" "${android_packages[@]}"; do
    if [ "$(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)" != 'install ok installed' ]; then
      echo "missing: installed package $package" >&2; missing=1
    fi
  done
  if ! dpkg-query -W -f='${Status}' libasound2t64 2>/dev/null | grep -qx 'install ok installed' \
    && ! dpkg-query -W -f='${Status}' libasound2 2>/dev/null | grep -qx 'install ok installed'; then
    echo 'missing: installed ALSA runtime' >&2; missing=1
  fi
  for target in claude codex gitleaks; do need test -x "/usr/local/bin/$target"; done
  need command -v tailscale
  need systemctl is-enabled --quiet tailscaled
  if ! tailscale status --json 2>/dev/null | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("BackendState") != "Running")' >/dev/null 2>&1; then
    echo 'missing: joined tailnet' >&2; missing=1
  fi
  for target in sleep suspend hibernate hybrid-sleep; do
    if [ "$(systemctl is-enabled "$target.target" 2>/dev/null || true)" != masked ]; then
      echo "missing: masked $target.target" >&2; missing=1
    fi
  done
  for target in HandleSuspendKey HandleSuspendKeyLongPress HandleHibernateKey HandleLidSwitch \
    HandleLidSwitchExternalPower HandleLidSwitchDocked IdleAction; do
    need grep -qx "$target=ignore" /etc/systemd/logind.conf.d/90-agent-box.conf
  done
  need grep -q 'readonly TMOUT=60' /etc/profile.d/99-console-tmout.sh
  need grep -q '/dev/tty\[0-9\]' /etc/profile.d/99-console-tmout.sh
  need grep -q 'setterm --term linux --blank 1 --powerdown 1' /etc/systemd/system/getty@tty1.service.d/90-blank.conf
  need grep -q 'kernel.printk = 3 4 1 3' /etc/sysctl.d/90-quiet-console.conf
  need grep -q 'cgroup-parent.*docker-cap.slice' /etc/docker/daemon.json
  need grep -q 'MemoryHigh=40%' /etc/systemd/system/docker-cap.slice
  need grep -q 'MemoryMax=55%' /etc/systemd/system/docker-cap.slice
  need cmp -s "$DOT/dotfiles/agents-docker-firewall.sh" /usr/local/sbin/agents-docker-firewall
  need cmp -s "$DOT/dotfiles/agents-docker-firewall.service" /etc/systemd/system/agents-docker-firewall.service
  need systemctl is-enabled --quiet agents-docker-firewall.service
  for group in docker kvm; do
    if ! id -nG | tr ' ' '\n' | grep -qx "$group"; then echo "missing: group $group" >&2; missing=1; fi
  done
  if [ "$missing" -eq 0 ]; then echo 'remote-box-sudo: check: root setup complete; no sudo needed'; fi
  return "$missing"
}
case "${1:-}" in
  --check) [ "$#" -eq 1 ] || { echo 'usage: remote-box-sudo.sh [--check]' >&2; exit 2; }; check_root_setup; exit ;;
  --enable-agent-reboot) [ "$#" -eq 1 ] || { echo 'usage: remote-box-sudo.sh [--check|--enable-agent-reboot]' >&2; exit 2; } ;;
  --with-agent-reboot) [ "$#" -eq 1 ] || { echo 'usage: remote-box-sudo.sh [--check|--enable-agent-reboot|--with-agent-reboot]' >&2; exit 2; } ;;
  '') ;;
  *) echo 'usage: remote-box-sudo.sh [--check|--enable-agent-reboot|--with-agent-reboot]' >&2; exit 2 ;;
esac
sudo -v

# cap: reboot-permission
# Explicit one-time setup authority delegates only the exact reboot command, never a shell,
# apt, arbitrary systemctl arguments or service restarts. Candidate and backup names are ignored
# by sudo's includedir; validate before publishing and restore the prior rule if the full check fails.
if [ "${1:-}" = --enable-agent-reboot ] || [ "${1:-}" = --with-agent-reboot ]; then
reboot_user="$(id -un)"
case "$reboot_user" in ''|*[!a-zA-Z0-9_-]*) echo 'remote-box-sudo: invalid reboot user' >&2; exit 1 ;; esac
reboot_rule=/etc/sudoers.d/90-agent-reboot
reboot_candidate="/etc/sudoers.d/.90-agent-reboot.$$"
reboot_backup="$reboot_candidate.backup"
reboot_source="$(mktemp)"
printf '%s ALL=(root) NOPASSWD: /usr/bin/systemctl reboot\n' "$reboot_user" > "$reboot_source"
if [ -e "$reboot_rule" ] && ! sudo cmp -s "$reboot_source" "$reboot_rule"; then
  rm -f "$reboot_source"
  echo 'remote-box-sudo: existing reboot policy differs; preserved for owner inspection' >&2
  exit 1
fi
sudo install -o root -g root -m 0440 "$reboot_source" "$reboot_candidate"
rm -f "$reboot_source"
if ! sudo /usr/sbin/visudo -c -f "$reboot_candidate"; then
  sudo rm -f "$reboot_candidate"
  exit 1
fi
reboot_had_rule=0
if [ -e "$reboot_rule" ]; then sudo cp -p "$reboot_rule" "$reboot_backup"; reboot_had_rule=1; fi
sudo mv -f "$reboot_candidate" "$reboot_rule"
if ! sudo /usr/sbin/visudo -c; then
  if [ "$reboot_had_rule" -eq 1 ]; then sudo mv -f "$reboot_backup" "$reboot_rule"; else sudo rm -f "$reboot_rule"; fi
  echo 'remote-box-sudo: reboot rule failed full validation; previous policy restored' >&2
  exit 1
fi
sudo rm -f "$reboot_backup"
echo 'remote-box-sudo: reboot permission installed (exact systemctl reboot only)'
if [ "${1:-}" = --enable-agent-reboot ]; then exit 0; fi
fi

# cap: tailnet
# Join during the initial human root block, before later work depends on a DHCP address.
# Existing OpenSSH keys stay in use; Tailscale SSH's interactive check mode stays disabled.
if ! command -v tailscale >/dev/null 2>&1; then
  tailscale_installer="$(mktemp)"
  curl -fsSL https://tailscale.com/install.sh -o "$tailscale_installer"
  sudo sh "$tailscale_installer"
  rm -f "$tailscale_installer"
fi
sudo systemctl enable --now tailscaled
tailnet_state="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin).get("BackendState", "Unknown"))')"
case "$tailnet_state" in
  Running) sudo tailscale set --ssh=false ;;
  Stopped|Starting|NeedsLogin|NeedsMachineAuth|NoState)
    sudo tailscale set --ssh=false
    # Bare up preserves existing preferences, including hostname, routes and an authenticated down
    # profile. A fresh profile inherits the OS hostname; record its actual DNSName after login.
    sudo tailscale up ;;
  *) echo 'remote-box-sudo: unknown tailnet state; inspect before changing enrollment' >&2; exit 1 ;;
esac
echo 'remote-box-sudo: tailnet joined; disable this trusted worker key expiry in the admin Machines page'

# cap: boot-services
# Start the existing user manager at boot, without requiring a console or graphical login.
# Herdr keeps ownership of its native service; no second agent daemon is created here.
sudo loginctl enable-linger "$(id -un)"

# cap: apt-tools
groups_before="$(id -nG "$USER")"
if ! command -v gh >/dev/null; then
  sudo mkdir -p -m 755 /etc/apt/keyrings
  curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null
  sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
    | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
fi
sudo apt-get update -q
sudo apt-get install -y -q "${base_packages[@]}"

# cap: browser-deps
export PATH="$HOME/.local/share/fnm:$PATH"
eval "$(fnm env --shell bash)"
node_bin="$(dirname "$(command -v node)")"
sudo env PATH="$node_bin:$PATH" "$node_bin/npx" -y playwright install-deps chromium

# cap: launchers
sudo ln -sf "$HOME/.local/bin/claude" /usr/local/bin/claude
codex_bin="$(find "$(npm root -g)/@openai/codex" -path '*/vendor/*/bin/codex' -type f | head -1)"
[ -x "$codex_bin" ] || { echo "remote-box-sudo: no native codex binary under npm root; run remote-box-userspace.sh first" >&2; exit 1; }
printf '#!/bin/sh\nexport AGENT_CODEX_WRAPPER_BIN="$0"\nexec "$HOME/.agents/bin/codex-launch.py" "$@"\n' \
  | sudo tee /usr/local/bin/codex >/dev/null
sudo chmod 755 /usr/local/bin/codex
[ -x "$HOME/.local/bin/gitleaks" ] && sudo install -m 755 "$HOME/.local/bin/gitleaks" /usr/local/bin/gitleaks

# cap: never-sleep
# A dedicated agent box never sleeps (logind.conf(5), systemd.special(7)): keys, lid and idle are
# ignored, the sleep targets are masked, and only the console blanks (kernel consoleblank=, seconds).
sudo mkdir -p /etc/systemd/logind.conf.d
printf '[Login]\n%s\n' "HandleSuspendKey=ignore
HandleSuspendKeyLongPress=ignore
HandleHibernateKey=ignore
HandleLidSwitch=ignore
HandleLidSwitchExternalPower=ignore
HandleLidSwitchDocked=ignore
IdleAction=ignore" | sudo tee /etc/systemd/logind.conf.d/90-agent-box.conf >/dev/null
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target >/dev/null
if [ -f /etc/default/grub ] && ! grep -q 'consoleblank=' /etc/default/grub; then
  sudo sed -i 's/^\(GRUB_CMDLINE_LINUX_DEFAULT="[^"]*\)"/\1 consoleblank=60"/' /etc/default/grub
  sudo update-grub >/dev/null 2>&1
fi
# Reload logind to apply the drop-in (CanReload=yes on systemd 259); no restart needed.
sudo systemctl reload systemd-logind 2>/dev/null || sudo systemctl kill -s HUP systemd-logind

# cap: console-password
# Waking the screen asks for a password: a console (tty) login shell exits after 60 s idle and getty
# shows the login prompt (CIS "default user shell timeout", DISA STIG V-270680: readonly TMOUT in
# /etc/profile.d). ssh, tmux and Herdr shells run on /dev/pts and keep running.
printf '%s\n' '# agent box: a console (tty) login ends after 60 s idle; ssh, tmux and Herdr shells (/dev/pts) are untouched.' \
  'case "$(tty 2>/dev/null)" in /dev/tty[0-9]*) declare -p TMOUT >/dev/null 2>&1 || { readonly TMOUT=60; export TMOUT; } ;; esac' \
  | sudo tee /etc/profile.d/99-console-tmout.sh >/dev/null
# A console login already open never read the file: end it, so tty1 shows the login prompt now.
for s in $(loginctl list-sessions --no-legend 2>/dev/null | awk -v u="$USER" '$3 == u && $7 ~ /^tty[0-9]+$/ {print $1}'); do
  loginctl terminate-session "$s"
done

# cap: screen-off
# The screen stays off across logouts: a getty restart (a logout, a TMOUT exit) leaves the blank timer
# unarmed, so the tty1 prompt re-applies the 60 s blank and backlight power-down each time it starts.
# Kernel messages (OOM kills) stay off the console, since each one wakes it (sysctl kernel.printk).
sudo mkdir -p /etc/systemd/system/getty@tty1.service.d
printf '[Service]\nExecStartPre=-/usr/bin/setterm --term linux --blank 1 --powerdown 1\n' \
  | sudo tee /etc/systemd/system/getty@tty1.service.d/90-blank.conf >/dev/null
sudo systemctl daemon-reload
sudo sh -c 'setterm --term linux --blank 1 --powerdown 1 </dev/tty1 >/dev/tty1' || true
printf 'kernel.printk = 3 4 1 3\n' | sudo tee /etc/sysctl.d/90-quiet-console.conf >/dev/null
sudo sysctl -q -p /etc/sysctl.d/90-quiet-console.conf
# cap: performance
# Full-speed CPU on a box with power-profiles-daemon (a laptop); it keeps the profile across reboots.
# Root, like every line here: an unprivileged call fails under polkit with no prompt over ssh.
if command -v powerprofilesctl >/dev/null; then sudo powerprofilesctl set performance; fi

# cap: docker
# Docker Engine from Docker's own apt repository (docs.docker.com/engine/install/ubuntu), for a repo's
# local Supabase stack. Every container runs in docker-cap.slice (MemoryHigh 40%, MemoryMax 55% of RAM),
# so a stack cannot starve the agents and suites beside it; container logs rotate. The user joins docker
# and kvm (Android emulator acceleration on /dev/kvm), effective at the next login.
for p in docker.io docker-compose docker-compose-v2 docker-doc docker-buildx podman-docker containerd runc; do
  if dpkg -s "$p" >/dev/null 2>&1; then sudo apt-get remove -y -q "$p"; fi
done
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
printf 'Types: deb\nURIs: https://download.docker.com/linux/ubuntu\nSuites: %s\nComponents: stable\nArchitectures: %s\nSigned-By: /etc/apt/keyrings/docker.asc\n' \
  "$(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")" "$(dpkg --print-architecture)" \
  | sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null
sudo apt-get update -q
sudo apt-get install -y -q "${docker_packages[@]}"
# cap: docker-memory-cap
printf '[Unit]\nDescription=Memory cap for all Docker containers\n\n[Slice]\nMemoryHigh=40%%\nMemoryMax=55%%\n' \
  | sudo tee /etc/systemd/system/docker-cap.slice >/dev/null
sudo python3 - <<'DJ'
import json, os
p = "/etc/docker/daemon.json"
d = json.load(open(p)) if os.path.exists(p) and os.path.getsize(p) else {}
d.update({"cgroup-parent": "docker-cap.slice", "log-driver": "local",
          "log-opts": {"max-size": "10m", "max-file": "3"}, "live-restore": True})
os.makedirs("/etc/docker", exist_ok=True)
json.dump(d, open(p, "w"), indent=2)
DJ
sudo systemctl daemon-reload
sudo systemctl enable --now containerd docker >/dev/null 2>&1
sudo systemctl restart docker
# cap: docker-firewall
# Docker publishes a port through nat-table DNAT, so the packet never meets ufw's INPUT rules
# (docs.docker.com/engine/network/packet-filtering-firewalls/). agents-docker-firewall fills Docker's
# documented DOCKER-USER chain (docs.docker.com/engine/network/firewall-iptables/): replies, loopback,
# tailscale0 and Docker bridges pass; every other new connection into a Docker network drops, so a
# port published on 0.0.0.0 answers on 127.0.0.1 and the tailnet, never the public or LAN address.
# The oneshot unit is PartOf docker.service: it re-applies after every Docker start and reboot.
# Rollback: sudo systemctl disable --now agents-docker-firewall.service && sudo agents-docker-firewall remove
sudo install -o root -g root -m 0755 "$DOT/dotfiles/agents-docker-firewall.sh" /usr/local/sbin/agents-docker-firewall
sudo install -o root -g root -m 0644 "$DOT/dotfiles/agents-docker-firewall.service" /etc/systemd/system/agents-docker-firewall.service
sudo systemctl daemon-reload
sudo systemctl enable --now agents-docker-firewall.service >/dev/null 2>&1
sudo systemctl restart agents-docker-firewall.service
# cap: groups
getent group kvm >/dev/null || sudo groupadd --system kvm
sudo usermod -aG docker,kvm "$USER"
# cap: android-libs
# The Android emulator's runtime libraries (a headless -no-window boot still links them); the audio
# package is libasound2t64 on Ubuntu 24.04+, libasound2 before it.
sudo apt-get install -y -q "${android_packages[@]}" >/dev/null
sudo apt-get install -y -q libasound2t64 >/dev/null 2>&1 || sudo apt-get install -y -q libasound2 >/dev/null
hello="$(sudo docker run --rm hello-world 2>&1 | grep -q 'Hello from Docker' && echo ok || echo FAIL)"

echo "remote-box-sudo: done: suspend.target $(systemctl is-enabled suspend.target 2>/dev/null), console-tmout $(grep -o 'TMOUT=[0-9]*' /etc/profile.d/99-console-tmout.sh), printk $(cut -f1 /proc/sys/kernel/printk), profile $(powerprofilesctl get 2>/dev/null || echo none), gh $(gh --version | head -1 | awk '{print $3}'), $(command -v bwrap), docker $(sudo docker version --format '{{.Server.Version}}') hello-world $hello cap $(systemctl show docker-cap.slice -p MemoryMax --value) firewall $(systemctl is-active agents-docker-firewall.service) groups $(id -nG "$USER" | tr ' ' '\n' | grep -xE 'docker|kvm' | sort | paste -sd,), $(ls /usr/local/bin | tr '\n' ' ')"

# cap: user-manager
# hc exec and Herdr terminals run under the lingering systemd user manager, which keeps the groups it started
# with; a new ssh login is not enough (2026-12-11: docker worked over ssh, failed in hc exec). Restart it when
# this run added a group. Every hc terminal on the box ends with it, so it runs only on a box with none live.
if [ "$(id -nG "$USER" | tr ' ' '\n' | sort | paste -sd,)" != "$(printf '%s' "$groups_before" | tr ' ' '\n' | sort | paste -sd,)" ]; then
  live="$(pgrep -u "$USER" -c -f 'claude|codex' 2>/dev/null || true)"
  if [ "${live:-0}" -eq 0 ]; then
    sudo systemctl restart "user@$(id -u).service"
    echo "remote-box-sudo: user manager restarted; hc exec now has: $(id -nG "$USER")"
  else
    echo "remote-box-sudo: groups changed but ${live} agent process(es) run on the box; reboot it at an idle moment (sudo reboot)"
  fi
fi
