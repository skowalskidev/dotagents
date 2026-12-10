#!/usr/bin/env bash
# Proves dotfiles/cloud-setup.sh wires a FRESH cloud HOME end to end: it clones the config to ~/.agents,
# links what Claude Code reads into ~/.claude, scaffolds the identity overlay, survives a Python
# without tomllib (the optional Codex step must not abort the setup), and is idempotent on a re-run.
# Clones from this checkout (AGENT_REPO_URL), so it needs no network and never touches the real HOME.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
FAIL=0
pass() { printf '  ok   %s\n' "$1"; }
fail() { printf '  FAIL %s\n' "$1"; FAIL=1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/home" "$TMP/bin"
# A python3 without tomllib, first on PATH, as on an older cloud image.
printf '#!/bin/sh\necho "ModuleNotFoundError: No module named tomllib" >&2\nexit 1\n' > "$TMP/bin/python3"
chmod +x "$TMP/bin/python3"
run() {
  env -i HOME="$TMP/home" PATH="$TMP/bin:/usr/bin:/bin" AGENT_REPO_URL="$ROOT" AGENT_SKIP_APT=1 AGENT_SKIP_TIMER=1 \
    bash "$ROOT/dotfiles/cloud-setup.sh" > "$TMP/out.txt" 2>&1
}

echo "cloud-setup.sh"
run; rc=$?
H="$TMP/home"
[ "$rc" -eq 0 ] && pass "completes on a fresh HOME with a Python lacking tomllib" \
  || { fail "exited $rc"; sed -n '1,20p' "$TMP/out.txt"; }
[ -e "$H/.agents/.git" ] && pass "clones the config to ~/.agents" || fail "no repo at ~/.agents"
for f in CLAUDE.md settings.json rules; do
  [ -L "$H/.claude/$f" ] && [ "$(readlink "$H/.claude/$f")" = "$H/.agents/$f" ] \
    && pass "links ~/.claude/$f" || fail "~/.claude/$f is not linked into ~/.agents"
done
n="$(find "$H/.claude/skills/sk/skills" -mindepth 1 -maxdepth 1 -type l | wc -l | tr -d ' ')"
want="$(find "$H/.agents/skills/sk/skills" -mindepth 1 -maxdepth 1 -type d | wc -l | tr -d ' ')"
[ "$n" -gt 0 ] && [ "$n" = "$want" ] && pass "links every sk skill ($n)" || fail "linked $n of $want sk skills"
[ -f "$H/.agents/identity.local.json" ] && pass "scaffolds identity.local.json after the optional step" \
  || fail "identity.local.json missing: a failed optional step aborted the setup"
grep -q 'skip: native Codex instructions' "$TMP/out.txt" && pass "names the skipped Codex step" \
  || fail "the skipped Codex step was silent"
run; rc=$?
[ "$rc" -eq 0 ] && pass "a second run is idempotent" || fail "second run exited $rc"

[ "$FAIL" -eq 0 ] && echo PASS || { echo FAIL; exit 1; }
