#!/bin/bash
# Before his turn starts: his words lie on disk, and what the answer needs goes to it when it is there within two seconds. All else runs on
# behind this hook (bin/prompt_hook.py dispatch), so a busy machine makes it later and loses none of it.
set -u
root="${0%/hooks/*}"
# 22 messages of 24 to 27 Dec 2026 waited for the night's read, because their hook was over before a row was written. So the save comes before
# any program is started: one that waits for a processor can cost it. bin/prompt_hook.py saved_file puts the time into the file's name, and the
# file goes once the ask list and the order ledger both have it (bin/obligations.py took); one whose program was ended is taken up by the next
# prompt, in whatever chat: the first three lines say whose it is: folder, terminal, login. A save that fails leaves an empty file, named by
# time and terminal, which bin/ask_audit.py watch tells. Nobody else can open the folder.
payload="$(</dev/stdin)"
kept=""
if [ "${AGENT_DELEGATED_WORKER:-}" != 1 ] && [[ "${CLAUDE_CODE_ENTRYPOINT:-}" != sdk* ]]; then  # an agent's prompt is no message of his
  kept="$root/state/prompts/new-$(($$ % 10000 * 32768 + RANDOM)).json"  # one number under a billion: bin/decision_ledger.py capture_intake adds it to the time
  { { [ -d "${kept%/*}" ] || (umask 077 && mkdir -p "${kept%/*}"); } && printf '%s\n' "${CLAUDE_PROJECT_DIR:-}" "${HC_TERMINAL_ID:-}" "${CLAUDE_CONFIG_DIR:-}" "$payload" >"$kept"; } 2>/dev/null || { : 2>/dev/null >"$root/state/prompt-unsaved-$(date +%s)-$$-${HC_TERMINAL_ID:-}"; kept=""; }
fi
# `set -m` gives the program a group of its own before it starts, so a host that ends this hook with all its group doesn't end it: the next pass
# comes five minutes later when he types nothing more, and on a server not at all.
exec 3< <({ set -m; AGENT_PROMPT_FILE="$kept" /usr/bin/python3 "$root/bin/prompt_hook.py" dispatch <<<"$payload" & } 2>/dev/null)
[ "$SECONDS" -lt 3 ] && IFS= read -r -t $((SECONDS ? 1 : 2)) -d '' -u 3 answer && [ -n "$answer" ] && printf '%s\n' "$answer"  # whole up to its NUL, or not at all
exit 0
