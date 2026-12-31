#!/usr/bin/env bash
# bootstrap.sh — set this config up from scratch, or check an existing setup.
#
# The runnable companion to README section "Agent setup". It does the SAFE, idempotent wiring itself
# (executable bits, Claude/Codex skill links, dotfile symlinks, the repo-local secret-scan gate,
# the identity-overlay scaffold)
# and GUIDES you through the rest — installing dependencies, filling in your accounts, connectors and
# secrets — printing the exact command for each and FAILING LOUD (exit 1) until nothing is missing.
#
# What it deliberately does NOT do, so it stays a guide and not a package manager or a shell-file
# editor (single responsibility):
#   - install dependencies      -> that is Homebrew's job:  brew bundle --file dotfiles/Brewfile
#   - edit ~/.zprofile/~/.zshrc  -> it prints the one line for you to add, and never touches your shell
#   - overwrite a real file      -> a pre-existing ~/.gitignore_global etc. is reported, never clobbered
#   - fetch a secret             -> there is no vault; secrets are minted per the README, by you
#
# Safe to re-run: every step is idempotent and never overwrites a file you have already filled in.
#
# Usage:  bash dotfiles/bootstrap.sh [--shell]        (run from the repo root)
#   --shell   also append the lines this config needs to ~/.zshenv, ~/.zprofile and ~/.zshrc; without it they are only printed
set -u

edit_shell=""
case "${1:-}" in
  --shell) edit_shell=1 ;;
  "") ;;
  *) echo "usage: bash dotfiles/bootstrap.sh [--shell]" >&2; exit 2 ;;
esac

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
missing=0 open_steps=0
ok()   { printf '  \033[32mok\033[0m    %s\n' "$*"; }
did()  { printf '  \033[36mdid\033[0m   %s\n' "$*"; }
warn() { printf '  \033[33mnote\033[0m  %s\n' "$*"; }             # advisory: does not block Ready
todo() { printf '  \033[33mTODO\033[0m  %s\n' "$*"; missing=1; open_steps=$((open_steps + 1)); }  # blocks Ready
have() { command -v "$1" >/dev/null 2>&1; }

# Create <linkpath> -> <target> without ever clobbering a real file the user already has there.
link_safe() {
  local target="$1" link="$2" name="${2##*/}"
  if [ -L "$link" ] && [ "$(readlink "$link")" = "$target" ]; then
    ok "~/$name already linked"
  elif [ -e "$link" ] && [ ! -L "$link" ]; then
    todo "~/$name exists as a real file — back it up, then: ln -sf \"$target\" \"$link\""
  else
    ln -sfn "$target" "$link" && did "linked ~/$name"
  fi
}

# One line in one shell file. Your files change only when you typed --shell, and then only at their end.
shell_line() {
  local file="$1" line="$2" name="${1##*/}"
  if grep -qsF "$line" "$file"; then
    ok "~/$name has its line: ${line##*/}"
  elif [ -n "$edit_shell" ] && printf '\n%s\n' "$line" >> "$file"; then
    did "added to ~/$name: $line"
  else
    todo "add to the end of ~/$name, or run again with --shell:  $line"
  fi
}

echo "Setting up your agent config in $ROOT"
echo

# 1) Placement. The hooks in settings.json use \$HOME/.agents/... paths, so the repo must sit AT
#    ~/.agents — clone it there, or point ~/.agents at it with a symlink. bin/agents-link.sh then
#    links what Claude Code reads (CLAUDE.md, settings.json, rules/, the sk plugin) into ~/.claude.
echo "1. Location"
if [ "$ROOT" = "$HOME/.agents" ]; then
  ok "repo is at ~/.agents"
elif [ -L "$HOME/.agents" ] && [ "$(cd "$HOME/.agents" 2>/dev/null && pwd -P)" = "$ROOT" ]; then
  ok "~/.agents points at this repo"
else
  todo "this repo is not at ~/.agents — clone/move it there, or: ln -s \"$ROOT\" ~/.agents  (README section Agent setup, step 1)"
fi
echo

# 2) Dependencies — VERIFY only. Installing them belongs to Homebrew + dotfiles/Brewfile, not here.
#    git + jq the config needs at runtime, gitleaks gates every commit -> all block Ready. gh is only
#    for push/sync, so a missing/unauthed gh is advisory: the config runs fully without it.
if [ "$(uname)" = Darwin ]; then tools="brew bundle --file dotfiles/Brewfile"; else tools="README section On a Linux machine"; fi
echo "2. Dependencies  (install any missing with: $tools)"
for dep in git jq gitleaks; do
  if have "$dep"; then ok "$dep"; else todo "$dep missing — $tools"; fi
done
if have gitleaks && ! gitleaks git --help >/dev/null 2>&1; then
  todo "gitleaks is too old for the key search on each commit — $tools"
fi
# Node Playwright runs bin/visual-check.py, the mandatory visual hand-off check; npm, not Homebrew, installs it.
if have python3 && python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import node_playwright; sys.exit(0 if node_playwright.find()[0] else 1)' "$ROOT/bin" 2>/dev/null; then
  ok "Node Playwright"
else
  todo "Node Playwright missing — npm install -g playwright && npx playwright install chromium  (README section Agent setup, step 4)"
fi
if have gh; then
  if gh auth status >/dev/null 2>&1; then ok "gh authenticated"; else warn "gh not authenticated — run: gh auth login  (only needed to push/sync)"; fi
else
  warn "gh (GitHub CLI) not installed — only needed to push/sync; https://cli.github.com"
fi
echo

# 3) Safe wiring — idempotent, reversible, done for you.
echo "3. Wiring"
# Only what git itself marks as a program: one more file with that bit is a changed file, and a changed clone takes no updates.
git -C "$ROOT" ls-files -s -- hooks bin .githooks | grep ^100755 | cut -f2 | (cd "$ROOT" && tr '\n' '\0' | xargs -0 chmod +x) 2>/dev/null \
  && did "hooks + launchers + git-hooks made executable"
git -C "$ROOT" config core.hooksPath .githooks 2>/dev/null && did "secret-scan gate enabled (core.hooksPath)"
git config --global fetch.prune true 2>/dev/null && did "every repo's git fetch prunes remote branches deleted upstream (global fetch.prune)"
# Codex reads ~/.agents/skills. With the repo AT ~/.agents the sk plugin is already there.
if [ "$ROOT" != "$HOME/.agents" ]; then
  mkdir -p "$HOME/.agents/skills"
  for plugin in "$ROOT"/skills/sk "$ROOT"/skills/sk-*; do
    [ -e "$plugin" ] || continue
    link_safe "$plugin" "$HOME/.agents/skills/${plugin##*/}"
  done
fi
if [ -f "$ROOT/bin/agents-link.sh" ]; then
  AGENT_HOME="$ROOT" bash "$ROOT/bin/agents-link.sh" install >/dev/null 2>&1 \
    && did "linked CLAUDE.md, settings.json, rules/ and the sk plugin into ~/.claude (bin/agents-link.sh)" \
    || todo "bin/agents-link.sh install failed — run it by hand and read its output"
else
  todo "bin/agents-link.sh missing — Claude Code will not see this config"
fi
if have python3; then
  python3 "$ROOT/bin/agent_runtime.py" install || todo "native Codex instructions need review — see README section Native Codex setup"
else
  todo "python3 missing — required for native Codex configuration"
fi
link_safe "$ROOT/dotfiles/zsh-work-codex.zsh" "$HOME/.zsh-work-codex.zsh"
if [ -f "$ROOT/dotfiles/gitignore_global" ]; then
  link_safe "$ROOT/dotfiles/gitignore_global" "$HOME/.gitignore_global"
  if [ -L "$HOME/.gitignore_global" ]; then
    git config --global core.excludesFile "$HOME/.gitignore_global" && did "set git core.excludesFile"
    grep -q '\*\*/.claude-slot.json' "$HOME/.gitignore_global" 2>/dev/null || printf '\n**/.claude-slot.json\n' >> "$HOME/.gitignore_global"
  fi
fi
# The work/personal switch, and Node for commands before and after the login PATH setup.
for shell_file in "$HOME/.zprofile" "$HOME/.zshrc"; do
  shell_line "$shell_file" '[ -f "$HOME/.zsh-work-codex.zsh" ] && source "$HOME/.zsh-work-codex.zsh"'
done
for shell_file in "$HOME/.zshenv" "$HOME/.zprofile" "$HOME/.zshrc"; do
  shell_line "$shell_file" '[ -f "$HOME/.agents/bin/node-runtime.zsh" ] && source "$HOME/.agents/bin/node-runtime.zsh"'
done
echo

# 4) Identity overlay — your accounts. Created from the template; FAIL LOUD until you fill it in.
echo "4. Identity overlay (your accounts, untracked)"
if [ ! -f "$ROOT/identity.local.json" ]; then
  if [ -f "$ROOT/identity.example.json" ]; then
    cp "$ROOT/identity.example.json" "$ROOT/identity.local.json"
    todo "created identity.local.json from the template — EDIT it with your real accounts"
  else
    todo "identity.example.json template is gone; cannot create identity.local.json"
  fi
elif grep -qE 'YourOrg|@work\.example|@personal\.example|your-work|your-personal' "$ROOT/identity.local.json" 2>/dev/null; then
  todo "identity.local.json still holds template placeholders — fill in your real accounts"
elif have jq && ! jq -e . "$ROOT/identity.local.json" >/dev/null 2>&1; then
  todo "identity.local.json is not valid JSON — fix it"
else
  ok "identity.local.json filled in"
fi
echo

# 5) Connectors — a local registry per boundary, outside this repo, named in identity.local.json.
echo "5. Connectors (optional, one registry root per boundary)"
roots="$(python3 "$ROOT/bin/connector_registry.py" roots 2>/dev/null || true)"
if [ -n "$roots" ]; then
  printf '%s\n' "$roots" | while IFS="$(printf '\t')" read -r b p state n rest; do
    case "$state" in ok) ok "$b registry: $p ($n)";; *) warn "$b registry: $p is not there yet (optional)";; esac; done
else
  ok "none yet: set connectorRoots in identity.local.json, copy connectors/*.example into each root, or run /sk:setup-connectors in a project"
fi
echo

# 6) Reinstallable / user-held — pointers only.
echo "6. Optional extras"
ok "third-party skill packs: bin/install-third-party-skills.sh (reinstallable, not tracked)"
ok "secrets to recreate: README section 'Secrets to recreate' (ask, never fabricate)"
ok "config database (optional): one browser sign-in, then it sets itself up:"
echo "        python3 ~/.agents/bin/config_db_setup.py setup <profile>   (profiles: bin/boundaries.py list)"
echo

# 7) One row in the private log: how many steps this run left to a human. No row, no harm.
python3 - "$ROOT/bin" "$open_steps" >/dev/null 2>&1 <<'PY' || true
import sys, time
sys.path.insert(0, sys.argv[1])
import orchestrator_log as log
log._append([{"t": "bootstrap", "epoch": time.time(), "open_steps": int(sys.argv[2])}], log.log_path())
PY

# 8) Verdict.
if [ "$missing" -ne 0 ]; then
  echo "NOT READY — clear the TODO items above, then re-run: bash dotfiles/bootstrap.sh"
  exit 1
fi
echo "Ready. Overlay in place and wiring done; the work/personal boundary and its context load next session."
if have python3 && [ -f "$ROOT/hooks/config-contract.test.py" ]; then
  echo "Confirm with the config's own acceptance test:  AGENT_CONFIG_SUITE_HERE=1 /usr/bin/python3 hooks/config-contract.test.py"
fi
