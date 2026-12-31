#!/bin/bash
# The one PreToolUse hook for Bash. It hands the call to hooks/bash-guards.py, which runs every guard of
# contracts/bash_guards.json from one start. When that program is missing, cannot start or is killed, this script asks each
# guard itself, as its own program, so a broken runner never lets a command pass unchecked. It is written down for
# bin/config_health.py, and the agent is told.
# The way back, on this machine and for every running session:   touch ~/.config/agents/bash-guards-apart
# (each guard as its own program again; remove the file to undo it).
# `bash-guards.sh after` (hooks/bash-after.sh) does the same for the checks after a command: contracts/bash_after.json,
# way back ~/.config/agents/bash-after-apart. Nothing can be refused there, so every text of every check is passed on.
set -u
when="${1:-before}" list=bash_guards apart=bash-guards-apart event=PreToolUse mark=
[ "$when" != after ] || { list=bash_after apart=bash-after-apart event=PostToolUse mark=@PostToolUse; }
root="$(cd "${0%/*}/.." && pwd)"
input="$(cat)"
# A Monitor command runs in the shell too. The matcher names Monitor, so its own input arrives here and the guards read it as
# a Bash call: done here, so the runner and the old way both get it. A rewrite made for a Bash call does not fit a Monitor,
# so it is a refusal. A Monitor lives 5 minutes unless it says more, 30 at most (tools reference, § Monitor tool).
case "$input" in *'"Monitor"'*)
  unjudged() { echo "bash-guards: this Monitor command could not be handed to the guards, so it is refused. Run it with the Bash tool. [hooks/bash-guards.sh]" >&2; exit 2; }
  as_bash="$(printf '%s' "$input" | python3 -c '
import json, sys
call = json.loads(sys.stdin.buffer.read())
given = call.get("tool_input") or {}
if call.get("tool_name") != "Monitor" or given.get("command") is None:
    sys.exit(10)
if not isinstance(given["command"], str):
    sys.exit(11)
said = given.get("timeout_ms")
if isinstance(said, str) and said.isascii() and said.isdigit():
    said = float(said)
lasts = min(said, 1800000) if type(said) in (int, float) and said > 0 else 300000
call.update(tool_name="Bash", tool_input=dict(given, run_in_background=True, timeout=lasts))
print(json.dumps(call))
' 2>/dev/null)"
  case $? in
    10) ;;  # another tool, or a websocket watch: nothing to hand on
    0)
      answer="$(printf '%s' "$as_bash" | /bin/bash "$0" "$when")"; rc=$?
      [ $rc = 0 ] || [ $rc = 2 ] || unjudged
      [ -z "$answer" ] || printf '%s' "$answer" | python3 -c '
import json, sys
text = sys.stdin.read()
try:
    said = json.loads(text)
    out = said["hookSpecificOutput"]
    del out["updatedInput"]
except (ValueError, KeyError, TypeError):
    print(text)
    sys.exit()
out.pop("additionalContext", None)
out.update(permissionDecision="deny", permissionDecisionReason="A guard rewrites this command, and its rewrite fits only a "
           "Bash call: run it with the Bash tool. " + out.get("permissionDecisionReason", ""))
print(json.dumps(said))
' || unjudged
      exit $rc ;;
    *) unjudged ;;
  esac ;;
esac
why="switched by hand"
if [ ! -e "$HOME/.config/agents/$apart" ]; then
  out="$(printf '%s' "$input" | python3 -S "$root/hooks/bash-guards.py" "$when")"  # -S: no guard needs an installed package
  rc=$?
  case $rc in
    10) [ -z "$out" ] || printf '%s\n' "$out"; exit 0 ;;  # it asked every guard; 0 would be an empty file's
    3) exit 1 ;;  # Codex: a guard failed, so the command stops
  esac
  why="hooks/bash-guards.py ended with $rc"
  state="$HOME/.agents/state/config-events"
  mkdir -p "$state/bash-guards-failing" 2>/dev/null && : > "$state/bash-guards-failing/hooks__bash-guards.py$mark" &&
    printf '{"ts": "%s", "kind": "hook_error", "component": "hooks/bash-guards.py", "hook_event": "%s", "outcome": "error", "reason": "exit %s, each guard was started by itself", "session_id": "pid-%s"}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$event" "$rc" "$PPID" >> "$state/bash-guards.jsonl"
fi

for folder in "${TMPDIR:-/tmp}" /tmp /var/tmp; do  # the first one that can really be written, as Python's tempfile picks it
  each="$(mktemp -d "$folder/bash-guards.XXXXXX" 2>/dev/null)" || continue
  { echo x > "$each/try"; } 2>/dev/null && break
  rm -rf "${each:?}"; each=
done
[ -n "$each" ] || { echo "bash-guards: no folder for the guards' answers" >&2; exit 1; }
trap 'rm -rf "${each:?}"' EXIT
n=100
while IFS=$'\t' read -r limit command; do
  n=$((n + 1))
  [ "$why" = "switched by hand" ] || [ "$limit" -le 15 ] || limit=15  # the runner used up part of the hook's time
  name="${command#*.agents/}"
  # Codex runs two of the after-checks inside its own adapter (bin/agent_runtime.py) and names them here.
  [ "$when" != after ] || case " ${AGENT_BASH_AFTER_DONE:-} " in *" ${name%% *} "*) continue ;; esac
  echo "${name%% *}" > "$each/$n.name"
  command="${command//\$HOME\/.agents/\"$root\"}"
  ( printf '%s' "$input" | perl -e 'alarm shift; exec @ARGV' "$limit" /bin/bash -c "$command" > "$each/$n.out" 2> "$each/$n.err"
    echo "${PIPESTATUS[1]}" > "$each/$n.rc" ) &
done < <(awk '/"command": "/ { sub(/^[^:]*: "/, ""); sub(/",?$/, ""); c = $0 } /"timeout": / { gsub(/[^0-9]/, ""); print $0 "\t" c }' "$root/contracts/$list.json")
wait
[ "$n" -gt 100 ] || { echo "bash-guards: no guard found in contracts/$list.json" >&2; exit 1; }
if [ "$when" = after ]; then  # the same answer as combine_after() in bash-guards.py, which may be the broken part
  python3 - "$each" "$why" <<'PY' || exit 1
import json, os, pathlib, sys
blocks, notes, messages, other, top, failed = [], [], [], {}, {}, False
for file in sorted(pathlib.Path(sys.argv[1]).glob("*.rc")):
    rc, out, err = (file.with_suffix(s).read_text("utf-8", "replace").strip() for s in (".rc", ".out", ".err"))
    failed |= rc != "0"
    try:
        said = json.loads(out) if rc == "0" else {}
    except ValueError:
        said = {"hookSpecificOutput": {"additionalContext": out}} if os.environ.get("AGENT_HOOK_HOST") == "codex" else {}
    said = said if isinstance(said, dict) else {}
    inner = said.get("hookSpecificOutput") or {}
    blocks += [err] if rc == "2" else [said.get("reason") or ""] if said.get("decision") == "block" else []
    notes.append(inner.get("additionalContext"))
    messages.append(said.get("systemMessage"))
    other = {**{k: v for k, v in inner.items() if k not in ("hookEventName", "additionalContext")}, **other}
    top = top or ({"continue": False, "stopReason": said.get("stopReason") or ""} if said.get("continue") is False else {})
if sys.argv[2] != "switched by hand":
    notes.append(sys.argv[2] + ". Each check after a command ran by itself. Repair the runner first: every command waits longer until then.")
if any(notes):
    other["additionalContext"] = "\n\n".join(filter(None, notes))
answer = {**top, **({"decision": "block", "reason": "\n\n".join(blocks)} if blocks else {}),
          **({"hookSpecificOutput": {"hookEventName": "PostToolUse", **other}} if other else {}),
          **({"systemMessage": "\n".join(filter(None, messages))} if any(messages) else {})}
if answer:
    print(json.dumps(answer))
sys.exit(failed and os.environ.get("AGENT_BASH_GUARDS_STRICT") == "1")
PY
  exit 0
fi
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
