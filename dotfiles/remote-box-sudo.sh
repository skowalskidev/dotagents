#!/usr/bin/env bash
# remote-box-sudo.sh — every sudo step of a remote agent box in one pass, one password prompt
# (references/remote-machine-setup.md §§ 3, 4, Host platform). Run AFTER remote-box-userspace.sh:
#
#   bash ~/.agents/dotfiles/remote-box-sudo.sh
#
# Installs gh from GitHub's apt repository, dotfiles/apt-packages.txt, Playwright's Chromium
# libraries, keeps the box from ever sleeping (screen blanks, box stays up), and puts claude, codex (the config launcher with the native binary pinned) and any
# user-installed gitleaks on the non-login PATH in /usr/local/bin. Idempotent.
set -euo pipefail
DOT="${AGENT_HOME:-$HOME/.agents}"
sudo -v

if ! command -v gh >/dev/null; then
  sudo mkdir -p -m 755 /etc/apt/keyrings
  curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg >/dev/null
  sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
    | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
fi
sudo apt-get update -q
# shellcheck disable=SC2046
sudo apt-get install -y -q gh $(sed 's/#.*//' "$DOT/dotfiles/apt-packages.txt")

export PATH="$HOME/.local/share/fnm:$PATH"
eval "$(fnm env --shell bash)"
node_bin="$(dirname "$(command -v node)")"
sudo env PATH="$node_bin:$PATH" "$node_bin/npx" -y playwright install-deps chromium

sudo ln -sf "$HOME/.local/bin/claude" /usr/local/bin/claude
codex_bin="$(find "$(npm root -g)/@openai/codex" -path '*/vendor/*/bin/codex' -type f | head -1)"
[ -x "$codex_bin" ] || { echo "remote-box-sudo: no native codex binary under npm root; run remote-box-userspace.sh first" >&2; exit 1; }
printf '#!/bin/sh\nexport AGENT_CODEX_BIN="%s"\nexec "$HOME/.agents/bin/codex-launch.py" "$@"\n' "$codex_bin" \
  | sudo tee /usr/local/bin/codex >/dev/null
sudo chmod 755 /usr/local/bin/codex
[ -x "$HOME/.local/bin/gitleaks" ] && sudo install -m 755 "$HOME/.local/bin/gitleaks" /usr/local/bin/gitleaks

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
# Full-speed CPU on a box with power-profiles-daemon (a laptop); it keeps the profile across reboots.
command -v powerprofilesctl >/dev/null && powerprofilesctl set performance

echo "remote-box-sudo: done: suspend.target $(systemctl is-enabled suspend.target 2>/dev/null), console-tmout $(grep -o 'TMOUT=[0-9]*' /etc/profile.d/99-console-tmout.sh), printk $(cut -f1 /proc/sys/kernel/printk), profile $(powerprofilesctl get 2>/dev/null || echo none), gh $(gh --version | head -1 | awk '{print $3}'), $(command -v bwrap), $(ls /usr/local/bin | tr '\n' ' ')"
