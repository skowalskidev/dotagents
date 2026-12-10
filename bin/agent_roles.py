#!/usr/bin/env python3
"""Agent roles from contracts/agent_roles.json, the one source (who owns what, where an out-of-scope
message goes).

  agent_roles.py show            every role: space, owns, routes down, escalates to
  agent_roles.py route <role> <topic words...>
                                 which role owns a topic for a message typed in <role>'s space: prints
                                 "handle", "up <role>" or "down <role>"
  agent_roles.py find  <role>    the live role agent's address; exit 1 if none
  agent_roles.py start <role> [--cwd DIR] <brief...>
                                 start it TOP-LEVEL in its own tab of the space named for its role
  agent_roles.py repoint --from <old address> --to <new address> [--dry-run]
                                 an orchestrator handover: tell every live agent the old terminal launched to
                                 report to the new one (Herdr cannot re-parent a live terminal); exit 1 if a
                                 send failed
  agent_roles.py send  <role> [--cwd DIR] <message...>
                                 send to the live one, or start one with the message as its brief; then
                                 show its space. Exit 3, typing nothing, when it is blocked on a dialog.

A role agent has no parent and a pane in its role's space: the Agents mod puts such an agent in the Team
section and nests the workers it starts with `hc run`. `hc run` cannot make one (it parents the new terminal
to the caller), so every role launch goes through start/send; hooks/headless-agent-guard.py refuses the
other forms. `--argv '<json list>'` replaces the agent command (default bin/claude-launch.py) for a test.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROLES_FILE = Path(__file__).resolve().parent.parent / "contracts" / "agent_roles.json"


def load(path=ROLES_FILE):
    data = json.loads(Path(path).read_text())
    return {r["role"]: r for r in data["roles"]}


def route(roles, role, topic):
    """'handle' when role owns topic, 'down <r>' when it routes topic to a child role, else 'up <target>'."""
    topic = topic.lower()
    me = roles[role]
    for key, target in me.get("routes_down", {}).items():
        if key.lower() in topic:
            return f"down {target}"
    if role == "orchestrator":
        return "handle"
    if any(word in topic for own in me["owns"] for word in _keywords(own)):
        return "handle"
    return f"up {me['escalates_to']}"


def _keywords(text):
    return [w for w in text.lower().replace(",", " ").replace(":", " ").split() if len(w) > 4] or [text.lower()]


SHELLS = {"zsh", "bash", "sh", "fish", "dash", None, ""}


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def _terminals(*label):
    p = _run(["hc", "ls", "--json", *(["--label", label[0]] if label else [])])
    if p.returncode:
        raise SystemExit(f"agent_roles: hc ls failed: {p.stderr.strip()}")
    return json.loads(p.stdout)["terminals"]


def _spaces():
    p = _run(["herdr-app", "ls"])
    return json.loads(p.stdout or "{}").get("spaces", []) if p.returncode == 0 else []


def _herdr(command, args):
    p = _run(["herdr-app", "do", command, json.dumps(args)])
    if p.returncode:
        raise SystemExit(f"agent_roles: herdr-app do {command} failed: {(p.stderr or p.stdout).strip()}")


def is_role_agent(t, role, space):
    """A live agent (not a shell) on this machine labelled with the role, named for it, or parentless in its space."""
    if t.get("state") != "live" or "/" in str(t.get("address", "")):
        return False
    if (t.get("labels") or {}).get("role") == role:  # set by start, before the agent reports what it is
        return True
    if t.get("agent") in SHELLS:
        return False
    return t.get("name") == role or (not t.get("parent") and str(t.get("where") or "").split(" / ")[0] == space)


def find(roles, role, terminals=None):
    space = roles[role]["space"]
    if terminals is None:  # `hc ls --json` omits labels: ask for the labelled one first, then the rest
        labelled = [dict(t, labels={"role": role}) for t in _terminals(f"role={role}")]
        terminals = labelled + _terminals()
    found = [t for t in terminals if is_role_agent(t, role, space)]
    return found[0] if found else None


def repoint_targets(old, terminals):
    """Live agents (not shells) whose Herdr parent is `old`: the workers whose reports still go to it."""
    return [t for t in terminals if t.get("parent") == old and t.get("state") == "live"
            and t.get("agent") not in SHELLS]


def repoint(old, new, terminals=None, send=None):
    """Tell each live child of `old` to report to `new`. Workers report to their parent with hc send, and Herdr
    has no command that re-parents a live terminal, so a successor orchestrator never hears from the old one's
    workers until each is told (2026-12-11: remote workers kept reporting to the Claude orchestrator after the
    Codex one took over). Returns [(address, ok)]."""
    terminals = _terminals() if terminals is None else terminals
    send = send or (lambda addr, text: _run(["hc", "send", addr, text]).returncode == 0)
    text = (f"ORCHESTRATOR CHANGED: {old} handed over to {new}. Send every report, READY, BLOCKED and DONE line "
            f"from now on with `hc send {new} \"...\"`, not to {old}. Reply `hc send {new} \"ack repoint\"` now.")
    return [(t["address"], bool(send(t["address"], text))) for t in repoint_targets(old, terminals)]


def _select(space_name):
    home = next((s for s in _spaces() if s.get("name") == space_name and not s.get("machine")), None)
    if home:
        _herdr("space.select", {"id": home["id"]})


def start(roles, role, cwd, brief, argv=None):
    row = roles[role]
    space = row["space"]
    if not space:
        raise SystemExit(f"agent_roles: role {role!r} has no space, so it is a worker: use worker_launch.py")
    argv = argv or [str(ROLES_FILE.parent.parent / "bin" / "claude-launch.py")]
    task = (f"/sk:{row['skill']} " if row.get("skill") else "") + brief
    before = {t["address"] for t in _terminals()}
    home = next((s for s in _spaces() if s.get("name") == space and not s.get("machine")), None)
    common = {"folder": str(Path(cwd).resolve()), "argv": argv, "task": task, "focus": False}
    if home:  # the role's space exists (an earlier session's shell, say): the agent gets its own tab there
        _herdr("tab.new", {"name": space, "space": home["id"], **common})
    else:
        _herdr("space.new", {"name": space, "tab": space, **common})
    for _ in range(40):
        new = [t for t in _terminals() if t["address"] not in before and t.get("state") == "live"
               and "/" not in str(t["address"])]
        if new:
            _run(["hc", "label", new[0]["address"], f"role={role}"])
            return new[0]["address"]
        time.sleep(0.25)
    raise SystemExit(f"agent_roles: started {role} but no new terminal appeared in 10 s; read `herdr-app ls`")


def _state(t):
    s = t.get("status")
    return s if isinstance(s, str) else (s or {}).get("state")


def send(roles, role, cwd, message, argv=None):
    """(exit code, line): the address it reached, or the blocked notice."""
    t = find(roles, role)
    if not t:
        address = start(roles, role, cwd, message, argv)
    elif _state(t) == "blocked":
        return 3, (f"BLOCKED: {role} ({t['address']}) waits on a dialog. Tell Simon its text (hc read "
                   f"{t['address']}) and `hc attach {t['address']}`; nothing was typed into it.")
    else:
        p = _run(["hc", "send", t["address"], message])
        if p.returncode:
            raise SystemExit(f"agent_roles: hc send {t['address']} failed: {p.stderr.strip()}")
        address = t["address"]
    _select(roles[role]["space"])
    return 0, address


def _opts(args):
    cwd, argv, rest = os.getcwd(), None, []
    it = iter(args)
    for a in it:
        if a == "--cwd":
            cwd = next(it)
        elif a == "--argv":
            argv = json.loads(next(it))
        else:
            rest.append(a)
    return cwd, argv, " ".join(rest)


def main(argv):
    roles = load()
    if argv[:1] == ["route"] and len(argv) >= 3:
        print(route(roles, argv[1], " ".join(argv[2:])))
        return 0
    if argv[:1] in (["find"], ["start"], ["send"]) and len(argv) >= 2:
        action, role = argv[0], argv[1]
        if role not in roles:
            print(f"agent_roles: no role {role!r}", file=sys.stderr)
            return 2
        if action == "find":
            t = find(roles, role)
            if t:
                print(t["address"])
            return 0 if t else 1
        cwd, agent_argv, text = _opts(argv[2:])
        if not text:
            print(f"agent_roles: {action} needs a brief or message", file=sys.stderr)
            return 2
        if action == "start":
            print(start(roles, role, cwd, text, agent_argv))
            return 0
        code, line = send(roles, role, cwd, text, agent_argv)
        print(line)
        return code
    if argv[:1] == ["repoint"]:
        opts = dict(zip(argv[1::2], argv[2::2]))
        if not opts.get("--from") or not opts.get("--to"):
            print("agent_roles: repoint needs --from <old address> --to <new address>", file=sys.stderr)
            return 2
        if "--dry-run" in argv:
            for t in repoint_targets(opts["--from"], _terminals()):
                print(f"would repoint {t['address']} ({t.get('name') or t.get('agent')})")
            return 0
        results = repoint(opts["--from"], opts["--to"])
        for addr, ok in results:
            print(f"{'repointed' if ok else 'FAILED'} {addr} -> {opts['--to']}")
        print(f"{len(results)} live worker(s) of {opts['--from']} told to report to {opts['--to']}")
        return 0 if all(ok for _, ok in results) else 1
    for name, r in roles.items():
        print(f"{name}: space={r['space']} owns={'; '.join(r['owns'])} down={r['routes_down'] or '-'} "
              f"up={r['escalates_to'] or '-'} talks_to_simon={r['talks_to_simon']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
