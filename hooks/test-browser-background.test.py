#!/usr/bin/env python3
"""Tests for hooks/test-browser-background.py: new test-browser tabs open behind Simon's work by default."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "test-browser-background.py"
spec = importlib.util.spec_from_file_location("bg", HOOK)
bg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bg)
FAILS = []


def check(cond, msg):
    if not cond:
        FAILS.append(msg)


out = bg.decide({"tool_name": bg.TOOL, "tool_input": {"url": "http://localhost:3000", "isolatedContext": "walk"}})
check(out and out["hookSpecificOutput"]["updatedInput"] == {"url": "http://localhost:3000", "isolatedContext": "walk",
                                                             "background": True},
      f"a new tab with no background field opens in the background, other fields kept: {out}")
check(out and "permissionDecision" not in out["hookSpecificOutput"], "the normal permission flow still decides")
check(bg.decide({"tool_name": bg.TOOL, "tool_input": {"url": "x", "background": False}}) is None,
      "an explicit foreground tab (Simon is about to use it) passes unchanged")
check(bg.decide({"tool_name": bg.TOOL, "tool_input": {"url": "x", "background": True}}) is None,
      "an explicit background tab passes unchanged")
check(bg.decide({"tool_name": "mcp__chrome-devtools__navigate_page", "tool_input": {"url": "x"}}) is None,
      "other tools pass")
check(bg.decide({"tool_name": bg.TOOL, "tool_input": "junk"}) is None, "a malformed payload passes")
p = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True)
check(p.returncode == 0 and not p.stdout, "unparseable input exits 0 with no output (fail open)")
p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps({"tool_name": bg.TOOL, "tool_input": {"url": "x"}}),
                   capture_output=True, text=True)
check(json.loads(p.stdout)["hookSpecificOutput"]["updatedInput"]["background"] is True, "the CLI prints the fixed input")

print("\n".join("FAIL " + f for f in FAILS) or "test-browser-background: PASS")
sys.exit(1 if FAILS else 0)
