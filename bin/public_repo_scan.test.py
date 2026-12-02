#!/usr/bin/env python3
"""bin/public_repo_scan.py: a private string, home path or private IP in a public repo's diff or image is a hold."""
import importlib.util
import socket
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
print("\n".join("FAIL " + f for f in FAILS) or "public_repo_scan: PASS")
sys.exit(1 if FAILS else 0)
