#!/usr/bin/env bash
# Install only a user startup trigger; Herdr retains native process and update ownership.
# Linux: a systemd user oneshot. macOS: one LaunchAgent that runs at this user's login, on a Mac given to agents only: the
# config's home machine is the person's own Mac, whose Herdr app starts the core, so it is refused there.
set -euo pipefail
DOT="${AGENT_HOME:-$HOME/.agents}"
[ -x "$HOME/.local/bin/hc" ] || { echo 'herdr-startup: install native hc first' >&2; exit 1; }
if [ "$(uname -s)" = Darwin ]; then
  if python3 "$DOT/bin/config_home.py" is-home >/dev/null 2>&1; then
    echo 'herdr-startup: this Mac is the config home machine; nothing installed (its Herdr app starts the core)' >&2; exit 1
  fi
  label=dev.dotagents.herdr-core; plist="$HOME/Library/LaunchAgents/$label.plist"
  mkdir -p "$HOME/Library/LaunchAgents" "$HOME/.local/state/agents"
  sed "s|__HOME__|$HOME|g" "$(dirname "$0")/$label.plist" > "$plist.new" && plutil -lint -s "$plist.new" && chmod 644 "$plist.new" && mv "$plist.new" "$plist"
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true  # loaded from an earlier run; the core it started stays
  launchctl bootstrap "gui/$(id -u)" "$plist"
  echo "herdr-startup: $plist starts the core at login; remove it: launchctl bootout gui/$(id -u)/$label; rm $plist"
  exit 0
fi
mkdir -p "$HOME/.config/systemd/user/hc-.service.d"  # `install -D` is GNU only, and the tests of this part run on a Mac too
install -m 644 "$DOT/dotfiles/agents-herdr-start.service" "$HOME/.config/systemd/user/agents-herdr-start.service"
install -m 644 "$DOT/dotfiles/herdr-chats-first.conf" "$HOME/.config/systemd/user/hc-.service.d/chats-first.conf"
systemctl --user daemon-reload
systemctl --user enable --now agents-herdr-start.service
echo 'herdr-startup: native server start enabled; verify user linger and unattended boot'
