#!/usr/bin/env python3
"""
Deny a Bash call that detaches a job the harness cannot track.

references/dev-server-hygiene.md § Waiting on a background job: every background step runs through a
runner the harness tracks (`run_in_background: true`, or the detached launcher plus a Monitor), so its end
wakes the session. A shell `&`, `nohup`, `disown`, `setsid` or `( ... &)` starts a child nothing
tracks: no notification comes, and a promise to report its end is never kept. (2026-12-10: a phone
install launched as `( native-slot.sh run ... &)` finished at 18:39 UTC; Simon waited 10 minutes and
asked "are you stuck?")

WHAT IT DENIES: a command (top level, inside `sh -c`/`bash -c`/`eval`, a subshell or `$(...)`) ended by
a single `&`, or whose command word is `nohup`, `disown` or `setsid`.
WHAT IT ALLOWS: `&&`, redirects (`2>&1`, `&>log`, `>&2`), text in quotes or heredoc bodies, and a call
that runs `wait` after its `&` jobs (`a & b & wait`), since the call itself then waits. The sanctioned
detached launcher (`python3 -c '...start_new_session=True...'`) holds no shell `&` and passes.
No override: `run_in_background: true` or the launcher plus a Monitor is always possible. Parsing is
shared with hooks/secret-echo-guard.py. Fails OPEN on anything malformed.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DETACHERS = {"nohup", "disown", "setsid"}


def _load_parser():
    spec = importlib.util.spec_from_file_location("secret_echo_guard", HERE / "secret-echo-guard.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def scan(P, cmds, depth=0):
    """(detached, waits): the first detaching construct found, and whether any command is `wait`."""
    detached, waits = None, False
    if depth > 6:
        return detached, waits
    for cmd in cmds:
        words = cmd.texts()
        run = P.effective(words)[0]
        # The command word and the wrappers before it (sudo nohup x): effective() strips nohup itself.
        lead = [os.path.basename(w) for w in words[:len(words) - len(run) + 1]]
        if lead and lead[-1] == "wait":
            waits = True
        hit = next((w for w in lead if w in DETACHERS), None)
        if hit and detached is None:
            detached = "`%s`" % hit
        if cmd.op == "&" and detached is None:
            detached = "a trailing `&` after `%s`" % (" ".join(words[:3]) or "a subshell")
        body = P.shell_body(run)
        inner = [P.parse(body)] if body else []
        for group in inner + list(cmd.substs):
            d, w = scan(P, group, depth + 1)
            detached = detached or d
            waits = waits or w
    return detached, waits


def verdict(command):
    if "&" not in command and not any(d in command for d in DETACHERS):
        return None
    P = _load_parser()
    detached, waits = scan(P, P.parse(command))
    if not detached or (waits and detached.startswith("a trailing")):
        return None
    return ("this command detaches a job with %s, which the harness does not track: no notification "
            "comes when it ends. Run it as its own Bash call with run_in_background: true (the harness "
            "wakes the session when it exits), or, past the 2-hour cap, start it with the detached "
            "launcher and arm a Monitor on its done-file or PID (references/dev-server-hygiene.md "
            "§ Waiting on a background job). `a & b & wait` in one call stays allowed." % detached)


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if payload.get("tool_name") != "Bash":
            return 0
        command = (payload.get("tool_input") or {}).get("command") or ""
        reason = verdict(command) if isinstance(command, str) else None
    except Exception:
        return 0  # fail open: a guard that breaks the session gets switched off
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
