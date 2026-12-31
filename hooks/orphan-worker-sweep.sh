#!/usr/bin/env bash
# orphan-worker-sweep.sh
# SessionStart hook: reports eligible framework families and retained agent candidates machine-wide.
# DETECTION AND REPORTING ONLY — this hook must NEVER kill anything.
# Killing is a separate, explicit command you run yourself: ~/.agents/bin/kill-orphan-workers.sh.
# An unattended SessionStart hook that signals processes is exactly what rules/security.md forbids
# (a machine change with no provenance gate), so the two are kept hard-separated.
#
# Why this exists: a dead `next dev` / `turbo dev` / `jest` / `vite` run can leave child workers
# (the classic offender is `next-router-worker`) that reparent to PID 1 and pin a CPU core
# indefinitely — in a worktree nobody is currently looking at. One was found still
# running 5+ hours later at 97% CPU. `rules/process.md`'s "clean up after yourself" only covers
# processes YOU started at task end; this hook is the proactive, machine-wide backstop.
#
# Detection is delegated entirely to bin/kill-orphan-workers.sh --list — ONE source of truth for
# "what counts as an orphaned worker" shared with the script that actually clears them. See that
# script's header for the full (a)/(b)/(c) detection contract and why it's cheap on a clean
# machine (the expensive `lsof` cwd check only ever runs on the rare candidate that already passed
# the PPID==1 + interpreter/keyword checks).
#
# Output convention matches hooks/config-status.sh and hooks/session-connectors.sh: silent
# (exit 0, no output) when there's nothing to report; a hookSpecificOutput/additionalContext JSON
# blob (or plain text if jq is unavailable) when there is. Wrapped so a slow or erroring detector
# can never block session start.
# A delegated worker never signals another task's process, so the report is the supervisor's alone;
# the worker gets no report and refreshes no cache.
[ "${AGENT_DELEGATED_WORKER:-}" = "1" ] && exit 0
KILLER="$HOME/.agents/bin/kill-orphan-workers.sh"

run_sweep() {
  set -u
  [ -x "$KILLER" ] || return 0

  rows="$("$KILLER" --list 2>/dev/null)"
  [ -n "$rows" ] || return 0

  eligible=0
  lines="Worker cleanup report (arguments withheld):
"
  # shellcheck disable=SC2034 # ppid is always 1 by the detection contract; consumed, not reported
  while IFS="$(printf '\t')" read -r pid ppid pcpu etime cwd category; do
    [ -n "$pid" ] || continue
    if [ "$category" = "framework" ]; then
      disposition="eligible framework candidate"
      eligible=$((eligible + 1))
    else
      disposition="retained; owner not proven ended"
    fi
    lines="${lines}  - pid ${pid}  category=${category}  ${disposition}  %cpu=${pcpu}  elapsed=${etime}  cwd=${cwd}
"
  done <<EOF
$rows
EOF
  if [ "$eligible" -gt 0 ]; then
    lines="${lines}
Inspect eligible framework families with ~/.agents/bin/kill-orphan-workers.sh --dry-run before cleanup.
"
  fi
  lines="${lines}
Retained agents require their task owner's lifecycle check. PPID 1 and age do not prove abandonment:
a successor session may still own the worker. Check launch identity and task/handoff records; never
signal a retained agent from this report alone. This hook only reports and never kills."

  if command -v jq >/dev/null 2>&1; then
    jq -cn --arg c "$lines" '{hookSpecificOutput:{hookEventName:"SessionStart",additionalContext:$c}}'
  else
    printf '%s\n' "$lines"
  fi
}

# Never let a slow/erroring detector block session start: run in a subshell so `set -u` (or
# anything else) inside run_sweep can only abort that subshell, never this script, and force
# exit 0 unconditionally regardless of what happened above.
# The detector takes ~20 s on a loaded machine, past the 10 s SessionStart budget, so a synchronous run
# lost its report 95 times in 107 (2026-11-27 audit). Settings run it twice: `--refresh` as an async
# hook (never blocks the start) writes the report to CACHE; the synchronous run prints the cached report
# from the previous start when it is under CACHE_MAX_S old, instantly.
CACHE="${AGENT_ORPHAN_SWEEP_CACHE:-$HOME/.agents/state/orphan-sweep.json}"
CACHE_MAX_S=21600
if [ "${1:-}" = "--refresh" ]; then
  # Nobody waits for this run: on a Mac it goes on in the utility class (host_platform.apart), so what he does goes first.
  [ "${2:-}" != low ] && [ -x /usr/sbin/taskpolicy ] && exec /usr/sbin/taskpolicy -c utility /bin/bash "$0" --refresh low
  mkdir -p "$(dirname "$CACHE")" 2>/dev/null
  tmp="$CACHE.$$"
  # A refresh stopped mid-run (its session ended) left its temp file behind, 71 empty ones on 24 Dec 2026. The
  # traps remove it, and `wait` lets them run at once instead of after the detector.
  trap 'rm -f "$tmp" 2>/dev/null' EXIT
  trap 'exit 0' HUP INT TERM
  ( run_sweep ) > "$tmp" 2>/dev/null &
  wait "$!" && mv -f "$tmp" "$CACHE" 2>/dev/null
  exit 0
fi
if [ -f "$CACHE" ]; then
  age=$(( $(date +%s) - $(stat -c %Y "$CACHE" 2>/dev/null || stat -f %m "$CACHE" 2>/dev/null || echo 0) ))
  [ "$age" -lt "$CACHE_MAX_S" ] && cat "$CACHE" 2>/dev/null
fi
exit 0
