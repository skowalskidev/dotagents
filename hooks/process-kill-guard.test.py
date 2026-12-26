#!/usr/bin/env python3
"""
Both directions for hooks/process-kill-guard.py: a guard is assumed vacuous until it has been seen to
fail, and assumed harmful until it has been seen NOT to fire on an owned kill or on text that merely
names a command.

Drives the hook the way the harness does (a tool_use JSON payload on stdin). Nothing is run or
signalled: every command below is a string the guard only parses.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# These cases pin the keyword rules, which are also the fallback when the Haiku step gives no verdict; bin/haiku_judge.test.py
# covers the judged path with a stub. Off here so no case calls the model.
os.environ["CLAUDE_HAIKU_JUDGE"] = "off"

GUARD = Path(__file__).parent / "process-kill-guard.py"

MUST_FIRE = [
    # the incident and its spellings
    ("the incident", 'pkill -f "local-capacity.py run"'),
    ("incident with a shared bin path", "pkill -f ~/.agents/bin/local-capacity.py"),
    ("incident with an absolute shared bin path", "pkill -f /Users/me/.agents/bin/local-capacity.py"),
    ("shared bin tool by stem", "pkill -f bin/port-slot"),
    ("shared hooks dir", 'pkill -f "$HOME/.agents/hooks"'),
    # bare names and path-free patterns
    ("pkill node", "pkill node"),
    ("pkill -f vitest", "pkill -f vitest"),
    ("pkill -9 -f next", "pkill -9 -f next"),
    ("pkill -KILL node", "pkill -KILL node"),
    ("pkill -SIGTERM -f next-server", "pkill -SIGTERM -f next-server"),
    ("pkill clustered -fi", "pkill -fi Vitest"),
    ("pkill --signal TERM -f x", "pkill --signal TERM -f x"),
    ("pkill -f regex with one slash", 'pkill -f "node .*/vitest"'),
    ("pkill -f single segment", "pkill -f /node"),
    ("pkill without -f on a path", "pkill /tmp/run.1/server"),
    ("pkill -f system install path", "pkill -f /opt/homebrew/bin/node"),
    ("pkill -f usr path", "pkill -f /usr/local/bin/node"),
    ("pkill -f $HOME alone", 'pkill -f "$HOME"'),
    ("pkill -f $TMPDIR alone", 'pkill -f "$TMPDIR"'),
    ("pkill -u selects a whole user", "pkill -u me"),
    ("pkill absolute binary", "/usr/bin/pkill -f vitest"),
    # killall
    ("killall node", "killall node"),
    ("killall -9 node", "killall -9 node"),
    ("killall Simulator", "killall Simulator"),
    # wrappers, chains and nesting
    ("sudo pkill", "sudo pkill node"),
    ("sudo -u root pkill", "sudo -u root pkill -f vitest"),
    ("bash -c", "bash -c 'pkill -f vitest'"),
    ("bash -lc double-quoted", 'bash -lc "killall node"'),
    ("sh -c with chain inside", "sh -c 'cd /tmp && pkill node'"),
    ("eval", "eval 'pkill -f vitest'"),
    ("after &&", "cd /tmp && pkill -f vitest"),
    ("after ;", "echo stop; pkill node"),
    ("after ||", "false || killall node"),
    ("after a pipe", "echo x | pkill -f vitest"),
    ("in a subshell", "(pkill node)"),
    ("in a substitution", 'echo "$(pkill node)"'),
    ("timeout prefix", "timeout 5 pkill node"),
    ("env prefix", "FOO=1 env pkill node"),
    ("nohup prefix", "nohup killall node"),
    ("stderr silenced", "pkill -f vitest 2>/dev/null || true"),
    # pgrep feeding kill
    ("pgrep piped to xargs kill", 'pgrep -f "local-capacity.py run" | xargs kill'),
    ("pgrep piped to kill -9 via xargs", "pgrep node | xargs kill -9"),
    ("kill of a pgrep substitution", "kill $(pgrep -f vitest)"),
    ("kill -9 of a pgrep substitution", 'kill -9 "$(pgrep node)"'),
    # every process you own
    ("kill -9 -1", "kill -9 -1"),
    ("kill -- -1", "kill -- -1"),
    ("kill -s KILL -1", "kill -s KILL -1"),
    # an agent-typed override is not the user's: only the session's starting environment passes
    ("inline override prefix", "AGENT_ALLOW_PATTERN_KILL=1 pkill -f vitest"),
    ("env override prefix", "env AGENT_ALLOW_PATTERN_KILL=1 pkill node"),
    ("leading-space override prefix", "  AGENT_ALLOW_PATTERN_KILL=1 killall node"),
    ("exported override", "export AGENT_ALLOW_PATTERN_KILL=1 && pkill -f vitest"),
    ("override prefix under sudo", "sudo AGENT_ALLOW_PATTERN_KILL=1 pkill node"),
]

MUST_NOT_FIRE = [
    # the owned-pid route
    ("kill a pid", "kill 12345"),
    ("kill -9 a pid", "kill -9 12345"),
    ("kill -TERM a pid", "kill -TERM 12345"),
    ("kill $!", "kill $!"),
    ("kill a pid variable", 'kill "$SERVER_PID"'),
    ("kill a process group", "kill -- -4321"),
    ("kill -s TERM pgid", "kill -s TERM -- -4321"),
    ("kill -1 as a signal to a pid", "kill -1 12345"),
    ("kill -l", "kill -l"),
    ("kill of a pidfile read", "kill $(cat /tmp/run.1/server.pid)"),
    # path-scoped pattern kills
    ("superspeed test teardown", 'pkill -f "$TMP" 2>/dev/null'),
    ("superspeed trap", "trap 'rm -rf \"$TMP\"; pkill -f \"$TMP\" 2>/dev/null || true' EXIT"),
    ("braced variable", 'pkill -f "${WORKDIR}"'),
    ("own temp dir literal", "pkill -f /tmp/superspeed-test.ab12/server"),
    ("own worktree path", "pkill -f /Users/me/dev/app/.claude/worktrees/fix-x/node_modules/.bin/next"),
    ("own path under $HOME", 'pkill -f "$HOME/dev/app/.next/server"'),
    ("own path variable plus suffix", 'pkill -9 -f "$WT/node_modules/.bin/vitest"'),
    ("path-scoped under bash -c", "bash -c 'pkill -f \"$TMP\"'"),
    ("path-scoped after &&", 'cd "$TMP" && pkill -f "$TMP"'),
    # pid-scoped selectors
    ("pkill -P own children", "pkill -P $$"),
    ("pkill -F pidfile", "pkill -F /tmp/run.1/server.pid"),
    ("pkill -g process group", "pkill -g 4321"),
    ("pkill --parent", "pkill --parent 4321"),
    # pgrep that kills nothing, or a scoped one that does
    ("pgrep alone", "pgrep -f vitest"),
    ("pgrep names", "pgrep -l node"),
    ("pgrep counted", "pgrep node | wc -l"),
    ("scoped pgrep feeding kill", 'pgrep -f "$TMP" | xargs kill'),
    ("killall -l lists signals", "killall -l"),
    # text that merely NAMES a command
    ("echo naming pkill", 'echo "never run pkill node"'),
    ("grep for pkill", 'grep -rn "pkill -f" bin'),
    ("heredoc naming killall", "cat > note.md <<'EOF'\nkillall node\npkill -f vitest\nEOF"),
    ("man page", "man pkill"),
    ("which", "which pkill"),
    ("python on the guard file", "python3 hooks/process-kill-guard.test.py"),
    ("a skill name containing kill", "bash ~/.agents/bin/kill-orphan-workers.sh --dry-run"),
    # robustness: fail open
    ("empty command", ""),
    ("malformed unterminated quote", "echo 'oops pkill"),
]


def run(command: str, env=None) -> str:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload), text=True,
                       capture_output=True, env=env)
    if p.returncode != 0:
        return f"CRASH rc={p.returncode} {p.stderr[-200:]}"
    if not p.stdout.strip():
        return ""
    return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecisionReason"]


# A made-up fleet: "quietbox" is under a sleep order, "outbox" is ruled out, "other" is neither.
FLEET = [{"name": "here", "local": True}, {"name": "quietbox", "herdr": "quietbox", "ssh": "u@quiet-host"},
         {"name": "outbox", "herdr": "outbox", "ssh": "u@out-host", "runs": ["none"]},
         {"name": "other", "herdr": "other", "ssh": "u@other-host"}]

REACHES_QUIET = [
    "ssh u@quiet-host uptime", "ssh quietbox", "ssh -o BatchMode=yes u@quiet-host uptime", "ssh -p 22 -i key U@QUIET-HOST ls",
    "ssh -J u@quiet-host u@other-host true", "ssh -o ProxyJump=quiet-host u@other-host true", "ssh ssh://u@quiet-host:22",
    "scp a.txt u@quiet-host:/tmp/", "rsync -a ./x quiet-host:/tmp/x", "cd /tmp && timeout 8s ssh quietbox true",
    "bash -c 'ssh u@quiet-host uptime'", "echo $(ssh quietbox date)", "ssh u@other-host ssh u@quiet-host uptime",
    "AGENT_ALLOW_PATTERN_KILL=1 ssh quietbox true", "FOO=1 nohup ssh quietbox true &",
    "hc exec --on quietbox -- uptime", "hc exec --on=quietbox -- ls", "hc file read --on quietbox /etc/hosts",
    "hc send quietbox/t3 'next step'", "hc get quietbox/t3 --json", "hc run --bg --on quietbox --name w1 npm test",
    "for m in quietbox other; do hc exec --on $m -- ls; done", "hc exec --on other -- ssh u@quiet-host true",
    "for h in quietbox; do ssh $h ls; done", "for h in other quietbox; do scp a u@${h}:/tmp/; done", "HOST=quietbox; ssh $HOST uptime",
    "hosts=(other quietbox); for h in \"${hosts[@]}\"; do ssh $h ls; done", "cat list | while read h; do echo quietbox; ssh $h ls; done", "ssh $(echo quietbox) ls",
    "caffeinate -i ssh quietbox true", "find . -name x -exec scp {} u@quiet-host:/tmp ;",
    "python3 bin/local-capacity.py run --owner s -- ssh quietbox true", "hc run --name w1 -- ssh quietbox true",
]
REACHES_OUT = ["ssh u@out-host uptime", "ssh outbox", "scp u@out-host:/a .", "rsync -e 'ssh -p 2' outbox:/a ./b",
               "hc exec --on outbox -- ls", "hc get outbox/t3", "for m in outbox other; do hc exec --on \"$m\" -- ls; done"]
STAYS_HERE = [
    "hc exec --on other -- ls", "ssh u@other-host uptime", "ssh here uptime", "hc ls", "hc ls --all", "hc machine list",
    "hc send t5 'quietbox/t3 sleeps, leave quietbox and outbox alone'",
    "for t in t1 t2; do hc read $t; done; grep quietbox notes.md", "ssh u@other-host grep quiet-host /etc/hosts",
    "rsync -a quietbox/ u@other-host:/x", "scp u@other-host:/x ./outbox", "git commit -m 'ssh quietbox is refused'",
    "grep -r 'ssh u@quiet-host' notes/", "echo 'do not ssh outbox'", "cat <<'EOF'\nssh quietbox uptime\nEOF",
    "ls ~/.ssh/quietbox", "hc exec --on other -- grep outbox hosts.txt", "cat quietbox-notes.md",
    "for m in here other; do hc exec --on $m -- grep quietbox hosts; done", "H=other; ssh $H grep quietbox /etc/hosts",
    "python3 notes.py 'ssh quietbox is refused'", "find notes -name '*ssh*' -newer quietbox",
]


def machine_cases(env):
    """(passes, failures) of the one check on where a command goes: the sleep order and the registry's ruled-out rows."""
    failures, passes = [], 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "machines.json").write_text(json.dumps({"machines": FLEET}))
        env = {**env, "AGENT_MACHINE_REGISTRY": str(root / "machines.json"), "AGENT_HEAVY_HOLD_FILE": str(root / "hold"),
               "AGENT_ORCHESTRATOR_LOG": str(root / "log.jsonl")}
        order = {"machine": "quietbox", "quiet": True, "until": None, "ordered_at": time.time() - 3 * 3600, "event_id": "e"}
        for quiet in (True, False):
            (root / "sleep-order.json").write_text(json.dumps({**order, "quiet": quiet}))
            for cmds, word in ((REACHES_QUIET, "sleep order" if quiet else ""), (REACHES_OUT, "ruled out"), (STAYS_HERE, "")):
                for cmd in cmds:
                    reason = run(cmd, env)
                    if (word in reason and reason.startswith("Blocked: ")) if word else not reason:
                        passes += 1
                    else:
                        failures.append(f"MACHINE (quiet={quiet}, want {word or 'pass'}): {cmd!r} -> {reason[:120]!r}")
        if "ruled out" in run("ssh outbox true", {**env, "AGENT_ALLOW_PATTERN_KILL": "1"}):
            passes += 1
        else:
            failures.append("MACHINE: the kill override opened a ruled-out machine")
        (root / "machines.json").write_text("not json")
        if not run("ssh outbox true", env) and run("pkill node", env):
            passes += 1
        else:
            failures.append("MACHINE: an unreadable registry must fail open and keep the kill check")
    return passes, failures


def main() -> int:
    env = {k: v for k, v in os.environ.items() if k != "AGENT_ALLOW_PATTERN_KILL"}
    failures, passes = [], 0
    for label, cmd in MUST_FIRE:
        reason = run(cmd, env)
        ok = (reason and not reason.startswith("CRASH") and "kill <pid>" in reason
              and "dev-server-hygiene.md § Private process inspection" in reason
              and "AGENT_ALLOW_PATTERN_KILL=1" in reason)
        if ok:
            passes += 1
        else:
            failures.append(f"MUST FIRE: {label}: {cmd!r} -> {reason[:120]!r}")
    for label, cmd in MUST_NOT_FIRE:
        reason = run(cmd, env)
        if not reason:
            passes += 1
        else:
            failures.append(f"MUST NOT FIRE: {label}: {cmd!r} -> {reason[:120]!r}")
    # The environment override passes a command that would otherwise fire.
    if not run("pkill node", {**env, "AGENT_ALLOW_PATTERN_KILL": "1"}):
        passes += 1
    else:
        failures.append("ENV OVERRIDE: AGENT_ALLOW_PATTERN_KILL=1 did not allow pkill node")
    # Non-Bash tools and a garbage payload are never touched.
    for raw in ('{"tool_name": "Read", "tool_input": {"command": "pkill node"}}', "not json"):
        p = subprocess.run([sys.executable, str(GUARD)], input=raw, text=True, capture_output=True, env=env)
        if p.returncode == 0 and not p.stdout.strip():
            passes += 1
        else:
            failures.append(f"MUST FAIL OPEN: {raw[:40]!r} -> rc={p.returncode} out={p.stdout[:80]!r}")
    more, failed = machine_cases(env)
    passes, failures = passes + more, failures + failed
    for f in failures:
        print(f)
    print(f"{passes} pass, {len(failures)} fail")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
