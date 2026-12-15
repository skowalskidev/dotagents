#!/usr/bin/env python3
"""Scan a PR on one of Simon's own PUBLIC tooling repos before it merges with no ask, and record the scanned head.

SCANNED_REPOS is the one list of Simon's own personal tooling repos that merge at their bar with no per-PR
word, the same standing authority his ~/.agents config repairs have. Simon, 2026-12-03, on his theme repo's sync
PRs: "yes ofc you can automerge all of those"; 2026-12-07: "herdr theme is always allowed to automerge like the
config". A PR on a repo listed here merges under the standing authority in references/git-pr-deploy.md § Stated merges
only once this scan has passed on its exact head sha. It runs, in a clone of the repo:
  - the repo's own tests on that head, in a throwaway detached worktree: every tracked *.test.py with python3
    and every tracked *.test.mjs with node --test (a failing or timed-out file is a hold);
  - dotfiles/secret-scan.sh --range <base>..<head>: gitleaks and the identity guard (Simon's emails, work org,
    cloud projects, logins, from the untracked identity overlay);
  - the private strings that overlay does not hold: this machine's home path and hostname, every machine name
    and ssh host in the machine registry, and private or Tailscale IPv4 addresses;
  - every changed image (png, jpg, gif, webp, svg): its bytes and its metadata (EXIF, PNG text chunks) for the
    same strings. What an image SHOWS is not read here: the capture scripts use neutral stand-in names.

  public_repo_scan.py --repo <owner/name> --pr <N> [--clone <path>]
      exit 0 and record {repo, pr, head, result: pass} when clean; exit 1 naming each hit (the PR is held).
  public_repo_scan.py passed --repo <owner/name> --head <sha>
      exit 0 when that head has a recorded pass (the recorded-head lookup)
"""
import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent  # this config checkout: the secret scan
AGENTS = Path(os.environ.get("AGENT_HOME", Path.home() / ".agents"))  # the live home: the overlay and the record
SCANNED_REPOS = {"skowalskidev/dark-night-herdr"}
RECORD = AGENTS / "state" / "public-repo-scan.jsonl"
IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
PRIVATE_IP = re.compile(rb"\b(?:10|127)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\b192\.168\.\d{1,3}\.\d{1,3}\b"
                        rb"|\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")


def run(args, cwd=None, **kw):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, **kw)


def private_strings():
    """Strings that must never reach a public repo beyond the identity overlay's own list."""
    found = {str(Path.home()), socket.gethostname().split(".")[0]}
    try:
        registry = json.loads((Path.home() / ".config" / "agents" / "machines.json").read_text())
        for m in registry.get("machines", []):
            found |= {str(m.get(k)) for k in ("name", "ssh", "herdr") if m.get(k)}
    except (OSError, ValueError):
        pass
    return sorted(s for s in found if len(s) > 4)


def hits_in(data: bytes, strings) -> list:
    low = data.lower()
    out = [s for s in strings if s.lower().encode() in low]
    out += sorted({m.group(0).decode() for m in PRIVATE_IP.finditer(data)})
    return out


def image_metadata(path: Path) -> bytes:
    """EXIF and text chunks as bytes, read with Pillow when it is installed (the bytes scan still runs without)."""
    try:
        from PIL import Image
        with Image.open(path) as img:
            parts = [str(v) for v in (img.info or {}).values()]
            parts += [str(v) for v in img.getexif().values()]
        return " ".join(parts).encode(errors="ignore")
    except Exception:  # noqa: BLE001 - an unreadable image is still byte-scanned
        return b""


def scan(repo: str, pr: str, clone: Path) -> tuple:
    view = json.loads(run(["gh", "pr", "view", pr, "--repo", repo, "--json", "headRefOid,baseRefName"]).stdout or "{}")
    head, base_ref = view.get("headRefOid", ""), view.get("baseRefName", "main")
    if not head:
        return "", ["could not read the PR"]
    run(["git", "fetch", "-q", "origin", base_ref, f"pull/{pr}/head"], cwd=clone)
    base = run(["git", "merge-base", f"origin/{base_ref}", head], cwd=clone).stdout.strip()
    if not base:
        return head, [f"could not find the merge base of {head[:12]} and origin/{base_ref}"]
    problems = []
    secret = run(["bash", str(CODE / "dotfiles" / "secret-scan.sh"), "--range", f"{base}..{head}"], cwd=clone,
                 env={**os.environ, "AGENT_IDENTITY_FILE": str(Path.home() / ".agents" / "identity.local.json")})
    if secret.returncode:
        problems.append("secret scan: " + (secret.stderr.strip().splitlines() or ["blocked"])[0])
    strings = private_strings()
    diff = subprocess.run(["git", "diff", base, head], cwd=clone, capture_output=True).stdout
    added = b"\n".join(l for l in diff.splitlines() if l.startswith(b"+") and not l.startswith(b"+++"))
    problems += [f"diff: {h}" for h in hits_in(added, strings)]
    names = run(["git", "diff", "--name-only", "--diff-filter=AM", base, head], cwd=clone).stdout.split()
    for name in names:
        if not name.lower().endswith(IMAGES):
            continue
        blob = subprocess.run(["git", "show", f"{head}:{name}"], cwd=clone, capture_output=True).stdout
        tmp = clone / ".git" / "public-scan-image"
        tmp.write_bytes(blob)
        problems += [f"image {name}: {h}" for h in hits_in(blob + b" " + image_metadata(tmp), strings)]
        tmp.unlink(missing_ok=True)
    problems += repo_tests(clone, head)
    return head, problems


TEST_TIMEOUT_S = 300


def repo_tests(clone: Path, head: str) -> list:
    """The repo's own tests on `head`, run in a throwaway detached worktree so the live checkout never moves:
    one problem per failing, timed-out or unrunnable file. A repo with no test files adds none."""
    import tempfile
    problems = []
    with tempfile.TemporaryDirectory(prefix="public-scan-tests-") as tmp:
        tree = Path(tmp) / "tree"
        add = run(["git", "worktree", "add", "-q", "--detach", str(tree), head], cwd=clone)
        if add.returncode:
            return [f"tests: could not check out {head[:12]} ({(add.stderr.strip().splitlines() or ['?'])[-1]})"]
        try:
            files = run(["git", "ls-files", "*.test.py", "*.test.mjs"], cwd=tree).stdout.split()
            for name in files:
                cmd = ["python3", name] if name.endswith(".py") else ["node", "--test", name]
                try:
                    got = run(cmd, cwd=tree, timeout=TEST_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    problems.append(f"tests: {name} timed out after {TEST_TIMEOUT_S} s")
                    continue
                except OSError as exc:
                    problems.append(f"tests: {name} could not run ({exc})")
                    continue
                if got.returncode:
                    tail = (got.stderr.strip() or got.stdout.strip()).splitlines()[-1:] or ["failed"]
                    problems.append(f"tests: {name} exited {got.returncode} ({tail[0][:160]})")
        finally:
            run(["git", "worktree", "remove", "--force", str(tree)], cwd=clone)
            run(["git", "worktree", "prune"], cwd=clone)
    return problems


def record(repo, pr, head, result, problems):
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    with open(RECORD, "a", encoding="utf-8") as f:
        f.write(json.dumps({"repo": repo, "pr": pr, "head": head, "result": result,
                            "problems": problems[:20], "at": time.time()}) + "\n")


def passed(repo: str, head: str) -> bool:
    try:
        rows = [json.loads(line) for line in RECORD.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        return False
    mine = [r for r in rows if r.get("repo") == repo and r.get("head", "").lower() == head.lower()]
    return bool(mine) and mine[-1].get("result") == "pass"


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("passed")
    p.add_argument("--repo", required=True)
    p.add_argument("--head", required=True)
    ap.add_argument("--repo")
    ap.add_argument("--pr")
    ap.add_argument("--clone")
    a = ap.parse_args(argv)
    if a.cmd == "passed":
        return 0 if passed(a.repo, a.head) else 1
    if not (a.repo and a.pr):
        ap.error("--repo and --pr are required")
    clone = Path(a.clone or Path.home() / "dev" / a.repo.split("/")[1]).expanduser()
    if not (clone / ".git").exists():
        print(f"public-repo-scan: no clone at {clone}; clone {a.repo} there or pass --clone", file=sys.stderr)
        return 2
    head, problems = scan(a.repo, a.pr, clone)
    record(a.repo, a.pr, head, "fail" if problems else "pass", problems)
    if problems:
        print(f"public-repo-scan: HOLD {a.repo}#{a.pr} at {head[:12]}:", file=sys.stderr)
        for p_ in problems:
            print(f"  - {p_}", file=sys.stderr)
        return 1
    print(f"public-repo-scan: pass {a.repo}#{a.pr} at {head[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
