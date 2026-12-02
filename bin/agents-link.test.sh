#!/usr/bin/env bash
# Tests for bin/agents-link.sh in a throwaway HOME. Usage: bash bin/agents-link.test.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
LINK="$HERE/agents-link.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
fails=0
pass() { printf 'ok   %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
check() { if eval "$2"; then pass "$1"; else fail "$1"; fi; }

export HOME="$T/home"
# Host homes come from env when set (CODEX_HOME is set in Simon's shell): unset them, or the
# sandbox run would repoint the real host files.
unset CODEX_HOME COPILOT_HOME GEMINI_CLI_HOME AGENT_HOME AGENT_CLAUDE_HOME
A="$HOME/.agents"; C="$HOME/.claude"
mkdir -p "$A/.git" "$A/rules" "$A/dotfiles" "$A/skills/sk/.claude-plugin" "$A/skills/sk/skills/alpha" \
         "$A/work/sk-work/.claude-plugin" "$A/work/sk-work/skills/beta" "$C/skills/gstack" "$HOME/.codex" "$HOME/.copilot" "$HOME/.gemini"
echo '# g' > "$A/CLAUDE.md"; echo '{}' > "$A/settings.json"; echo r > "$A/rules/r.md"
echo '{"name":"sk"}' > "$A/skills/sk/.claude-plugin/plugin.json"; echo s > "$A/skills/sk/skills/alpha/SKILL.md"
echo '{"name":"sk-work"}' > "$A/work/sk-work/.claude-plugin/plugin.json"; echo s > "$A/work/sk-work/skills/beta/SKILL.md"
for f in global-AGENTS.md gitignore_global zsh-work-codex.zsh; do echo x > "$A/dotfiles/$f"; done
echo '{"real":1}' > "$C/settings.json"   # a real file where a link belongs
echo mine > "$HOME/.gitignore_global"     # a real dotfile the user owns

bash "$LINK" check >/dev/null; check "check reports drift on a fresh machine" '[ $? -eq 1 ]'
bash "$LINK" install >/dev/null 2>&1
check "install links CLAUDE.md" '[ "$(readlink "$C/CLAUDE.md")" = "$A/CLAUDE.md" ]'
check "install links rules" '[ "$(readlink "$C/rules")" = "$A/rules" ]'
check "install keeps a real settings.json aside" 'ls "$C"/settings.json.pre-agents-link.* >/dev/null 2>&1 && [ -L "$C/settings.json" ]'
check "sk is a real folder with a copied manifest" '[ -d "$C/skills/sk" ] && [ ! -L "$C/skills/sk" ] && cmp -s "$A/skills/sk/.claude-plugin/plugin.json" "$C/skills/sk/.claude-plugin/plugin.json"'
check "each sk skill is a link" '[ "$(readlink "$C/skills/sk/skills/alpha")" = "$A/skills/sk/skills/alpha" ]'
check "work plugin wired for Claude and Codex" '[ -L "$C/skills/sk-work/skills/beta" ] && [ "$(readlink "$A/skills/sk-work")" = "$A/work/sk-work" ]'
check "third-party skills untouched" '[ -d "$C/skills/gstack" ] && [ ! -L "$C/skills/gstack" ]'
check "a real outside dotfile is left alone" '[ ! -L "$HOME/.gitignore_global" ] && [ "$(cat "$HOME/.gitignore_global")" = mine ]'
rm "$HOME/.gitignore_global"; bash "$LINK" install >/dev/null 2>&1
check "codex AGENTS.md linked" '[ "$(readlink "$HOME/.codex/AGENTS.md")" = "$A/dotfiles/global-AGENTS.md" ]'
check "copilot gets the global entry file" '[ "$(readlink "$HOME/.copilot/copilot-instructions.md")" = "$A/dotfiles/global-AGENTS.md" ]'
check "gemini gets GEMINI.md and one flat link per sk skill" '[ -L "$HOME/.gemini/GEMINI.md" ] && [ "$(readlink "$HOME/.gemini/skills/alpha")" = "$A/skills/sk/skills/alpha" ]'
check "an uninstalled host gets nothing" '[ ! -e "$HOME/.config/opencode" ] && [ ! -e "$HOME/.config/goose" ]'
bash "$LINK" check >/dev/null; check "check is clean after install" '[ $? -eq 0 ]'

# Drift: a renamed skill and a replaced settings link.
mv "$A/skills/sk/skills/alpha" "$A/skills/sk/skills/gamma"
rm "$C/settings.json"; echo '{}' > "$C/settings.json"
out="$(bash "$LINK" repair 2>&1)"
check "repair relinks a renamed skill for gemini too" '[ -L "$HOME/.gemini/skills/gamma" ] && [ ! -L "$HOME/.gemini/skills/alpha" ]'
check "repair relinks a renamed skill" '[ -L "$C/skills/sk/skills/gamma" ] && [ ! -e "$C/skills/sk/skills/alpha" ] && [ ! -L "$C/skills/sk/skills/alpha" ]'
check "repair restores the settings link" '[ -L "$C/settings.json" ]'
check "repair names what it fixed" 'printf "%s" "$out" | grep -q "linked"'
out="$(bash "$LINK" repair 2>&1)"
check "repair is silent with no drift" '[ -z "$out" ]'
bash "$LINK" bogus >/dev/null 2>&1; check "unknown mode exits 2" '[ $? -eq 2 ]'
AGENT_HOME="$T/nowhere" bash "$LINK" check >/dev/null 2>&1; check "refuses a non-repo AGENT_HOME" '[ $? -eq 1 ]'

# Herdr: copies, never links; live edits are reported, never overwritten; capture copies them back.
unset HERDR_APP_HOME
HD="$HOME/.config/herdr-app"; HS="$A/dotfiles/herdr-app"
mkdir -p "$HS/themes" "$HS/layouts" "$HS/mods/simon-spaces" "$HD/mods/simon-spaces" "$HD/mods/spaces"
# Dark Night: a bare repo stands in for GitHub; the theme clone is made the way install makes it.
DNR="$T/dark-night.git"; DNW="$T/dark-night-src"
mkdir -p "$DNW/themes" "$DNW/scripts" "$DNW/assets"
echo '{"background":"#000000"}' > "$DNW/themes/dark-night.json"
printf 'from pathlib import Path\nr=Path(__file__).resolve().parent.parent\n(r/"palette.md").write_text("palette of "+(r/"themes/dark-night.json").read_text())\n' > "$DNW/scripts/palette.py"
git -C "$DNW" init -q -b main && git -C "$DNW" -c user.name=t -c user.email=t@t add -A && git -C "$DNW" -c user.name=t -c user.email=t@t commit -qm init
git clone -q --bare "$DNW" "$DNR"
export DARK_NIGHT_REPO="$DNR" DARK_NIGHT_DIR="$HOME/dev/dark-night-herdr"
git clone -q "$DNR" "$DARK_NIGHT_DIR"; git -C "$DARK_NIGHT_DIR" config user.name t; git -C "$DARK_NIGHT_DIR" config user.email t@t
for f in layouts/simon.json settings.json keys.json AGENTS.local.md mods/simon-spaces/cloud.svg; do echo "repo $f" > "$HS/$f"; done
printf 'a\nb\n' > "$HD/mods/spaces/main.js"; printf 'a\nB\n' > "$HD/mods/simon-spaces/main.js"
(cd "$HD/mods" && diff -u spaces/main.js simon-spaces/main.js) | sed -e '1s|^--- .*|--- a/main.js|' -e '2s|^+++ .*|+++ b/main.js|' > "$HS/mods/simon-spaces.patch"
bash "$LINK" repair >/dev/null 2>&1
check "herdr files are copied, not linked" '[ -f "$HD/themes/dark-night.json" ] && [ ! -L "$HD/themes/dark-night.json" ] && [ "$(cat "$HD/settings.json")" = "repo settings.json" ]'
bash "$LINK" check >/dev/null; check "check is clean with herdr in step" '[ $? -eq 0 ]'
echo "live edit" > "$HD/themes/dark-night.json"
out="$(bash "$LINK" check)"; rc=$?
check "check reports a live herdr edit" '[ $rc -eq 1 ] && printf "%s" "$out" | grep -q "differs: .*dark-night.json"'
bash "$LINK" repair >/dev/null 2>&1
check "repair never overwrites a live herdr edit" '[ "$(cat "$HD/themes/dark-night.json")" = "live edit" ]'
echo "herdr default" > "$HD/settings.json"; HERDR_APP_HOME="$HD" PATH="$T/nobin:/usr/bin:/bin" bash "$LINK" install >/dev/null 2>&1
check "install sets a differing live file aside and copies the saved one" '[ "$(cat "$HD/settings.json")" = "repo settings.json" ] && ls "$HD"/settings.json.pre-agents-link.* >/dev/null 2>&1'
echo "live edit" > "$HD/themes/dark-night.json"
printf 'a\nC\n' > "$HD/mods/simon-spaces/main.js"
out="$(bash "$LINK" check)"; check "check reports a changed mod" 'printf "%s" "$out" | grep -q "differs: .*simon-spaces"'
echo "live keys" > "$HD/keys.json"
W="$T/wt"; mkdir -p "$W/dotfiles"
bash "$LINK" herdr-capture "$W" >/dev/null
check "capture copies live files and the mod patch back" '[ "$(cat "$W/dotfiles/herdr-app/keys.json")" = "live keys" ] && [ ! -e "$W/dotfiles/herdr-app/themes/dark-night.json" ] && grep -q "^+C" "$W/dotfiles/herdr-app/mods/simon-spaces.patch"'
check "capture writes top-level files as files" '[ -f "$W/dotfiles/herdr-app/settings.json" ] && [ -f "$W/dotfiles/herdr-app/AGENTS.local.md" ]'
check "capture never takes Herdr runtime files" '[ ! -e "$W/dotfiles/herdr-app/AGENTS.md" ] && [ ! -e "$W/dotfiles/herdr-app/shared.json" ]'

# A fresh install selects the layout and themes once (runtime state Herdr keeps outside these files);
# a re-run leaves Simon's later pick alone. A stub herdr-app records the calls; no real window is touched.
mkdir -p "$T/bin"; printf '#!/bin/sh\necho "$*" >> "%s/herdr-calls"\n[ "$2" = mod.clone ] && mkdir -p "$HERDR_APP_HOME/mods/simon-spaces" && printf "a\\nb\\n" > "$HERDR_APP_HOME/mods/simon-spaces/main.js"\nexit 0\n' "$T" > "$T/bin/herdr-app"; chmod +x "$T/bin/herdr-app"
export HERDR_APP_HOME="$T/fresh-herdr"; mkdir -p "$HERDR_APP_HOME"
DARK_NIGHT_DIR="$T/fresh-dn" PATH="$T/bin:$PATH" bash "$LINK" install >/dev/null 2>&1
check "fresh install clones the theme repo and copies the theme" '[ -d "$T/fresh-dn/.git" ] && cmp -s "$T/fresh-dn/themes/dark-night.json" "$HERDR_APP_HOME/themes/dark-night.json"'
check "fresh install copies the look and clones the mod" '[ -f "$HERDR_APP_HOME/layouts/simon.json" ] && grep -q "mod.clone" "$T/herdr-calls" && grep -q "^B$" "$HERDR_APP_HOME/mods/simon-spaces/main.js"'
check "fresh install shows the simon layout, dark-night and paper" 'grep -q "layout.switch {\"name\":\"simon\"}" "$T/herdr-calls" && grep -q "app.theme {\"name\":\"dark-night\"}" "$T/herdr-calls" && grep -q "app.theme {\"name\":\"paper\"}" "$T/herdr-calls"'
: > "$T/herdr-calls"; PATH="$T/bin:$PATH" bash "$LINK" install >/dev/null 2>&1
check "a re-run selects nothing" '! grep -q "layout.switch\|app.theme" "$T/herdr-calls"'
unset HERDR_APP_HOME

# herdr-theme-sync. Home machine: a changed colour in the live theme lands in the theme repo, with the
# palette and the preview step run. Other machines: the repo's newer theme replaces the live one.
mkdir -p "$A/bin"; printf 'import os,sys\nsys.exit(0 if os.environ.get("TEST_IS_HOME")=="1" else 1)\n' > "$A/bin/config_home.py"
printf '#!/bin/sh\necho shot > "%s/shot-ran"\n' "$T" > "$T/shot.sh"; chmod +x "$T/shot.sh"
printf '#!/bin/sh\necho ws > "%s/ws-ran"\n' "$T" > "$T/ws.sh"; chmod +x "$T/ws.sh"; export DARK_NIGHT_WORKSPACE_SHOT="$T/ws.sh"
echo '{"background":"#010203"}' > "$HD/themes/dark-night.json"
TEST_IS_HOME=1 DARK_NIGHT_SHOT="$T/shot.sh" bash "$LINK" herdr-theme-sync >"$T/sync.out" 2>&1; rc=$?; cat "$T/sync.out" >&2
check "home sync pushes a changed colour to the theme repo" '[ $rc -eq 0 ] && git -C "$DNR" show main:themes/dark-night.json | grep -q "#010203"'
check "home sync regenerates the palette and runs both screenshot steps" 'git -C "$DNR" show main:palette.md | grep -q "#010203" && [ -f "$T/shot-ran" ] && [ -f "$T/ws-ran" ]'
rm -f "$T/shot-ran"; TEST_IS_HOME=1 DARK_NIGHT_SHOT="$T/shot.sh" bash "$LINK" herdr-theme-sync >/dev/null 2>&1
check "an unchanged theme syncs nothing" '[ ! -f "$T/shot-ran" ] && [ "$(git -C "$DNR" rev-list --count main)" = 2 ]'
OTHER="$T/other"; git clone -q "$DNR" "$OTHER"
echo '{"background":"#0a0b0c"}' > "$OTHER/themes/dark-night.json"
git -C "$OTHER" -c user.name=t -c user.email=t@t commit -qam other && git -C "$OTHER" push -q
TEST_IS_HOME=0 bash "$LINK" herdr-theme-sync >/dev/null 2>&1
check "another machine takes the repo theme over its live one" 'grep -q "#0a0b0c" "$HD/themes/dark-night.json"'

# The saved look names one font everywhere: settings.json (every layout and remote pane) and the simon layout
# agree on family, size, weight and line height (the fix for remote panes in Herdr's default font while
# only the layout named JetBrains Mono).
R="$HERE/../dotfiles/herdr-app"
check "settings.json and the simon layout name the same font" 'python3 -c "
import json,sys
s=json.load(open(sys.argv[1])); l=json.load(open(sys.argv[2]))
keys=(\"font\",\"font_size\",\"font_weight\",\"terminal_line_height\")
sys.exit(0 if all(k in s and s.get(k)==l.get(k) for k in keys) else 1)" "$R/settings.json" "$R/layouts/simon.json"'

[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
