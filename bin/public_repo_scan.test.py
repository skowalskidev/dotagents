#!/usr/bin/env python3
"""bin/public_repo_scan.py: a private string, home path or private IP in a public repo's diff or image is a hold, and
so is a failing test file of the repo on the scanned head (run in a throwaway worktree)."""
import importlib.util
import socket
import subprocess
import tempfile
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("prs", Path(__file__).resolve().parent / "public_repo_scan.py")
prs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prs)
FAILS = []
strings = prs.private_strings()
home = str(Path.home())
if home not in strings or socket.gethostname().split(".")[0] not in strings and len(socket.gethostname().split(".")[0]) > 4:
    FAILS.append(f"private strings miss the home path or hostname: {strings}")
for text, want in ((f"+ cwd {home}/dev/app".encode(), True), (b"+ ssh 100.108.1.2", True), (b"+ host 192.168.0.4", True),
                   (b"+ colour #1e2030, a neutral stand-in agent", False), (b"+ version 1.2.3.4", False)):
    got = bool(prs.hits_in(text, strings))
    if got != want:
        FAILS.append(f"hits_in({text!r}) = {got}, want {want}")
# The repo's own tests run on the head: a passing file adds nothing, a failing one is a hold naming it, and the
# live checkout is left where it was.
with tempfile.TemporaryDirectory() as tmp:
    repo = Path(tmp) / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a], cwd=repo,
                                    capture_output=True, text=True, check=True).stdout.strip()
    git("init", "-q", "-b", "main")
    (repo / "ok.test.py").write_text("print('ok')\n")
    git("add", "-A"); git("commit", "-qm", "pass")
    good = git("rev-parse", "HEAD")
    (repo / "bad.test.py").write_text("raise SystemExit(3)\n")
    git("add", "-A"); git("commit", "-qm", "fail")
    bad = git("rev-parse", "HEAD")
    git("checkout", "-q", good)
    if prs.repo_tests(repo, good):
        FAILS.append(f"a passing test file was a hold: {prs.repo_tests(repo, good)}")
    held = prs.repo_tests(repo, bad)
    if not any("bad.test.py" in h for h in held):
        FAILS.append(f"a failing test file was not a hold: {held}")
    if git("rev-parse", "HEAD") != good or git("worktree", "list").count("\n") != 0:
        FAILS.append("the scan moved the live checkout or left a worktree behind")
print("\n".join("FAIL " + f for f in FAILS) or "public_repo_scan: PASS")
sys.exit(1 if FAILS else 0)
