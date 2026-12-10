#!/usr/bin/env bash
# remote-box-login.sh — the three subscription logins of a remote agent box in one run
# (references/remote-machine-setup.md §§ 3, 4). Simon runs it once over `ssh -t`; each login is
# skipped when it is already done, so a rerun only does what is missing.
#
#   ssh -t <host> 'bash ~/.agents/dotfiles/remote-box-login.sh'
#
# The box has no browser or clipboard: each login prints a URL and a one-time code. Open the URL
# on the Mac, type the code, approve, and the script moves on.
set -uo pipefail
export PATH="/usr/local/bin:$HOME/.local/bin:$PATH"
step() { printf '\n== %s ==\n' "$1"; }

step "GitHub"
if gh auth status -h github.com >/dev/null 2>&1; then echo "already logged in"
else
  echo "Open https://github.com/login/device on the Mac and type the code printed below."
  BROWSER=true gh auth login -h github.com -p https -w
fi
gh auth setup-git

step "Claude Code"
if claude auth status 2>/dev/null | grep -q '"authMethod": *"claude.ai"'; then echo "already logged in"
else claude auth login
fi

step "Codex"
if codex login status 2>&1 | grep -q 'ChatGPT'; then echo "already logged in"
else codex login --device-auth
fi

step "Result"
echo "github: $(gh api user --jq .login 2>&1)"
echo "claude: $(claude auth status 2>&1 | grep -o '"authMethod": *"[^"]*"')"
echo "codex: $(codex login status 2>&1 | tail -1)"
