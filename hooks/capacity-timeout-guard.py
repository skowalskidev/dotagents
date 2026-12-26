#!/usr/bin/env python3
"""
Give a capacity-gated Bash run the time its queue and run can take. It repairs the call and refuses nothing.

references/dev-server-hygiene.md § Waiting on a background job: a background task's `timeout` must cover its
summed `--wait-min` plus `--max-min` plus cleanup. Runs started on the 30-minute default were killed while still
waiting for admission, and each kill left a lease that blocked the owner's next run.

WHAT IT JUDGES: a Bash call with `run_in_background: true` (or a foreground call with a timeout above the 10-minute
foreground cap, which the tool moves to a 30-minute background) whose shell runs `local-capacity.py run` or
`native-slot.sh run`, also inside sh/bash -c, eval, $(...) and chains. Each run counts its literal `--wait-min`
(default 5) plus `--max-min` (default 60); a chain sums them.

WHAT IT DOES: it returns updatedInput = the same tool_input plus run_in_background true and the needed timeout, at
most the 2-hour cap, with NO permissionDecision, so the normal permission flow still decides
(https://code.claude.com/docs/en/hooks, PreToolUse decision control). A budget at or past the cap, or minutes given
as a variable, gets the cap and a note that names the detached start. WHY no refusal: 560 calls were refused in two
months for a number this file can set itself, and `--max-min` is an upper bound most runs never reach.

Text that merely names a command, other verbs and the detached `start_new_session=True` launcher pass untouched.
Parsing is shared with hooks/secret-echo-guard.py. Fails OPEN on anything malformed.
"""

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = {"local-capacity.py": "local-capacity.py", "native-slot.sh": "native-slot.sh"}
DEFAULT_WAIT_MIN = 5    # bin/local-capacity.py WAIT_SECONDS / 60 and bin/native-slot.sh wait_min
DEFAULT_MAX_MIN = 60    # --max-min default in both
CLEANUP_MIN = 2         # supervisor cleanup retries for up to 30 s, plus simulator shutdown
CAP_MS = 2 * 60 * 60 * 1000   # the Bash tool's longest run_in_background timeout
DEFAULT_MS = 30 * 60 * 1000   # the Bash tool's background default when `timeout` is absent
FOREGROUND_MS = 10 * 60 * 1000  # the Bash tool's longest foreground timeout
GLOBAL_VALUE_OPTS = {"--root"}


def _load_parser():
    spec = importlib.util.spec_from_file_location("secret_echo_guard", HERE / "secret-echo-guard.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def run_budget(words):
    """(script, minutes or None when non-literal) for a capacity `run` in these words, else None."""
    for i, word in enumerate(words):
        if os.path.basename(word) not in SCRIPTS:
            continue
        j = i + 1
        while j < len(words) and words[j].startswith("--") and words[j] != "--":
            j += 2 if words[j] in GLOBAL_VALUE_OPTS else 1
        if j >= len(words) or words[j] != "run":
            return None
        budget = {"--wait-min": float(DEFAULT_WAIT_MIN), "--max-min": float(DEFAULT_MAX_MIN)}
        k, literal = j + 1, True
        while k < len(words) and words[k] != "--":
            name, _, inline = words[k].partition("=")
            if name in budget:
                value = inline if inline else (words[k + 1] if k + 1 < len(words) else "")
                k += 1 if inline else 2
                try:
                    budget[name] = float(value)
                except ValueError:
                    literal = False
                continue
            k += 1
        return os.path.basename(word), (sum(budget.values()) if literal else None)
    return None


def detached_launcher(words):
    return any("start_new_session" in w for w in words)


def collect(P, cmds, found, depth=0):
    if depth > 6:
        return
    for cmd in cmds:
        words, _ = P.effective(cmd.texts())
        if words and os.path.basename(words[0]) in P.ECHOERS | P.FILTERS:
            continue
        if detached_launcher(words):
            continue
        hit = run_budget(words)
        if hit:
            found.append(hit)
        body = P.shell_body(words)
        if body:
            collect(P, P.parse(body), found, depth + 1)
        for inner in cmd.substs:
            collect(P, inner, found, depth + 1)


def verdict(command, background, timeout):
    """(note, timeout in ms) for a call whose time is too short for its queue and run, else None."""
    if not re.search(r"(local-capacity\.py|native-slot\.sh)", command):
        return None
    explicit = isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0
    given = timeout if explicit else DEFAULT_MS
    if not background and not (explicit and timeout > FOREGROUND_MS):
        return None
    P = _load_parser()
    found = []
    collect(P, P.parse(command), found)
    if not found:
        return None
    known = [minutes for _, minutes in found if minutes is not None]
    total = sum(known)
    past = len(known) < len(found) or total >= CAP_MS / 60000
    need = CAP_MS if past else min(CAP_MS, int((total + CLEANUP_MIN) * 60000))
    if background and given >= need:
        return None
    why = "it queues and runs for up to %g minutes" % total if len(known) == len(found) else "its minutes are a variable"
    late = ("; past 2 hours the task is stopped, so start a run that needs longer detached (start_new_session) and read its log" if past else "")
    return "%s%s" % (why, late), need


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if payload.get("tool_name") != "Bash":
            return 0
        tool_input = payload.get("tool_input", {})
        command = tool_input.get("command", "")
        if not isinstance(command, str) or not command.strip():
            return 0
        result = verdict(command, tool_input.get("run_in_background") is True, tool_input.get("timeout"))
    except Exception:
        return 0  # fail open
    if not result:
        return 0
    why, need = result
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": {**tool_input, "run_in_background": True, "timeout": need},
            "additionalContext": "Capacity run fixed in place: %s. Now run_in_background true, timeout %d ms." % (why, need),
        }
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
