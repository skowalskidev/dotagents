#!/usr/bin/env python3
"""Regression tests for hooks/worktree-path-guard.py. Run by hooks/config-contract.test.py."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

GUARD = Path(__file__).resolve().parent / "worktree-path-guard.py"
FAILS = []


def decide(tool, file_path, cwd, live, worker=False, **more):
    env = dict(os.environ, AGENT_LIVE_HOME=str(live))
    env.pop("AGENT_DELEGATED_WORKER", None)
    if worker:
        env["AGENT_DELEGATED_WORKER"] = "1"
    given = file_path if isinstance(file_path, dict) else {"file_path": str(file_path)}
    p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(
        {"tool_name": tool, "tool_input": given, "cwd": str(cwd), **more}),
        capture_output=True, text=True, env=env)
    if p.returncode != 0:
        FAILS.append(f"guard exited {p.returncode}: {p.stderr}")
    out = p.stdout.strip()
    return json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out else "allow"


def expect(label, got, want):
    if got != want:
        FAILS.append(f"{label}: expected {want}, got {got}")


with tempfile.TemporaryDirectory() as tmp:
    tmp = os.path.realpath(tmp)  # macOS hands out a link; the guard names the folder itself
    live = Path(tmp) / "live"
    (live / "rules").mkdir(parents=True)
    (live / "work").mkdir()
    (live / ".gitignore").write_text("work/\nprojects/\n.claude/\n")
    subprocess.run(["git", "init", "-q", str(live)], check=True)
    other = Path(tmp) / "elsewhere"
    other.mkdir()

    expect("tracked live file, outside session", decide("Edit", live / "rules/a.md", other, live), "deny")
    expect("new tracked live file", decide("Write", live / "skills/x/SKILL.md", other, live), "deny")
    expect("relative path from the live cwd", decide("Edit", "rules/a.md", live, live), "deny")
    expect("ignored work/ area", decide("Write", live / "work/sk-work/a.md", other, live), "allow")
    expect("ignored auto-memory", decide("Write", live / "projects/p/memory/m.md", other, live), "allow")
    expect("config worktree under live", decide(
        "Edit", live / ".claude/worktrees/config-update-x/rules/a.md", other, live), "allow")
    expect("outside the live checkout", decide("Edit", other / "rules/a.md", other, live), "allow")
    expect("non-edit tool", decide("Read", live / "rules/a.md", other, live), "allow")
    link = Path(tmp) / "link"
    link.symlink_to(live)
    expect("symlinked path into live", decide("Edit", link / "rules/a.md", other, live), "deny")

    # The original check still asks for a main-checkout edit from a project worktree.
    repo = Path(tmp) / "repo"
    wt = repo / ".claude/worktrees/w"
    wt.mkdir(parents=True)
    expect("main checkout from worktree", decide("Edit", repo / "src/a.ts", wt, live), "ask")
    expect("own worktree", decide("Edit", wt / "src/a.ts", wt, live), "allow")

    # Simon is never asked for an edit a helper or a worker makes in the wrong folder: it is refused at once.
    sibling = repo / ".claude/worktrees/next"
    sibling.mkdir()
    for label, who in (("helper", dict(agent_id="a1")), ("worker", dict(worker=True))):
        expect(f"{label}, sibling worktree", decide("Edit", sibling / "src/a.ts", wt, live, **who), "deny")
        expect(f"{label}, main checkout", decide("Write", repo / "src/a.ts", wt, live, **who), "deny")
        expect(f"{label}, own worktree", decide("Edit", wt / "src/a.ts", wt, live, **who), "allow")
        expect(f"{label}, scratch file", decide("Write", other / "x.py", wt, live, **who), "allow")
    expect("his own chat still asks", decide("Edit", sibling / "src/a.ts", wt, live), "ask")

    # A helper that edits a worktree is started in it.
    brief, rules = other / "unit.md", other / "shared.md"
    brief.write_text(f"Finish the unit in {sibling}.\n")
    rules.write_text(f"Work only in {repo}/.claude/worktrees/<unit>.\n")

    def start(prompt, cwd, **extra):
        return decide("Agent", {"prompt": prompt, **extra}, cwd, live)
    expect("start from a sibling, folder in the prompt", start(f"Repair {sibling}/src/a.ts", wt), "deny")
    expect("start from a sibling, folder in the brief", start(f"Read and do {brief}", wt), "deny")
    expect("start from a sibling, its own worktree still to come", start(f"Read and do {rules}", wt), "deny")
    expect("start from the main checkout, one worktree named", start(f"Read and do {brief}", repo), "deny")
    expect("started in the worktree it edits", start(f"Read and do {brief}", sibling), "allow")
    expect("started in its own, a sibling as reading", start(f"Work in {wt}, compare {sibling}", wt), "allow")
    expect("main checkout named as its folder", start(f"Work in {repo}, look at {sibling}", repo), "allow")
    expect("two worktrees to compare, from the main checkout", start(f"Compare {sibling} and {wt}", repo), "allow")
    expect("no worktree named", start("Fix the search", wt), "allow")
    expect("a read-only helper", start(f"Find it in {sibling}", wt, subagent_type="Explore"), "allow")
    expect("its own copy", start(f"Fix {sibling}", wt, isolation="worktree"), "allow")
    expect("a brief that is gone", start(f"Read {other}/gone.md", wt), "allow")

    p = subprocess.run([sys.executable, str(GUARD)], input="not json", capture_output=True, text=True)
    expect("malformed payload fails open", p.stdout.strip() or "allow", "allow")

if FAILS:
    print("\n".join(FAILS))
    sys.exit(1)
print("worktree-path-guard: all cases pass")
