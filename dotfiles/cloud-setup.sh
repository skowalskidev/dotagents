#!/usr/bin/env bash
# cloud-setup.sh — wire this config on a fresh CLOUD box (Claude Code on the web, a container, a
# Codespace) where you can't run the interactive Mac bootstrap.
#
# Paste the CONTENTS of this file into your Claude Code web environment's setup-script field (or run
# it after cloning). It is the cloud counterpart to dotfiles/bootstrap.sh: it clones the repo to
# ~/.agents (where Codex reads skills and every hook path points), then bin/agents-link.sh links the
# files Claude Code reads (CLAUDE.md, settings.json, rules/, the sk plugin) into ~/.claude.
#
# Idempotent: a real file the harness already put in ~/.claude is moved aside, never deleted.
# Prepend your PROJECT's own setup (e.g. `npm install`) before this block; this script only wires the
# config, nothing project-specific.
set -euo pipefail

REPO_URL="${AGENT_REPO_URL:-https://github.com/skowalskidev/dotagents.git}"   # override only for tests
DOT="$HOME/.agents"            # the config repo; Codex reads $DOT/skills natively

# 1. Clone the config (or fast-forward an existing clone). ~/.agents may already hold
#    third-party skills from the skills CLI; clone beside them without touching them.
if [ -e "$DOT/.git" ]; then
  git -C "$DOT" pull --ff-only origin main || true
elif [ -d "$DOT" ]; then
  git -C "$DOT" init -q
  git -C "$DOT" remote add origin "$REPO_URL" 2>/dev/null || true
  git -C "$DOT" fetch -q origin main
  git -C "$DOT" checkout -q -f -B main origin/main
else
  git clone "$REPO_URL" "$DOT"
fi

chmod +x "$DOT"/hooks/*.sh "$DOT"/hooks/*.py "$DOT"/bin/*.sh "$DOT"/bin/*.py "$DOT"/.githooks/* 2>/dev/null || true

# 2. Link what Claude Code reads into ~/.claude (CLAUDE.md, settings.json, rules/, the sk plugin).
#    Comment this out for a Codex-only box.
AGENT_HOME="$DOT" bash "$DOT/bin/agents-link.sh" install

# 3. Native Codex instructions share the same source. Optional on a Claude-only box: it needs Python
#    3.11+ (tomllib) and stops at an existing ~/.codex/AGENTS.md, so it never aborts the setup.
python3 "$DOT/bin/agent_runtime.py" install 2>&1 || echo "skip: native Codex instructions (see README section Native Codex setup)"

# 4. Identity overlay (untracked). Scaffolded from the template so the work/personal guard has a file;
#    EDIT ~/.agents/identity.local.json with your real accounts. NEVER commit real accounts/secrets.
[ -f "$DOT/identity.local.json" ] || cp "$DOT/identity.example.json" "$DOT/identity.local.json"

# 5. Verify the plugin loaded.
command -v claude >/dev/null 2>&1 && claude plugin list || true
