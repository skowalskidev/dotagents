#!/usr/bin/env python3
"""The one place this config talks to Herdr's command line (`hc`): build the command, bound it, read the reply.

mainstream: the Gateway pattern, https://martinfowler.com/articles/gateway-pattern.html ; the commands and replies are
Herdr's own (`hc --skill`, `hc schema`), this file adds no behaviour of its own.

It only translates. Which machine, which worker, when to retry and what a status means stay with the caller. There is
one tool behind it, so there is no backend switch.

  import herdr
  r = herdr.get("t7")            Reply; r.ok, r.data, r.kind, r.message. Never raises for a refusal, a hang or no hc.
  r = herdr.call("ls", "--all")  any other verb, same Reply
  herdr.terminals()              the live terminals, or None when the list could not be read (never [] for a failure)

Reply.kind names a failure: Herdr's own `error.kind` (not_found, denied, blocked, machine_unknown ...), or `missing`
(no hc here), `timeout` (no answer in time), `failed` (no readable reason). Reply.unknown is True when a command that
changes something got no answer: it may or may not have happened, so read the target before saying either.

  herdr.py [--timeout S] <hc arguments>     the same for a shell script: output and exit code are hc's own, bounded;
                                            exit 124 = no answer in time, 127 = no hc here
Stdlib only; runs under /usr/bin/python3 (3.9). Test: bin/herdr.test.py. Fake for other tests: bin/herdr_fake.py.
"""
import json
import os
import subprocess
import sys
from typing import NamedTuple, Optional

BIN_ENV = "AGENTS_HERDR_BIN"  # a test's stand-in executable
READS = {"ls", "get", "read", "wait", "events", "schema", "templates"}
# Longest wait per verb, in seconds, when the caller names none. A caller on a prompt or hook path passes its own.
LIMITS = {"ls": 10, "get": 10, "read": 20, "machine": 15, "run": 60, "exec": 90, "wait": 200, "send": 90}
DEFAULT_LIMIT = 30


class Reply(NamedTuple):
    code: int                 # hc's exit code; -1 when hc never answered
    data: object              # the parsed JSON, or None when the output is not JSON
    text: str                 # stdout as printed
    kind: str = ""            # '' on success
    message: str = ""
    hint: str = ""
    unknown: bool = False     # a state-changing command whose answer was lost

    @property
    def ok(self) -> bool:
        return self.code == 0


def binary() -> str:
    return os.environ.get(BIN_ENV) or "hc"


def changes(args) -> bool:
    """True when the command changes something, so a lost answer leaves its outcome unknown."""
    if args[:1] == ("machine",):
        return args[1:2] != ("ls",)
    return bool(args) and args[0] not in READS


def argv(*args) -> list:
    return [binary(), *map(str, args)]


def _error(stderr: str) -> tuple:
    for line in reversed((stderr or "").strip().splitlines()):
        try:
            err = json.loads(line).get("error")
        except (ValueError, AttributeError):
            continue
        if isinstance(err, dict):
            return str(err.get("kind") or "failed"), str(err.get("message") or ""), str(err.get("hint") or "")
    last = (stderr or "").strip().splitlines()[-1:]
    return "failed", last[0][:300] if last else "", ""


def _execute(argv, run=None, **kw):
    """Transport only. The allocator calls this after its unchanged ruled-out-machine policy."""
    return (run or subprocess.run)(argv, **kw)


def run_process(argv, run=None, **kw):
    """Caller-compatible execution through the existing policy owner, with no retry or changed options."""
    import machine_allocator
    return machine_allocator.run_hc(argv, run=run, **kw)


def call(*args, timeout: Optional[float] = None, env=None, stdin: Optional[str] = None) -> Reply:
    """Run one bounded command through the existing ruled-out-machine gate; never retry an unknown outcome."""
    args = tuple(map(str, args))
    limit = timeout if timeout is not None else LIMITS.get(args[0] if args else "", DEFAULT_LIMIT)
    env = dict(os.environ if env is None else env)
    feed = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    try:
        p = run_process(argv(*args), capture_output=True, text=True, timeout=limit, env=env, **feed)
    except subprocess.TimeoutExpired:
        return Reply(-1, None, "", "timeout", f"no answer in {limit:g} s", unknown=changes(args))
    except OSError as e:
        return Reply(-1, None, "", "missing", f"{binary()}: {type(e).__name__}")
    try:
        data = json.loads(p.stdout)
    except ValueError:
        data = None
    if p.returncode == 0:
        return Reply(0, data, p.stdout)
    kind, message, hint = _error(p.stderr)
    return Reply(p.returncode, data, p.stdout, kind, message, hint)


# ---------------------------------------------------------------- the verbs this config uses
def _on(machine) -> tuple:
    return ("--on", machine) if machine else ()


def ls(label=None, all=False, on=None, **kw) -> Reply:  # noqa: A002 - Herdr's own option name
    args = ("ls", "--json", *(("--all",) if all else ()), *(("--label", label) if label else ()))
    return call("exec", *_on(on), "--", "hc", *args, **kw) if on else call(*args, **kw)


def terminals(**kw):
    """The terminals of ls(), or None when the list could not be read: an unread list is never an empty one."""
    r = ls(**kw)
    rows = r.data.get("terminals") if r.ok and isinstance(r.data, dict) else None
    return rows if isinstance(rows, list) else None


def get(terminal, **kw) -> Reply:
    return call("get", terminal, "--json", **kw)


def read(terminal, lines=None, **kw) -> Reply:
    return call("read", terminal, *(() if lines is None else ("--lines", lines)), "--json", **kw)


def send(terminal, text, *options, **kw) -> Reply:
    return call("send", *options, "--json", "--", terminal, text, **kw)


def keys(terminal, *names, **kw) -> Reply:
    return call("keys", terminal, *names, **kw)


def label(terminal, **kw) -> Reply:
    """label("t7", pairs={"role": "worker"}); an empty value clears the label."""
    pairs = kw.pop("pairs")
    return call("label", terminal, *(f"{k}={v}" for k, v in pairs.items()), **kw)


def kill(terminal, **kw) -> Reply:
    return call("kill", terminal, **kw)


def rm(terminal, **kw) -> Reply:
    return call("rm", terminal, **kw)


def run(command, *options, on=None, **kw) -> Reply:
    """Start a program in a new terminal and come back at once; data holds its address."""
    return call("run", "--bg", "--json", *_on(on), *options, "--", *command, **kw)


def exec_(command, on=None, limit=None, **kw) -> Reply:
    """Run a short command with no terminal. limit is Herdr's own bound; ours is a little longer, so Herdr answers."""
    limit = int(limit or 60)
    kw.setdefault("timeout", limit + 15)
    feed = ("-i",) if kw.get("stdin") is not None else ()
    return call("exec", *_on(on), "--timeout", limit, *feed, "--", *command, **kw)


def wait(terminal=None, children=None, output=None, limit=180, **kw) -> Reply:
    """Herdr's own bounded wait, in place of a loop around get or ls."""
    args = ("--children", children) if children else ()
    args += ("--output", output) if output else ()
    kw.setdefault("timeout", limit + 15)
    return call("wait", "--json", "--timeout", limit, *args, *((terminal,) if terminal else ()), **kw)


def machines(**kw):
    """Herdr's machine rows, or None when the list could not be read."""
    r = call("machine", "ls", "--json", **kw)
    rows = r.data.get("machines") if r.ok and isinstance(r.data, dict) else r.data if r.ok else None
    return rows if isinstance(rows, list) else None



def main(args) -> int:
    limit = None
    if args[:1] == ["--timeout"] and len(args) > 2:
        limit, args = float(args[1]), args[2:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if args else 2
    r = call(*args, timeout=limit, stdin=None if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read())
    sys.stdout.write(r.text)
    if not r.ok:
        print(json.dumps({"error": {"kind": r.kind, "message": r.message, "hint": r.hint, "unknown": r.unknown}}),
              file=sys.stderr)
    return {"timeout": 124, "missing": 127}.get(r.kind, r.code) if r.code == -1 else r.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
