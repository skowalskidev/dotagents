#!/usr/bin/env bash
# Tests for bin/agents-link.sh in a throwaway HOME. Usage: bash bin/agents-link.test.sh
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
LINK="$HERE/agents-link.sh"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
export TMPDIR="$T/tmp"; mkdir -p "$TMPDIR"
fails=0
pass() { printf 'ok   %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
check() { if eval "$2"; then pass "$1"; else fail "$1"; fi; }

export HOME="$T/home"
# Host homes come from env when set (CODEX_HOME is set in Simon's shell): unset them, or the
# sandbox run would repoint the real host files.
unset CODEX_HOME COPILOT_HOME GEMINI_CLI_HOME AGENT_HOME AGENT_CLAUDE_HOME AGENT_DELEGATED_WORKER
A="$HOME/.agents"; C="$HOME/.claude"
mkdir -p "$A/.git" "$A/rules" "$A/output-styles" "$A/dotfiles" "$A/skills/sk/.claude-plugin" "$A/skills/sk/skills/alpha" \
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
check "install links output styles" '[ "$(readlink "$C/output-styles")" = "$A/output-styles" ]'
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

# macOS: Xcode's own git stands before /usr/bin/git, and goes when another git is installed. `type -aP` reads this PATH.
X="$T/Xcode/Developer/usr/bin"; mkdir -p "$X" "$T/tools" "$T/brew"; at="$HOME/.local/bin/git"
printf '#!/bin/sh\n' > "$X/git"; cp "$X/git" "$T/brew/git"; printf '#!/bin/sh\necho "%s"\n' "$X/git" > "$T/tools/xcrun"; chmod +x "$X/git" "$T/brew/git" "$T/tools/xcrun"
rm -f "$at"  # on a Mac the installs above made the real one
mac() { local path="$1"; shift; OSTYPE=darwin25 PATH="$HOME/.local/bin:$T/tools:$path/usr/bin:/bin" bash "$LINK" "$@" 2>/dev/null; }
OSTYPE=linux-gnu bash "$LINK" repair 2>/dev/null; check "Linux gets no git link" '[ ! -e "$at" ]'
mac "" check >/dev/null; check "check names the missing git link and makes none" '[ $? -eq 1 ] && [ ! -e "$at" ]'
mac "" repair; check "a Mac gets a link to the real git" '[ "$(readlink "$at")" = "$X/git" ]'
mac "" check >/dev/null; check "check is clean with the git link" '[ $? -eq 0 ]'
mac "$T/brew:" repair; check "the link goes when Homebrew has a git" '[ ! -L "$at" ]'
mac "$T/brew:" check >/dev/null; check "Homebrew's git needs no link" '[ $? -eq 0 ] && [ ! -e "$at" ]'
mkdir -p "$HOME/.local/bin"; ln -s "$T/brew/git" "$at"; mac "$T/brew:" repair; check "a git link of the user's own stays" '[ "$(readlink "$at")" = "$T/brew/git" ]'; rm "$at"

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

# Herdr: personal files are copied, never linked; live edits are reported, never overwritten; capture copies
# them back. The look comes from the Dark Night repo: a bare repo stands in for GitHub, with stub scripts
# (its own install.sh and capture.sh are tested in that repo).
unset HERDR_APP_HOME
HD="$HOME/.config/herdr-app"; HS="$A/dotfiles/herdr-app"
mkdir -p "$HS" "$HD"
for f in settings.json keys.json AGENTS.local.md; do echo "repo $f" > "$HS/$f"; done
DNR="$T/dark-night.git"; DNW="$T/dark-night-src"
mkdir -p "$DNW/themes" "$DNW/mods" "$DNW/scripts" "$DNW/assets"
echo '{"background":"#000000"}' > "$DNW/themes/dark-night.json"; echo 'B' > "$DNW/mods/simon-agents.patch"
# Stub installer: copies the theme and the patch in (--check compares them); stub capture copies them back.
cat > "$DNW/scripts/install.sh" <<'SH'
r="$(cd "$(dirname "$0")/.." && pwd)"; H="$HERDR_APP_HOME"; d=0
for f in themes/dark-night.json mods/simon-agents.patch; do
  if ! cmp -s "$r/$f" "$H/$f"; then d=1; [ "${1:-}" = --check ] && echo "differs: $H/$f" || { mkdir -p "$H/${f%/*}"; cp "$r/$f" "$H/$f"; echo "installed $H/$f"; }; fi
done; [ "${1:-}" = --check ] && exit $d; exit 0
SH
cat > "$DNW/scripts/capture.sh" <<'SH'
r="$(cd "$(dirname "$0")/.." && pwd)"; for f in themes/dark-night.json mods/simon-agents.patch; do cp "$HERDR_APP_HOME/$f" "$r/$f"; done
SH
printf 'from pathlib import Path\nr=Path(__file__).resolve().parent.parent\n(r/"palette.md").write_text("palette of "+(r/"themes/dark-night.json").read_text())\n' > "$DNW/scripts/palette.py"
git -C "$DNW" init -q -b main && git -C "$DNW" -c user.name=t -c user.email=t@t add -A && git -C "$DNW" -c user.name=t -c user.email=t@t commit -qm init
git clone -q --bare "$DNW" "$DNR"
export DARK_NIGHT_REPO="$DNR" DARK_NIGHT_DIR="$HOME/dev/dark-night-herdr"

bash "$LINK" check >/dev/null; check "check reports the missing look repo" '[ $? -eq 1 ]'
PATH="$T/nobin:/usr/bin:/bin" bash "$LINK" install >/dev/null 2>&1
git -C "$DARK_NIGHT_DIR" config user.name t; git -C "$DARK_NIGHT_DIR" config user.email t@t
check "install clones the look repo and runs its installer" '[ -d "$DARK_NIGHT_DIR/.git" ] && cmp -s "$DNW/themes/dark-night.json" "$HD/themes/dark-night.json" && cmp -s "$DNW/mods/simon-agents.patch" "$HD/mods/simon-agents.patch"'
check "personal files are copied, not linked" '[ -f "$HD/settings.json" ] && [ ! -L "$HD/settings.json" ] && [ "$(cat "$HD/settings.json")" = "repo settings.json" ]'
bash "$LINK" check >/dev/null; check "check is clean with herdr in step" '[ $? -eq 0 ]'
echo "live edit" > "$HD/keys.json"
out="$(bash "$LINK" check)"; rc=$?
check "check reports a live personal edit" '[ $rc -eq 1 ] && printf "%s" "$out" | grep -q "differs: .*keys.json"'
bash "$LINK" repair >/dev/null 2>&1
check "repair never overwrites a live personal edit" '[ "$(cat "$HD/keys.json")" = "live edit" ]'
echo "live mod line" > "$HD/mods/simon-agents.patch"
out="$(bash "$LINK" check)"; check "check reports a live look edit and points at the sync" 'printf "%s" "$out" | grep -q "herdr-theme-sync"'
bash "$LINK" repair >/dev/null 2>&1
check "repair never overwrites a live look edit" '[ "$(cat "$HD/mods/simon-agents.patch")" = "live mod line" ]'
W="$T/wt"; mkdir -p "$W/dotfiles"
bash "$LINK" herdr-capture "$W" >/dev/null
check "capture copies the personal files back" '[ "$(cat "$W/dotfiles/herdr-app/keys.json")" = "live edit" ] && [ ! -e "$W/dotfiles/herdr-app/themes" ]'
echo "repo keys.json" > "$HD/keys.json"

# A fresh install picks paper for light mode once; a re-run picks nothing. A stub herdr-app records calls.
mkdir -p "$T/bin"; printf '#!/bin/sh\necho "$*" >> "%s/herdr-calls"\nexit 0\n' "$T" > "$T/bin/herdr-app"; chmod +x "$T/bin/herdr-app"
export HERDR_APP_HOME="$T/fresh-herdr"; mkdir -p "$HERDR_APP_HOME"
DARK_NIGHT_DIR="$T/fresh-dn" PATH="$T/bin:$PATH" bash "$LINK" install >/dev/null 2>&1
check "fresh install clones the look and installs it" '[ -d "$T/fresh-dn/.git" ] && cmp -s "$T/fresh-dn/themes/dark-night.json" "$HERDR_APP_HOME/themes/dark-night.json"'
check "fresh install picks paper for light mode" 'grep -q "app.theme {\"name\":\"paper\"}" "$T/herdr-calls"'
: > "$T/herdr-calls"; DARK_NIGHT_DIR="$T/fresh-dn" PATH="$T/bin:$PATH" bash "$LINK" install >/dev/null 2>&1
check "a re-run selects nothing" '! grep -q "app.theme" "$T/herdr-calls"'
unset HERDR_APP_HOME

# herdr-theme-sync. Home machine: a changed mod line or colour stays local, with the palette and both
# screenshot steps run. Other machines: the repo's newer look replaces the live one.
mkdir -p "$A/bin"; printf 'import os,sys\nsys.exit(0 if os.environ.get("TEST_IS_HOME")=="1" else 1)\n' > "$A/bin/config_home.py"
printf '#!/bin/sh\necho shot > "%s/shot-ran"\n' "$T" > "$T/shot.sh"; chmod +x "$T/shot.sh"
printf '#!/bin/sh\necho ws > "%s/ws-ran"\n' "$T" > "$T/ws.sh"; chmod +x "$T/ws.sh"
export DARK_NIGHT_SHOT="$T/shot.sh" DARK_NIGHT_WORKSPACE_SHOT="$T/ws.sh"
echo "live mod line 2" > "$HD/mods/simon-agents.patch"; echo '{"background":"#010203"}' > "$HD/themes/dark-night.json"
remote_before="$(git -C "$DNR" rev-parse main)"
TEST_IS_HOME=1 bash "$LINK" herdr-theme-sync >"$T/sync.out" 2>&1; rc=$?
check "session-start sync never publishes the captured look" '[ $rc -eq 0 ] && [ "$(git -C "$DNR" rev-parse main)" = "$remote_before" ] && grep -q "local look commit waiting for push" "$T/sync.out"'
check "home sync commits the changed mod and colour locally" '[ "$(git -C "$DARK_NIGHT_DIR" show HEAD:mods/simon-agents.patch)" = "live mod line 2" ] && git -C "$DARK_NIGHT_DIR" show HEAD:themes/dark-night.json | grep -q "#010203"'
check "home sync regenerates the local palette and both previews" 'git -C "$DARK_NIGHT_DIR" show HEAD:palette.md | grep -q "#010203" && [ -f "$T/shot-ran" ] && [ -f "$T/ws-ran" ]'
rm -f "$T/shot-ran"; TEST_IS_HOME=1 bash "$LINK" herdr-theme-sync >/dev/null 2>&1
check "an unchanged look creates no commit or push" '[ ! -f "$T/shot-ran" ] && [ "$(git -C "$DARK_NIGHT_DIR" rev-list --count HEAD)" = 2 ] && [ "$(git -C "$DNR" rev-parse main)" = "$remote_before" ]'
check "startup still dispatches the tested local-only sync mode" 'grep -q "\"\$REPO/bin/agents-link.sh\" herdr-theme-sync" "$HERE/../hooks/config-status.sh"'
git clone -q "$DNR" "$T/replica"
OTHER="$T/other"; git clone -q "$DNR" "$OTHER"
echo '{"background":"#0a0b0c"}' > "$OTHER/themes/dark-night.json"
git -C "$OTHER" -c user.name=t -c user.email=t@t commit -qam other && git -C "$OTHER" push -q
TEST_IS_HOME=0 DARK_NIGHT_DIR="$T/replica" bash "$LINK" herdr-theme-sync >/dev/null 2>&1
check "another machine takes the repo look over its live one" 'grep -q "#0a0b0c" "$HD/themes/dark-night.json"'
echo "live mod line 3" > "$HD/mods/simon-agents.patch"
TEST_IS_HOME=1 bash "$LINK" herdr-theme-sync >"$T/diverged.out" 2>&1; rc=$?
check "home capture works with unpublished commits and remote drift" '[ $rc -eq 0 ] && [ "$(git -C "$DARK_NIGHT_DIR" show HEAD:mods/simon-agents.patch)" = "live mod line 3" ] && [ "$(git -C "$DNR" show main:mods/simon-agents.patch)" != "live mod line 3" ]'

# Exercise the real SessionStart hook, including its detached sync, in this isolated HOME.
cp "$LINK" "$A/bin/agents-link.sh"
printf 'pass\n' > "$A/bin/settings_split.py"
remote_before="$(git -C "$DNR" rev-parse main)"
TEST_IS_HOME=1 AGENT_START_BUDGET_S=60 XDG_STATE_HOME="$T/state" bash "$HERE/../hooks/config-status.sh" > "$T/startup.out"
check "session start surfaces held look commits to the agent" 'grep -q "LOCAL LOOK" "$T/startup.out" && grep -q "local look commit waiting for push" "$T/startup.out"'
python3 - "$T/state/agents/herdr-theme-sync.log" "$TMPDIR/agents-herdr-theme-sync.lock" <<'PY'
import pathlib,sys,time
log,lock=map(pathlib.Path,sys.argv[1:]);deadline=time.monotonic()+10
while time.monotonic()<deadline:
    if log.exists() and 'local look commit waiting for push' in log.read_text() and not lock.exists():
        sys.exit(0)
    time.sleep(.05)
sys.exit(1)
PY
check "session-start capture finishes without publishing" '[ $? -eq 0 ] && [ "$(git -C "$DNR" rev-parse main)" = "$remote_before" ]'

[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
