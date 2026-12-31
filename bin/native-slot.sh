#!/usr/bin/env bash
# Compatibility CLI for the single machine-wide local-capacity engine.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
ENGINE="$HERE/local-capacity.py"
export LOCAL_CAPACITY_LEGACY_SLOT_DIR="${NATIVE_SLOT_DIR:-$HOME/.agents/native-slot}"
# bash 3.2 (macOS /bin/bash) treats an empty array expansion as unbound under set -u, so every
# array that can be empty is expanded as ${ROOT[@]+"${ROOT[@]}"}.
ROOT=()
[ -z "${LOCAL_CAPACITY_ROOT:-}" ] || ROOT=(--root "$LOCAL_CAPACITY_ROOT")

die() { printf 'native-slot: %s\n' "$*" >&2; exit 2; }
workspace() { git rev-parse --show-toplevel 2>/dev/null || pwd; }
session() {
  if [ -n "${AGENT_NATIVE_SESSION:-}" ]; then printf '%s' "$AGENT_NATIVE_SESSION"; return; fi
  basename "$(workspace)"
}
engine() { python3 "$ENGINE" ${ROOT[@]+"${ROOT[@]}"} "$@"; }

case "${1:-}" in
  run)
    shift
    what=""; udid=""; max_min=60; PASS=()  # PASS: options the engine reads itself
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --for) [ "$#" -ge 2 ] || die '--for needs a label'; what="$2"; shift 2 ;;
        --udid) [ "$#" -ge 2 ] || die '--udid needs a UUID'; udid="$2"; shift 2 ;;
        --max-min) [ "$#" -ge 2 ] || die '--max-min needs minutes'; max_min="$2"; shift 2 ;;
        --wait-min|--priority) [ "$#" -ge 2 ] || die "$1 needs a value"; PASS+=("$1" "$2"); shift 2 ;;
        --) shift; break ;;
        *) die "unknown run option $1" ;;
      esac
    done
    [ -n "$what" ] || die 'run needs --for LABEL'
    [ "$#" -gt 0 ] || die 'run needs a foreground command after --'
    if [ -n "$udid" ]; then
      engine run --owner "$(session)" --simulator "$udid" --max-min "$max_min" ${PASS[@]+"${PASS[@]}"} -- "$@"
    else
      engine run --owner "$(session)" --max-min "$max_min" ${PASS[@]+"${PASS[@]}"} -- "$@"
    fi
    ;;
  list|status) engine status ;;
  claim-sim)
    shift
    [ "$#" -gt 0 ] || die 'claim-sim needs a UUID'
    udid="$1"; shift; PASS=()
    while [ "$#" -gt 0 ]; do
      case "$1:$#" in
        --for:1|--wait-min:1|--priority:1) die "$1 needs a value" ;;
        --for:*) shift 2 ;;
        --wait-min:*|--priority:*) PASS+=("$1" "$2"); shift 2 ;;
        *) die 'claim-sim accepts only --for LABEL, --wait-min MINUTES and --priority LEVEL' ;;
      esac
    done
    engine claim-sim --udid "$udid" --owner "$(session)" ${PASS[@]+"${PASS[@]}"}
    ;;
  release-sim)
    shift
    [ "$#" -eq 1 ] || die 'release-sim needs a UUID'
    engine release-sim --udid "$1" --owner "$(session)"
    ;;
  handoff)
    shift
    [ "$#" -eq 0 ] || die 'handoff takes no arguments'
    engine handoff --owner "$(session)"
    ;;
  reclaim-sim)
    shift
    [ "$#" -eq 1 ] || die 'reclaim-sim needs a UUID'
    engine reclaim-sim --udid "$1"
    ;;
  jobs) engine jobs || echo 1 ;;  # from smoothed CPU idle (1-4); 1 when the probe fails
  whoami) printf 'session: %s\nworkspace: %s\n' "$(session)" "$(workspace)" ;;
  *) die 'usage: native-slot.sh run|list|claim-sim|release-sim|reclaim-sim|jobs|whoami' ;;
esac
