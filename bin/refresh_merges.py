#!/usr/bin/env python3
"""Count refresh merges on a PR branch, so a branch is not re-merged each time its base moves.

A refresh merge is a first-parent merge commit on a PR branch whose two parents merge with no
conflict: it brought in main or a parent branch only because that branch moved. A merge whose
parents conflict was needed and is never counted. The merge queue tests the real merge result
(GitHub docs, "Managing a merge queue"), so a clean refresh merge buys nothing but a new head.

    refresh_merges.py audit [--repo DIR] [--day YYYY-MM-DD] [--max 2] [--ci green|red] BRANCH...
        exit 1 when a branch with green CI has more than --max clean refresh merges that day.
    refresh_merges.py check [--repo DIR] [--into HEAD] [--max 2] [--ci green|red] SOURCE
        run before `git merge SOURCE`: exit 1 when this merge would be clean and the branch already
        holds --max clean refresh merges today. A conflicting merge, or red CI, always passes.

Rules: references/git-pr-deploy.md § Refresh a PR branch only for a reason, § CI runs on the finished build.
"""
from __future__ import annotations

import argparse
import datetime as dt
import subprocess
import sys

WHEN = "main goes in when the build is finished and once more after his merge word, not to keep it fresh"


def git(repo: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=check)


def merges_clean(repo: str, ours: str, theirs: str) -> bool:
    """True when merging theirs into ours has no conflict (git merge-tree writes nothing)."""
    return git(repo, "merge-tree", "--write-tree", "--name-only", ours, theirs, check=False).returncode == 0


def refresh_merges(repo: str, branch: str, day: dt.date) -> list[tuple[str, str, bool]]:
    """First-parent merges on branch committed on day (local time): (sha, subject, clean)."""
    start = f"{day.isoformat()}T00:00:00"
    end = f"{(day + dt.timedelta(days=1)).isoformat()}T00:00:00"
    out = git(repo, "log", "--first-parent", "--merges", f"--since={start}", f"--until={end}",
              "--format=%H %P%x09%s", branch).stdout
    rows = []
    for line in filter(None, out.splitlines()):
        shas, subject = line.split("\t", 1)
        sha, *parents = shas.split()
        clean = len(parents) == 2 and merges_clean(repo, parents[0], parents[1])
        rows.append((sha, subject, clean))
    return rows


def audit(args: argparse.Namespace) -> int:
    if not args.branch:
        print("audit: no branch given", file=sys.stderr)
        return 2
    day = dt.date.fromisoformat(args.day) if args.day else dt.date.today()
    failed = False
    for branch in args.branch:
        rows = refresh_merges(args.repo, branch, day)
        clean = [r for r in rows if r[2]]
        over = args.ci == "green" and len(clean) > args.max
        failed |= over
        verdict = "FAIL" if over else "ok"
        print(f"{verdict} {branch}: {len(clean)} clean refresh merges on {day} "
              f"({len(rows) - len(clean)} conflict merges, limit {args.max}, CI {args.ci})")
        if over:
            for sha, subject, _ in clean:
                print(f"  {sha[:9]} {subject}")
    if failed:
        print("Merge main into the finished build and after his merge word, or integrate a required stack dependency; the merge queue tests the "
              "real merge (references/git-pr-deploy.md § Refresh a PR branch only for a reason).")
    return 1 if failed else 0


def check(args: argparse.Namespace) -> int:
    if not merges_clean(args.repo, args.into, args.source):
        print(f"ok: {args.source} conflicts with {args.into}; the churn count excludes conflicts; {WHEN}")
        return 0
    if args.ci != "green":
        print(f"ok: CI is red; the churn count is advisory; {WHEN}")
        return 0
    done = [r for r in refresh_merges(args.repo, args.into, dt.date.today()) if r[2]]
    if len(done) >= args.max:
        print(f"REFUSE: {args.into} already has {len(done)} clean refresh merges today and {args.source} "
              f"merges clean. Skip it: the merge queue tests the real merge; {WHEN}.")
        return 1
    print(f"ok: churn count {len(done) + 1} of {args.max} today; {WHEN}")
    return 0


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("audit")
    a.add_argument("branch", nargs="*")
    a.add_argument("--day")
    c = sub.add_parser("check")
    c.add_argument("source")
    c.add_argument("--into", default="HEAD")
    for s in (a, c):
        s.add_argument("--repo", default=".")
        s.add_argument("--max", type=int, default=2)
        s.add_argument("--ci", choices=("green", "red"), default="green")
    args = p.parse_args(argv)
    return audit(args) if args.cmd == "audit" else check(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
