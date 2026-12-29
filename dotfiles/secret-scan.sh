#!/usr/bin/env bash
# Scan the STAGED git changes before they can be committed; exit non-zero (block) on a problem.
# With `--range <base>..<head>` it scans those commits and their messages instead (bin/config-land-check.py, before a
# config head lands on main). ONE implementation, shared by .githooks/pre-commit,
# dotfiles/sync-config.sh and the land check (DRY).
# Two gates run in order:
#   1) SECRETS  — gitleaks (rules + entropy), or a credential-format grep when gitleaks is absent.
#   2) IDENTIFIERS — your own personal/employer identifiers, read from the untracked identity overlay,
#      so publishing this repo can never leak them by accident. No sensitive value is hardcoded here;
#      the patterns come from identity.local.json, which is itself untracked: the top-level keys, every
#      profile's `match` (and a repo name at its end), emails, cloud projects and login folders, and the
#      ticket numbers of `ticketUrls`.
# A match is read from a here-string, never a pipe: `printf | grep -q` under pipefail answered "not found"
# for a large diff whose match came early, because the writer died of the closed pipe.
set -uo pipefail

RANGE=""
if [ "${1:-}" = "--range" ]; then
  RANGE="${2:-}"
  case "$RANGE" in *..*) ;; *) echo "secret-scan: --range needs <base>..<head>" >&2; exit 2 ;; esac
fi
changes() { if [ -n "$RANGE" ]; then git diff "${RANGE%%..*}" "${RANGE##*..}"; else git diff --cached; fi; }
names() { if [ -n "$RANGE" ]; then git -c core.quotePath=false diff --name-only --no-renames --diff-filter=d "${RANGE%%..*}" "${RANGE##*..}"; else git -c core.quotePath=false diff --cached --name-only --no-renames --diff-filter=d; fi; }
# A commit text is published like a file (23 Dec 2026: five on main named a server that carries the employer's name).
texts() { if [ -n "$RANGE" ]; then git log --format=%B "$RANGE"; fi; }

# --- 1) SECRET scan -----------------------------------------------------------------------------
if gitleaks git --help >/dev/null 2>&1; then  # an older one has no `git` command and would block every commit
  # `git log -p` shows no diff for a merge commit: what a conflict was resolved into shows only against the first parent.
  if [ -n "$RANGE" ]; then scope=(--log-opts="--diff-merges=first-parent $RANGE"); else scope=(--staged); fi
  if ! gitleaks git "${scope[@]}" --no-banner --redact >/dev/null 2>&1; then
    echo "secret-scan: BLOCKED by gitleaks — a secret appears in the staged changes. Remove it, or add a gitleaks allowlist for a false positive." >&2
    exit 1
  fi
else
  # Fallback: credential-format grep (patterns require real key structure so they don't self-match).
  if grep -qiE '(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{36}|gho_[A-Za-z0-9]{36}|sk-ant-[A-Za-z0-9-]{20,}|AIza[0-9A-Za-z_-]{35}|xox[baprs]-[A-Za-z0-9-]{10,})' <<<"$(changes)"; then
    echo "secret-scan: BLOCKED — a credential-format value is staged. Remove it or fix .gitignore. (Install gitleaks via 'brew bundle --file ~/.agents/dotfiles/Brewfile' for stronger scanning.)" >&2
    exit 1
  fi
fi

# --- 2) IDENTIFIER guard ------------------------------------------------------------------------
# Blocks committing YOUR real identifiers (work/personal emails, work org, personal project, work
# cloud projects) and every `privateNames` entry (teammates, products, customers) into a tracked file. The values come from the untracked overlay, so this repo can
# be public without the guard itself leaking anything. Absent overlay (fresh clone) -> nothing to
# protect yet, so it no-ops. Override for a deliberate, reviewed case: SKIP_IDENTITY_GUARD=1.
# The overlay is untracked, so a worktree has no copy: fall back to the main checkout's, which owns
# the shared Git directory. Without this the guard silently no-ops in every config worktree.
IDENTITY="${AGENT_IDENTITY_FILE:-$(git rev-parse --show-toplevel 2>/dev/null)/identity.local.json}"
if [ -z "${AGENT_IDENTITY_FILE:-}" ] && [ ! -f "$IDENTITY" ]; then
  IDENTITY="$(dirname "$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)")/identity.local.json"
fi
if [ -f "$IDENTITY" ] && command -v jq >/dev/null 2>&1; then
  # Only what is being published: a removed line stays public either way, and blocking it would block taking a name out.
  # A file's name is published too, and a renamed, empty or binary file shows its name in no added line.
  staged="$(changes | grep '^+'; names; texts)"
  found() {  # <what matched, as it may be shown>
    if [ "${SKIP_IDENTITY_GUARD:-}" = "1" ]; then
      echo "secret-scan: identity guard matched $1 but SKIP_IDENTITY_GUARD=1 is set — allowing." >&2
    else
      echo "secret-scan: BLOCKED — staged changes contain $1." >&2
      echo "  This repo is public. Genericise it (a placeholder / 'your work org') before committing, or set SKIP_IDENTITY_GUARD=1 for a reviewed exception." >&2
      exit 1
    fi
  }
  while IFS= read -r val; do
    [ -n "$val" ] || continue
    # Escape regex specials, then make -_/space separators flexible (so "foo-bar" also matches "FooBar"/"foobar").
    pat="$(printf '%s' "$val" | sed -E 's/[][(){}.^$*+?|\\]/\\&/g; s/[-_ ]+/[-_ ]?/g')"
    if grep -iqE "$pat" <<<"$staged"; then found "one of your identifiers from identity.local.json ('$val')"; fi
  # Only distinctive values (length > 4) so short/common tokens can't cause false positives.
  done <<EOF
$(jq -r '([.workEmail, .personalEmail, .workOrgMatch, .personalCloudProject, .selfSlackDm] + (.workCloudProjects // []) + (.workClaudeLogins // []) + (.privateNames // [])) | .[] | select(. != null and (tostring | length > 4))' "$IDENTITY" 2>/dev/null)
$(jq -r '[.profiles | objects | .[] | objects
          | (.match, .emails, .cloudProjects | .. | strings),
            (.match | .. | strings | split("/") | map(select(. != "")) | select(length > 1) | last | rtrimstr(".git")),
            (.logins | .. | strings | split("/") | map(select(. != "")) | last | select(. != ".claude" and . != ".codex"))]
         | unique | .[] | select(length > 4)' "$IDENTITY" 2>/dev/null)
EOF
  tickets="$(jq -r '.ticketUrls | objects | keys[] | rtrimstr("-") | select(. != "")' "$IDENTITY" 2>/dev/null | sed -E 's/[][(){}.^$*+?|\\]/\\&/g' | paste -sd '|' -)"
  if [ -n "$tickets" ] && grep -iqE "(^|[^A-Za-z0-9])($tickets)-[0-9]+" <<<"$staged"; then
    found "a ticket number of identity.local.json (\`ticketUrls\`)"
  fi
fi
exit 0
