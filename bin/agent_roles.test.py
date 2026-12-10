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

# An orchestrator handover re-points the old one's live workers (Herdr cannot re-parent a live terminal).
_fleet = [{"address": "t1", "agent": "claude-code", "state": "live"},
          {"address": "t62", "agent": "claude-code", "parent": "t1", "state": "live", "status": "done"},
          {"address": "box/t4d", "agent": "claude-code", "parent": "t1", "state": "live", "status": "working"},
          {"address": "t3", "agent": "zsh", "parent": "t1", "state": "live"},
          {"address": "t70", "agent": "codex", "parent": "t1", "state": "finished"},
          {"address": "t6q", "agent": "codex", "parent": "t6g", "state": "live"}]
_sent = []
_res = ar.repoint("t1", "t6g", _fleet, lambda a, text: _sent.append((a, text)) or True)
check([a for a, _ in _res] == ["t62", "box/t4d"],
      f"repoint must reach every live agent child of the old orchestrator, remote ones included, no shells: {_res}")
check(all("hc send t6g" in text and "t1" in text for _, text in _sent),
      "the repoint message must name the new address to hc send to and the old one to stop using")
check(ar.repoint("t1", "t6g", _fleet, lambda a, text: a != "box/t4d") == [("t62", True), ("box/t4d", False)],
      "a failed send must be reported, not dropped")
check(set(roles) == {"orchestrator", "reviewer", "worker"}, f"roles: {sorted(roles)}")
check(ar.route(roles, "reviewer", "update the config so every agent keeps its role") == "up orchestrator",
      "a config ask typed in the Reviewer must go up to the Orchestrator")
check(ar.route(roles, "reviewer", "load balancing on the server") == "up orchestrator", "load balancing goes up")
check(ar.route(roles, "orchestrator", "start the review belt on these PRs") == "down reviewer",
      "a review-belt ask typed in the Orchestrator must go down to the Reviewer")
check(ar.route(roles, "orchestrator", "update the config") == "handle", "the Orchestrator handles config")
for ask in ("should i test something?", "what should I test now", "is anything ready for review", "put me through to the reviewer",
            "I want to see #1922 in test Chrome before I greenlight it", "show me #1931 before I merge it"):
    check(ar.route(roles, "orchestrator", ask) == "down reviewer",
          f"a test or review question typed in the Orchestrator must go down to the Reviewer: {ask!r}")
for ask in ("bring up the test when ready for me to walk", "I want to walk #1938 myself",
            "/sk:test-copilot the experience walk on 1931", "send me the preview for 1938",
            "let me test it myself on my phone"):
    check(ar.route(roles, "orchestrator", ask) == "down reviewer",
          f"a walk or preview ask on a PR typed in the Orchestrator must go to the Reviewer, not a setup agent: {ask!r}")
# 2026-12-10: "i wqant to test it quickly to verify the happy path" matched no routes_down phrase, so the
# Orchestrator spawned its own setup agent. A first-person test, verify, walk or try ask goes down by intent.
for ask in ("i wqant to test it quickly to verify the happy path", "I want to test #2038", "test it quickly",
            "verify it myself", "check the happy path myself", "walk me through it", "let me check #2038",
            "can i tset it on my phone", "I'd like to verify the happy path", "lemme poke at it quickly"):
    check(ar.route(roles, "orchestrator", ask) == "down reviewer",
          f"a first-person test ask typed in the Orchestrator must go to the Reviewer: {ask!r}")
for ask in ("do you need me to test?", "run the tests on main", "i want the tests to pass on main",
            "I'll check the CI logs", "do you want me to verify it"):
    check(ar.route(roles, "orchestrator", ask) == "handle",
          f"an agent-directed test ask or a question to Simon stays with the Orchestrator: {ask!r}")
for brief in ("Set up the local stack for PR #2038 so Simon can test the happy path",
              "Boot the simulator and prepare the walk for #2038", "Pace Simon through #2038 one step at a time"):
    check(ar.walk_setup(brief), f"a brief that sets up a walk for Simon must be caught: {brief!r}")
for brief in ("Fix the flaky deno test on #2038 and push", "The Reviewer asked: set up the walk so Simon can test"):
    check(not ar.walk_setup(brief), f"a build brief or a Reviewer-asked setup must pass: {brief!r}")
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
# find: the live role agent, never its space's leftover shell, a remote row or a child in another space.
fleet = [
    {"address": "t34", "agent": "zsh", "state": "live", "where": "Reviewer / 1"},
    {"address": "t5n", "agent": "claude-code", "state": "live", "parent": "t1", "where": "Orchestrator / 1"},
    {"address": "box/t9", "agent": "claude-code", "state": "live", "where": "Reviewer / 1"},
    {"address": "t60", "agent": "claude-code", "state": "live", "where": "Reviewer / 2", "labels": {"role": "reviewer"}},
]
check((ar.find(roles, "reviewer", fleet) or {}).get("address") == "t60", "find picks the labelled live Reviewer agent")
check(ar.find(roles, "reviewer", fleet[:3]) is None, "a shell, a child elsewhere and a remote row are no Reviewer")
check((ar.find(roles, "reviewer", [{"address": "t61", "agent": "codex", "state": "live", "where": "Reviewer / 1"}])
       or {}).get("address") == "t61", "a parentless agent in the Reviewer space is the Reviewer")
print("\n".join("FAIL " + f for f in FAILS) or "agent_roles: PASS")
sys.exit(1 if FAILS else 0)
