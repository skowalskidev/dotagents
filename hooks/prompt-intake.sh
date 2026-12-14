#!/bin/bash
# One cheap front door: enforce the advisory deadline even during Python startup.
# The timer is internal to the hook; the host never receives an error or partial output.
set -u
root="$(cd "$(dirname "$0")/.." && pwd)"
/usr/bin/python3 "$root/bin/prompt_hook.py" dispatch <&0 2>/dev/null &
hook_pid=$!
(
  sleep 1.7
  kill -TERM -- "-$hook_pid" 2>/dev/null || :
  kill -TERM "$hook_pid" 2>/dev/null || :
) </dev/null >/dev/null 2>&1 &
timer_pid=$!
wait "$hook_pid" 2>/dev/null || :
kill "$timer_pid" 2>/dev/null || :
wait "$timer_pid" 2>/dev/null || :
exit 0
