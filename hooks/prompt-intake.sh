#!/bin/bash
# One cheap front door: enforce the advisory deadline even during Python startup.
# The timer is internal to the hook; the host never receives an error or partial output.
set -u
root="$(cd "$(dirname "$0")/.." && pwd)"
# His message lies on disk before anything can end this hook: on a busy Mac the 1.7 s below were over before its row was written, and 22
# messages of 24 to 27 Dec 2026 waited for the night's read. bin/obligations.py deletes the file; the next prompt takes a left one.
payload="$(cat)"
umask 077
kept=""
if [ "${AGENT_DELEGATED_WORKER:-}" != 1 ] && [[ "${CLAUDE_CODE_ENTRYPOINT:-}" != sdk* ]]; then  # an agent's prompt is no message of his
  kept="$root/state/prompts/$(date +%s)-$$.json"
  mkdir -p "${kept%/*}" 2>/dev/null && printf '%s' "$payload" 2>/dev/null >"$kept" || kept=""
fi
AGENT_PROMPT_FILE="$kept" /usr/bin/python3 "$root/bin/prompt_hook.py" dispatch <<<"$payload" 2>/dev/null &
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
