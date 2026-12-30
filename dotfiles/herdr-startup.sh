#!/usr/bin/env bash
# Install only a user startup trigger; Herdr retains native process and update ownership.
set -euo pipefail
DOT="${AGENT_HOME:-$HOME/.agents}"
[ -x "$HOME/.local/bin/hc" ] || { echo 'herdr-startup: install native hc first' >&2; exit 1; }
mkdir -p "$HOME/.config/systemd/user"
install -m 644 "$DOT/dotfiles/agents-herdr-start.service" "$HOME/.config/systemd/user/agents-herdr-start.service"
install -D -m 644 "$DOT/dotfiles/herdr-chats-first.conf" "$HOME/.config/systemd/user/hc-.service.d/chats-first.conf"
systemctl --user daemon-reload
systemctl --user enable --now agents-herdr-start.service
echo 'herdr-startup: native server start enabled; verify user linger and unattended boot'
