#!/usr/bin/env python3
"""Create and retire exact task-owned local temporary Git refs.

mainstream: Git update-ref --no-deref with expected old OIDs and create-reflog,
https://git-scm.com/docs/git-update-ref; Python stdlib receipts add task ownership.
No package, daemon, remote write, branch disposal or namespace sweep is involved.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from atomic_file import write_text


def git(repo, *args, check=True):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                            text=True, timeout=30)
    if check and result.returncode:
        raise ValueError(result.stderr.strip() or "Git command failed")
    return result


def validate_ref(repo, ref):
    protected = ("refs/heads/", "refs/tags/", "refs/remotes/", "refs/replace/",
                 "refs/worktree/", "refs/bisect/", "refs/rewritten/")
    if (not ref.startswith("refs/") or
            any(ref == prefix.rstrip("/") or ref.startswith(prefix) for prefix in protected)):
        raise ValueError("shared temporary refs only; branch, tag, remote, replace and per-worktree refs are protected")
    git(repo, "check-ref-format", ref)


@contextlib.contextmanager
def receipts(repo, state=None):
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()).resolve()
    info = common.stat()
    identity = "%s:%s:%s" % (common, info.st_dev, info.st_ino)
    key = hashlib.sha256(identity.encode()).hexdigest()
    root = Path(state or Path.home() / ".agents/state/task-refs")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / (key + ".lock")).open("a+") as lock:
        os.chmod(lock.name, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = root / (key + ".json")
        data = json.loads(path.read_text()) if path.exists() else {"repository": identity, "refs": {}}
        if data.get("repository") != identity or not isinstance(data.get("refs"), dict):
            raise ValueError("invalid task-ref receipt store")
        yield data, lambda: write_text(path, json.dumps(data, indent=2) + "\n", mode=0o600)


def create(repo, owner, ref, target, state=None):
    validate_ref(repo, ref)
    oid = git(repo, "rev-parse", "--verify", "--end-of-options", target + "^{object}").stdout.strip()
    with receipts(repo, state) as (data, save):
        if ref in data["refs"]:
            raise ValueError("ref already has an ownership receipt; retain it")
        # A crash before the final save leaves pending evidence, never deletion authority.
        row = {"owner": owner, "oid": oid, "phase": "pending"}
        if os.environ.get("CLAUDE_CODE_SESSION_ID"):  # lets cleanup tell an ended owner from a live one
            row["session"] = os.environ["CLAUDE_CODE_SESSION_ID"]
        data["refs"][ref] = row
        save()
        result = git(repo, "update-ref", "--no-deref", "--create-reflog", ref, oid,
                     "0" * len(oid), check=False)
        if result.returncode:
            del data["refs"][ref]
            save()
            raise ValueError(result.stderr.strip())
        row["phase"] = "created"
        save()
    return {"ref": ref, "oid": oid, "result": "created"}


def cleanup(repo, owner, state=None, hold=None):
    """HOLD(oid) names why a ref must stay although its receipt allows it, '' when it may go."""
    results = []
    with receipts(repo, state) as (data, save):
        for ref, row in list(data["refs"].items()):
            if row.get("owner") != owner:
                continue
            validate_ref(repo, ref)
            status = "retained: creation incomplete"
            if row.get("phase") == "created":
                symbolic = git(repo, "symbolic-ref", "-q", ref, check=False)
                exists = git(repo, "show-ref", "--verify", "--quiet", ref, check=False)
                current = git(repo, "show-ref", "--verify", "--hash", ref, check=False) if exists.returncode == 0 else exists
                if symbolic.returncode == 0:
                    status = "retained: ref became symbolic"
                elif current.returncode == 1:
                    status = "absent"
                elif current.returncode or current.stdout.strip() != row.get("oid"):
                    status = "retained: ref changed or unreadable"
                elif hold and hold(row["oid"]):
                    status = "retained: " + hold(row["oid"])
                else:
                    deleted = git(repo, "update-ref", "--no-deref", "-d", ref, row["oid"], check=False)
                    status = "deleted" if deleted.returncode == 0 else "retained: ref changed or locked"
                if status in ("deleted", "absent"):
                    del data["refs"][ref]
                    save()
            results.append({"ref": ref, "oid": row.get("oid"), "result": status})
    return results


def unrecorded(repo, state=None):
    """Temporary refs nobody recorded. They are named for their maker to remove and never deleted here."""
    with receipts(repo, state) as (data, _save):
        known = set(data["refs"])
    names = git(repo, "for-each-ref", "--format=%(refname)").stdout.split()
    standard = ("refs/heads/", "refs/tags/", "refs/remotes/", "refs/replace/", "refs/notes/", "refs/prefetch/",
                "refs/worktree/", "refs/bisect/", "refs/rewritten/", "refs/stash", "refs/conductor-archive-heads/")
    return [name for name in names if not name.startswith(standard) and name not in known]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--owner", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("create")
    add.add_argument("ref")
    add.add_argument("target")
    sub.add_parser("cleanup")
    sub.add_parser("list")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", args.owner):
        parser.error("owner must be a task/session identifier")
    try:
        if args.command == "create":
            result = [create(args.repo, args.owner, args.ref, args.target)]
        elif args.command == "cleanup":
            result = cleanup(args.repo, args.owner)
        else:
            with receipts(args.repo) as (data, _save):
                result = [{"ref": ref, **row} for ref, row in data["refs"].items()
                          if row.get("owner") == args.owner]
        print(json.dumps(result, indent=2))
        return 1 if any(row.get("result", "").startswith("retained:") for row in result) else 0
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print("task refs: " + str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
