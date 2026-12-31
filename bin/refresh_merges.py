#!/usr/bin/env python3
"""Say before a merge whether a PR branch may take it: the default branch goes in after Simon's merge word, never because it moved.
Also count refresh merges, so a branch is not re-merged each time a parent branch moves.

A refresh merge is a first-parent merge commit on a PR branch whose two parents merge with no
conflict: it brought in main or a parent branch only because that branch moved. A merge whose
parents conflict was needed and is never counted. The merge queue tests the real merge result
(GitHub docs, "Managing a merge queue"), so a clean refresh merge buys nothing but a new head.

    refresh_merges.py audit [--repo DIR] [--day YYYY-MM-DD] [--max 2] [--ci green|red] BRANCH...
        exit 1 when a branch with green CI has more than --max clean refresh merges that day.
    refresh_merges.py check [--repo DIR] [--into HEAD] [--pr N] [--needs PATH]... [--max 2] [--ci green|red] SOURCE
        run before `git merge SOURCE`.
        SOURCE is the default branch: exit 1 when his words could be read and hold no merge word for PR N, a conflict
        included. It passes with his word (a conditional one is printed with its condition, to join only once that is
        true; one for a later time, or behind another PR of his, is refused until then), where a merge stands
        authorized without it (the config, a repo kept like it, monitoring-only, a bot's PR, a standing order), with
        --needs naming paths that SOURCE changed and this PR's own work needs, and, saying so, on a machine that
        cannot read his words.
        SOURCE is a parent branch: exit 1 when this merge would be clean and the branch already holds --max clean
        refresh merges today. A conflicting merge, or red CI, passes.

Rules: references/git-pr-deploy.md § CI runs on the finished build.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

WHEN = "main goes in once, after his merge word"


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
        print("Merge main once, after his merge word, or integrate a required stack dependency; the merge queue tests the "
              "real merge (references/git-pr-deploy.md § CI runs on the finished build).")
    return 1 if failed else 0


def is_default(repo: str, source: str) -> bool:
    """SOURCE is the default branch or a commit it already holds; a parent branch of a stack is neither."""
    head = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False).stdout.strip()
    if source in ("main", "origin/main", "origin/HEAD", head, head.removeprefix("origin/")):
        return True
    return any(git(repo, "merge-base", "--is-ancestor", source, ref, check=False).returncode == 0
               for ref in (head or "origin/main", "main"))


def unchanged(repo: str, into: str, source: str, paths: list[str]) -> list[str]:
    """Of the paths a merge is said to be needed for, those where SOURCE holds nothing new."""
    base = git(repo, "merge-base", into, source).stdout.strip()
    return [p for p in paths if git(repo, "diff", "--quiet", base, source, "--", p, check=False).returncode != 1]


def standing(root: Path, slug: str, pr: str) -> str:
    """Why a merge of this PR stands authorized without a merge word of its own, "" for none. The config and the repos kept
    like it merge at their bar; a monitoring-only change, a bot's PR and a standing order of his are read from GitHub."""
    import decision_ledger
    import monitoring_only
    if slug and slug == monitoring_only.origin_slug(HERE.parent):
        return "the config merges without his word"
    try:
        import public_repo_scan
        if slug and slug in public_repo_scan.kept_repos(slug):
            return f"{slug} is kept like the config and merges without his word"
    except ValueError:  # no readable list grants nothing
        pass
    spec, error = monitoring_only.spec_for(slug) if slug else (None, "")
    spec = None if error else spec
    if not pr:
        return ""
    try:
        state = decision_ledger.policy_states(root, slug)
    except decision_ledger.PolicyStateUnavailable:  # one worktree folder gone fails that read: this checkout's own journal still says
        state = decision_ledger.replay(root)
    if not spec and not any(d.get("kind") == "standing" and d["status"] == "active" for d in state.values()):
        return ""
    got = subprocess.run(["gh", "pr", "view", pr, "--repo", slug, "--json",
                          "number,url,headRefOid,files,changedFiles,author,headRefName,isCrossRepository"],
                         capture_output=True, text=True, timeout=30)
    if got.returncode:
        raise OSError("GitHub did not answer about this PR: " + got.stderr.strip()[:200])
    facts = json.loads(got.stdout)
    if spec and monitoring_only.registered_bot_pr(facts, spec):
        return "a bot's PR under its standing order"
    if spec and not monitoring_only.classify(facts.get("files"), facts.get("changedFiles"), spec):
        return "a monitoring-only change merges without his word"
    order = decision_ledger.class_order_for(root, pr, facts, repo=slug, head=facts.get("headRefOid"), state=state)
    return "a standing order of his" if order and order.get("action") == "merge" and order.get("verified") else ""


def his_word(repo: str, pr: str) -> tuple[bool | None, str]:
    """(True, why) he gave his word for this PR or a merge of it stands authorized without one; (False, why) his words
    were read and hold none; (None, why) they cannot be read here, and a join after his word is never held for that."""
    try:
        sys.path.insert(0, str(HERE))
        import config_home
        import decision_ledger
        import monitoring_only
        import record_sync
        import scheduled_tasks
        root = scheduled_tasks.root_of(str(Path(repo).resolve()), explicit=True)
        slug = monitoring_only.origin_slug(root)
        state = decision_ledger.replay(root)  # raises when the record was not read: that is never "no word"
        orders = decision_ledger.merge_orders(root, slug, pr, None, state) if pr else []
        now = [order for order in orders if not decision_ledger.merged_first(order, state)]
        if decision_ledger.given(now):
            return True, f"his merge word for #{pr} is logged"
        # A condition in free words is one only a reader can judge; a time or another PR first the record itself shows.
        for order in now:
            if not decision_ledger.his_time(order):
                return True, f"his merge word for #{pr} is conditional ({decision_ledger.unproven(order)}): join only if that is true now"
        try:
            why, unseen = standing(root, slug, pr), ""
        except Exception as error:  # his words were read: a failed look for standing leave does not make them unreadable
            why, unseen = "", f"; whether a standing order covers it could not be read ({type(error).__name__}: {error})"
        if why:
            return True, why
        if not record_sync.is_shared(root) and not config_home.is_home()[0]:
            return None, "this machine does not hold his words"
        if not pr:
            return False, "no PR was named, so no word of his can be found: pass --pr <N> (a branch without a PR has none)"
        return False, (f"his merge word for #{pr} waits for a later time or for another PR to merge first" if orders
                       else f"no merge word of his for #{pr}") + unseen
    except Exception as error:  # whatever stops the reading is said, and holds nothing
        return None, f"{type(error).__name__}: {error}"


def check_default(args: argparse.Namespace) -> int:
    if args.needs:
        missing = unchanged(args.repo, args.into, args.source, args.needs)
        if missing:
            print(f"REFUSE: {args.source} holds nothing new at {', '.join(missing)}, so this PR's work cannot need it from there.")
            return 1
        print(f"ok: this PR's own work needs {', '.join(args.needs)} from {args.source}")
        return 0
    word, why = his_word(args.repo, args.pr)
    if word is None:
        print(f"ok: his words cannot be read here ({why}), so this join is not held; make it only if he gave his word")
        return 0
    if not word:
        print(f"REFUSE: {why}. A conflict, a migration number or BEHIND is no reason: hand the PR back as "
              f"'ready, joins on your word'; {WHEN}.")
        return 1
    print(f"ok: {why}; join once")
    return 0


def check(args: argparse.Namespace) -> int:
    if is_default(args.repo, args.source):
        return check_default(args)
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
    c.add_argument("--pr", default="")
    c.add_argument("--needs", action="append", default=[])
    for s in (a, c):
        s.add_argument("--repo", default=".")
        s.add_argument("--max", type=int, default=2)
        s.add_argument("--ci", choices=("green", "red"), default="green")
    args = p.parse_args(argv)
    return audit(args) if args.cmd == "audit" else check(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
