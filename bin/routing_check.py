#!/usr/bin/env python3
"""Stop-time check that a change ask ran the skill its route requires (/sk:meta-dotagents-copilot-start-here-for-any-task
routes every ask through references/skill-stack.md; this checks the one route a transcript proves on its own).

  routing_check.py <transcript.jsonl>   prints one line per missed route and exits 1; exits 0 when none

The route checked: an edit to Simon's config repo (~/.agents, its worktrees included) goes through
/sk:agent-config-update (rules/config-repo.md). A session that wrote there with no invocation of that skill (the
Skill tool, or a read of its SKILL.md on a host without one) is flagged. A question-only turn edits nothing and is
never flagged. Whether a general change needed the full spine depends on its size, which a transcript cannot
show, so that route stays a written rule (references/testing-strategy.md § Quick path).
Every other route comes from bin/skill_match.py: a skill the last request matched and neither ran nor declined
(`Not using /sk:<name>: <reason>`), and a sign-in ask while a resolved connector route holds no outcome.
"""
import json
import os
import sys
from pathlib import Path

CONFIG = str(Path(os.environ.get("AGENT_HOME", Path.home() / ".agents")))
EDITS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SKILL = "agent-config-update"


def tool_uses(path):
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        for block in ((entry.get("message") or {}).get("content") or []) if isinstance(entry, dict) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                out.append((block.get("name"), block.get("input") or {}))
    return out


def missed(path):
    uses = tool_uses(path)
    edited = [i.get("file_path", "") for n, i in uses if n in EDITS and str(i.get("file_path", "")).startswith(CONFIG + "/")]
    edited = [p for p in edited if "/.context/" not in p and "/.intent-ledger/" not in p]
    if not edited:
        return []
    routed = any((n == "Skill" and SKILL in str(i.get("skill", ""))) or
                 (n == "Read" and f"{SKILL}/SKILL.md" in str(i.get("file_path", ""))) for n, i in uses)
    return [] if routed else [f"config edited ({edited[0]}) without /sk:{SKILL}: route it through the skill "
                              "(/sk:meta-dotagents-copilot-start-here-for-any-task routes every ask)"]


def skill_misses(path):
    """bin/skill_match.py: matched skills the last request neither ran nor declined, and connector-ladder gaps."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("_skill_match", Path(__file__).resolve().parent / "skill_match.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.check(path)
    except Exception:  # a broken matcher never blocks a Stop
        return []


if __name__ == "__main__":
    rows = (missed(sys.argv[1]) + skill_misses(sys.argv[1])) if len(sys.argv) > 1 else []
    print("\n".join(rows))
    sys.exit(1 if rows else 0)
