#!/usr/bin/env python3
"""Tests for bin/obligations.py: a fired trigger and a missing owner surface; a done or unfired line does not.
Replays 2026-12-03: the Reviewer skill landed while 'start it once done' sat open, and nobody started it."""
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

spec = importlib.util.spec_from_file_location("ob", Path(__file__).resolve().parent / "obligations.py")
ob = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ob)
FAILS = []


def check(cond, msg):
    if not cond:
        FAILS.append(msg)


LEDGER = """## 2026-12-03T09:00:00Z · ask · session s1
start the skill once you're done with it
## 2026-12-03T09:40:00Z · reconcile
- Reviewer skill -> done: 5f59612
- "once you're done with the skill, start the skill" -> open: start the Reviewer agent | owner: t1 | when: landed:meta-reviewer-conveyor-belt
- theme fix -> open: t2p lands it | owner: t2p | when: landed:dark-night
- tell Simon when ready -> open: draft it
```
- quoted -> open: inside a fence | when: landed:meta-reviewer
```
"""

NOW = ob._stamp("2026-12-03T10:00:00Z")

with tempfile.TemporaryDirectory() as d:
    log = Path(d) / "events.jsonl"
    check(ob.due(LEDGER, ob.events(log), NOW) == [(l, w) for l, w in ob.due(LEDGER, [], NOW) ], "no events: same as none")
    before = ob.due(LEDGER, ob.events(log), NOW)
    check([w for _, w in before] == ["no owner: add `| owner: <terminal or session>`"],
          f"before the landing only the ownerless line is due: {before}")
    ob.event("landed", "config-update/reviewer-belt 5f59612 skills/sk/skills/meta-reviewer-conveyor-belt-review-priority-queue/SKILL.md", log)
    after = ob.due(LEDGER, ob.events(log), NOW)
    fired = [l for l, w in after if w.startswith("fired")]
    check(len(fired) == 1 and "start the Reviewer agent" in fired[0], f"the landing fires the Reviewer obligation: {after}")
    check(not any("inside a fence" in l for l, _ in after), "a fenced (quoted) line never counts")
    check(not any("dark-night" in l for l, _ in after), "an unfired trigger stays quiet")
    done = LEDGER + "## 2026-12-03T10:30:00Z · reconcile\n- \"start the skill\" -> done: Reviewer space started (t40)\n"
    check(ob.due(done, ob.events(log), NOW) == [], "a newer reconcile marking it done clears it")
    old = Path(d) / "old.jsonl"
    ob.event("landed", "meta-reviewer-conveyor-belt", old, now=0)
    check(not any(w.startswith("fired") for _, w in ob.due(LEDGER, ob.events(old), NOW)), "events past MAX_AGE_S are ignored")

# Replay 2: asks delegated to other sessions and never re-checked.
DELEGATED = """## 2026-12-03T05:00:00Z · reconcile
- "fix the server CI reader" -> open: t29 lands it | owner: t29
- "load balancing" -> open: t33 slices | owner: t33 | within: 8h
## 2026-12-03T09:50:00Z · reconcile
- "fix the server CI reader" -> open: t29 lands it | owner: t29
- "load balancing" -> open: t33 slices | owner: t33 | within: 8h
- "theme" -> done: t2p says landed | owner: t2p
- "roles json" -> done: landed abc1234 | owner: t2p
"""
rows = dict((l.split("->")[0].strip(), w) for l, w in ob.due(DELEGATED, [], NOW))
check(rows.get('- "fix the server CI reader"', "").startswith("overdue: open 5.0 h"),
      f"a delegated clause open past the default 4 h is overdue: {rows}")
check('- "load balancing"' not in rows, f"its own within: 8h keeps it quiet at 5 h: {rows}")
check(rows.get('- "theme"', "").startswith("done without the owner's evidence"), f"a done with no evidence stays due: {rows}")
check('- "roles json"' not in rows, f"a done carrying a sha closes: {rows}")
st = ob.stats([DELEGATED, LEDGER], [], NOW)
check(st["openDelegated"] == 4 and st["delegatedUnowned"] == 1 and st["openAgeHoursP90"] == 5.0,
      f"stats over both ledgers: {st}")

print("\n".join("FAIL " + f for f in FAILS) or "obligations: PASS")
sys.exit(1 if FAILS else 0)
