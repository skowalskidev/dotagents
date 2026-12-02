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
# Herdr app (only when its home exists): Simon's own files in dotfiles/herdr-app/ are COPIED into
# ~/.config/herdr-app (HERDR_APP_HOME), never linked: Herdr reloads live only on a write to the real
# file in its folder (measured 2026-12-02: an edit through a symlinked theme did not reload, the same
# edit to a real file did). A missing file is copied in; a live file that differs is reported by check
# and never overwritten (it may hold newer edits): `agents-link.sh herdr-capture <worktree>` copies
# the live files back into a config-update worktree. each cloned mod (simon-spaces, simon-agents) is a patch
# over its shipped mod (no Herdr code in this public repo): install clones it with herdr-app and applies it.
#   agents-link.sh herdr-capture <root>   copy the live Herdr files and mod patch into <root>/dotfiles/herdr-app
#   agents-link.sh herdr-theme-sync       push a live Dark Night theme edit to its repo (home) or take the repo's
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

# Simon's own Herdr files, relative to dotfiles/herdr-app and ~/.config/herdr-app. Never Herdr's generated
# or runtime files (AGENTS.md, *.d.ts, icons/, data/, telemetry/, frame/, shared.json, installed.json,
# seen.json, view.json, window.json, layouts/.state/, herdr-app.sock).
HERDR_FILES="layouts/simon.json settings.json keys.json AGENTS.local.md mods/simon-spaces/cloud.svg mods/simon-spaces/orchestrator.svg mods/simon-spaces/reviewer.svg sounds/silent.mp3 sounds/herdr-done.mp3 sounds/herdr-blocked.mp3"
# <shipped mod>:<Simon's clone>, each tracked as dotfiles/herdr-app/mods/<clone>.patch over a fresh clone's main.js:
# the shipped file with its own names rewritten (mods/<shipped>/ and mod: "<shipped>"), as mod.clone does.
HERDR_MODS="spaces:simon-spaces agents:simon-agents toast:simon-toast"
# Shared mod modules: one tracked file in dotfiles/herdr-app/mods/, copied into each clone (a mod cannot
# import from another mod's folder).
HERDR_SHARED="roles.js"
HD="${HERDR_APP_HOME:-$HOME/.config/herdr-app}"
HSRC="$A/dotfiles/herdr-app"
herdr_fresh=0

# copyin <src> <dst>: copy a missing file in. A differing live file: check and repair report it and never
# overwrite it (it may hold newer edits); install, the explicit setup step, sets it aside with a timestamp
# and copies the saved one in (a fresh Herdr writes its own default settings.json before install runs).
copyin() {
  local src="$1" dst="$2" fix="${3:-agents-link.sh herdr-capture <config-update worktree>}"
  [ -e "$dst" ] && cmp -s "$src" "$dst" && return
  drift=1
  if [ -e "$dst" ] && [ "$MODE" = install ]; then
    mv "$dst" "$dst.pre-agents-link.$(date +%Y%m%d%H%M%S)"; cp "$src" "$dst"; herdr_fresh=1
    fixed "set the live $dst aside and copied the saved one in"; return
  fi
  if [ -e "$dst" ]; then
    say "differs: $dst (live edits? $fix)"; return
  fi
  if [ "$MODE" = check ]; then say "missing: $dst"; return; fi
  mkdir -p "${dst%/*}"; cp "$src" "$dst"; fixed "copied $dst"; herdr_fresh=1
}

# clonemod <shipped> <clone>: install clones the shipped mod (Herdr must run) and applies the patch;
# check and repair report a missing or changed clone. The mods come first: mod.clone refuses a taken name
# (an asset file copied into mods/<clone>/ first would block it).
clonemod() {
  local from="$1" mod="$HD/mods/$2" patch="$HSRC/mods/$2.patch"
  [ -f "$patch" ] || return 0
  if [ ! -d "$mod" ]; then
    drift=1
    if [ "$MODE" != install ]; then say "missing: $mod (agents-link.sh install clones it)"; return 0; fi
    herdr-app do mod.clone "{\"name\":\"$from\",\"as\":\"$2\"}" >/dev/null 2>&1 \
      && patch -s -p1 -d "$mod" < "$patch" && fixed "cloned $from as $mod and applied its patch" && herdr_fresh=1 \
      || fixed "could not clone the $from mod (is Herdr running?); rerun agents-link.sh install"
  elif ! patch --dry-run -R -s -f -p1 -d "$mod" < "$patch" >/dev/null 2>&1; then
    drift=1; say "differs: $mod (live edits? agents-link.sh herdr-capture <config-update worktree>)"
  fi
}

# Dark Night, the Herdr theme, lives in its own public repo. install clones it beside Simon's other repos
# and copies the theme in like any Herdr file; herdr-theme-sync keeps the live theme and the repo in step.
THEME_REPO="${DARK_NIGHT_REPO:-https://github.com/skowalskidev/dark-night-herdr.git}"
THEME_DIR="${DARK_NIGHT_DIR:-$HOME/dev/dark-night-herdr}"
THEME="themes/dark-night.json"

theme() {
  if [ ! -d "$THEME_DIR/.git" ]; then
    drift=1
    [ "$MODE" = install ] || { say "missing: $THEME_DIR (agents-link.sh install clones $THEME_REPO)"; return 0; }
    git clone -q "$THEME_REPO" "$THEME_DIR" || { fixed "could not clone $THEME_REPO; rerun agents-link.sh install"; return 0; }
    fixed "cloned $THEME_REPO into $THEME_DIR"
  fi
  copyin "$THEME_DIR/$THEME" "$HD/$THEME" "agents-link.sh herdr-theme-sync"
}

# herdr-theme-sync: the home machine is where Simon edits the theme, so a live theme that differs goes
# up: copied into the clone, palette.md and the preview retaken, committed and pushed. Every other machine
# takes the repo's: pull, then copy it over its live file. hooks/config-status.sh runs it at session start.
theme_sync() {
  local live="$HD/$THEME" repo="$THEME_DIR/$THEME" shot note=""
  [ -f "$live" ] && [ -d "$THEME_DIR/.git" ] || return 0
  # One sync at a time: several sessions can start together.
  local lock="${TMPDIR:-/tmp}/agents-herdr-theme-sync.lock"
  mkdir "$lock" 2>/dev/null || return 0
  trap 'rmdir "$lock" 2>/dev/null' RETURN
  git -C "$THEME_DIR" pull -q --ff-only || { echo "theme sync: $THEME_DIR did not fast-forward; resolve it by hand" >&2; return 1; }
  cmp -s "$live" "$repo" && return 0
  if ! python3 "$A/bin/config_home.py" is-home >/dev/null 2>&1; then
    cp "$repo" "$live" && fixed "took the Dark Night theme from $THEME_REPO"; return
  fi
  cp "$live" "$repo"
  python3 "$THEME_DIR/scripts/palette.py" || { echo "theme sync: palette.py failed" >&2; return 1; }
  shot="${DARK_NIGHT_SHOT:-$THEME_DIR/scripts/screenshot.sh}"
  bash "$shot" >/dev/null 2>&1 || note=" (preview not retaken: run $shot by hand)"
  # The README's whole-workspace image: Simon's layout, mods and role marks on a staged neutral workspace.
  ws="${DARK_NIGHT_WORKSPACE_SHOT:-$A/bin/herdr-workspace-shot.sh}"
  bash "$ws" "$THEME_DIR/assets/workspace.png" >/dev/null 2>&1 || note="$note (workspace image not retaken: run $ws by hand)"
  git -C "$THEME_DIR" add -A -- "$THEME" palette.md "$([ -d "$THEME_DIR/assets" ] && echo assets || echo "$THEME")" \
    && printf 'feat: update the theme from Herdr\n' | git -C "$THEME_DIR" commit -q -F - \
    && git -C "$THEME_DIR" push -q || { echo "theme sync: commit or push failed in $THEME_DIR" >&2; return 1; }
  fixed "pushed the live Dark Night theme to $THEME_REPO$note"
}

herdr() {
  [ -d "$HD" ] && [ -d "$HSRC" ] || return 0
  local f pair
  for pair in $HERDR_MODS; do clonemod "${pair%%:*}" "${pair#*:}"; done
  for f in $HERDR_FILES; do [ -e "$HSRC/$f" ] && copyin "$HSRC/$f" "$HD/$f"; done
  theme
  for f in $HERDR_SHARED; do for pair in $HERDR_MODS; do
    [ -e "$HSRC/mods/$f" ] && [ -f "$HSRC/mods/${pair#*:}.patch" ] && copyin "$HSRC/mods/$f" "$HD/mods/${pair#*:}/$f"; done; done
  # Which layout and theme are shown is Herdr's runtime state (layouts/.state/, never tracked), so a fresh
  # install selects them: the simon layout, dark-night for dark mode and paper for light (AGENTS.local.md).
  # Only after this run set the look up, so a re-run never overrides a pick Simon made since.
  if [ "$MODE" = install ] && [ "$herdr_fresh" = 1 ]; then
    herdr-app do layout.switch '{"name":"simon"}' >/dev/null 2>&1 \
      && herdr-app do app.theme '{"name":"dark-night"}' >/dev/null 2>&1 \
      && herdr-app do app.theme '{"name":"paper"}' >/dev/null 2>&1 \
      && fixed "showed the simon layout with dark-night (dark) and paper (light)" \
      || fixed "could not select the simon layout and theme (is Herdr running?); rerun agents-link.sh install"
  fi
  return 0
}

capture() {
  local root="$1" f out pair
  [ -d "$root/dotfiles" ] || { echo "agents-link: $root is not a config checkout" >&2; exit 1; }
  [ -d "$HD" ] || { echo "agents-link: no Herdr home at $HD" >&2; exit 1; }
  out="$root/dotfiles/herdr-app"
  for f in $HERDR_FILES; do
    [ -e "$HD/$f" ] || continue
    case "$f" in */*) mkdir -p "$out/${f%/*}" ;; *) mkdir -p "$out" ;; esac
    cp "$HD/$f" "$out/$f"
  done
  mkdir -p "$out/mods"
  for f in $HERDR_SHARED; do for pair in $HERDR_MODS; do
    [ -e "$HD/mods/${pair#*:}/$f" ] && cp "$HD/mods/${pair#*:}/$f" "$out/mods/$f" && break; done; done
  for pair in $HERDR_MODS; do
    [ -d "$HD/mods/${pair#*:}" ] || continue
    sed -e "s#mods/${pair%%:*}/#mods/${pair#*:}/#g" -e "s#mod: \"${pair%%:*}\"#mod: \"${pair#*:}\"#g" \
      "$HD/mods/${pair%%:*}/main.js" | diff -u - "$HD/mods/${pair#*:}/main.js" \
      | sed -e '1s|^--- .*|--- a/main.js|' -e '2s|^+++ .*|+++ b/main.js|' > "$out/mods/${pair#*:}.patch"
  done
  echo "captured $HD into $out; read the diff before landing"
}

case "$MODE" in install|check|repair) ;; herdr-capture|herdr-theme-sync) ;;
  *) echo "usage: agents-link.sh install|check|repair|herdr-capture <root>|herdr-theme-sync" >&2; exit 2 ;; esac
[ -e "$A/.git" ] || { echo "agents-link: $A is not the config repo" >&2; exit 1; }
if [ "$MODE" = herdr-capture ]; then capture "${2:?usage: agents-link.sh herdr-capture <root>}"; exit 0; fi
if [ "$MODE" = herdr-theme-sync ]; then [ -d "$HD" ] || exit 0; theme_sync; exit $?; fi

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
herdr
# Codex auto mode in the Codex config itself, so every start gets it, launcher or not (bin/agent_runtime.py
# codex_defaults; Simon 2026-12-02). Adds only missing keys; a value already set stays.
if [ "$MODE" != check ] && [ -d "$HOME/.codex" ] && [ -f "$A/bin/agent_runtime.py" ]; then
  out="$(python3 "$A/bin/agent_runtime.py" codex-defaults 2>&1)" && [ -n "$out" ] && fixed "$out"
fi

[ "$MODE" = check ] && exit "$drift"
exit 0
