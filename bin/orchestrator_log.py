#!/usr/bin/env python3
"""What the orchestrator measures so placement tunes itself (/sk:meta-orchestrator-all-sessions-and-machines).

  orchestrator_log.py snapshot            read `herdr-app ls` once; one row per agent terminal (machine, space, status)
  orchestrator_log.py wait --machine M --space S --seconds N --reason "<why>"
                                          a task that waited for placement or a lease before it ran
  orchestrator_log.py summary [--hours 24]
                                          per machine: share of agent terminals working vs idle, waits and their median

Event-driven: the orchestrator runs `snapshot` on each status answer and each dispatch; no daemon. Rows go to the
untracked state/orchestrator-log.jsonl (they carry space names). The end-of-session learning reads `summary`:
a machine whose agents sit idle while another machine's tasks wait is a placement defect to repair.
"""
import argparse
import datetime as dt
import json
import os
import statistics
import subprocess
import sys

LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "state", "orchestrator-log.jsonl")
AGENT_APPS = ("claude-code", "codex")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _append(rows: list, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def terminals(ls: dict) -> list:
    """(machine, space, status) for every agent terminal in a `herdr-app ls` answer; a space with no machine
    is local."""
    out = []
    for space in (ls or {}).get("spaces", []) or []:
        machine = space.get("machine") or "local"
        for tab in space.get("tabs", []) or []:
            for term in tab.get("terminals", []) or []:
                if term.get("app") in AGENT_APPS:
                    out.append((machine, str(space.get("name") or space.get("id") or "?"), str(term.get("status") or "unknown")))
    return out


def snapshot(path: str = LOG, ls: dict = None) -> list:
    if ls is None:
        p = subprocess.run(["herdr-app", "ls"], capture_output=True, text=True, timeout=20)
        if p.returncode:
            raise SystemExit("herdr-app ls failed; nothing recorded")
        ls = json.loads(p.stdout)
    at = _now()
    rows = [{"t": "snap", "at": at, "machine": m, "space": s, "status": st} for m, s, st in terminals(ls)]
    _append(rows, path)
    return rows


def wait(machine: str, space: str, seconds: float, reason: str, path: str = LOG) -> dict:
    if seconds < 0 or not reason.strip():
        raise SystemExit("a wait needs seconds >= 0 and a reason")
    row = {"t": "wait", "at": _now(), "machine": machine, "space": space, "seconds": round(seconds, 1), "reason": reason}
    _append([row], path)
    return row


def summary(hours: float, path: str = LOG) -> dict:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    per = {}
    if os.path.exists(path):
        with open(path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("at", "") < cutoff:
                    continue
                m = per.setdefault(r.get("machine", "?"), {"working": 0, "idle": 0, "other": 0, "waits": []})
                if r.get("t") == "snap":
                    key = r.get("status") if r.get("status") in ("working", "idle") else "other"
                    m[key] += 1
                elif r.get("t") == "wait":
                    m["waits"].append(float(r.get("seconds", 0)))
    out = {}
    for machine, m in sorted(per.items()):
        seen = m["working"] + m["idle"] + m["other"]
        out[machine] = {"samples": seen, "working_share": round(m["working"] / seen, 2) if seen else None,
                        "idle_share": round(m["idle"] / seen, 2) if seen else None, "waits": len(m["waits"]),
                        "median_wait_s": statistics.median(m["waits"]) if m["waits"] else None}
    return out


def main(argv: list) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot")
    w = sub.add_parser("wait")
    w.add_argument("--machine", required=True)
    w.add_argument("--space", required=True)
    w.add_argument("--seconds", type=float, required=True)
    w.add_argument("--reason", required=True)
    s = sub.add_parser("summary")
    s.add_argument("--hours", type=float, default=24)
    a = ap.parse_args(argv)
    if a.cmd == "snapshot":
        rows = snapshot()
        print(f"recorded {len(rows)} agent terminals")
    elif a.cmd == "wait":
        print(json.dumps(wait(a.machine, a.space, a.seconds, a.reason)))
    else:
        for machine, m in summary(a.hours).items():
            print(f"{machine}: {m['samples']} samples, working {m['working_share']}, idle {m['idle_share']}, "
                  f"{m['waits']} waits, median {m['median_wait_s']} s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
