#!/usr/bin/env bash
# remote-box-userspace.sh — everything a remote agent box needs that takes no sudo
# (references/remote-machine-setup.md §§ 4, 6). Run on the box by the agent, in the background
# (it takes minutes; `hc exec` stops at about 60 s):
#
#   bash ~/.agents/dotfiles/remote-box-userspace.sh [repo dir]
#
# The repo dir supplies the runtime pins (.nvmrc, .dvmrc); without one, Node LTS and the latest Deno.
# Idempotent. Installs: fnm + Node, Deno (sha256 checked), Codex, Playwright Chromium and Bun via npm,
# Claude Code via Anthropic's native installer, and the PATH block above the .bashrc interactive guard.
set -euo pipefail
repo="${1:-}"
mkdir -p "$HOME/.local/bin" "$HOME/.cache/remote-box" && cd "$HOME/.cache/remote-box"
unz() { python3 -c 'import sys,zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' "$1" "$2"; }
pin() { [ -n "$repo" ] && [ -f "$repo/$1" ] && tr -d ' \nv' < "$repo/$1" || true; }

# PATH block, ABOVE the interactive guard so a non-interactive `ssh host cmd` sees it. The last line
# puts /usr/local/bin first again: fnm's multishell dir would otherwise shadow the /usr/local/bin/codex
# launcher, and a bare `codex` would skip the config's hooks.
if ! grep -q '# agent-box PATH' "$HOME/.bashrc" 2>/dev/null; then
  { echo '# agent-box PATH (above the interactive guard so non-interactive ssh sees it)'
    echo 'export PATH="$HOME/.local/bin:$HOME/.deno/bin:$HOME/.local/share/fnm:$PATH"'
    echo 'command -v fnm >/dev/null 2>&1 && eval "$(fnm env --shell bash)"'
    echo 'export PATH="/usr/local/bin:$PATH"  # config launchers (codex hooks) win over fnm'
    echo; cat "$HOME/.bashrc" 2>/dev/null || true; } > "$HOME/.bashrc.new" && mv "$HOME/.bashrc.new" "$HOME/.bashrc"
fi
export PATH="$HOME/.local/bin:$HOME/.deno/bin:$HOME/.local/share/fnm:$PATH"

# fnm (no checksum file is published; GitHub release over TLS) + Node from the pin
if ! command -v fnm >/dev/null; then
  curl -fsSLo fnm.zip https://github.com/Schniz/fnm/releases/latest/download/fnm-linux.zip
  mkdir -p "$HOME/.local/share/fnm" && unz fnm.zip "$HOME/.local/share/fnm" && chmod +x "$HOME/.local/share/fnm/fnm"
fi
eval "$(fnm env --shell bash)"
node_pin="$(pin .nvmrc)"; node_pin="${node_pin:-lts-latest}"
fnm install "$node_pin" && fnm default "$node_pin" && fnm use "$node_pin" >/dev/null
# node, npm and npx on the non-login PATH that hc terminals and `hc exec` get: links to fnm's default
# alias, so they follow `fnm default` and need no `bash -lc`.
for b in node npm npx; do ln -sf "$HOME/.local/share/fnm/aliases/default/bin/$b" "$HOME/.local/bin/$b"; done

# Deno from the pin, sha256 checked against the release's own checksum file
deno_pin="$(pin .dvmrc)"
if [ -z "$deno_pin" ]; then deno_pin="$(curl -fsSL https://dl.deno.land/release-latest.txt | tr -d 'v\n')"; fi
if [ "$(deno --version 2>/dev/null | head -1 | awk '{print $2}')" != "$deno_pin" ]; then
  base="https://github.com/denoland/deno/releases/download/v$deno_pin/deno-x86_64-unknown-linux-gnu.zip"
  curl -fsSLo deno.zip "$base" && curl -fsSLo deno.sha "$base.sha256sum"
  echo "$(awk '{print $1}' deno.sha)  deno.zip" | sha256sum --check --strict
  mkdir -p "$HOME/.deno/bin" && unz deno.zip "$HOME/.deno/bin" && chmod +x "$HOME/.deno/bin/deno"
fi

# Codex, Playwright and Bun (gstack needs Bun; npm avoids the curl|bash installer)
npm install -g @openai/codex@latest playwright@latest bun@latest >/dev/null
npx -y playwright install chromium >/dev/null

# Claude Code, Anthropic's native installer (downloaded to a file, then run)
if [ ! -x "$HOME/.local/bin/claude" ]; then
  curl -fsSLo claude-install.sh https://claude.ai/install.sh && bash claude-install.sh
fi

cd "$HOME" && rm -rf "$HOME/.cache/remote-box"
echo "node $(node --version) deno $(deno --version | head -1 | awk '{print $2}') codex $(codex --version | awk '{print $NF}') claude $("$HOME/.local/bin/claude" --version | awk '{print $1}') bun $(bun --version)"
