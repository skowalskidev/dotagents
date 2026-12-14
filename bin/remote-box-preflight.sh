#!/usr/bin/env bash
# remote-box-preflight.sh — the reach checks before setting up a remote agent box
# (references/remote-machine-setup.md § 1). Read-only: it never edits ~/.ssh (agents may not), it
# prints the exact line Simon runs for each human-only fix.
#
#   bin/remote-box-preflight.sh <user@host> [identity file]
#
# Prints one `ok:` line per passing check and one `FIX (Simon):` line per failing one; exits 1 when
# any FIX line printed. REMOTE_BOX_SSH and REMOTE_BOX_SSH_ADD override the binaries (tests).
set -uo pipefail
target="${1:?usage: remote-box-preflight.sh <user@host> [identity file]}"
key="${2:-}"
SSH="${REMOTE_BOX_SSH:-ssh}"
SSH_ADD="${REMOTE_BOX_SSH_ADD:-ssh-add}"
host="${target#*@}"; host="${host%%:*}"
fail=0
opts=(-o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new)
[ -n "$key" ] && opts+=(-o IdentitiesOnly=yes -i "$key")

# 1. The key is loaded in the agent (a passphrase key with no agent entry fails BatchMode).
if [ -n "$key" ]; then
  fp="$(ssh-keygen -lf "$key.pub" 2>/dev/null | awk '{print $2}')"
  if [ -n "$fp" ] && ! "$SSH_ADD" -l 2>/dev/null | grep -qF "$fp"; then
    echo "FIX (Simon): load the key once into the agent and Keychain: ssh-add --apple-use-keychain $key"
    fail=1
  else
    echo "ok: key in the agent"
  fi
fi

# 2. BatchMode login; a changed host key (reinstalled box, reused IP) is named with its fix.
out="$("$SSH" "${opts[@]}" "$target" 'hostname -s' 2>&1)"; rc=$?
if printf '%s' "$out" | grep -q 'IDENTIFICATION HAS CHANGED\|Host key verification failed'; then
  echo "FIX (Simon): the box's host key changed (reinstall or reused IP). Run: ssh-keygen -R $host && ssh -o StrictHostKeyChecking=accept-new ${key:+-i $key }$target true"
  fail=1
elif printf '%s' "$out" | grep -q 'Permission denied'; then
  echo "FIX (Simon): the box refuses the key. Run once with your password: ssh-copy-id ${key:+-i $key }$target"
  fail=1
elif [ $rc -ne 0 ]; then
  echo "FIX (Simon): cannot reach $target (exit $rc): $(printf '%s' "$out" | tail -1)"
  fail=1
else
  name="$(printf '%s' "$out" | tail -1)"
  echo "ok: BatchMode login; name the machine '$name' (its hostname -s) in Herdr and the allocator"
fi

# 3. A provisioned machine needs no root for ordinary work or verification. Check the version marker
# before --check: an older root script ignored arguments and would run its installer instead.
root_needed=1
if [ $fail -eq 0 ]; then
  if "$SSH" "${opts[@]}" "$target" 'f="$HOME/.agents/dotfiles/remote-box-sudo.sh"; test -f "$f" && grep -q "remote-box-root-check-v1" "$f" && bash "$f" --check' >/dev/null 2>&1; then
    root_needed=0
    echo 'ok: root setup already complete; ordinary work and verification need no sudo'
  elif "$SSH" "${opts[@]}" "$target" 'sudo -n true' >/dev/null 2>&1; then
    echo "ok: passwordless sudo; run dotfiles/remote-box-sudo.sh over ssh yourself"
  else
    echo "Simon's block: sudo needs his password; dotfiles/remote-box-sudo.sh goes in the one ssh -t line"
  fi
fi
# 4. Simon's one line, pinned to the home copy of the root script: the box runs it only when its clone holds
#    the same bytes (sha256sum -c), so he never runs a stale or empty copy.
sum="$(shasum -a 256 "$(dirname "$0")/../dotfiles/remote-box-sudo.sh" 2>/dev/null | awk '{print $1}')"
if [ "$root_needed" -eq 1 ] && [ -n "$sum" ]; then
  echo "Simon's line (after cloud-setup.sh): ssh -t $target 'cd ~/.agents && echo \"$sum  dotfiles/remote-box-sudo.sh\" | sha256sum -c --quiet && bash dotfiles/remote-box-sudo.sh && bash dotfiles/remote-box-login.sh'"
fi
exit $fail
