#!/usr/bin/env python3
"""Stop-time check that a change ask ran the skill its route requires (/sk:meta-dotagents-copilot-start-here-for-any-task
routes every ask through references/skill-stack.md; this checks the one route a transcript proves on its own).

  routing_check.py <transcript.jsonl>   prints one line per missed route and exits 1; exits 0 when none

The route checked: an edit to Simon's config repo (~/.agents, its worktrees included) goes through
/sk:agent-config-update (rules/config-repo.md). A session that wrote there with no invocation of that skill (the
Skill tool, or a read of its SKILL.md on a host without one, per bin/skill_event.py) is flagged. A question-only turn edits nothing and is
never flagged. Whether a general change needed the full spine depends on its size, which a transcript cannot
show, so that route stays a written rule (references/testing-strategy.md § Quick path).
The plan gate: once /sk:meta-dotagents-copilot-start-here-for-any-task has run and the session then edits any
file (outside .context, the scratchpad and /tmp), /sk:work-does-this-make-sense-to-build must also run, or a
`Not using /sk:work-does-this-make-sense-to-build: <reason>` line must say why (a Light quick-path change).
Four prose fixes (c9a2db19, f9b2fa3b, a17c8285, 1d5a1b9f) put the judgement in skill text and Simon still named
the skill 114 times; this is the mechanical backstop.
Every other route comes from bin/skill_match.py: a skill the last request matched and neither ran nor declined
(`Not using /sk:<name>: <reason>`). Independently, human login/dashboard asks require session-scoped
resolver output and completed route outcomes, even when no connector skill signal matched the request.
"""
import functools
import json
import os
import sys
from pathlib import Path

CONFIG = str(Path(os.environ.get("AGENT_HOME", Path.home() / ".agents")))
EDITS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SKILL = "agent-config-update"
START = "sk:meta-dotagents-copilot-start-here-for-any-task"
GATE = "sk:work-does-this-make-sense-to-build"
SCRATCH = ("/.context/", "/.intent-ledger/", "/private/tmp/", "/tmp/", "/scratchpad/")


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


def _index():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_transcript_index", Path(__file__).resolve().parent / "transcript_index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@functools.lru_cache(maxsize=None)
def _skill_event():
    """bin/skill_event.py: the one definition of a skill run on either host."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_skill_event", Path(__file__).resolve().parent / "skill_event.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ROUTING_V = 4  # bump when _routing_step changes what it records


def _routing_init():
    return {"edited": "", "routed": False, "started": False, "gated": False, "plan_edit": ""}


def _routing_step(state, entry, _streams):
    """The first config edit outside .context and whether the config-update skill ran, folded per entry."""
    for block in (entry.get("message") or {}).get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text" and "Not using /" + GATE in block.get("text", ""):
            state["gated"] = True
        if not (isinstance(block, dict) and block.get("type") == "tool_use"):
            continue
        n, i = block.get("name"), block.get("input") or {}
        invoked = _skill_event().invoked(n, i)
        if START in invoked:
            state["started"] = True
        if GATE in invoked or GATE in _skill_event().declined(n,i):
            state["gated"] = True
        p = str(i.get("file_path", "") or i.get("notebook_path", ""))
        if (n in EDITS and p and state["started"] and not state["plan_edit"]
                and not any(s in p for s in SCRATCH)):
            state["plan_edit"] = p
        path = str(i.get("file_path", ""))
        if (n in EDITS and not state["edited"] and path.startswith(CONFIG + "/") and "/.context/" not in path
                and "/.intent-ledger/" not in path):
            state["edited"] = path
        if "sk:" + SKILL in invoked:
            state["routed"] = True
    return state


def missed(path):
    """Read incrementally from the session's transcript index (bin/transcript_index.py): a Stop costs only the
    entries appended since the last one, not the whole multi-day transcript."""
    ti = _index()
    try:
        state, _ = ti.fold(path, "routing", f"{ROUTING_V}:{CONFIG}", _routing_init, _routing_step)
    except OSError:
        return []
    except Exception:
        state, _ = ti.fold_memory(path, _routing_init, _routing_step)
    rows = []
    if state.get("plan_edit") and not state.get("gated"):
        rows.append(f"planned work edited ({state['plan_edit']}) without /{GATE}: run it on the plan's parts "
                    "(correct, change, drop or greenlight each), or record a tool-side decline with python3 ~/.agents/bin/skill_event.py decline " + GATE + " '<reason>'")
    if not state["edited"] or state["routed"]:
        return rows
    return rows + [f"config edited ({state['edited']}) without /sk:{SKILL}: route it through the skill "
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
