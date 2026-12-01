#!/usr/bin/env python3
"""bin/settings_split.py: a tool-written autoMode block in the tracked settings.json moves to the untracked
machine file, the tracked file returns to HEAD and live main ends 0 behind origin; a changed committed key is
reported, never moved."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ss", HERE / "settings_split.py")
ss = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ss)
fails = []


def check(ok, msg):
    if not ok:
        fails.append(msg)


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


with tempfile.TemporaryDirectory() as d:
    d = Path(d)
    origin, live, other = d / "origin.git", d / "live", d / "other"
    sh(d, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh(d, "git", "clone", "-q", str(origin), str(live))
    for repo in (live,):
        sh(repo, "git", "config", "user.email", "t@example.invalid"); sh(repo, "git", "config", "user.name", "t")
    (live / "settings.json").write_text(json.dumps({"hooks": {}, "model": "x"}, indent=2) + "\n")
    sh(live, "git", "add", "-A"); sh(live, "git", "commit", "-qm", "seed"); sh(live, "git", "push", "-q", "origin", "HEAD:main")
    sh(live, "git", "branch", "-q", "--set-upstream-to=origin/main")
    sh(d, "git", "clone", "-q", str(origin), str(other))
    sh(other, "git", "config", "user.email", "t@example.invalid"); sh(other, "git", "config", "user.name", "t")
    (other / "notes.md").write_text("new\n"); sh(other, "git", "add", "-A"); sh(other, "git", "commit", "-qm", "ahead")
    sh(other, "git", "push", "-q", "origin", "HEAD:main")
    sh(live, "git", "fetch", "-q")
    data = json.loads((live / "settings.json").read_text())
    data["autoMode"] = {"environment": "fixture-org", "soft_deny": ["fixture"]}
    (live / "settings.json").write_text(json.dumps(data, indent=2) + "\n")
    machine = d / "cfg" / "claude-settings.local.json"
    moved, blockers = ss.split(live, machine)
    check(moved == ["autoMode"] and not blockers, f"split: moved={moved} blockers={blockers}")
    check(json.loads(machine.read_text()).get("autoMode", {}).get("environment") == "fixture-org", "machine file lacks autoMode")
    check(oct(machine.stat().st_mode & 0o777) == "0o600", f"machine file mode {oct(machine.stat().st_mode & 0o777)}")
    check("autoMode" not in (live / "settings.json").read_text(), "tracked settings.json still holds autoMode")
    problem = ss.activate(live)
    behind = subprocess.run(["git", "rev-list", "--count", "HEAD..@{upstream}"], cwd=live, capture_output=True, text=True).stdout.strip()
    check(problem == "" and behind == "0", f"activate: problem={problem!r} behind={behind}")
    data = json.loads((live / "settings.json").read_text()); data["model"] = "changed"
    (live / "settings.json").write_text(json.dumps(data, indent=2) + "\n")
    moved, blockers = ss.split(live, machine)
    check(moved == [] and blockers and "model" in blockers[0] and "/sk:agent-config-update" in blockers[0],
          f"a changed committed key: moved={moved} blockers={blockers}")
    check(ss.activate(live).startswith(f"{live} has uncommitted"), "activate ran over a dirty tracked file")

for f in fails:
    print("FAIL", f)
print("settings_split: " + ("PASS" if not fails else "FAIL (%d)" % len(fails)))
sys.exit(1 if fails else 0)
