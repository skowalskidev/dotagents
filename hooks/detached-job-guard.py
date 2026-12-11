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

IT ALSO DENIES an unbounded background wait: a `run_in_background: true` call whose shell code loops on
`sleep` (`until ...; do sleep N; done`, `while ...`) with no bound (a `timeout`/`gtimeout` wrapper, a
`$SECONDS` or `date +%s` deadline, or a numeric `-lt/-le/-gt/-ge` test), or that waits on `pgrep -f` inside
such a loop (its pattern also matches the loop's own shell, so it never ends). The same section says every
run has a wall-clock bound; a background call carries no harness timeout, so the bound has to be in the
command. Kubernetes bounds every Job the same way (activeDeadlineSeconds). (2026-12-10: four `until` loops
from subagents that had handed back on 8 Dec still slept 48 h later under the orchestrator, two of them
`until ! pgrep -f "<their own text>"`.)
"""

import importlib.util
import json
import os
import re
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


# A heredoc whose body a program reads (python3 - <<EOF, cat > f <<EOF) is data, not shell code.
HEREDOC = re.compile(r"(?P<head>[^\n]*<<-?\s*(?P<q>['\"]?)(?P<tag>\w+)(?P=q)[^\n]*\n)(?P<body>[\s\S]*?)^\s*(?P=tag)\s*$",
                     re.M)
SHELL_READER = re.compile(r"(?:^|[;&|(]\s*|\s)(?:ba|z|da|k)?sh\b(?!\s+-c)[^<]*<<")
SLEEP_LOOP = re.compile(r"\b(?:until|while)\b[\s\S]*?\bdo\b[\s\S]*?\bsleep\b")
BOUND = re.compile(r"(?:^|[\s;&|(])g?timeout\s+-?\S+|\bSECONDS\b|date\s+\+%s|-(?:lt|le|gt|ge)\s+\$?\S")
SELF_MATCH = re.compile(r"\bpgrep\s+(?:-\w+\s+)*-\w*f")


def loop_verdict(command):
    """Why a background call's sleep loop could run forever, or None."""
    code = HEREDOC.sub(lambda m: m.group(0) if SHELL_READER.search(m.group("head")) else m.group("head"), command)
    loop = SLEEP_LOOP.search(code)
    if not loop:
        return None
    if SELF_MATCH.search(code[loop.start():]):
        return ("this background wait loops on `pgrep -f`, whose pattern also matches this loop's own shell, so "
                "it never ends (2026-12-10: two such loops still slept 48 h after their agent handed back). Wait "
                "on a handle the job owns: `wait $pid` in the shell that started it, a `kill -0 $pid` loop on the "
                "PID recorded at launch, or a done-file the job writes last, inside `timeout <2x expected>` "
                "(references/dev-server-hygiene.md § Waiting on a background job).")
    if BOUND.search(code):
        return None
    return ("this background wait loops on `sleep` with no bound, so if its condition never comes true it runs "
            "for days after the agent that started it is gone (2026-12-10: four such loops from finished agents "
            "were still sleeping 48 h later). Wrap the loop in `timeout <2x the expected minutes>m bash -c '...'` "
            "and print a timeout line, or add a `$SECONDS` deadline, or use Monitor or `hc wait` "
            "(references/dev-server-hygiene.md § Waiting on a background job).")


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if payload.get("tool_name") != "Bash":
            return 0
        tool_input = payload.get("tool_input") or {}
        command = tool_input.get("command") or ""
        reason = verdict(command) if isinstance(command, str) else None
        if not reason and isinstance(command, str) and tool_input.get("run_in_background") is True:
            reason = loop_verdict(command)
    except Exception:
        return 0  # fail open: a guard that breaks the session gets switched off
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
