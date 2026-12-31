#!/usr/bin/env bash
# Offline tests for port-registry.sh reconcile. Uses a temporary registry file and ports that nothing
# listens on; touches no real claim and starts no server.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
PR="$HERE/port-registry.sh"
TMP="$(mktemp -d)"
TMP="$(cd "$TMP" && pwd -P)"
export PORT_REGISTRY_FILE="$TMP/registry.md"
FAILS=0
trap 'rm -rf "$TMP"' EXIT
check() {
  if [ "$2" = "$3" ]; then printf 'ok   %s\n' "$1"; else
    printf 'FAIL %s: expected [%s], got [%s]\n' "$1" "$2" "$3"; FAILS=$((FAILS + 1)); fi
}

# seed PORT SESSION WORKSPACE CLAIMED_UTC — write one Held row into an otherwise empty registry.
seed() {
  printf '## Held\n\n| Port | Session | Workspace | What | Claimed (UTC) | PID |\n| --- | --- | --- | --- | --- | --- |\n' > "$PORT_REGISTRY_FILE"
  while [ "$#" -ge 4 ]; do
    printf '| %s | %s | %s | web | %s | - |\n' "$1" "$2" "$3" "$4" >> "$PORT_REGISTRY_FILE"
    shift 4
  done
  printf '\n## Waiting\n\n| Port | Session | Workspace | Since (UTC) |\n| --- | --- | --- | --- |\n' >> "$PORT_REGISTRY_FILE"
}
ports() { "$PR" list --tsv 2>/dev/null | cut -f1 | tr '\n' ' ' | sed 's/ $//'; }

# Pick two ports with no listener.
free_port() {
  p="$1"
  while lsof -nP -iTCP:"$p" -sTCP:LISTEN -t >/dev/null 2>&1; do p=$((p + 1)); done
  printf '%s' "$p"
}
P1="$(free_port 47310)"
P2="$(free_port $((P1 + 1)))"
P3="$(free_port $((P2 + 1)))"
NOW="$(TZ=UTC date +%Y-%m-%dT%H:%M:%SZ)"
OLD="2020-01-01T00:00:00Z"
LIVE_WS="$TMP/live-workspace"
mkdir -p "$LIVE_WS"

# Confirmed-deleted workspace, no listener: dropped on list, even inside the grace window.
seed "$P1" wt-e2e "$TMP/deleted/.context/wt-e2e" "$NOW"
check 'a deleted workspace with no listener is dropped on list, inside the grace window' '' "$(ports)"
seed "$P1" after "$TMP/deleted/.context/agents/after" "$OLD"
check 'a deleted workspace with no listener is dropped on list, past the grace window' '' "$(ports)"

# Existing workspace, fresh claim: a claim made just before boot is kept.
seed "$P2" boot "$LIVE_WS" "$NOW"
check 'a claim for an existing workspace inside the grace window is kept' "$P2" "$(ports)"

# Mixed registry: only the deleted workspace's row goes.
seed "$P1" gone "$TMP/deleted/x" "$NOW" "$P2" boot "$LIVE_WS" "$NOW"
check 'only the deleted workspace row is dropped from a mixed registry' "$P2" "$(ports)"

# Unknown is not deleted: a relative workspace path keeps the claim.
seed "$P3" odd "relative/path" "$NOW"
check 'an unverifiable workspace path keeps its claim' "$P3" "$(ports)"

# A listener is always held, even when its workspace is gone.
if command -v python3 >/dev/null 2>&1; then
  LP="$(free_port 47400)"
  python3 -I -c "import socket,time;s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('127.0.0.1',$LP));s.listen(1);time.sleep(30)" &
  SRV=$!
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    lsof -nP -iTCP:"$LP" -sTCP:LISTEN -t >/dev/null 2>&1 && break
    sleep 0.25
  done
  seed "$LP" gone "$TMP/deleted/y" "$OLD"
  check 'a bound port is held even when its workspace is gone' "$LP" "$(ports)"
  # lsof shows a normal user nothing of another user's program (seen 2026-12-31 on a Mac that two users share).
  mkdir -p "$TMP/blind"; printf '#!/bin/sh\nexit 1\n' > "$TMP/blind/lsof"; chmod +x "$TMP/blind/lsof"
  seed; PATH="$TMP/blind:$PATH" "$PR" check "$LP" >/dev/null 2>&1
  check "another user's port is taken although lsof does not show it" 4 "$?"
  kill "$SRV" 2>/dev/null; wait "$SRV" 2>/dev/null
fi

# A claim from a folder outside any git worktree is refused and records nothing.
seed
OUT_RC="$(cd "$TMP" && env -u AGENT_PORT_SESSION GIT_CEILING_DIRECTORIES="$TMP" "$PR" claim 47999 --for test >/dev/null 2>&1; echo $?)"
check 'a claim outside a git worktree is refused' "2" "$OUT_RC"
check 'a refused claim records no row' "" "$(ports)"
OUT_RC="$(cd "$TMP" && AGENT_PORT_SESSION=explicit GIT_CEILING_DIRECTORIES="$TMP" "$PR" claim 47999 --for test >/dev/null 2>&1; echo $?)"
check 'an explicit session label still claims outside a worktree' "0" "$OUT_RC"
check 'the explicit claim is recorded' "47999" "$(ports)"

# The SessionStart hook that reads this registry (hooks/port-registry-sweep.sh) has ONE time budget. Recorded
# 2026-12-22: 48 starts killed at the 10 s cap, because a slow port read ran first and the capacity wait after it.
SWEEP="$HERE/../hooks/port-registry-sweep.sh"
FAKE="$TMP/home"; WEB="$TMP/web"
mkdir -p "$FAKE/bin" "$FAKE/state/session-start" "$WEB"
fake() { printf '#!/bin/sh\n%s\n' "$2" > "$FAKE/bin/$1"; chmod +x "$FAKE/bin/$1"; }
sweep() { ( cd "$WEB" && AGENT_HOME="$FAKE" CLAUDE_PROJECT_DIR="$WEB" bash "$SWEEP" </dev/null ); }
has() { case "$2" in *"$1"*) echo yes ;; *) echo no ;; esac; }
under() { [ "$1" -lt "$2" ] && echo yes || echo "no, $1 s"; }
fake port-registry.sh 'case "$1" in list) echo "| 47310 | other |" ;; whoami) echo "session: me" ;; esac'
fake native-slot.sh 'echo "holder=other pid=42 live"'
check 'a project without a native app hears nothing of build slots' no "$(has 'holder=other' "$(sweep)")"
: > "$WEB/Package.swift"   # a native project is told who holds them
OUT="$(sweep)"
check 'a quick start reports the port holder' yes "$(has '47310 | other' "$OUT")"
check 'a quick start reports the capacity holder' yes "$(has 'holder=other' "$OUT")"
check 'a quick start names this session' yes "$(has "This session is 'me'" "$OUT")"
# A host with no iOS simulator (Linux) reads no capacity here, so it stops no idle stack either.
fake local-capacity.py "echo swept >> '$TMP/swept'"
fake host_platform.py 'echo "not available on this host"; exit 1'
sweep >/dev/null; sleep 1
check 'a host without simulators runs no capacity read or stack sweep' no "$([ -e "$TMP/swept" ] && echo yes || echo no)"
rm -f "$FAKE/bin/host_platform.py" "$FAKE/bin/local-capacity.py"
fake port-registry.sh 'case "$1" in list) sleep 5; echo "| 47310 | other |" ;; whoami) echo "session: me" ;; esac'
fake native-slot.sh 'sleep 9; echo "holder=late"'
T0=$SECONDS; OUT="$(sweep)"; TOOK=$((SECONDS - T0))
check 'slow port and capacity reads share one budget, well under the 10 s cap' yes "$(under "$TOOK" 8)"
check 'the last finished capacity read shows, marked' yes "$(has 'the live read was still running' "$OUT")"
check 'a port read past the budget says so instead of staying silent' yes "$(has 'port registry was still being read' "$OUT")"

[ "$FAILS" -eq 0 ] && echo 'all port-registry checks passed' || echo "$FAILS port-registry check(s) failed"
[ "$FAILS" -eq 0 ]
