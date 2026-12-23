#!/usr/bin/env python3
"""agent_door.py: the one check on who may write to whom (contracts/agent_roles.json `messages`).

MISSION: work reaches the agent that owns it, orders come from one boss only, and nothing about the config or about the
work crosses over by a side way.

  agent_door.py check <terminal> [--from <terminal>]   may this terminal write to that one, and if not, to whom
  agent_door.py report [--days 1] [--fleet]            messages per kind and each one refuse turns or would turn away

bin/agent_roles.py send asks it before it types; bin/worker_liveness.py's hook asks it for each raw `hc send`. In mode
`count` it only writes down what `refuse` would do. A refused text is kept and its path named, with the right address.
It judges only what it knows: with either side unknown the message goes and is counted as unknown.

Results, handovers and state may go between colleagues. Orders and merge words come from the parent alone; that a
colleague's order binds nobody is the ledger's rule (only Simon's typed words count), not something read from a text.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
ROLES = HERE.parent / "contracts" / "agent_roles.json"
LEADS = ("orchestrator", "reviewer", "sub-orchestrator")
SHELLS = {"zsh", "bash", "sh", "fish", "dash", "", None}
CLIMB = 6  # parents looked at to find the role agent a worker belongs to


def state_dir() -> Path:
    return Path(os.environ.get("AGENT_DOOR_STATE") or Path.home() / ".agents" / "state" / "agent-door")


def table() -> dict:
    return json.loads(ROLES.read_text())["messages"]


def _get(address):
    from worker_liveness import hc_json
    return hc_json(["get", address], timeout=2)


def who(address, get=_get):
    """{address, role, scope, parent, profile} of a live agent; {} when this machine cannot tell."""
    t = get(address) if address else {}
    labels = t.get("labels") or {}
    if not t.get("address"):
        return {}
    me = {"address": t["address"], "parent": t.get("parent") or "", "scope": labels.get("scope") or "",
          "profile": labels.get("profile") or "", "role": labels.get("role") or ""}
    if me["role"] in LEADS:
        me["scope"] = me["scope"] or "project"
        return me
    if not me["parent"]:  # a chat Simon opened leads its own work; a worker whose parent ended is not judged
        state = t.get("status") if isinstance(t.get("status"), dict) else {}
        if labels.get("launch_id") or (t.get("agent") or state.get("app")) in SHELLS:
            return {}
        return dict(me, role="orchestrator", scope=me["scope"] or "project")
    me["role"], above = "worker", me["parent"]
    for _ in range(CLIMB):
        if me["scope"]:
            break
        up = get(above)
        me["scope"] = (up.get("labels") or {}).get("scope") or ""
        if (up.get("labels") or {}).get("role") in LEADS or not up.get("parent"):
            break
        above = up["parent"]
    me["scope"] = me["scope"] or "project"
    return me


def name(agent) -> str:
    return ("config " if agent["scope"] == "config" else "") + agent["role"]


def _tail(address) -> str:
    return str(address).rsplit("/", 1)[-1]


def verdict(me, to, rules=None):
    """('ok' | 'refuse' | 'unknown', who the message is for instead)."""
    if not me or not to:
        return "unknown", ""
    allowed = (rules or table())["may_write_to"].get(name(me), [])
    kinds = {name(to)} if to["role"] in LEADS else set()
    if _tail(to["parent"]) == _tail(me["address"]):
        kinds.add("own worker")
    if me["parent"] and _tail(to["address"]) == _tail(me["parent"]):
        kinds.add("parent")
    if to["role"] == "worker" and me["parent"] and _tail(to["parent"]) == _tail(me["parent"]) and to["scope"] == me["scope"]:
        kinds.add("colleague")
    if to["role"] == "worker" and to["scope"] == "project" and to["profile"] == me["profile"]:
        kinds.add("worker under review")
    if kinds & set(allowed) and not (me["role"] == "worker" and to["role"] == "reviewer" and to["profile"] != me["profile"]):
        return "ok", ""
    if me["role"] == "worker":
        return "refuse", f"your parent, {me['parent']}"
    if to["scope"] == "config":
        return "refuse", "the config Sub-orchestrator: agent_roles.py send sub-orchestrator --scope config \"<message>\""
    if to["role"] == "worker":
        return "refuse", f"the one it works for, {to['parent']}"
    return "refuse", f"the {'Orchestrator' if me['role'] == 'reviewer' else 'Reviewer'} of your own profile"


def check(address, text, sender=None, get=_get, now=None):
    """'' when the message may go, else the refusal. Every message is counted; one turned away is kept."""
    rules, sender = table(), sender or os.environ.get("HC_TERMINAL_ID", "")
    me, to = who(sender, get) if sender else {}, who(address, get)
    said, owner = verdict(me, to, rules)
    row = {"at": round(now or time.time()), "from": sender, "to": address, "sender": name(me) if me else "",
           "recipient": name(to) if to else "", "verdict": said, "mode": rules["mode"]}
    if said == "refuse":
        row.update(owner=owner, text=text)
    kept = _keep(row)
    if said != "refuse" or rules["mode"] != "refuse":
        return ""
    return (f"NOT SENT: a {name(me)} does not write to {address} ({name(to)}). This is for {owner}. "
            + (f"Your text is kept in {kept}; send it there." if kept else "Your text was not kept: send it there from here."))


def _keep(row) -> str:
    """One line per message in a log only this account reads; a refused text also gets a file of its own."""
    folder = state_dir()
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = ""
        if row["verdict"] == "refuse" and row["mode"] == "refuse":
            path = str(folder / f"{row['at']}-{uuid.uuid4().hex[:8]}.txt")
            with open(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "w", encoding="utf-8") as out:
                out.write(row["text"])
        with open(os.open(folder / "messages.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as out:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
        return path
    except OSError:
        return ""


def rows(days, now=None) -> list:
    since, out = (now or time.time()) - days * 86400, []
    try:
        for line in (state_dir() / "messages.jsonl").read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row["at"] >= since:
                out.append(row)
    except (OSError, ValueError, KeyError):
        pass
    return out


def _elsewhere(days) -> tuple:
    """The same rows from every other machine in use, and the machines that did not answer."""
    from agent_sends import _remotes
    out, silent = [], []
    for machine in _remotes():
        try:
            done = subprocess.run(["hc", "exec", "--on", machine, "--timeout", "20", "bash", "-lc",
                                   f"python3 ~/.agents/bin/agent_door.py report --days {days:g} --json"],
                                  capture_output=True, text=True, timeout=30)
            out += [dict(row, machine=machine) for row in json.loads(done.stdout)]
        except (OSError, ValueError, subprocess.TimeoutExpired):
            silent.append(machine)
    return out, silent


def report(days, fleet=False) -> str:
    got, silent = rows(days), []
    if fleet:
        more, silent = _elsewhere(days)
        got += more
    lines = [f"{sum(r['verdict'] == v for r in got)} {v}" for v in ("ok", "refuse", "unknown")]
    lines += [f"NO ANSWER from {m}: its messages are not in these numbers" for m in silent]
    pairs = Counter((r["sender"] or "?", r["recipient"] or "?") for r in got if r["verdict"] == "refuse")
    lines += [f"  {n} {a} -> {b}" for (a, b), n in pairs.most_common()]
    lines += [f"  {time.strftime('%d %b %H:%M', time.localtime(r['at']))} {r['from']} -> {r['to']}, belongs to {r['owner']}: "
              + re.sub(r"\s+", " ", r["text"])[:160] for r in got if r["verdict"] == "refuse"]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("terminal")
    c.add_argument("--from", dest="sender", default=os.environ.get("HC_TERMINAL_ID", ""))
    r = sub.add_parser("report")
    r.add_argument("--days", type=float, default=1)
    r.add_argument("--fleet", action="store_true")
    r.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "check":
        said, owner = verdict(who(a.sender), who(a.terminal))
        print(said + (f": it is for {owner}" if owner else ""))
        return 1 if said == "refuse" else 0
    print(json.dumps(rows(a.days)) if a.json else report(a.days, a.fleet))
    return 0


if __name__ == "__main__":
    sys.exit(main())
