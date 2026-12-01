#!/usr/bin/env python3
"""The verdict ledger behind /sk:ship-finish-line-merge-or-close: each MERGE, CLOSE or FLAG it gives, then the
PR's later outcome, so the end-of-session learning can tune the skill's bar from evidence.

  finish_line_ledger.py record --repo <owner/name> --pr <N> --verdict MERGE|CLOSE|FLAG --head <sha> --reason "<one line>"
  finish_line_ledger.py outcomes [--days 30]     # one line per verdict: its outcome and whether it held

A verdict is WRONG when a MERGE was later reverted or its PR is still open, a CLOSE was reopened or merged, or a
FLAG was merged unchanged at the flagged head (the bar was too cautious). Records live in the untracked
state/finish-line-verdicts.jsonl, never in the public repo: they carry repository names.
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys

LEDGER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "state", "finish-line-verdicts.jsonl")
VERDICTS = ("MERGE", "CLOSE", "FLAG")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read(path: str = LEDGER) -> list:
    if not os.path.exists(path):
        return []
    rows = []
    with open(path) as fh:
        for line in fh:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def record(repo: str, pr: str, verdict: str, head: str, reason: str, path: str = LEDGER) -> dict:
    verdict = verdict.upper()
    if verdict not in VERDICTS:
        raise SystemExit(f"verdict must be one of {', '.join(VERDICTS)}")
    if not reason.strip():
        raise SystemExit("a verdict needs its one-line reason")
    row = {"at": _now(), "repo": repo, "pr": str(pr).lstrip("#"), "verdict": verdict, "head": head, "reason": reason}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as fh:
        fh.write(json.dumps(row) + "\n")
    return row


def classify(row: dict, facts: dict) -> tuple:
    """(outcome, held) for one verdict. facts: {state: OPEN|CLOSED|MERGED, head: sha, reverted: bool}; held is
    True, False or None (not decided yet)."""
    state, verdict = facts.get("state", ""), row.get("verdict")
    if not state:
        return "unknown: the PR could not be read", None
    if verdict == "MERGE":
        if facts.get("reverted"):
            return "reverted after merge", False
        return ("merged, no revert", True) if state == "MERGED" else (f"still {state.lower()} after a MERGE", False)
    if verdict == "CLOSE":
        return ("stayed closed", True) if state == "CLOSED" else (f"{state.lower()} again after a CLOSE", False)
    if state == "MERGED" and facts.get("head") and facts.get("head") == row.get("head"):
        return "merged unchanged after a FLAG: the bar was too cautious", False
    if state == "OPEN":
        return "still open, awaiting Simon", None
    return f"{state.lower()} after changes: the FLAG was warranted", True


def gh_facts(repo: str, pr: str) -> dict:
    try:
        view = subprocess.run(["gh", "pr", "view", pr, "-R", repo, "--json", "state,headRefOid"],
                              capture_output=True, text=True, timeout=20)
        info = json.loads(view.stdout) if view.returncode == 0 else {}
        found = subprocess.run(["gh", "pr", "list", "-R", repo, "--state", "all", "--search",
                                f"Revert in:title {repo}#{pr} in:body", "--json", "number"],
                               capture_output=True, text=True, timeout=20)
        reverted = bool(json.loads(found.stdout or "[]")) if found.returncode == 0 else False
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return {"state": info.get("state", ""), "head": str(info.get("headRefOid", "")).lower(), "reverted": reverted}


def outcomes(days: int, path: str = LEDGER, facts_for=gh_facts) -> int:
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [r for r in read(path) if r.get("at", "") >= cutoff]
    if not rows:
        print(f"no finish-line verdicts in the last {days} days")
        return 0
    wrong = 0
    for r in rows:
        outcome, held = classify(r, facts_for(r["repo"], r["pr"]))
        wrong += held is False
        mark = {True: "held", False: "WRONG", None: "open"}[held]
        print(f"{mark:5} {r['verdict']:5} {r['repo']}#{r['pr']} {r['at'][:10]}: {outcome} (reason: {r['reason']})")
    print(f"{wrong} of {len(rows)} verdicts wrong")
    return 0


def main(argv: list) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--repo", required=True)
    rec.add_argument("--pr", required=True)
    rec.add_argument("--verdict", required=True)
    rec.add_argument("--head", default="")
    rec.add_argument("--reason", required=True)
    out = sub.add_parser("outcomes")
    out.add_argument("--days", type=int, default=30)
    a = ap.parse_args(argv)
    if a.cmd == "record":
        print(json.dumps(record(a.repo, a.pr, a.verdict, a.head.lower(), a.reason)))
        return 0
    return outcomes(a.days)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
