#!/bin/bash
# The one PreToolUse hook for Bash. It hands the call to hooks/bash-guards.py, which runs every guard of
# contracts/bash_guards.json from one start. When that program is missing, cannot start or is killed, this script asks each
# guard itself, as its own program, so a broken runner never lets a command pass unchecked. It is written down for
# bin/config_health.py, and the agent is told.
# The way back, on this machine and for every running session:   touch ~/.config/agents/bash-guards-apart
# (each guard as its own program again; remove the file to undo it).
set -u
root="$(cd "$(dirname "$0")/.." && pwd)"
input="$(cat)"
why="switched by hand"
if [ ! -e "$HOME/.config/agents/bash-guards-apart" ]; then
  out="$(printf '%s' "$input" | "$root/hooks/bash-guards.py")"
  rc=$?
  case $rc in
    0) [ -z "$out" ] || printf '%s\n' "$out"; exit 0 ;;
    3) exit 1 ;;  # Codex: a guard failed, so the command stops
  esac
  why="hooks/bash-guards.py ended with $rc"
  state="$HOME/.agents/state/config-events"
  mkdir -p "$state/bash-guards-failing" 2>/dev/null && : > "$state/bash-guards-failing/hooks__bash-guards.py" &&
    printf '{"ts": "%s", "kind": "hook_error", "component": "hooks/bash-guards.py", "hook_event": "PreToolUse", "outcome": "error", "reason": "exit %s, each guard was started by itself", "session_id": "pid-%s"}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$rc" "$PPID" >> "$state/bash-guards.jsonl"
fi

each="$(mktemp -d "${TMPDIR:-/tmp}/bash-guards.XXXXXX")" || { echo "bash-guards: no folder for the guards' answers" >&2; exit 1; }
trap 'rm -rf "${each:?}"' EXIT
n=100
while IFS=$'\t' read -r limit command; do
  n=$((n + 1))
  [ "$why" = "switched by hand" ] || [ "$limit" -le 15 ] || limit=15  # the runner used up part of the hook's time
  name="${command#*.agents/}"
  echo "${name%% *}" > "$each/$n.name"
  command="${command//\$HOME\/.agents/\"$root\"}"
  ( printf '%s' "$input" | perl -e 'alarm shift; exec @ARGV' "$limit" /bin/bash -c "$command" > "$each/$n.out" 2> "$each/$n.err"
    echo "${PIPESTATUS[1]}" > "$each/$n.rc" ) &
done < <(awk '/"command": "/ { sub(/^[^:]*: "/, ""); sub(/",?$/, ""); c = $0 } /"timeout": / { gsub(/[^0-9]/, ""); print $0 "\t" c }' "$root/contracts/bash_guards.json")
wait
[ "$n" -gt 100 ] || { echo "bash-guards: no guard found in contracts/bash_guards.json" >&2; exit 1; }
for rc in "$each"/*.rc; do  # exit 2 refuses with the text on stderr
  [ "$(cat "$rc")" != 2 ] || { cat "${rc%.rc}.err" "${rc%.rc}.name" >&2; exit 2; }
done
for want in '"permissionDecision": *"deny"' '"permissionDecision": *"ask"' '"updatedInput"'; do
  for out in "$each"/*.out; do
    if grep -q "$want" "$out"; then
      sed "s|\"permissionDecisionReason\": *\"|&[$(cat "${out%.out}.name")] |" "$out"
      exit 0
    fi
  done
done
if [ "${AGENT_BASH_GUARDS_STRICT:-}" = 1 ]; then
  for rc in "$each"/*.rc; do [ "$(cat "$rc")" = 0 ] || { echo "a guard failed" >&2; exit 1; }; done
fi
[ "$why" = "switched by hand" ] ||
  printf '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "%s. Each guard was asked by itself and none refused. Repair the runner first: every command waits longer until then."}}\n' "$why"
exit 0
