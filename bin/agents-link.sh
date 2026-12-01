#!/usr/bin/env bash
# agents-link.sh — wire the config repo at $AGENT_HOME (~/.agents) into each host that reads it.
#
#   agents-link.sh install   create or repair every link (idempotent; never deletes a real file)
#   agents-link.sh check     exit 1 and list each missing or drifted link; changes nothing
#   agents-link.sh repair    fix drift quietly, naming only what it fixed; SessionStart runs this
#
# Claude Code keeps ~/.claude as its runtime home, so the files it reads there become links:
#   ~/.claude/CLAUDE.md, ~/.claude/settings.json, ~/.claude/rules  -> $AGENT_HOME/<same>
#   ~/.claude/skills/<plugin>  a REAL folder: .claude-plugin/plugin.json copied, each skills/<name>
#                              linked. Measured 2026-11-28 on Claude Code 2.1.321: this shape loads in
#                              the CLI and matches the per-skill links the desktop app already loads.
# Codex reads ~/.agents/skills natively; machine-local work plugins (work/sk-*) get a link there.
# Outside links: ~/.gitignore_global, ~/.zsh-work-codex.zsh, and each installed host's global
# instruction file (below). A real file there is reported and left alone, never moved.
# Cost: builtin tests only (one cmp per plugin manifest), no network; safe on every session start.
set -u

MODE="${1:-check}"
A="${AGENT_HOME:-$HOME/.agents}"
C="${AGENT_CLAUDE_HOME:-$HOME/.claude}"
drift=0
say() { [ "$MODE" = repair ] || printf '%s\n' "$*"; }
fixed() { printf 'agents-link: %s\n' "$*" >&2; }

# link <target> <path>: make <path> a symlink to <target>.
link() {
  local target="$1" path="$2"
  [ -e "$target" ] || { say "missing target: $target"; drift=1; return; }
  # Builtins only (no readlink subprocess): this runs on every session start.
  if [ -L "$path" ] && [ "$path" -ef "$target" ]; then return; fi
  drift=1
  if [ "$MODE" = check ]; then say "drift: $path -> $target"; return; fi
  if [ -e "$path" ] && [ ! -L "$path" ]; then
    if [ "${3:-}" = outside ]; then
      # A real dotfile the user owns: report it, never move it (bootstrap.sh guides that step).
      fixed "left the real file $path in place; link it to $target by hand"; return
    fi
    # A real file where a host link belongs (Claude Code rewrote settings.json, say): keep it beside.
    mv "$path" "$path.pre-agents-link.$(date +%Y%m%d%H%M%S)"
    fixed "moved a real $path aside"
  fi
  mkdir -p "${path%/*}"
  ln -sfn "$target" "$path"
  fixed "linked $path -> $target"
}

# plugin <source plugin dir> <dest>: real folder, copied manifest, one link per skill.
plugin() {
  local src="$1" dst="$2" s l
  [ -d "$src/skills" ] || return 0
  if [ -L "$dst" ]; then
    drift=1
    if [ "$MODE" = check ]; then say "drift: $dst is a link, expected a folder"; return; fi
    rm "$dst"
  fi
  if ! cmp -s "$src/.claude-plugin/plugin.json" "$dst/.claude-plugin/plugin.json" 2>/dev/null; then
    drift=1
    if [ "$MODE" = check ]; then say "drift: $dst/.claude-plugin/plugin.json"; return; fi
    mkdir -p "$dst/.claude-plugin" "$dst/skills"
    cp "$src/.claude-plugin/plugin.json" "$dst/.claude-plugin/plugin.json"
    fixed "wrote $dst/.claude-plugin/plugin.json"
  fi
  for s in "$src"/skills/*/; do
    [ -d "$s" ] || continue
    s="${s%/}"; link "$s" "$dst/skills/${s##*/}"
  done
  # A skill removed or renamed at the source leaves a dangling link: drop it.
  for l in "$dst"/skills/*; do
    if [ -L "$l" ] && [ ! -e "$l" ]; then
      drift=1
      if [ "$MODE" = check ]; then say "stale: $l"; else rm "$l"; fixed "removed stale $l"; fi
    fi
  done
}

case "$MODE" in install|check|repair) ;; *) echo "usage: agents-link.sh install|check|repair" >&2; exit 2 ;; esac
[ -e "$A/.git" ] || { echo "agents-link: $A is not the config repo" >&2; exit 1; }

link "$A/CLAUDE.md" "$C/CLAUDE.md"
link "$A/settings.json" "$C/settings.json"
link "$A/rules" "$C/rules"
plugin "$A/skills/sk" "$C/skills/sk"
for w in "$A"/work/sk-*/; do
  [ -d "$w" ] || continue
  w="${w%/}"
  plugin "$w" "$C/skills/${w##*/}"
  link "$w" "$A/skills/${w##*/}"
done
link "$A/dotfiles/gitignore_global" "$HOME/.gitignore_global" outside
link "$A/dotfiles/zsh-work-codex.zsh" "$HOME/.zsh-work-codex.zsh" outside

# Every other agent host, only when installed (its home exists): the one global entry file goes into
# the host's user-level instruction slot. Paths from each vendor's docs, listed in
# references/agent-hosts.md § Host matrix; add a host there and here together.
host() { [ -d "$1" ] && link "$A/dotfiles/global-AGENTS.md" "$1/$2" outside; return 0; }
host "${CODEX_HOME:-$HOME/.codex}" AGENTS.md
host "${COPILOT_HOME:-$HOME/.copilot}" copilot-instructions.md
host "$HOME/.config/opencode" AGENTS.md
host "${GEMINI_CLI_HOME:-$HOME/.gemini}" GEMINI.md
host "$HOME/.config/goose" AGENTS.md

# Gemini CLI finds skills one level deep only (<root>/<name>/SKILL.md), so it gets one link per sk
# skill in its own root; Codex, Copilot, opencode and Cursor walk ~/.agents/skills recursively.
flat() {
  local root="$1" s l
  [ -d "${root%/skills}" ] || return 0
  for s in "$A"/skills/sk/skills/*/; do
    [ -d "$s" ] || continue
    s="${s%/}"; link "$s" "$root/${s##*/}"
  done
  for l in "$root"/*; do
    if [ -L "$l" ] && [ ! -e "$l" ]; then
      drift=1
      if [ "$MODE" = check ]; then say "stale: $l"; else rm "$l"; fixed "removed stale $l"; fi
    fi
  done
}
flat "${GEMINI_CLI_HOME:-$HOME/.gemini}/skills"
# Codex auto mode in the Codex config itself, so every start gets it, launcher or not (bin/agent_runtime.py
# codex_defaults; Simon 2026-12-02). Adds only missing keys; a value already set stays.
if [ "$MODE" != check ] && [ -d "$HOME/.codex" ] && [ -f "$A/bin/agent_runtime.py" ]; then
  out="$(python3 "$A/bin/agent_runtime.py" codex-defaults 2>&1)" && [ -n "$out" ] && fixed "$out"
fi

[ "$MODE" = check ] && exit "$drift"
exit 0
