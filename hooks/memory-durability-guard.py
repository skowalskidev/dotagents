#!/usr/bin/env python3
"""PreToolUse Write|Edit: a memory file written under ~/.claude/projects/<slug>/memory/ lands only when
its fact is PERMANENT (bin/learning_durability.py). A SITUATIONAL or ONE-OFF fact is denied with its class,
the deciding words and, when one exists, the durable mechanism to save instead.

Why: a quota-driven, one-night instruction to start new tasks on the other subscription was saved as the
memory "new tasks use Codex"; every later session would have read it as a standing preference.

Provenance: the judge sees the memory text plus Simon's own typed messages (hooks/git-commit-guard.py
typed_messages, the one reader), so his explicit "remember this as a rule" makes a fact PERMANENT; no
agent-written marker or env var passes this gate (rules/self-healing-config.md § Safeguard changes item 3).
MEMORY.md (the index) and non-memory paths pass. Fails open on a malformed payload or any error.
Test seam: AGENT_MEMORY_GUARD_CLASSIFY=<module path> swaps the classifier (hooks/memory-durability-guard.test.py).
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
MEMORY_RE = re.compile(r"/\.claude/projects/[^/]+/memory/(?!MEMORY\.md$)[^/]+\.md$")
FRONT_RE = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fact(text: str) -> str:
    """The memory's claim: its description line plus the body, without the other frontmatter."""
    m = FRONT_RE.match(text or "")
    if not m:
        return (text or "").strip()
    desc = next((ln.split(":", 1)[1].strip() for ln in m.group(1).splitlines() if ln.startswith("description:")), "")
    return f"{desc}\n{text[m.end():].strip()}".strip()


def asked(transcript: str) -> list:
    try:
        g = _load("_guard", CODE / "hooks" / "git-commit-guard.py")
        return [t for t in (g.own_text(m[0]) for m in g.typed_messages(transcript)[0]) if t][-6:]
    except Exception:
        return []


def decide(payload: dict, classify) -> dict | None:
    tool = payload.get("tool_name", "")
    ti = payload.get("tool_input") or {}
    path = str(ti.get("file_path", ""))
    if tool not in ("Write", "Edit", "MultiEdit") or not MEMORY_RE.search(path):
        return None
    if tool == "Write":
        text = fact(ti.get("content", ""))
    elif tool == "Edit":
        text = ti.get("new_string", "")
    else:
        text = "\n".join(e.get("new_string", "") for e in ti.get("edits") or [])
    if not text.strip():
        return None
    row = classify(text, asked(payload.get("transcript_path", "")))
    if row.get("lands", True):
        return None
    why = (f"memory not written: {row['class']} ({row.get('reason') or row.get('cue')}). Only a PERMANENT fact "
           "lands in memory or config; act on this one in the session only and list it in the hand-back with "
           "its class so Simon can overrule (references/session-performance.md § End-of-session learning step 2).")
    if row.get("mechanism"):
        why += f' A durable mechanism may sit behind it; save that only if it holds in any state: "{row["mechanism"]}".'
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": why}}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        seam = os.environ.get("AGENT_MEMORY_GUARD_CLASSIFY", "")
        mod = _load("_ld", Path(seam) if seam else CODE / "bin" / "learning_durability.py")
        out = decide(payload, mod.classify)
    except Exception:
        return 0
    if out:
        print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
