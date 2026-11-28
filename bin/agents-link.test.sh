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

[ "$fails" -eq 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
