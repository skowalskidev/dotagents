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

hooks/merge-record-guard.py asks `early` before every command: main joined into an open pull request, or its CI started, without
Simon's logged merge word for it, is told to the agent at once and leaves one row `early-refresh`. It never refuses. A repair he
asked for on that pull request stays free, and a pull request nobody can read here says nothing.
WHY: until 27 Dec 2026 no program called this file, so on 26 Dec main went into a finished pull request and nobody noticed.

Rules: references/git-pr-deploy.md § Refresh a PR branch only for a reason, § CI runs once, at merge prep.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

MAIN = re.compile(r"(?:(?:refs/)?(?:remotes/|heads/)?(?:origin|upstream)/|refs/heads/)?(?:main|master)")
REPAIR = re.compile(r"\b(?:fix|repair|conflict|resolve|red|fail|ci)", re.I)
GIT_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
CHECKS = re.compile(r"\b(?:tests?|ci|checks?|lint|typecheck|e2e)\b", re.I)  # a deploy or a report started by hand is no CI
ASK_LIMIT = 4  # seconds for the one question to GitHub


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


def started(words: list, cwd: str | None) -> dict | None:
    """{what, pr, branch, repo, cwd} when this one command joins main into a branch or starts the CI of a pull request, else None.
    `cwd` None is another machine, whose folder cannot be read here."""
    base = os.path.basename(words[0]) if words else ""
    found = {"what": "", "pr": "", "branch": "", "repo": "", "cwd": cwd}
    if base == "git":
        i = 1
        while i < len(words) and words[i].startswith("-"):
            if words[i] == "-C" and i + 1 < len(words) and cwd is not None:
                found["cwd"] = cwd = os.path.normpath(os.path.join(cwd, os.path.expanduser(words[i + 1])))
            i += 2 if words[i] in GIT_VALUE else 1
        rest = words[i + 1:]
        joins = words[i:i + 1] == ["merge"] or words[i:i + 1] == ["pull"] and len([w for w in rest if not w.startswith("-")]) > 1
        if joins and cwd is not None and any(MAIN.fullmatch(w) for w in rest) and not {"--abort", "--continue", "--quit"} & set(rest):
            return {**found, "what": "main joined in"}
        return None
    if base != "gh":
        return None
    plain, i = [], 1
    while i < len(words):
        name, eq, value = words[i].partition("=")
        if name in ("-R", "--repo", "--ref", "-r"):
            if not eq:
                i += 1
                value = words[i] if i < len(words) else ""
            found["repo" if name in ("-R", "--repo") else "branch"] = value.removeprefix("https://").removeprefix("github.com/")
        elif not words[i].startswith("-"):
            plain.append(words[i])
        i += 1
    address = next((re.search(r"(?:^|/)repos/([^/]+/[^/]+)/pulls/(\d+)/update-branch/?$", w) for w in plain if w.endswith("update-branch")), None)
    if plain[:1] == ["api"] and address:
        return {**found, "what": "main joined in", "repo": "" if "{" in address[1] else address[1], "pr": address[2]}
    if plain[:2] == ["workflow", "run"] and found["branch"] and CHECKS.search(" ".join(plain[2:3])):
        return {**found, "what": "CI started"}
    if plain[:2] not in (["pr", "ready"], ["pr", "update-branch"]) or "--undo" in words:
        return None
    named = plain[2] if len(plain) > 2 else ""
    number = re.search(r"(?:/pull/|^#?)(\d+)/?$", named)
    return {**found, "what": "CI started" if plain[1] == "ready" else "main joined in",
            "pr": number[1] if number else "", "branch": "" if number else named}


def pull_request(one: dict) -> dict:
    """{number, repo, head} of the open pull request the command is about, {} for none or one that cannot be read."""
    where, name = one["cwd"] or None, one["pr"] or one["branch"]
    if not name and where:
        name = git(where, "branch", "--show-current", check=False).stdout.strip()
    if not name or MAIN.fullmatch(name) or name.startswith("config-update/") or re.search(r"[$`\x00]", name) or not (where or one["repo"]):
        return {}
    got = subprocess.run(["gh", "pr", "view", name, *(["-R", one["repo"]] if one["repo"] else []), "--json", "number,state,url,headRefOid"],
                         cwd=where, capture_output=True, text=True, timeout=ASK_LIMIT)
    row = json.loads(got.stdout) if got.returncode == 0 else {}
    slug = re.search(r"github\.com/([^/]+/[^/]+)/pull/", str(row.get("url")))
    return {"number": str(row["number"]), "repo": slug[1], "head": row.get("headRefOid")} if slug and row.get("state") == "OPEN" else {}


def his_word(root: Path, pr: dict) -> str:
    """What of his carries it: `merge` for his logged merge word on this pull request or its class, `repair` for an open ask of his that names it
    and a repair, "" for neither."""
    import decision_ledger
    import obligations
    import typed_messages
    if decision_ledger.merge_orders(root, pr["repo"], pr["number"], pr["head"]) or decision_ledger.class_order_for(root, pr["number"], None, pr["repo"], pr["head"]):
        return "merge"
    for row in obligations.store_state(root)[0].values():
        said = f"{row.get('item') or ''} {row.get('part') or ''}"
        if str(row.get("id", "")).startswith(("ask-", "work-ask-")) and REPAIR.search(said) and typed_messages.names_pr(said, pr["number"]):
            return "repair"
    return ""


def early(one: dict) -> str:
    """The one line for the agent, "" when his word carries the command or nothing can be read. Side work: it never raises."""
    try:
        began = time.monotonic()
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import decision_ledger
        import orchestrator_log
        if one["what"] == "CI started" and one["cwd"] and not git(one["cwd"], "ls-files", ":/.github/workflows", check=False).stdout.strip():
            return ""  # a repository without CI starts none
        pr = pull_request(one)
        if not pr or his_word(decision_ledger.root_of(one["cwd"] or os.getcwd()), pr):
            return ""
        orchestrator_log.signal("early-refresh", what=one["what"], seconds=round(time.monotonic() - began, 2), sid=os.environ.get("CLAUDE_CODE_SESSION_ID", "")[:36])
        return (f"Too early: {one['what']} on #{pr['number']}, and Simon's merge word for it is not logged. Leave the branch as it is: main goes in "
                "and CI starts once, at merge prep after his word. Only a repair he asked for on it goes on "
                "(references/git-pr-deploy.md § CI runs once, at merge prep).")
    except Exception:  # noqa: BLE001
        return ""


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
        print("Merge main once at final merge prep, or integrate a required stack dependency; the merge queue tests the "
              "real merge (references/git-pr-deploy.md § Refresh a PR branch only for a reason).")
    return 1 if failed else 0


def check(args: argparse.Namespace) -> int:
    if MAIN.fullmatch(args.source) and (said := early({"what": "main joined in", "pr": "", "branch": "", "repo": "", "cwd": os.path.abspath(args.repo)})):
        print(f"REFUSE: {said}")
        return 1
    if not merges_clean(args.repo, args.into, args.source):
        print(f"ok: {args.source} conflicts with {args.into}; the churn count excludes conflicts; defer main until final merge prep")
        return 0
    if args.ci != "green":
        print("ok: CI is red; the churn count is advisory. Defer main until final merge prep")
        return 0
    done = [r for r in refresh_merges(args.repo, args.into, dt.date.today()) if r[2]]
    if len(done) >= args.max:
        print(f"REFUSE: {args.into} already has {len(done)} clean refresh merges today and {args.source} "
              f"merges clean. Skip it: the merge queue tests the real merge; merge once at merge prep.")
        return 1
    print(f"ok: churn count {len(done) + 1} of {args.max} today; defer main until final merge prep")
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
