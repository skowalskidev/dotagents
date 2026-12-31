#!/usr/bin/env bash
# agents-link.sh — wire the config repo at $AGENT_HOME (~/.agents) into each host that reads it.
#
#   agents-link.sh install   create or repair every link (idempotent; never deletes a real file)
#   agents-link.sh check     exit 1 and list each missing or drifted link; changes nothing
#   agents-link.sh repair    fix drift quietly, naming only what it fixed; SessionStart runs this
#
# Claude Code keeps ~/.claude as its runtime home, so the files it reads there become links:
#   ~/.claude/CLAUDE.md, ~/.claude/settings.json, ~/.claude/rules, ~/.claude/output-styles  -> $AGENT_HOME/<same>
#   ~/.claude/skills/<plugin>  a REAL folder: .claude-plugin/plugin.json copied, each skills/<name>
#                              linked. Measured 2026-11-28 on Claude Code 2.1.321: this shape loads in
#                              the CLI and matches the per-skill links the desktop app already loads.
# Codex reads ~/.agents/skills natively; machine-local work plugins (work/sk-*) get a link there.
# Outside links: ~/.gitignore_global, ~/.zsh-work-codex.zsh, ~/.local/bin/git (macOS, real_git below), and each installed host's global
# instruction file (below). A real file there is reported and left alone, never moved.
# Herdr app (only when its home exists): the look comes from the Dark Night repo (cloned to ~/dev/dark-night-herdr,
# installed by its scripts/install.sh); Simon's personal Herdr files in dotfiles/herdr-app/ are COPIED into
# ~/.config/herdr-app (HERDR_APP_HOME), never linked: Herdr reloads live only on a write to the real file in
# its folder. A live file that differs is reported by check and never overwritten (it may hold newer edits).
#   agents-link.sh herdr-capture <root>   copy the live personal Herdr files into <root>/dotfiles/herdr-app
#   agents-link.sh herdr-theme-sync       commit live look changes locally (home) or take the published repo
#   agents-link.sh herdr-theme-status     report unpublished home look changes without network or writes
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

# Herdr: the look (theme, layout, mods, icons, sounds, the look's settings keys) lives in the Dark Night repo,
# which installs and captures it itself (scripts/install.sh, scripts/capture.sh). This repo keeps only Simon's
# personal Herdr files, relative to dotfiles/herdr-app and ~/.config/herdr-app. Never Herdr's generated or
# runtime files (AGENTS.md, *.d.ts, icons/, data/, telemetry/, frame/, shared.json, installed.json, seen.json,
# view.json, window.json, layouts/.state/, herdr-app.sock).
HERDR_FILES="settings.json keys.json AGENTS.local.md"
HD="${HERDR_APP_HOME:-$HOME/.config/herdr-app}"
HSRC="$A/dotfiles/herdr-app"
THEME_REPO="${DARK_NIGHT_REPO:-https://github.com/skowalskidev/dark-night-herdr.git}"
THEME_DIR="${DARK_NIGHT_DIR:-$HOME/dev/dark-night-herdr}"
herdr_fresh=0

# copyin <src> <dst>: copy a missing file in. A differing live file: check and repair report it and never
# overwrite it (it may hold newer edits); install, the explicit setup step, sets it aside with a timestamp
# and copies the saved one in (a fresh Herdr writes its own default settings.json before install runs).
copyin() {
  local src="$1" dst="$2"
  [ -e "$dst" ] && cmp -s "$src" "$dst" && return
  drift=1
  if [ -e "$dst" ] && [ "$MODE" = install ]; then
    mv "$dst" "$dst.pre-agents-link.$(date +%Y%m%d%H%M%S)"; cp "$src" "$dst"; herdr_fresh=1
    fixed "set the live $dst aside and copied the saved one in"; return
  fi
  if [ -e "$dst" ]; then
    say "differs: $dst (live edits? agents-link.sh herdr-capture <config-update worktree>)"; return
  fi
  if [ "$MODE" = check ]; then say "missing: $dst"; return; fi
  mkdir -p "${dst%/*}"; cp "$src" "$dst"; fixed "copied $dst"; herdr_fresh=1
}

# The look: install clones the Dark Night repo and runs its installer (backs up what it replaces, clones and
# patches the mods through a running Herdr); check and repair only report what differs, because a live
# difference is an edit herdr-theme-sync takes to the repo, never one to overwrite.
look() {
  if [ ! -d "$THEME_DIR/.git" ]; then
    drift=1
    [ "$MODE" = install ] || { say "missing: $THEME_DIR (agents-link.sh install clones $THEME_REPO)"; return 0; }
    git clone -q "$THEME_REPO" "$THEME_DIR" || { fixed "could not clone $THEME_REPO; rerun agents-link.sh install"; return 0; }
    fixed "cloned $THEME_REPO into $THEME_DIR"
  fi
  local out
  if [ "$MODE" = install ]; then
    out="$(HERDR_APP_HOME="$HD" bash "$THEME_DIR/scripts/install.sh" 2>&1)" || drift=1
    printf '%s\n' "$out" | grep -q -E 'installed|cloned|replaced|set the look' && { herdr_fresh=1; fixed "$out"; }
  elif ! out="$(HERDR_APP_HOME="$HD" bash "$THEME_DIR/scripts/install.sh" --check 2>&1)"; then
    drift=1; say "$out (live edits go to the repo with agents-link.sh herdr-theme-sync)"
  fi
}

theme_status() {
  [ -d "$THEME_DIR/.git" ] || return 0
  python3 "$A/bin/config_home.py" is-home >/dev/null 2>&1 || return 0
  if [ -n "$(git -C "$THEME_DIR" status --porcelain)" ]; then
    fixed "local look changes awaiting capture"; return 0
  fi
  local ahead
  ahead="$(git -C "$THEME_DIR" rev-list --count '@{upstream}..HEAD' 2>/dev/null)" || {
    fixed "local look publication status unknown (no upstream)"; return 0;
  }
  [ "$ahead" = 0 ] || fixed "local look commit waiting for push"
  return 0
}

# herdr-theme-sync: capture and commit home edits locally, never publish from a startup hook.
# Other machines pull the published look, then install.
# hooks/config-status.sh runs it detached at session start; one sync at a time.
theme_sync() {
  [ -d "$THEME_DIR/.git" ] || return 0
  local lock="${TMPDIR:-/tmp}/agents-herdr-theme-sync.lock" note=""
  mkdir "$lock" 2>/dev/null || return 0
  trap 'rmdir "$lock" 2>/dev/null' RETURN
  if ! python3 "$A/bin/config_home.py" is-home >/dev/null 2>&1; then
    git -C "$THEME_DIR" pull -q --ff-only || { echo "theme sync: $THEME_DIR did not fast-forward; resolve it by hand" >&2; return 1; }
    HERDR_APP_HOME="$HD" bash "$THEME_DIR/scripts/install.sh" --check >/dev/null 2>&1 && return 0
    HERDR_APP_HOME="$HD" bash "$THEME_DIR/scripts/install.sh" >/dev/null 2>&1 && fixed "took the Dark Night look from $THEME_REPO"; return
  fi
  HERDR_APP_HOME="$HD" bash "$THEME_DIR/scripts/capture.sh" >/dev/null || { echo "theme sync: capture failed" >&2; return 1; }
  if [ -z "$(git -C "$THEME_DIR" status --porcelain)" ]; then
    theme_status; return 0
  fi
  python3 "$THEME_DIR/scripts/palette.py" || { echo "theme sync: palette.py failed" >&2; return 1; }
  local shot ws
  shot="${DARK_NIGHT_SHOT:-$THEME_DIR/scripts/screenshot.sh}"; ws="${DARK_NIGHT_WORKSPACE_SHOT:-$THEME_DIR/scripts/workspace.sh}"
  bash "$shot" >/dev/null 2>&1 || note=" (terminal preview not retaken: run $shot by hand)"
  bash "$ws" >/dev/null 2>&1 || note="$note (workspace image not retaken: run $ws by hand)"
  git -C "$THEME_DIR" add -A \
    && printf 'feat: update the look from Herdr\n' | git -C "$THEME_DIR" commit -q -F - \
    || { echo "theme sync: local commit failed in $THEME_DIR" >&2; return 1; }
  fixed "local look commit waiting for push$note"
}

herdr() {
  [ -d "$HD" ] && [ -d "$HSRC" ] || return 0
  local f
  for f in $HERDR_FILES; do [ -e "$HSRC/$f" ] && copyin "$HSRC/$f" "$HD/$f"; done
  look
  # Which theme is shown is Herdr runtime state (layouts/.state/, never tracked): a run that set the look up
  # also picks paper for light mode (the repo's installer already picked the dark-night layout/theme).
  if [ "$MODE" = install ] && [ "$herdr_fresh" = 1 ]; then
    herdr-app do app.theme '{"name":"paper"}' >/dev/null 2>&1 \
      && fixed "showed paper for light mode" \
      || fixed "could not select paper for light mode (is Herdr running?); rerun agents-link.sh install"
  fi
  return 0
}

capture() {
  local root="$1" f out
  [ -d "$root/dotfiles" ] || { echo "agents-link: $root is not a config checkout" >&2; exit 1; }
  [ -d "$HD" ] || { echo "agents-link: no Herdr home at $HD" >&2; exit 1; }
  out="$root/dotfiles/herdr-app"; mkdir -p "$out"
  for f in $HERDR_FILES; do [ -e "$HD/$f" ] && cp "$HD/$f" "$out/$f"; done
  echo "captured Simon's personal Herdr files into $out (the look goes to $THEME_DIR with herdr-theme-sync); read the diff before landing"
}

case "$MODE" in install|check|repair) ;; herdr-capture|herdr-theme-sync|herdr-theme-status) ;;
  *) echo "usage: agents-link.sh install|check|repair|herdr-capture <root>|herdr-theme-sync|herdr-theme-status" >&2; exit 2 ;; esac
[ -e "$A/.git" ] || { echo "agents-link: $A is not the config repo" >&2; exit 1; }
if [ "$MODE" = herdr-capture ]; then capture "${2:?usage: agents-link.sh herdr-capture <root>}"; exit 0; fi
if [ "$MODE" = herdr-theme-sync ]; then [ -d "$HD" ] || exit 0; theme_sync; exit $?; fi
if [ "$MODE" = herdr-theme-status ]; then theme_status; exit $?; fi

link "$A/CLAUDE.md" "$C/CLAUDE.md"
link "$A/settings.json" "$C/settings.json"
link "$A/rules" "$C/rules"
link "$A/output-styles" "$C/output-styles"
plugin "$A/skills/sk" "$C/skills/sk"
for w in "$A"/work/sk-*/; do
  [ -d "$w" ] || continue
  w="${w%/}"
  plugin "$w" "$C/skills/${w##*/}"
  link "$w" "$A/skills/${w##*/}"
done
link "$A/dotfiles/gitignore_global" "$HOME/.gitignore_global" outside
link "$A/dotfiles/zsh-work-codex.zsh" "$HOME/.zsh-work-codex.zsh" outside

# macOS: /usr/bin/git only looks up the git of Xcode and starts that one, 8 ms more for each of thousands of calls an hour. A link to
# that git stands before it on the PATH. With another git there (Homebrew's), or on Linux, there is no link and a former one goes.
real_git() {
  local at="$HOME/.local/bin/git" next="" g
  case "$OSTYPE" in darwin*) ;; *) return 0 ;; esac
  while IFS= read -r g; do [ "$g" = "$at" ] || { next="$g"; break; }; done <<< "$(type -aP git)"
  if [ "$next" = /usr/bin/git ]; then
    [ -L "$at" ] && [ -x "$at" ] && return 0
    g="$(xcrun -f git 2>/dev/null)" && [ -x "$g" ] && link "$g" "$at" outside
  elif [ -L "$at" ]; then
    case "$(readlink "$at")" in */Developer/*)
      drift=1
      if [ "$MODE" = check ]; then say "stale: $at"; else rm "$at"; fixed "removed $at: $next is the git in use"; fi ;; esac
  fi
  return 0
}
real_git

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
herdr
# Codex auto mode in the Codex config itself, so every start gets it, launcher or not (bin/agent_runtime.py
# codex_defaults; Simon 2026-12-02). Adds only missing keys; a value already set stays.
if [ "$MODE" != check ] && [ -d "$HOME/.codex" ] && [ -f "$A/bin/agent_runtime.py" ]; then
  out="$(python3 "$A/bin/agent_runtime.py" codex-defaults 2>&1)" && [ -n "$out" ] && fixed "$out"
fi

[ "$MODE" = check ] && exit "$drift"
exit 0
