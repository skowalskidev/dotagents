#!/bin/bash
# One cheap front door: enforce the advisory deadline even during Python startup.
# The timer is internal to the hook; the host never receives an error or partial output.
set -u
root="$(cd "$(dirname "$0")/.." && pwd)"
# His message lies on disk before anything can end this hook: on a busy Mac the 1.7 s below were over before its row was written, and 22
# messages of 24 to 27 Dec 2026 waited for the night's read. The file goes once the ask list and the order ledger both have it
# (bin/obligations.py took). A killed hook takes it up itself, below; else the next prompt, in whatever chat, does: the first three lines say whose it is: folder,
# terminal, login. A save that fails leaves an empty file, named by time and terminal, which bin/ask_audit.py watch tells.
payload="$(cat)"
kept=""
if [ "${AGENT_DELEGATED_WORKER:-}" != 1 ] && [[ "${CLAUDE_CODE_ENTRYPOINT:-}" != sdk* ]]; then  # an agent's prompt is no message of his
  kept="$root/state/prompts/$(date +%s)-$$.json"
  (umask 077 && mkdir -p "${kept%/*}" && printf '%s\n' "${CLAUDE_PROJECT_DIR:-}" "${HC_TERMINAL_ID:-}" "${CLAUDE_CONFIG_DIR:-}" "$payload" >"$kept") 2>/dev/null || { : 2>/dev/null >"$root/state/prompt-unsaved-$(date +%s)-$$-${HC_TERMINAL_ID:-}"; kept=""; }
fi
printf '%s' "$payload" | AGENT_PROMPT_FILE="$kept" /usr/bin/python3 "$root/bin/prompt_hook.py" dispatch 2>/dev/null &
hook_pid=$!
(
  sleep 1.7
  kill -TERM -- "-$hook_pid" 2>/dev/null || :
  kill -TERM "$hook_pid" 2>/dev/null || :
) </dev/null >/dev/null 2>&1 &
timer_pid=$!
status=0
wait "$hook_pid" 2>/dev/null || status=$?
kill "$timer_pid" 2>/dev/null || :
wait "$timer_pid" 2>/dev/null || :
# Ended by the timer: its background worker never started, so under load nothing would take the file up until some later hook lived.
if [ "$status" -ge 128 ] && [ -n "$kept" ]; then
  nice -n 10 /usr/bin/python3 "$root/bin/prompt_hook.py" left "$kept" </dev/null >/dev/null 2>&1 &
fi
exit 0
