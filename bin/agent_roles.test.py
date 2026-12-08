#!/usr/bin/env python3
"""contracts/agent_roles.json is the one roles source and routes Simon's messages both ways (2026-12-03)."""
import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ar", ROOT / "bin" / "agent_roles.py")
ar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ar)
FAILS = []


def check(cond, msg):
    if not cond:
        FAILS.append(msg)


roles = ar.load()
check(set(roles) == {"orchestrator", "reviewer", "worker"}, f"roles: {sorted(roles)}")
check(ar.route(roles, "reviewer", "update the config so every agent keeps its role") == "up orchestrator",
      "a config ask typed in the Reviewer must go up to the Orchestrator")
check(ar.route(roles, "reviewer", "load balancing on the server") == "up orchestrator", "load balancing goes up")
check(ar.route(roles, "orchestrator", "start the review belt on these PRs") == "down reviewer",
      "a review-belt ask typed in the Orchestrator must go down to the Reviewer")
check(ar.route(roles, "orchestrator", "update the config") == "handle", "the Orchestrator handles config")
for ask in ("should i test something?", "what should I test now", "is anything ready for review", "put me through to the reviewer"):
    check(ar.route(roles, "orchestrator", ask) == "down reviewer",
          f"a test or review question typed in the Orchestrator must go down to the Reviewer: {ask!r}")
for ask in ("bring up the test when ready for me to walk", "I want to walk #1938 myself",
            "/sk:test-copilot the experience walk on 1931", "send me the preview for 1938",
            "let me test it myself on my phone"):
    check(ar.route(roles, "orchestrator", ask) == "down reviewer",
          f"a walk or preview ask on a PR typed in the Orchestrator must go to the Reviewer, not a setup agent: {ask!r}")
check("spawns nothing for that walk" in json.loads((ROOT / "contracts" / "agent_roles.json").read_text())
      ["forwarding"]["down"], "the down-forwarding text must keep walk setup with the Reviewer")
check(ar.route(roles, "orchestrator", "the test suite is flaky on main") == "handle",
      "a config or CI test topic stays with the Orchestrator")
check(ar.route(roles, "reviewer", "next item on the review belt, here are my criticisms") == "handle",
      "the Reviewer handles its belt")
check(roles["worker"]["talks_to_simon"] is False and roles["worker"]["escalates_to"] == "parent",
      "a worker never addresses Simon and reports to its parent")
ref = (ROOT / "references" / "parallelization.md").read_text()
for name, r in roles.items():
    if r["space"]:
        check(re.search(rf"\| {r['space']} \| `{r['space']}` \| `/sk:{r['skill']}` \|", ref) is not None,
              f"parallelization.md Agent roles table does not match agent_roles.json for {name}")
        skill = (ROOT / "skills" / "sk" / "skills" / r["skill"] / "SKILL.md").read_text()
        check("contracts/agent_roles.json" in skill, f"{r['skill']} does not read contracts/agent_roles.json")
print("\n".join("FAIL " + f for f in FAILS) or "agent_roles: PASS")
sys.exit(1 if FAILS else 0)
