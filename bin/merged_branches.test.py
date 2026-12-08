#!/usr/bin/env python3
"""Checks for bin/merged_branches.py against a temp origin and clone (no network, no gh).

Run: python3 bin/merged_branches.test.py
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "merged_branches.py"
FAILS = []


def check(name, cond, detail=""):
    print(("ok    " if cond else "FAIL  ") + name + ("" if cond else f"\n      {detail}"))
    if not cond:
        FAILS.append(name)


def git(cwd, *args):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


def commit(repo, msg):
    (Path(repo) / f"{msg}.txt").write_text(msg)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg)
    return git(repo, "rev-parse", "HEAD")


def branch(repo, name, *msgs, push=True):
    git(repo, "switch", "-qc", name, "main")
    for m in msgs:
        commit(repo, m)
    tip = git(repo, "rev-parse", "HEAD")
    if push:
        git(repo, "push", "-q", "origin", name)
    git(repo, "switch", "-q", "main")
    return tip


def main():
    tmp = Path(tempfile.mkdtemp())
    origin, work = tmp / "origin.git", tmp / "work"
    os.environ.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                      GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    git(work, "switch", "-qc", "main")
    commit(work, "base")
    git(work, "push", "-q", "-u", "origin", "main")
    git(work, "remote", "set-head", "origin", "main")

    def pull_ref(n, sha):
        git(work, "push", "-q", "origin", f"{sha}:refs/pull/{n}/head")

    prs = []

    def pr(n, name, state, head):
        pull_ref(n, head)
        prs.append({"number": n, "headRefName": name, "state": state, "headRefOid": head, "isCrossRepository": False})

    # 1 merged by squash: remote and local go.
    t = branch(work, "u/merged", "m1", "m2")
    pr(1, "u/merged", "MERGED", t)
    # 2 merged, branch checked out in a worktree: local kept.
    t = branch(work, "u/in-worktree", "w1", push=False)
    pr(2, "u/in-worktree", "MERGED", t)
    git(work, "worktree", "add", "-q", str(tmp / "wt"), "u/in-worktree")
    # 3 closed, remote tip is the PR head: deleted, no archive tag.
    t = branch(work, "u/closed-held", "c1")
    pr(3, "u/closed-held", "CLOSED", t)
    # 4 closed, remote tip has a commit after the PR head: archived then deleted.
    t = branch(work, "u/closed-extra", "e1")
    pr(4, "u/closed-extra", "CLOSED", t)
    git(work, "switch", "-q", "u/closed-extra")
    extra = commit(work, "e2")
    git(work, "push", "-q", "origin", "u/closed-extra")
    git(work, "switch", "-q", "main")
    # 5 open: untouched.
    t = branch(work, "u/open", "o1")
    pr(5, "u/open", "OPEN", t)
    # 6 merged, then a post-merge push with unique work: remote and local kept.
    t = branch(work, "u/post-merge", "p1")
    pr(6, "u/post-merge", "MERGED", t)
    git(work, "switch", "-q", "u/post-merge")
    commit(work, "p2")
    git(work, "push", "-q", "origin", "u/post-merge")
    git(work, "switch", "-q", "main")
    # 7 my merged PR whose name another author's open PR now uses: untouched.
    t = branch(work, "u/reused", "r1")
    pr(7, "u/reused", "MERGED", t)
    # squash-merge 1 and 6's first commit into main
    git(work, "merge", "-q", "--squash", "u/merged")
    git(work, "commit", "-qm", "squash #1")
    git(work, "push", "-q", "origin", "main")
    # a merged local branch with no PR objects locally: proved through refs/pull/<N>/head fetch
    fixture = tmp / "prs.json"
    fixture.write_text(json.dumps({"mine": prs, "open_heads": ["u/reused"]}))
    env = dict(os.environ, MERGED_BRANCHES_PRS_JSON=str(fixture))

    def run(*args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=work, env=env, capture_output=True, text=True)

    def remote_has(name):
        return bool(git(work, "ls-remote", "--heads", "origin", f"refs/heads/{name}"))

    def local_has(name):
        return bool(git(work, "branch", "--list", name))

    dry = run("sweep")
    check("dry run exits 0", dry.returncode == 0, dry.stderr)
    check("dry run changes nothing", remote_has("u/merged") and local_has("u/merged"), dry.stdout)

    r = run("sweep", "--apply")
    check("apply exits 0", r.returncode == 0, r.stderr + r.stdout)
    check("merged PR: remote deleted", not remote_has("u/merged"), r.stdout)
    check("merged PR: local deleted", not local_has("u/merged"), r.stdout)
    check("worktree branch kept", local_has("u/in-worktree") and (tmp / "wt").exists(), r.stdout)
    check("closed PR held by pull ref: remote deleted", not remote_has("u/closed-held"), r.stdout)
    check("closed PR held by pull ref: no archive tag",
          not git(work, "ls-remote", "origin", "refs/tags/archive/u/closed-held"), r.stdout)
    check("closed PR with extra commit: remote deleted", not remote_has("u/closed-extra"), r.stdout)
    tag = git(work, "ls-remote", "origin", "refs/tags/archive/u/closed-extra")
    check("closed PR with extra commit: archive tag holds the tip", tag.startswith(extra), tag)
    check("open PR: remote and local kept", remote_has("u/open") and local_has("u/open"), r.stdout)
    check("post-merge unique work: remote kept", remote_has("u/post-merge"), r.stdout)
    check("post-merge unique work: local kept", local_has("u/post-merge"), r.stdout)
    check("name reused by an open PR: kept", remote_has("u/reused") and local_has("u/reused"), r.stdout)
    check("fetch pruned the stale tracking ref",
          not git(work, "for-each-ref", "refs/remotes/origin/u/merged"), r.stdout)
    check("main untouched", remote_has("main"), r.stdout)

    cp = run("check-push", "u/post-merge")
    check("check-push refuses a merged PR's branch", cp.returncode == 1 and "#6" in cp.stdout, cp.stdout)
    check("check-push allows an open PR's branch", run("check-push", "u/open").returncode == 0)
    check("check-push allows a new branch", run("check-push", "u/brand-new").returncode == 0)

    print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
