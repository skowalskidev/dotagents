#!/usr/bin/env python3
"""Scan a PR on one of Simon's own PUBLIC tooling repos before it merges with no ask, and record the scanned head.

Repos kept like the config are read from the private file identity.local.json, under keptLikeConfig.
A PR on a listed repo merges under the standing authority in references/git-pr-deploy.md § Stated merges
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
  public_repo_scan.py merge --repo <owner/name> --pr <N> --clone <path>
      require private policy, an own PR, no native hold, the existing exact-head gate and a fresh scan, then pinned merge
"""
import argparse
import importlib.util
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
RECORD = AGENTS / "state" / "public-repo-scan.jsonl"
IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
PRIVATE_IP = re.compile(rb"\b(?:10|127)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\b192\.168\.\d{1,3}\.\d{1,3}\b"
                        rb"|\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")


def run(args, cwd=None, **kw):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, **kw)


def kept_repos():
    """The private, literal owner/repo allowlist. Missing or invalid data grants nothing."""
    path = Path(os.environ.get("AGENT_IDENTITY_FILE") or AGENTS / "identity.local.json")
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError as error:
        raise ValueError("keptLikeConfig policy missing: identity.local.json is absent") from error
    except (OSError, ValueError) as error:
        raise ValueError("keptLikeConfig policy malformed or unreadable") from error
    if not isinstance(data, dict):
        raise ValueError("keptLikeConfig policy malformed: identity must be a JSON object")
    if "keptLikeConfig" not in data:
        raise ValueError("keptLikeConfig policy missing")
    values = data["keptLikeConfig"]
    if not isinstance(values, list):
        raise ValueError("keptLikeConfig policy must be a list of strings")
    if not values:
        raise ValueError("keptLikeConfig policy empty")
    for value in values:
        if not isinstance(value, str):
            raise ValueError("keptLikeConfig policy entries must be strings")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", value) or value.endswith(".git"):
            raise ValueError("keptLikeConfig policy entries must be exact owner/repo names, without .git")
    return values


def require_repo(repo):
    if repo not in kept_repos():
        raise ValueError("repository not exactly in keptLikeConfig policy")


def checked(args, cwd=None):
    result = run(args, cwd=cwd)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "command failed").strip())
    return result.stdout.strip()


def native_hold(clone, repo, pr):
    """Read existing verified native controls; never create a merge order."""
    import decision_ledger
    state = decision_ledger.policy_states(clone, repo)
    payload = {"session_id": os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or "",
               "transcript_path": os.environ.get("CLAUDE_TRANSCRIPT_PATH") or ""}
    control = decision_ledger.policy_native_control(payload, clone, repo, pr, state)
    if (control and not control[1]) or (not control and any(d.get("pr") == pr and d.get("action") in ("hold", "cancel") for d in state.values())):
        raise RuntimeError("explicit hold on this PR in the native ledger")


def local_gate(clone, head, branch):
    """Reuse existing gate records and the readiness verdict, including its tier ratchet."""
    import ship_evidence
    records = []
    for name in ("intent-ledger.md", "worker-ship-evidence.md"):
        try:
            text = (clone / ".context" / name).read_text()
        except FileNotFoundError:
            continue
        found = ship_evidence._gate_records(text)
        if found is None:
            raise RuntimeError("local gate record unreadable: unclosed evidence fence")
        records += [r for r in found if r[0] == branch]
    if not any(r[1] == head for r in records):
        raise RuntimeError("local gate record missing for this exact head")
    spec = importlib.util.spec_from_file_location("_public_scan_readiness", CODE / "hooks" / "ready-claim-guard.py")
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    ok, reason = reader.verdict(sorted(records, key=lambda r: r[5]), head, ship_evidence.TIER_RANK)
    if not ok:
        raise RuntimeError("local gate refused: " + reason)


def live_gate(clone, repo, pr, head):
    checked([sys.executable, str(CODE / "bin" / "pr-landing-gate.py"), "--repo", repo, "--pr", pr], cwd=clone)
    result = run([sys.executable, str(CODE / "bin" / "pr-ci-wait.py"), "--repo", repo, "--pr", pr,
                  "--sha", head, "--once"], cwd=clone)
    # Exit 7 is the existing no-workflow path. The exact-head PASS above was recorded by
    # intent-ledger.sh only after its local gatelist passed; no new CI waiver or record is created.
    if result.returncode not in (0, 7):
        raise RuntimeError("live CI refused: " + (result.stderr or result.stdout or "checks did not pass").strip())


def merge(repo, pr, clone):
    require_repo(repo)
    import monitoring_only
    origin = checked(["git", "remote", "get-url", "origin"], cwd=clone)
    if monitoring_only.repo_slug(origin) != repo:
        raise ValueError("clone origin does not match the exact policy repository")
    viewer = checked(["gh", "api", "user", "--jq", ".login"], cwd=clone)

    def view():
        facts = json.loads(checked(["gh", "api", f"repos/{repo}/pulls/{pr}"], cwd=clone))
        if facts.get("state") != "open":
            raise ValueError("PR is not open")
        if facts.get("draft") is not False:
            raise ValueError("PR is a draft or its draft status is unavailable")
        source = (facts.get("head") or {}).get("repo") or {}
        if source.get("fork") is not False or source.get("full_name") != repo:
            raise ValueError("PR head is from a fork or another repository")
        if (facts.get("base") or {}).get("repo", {}).get("full_name") != repo:
            raise ValueError("PR base does not match the policy repository")
        if not viewer or (facts.get("user") or {}).get("login") != viewer:
            raise ValueError("PR author is not the signed-in account")
        if facts.get("mergeable_state") != "clean":
            raise ValueError("PR mergeability is not clean")
        return facts

    facts = view()
    head, branch = facts["head"].get("sha"), facts["head"].get("ref")
    if not re.fullmatch(r"[0-9a-f]{40}", head or "") or not branch:
        raise ValueError("PR head or branch is unavailable")
    native_hold(clone, repo, pr)
    local_gate(clone, head, branch)
    live_gate(clone, repo, pr, head)
    scanned, problems = scan(repo, pr, clone)
    if scanned != head:
        raise RuntimeError("PR head changed during the scan")
    record(repo, pr, head, "fail" if problems else "pass", problems)
    if problems:
        raise RuntimeError("fresh scan refused: " + "; ".join(problems))
    if view()["head"]["sha"] != head:
        raise RuntimeError("PR head changed after the scan")
    require_repo(repo)
    native_hold(clone, repo, pr)
    local_gate(clone, head, branch)
    checked(["gh", "pr", "merge", pr, "-R", repo, "--match-head-commit", head, "--squash", "--delete-branch"], cwd=clone)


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
        tmp = Path(checked(["git", "rev-parse", "--git-path", "public-scan-image"], cwd=clone))
        if not tmp.is_absolute():
            tmp = clone / tmp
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
        require_repo(repo)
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
    p = sub.add_parser("merge")
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", required=True)
    p.add_argument("--clone", required=True)
    ap.add_argument("--repo")
    ap.add_argument("--pr")
    ap.add_argument("--clone")
    a = ap.parse_args(argv)
    try:
        require_repo(a.repo)
        if a.cmd == "merge":
            merge(a.repo, a.pr, Path(a.clone).expanduser())
            print(f"public-repo-scan: merge command completed for {a.repo}#{a.pr}")
            return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"public-repo-scan: HOLD: {error}", file=sys.stderr)
        return 1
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
