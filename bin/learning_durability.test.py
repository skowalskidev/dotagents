#!/usr/bin/env python3
"""bin/learning_durability.py: the durability gate classes a quota-driven provider switch SITUATIONAL and
writes nothing, keeps a standing rule PERMANENT, and lets the model verdict decide when one exists."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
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


def inside(home, code):
    """Code run on a home of its own."""
    p = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(HERE)!r}); " + code], capture_output=True, text=True, cwd=home, env={
        **{k: v for k, v in os.environ.items() if not k.startswith("AGENT")}, "HOME": str(home), "AGENT_HOME": str(home / ".agents"),
        "AGENT_OBLIGATION_EVENTS": str(home / ".agents/state/obligation-events.jsonl"),
        "AGENT_SUBSCRIPTIONS_FILE": str(home / "subs.json"), "AGENT_MACHINE_REGISTRY": str(home / "machines.json")})
    check(p.returncode == 0, f"{code[:60]}: {p.stderr[-400:]}")
    return p.stdout


def swept(home, *args, days=0):
    return inside(home, f"import time; now = time.time; time.time = lambda: now() + {days * 86400}; "
                        f"import learning_durability as l; sys.exit(l.main(['l', 'sweep', *{list(args)!r}]))")


with tempfile.TemporaryDirectory() as temp:
    # A limit said for one plan and one week still stood three weeks later. A merge hold of the same day must stand.
    home = Path(temp)
    repo = home / "repo"
    (repo / ".context").mkdir(parents=True)
    (home / ".agents/state").mkdir(parents=True)
    (repo / ".context/intent-ledger.md").write_text("")
    (home / ".agents/state/obligation-ledgers.txt").write_text(f"{repo}/.context/intent-ledger.md\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    held = {"t": "decision", "id": "h1", "session": "s", "action": "hold", "target": "12", "target_text": "", "exclude": [],
            "condition": "now", "quote": "don't merge 12 yet", "supersedes": [], "open_before": []}
    inside(home, f"import decision_ledger as d; from pathlib import Path; d.append(Path({str(repo)!r}), {held!r})")
    others = {"h2": "I want to pause everything and continue with the work tonight", "h3": "pause all except the remote parts", "h4": "wait, verify it first",
              "h5": "don't deploy tonight", "h6": "pause the refund work", "h7": "pause it, no access for them today"}
    # The hold on 9 stays with its pull request. The pause in h8 set aside an earlier merge order in another project.
    rows = [dict(held, id=i, target="", target_text="the work", quote=q) for i, q in others.items()] + [
        dict(held, id="h9", target="9", quote="don't start yet, tonight"),
        dict(held, id="h10", target="", target_text="everything", quote="pause it all until the review is in", condition="until the review is in"),
        dict(held, id="h8", target="", target_text="", quote="pause everything today", supersedes=["all"])]
    away = home / "away"
    (away / ".context").mkdir(parents=True)
    (away / ".context/intent-ledger.md").write_text("")
    subprocess.run(["git", "init", "-q", str(away)], check=True)
    with open(home / ".agents/state/obligation-ledgers.txt", "a") as fh:
        fh.write(f"{away}/.context/intent-ledger.md\n")
    early = dict(held, id="m1", action="merge", target="5", quote="merge 5", ts="2026-01-01T00:00:00Z")
    inside(home, f"import decision_ledger as d; from pathlib import Path; d.append(Path({str(away)!r}), {early!r})")
    inside(home, f"import decision_ledger as d; from pathlib import Path; [d.append(Path({str(repo)!r}), r) for r in {rows!r}]")
    limits = home / ".agents/state/allocator-thresholds.json"
    limits.write_text(json.dumps({"values": {"prs_in_work": 20, "park_batch": 20, "fill_reserve_slots": 2}, "history": [
        {"at": "2026-01-01T00:00:00Z", "key": "prs_in_work", "from": 4, "to": 20, "evidence": "Simon typed that twenty is right"},
        {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "key": "park_batch", "from": 4, "to": 20, "evidence": "For tonight, typed by Simon"},
        {"at": "2026-01-01T00:00:00Z", "key": "fill_reserve_slots", "from": 1, "to": 2, "evidence": "Simon typed that two is right"}]}))
    memory = home / ".claude/projects/p/memory"
    memory.mkdir(parents=True)
    (memory / "a.md").write_text("---\nname: a\ndescription: use the other provider for today\n---\n")
    (home / "sleep-order.json").write_text(json.dumps({"quiet": True, "until": None, "ordered_at": 1, "machine": "box"}))
    plans = {"note": "only use to 50%", "switch_orders": "off", "subscriptions": [
        {"provider": "anthropic", "plan": "A", "floor_pct_left": 50, "workers_floor_pct_left": 100, "reserve_role": "reviews"}, {"provider": "openai", "plan": "B"}]}
    (home / "subs.json").write_text(json.dumps(plans))
    said = swept(home)
    ends = [line for line in said.splitlines() if line.startswith("ENDS")]
    check(len(ends) == 5 and all("plan" in line or "prs_in_work" in line and "nothing reads it" in line for line in ends), f"only what limits our own work ends: {said}")
    check(all(any(line.startswith("STAYS " + kind) for line in said.splitlines()) for kind in ("decision hold", "quiet order", "memory", "chats stay")), said)
    check(json.loads((home / "subs.json").read_text()) == plans and "Nothing was changed" in said, "the first run only prints")
    swept(home, "--end")
    after = json.loads((home / "subs.json").read_text())
    check(after == {"switch_orders": "off", "subscriptions": [{"provider": "anthropic", "plan": "A"}, {"provider": "openai", "plan": "B"}]}, f"{after}")
    kept = list((home / ".local/state/agents/backups").glob("*.json"))
    check(len(kept) == 1 and json.loads(kept[0].read_text()) == plans and kept[0].stat().st_mode & 0o777 == 0o600, f"a copy is kept: {kept}")
    check(json.loads(limits.read_text())["values"] == {"park_batch": 20, "fill_reserve_slots": 2}, "tonight is not over yet, and a number without a reader is gone")
    late = swept(home, "--end", days=31)
    gone = [line for line in late.splitlines() if line.startswith("ENDS")]
    check(len(gone) == 4 and all(any(w in line for line in gone) for w in (others["h2"], others["h3"], "pause everything today", "For tonight")), f"a pause and a limit for tonight end: {late}")
    check("STAYS decision hold" in late and all(q in late for q in ("don't merge 12 yet", "9 don't start yet, tonight", "until the review is in",
          *(others[i] for i in ("h4", "h5", "h6", "h7")))), f"a hold on a merge, money, access or production stands a month later: {late}")
    check(json.loads(limits.read_text())["values"] == {"park_batch": 4, "fill_reserve_slots": 2}, "the limit is back at the number before that night")
    reasons = inside(home, f"import decision_ledger as d; from pathlib import Path; print([r['cancel_reason'] for r in d.replay(Path({str(repo)!r})).values() if r['status'] == 'cancelled'])")
    check(others["h2"] in reasons and others["h3"] in reasons, f"his own words are the reason: {reasons}")
    check("0 end" in swept(home, days=31), "nothing ends twice")
    left = inside(home, f"import decision_ledger as d; from pathlib import Path; print([r['id'] for r in d.status_decisions([Path({str(repo)!r}), Path({str(away)!r})])])")
    check("h1" in left and "m1" not in left, f"a merge order the ended pause set aside stays set aside: {left}")

if FAILS:
    print("FAIL\n" + "\n".join(FAILS))
    sys.exit(1)
print("PASS learning_durability")
