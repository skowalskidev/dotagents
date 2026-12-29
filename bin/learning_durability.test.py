#!/usr/bin/env python3
"""bin/learning_durability.py: the durability gate classes a quota-driven provider switch SITUATIONAL and
writes nothing, keeps a standing rule PERMANENT, and lets the model verdict decide when one exists."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

os.environ["CLAUDE_HAIKU_JUDGE"] = "off"  # offline: the cue fallback, no model call
HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ld", HERE / "learning_durability.py")
ld = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ld)
FAILS = []


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


QUOTA = "use OpenAI credits for new tasks because Claude limits are closing in"
LINK = "always link every PR with its full URL"

# The two fixtures the gate exists for, with no model verdict (fallback path).
r = ld.classify(QUOTA)
check(r["class"] == "SITUATIONAL" and not r["lands"], f"quota fixture: {r}")
r = ld.classify(LINK)
check(r["class"] == "PERMANENT" and r["lands"], f"standing-rule fixture: {r}")
for text, want in [("for this task, skip the screenshots", "ONE-OFF"),
                   ("right now prioritise the billing fix", "SITUATIONAL"),
                   ("tonight run the overnight matrix on the server", "SITUATIONAL"),
                   ("hold merges while the deploy pipeline outage lasts", "SITUATIONAL"),
                   ("pause agents at 95% of the usage meter", "PERMANENT"),
                   ("name each worktree after its branch", "PERMANENT")]:
    got = ld.classify(text)["class"]
    check(got == want, f"{text!r}: {got}, want {want}")

# A model verdict decides when it exists, and its class must agree with ok.
def judge_of(verdict):
    return lambda kind, data: (check(kind == "learning-durability" and data["candidate"], "judge data") or verdict)

sit = {"ok": False, "reason": "tied to limits closing in", "source": "stub",
       "data": {"class": "SITUATIONAL", "cue": "limits are closing in",
                "mechanism": "when one subscription nears its limit, start new tasks on the one with headroom"}}
r = ld.classify("new tasks use the other provider", judge=judge_of(sit))  # no cue: only the model catches it
check(r["class"] == "SITUATIONAL" and not r["lands"] and "headroom" in r["mechanism"], f"model situational: {r}")
check("durable version" in ld.line(r), f"hand-back line names the mechanism: {ld.line(r)}")
multiline = dict(r, reason='First point.\nSecond point | with a bar.')
check('\n' not in ld.line(multiline) and multiline['reason'].count('\n') == 1,
      'the human line folds whitespace while stored reasons stay whole')
perm = {"ok": True, "reason": "standing rule", "source": "stub", "data": {"class": "PERMANENT", "cue": "", "mechanism": "x"}}
r = ld.classify(LINK, judge=judge_of(perm))
check(r["lands"] and r["mechanism"] == "", f"model permanent: {r}")
bad = {"ok": True, "reason": "contradiction", "source": "stub", "data": {"class": "SITUATIONAL"}}
r = ld.classify(QUOTA, judge=judge_of(bad))
check(r["class"] == "SITUATIONAL" and r["source"] == "cues", f"ok/class mismatch falls back: {r}")
r = ld.classify(QUOTA, judge=lambda k, d: {"ok": None, "source": "timeout"})
check(r["class"] == "SITUATIONAL" and r["source"] == "cues", f"no verdict falls back: {r}")
r = ld.classify(QUOTA, judge=lambda k, d: 1 / 0)
check(r["class"] == "SITUATIONAL", "a judge crash never raises")
r = ld.classify("x", asked=[str(i) for i in range(10)], judge=lambda k, d: (check(len(d["asked"]) == 6, "asked capped at 6") or {"ok": None}))

# CLI: exit 1 and the class line when any candidate does not land; 0 when all are PERMANENT.
env = {**os.environ, "CLAUDE_HAIKU_JUDGE": "off"}
p = subprocess.run([sys.executable, str(HERE / "learning_durability.py"), "classify", QUOTA, LINK], capture_output=True, text=True, env=env)
check(p.returncode == 1 and p.stdout.startswith("SITUATIONAL:") and "PERMANENT:" in p.stdout, f"cli mixed: {p.returncode} {p.stdout}")
p = subprocess.run([sys.executable, str(HERE / "learning_durability.py"), "classify", "--json"], input=json.dumps([{"text": LINK}]),
                   capture_output=True, text=True, env=env)
check(p.returncode == 0 and json.loads(p.stdout)[0]["class"] == "PERMANENT", f"cli json: {p.returncode} {p.stdout}")

if FAILS:
    print("FAIL\n" + "\n".join(FAILS))
    sys.exit(1)
print("PASS learning_durability")
