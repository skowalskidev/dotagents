#!/usr/bin/env python3
"""bin/routing_check.py: a config edit without /sk:agent-config-update is flagged; with it, or a question-only turn, not."""
import importlib.util, json, os, sys, tempfile
from pathlib import Path

spec = importlib.util.spec_from_file_location("rc", Path(__file__).resolve().parent / "routing_check.py")
rc = importlib.util.module_from_spec(spec); spec.loader.exec_module(rc)
FAILS = []
home = rc.CONFIG


def transcript(*uses):
    f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
    for name, inp in uses:
        block = {"type": "text", "text": inp} if name == "__text__" else {"type": "tool_use", "name": name, "input": inp}
        f.write(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [block]}}) + "\n")
    f.close()
    return f.name


edit = ("Edit", {"file_path": f"{home}/.claude/worktrees/x/rules/process.md"})
if not rc.missed(transcript(edit)):
    FAILS.append("a config edit with no routed skill call was not flagged")
if rc.missed(transcript(("Skill", {"skill": "sk:agent-config-update"}), edit)):
    FAILS.append("a config edit after /sk:agent-config-update was flagged")
if rc.missed(transcript(("Read", {"file_path": f"{home}/README.md"}))):
    FAILS.append("a question-only turn was flagged")
if rc.missed(transcript(("Edit", {"file_path": "/Users/x/dev/app/src/a.ts"}))):
    FAILS.append("an edit outside the config was flagged by the config route")
# Codex has no Skill tool: a shell read of the canonical SKILL.md routes the edit (bin/skill_event.py); a path
# typed into an echo is no read and does not.
md = f"{home}/skills/sk/skills/agent-config-update/SKILL.md"
if rc.missed(transcript(("Bash", {"command": f"sed -n 1,200p {md}"}), edit)):
    FAILS.append("a config edit after a shell read of the skill's SKILL.md was flagged")
if not rc.missed(transcript(("Bash", {"command": f"echo {md}"}), edit)):
    FAILS.append("an echo of the skill's path counted as running it")
# The plan gate: start-here then an edit needs /sk:work-does-this-make-sense-to-build or a declined line.
def text(t):
    return ("__text__", t)
start = ("Skill", {"skill": "sk:meta-dotagents-copilot-start-here-for-any-task"})
gate = ("Skill", {"skill": "sk:work-does-this-make-sense-to-build"})
app = ("Edit", {"file_path": "/Users/x/dev/app/src/a.ts"})
gated = lambda r: [x for x in r if "does-this-make-sense" in x]
if not gated(rc.missed(transcript(start, app))):
    FAILS.append("an edit after start-here with no make-sense run was not flagged")
if gated(rc.missed(transcript(start, gate, app))):
    FAILS.append("an edit after start-here and make-sense was flagged")
if gated(rc.missed(transcript(start, text("Not using /sk:work-does-this-make-sense-to-build: Light copy fix"), app))):
    FAILS.append("a declined make-sense line did not clear the gate")
if gated(rc.missed(transcript(start, ("Write", {"file_path": "/Users/x/w/.context/plan.md"})))):
    FAILS.append("a plan-file write after start-here was flagged")
if gated(rc.missed(transcript(app))):
    FAILS.append("an edit with no start-here run was flagged by the plan gate")
if not any('resolve github.' in row for row in rc.skill_misses(transcript(
        text('Action needed: Sign in to GitHub to play the PR video.')))):
    FAILS.append('an unmatched browser-first GitHub login ask with no resolve passed the Stop route')
if rc.skill_misses(transcript(text('No action needed. Authenticated GitHub media fetch succeeded.'))):
    FAILS.append('an authenticated media success triggered a login gate')
print("\n".join("FAIL " + f for f in FAILS) or "routing_check: PASS")
sys.exit(1 if FAILS else 0)
