#!/usr/bin/env python3
"""Delete the current GitHub user's branches whose PR is merged or closed, locally and on origin.

GitHub's "Automatically delete head branches" removes the remote head at merge, but never a local
branch, never a closed-unmerged PR's branch, and a later push re-creates a deleted head. This sweep
closes those gaps for the repository it runs in. Detail: references/git-pr-deploy.md
§ Merged-branch sweep.

  python3 ~/.agents/bin/merged_branches.py sweep            # dry run: prints every verdict
  python3 ~/.agents/bin/merged_branches.py sweep --apply    # deletes what the gates prove
  python3 ~/.agents/bin/merged_branches.py check-push <branch>   # exit 1 when its PR is merged/closed

Gates (each deletion needs one): the tip is contained in the PR's head (refs/pull/<N>/head), in
origin/<default>, or merging it into origin/<default> changes nothing. A closed PR's remote tip the PR
head does not hold is pushed to tags archive/<branch> first. Never touches a branch with an open PR
(any author), a branch checked out in a worktree, the default branch or another author's PR.
MERGED_BRANCHES_PRS_JSON=<file> replaces the gh calls (tests): {"mine": [...], "open_heads": [...]}.
"""
import json
import os
import subprocess
import sys

PR_FIELDS = "number,headRefName,state,headRefOid,isCrossRepository"


def run(*args, check=True):
    r = subprocess.run(list(args), capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if check and r.returncode:
        raise SystemExit(f"merged_branches: {' '.join(args[:4])} failed: {r.stderr.strip()}")
    return r


def git(*args, check=True):
    return run("git", *args, check=check)


def ok(*args):
    return git(*args, check=False).returncode == 0


def load_prs():
    fixture = os.environ.get("MERGED_BRANCHES_PRS_JSON")
    if fixture:
        with open(fixture) as f:
            data = json.load(f)
        return data["mine"], set(data.get("open_heads", []))
    mine = json.loads(run("gh", "pr", "list", "--author", "@me", "--state", "all", "--limit", "2000",
                          "--json", PR_FIELDS).stdout)
    opened = json.loads(run("gh", "pr", "list", "--state", "open", "--limit", "2000",
                            "--json", "headRefName").stdout)
    return mine, {p["headRefName"] for p in opened}


def default_branch():
    r = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    return r.stdout.strip().split("/", 1)[1] if r.returncode == 0 else "main"


def worktree_branches():
    out = git("worktree", "list", "--porcelain").stdout
    return {ln.split(" ", 1)[1].removeprefix("refs/heads/") for ln in out.splitlines() if ln.startswith("branch ")}


def remote_heads():
    out = git("ls-remote", "--heads", "origin").stdout
    return {ref.removeprefix("refs/heads/"): sha for sha, ref in (ln.split("\t") for ln in out.splitlines() if ln)}


def have(sha):
    return bool(sha) and ok("cat-file", "-e", f"{sha}^{{commit}}")


def pr_head(pr):
    """The PR head commit, fetched from refs/pull/<N>/head when it is not local."""
    sha = pr.get("headRefOid", "")
    if not have(sha):
        git("fetch", "-q", "origin", f"refs/pull/{pr['number']}/head", check=False)
        r = git("rev-parse", "-q", "--verify", "FETCH_HEAD^{commit}", check=False)
        if r.returncode == 0 and (not sha or r.stdout.strip() == sha):
            sha = r.stdout.strip()
    return sha if have(sha) else ""


def contained(tip, pr, base):
    """Proof the tip holds nothing the PR head or the default branch lacks."""
    head = pr_head(pr)
    if head and ok("merge-base", "--is-ancestor", tip, head):
        return "in PR head"
    if ok("merge-base", "--is-ancestor", tip, base):
        return "in default branch"
    r = git("merge-tree", "--write-tree", base, tip, check=False)
    base_tree = git("rev-parse", f"{base}^{{tree}}").stdout.strip()
    if r.returncode == 0 and r.stdout.split("\n", 1)[0].strip() == base_tree:
        return "content already in default branch"
    return ""


def latest_by_branch(mine):
    by = {}
    for pr in mine:
        if pr.get("isCrossRepository"):
            continue
        by.setdefault(pr["headRefName"], []).append(pr)
    return by


def plan(mine, open_heads):
    """Every verdict as (scope, branch, action, reason, pr, tip)."""
    default = default_branch()
    base = f"refs/remotes/origin/{default}"
    by = latest_by_branch(mine)
    remotes, in_worktree = remote_heads(), worktree_branches()
    locals_ = set(git("for-each-ref", "--format=%(refname:short)", "refs/heads").stdout.split())
    out = []
    for name, prs in sorted(by.items()):
        if name == default:
            continue
        if name in open_heads or any(p["state"] == "OPEN" for p in prs):
            for scope in ("remote", "local"):
                if name in (remotes if scope == "remote" else locals_):
                    out.append((scope, name, "keep", "PR open", None, ""))
            continue
        pr = max(prs, key=lambda p: p["number"])
        if name in remotes:
            tip = remotes[name]
            if not have(tip):
                git("fetch", "-q", "origin", f"refs/heads/{name}", check=False)
            proof = contained(tip, pr, base) if have(tip) else ""
            if proof:
                out.append(("remote", name, "delete", proof, pr, tip))
            elif pr["state"] == "CLOSED" and have(tip):
                out.append(("remote", name, "archive+delete", "closed, tip only on this branch", pr, tip))
            else:
                out.append(("remote", name, "keep", "commits after the merge not in the default branch", pr, tip))
        if name in locals_:
            tip = git("rev-parse", f"refs/heads/{name}").stdout.strip()
            if name in in_worktree:
                out.append(("local", name, "keep", "checked out in a worktree", pr, tip))
                continue
            proof = contained(tip, pr, base)
            archived = [r for r in out if r[:3] == ("remote", name, "archive+delete")]
            if not proof and archived and ok("merge-base", "--is-ancestor", tip, archived[0][5]):
                proof = f"held by tag archive/{name}"
            if not proof:
                own = f"refs/remotes/origin/{name}"
                held = [r for r in git("for-each-ref", "--contains", tip, "--format=%(refname)",
                                       "refs/remotes", "refs/tags").stdout.split() if r != own]
                proof = "held by " + held[0] if held else ""
            out.append(("local", name, "delete" if proof else "keep", proof or "unique commits", pr, tip))
    return out


def apply(rows):
    for scope, name, action, _reason, _pr, tip in rows:
        if action == "keep":
            continue
        if scope == "local":
            if git("rev-parse", f"refs/heads/{name}").stdout.strip() == tip:
                git("branch", "-D", name)
            continue
        if action == "archive+delete":
            git("push", "-q", "--no-verify", "origin", f"{tip}:refs/tags/archive/{name}")
        git("push", "-q", "--no-verify", f"--force-with-lease=refs/heads/{name}:{tip}", "origin", f":refs/heads/{name}")
    git("fetch", "-q", "--prune", "origin", check=False)


def sweep(argv):
    do_apply = "--apply" in argv
    mine, open_heads = load_prs()
    git("fetch", "-q", "--prune", "origin", check=False)
    rows = plan(mine, open_heads)
    for scope, name, action, reason, pr, _tip in rows:
        num = f"#{pr['number']} {pr['state'].lower()}" if pr else "open"
        print(f"{scope:6} {action:14} {name}  ({num}; {reason})")
    if do_apply:
        apply(rows)
    counts = {}
    for scope, _n, action, *_ in rows:
        counts[f"{scope} {action}"] = counts.get(f"{scope} {action}", 0) + 1
    print(("applied: " if do_apply else "dry run: ") + json.dumps(counts, sort_keys=True))
    return 0


def check_push(argv):
    if not argv:
        raise SystemExit("usage: merged_branches.py check-push <branch>")
    mine, open_heads = load_prs()
    prs = latest_by_branch(mine).get(argv[0], [])
    if argv[0] in open_heads or not prs or any(p["state"] == "OPEN" for p in prs):
        return 0
    pr = max(prs, key=lambda p: p["number"])
    print(f"refuse: PR #{pr['number']} for {argv[0]} is {pr['state'].lower()}; a push re-creates the "
          f"deleted head. Branch from origin/{default_branch()} and open a new PR.")
    return 1


def main(argv):
    if argv[:1] == ["sweep"]:
        return sweep(argv[1:])
    if argv[:1] == ["check-push"]:
        return check_push(argv[1:])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
