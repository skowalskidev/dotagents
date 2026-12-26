#!/usr/bin/env python3
"""
Deny a PATTERN kill that can signal other sessions' processes; allow a kill scoped to your own.

rules/process.md and references/dev-server-hygiene.md § Private process inspection: signal only
proven owned processes. Prose alone did not hold: a delegated worker ran
`pkill -f "local-capacity.py run"` to drop its own queued job, the pattern matched every live
session's lease wrappers, and another owner's heavy slot showed free afterwards. This guard is the
mechanical backstop for that class: a kill selected by NAME or a shared command line, rather than
by a pid or a path only the caller owns.

WHAT IT DENIES (any flags; also inside sh/bash -c, eval, sudo, $(...), and after &&, ;, |):
  - pkill with a path-free pattern (`pkill node`, `pkill -f vitest`, `pkill -f "local-capacity.py run"`);
  - pkill without -f (it matches the process NAME, which every session shares);
  - pkill -f naming a shared ~/.agents/bin tool or a system install path, even with a `/`
    (`pkill -f ~/.agents/bin/local-capacity.py` is the same incident with a path);
  - pkill with only user/group/tty selectors (`pkill -u me` signals everything you own);
  - killall with any target (it matches by name); `killall -l` passes;
  - pgrep with an unscoped pattern feeding kill (`pgrep -f x | xargs kill`, `kill $(pgrep -f x)`);
  - kill -1 / kill -- -1 (signals every process you own).

WHAT IT ALLOWS:
  - `kill <pid>` and `kill -- -<pgid>`: the owned-pid route this guard points to;
  - pkill -f scoped to the caller's own path: a non-shared shell variable (`pkill -f "$TMP"`) or a
    literal path with at least two directory segments outside system and ~/.agents/bin roots;
  - pkill selected by pid: -F pidfile, -P ppid, -g pgrp, -s sid;
  - text that merely NAMES a command (a quoted string, heredoc body or grep pattern).

Parsing is shared with hooks/secret-echo-guard.py (parse / effective / shell_body), one shell
grammar for both guards. Override: AGENT_ALLOW_PATTERN_KILL=1 in the ENVIRONMENT the Claude session
was started with, which only the user sets. A `AGENT_ALLOW_PATTERN_KILL=1 ...` prefix (or `env`,
`export`) inside the command does NOT pass: the agent types the command, so an inline prefix would
let it approve its own gated kill (rules/self-healing-config.md § Safeguard changes). Fails OPEN on
anything malformed: a guard that breaks the session gets switched off.

IT ALSO DENIES an ssh, scp, rsync or hc call to a machine he ruled out or put to sleep (machine_allocator.closed()),
whatever the override. It sits here because this guard already reads each command with the shared shell parser.

HAIKU STEP (bin/haiku_judge.py, kind pattern-kill): only the "pattern is not scoped to a path only you
own" hit is sent to the model, which clears it when the pattern holds something unique to this agent
(its own temp path, a UUID, a run id). Name-only, user-selector, killall, -1 and shared-tool hits are
definite and never sent. No verdict keeps the deny: this guard fails CLOSED on the judgement.
"""

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OVERRIDE = "AGENT_ALLOW_PATTERN_KILL"

# pkill/pgrep options that take a value (BSD and procps). Pid-scoped ones select by pid, not pattern.
VALUE_OPTS = set("FGgJMNPstUu")
PID_OPTS = set("FPgs")
LONG_VALUE = {"--signal", "--pidfile", "--parent", "--pgroup", "--session", "--terminal", "--euid",
              "--uid", "--group", "--ns", "--nslist", "--runstates", "--cgroup"}
LONG_PID = {"--pidfile", "--parent", "--pgroup", "--session"}
SUDO_VALUE = {"-u", "-g", "-U", "-C", "-h", "-p", "-r", "-t", "-T", "-D"}

VAR_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
# Variables every session shares: a pattern scoped to one of them alone is not owned.
SHARED_VARS = {"HOME", "USER", "LOGNAME", "TMPDIR", "PATH", "SHELL"}
SYSTEM_PREFIX = re.compile(r"^/(usr|bin|sbin|opt|System|Applications|Library|private/var|var)(/|$)")
LITERAL_SEG = re.compile(r"[\w.@+-]+")


def _load_parser():
    spec = importlib.util.spec_from_file_location("secret_echo_guard", HERE / "secret-echo-guard.py")
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _shared_tool_re():
    """Names of the shared ~/.agents/bin tools, derived from the directory (never a copied list)."""
    names = set()
    try:
        for p in (HERE.parent / "bin").iterdir():
            if p.is_file():
                names.add(re.escape(p.name))
                if len(p.stem) >= 6:
                    names.add(re.escape(p.stem) + r"(?=$|[\s'\"])")
    except OSError:
        pass
    alts = [r"\.(claude|agents)/(bin|hooks)(/|$)", r"\.(claude|agents)/?$"] + sorted(names)
    return re.compile(r"(^|[/\s])(" + "|".join(alts) + ")")


SHARED_TOOL = _shared_tool_re()


def path_scoped(pattern):
    """True when a pkill -f pattern can only match processes under the caller's own path."""
    if SHARED_TOOL.search(pattern):
        return False
    if any(m.group(1) not in SHARED_VARS for m in VAR_RE.finditer(pattern)):
        return True  # the caller's own temp dir or worktree held in a variable (e.g. "$TMP")
    for tok in pattern.split():
        tok = VAR_RE.sub("~", tok)
        if "/" not in tok or SYSTEM_PREFIX.match(tok):
            continue
        segs = [s for s in tok.split("/") if s not in ("", "~", ".")]
        if sum(1 for s in segs if LITERAL_SEG.fullmatch(s)) >= 2:
            return True
    return False


def parse_select(args):
    """Split pkill/pgrep args into (full_match, pid_scoped, has_selector, patterns)."""
    full = pid_scoped = selector = False
    patterns, i = [], 0
    while i < len(args):
        a = args[i]
        if a == "--":
            patterns += args[i + 1:]
            break
        if a.startswith("--"):
            name = a.split("=", 1)[0]
            full = full or name == "--full"
            pid_scoped = pid_scoped or name in LONG_PID
            selector = selector or name in LONG_VALUE
            if name in LONG_VALUE and "=" not in a:
                i += 1
        elif a.startswith("-") and len(a) > 1:
            body = a[1:]
            if body.isdigit() or (len(body) >= 2 and body.isupper()):
                i += 1  # a signal: -9, -TERM, -SIGKILL
                continue
            for k, ch in enumerate(body):
                if ch in VALUE_OPTS:
                    selector = True
                    pid_scoped = pid_scoped or ch in PID_OPTS
                    if k == len(body) - 1:
                        i += 1
                    break
                full = full or ch == "f"
        else:
            patterns.append(a)
        i += 1
    return full, pid_scoped, selector, patterns


def unscoped_select(args):
    """Reason string when a pkill/pgrep selection reaches beyond the caller's own processes."""
    full, pid_scoped, selector, patterns = parse_select(args)
    if pid_scoped:
        return None
    if not patterns:
        return "it selects by user, group or terminal alone" if selector else None
    if not full:
        return "without -f it matches the process NAME, which every session shares"
    for p in patterns:
        if not path_scoped(p):
            return f"the pattern {p!r} is not scoped to a path only you own"
    return None


def kill_all_target(args):
    """True for `kill -1` style targets: every process the user owns."""
    i = 0
    if args and args[0] in ("-s", "-n"):
        i = 2
    elif args and args[0].startswith("-") and args[0] not in ("--", "-l", "-L"):
        i = 1
    targets = [a for a in args[i:] if a != "--"]
    return "-1" in targets


def strip_sudo(words):
    out, i = [], 0
    while i < len(words):
        if os.path.basename(words[i]) == "sudo":
            i += 1
            while i < len(words) and words[i].startswith("-"):
                i += 2 if words[i] in SUDO_VALUE else 1
            continue
        out.append(words[i])
        i += 1
    return out


def judge(P, cmds, depth=0):
    """Return (what, why) for the first unscoped kill in the parsed commands, else None."""
    if depth > 6:
        return None
    for idx, cmd in enumerate(cmds):
        words, _ = P.effective(strip_sudo(cmd.texts()))
        base = os.path.basename(words[0]) if words else ""
        args = words[1:]
        if base == "pkill":
            why = unscoped_select(args)
            if why:
                return (" ".join(words), why)
        elif base == "killall":
            if [a for a in args if a not in ("-l",)]:
                return (" ".join(words), "killall matches by process NAME, which every session shares")
        elif base == "kill":
            if kill_all_target(args):
                return (" ".join(words), "a target of -1 signals every process you own")
            for inner in cmd.substs:
                hit = _pgrep_feeds(P, inner)
                if hit:
                    return hit
        elif base == "pgrep" and cmd.op in ("|", "|&") and idx + 1 < len(cmds):
            nxt, _ = P.effective(strip_sudo(cmds[idx + 1].texts()))
            if nxt and os.path.basename(nxt[0]) == "kill":
                why = unscoped_select(args)
                if why:
                    return (" ".join(words) + " | kill", why)
        body = P.shell_body(words)
        if body:
            hit = judge(P, P.parse(body), depth + 1)
            if hit:
                return hit
        for inner in cmd.substs:
            hit = judge(P, inner, depth + 1)
            if hit:
                return hit
    return None


def _pgrep_feeds(P, cmds):
    for cmd in cmds:
        words, _ = P.effective(strip_sudo(cmd.texts()))
        if words and os.path.basename(words[0]) == "pgrep":
            why = unscoped_select(words[1:])
            if why:
                return ("kill $(" + " ".join(words) + ")", why)
    return None


REACH = re.compile(r"\b(?:ssh|scp|rsync|hc)\b")
SSH_VALUE = set("BbcDEeFIiJLlmOoPpQRSWw")  # ssh(1): the options that take a value
# Programs that run the command among their own arguments, past the wrappers the shared parser strips.
RUNNERS = {"caffeinate", "sshpass", "setsid", "gtimeout", "flock", "watch", "taskpolicy", "find", "python", "python3",
           "native-slot.sh", "local-capacity.py"}


def _host(text):
    """The host of `[ssh://][user@]host[:port]`."""
    return re.sub(r":\d*$", "", re.sub(r"^ssh://", "", text).rstrip("/").rpartition("@")[2])


def ssh_call(args):
    """(the hosts an `ssh` call connects through or to, the words it runs there)."""
    hosts, i = [], 0
    while i < len(args) and args[i].startswith("-") and len(args[i]) > 1:
        for k, ch in enumerate(args[i][1:], 1):
            if ch in SSH_VALUE:
                value = args[i][k + 1:]
                if not value:
                    i += 1
                    value = args[i] if i < len(args) else ""
                key, _, set_to = value.partition("=")
                if ch == "J" or ch == "o" and key.lower() in ("proxyjump", "hostname"):
                    hosts += [_host(h) for h in (value if ch == "J" else set_to).split(",")]
                break
        i += 1
    return hosts + [_host(a) for a in args[i:i + 1]], args[i + 1:]


def copy_hosts(args):
    """The hosts `scp` or `rsync` copies from or to: `[user@]host:path` and `scheme://` arguments."""
    for arg in args:
        url = re.match(r"(?:scp|rsync)://([^/]+)", arg)
        spec = url or re.match(r"((?:[^/:@]+@)?[^/:@=-][^/:@=]*):", arg)
        if spec:
            yield _host(spec.group(1))


def reached(P, cmds, depth=0):
    """Each machine an ssh, scp, rsync or hc call of these commands goes to, as the command names it: with a `$` or an empty
    mark in it when a variable or an inner command holds the name."""
    for cmd in cmds if depth <= 6 else []:
        yield from _reached(P, cmd.texts(), depth)
        for inner in cmd.substs:
            yield from reached(P, inner, depth + 1)


def _reached(P, words, depth):
    while True:
        rest = P.effective(strip_sudo(words))[0]
        while rest and re.fullmatch(r"\d+(?:\.\d+)?[smhd]", rest[0]):  # `timeout 8s <command>`
            rest = rest[1:]
        if rest == words:
            break
        words = rest
    if not words or depth > 6:
        return
    base, args = os.path.basename(words[0]), words[1:]
    body = P.shell_body(words)
    if body:
        yield from reached(P, P.parse(body), depth + 1)
    elif base == "ssh":
        hosts, remote = ssh_call(args)
        yield from hosts
        yield from reached(P, P.parse(" ".join(remote)), depth + 1)
    elif base in ("scp", "rsync"):
        yield from copy_hosts(args)
    elif base in RUNNERS:
        for i, word in enumerate(args):
            if os.path.basename(word) in ("ssh", "scp", "rsync", "hc"):
                yield from _reached(P, args[i:], depth + 1)
                break
    elif base == "hc":
        if any(a.startswith("--on") or "/t" in a for a in args):  # only these name a machine, and the import costs
            import machine_allocator
            for name in machine_allocator.hc_named(args):
                yield name
        if args[:1] in (["exec"], ["run"]) and "--" in args:
            yield from _reached(P, args[args.index("--") + 1:], depth + 1)


def held_names(name, command):
    """The words a host held in a variable can stand for: what the command loops over or sets it to, else every word in it."""
    given = []
    for var in re.findall(r"\$\{?(\w+)", name):
        given += re.findall(r"\bfor\s+%s\s+in\s+([^;\n]+)" % var, command) + re.findall(r"(?<![\w$])%s=(\([^)]*\)|\S+)" % var, command)
    known = given and not any(re.search(r"[$`*]", g) for g in given)
    return re.findall(r"[\w.-]+", " ".join(given) if known else command)


def closed_machine(command):
    """(machine, why) when the command would go to a machine he ruled out or put to sleep, else ('', ''). The rule is
    machine_allocator.closed(), the one the config's own callers already meet."""
    if not REACH.search(command):
        return "", ""
    sys.path.insert(0, str(HERE.parent / "bin"))
    P = _load_parser()
    named = set(reached(P, P.parse(command)))
    if not named:
        return "", ""
    held = {name for name in named if not name or "$" in name or "\x00" in name}
    named = (named - held).union(*(held_names(name, command) for name in held))
    import machine_allocator
    return machine_allocator.closed_among(named)


def refusal(machine, asleep):
    if asleep:
        return (f"Blocked: {machine} is quiet on his sleep order, so nothing runs there and nothing asks it anything, a "
                "read included. Use another machine, or report the step as waiting. His word that he is awake lifts this.")
    return (f"Blocked: he ruled out {machine} (\"runs\": [\"none\"] in ~/.config/agents/machines.json), so nothing runs "
            "there, a dry run included. Use another machine, or report the step as not done there. Only his word changes "
            "the registry row.")


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if payload.get("tool_name") != "Bash":
            return 0
        command = payload.get("tool_input", {}).get("command", "")
        if not isinstance(command, str) or not command.strip():
            return 0
    except Exception:
        return 0  # fail open
    try:
        machine, why = closed_machine(command)
    except (Exception, SystemExit):  # noqa: BLE001 - fail open, and the kill check below still runs
        machine, why = "", ""
    if machine:
        import machine_allocator
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": refusal(machine, why == machine_allocator.ASLEEP)}}))
        return 0
    try:
        if os.environ.get(OVERRIDE) == "1":
            return 0
        if not re.search(r"\b(pkill|killall|kill|pgrep)\b", command):
            return 0
        P = _load_parser()
        hit = judge(P, P.parse(command))
    except Exception:
        return 0  # fail open
    if not hit:
        return 0
    what, why = hit
    second = ""
    if why.startswith("the pattern "):
        verdict = _judge(command, why)
        if verdict.get("ok") is True:
            return 0  # the model read the pattern as unique to this agent's own processes
        if verdict.get("reason"):
            second = f"\nHaiku check: {verdict['reason']}"
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"Blocked: pattern kill `{what}`: {why}. It can signal other live sessions' processes "
                "(lease wrappers, dev servers, builds). rules/process.md: signal only your own processes.\n"
                "Instead: `kill <pid>` with the pid your command printed (or `$!`), stop your own "
                "background task, or use the tool's own release (e.g. `local-capacity.py release "
                "--token <token>`). See references/dev-server-hygiene.md § Private process inspection.\n"
                "A pkill -f scoped to a path only you own passes (e.g. `pkill -f \"$TMP\"`, your worktree "
                f"path). Override only with {OVERRIDE}=1 in the environment the user started the "
                "session with, for a case the user named; an inline prefix in the command is not accepted." + second
            ),
        }
    }))
    return 0


def _judge(command, why):
    """The shared Haiku step's verdict for a pattern-scope hit; {} on any failure (the deny stands)."""
    try:
        sys.path.insert(0, str(HERE.parent / "bin"))
        import haiku_judge
        return haiku_judge.judge("pattern-kill", {"command": command[:2000], "rule": why})
    except Exception:
        return {}


if __name__ == "__main__":
    sys.exit(main())
