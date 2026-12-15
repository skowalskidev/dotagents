#!/usr/bin/env bash
# port-registry-sweep.sh
# SessionStart hook: reconcile the shared port registry, then report who currently holds which local
# port. REPORTING ONLY — this hook never kills a process and never releases another session's claim.
#
# Why this runs at session start: the registry's failure mode is a session that died without releasing,
# leaving rows that block everyone afterwards for servers that are long gone. Reconciling here means a
# new session on a new day always opens against a file that has already been cleaned, which is exactly
# what you asked for — the record is kept honest by the next session to arrive, not by remembering.
#
# The second reason is the one the human notices: two sessions fighting over :4000 surfaces as an
# opaque network error, not as a port conflict. Naming the holder up front turns an hour of debugging
# into a sentence.
#
# The same report covers the other resource sessions share without seeing each other: the machine-wide
# heavy lease and simulator claims (bin/local-capacity.py, surfaced through bin/native-slot.sh). It
# prints them when a lease or claim is held, a simulator is booted, or this workspace holds a native project, so a session learns the
# protocol before its first build and never after the machine has stalled.
#
# Output convention matches hooks/config-status.sh, hooks/session-connectors.sh and
# hooks/orphan-worker-sweep.sh: silent (exit 0, no output) when there is nothing to report; a
# hookSpecificOutput/additionalContext blob when there is. Wrapped so a slow or erroring registry can
# never block session start.
REG_SH="${AGENT_HOME:-$HOME/.agents}/bin/port-registry.sh"
NATIVE_SH="${AGENT_HOME:-$HOME/.agents}/bin/native-slot.sh"

port_report() {
  [ -x "$REG_SH" ] || return 0

  out="$("$REG_SH" list 2>/dev/null)"
  [ -n "$out" ] || return 0
  case "$out" in
    "No ports claimed."*) return 0 ;;   # nothing held anywhere: say nothing
  esac

  me="$("$REG_SH" whoami 2>/dev/null | awk '/^session:/ { print $2 }')"

  printf '%s\n' "NOTE: local dev ports are claimed by Claude session(s) on this machine. This session is '${me}'.
${out}

Before binding ANY port: ~/.agents/bin/port-registry.sh claim <port> --for \"<what>\" (exit 3 = held by
another live session). If it is held by someone else, tell the user who holds it and what for, run
\`port-registry.sh wait <port>\`, and wait — do not pick a different port silently and do not kill
their server. Release with \`port-registry.sh release\` the moment you kill your own process; that is
what tells the waiting session it can go. Protocol: ~/.agents/references/dev-server-hygiene.md"
}

# A native project two levels down still counts: the app often sits in ios/ or android/.
has_native_project() {
  local d="${CLAUDE_PROJECT_DIR:-$PWD}"
  [ -d "$d" ] || return 1
  find "$d" -maxdepth 2 \( -name node_modules -o -name .git \) -prune -o \
    \( -name '*.xcodeproj' -o -name '*.xcworkspace' -o -name 'Package.swift' \
       -o -name 'build.gradle' -o -name 'build.gradle.kts' \) -print 2>/dev/null | grep -q .
}

native_report() {
  [ -x "$NATIVE_SH" ] || return 0
  # No iOS simulator on this host (Linux): one line saying so and where iOS work goes, never the
  # simulator lease protocol it cannot follow. bin/host_platform.py is the one platform probe.
  local platform_note probe="${AGENT_HOME:-$HOME/.agents}/bin/host_platform.py"
  if [ -x "$probe" ] && ! platform_note="$("$probe" has ios-simulator 2>&1)"; then
    has_native_project || return 0
    printf '%s\n' "NOTE: iOS simulator and Xcode builds ${platform_note}.
Run web and server checks here; name each iOS check as a remaining step for a Mac host, never as passed.
Protocol: ~/.agents/references/remote-machine-setup.md § Host platform"
    return 0
  fi
  local out swept
  # Session start is the event that stops idle stacks (no live session in the workspace, quiet 60 min,
  # no keep marker): the Docker VM's Resource Saver pauses only once no container runs.
  # Each docker call inside is bounded at 10 s (docker_json_lines), so no outer timeout is needed.
  swept="$(python3"$(dirname "$NATIVE_SH")/local-capacity.py" stack-sweep --apply 2>/dev/null \
    | grep -E '^(stopped idle stack|idle stack)' || true)"
  out="$("$NATIVE_SH" list 2>/dev/null)"
  [ -n "$swept" ] && out="${out}
${swept}"
  if [ -z "$out" ]; then
    has_native_project || return 0
    out="Capacity status unavailable; inspect before native work."
  elif ! printf '%s\n' "$out" | grep -qvE '^(heavy slot [0-9]+ of [0-9]+: free|booted simulators: none|simulators in use: 0 of [0-9]+|watchdog: clear|dev stacks: .*|memory: .*: GO)$'; then
    has_native_project || return 0
  fi

  printf '%s\n' "NOTE: heavy builds and simulators are shared by every local session on this machine.
${out}

Before ANY native build, native test run or simulator boot:
~/.agents/bin/native-slot.sh run --for \"<what>\" [--udid <id>] -- <command>
Exit 75 means the heavy step was deferred and the command did not start. Boot, use and shut down each
simulator inside that \`run --udid <udid>\` (a \`claim-sim <udid>\` only directly before it); a claim with
no run holds the one-simulator cap with no lease and blocks every session.
Never kill another session's build or shut down its simulator while its owner has a live session.
A \`watchdog:\` or \`idle stack\` line names its owner and the exact stop command; act on your own only,
except a printed \`reclaim-sim\` command, which marks an ended owner.
Protocol: ~/.agents/references/dev-server-hygiene.md § Machine-wide capacity"
}

run_sweep() {
  set -u
  ports="$(port_report)"
  native="$(native_report)"
  [ -n "$ports$native" ] || return 0
  msg="$ports"
  [ -n "$ports" ] && [ -n "$native" ] && msg="$msg

"
  msg="$msg$native"

  if command -v jq >/dev/null 2>&1; then
    jq -cn --arg c "$msg" '{hookSpecificOutput:{hookEventName:"SessionStart",additionalContext:$c}}'
  else
    printf '%s\n' "$msg"
  fi
}

# Never let a slow or erroring registry block session start.
( run_sweep ) 2>/dev/null

exit 0
