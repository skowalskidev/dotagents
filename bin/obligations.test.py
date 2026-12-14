#!/usr/bin/env python3
"""Tests for bin/obligations.py: a fired trigger and a missing owner surface; a done or unfired line does not.
Replays 2026-12-03: the Reviewer skill landed while 'start it once done' sat open, and nobody started it."""
import importlib.util
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ["AGENT_MACHINE_HEALTH"] = "off"  # never launch fleet work from offline fixtures
os.environ["AGENT_DELEGATED_WORKER"] = "0"  # exercise Stop regardless of the test runner's role


_T = tempfile.mkdtemp()
os.environ["WORKER_LIVENESS_STATE"] = str(Path(_T) / "worker-liveness")
os.environ.update(AGENT_OBLIGATION_EVENTS=str(Path(_T) / "state" / "events.jsonl"), DECISION_LEDGER_HOME=str(Path(_T) / "state"),
                  OBLIGATIONS_PR_STATES="{}", OBLIGATIONS_LIVE="")
os.environ.pop("HC_TERMINAL_ID", None)
spec = importlib.util.spec_from_file_location("ob", Path(__file__).resolve().parent / "obligations.py")
ob = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ob)
FAILS = []
CHECKS = 0


def fresh_case(sid):
    path=ob._stop_mark(sid).with_suffix('.turn.json')
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text('{"turn":"'+__import__('uuid').uuid4().hex+'"}')
    for suffix in ('.seen.json','.workers.json','.simon.json'):
        ob._stop_mark(sid).with_suffix(suffix).unlink(missing_ok=True)


def check(cond, msg):
    global CHECKS
    CHECKS += 1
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


# Replay 3 (2026-12-08): one open-obligations view; this session's stale items surface as OVERDUE.
import datetime as dt
import json
import time
sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision_ledger

T = time.time()
FUTURE_ETA = __import__('datetime').datetime.fromtimestamp(T+3600).astimezone().isoformat(timespec='minutes')


def utc(mins_ago):
    return dt.datetime.fromtimestamp(T - mins_ago * 60, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local(mins_ago):
    return dt.datetime.fromtimestamp(T - mins_ago * 60).replace(microsecond=0).isoformat()


def status(rows, needle):
    return [r["status"] for r in rows if needle in r["item"] or needle in r["id"]]


root = Path(tempfile.mkdtemp())
os.environ["CLAUDE_PROJECT_DIR"] = str(root)
(root / ".context").mkdir()
# An order Simon typed 40 min ago for #1924; CI went green, nothing queued it.
decision_ledger.append(root, {"t": "decision", "id": "f2eb2a49", "session": "s1", "action": "merge", "kind": "explicit",
                              "target": "1924", "target_text": "", "exclude": [], "condition": "now",
                              "quote": "Okay, merge this in", "supersedes": [], "open_before": ["1924"], "head": "",
                              "ts": local(40)})
rows, _ = ob.collect(root, "", "s1", now=T)
check(status(rows, "o-f2eb2a49") == ["overdue"], f"an order green but not queued for 40 min is OVERDUE: {rows}")
check("gh pr merge 1924" in ob.overdue_text(rows), "its next action is the queue command")
decision_ledger.append(root, {"t": "queued", "pr": "1924"})
rows, _ = ob.collect(root, "", "s1", now=T)
check(status(rows, "o-f2eb2a49") == ["waiting"], f"once queued it waits on the queue, not overdue: {rows}")
# 2026-12-09, #2043: refused runs marked his order queued and it sat for 5 hours; his approved backfill was never
# flagged. A queued order with no progress for OVERDUE_MIN is OVERDUE, and so is an approve order.
decision_ledger.append(root, {"t": "decision", "id": "q2043", "session": "s1", "action": "merge", "kind": "explicit",
                              "target": "2043", "target_text": "", "exclude": [], "condition": "now",
                              "quote": "ok so do that ie automerge", "supersedes": [], "open_before": ["2043"],
                              "head": "", "ts": local(50)})
decision_ledger.append(root, {"t": "queued", "pr": "2043", "ts": local(40)})
decision_ledger.append(root, {"t": "decision", "id": "b2043", "session": "s1", "action": "approve", "target": "2043",
                              "target_text": "backfill 2043 to Meta", "exclude": [], "condition": "after the merge",
                              "quote": "and backfill 2043", "supersedes": [], "open_before": ["2043"], "head": "",
                              "ts": local(45)})
rows, _ = ob.collect(root, "", "s1", now=T)
check(status(rows, "o-q2043") == ["overdue"], f"a merge queued 40 min ago with no progress is OVERDUE: {rows}")
check(status(rows, "o-b2043") == ["overdue"], f"an approved order 45 min old is OVERDUE: {rows}")
check("every other allowed route" in ob.overdue_text(rows), "the approve order's next action names the other routes")

# A worker's hand-back arrives as an hc message; the reply skips it.
made = ob.record_handoffs(root, '<hc from="server/t4b">#1940 PASS standard at 0fddb7db0, CI 18/18, ready to queue</hc>', "s1")
check(len(made) == 1 and made[0]["next"].startswith("hand #1940 at 0fddb7db0"), f"a READY hand-back becomes an item: {made}")
check(any(e["kind"] == "ready" for e in ob.events()), "it also writes the ready event that fires when: ready: clauses")
check(ob.record_handoffs(root, '<hc from="t5">screenshots running, 3 of 9</hc>') == [], "a progress note is not a hand-back")
rows, _ = ob.collect(root, "", "s1", now=T + 10 * 60)
check(status(rows, "#1940") == ["waiting"], f"10 min after the hand-back it waits: {rows}")
rows, _ = ob.collect(root, "", "s1", now=T + 31 * 60)
check(status(rows, "#1940") == ["overdue"], f"a skipped hand-back is OVERDUE after {ob.OVERDUE_MIN} min: {rows}")
os.environ["OBLIGATIONS_PR_STATES"] = json.dumps({"1940": "MERGED"})
rows, _ = ob.collect(root, "", "s1", now=T + 31 * 60)
check(status(rows, "#1940") == [], f"a merged PR closes its hand-back: {rows}")
os.environ["OBLIGATIONS_PR_STATES"] = "{}"

# A lost hand-back: the worker's walk never reported back.
LOST = f"""## {utc(300)} · reconcile
- [rec-native] starting #1938 sim walk -> open: rec-native walking draft #1938 at d264908d7 | owner: rec-native | when: msg:1938-walk
- [t4b] #1940 PASS standard at 0fddb7db0 (CI 18/18) -> blocked: needs Simon's 'merge #1940' | owner: Simon | when: reply:merge-1940
- [t1] smoke prod after #1894 deploy -> open: walk /app/start in the test browser | owner: t1
## {utc(5)} · reconcile
- [Simon] hide the composer -> done: #1923 34c24af1b
"""
ob.store_add(root,{'t':'open','id':'#1894','pr':'1894','source':'promise','owner':'t1','session':'s1',
                   'item':'smoke prod after #1894 deploy','next':'walk /app/start in the test browser','ts':T-31*60})
rows, _ = ob.collect(root, LOST, "s1", now=T)
check(status(rows, "#1938") == ["overdue"] and "check on rec-native" in ob.overdue_text(rows),
      f"a worker clause silent for 5 h is OVERDUE for t1 to chase, though a newer reconcile omits it: {rows}")
check(status(rows, "#1894") == ["overdue"], f"t1's own clause with no event to wait on is OVERDUE after 30 min: {rows}")
check([r["status"] for r in rows if r["source"] == "ledger" and r["id"] == "#1940"] == ["simon"]
      and not any(r["status"] == "overdue" and r["kind"] == "simon" for r in rows),
      f"a Simon-owned item is listed under needs Simon, never overdue for t1: {rows}")
ob.store_add(root, {"t": "block", "id": "#1894", "reason": "deploy still running"})
rows, _ = ob.collect(root, LOST, "s1", now=T + 60)
check(status(rows, "#1894") == ["blocked"], f"a block with its reason quiets it: {rows}")
rows, _ = ob.collect(root, LOST, "s1", now=T + (ob.DEFAULT_WITHIN_H * 60 + 5) * 60)
check("overdue" in status(rows, "#1894"), f"a block resurfaces after {ob.DEFAULT_WITHIN_H} h: {rows}")
ob.store_add(root, {"t": "close", "id": "#1938", "evidence": "https://github.com/x/y/pull/1938"})
rows, _ = ob.collect(root, LOST, "s1", now=T + 120)
check(status(rows, "#1938") == [], f"a close with evidence drops it: {rows}")

# A promised 13:00 check with nothing scheduled is flagged; a CronCreate this turn clears it.
REPLY = "Drop is weekday-shaped, not the new arm. I'll re-read at 13:00 UTC with the #1661 watch."
check(ob.promises(REPLY) == ["I'll re-read at 13:00 UTC with the #1661 watch."], f"promise found: {ob.promises(REPLY)}")
check(ob.promises("Re-check kill count tomorrow.") and ob.promises("Smoke after deploy."), "imperative promises count")
check(not ob.promises("I read the 13:00 UTC numbers: no drop."), "a past read is not a promise")
check(ob.unregistered_promises(root, REPLY, T - 60) != [], "no task scheduled this turn: flagged")
tr = root / "t.jsonl"
tr.write_text("\n".join(json.dumps(e) for e in [
    {"type": "user", "timestamp": utc(1), "message": {"role": "user", "content": "how did the flip do?"}},
    {"type": "assistant", "timestamp": utc(0), "message": {"content": [{"type": "text", "text": REPLY}]}}]) + "\n")
out = ob.hook({"hook_event_name": "Stop", "session_id": "s1", "cwd": str(root), "transcript_path": str(tr)})
check('"block"' in out and "13:00 UTC" in out, f"the Stop hook blocks the unregistered promise: {out}")
check(ob.hook({"hook_event_name": "Stop", "session_id": "s1", "cwd": str(root), "transcript_path": str(tr),
               "stop_hook_active": True}) == "", "an active continuation without new state allows")
(root / ".context" / "scheduled-tasks.json").write_text(json.dumps({"tasks": [
    {"id": "abc123", "job_id": "abc123", "cron": "0 20 8 12 *", "prompt": "re-read the flip at 13:00 UTC", "recurring": False,
     "created": local(0), "session": "s1", "armed_session": "s1", "status": "pending", "last_fired": None,
     "due": None, "tz": ""}]}))
check(ob.unregistered_promises(root, REPLY, T - 60) == [], "a task created this turn registers the promise")

# Every prompt, a worker message included, runs the check and injects OVERDUE lines.
(root / ".context" / "intent-ledger.md").write_text(LOST + f"## {utc(60)} · reconcile\n- [Simon] build pip 1-3 -> open: dispatch the build | owner: t1\n")
out = ob.hook({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(root),
               "prompt": '<hc from="t7">DATA REQUEST: prod pay taps for #1661</hc>'})
check(out.startswith("OVERDUE: ") and "— next action" in out and "NEEDS SIMON: 1" in out,
      f"the prompt hook injects OVERDUE lines and the needs-Simon count: {out}")
check(any(r.get("from") == "t7" and "data request" in r.get("next", "") for r in ob.store_rows(root)),
      "the data request became an item")

# Replay 4 (2026-12-08): the ledger of ledgers. Every typed ask is one row until a verdict closes it.
ASKS = f"""## {utc(600)} · ask · session s9

```
build pip 1-3
```

## {utc(590)} · ask · session s9

```
- add a Slack trigger for the SRE bot
- desktop shots for #1968
```

## {utc(580)} · ask · session s9

```
ok
```

## {utc(570)} · reconcile
- [Simon] build pip 1-3 -> done: #1970 https://github.com/x/y/pull/1970
- [Simon] desktop shots for #1968 -> blocked: a teammate owns the desktop build | owner: Simon
"""
got = ob.ledger_asks(ASKS)
check([a for _, _, a in got] == ["build pip 1-3", "add a Slack trigger for the SRE bot", "desktop shots for #1968"],
      f"one row per ask, a bundled prompt split, an ack dropped: {got}")
rows = {r["ask"]: r for r in ob.ask_verdicts(got, ASKS, T)}
check(rows["build pip 1-3"]["closed"], f"a done verdict closes its ask: {rows}")
check(not rows["add a Slack trigger for the SRE bot"]["closed"] and rows["add a Slack trigger for the SRE bot"]["breach"],
      f"an ask with no verdict past {ob.ASK_SLA_H} h breaches: {rows}")
check(rows["desktop shots for #1968"]["verdict"] == "blocked" and not rows["desktop shots for #1968"]["breach"],
      "a stated blocker pauses the SLA (Jira SLA pause)")
st = ob.ask_stats([ASKS], T)
check(st == {"asksTyped": 3, "asksClosed": 1, "askClosedRatio": 0.333, "asksOpenPastSla": 1}, f"ask KPI: {st}")
tr2 = root / "t2.jsonl"
tr2.write_text("\n".join(json.dumps(e) for e in [
    {"type": "user", "timestamp": utc(30), "sessionId": "s9", "message": {"content": "merge #1924 and smoke prod after"}},
    {"type": "user", "timestamp": utc(29), "sessionId": "s9", "message": {"content": '<hc from="t4">#1924 PASS, ready to queue</hc>'}},
    {"type": "user", "timestamp": utc(28), "sessionId": "s9", "message": {"content": "<task-notification>done</task-notification>"}},
    {"type": "user", "timestamp": utc(27), "sessionId": "s9", "isMeta": True, "message": {"content": "Stop hook feedback: x"}},
    {"type": "attachment", "timestamp": utc(26), "sessionId": "s9",
     "attachment": {"type": "queued_command", "prompt": "also the teammate items, in priority order"}},
    {"type": "user", "timestamp": utc(25), "sessionId": "s9", "message": {"content": '<pasted_content id="a1"> - a pasted list\n- of notes </pasted_content id="a1">'}},
]) + "\n")
check([a for _, _, a in ob.transcript_asks(tr2)] == ["merge #1924 and smoke prod after", "also the teammate items, in priority order"],
      f"backfill keeps typed and mid-turn queued asks, never relays, notifications or pastes: {ob.transcript_asks(tr2)}")

# Replay 5 (2026-12-08 13:0x UTC): the server worker holding the merge orders died unnoticed; its asks must go
# OVERDUE at once with a re-dispatch, not after the 4 h worker window.
DEAD = f"""## {utc(20)} · reconcile
- [Simon] merge #1877 -> open: t4b re-merging main, then queue | owner: server/t4b | when: msg:t4b-heads
- [Simon] merge #1857 -> open: t4c queues it | owner: server/t4c | when: msg:t4c
"""
os.environ["OBLIGATIONS_LIVE"] = json.dumps([
    {"address": "server/t4b", "agent": "zsh", "state": "live", "where": "merges / 1"},   # agent exited, shell left
    {"address": "server/t4c", "agent": "claude-code", "state": "live", "where": "queue / 1"}])
rows, _ = ob.collect(root, DEAD, "s1", now=T)
dead = [r for r in rows if r["id"] == "#1877"]
check(dead and dead[0]["status"] == "overdue" and "re-dispatch" in dead[0]["next"],
      f"a clause whose owner's agent is gone is OVERDUE at once with a re-dispatch: {rows}")
check([r["status"] for r in rows if r["id"] == "#1857"] == ["worker"], f"a live owner inside 4 h is left to work: {rows}")
os.environ["OBLIGATIONS_LIVE"] = json.dumps([{"address": "server/t4c", "agent": "claude-code", "state": "live", "where": "q / 1"}])
rows, _ = ob.collect(root, DEAD, "s1", now=T)
check([r["status"] for r in rows if r["id"] == "#1877"] == ["overdue"], "a terminal missing from hc ls counts as dead")
vs = [{"ts": T - 120, "ask": "merge #1877", "verdict": "open", "owner": "server/t4b", "closed": False, "breach": False},
      {"ts": T - 3600, "ask": "Slack trigger", "verdict": "none", "owner": "", "closed": False, "breach": False}]
ar = ob.ask_rows(vs, json.loads(os.environ["OBLIGATIONS_LIVE"]), T)
check([r["status"] for r in ar] == ["overdue", "overdue"], f"every open ask names a live owner, else OVERDUE: {ar}")
os.environ["OBLIGATIONS_LIVE"] = ""
check(ob.owner_alive("server/t4b", ob.live_terminals()) is None, "hc unavailable: no owner is judged dead")

# Status table (Simon, 2026-12-10: "a progress bar table of all pending tasks ... the default progress check and
# ordered by priority"): mixed priorities sort live > high > normal > low, then oldest; the bar comes from stages.
def sec(i, title, passed, total, **kw):
    return {"id": i, "title": title, "status": kw.pop("status", "doing"), "next": kw.pop("next", "build"),
            "criteria": [{"id": f"{i}-{n}", "passed": n < passed} for n in range(total)], **kw}


PLAN = {"sections": [
    sec("cleanup", "Branch cleanup", 1, 4),                                      # low by its words
    sec("ui", "Settings screen", 2, 4, priority="normal", links=[{"label": "PR", "path": "https://github.com/o/r/pull/101"}]),
    sec("walk", "Checkout walk", 3, 4, priority="live", owner="simon"),
    sec("shipped", "Shipped item", 2, 2, status="done"),
    sec("p0", "P0 login outage", 0, 8, owner="mac/t3"),                         # high by its words
]}
OBL = [{"id": "#101", "source": "ledger", "pr": "101", "item": "Settings screen PR", "next": "type merge #101",
        "status": "simon", "owner": "simon", "age_min": 40},
       {"id": "h1", "source": "handoff", "pr": "", "item": "worker report: docs ready", "next": "review it",
        "status": "overdue", "owner": "t1", "age_min": 90},
       {"id": "h2", "source": "handoff", "pr": "", "item": "worker report: copy ready", "next": "review it",
        "status": "waiting", "owner": "t1", "age_min": 5}]
rows = ob.status_rows(PLAN, OBL, None, "https://github.com/o/r")
check([r["priority"] for r in rows] == ["live", "high", "normal", "normal", "normal", "low"], f"priority order: {rows}")
check([r["id"] for r in rows] == ["walk", "p0", "h1", "ui", "h2", "cleanup"], f"oldest first within a priority, done dropped, #PR merged: {[r['id'] for r in rows]}")
ui = next(r for r in rows if r["id"] == "ui")
check(ui["simon"] and ui["state"] == "type merge #101", f"the #PR obligation folds into its plan row: {ui}")
check(ob.bar(2, 4) == "▓▓▓▓░░░░ 50%" and ob.bar(0, 8) == "░░░░░░░░ 0%" and ob.bar(3, 4) == "▓▓▓▓▓▓░░ 75%"
      and ob.bar(0, 0) == "-", "bar: 8 cells from stages done/total, '-' with no stages")
table = ob.render_status(rows, 4)
lines = table.splitlines()
check(lines[0] == "| Priority | Task | Progress | State / next step | Owner | Needs Simon? |", f"header: {lines[0]}")
check("| live | Checkout walk | ▓▓▓▓▓▓░░ 75% |" in lines[2] and lines[2].endswith("| yes |"), f"live row first: {lines[2]}")
check("[Settings screen](https://github.com/o/r/pull/101)" in table, "a task links its PR")
check(lines[-1].startswith("+2 more"), f"rows past --max collapse to +N more: {lines[-1]}")
check(ob.render_status([]) == "No pending tasks.", "empty state")

# Replay 2026-12-10: a #1923 walk link ready at 00:10 reached Simon ~40 min later, a #2032 timing verdict ~2 h later.
# A READY or BLOCKED worker report is relayed in the very next reply; the Stop hook blocks once when it is not.
rr = Path(tempfile.mkdtemp())
(rr / ".context").mkdir()
os.environ["CLAUDE_PROJECT_DIR"] = str(rr)
ob.hook({"hook_event_name": "UserPromptSubmit", "session_id": "r1", "cwd": str(rr),
         "prompt": '<hc from="box/t9">REPORT TO ORCHESTRATOR: #1923 READY: walk link https://walk.test/1923 for Simon</hc>'
                   '<hc from="box/t4">done, preserved: 0fddb7db0</hc>'})
check([r.get("relay") for r in ob.store_rows(rr)] == [True],
      f"a READY report is marked for relay, a plain done is not: {ob.store_rows(rr)}")
trr = rr / "t.jsonl"
trr.write_text("\n".join(json.dumps(e) for e in [
    {"type": "user", "timestamp": utc(1), "message": {"role": "user", "content": "<hc from=\"box/t9\">...</hc>"}},
    {"type": "assistant", "timestamp": utc(0), "message": {"content": [{"type": "text", "text": "Queued the SRE recheck."}]}}]) + "\n")
out = ob.hook({"hook_event_name": "Stop", "session_id": "r1", "cwd": str(rr), "transcript_path": str(trr)})
check('"block"' in out and "#1923" in out and "not relayed" in out, f"an unrelayed READY blocks the Stop: {out}")
check("not relayed" not in ob.hook({"hook_event_name": "Stop", "session_id": "r1", "cwd": str(rr), "transcript_path": str(trr)}),
      "the relay block fires once per result set")
check(ob.unrelayed(rr, "r1", "#1923 is ready: walk it at https://walk.test/1923", T - 120) == [],
      "a reply naming the PR or link relays it")
check(ob.unrelayed(rr, "r1", "Queued the SRE recheck.", T + 60) == [], "a report from before the last reply's turn is not re-flagged")

# Heartbeat, one case per cause of 2026-12-11 (Simon: "you really need to fix config because things keep going quiet").
hb_root = Path(tempfile.mkdtemp())
(hb_root / ".context").mkdir()
ob.store_add(hb_root, {"t": "open", "id": "phb1", "session": "hb", "source": "promise", "owner": "t1", "item": "land the config train",
                       "next": "run the land check", "pr": ""})
TOP = [{"address": "t1", "agent": "claude-code", "parent": None, "status": "working"}]


def arm_session_wake(root, sid):
    import scheduled_tasks as st
    st.on_create(root, {'session_id': sid, 'tool_input': {'cron': st.WAKE_CRON,
                 'prompt': st.wake_prompt(sid), 'recurring': True}, 'tool_response': {'id': 'wake-' + sid}})


def beat(live, subs="[]", tasks="0", land=""):
    arm_session_wake(hb_root, 'hb')
    os.environ.update(OBLIGATIONS_LIVE=json.dumps(live), OBLIGATIONS_SUBAGENTS=subs, OBLIGATIONS_TASKS=tasks,
                      OBLIGATIONS_LAND=land)
    snapshot = ob.ObligationSnapshot(hb_root, "hb", "t1").observe()
    snapshot.screens.update({t['address']: ('Working (esc to interrupt)' if t.get('status') == 'working' else '›') for t in live})
    return ob.heartbeat(hb_root, "hb", "t1", snapshot=snapshot)


# a branch queued after hours with no landing is not stuck on arrival; one waiting past 2x p95 is
QA = ob._queue_age
OLD = [{"at": "2026-12-12T12:36:52+07:00"}]
LAST = ob._local("2026-12-12T12:36:52+07:00")
check(QA([{"enqueued_at": LAST + 9300}], OLD, LAST + 9350) == 50, "queued 50 s ago after a quiet stretch: age 50 s")
check(QA([{"enqueued_at": LAST + 60}], OLD, LAST + 9000) == 9000 - 60, "queued long ago with no landing since: stuck")
check(QA([{"enqueued_at": LAST - 600}], OLD, LAST + 100) == 100, "a landing after the enqueue resets the clock")
check(QA([{}], [], 1000.0) == float("inf"), "no landing and no enqueue time: never")


def kinds(hb):
    return [re.match(r"[A-Z][A-Z ]*[A-Z]", x).group(0) for x in hb["findings"]]


# 5. the orchestrator handed over and stopped driving: open asks, nothing moving
h = beat(TOP)
check(kinds(h) == ["NOTHING MOVING"], f"open ask with nothing moving is a finding: {h['findings']}")
check(ob.heartbeat_gate(hb_root, "hb", "Handed over; all good.") != "", "the Stop is blocked while nothing moves")
fresh_case('hb')
check(ob.heartbeat_gate(hb_root, "hb", "Action needed: approve the prod write for #12\n- rest") != "",
      "an unrelated Action needed cannot excuse the open config task")
fresh_case('hb')
check(ob.heartbeat_gate(hb_root, "hb", "No action needed\n- done") != "", "'No action needed' is not a surfaced step")
check(kinds(beat(TOP, tasks="1")) == [], "a background task writing output counts as moving")
# 1. workers finished, sat at done, nobody reassigned them
h = beat(TOP + [{"address": "t2", "agent": "codex", "parent": "t1", "status": "done", "name": "pr-1-ship"},
                {"address": "t3", "agent": "claude-code", "parent": "t2", "status": "working", "name": "sub"}])
check(kinds(h) == ["IDLE WORKER"] and "t2 (pr-1-ship)" in h["findings"][0],
      f"a done child (grandchildren count as movers) beside open asks is IDLE WORKER: {h['findings']}")
# 4. a subagent stalled waiting on a background job
h = beat(TOP, subs=json.dumps([{"agent": "abc12345", "verdict": "STALLED", "description": "suite wait", "age_min": 21}]),
         tasks="1")
check(kinds(h) == ["STALLED SUBAGENT"], f"a silent subagent is a finding even while other work moves: {h['findings']}")
# 3. the config land queue stalled behind a hung suite lock
check(kinds(beat(TOP, tasks="1", land=json.dumps([["config-update/a", "config-update/b"], 3 * ob.SUITE_P95_S])))
      == ["LAND QUEUE STUCK"], "no landing for over 2x the suite p95 with branches queued is a finding")
check(kinds(beat(TOP, tasks="1", land=json.dumps([["config-update/a"], ob.SUITE_P95_S]))) == [],
      "a queue inside 2x p95 is fine")
# 2. draft mode held every check with the exit word asked only in chat
ob._stop_mark("hb").unlink(missing_ok=True)
fresh_case('hb')
(hb_root / ".context" / "x-plan.md").write_text("# Plan\n## Draft queue\n- move the X\n- pad the card\n## Done\n- a\n")
h = beat(TOP, tasks="1")
check(kinds(h) == ["DRAFT HOLD"] and "2 change(s)" in h["findings"][0], f"draft rows are a hold: {h['findings']}")
check(ob.heartbeat_gate(hb_root, "hb", "Moved the X.") != "", "a draft hold not surfaced blocks the Stop")
fresh_case('hb')
check(ob.heartbeat_gate(hb_root, "hb", "**Action needed: type implement to run the held checks**") != "",
      "surfacing a hold alone cannot excuse agent-doable work")
# 2b. a logged merge order releases its PR's draft rows (2026-12-11: orders for #2116, #2121, #2128 and #2129 sat
# behind DRAFT HOLD for hours while every reply asked Simon to type implement)
import decision_ledger as _dl  # noqa: E402
import human_record as _hr  # noqa: E402
(hb_root / ".context" / "x-plan.md").write_text("# Plan\n## Draft queue\n- #2128 run the gate\n- #2116 pad the card\n")
_dl.append(hb_root, {"t": "decision", "id": "dm2128", "action": "merge", "target": "2128", "quote": "merge #2128",
                     "session": "hb"})
h = beat(TOP, tasks="1")
check(kinds(h) == ["MERGE ORDERED", "DRAFT HOLD"] and "#2128" in h["findings"][0] and "1 change(s)" in h["findings"][1],
      f"a merge-ordered PR leaves the draft hold and is driven to merged: {h['findings']}")
fresh_case('hb')
check(ob.heartbeat_gate(hb_root, "hb", "**Action needed: type implement to run the held checks**") != "",
      "asking him to type implement does not excuse a merge-ordered PR")
# 2c. an exit Simon typed in another session (any host) releases the rest
_tr = hb_root / "simon-a.jsonl"
_tr.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "implement"},
                           "origin": {"kind": "human"}, "timestamp": "2026-12-11T10:00:00Z"}) + "\n")
_hr.log("simonA", "exit", "implement", str(_tr), "claude")
h = beat(TOP, tasks="1")
check(kinds(h) == ["MERGE ORDERED", "DRAFT RELEASED"] and "1 queued change(s)" in h["findings"][1],
      f"an exit typed in another session releases the draft hold: {h['findings']}")
(hb_root / ".context" / "x-plan.md").write_text("# Plan\n## Draft queue\n- move the X\n- pad the card\n## Done\n- a\n")
# An unchanged set gives up after three interventions and records the miss.
(hb_root / ".context" / "x-plan.md").unlink()
os.environ["OBLIGATIONS_TASKS"] = "0"
ob.store_add(hb_root, {"t": "open", "id": "cap-task", "session": "cap", "source": "promise", "owner": "t1",
                       "item": "finish cap task", "next": "finish it", "pr": ""})
got = [ob.heartbeat_gate(hb_root, "cap", "quiet") != "" for _ in range(5)]
check(got == [True, False, False, False, False], f"one refusal then same-state admission: {got}")
# a worker (a Herdr terminal with a parent) is driven, not a driver: no heartbeat for it
os.environ["OBLIGATIONS_LIVE"] = json.dumps(TOP + [{"address": "t9", "agent": "claude-code", "parent": "t1"}])
check(ob.heartbeat(hb_root, "w", "t9")["findings"] == [], "a worker session gets no heartbeat findings")
for k in ("OBLIGATIONS_SUBAGENTS", "OBLIGATIONS_TASKS", "OBLIGATIONS_LAND"):
    os.environ.pop(k, None)
os.environ["OBLIGATIONS_LIVE"] = ""

# Closing questions (2026-12-09 and 2026-12-10 replays): a go-or-hold or do-it-yourself ask on authorized work, and a fork with
# no pick, are flagged; asks that must stay, a recommendation, quoted drafts and background turns pass.
for q in ("Should I install the fa4fc4b build on both phones now, or would you rather install it yourself?",
          "Run the fold now (yes / not yet)?", "Action needed: say whether I should install the build on both phones",
          "Action needed: fix the confirmed bugs now, or hold?",
          "Should I use the bottom sheet or the dialog?"):
    check(ob.closing_asks("Done.\n" + q) != [], f"flagged: {q}")
for q in ("Should I uninstall the Play Store app from your Samsung, yes or no?", "Say yes and I run the production migration now, or hold?",
          "Should I run the 4 paid SELECTs now, or hold?", "Should I send the DM to the reviewer now, or hold?",
          "Should I merge their PR now, or hold?", "Should I run the Deploy TLDR step now, or hold?",
          "Should I deploy to the shared TEST env now, or hold?", "Should I log in as the QA user now, or hold?",
          "Should I delete the branch now, or hold?", "Did the 229 release upload and save, or did you hit an error?",
          "Action needed: approve the production migration",
          # a merge or store release can carry a session hold the hook cannot see ("nothing merges without my word")
          "Should I merge #3295, then #945, and upload build 229 now, or hold?", "Action needed: merge now, or hold?"):
    check(ob.closing_asks(q) == [], f"exempt or not a question: {q}")
check(ob.closing_asks("I recommend the weight-only build.\nBuild it, or should we keep weight-only?") == [], "a fork with a recommendation passes")
check(ob.closing_asks("Should I use A or B? Recommended: A, it is the iPhone behaviour.") == [], "Recommended: passes a fork")
check(ob.closing_asks("Here is the draft:\n> Should I merge now, or hold?\n```\nShould I merge now, or hold?\n```\nSent.") == [],
      "quoted drafts and fences are stripped")
check(ob.closing_asks("Should I fix the bugs now, or hold? I recommend fixing them.") != [], "go-or-hold is flagged even beside a recommendation")
check(ob.action_surfaced("Action needed: say whether I should install the build") is False, "a flagged Action needed line surfaces nothing")
check(ob.action_surfaced("Action needed: tap Install on your phone") is True, "a real Action needed line surfaces")
check(ob.action_surfaced("Action needed: approve the production migration") is True, "an exempt ask stays a surfaced action")
cq = Path(tempfile.mkdtemp())
(cq / ".context").mkdir()
def stop(sid, prompt, reply, **kw):
    f = cq / f"{sid}.jsonl"
    f.write_text("\n".join(json.dumps(e) for e in [
        {"type": "user", "timestamp": utc(1), "message": {"role": "user", "content": prompt}},
        {"type": "assistant", "timestamp": utc(0), "message": {"content": [{"type": "text", "text": reply}]}}]) + "\n")
    return ob.hook({"hook_event_name": "Stop", "session_id": sid, "cwd": str(cq), "transcript_path": str(f),
                    "last_assistant_message": reply, **kw})
ASK = "Built.\nShould I fix the 5 confirmed bugs now, or hold?"
out = stop("q1", "go ahead", ASK)
check('"block"' in out and "fix the 5 confirmed bugs" in out, f"the Stop hook flags a go-or-hold ask once: {out}")
_r = stop("q1", "go ahead", ASK)
check("ends with a question" not in _r, f"a repeat of the same reply is never blocked twice: {_r[:300]}")
check("ends with a question" not in stop("q2", "go ahead", ASK, stop_hook_active=True), "a stop_hook_active continuation is never blocked")
check("ends with a question" not in stop("q3", '<hc from="box/t9">REPORT: done</hc>', ASK), "a background-event turn is never flagged")
os.environ["AGENT_DELEGATED_WORKER"] = "1"
check("ends with a question" not in stop("q4", "go ahead", ASK), "a delegated worker is never flagged")
os.environ.pop("AGENT_DELEGATED_WORKER")

# 12 Dec: every obligation has its own evidence, on every Stop, and facts reconcile without manual closes.
from unittest.mock import patch
import scheduled_tasks as sched
import worker_liveness as wl


def fixture(item='review #2261', owner='t9', **extra):
    fresh_case('strict')
    r = Path(tempfile.mkdtemp())
    ob._stop_mark('strict').unlink(missing_ok=True)
    (r / '.context').mkdir()
    os.environ['CLAUDE_PROJECT_DIR'] = str(r)
    ob.store_add(r, {'t': 'open', 'id': 'work', 'owner': owner, 'session': 'strict',
                     'source': 'promise', 'item': item, 'next': 'finish the review', 'pr': '2261', **extra})
    return r


def snap(r, terms=(), prs=None):
    arm_session_wake(r, "strict")
    with patch.dict(os.environ, OBLIGATIONS_LIVE=json.dumps(list(terms)), OBLIGATIONS_PR_STATES=json.dumps(prs or {})):
        return ob.ObligationSnapshot(r, 'strict', 't1', now=T).observe()


IDLE = {'address': 't9', 'agent': 'codex', 'state': 'live', 'status': 'done', 'parent': 't1'}
BUSY = {**IDLE, 'status': 'working'}
with patch.object(ob, 'refused_config', return_value=[]):
    r = fixture()
    s = snap(r, [IDLE])
    for _ in range(1):
        reason = ob.continuation_gate(s, 'No action needed. #2261 owner t9 ETA 21:10')
        check('t9 idle' in reason and 'work' in reason and 'hc send t9' in reason,
              'idle worker with open PR produces its named refusal and next action')
    s = snap(r, [BUSY]); s.screens['t9'] = '› Ask Codex to do anything\nWorking (3s • esc to interrupt)'
    check(ob.continuation_gate(s, '#2261 owner t9 ETA 21:10') == '', f'busy worker proven by worker_liveness plus item ETA allows: {ob.continuation_gate(s, chr(35)+"2261 owner t9 ETA 21:10")}')
    fresh_case('strict')
    check('work' in ob.continuation_gate(s, '#2261 running'), 'no item ETA refuses')
    s.screens['t9'] = '› Ask Codex to do anything'
    fresh_case('strict')
    check(ob.continuation_gate(s, '#2261 ETA 21:10') == '', 'a live owner with a future ETA may wait on its own background job')
    ob.store_add(r, {'t': 'open', 'id': 'other', 'owner': 't1', 'session': 'strict', 'source': 'promise',
                     'item': 'finish unrelated task', 'next': 'do it', 'pr': ''})
    s = snap(r, [BUSY]); s.screens['t9'] = 'Working (1s • esc to interrupt)'
    s.turn_id='other-obligation'
    check('other' in ob.continuation_gate(s, '#2261 ETA 21:10'), 'one busy worker cannot cover another obligation')
    r = fixture(owner='simon')
    s = snap(r)
    check(ob.continuation_gate(s, 'Action needed: approve #2261 production write') == '', f'all Simon-only items named allows: {ob.continuation_gate(s, "Action needed: approve #2261 production write")}')
    check(ob.continuation_gate(s, 'Action needed: approvals\n\n1. Approve #2261 production write') == '',
          'CommonMark blank line before the named action list remains inside the block')
    fresh_case('strict')  # independent negative delivery case
    check('work' in ob.continuation_gate(s, 'Action needed: approve #9999'), 'unrelated Action needed cannot waive an item')
    fresh_case('strict')
    check('work' in ob.continuation_gate(s, 'Action needed: approve #9999\n\n#2261 is waiting'), 'naming outside Action needed block refuses')
    ob.store_add(r, {'t': 'open', 'id': 'foreign', 'owner': 't2', 'session': 'another-session',
                     'source': 'promise', 'item': 'other session task', 'next': 'preserve', 'pr': ''})
    check(len(snap(r).rows) == 1, 'other sessions stored obligations stay outside this Stop')

    # An armed cron must match the item, the session and a live CronList mirror.
    r = fixture(task_id='cron1', pr='')
    task = {'id': 'cron1', 'job_id': 'cron1', 'session': 'strict', 'armed_session': 'strict',
            'listed_session': 'strict', 'status': 'pending', 'cron': '* * * * *', 'recurring': True,
            'created': dt.datetime.now().isoformat(), 'prompt': 'readout', 'last_fired': None}
    clock_before = os.environ.get('SCHEDULED_TASKS_NOW')
    os.environ['SCHEDULED_TASKS_NOW'] = task['created']  # This case observes before its next minute, regardless of wall time.
    sched.save(r, [task])
    s = snap(r)
    check(ob.continuation_gate(s, '') == '', f'armed CronList-mirrored cron allows: {ob.continuation_gate(s, "")}')
    linked_note = {"id":"work","reason":"scheduled: task cron1 runs tomorrow"}
    check(ob.armed_wake(linked_note,s), "a recorded scheduling note links an armed task")
    check(not ob.armed_wake({**linked_note, "reason":"scheduled: task cron12 runs tomorrow"},s),
          "a similar identifier cannot borrow coverage")
    sched.save(r, [{**task, 'listed_session': None}])
    check('work' in ob.continuation_gate(snap(r), ''), 'persisted unmirrored cron refuses')
    sched.on_list(r, {'session_id': 'strict', 'tool_response': {'jobs': [{'id': 'cron1'}]}})
    check(ob.continuation_gate(snap(r), '') == '', f'CronList hook supplies live mirror evidence: {ob.continuation_gate(snap(r), "")}')
    sched.on_list(r, {'session_id': 'strict', 'tool_response': {'jobs': []}})
    fresh_case('strict')
    check('work' in ob.continuation_gate(snap(r), ''), 'missing CronList job clears old proof')
    if clock_before is None:
        os.environ.pop('SCHEDULED_TASKS_NOW', None)
    else:
        os.environ['SCHEDULED_TASKS_NOW'] = clock_before

    # PR reconciliation writes evidence, repoints the exact head and is idempotent.
    for state in ('MERGED', 'CLOSED'):
        r = fixture()
        s = snap(r, prs={'2261': {'state': state, 'headRefOid': 'a' * 40, 'url': 'https://example.test/pr/2261'}})
        ob.reconcile_obligations(s)
        check(not s.rows and state in ob.store_rows(r)[-1]['evidence'], f'{state} PR closes with evidence')
        before = len(ob.store_rows(r)); ob.reconcile_obligations(s)
        check(len(ob.store_rows(r)) == before, 'reconciliation adds no repeated closure')
    r = fixture(head='a' * 40, next='review ' + 'a' * 40)
    s = snap(r, prs={'2261': {'state': 'OPEN', 'headRefOid': 'b' * 40}})
    ob.reconcile_obligations(s)
    check(s.rows[0]['head'] == 'b' * 40 and 'b' * 40 in s.rows[0]['next'], 'moved PR head repoints next action')
    before = len(ob.store_rows(r)); ob.reconcile_obligations(s)
    check(len(ob.store_rows(r)) == before, 'unchanged head does not fake progress')
    r = fixture('smoke after deploy #2261')
    s = snap(r, prs={'2261': {'state': 'MERGED'}}); ob.reconcile_obligations(s)
    check(len(s.rows) == 1, 'merge triggers a post-deploy smoke but does not prove its runtime result')

    # A firing without a posted result remains open; a posted result closes both linked rows.
    r = fixture('readout', task_id='cron1', pr='')
    fired = dt.datetime.fromtimestamp(T - 1).isoformat()
    sched.save(r, [{**task, 'status': 'done', 'last_fired': fired, 'result': None}])
    s = snap(r); ob.reconcile_obligations(s)
    check(len(s.rows) == 2, 'fired cron without a result cannot silently vanish')
    sched.save(r, [{**task, 'status': 'done', 'last_fired': fired, 'result': 'PASS https://example.test/result',
                    'result_at': dt.datetime.fromtimestamp(T).isoformat()}])
    s = snap(r); ob.reconcile_obligations(s)
    check(not s.rows and 'task cron1 fired' in ob.store_rows(r)[-1]['evidence'], 'fired task with result closes readout')

    for terms in ([], [{**IDLE, 'state': 'ended'}], [{**IDLE, 'agent': 'zsh'}]):
        r = fixture(); s = snap(r, terms); ob.reconcile_obligations(s)
        check(s.rows[0]['owner'] == 't1' and 're-dispatch' in s.rows[0]['next'], 'ended or retired owner re-owned to orchestrator')
    r = fixture(); s = snap(r); s.terms = None; ob.reconcile_obligations(s)
    check(s.rows[0]['owner'] == 't9', 'unknown terminal inventory does not declare an owner dead')
    report = '<hc from="t9">REPORT TO ORCHESTRATOR: item: work | #2261 READY at ccccccc</hc>'
    ob.reconcile_obligations(s, report)
    check(len(s.rows) == 1 and 'ccccccc' in s.rows[0]['next'] and s.rows[0]['owner'] == 't1', 'worker report updates its named item')
    ob.record_handoffs(r, report, 'strict')
    check(len(ob.collect(r, '', 'strict', facts={})[0]) == 1, 'named worker report creates no duplicate obligation')

# Refused branch: real queue-history and branch-record fixture, no touches to live branch state.
r = fixture()
common = r / 'git-common'; (common / 'agent-config-branches').mkdir(parents=True)
(common / 'agent-config-land-history.jsonl').write_text(json.dumps({'branch': 'config-update/refused', 'result': 'blocked'}) + '\n')
(common / 'agent-config-branches' / 'refused.json').write_text(json.dumps(
    {'branch': 'config-update/refused', 'session': 'strict', 'status': 'blocked', 'note': 'check failed'}))
s = snap(r); s.rows = []; del s.refused
with patch.object(s, 'read', return_value=str(common)):
    reason = ob.continuation_gate(s, 'No action needed')
    check('config-update/refused' in reason and 'enqueue again' in reason, 'refused config branch refuses Stop immediately')
    s.sid = 'other'
    check(ob.continuation_gate(s, '') == '', 'another session refused branch is preserved')
    record_path = common / 'agent-config-branches' / 'refused.json'
    record = json.loads(record_path.read_text()); record['queued_by'] = 'other'; record_path.write_text(json.dumps(record))
    check('config-update/refused' in ob.continuation_gate(s, ''), 'the actual queue submitter is responsible even when another session drafted')

# Prompt, Stop and explicit heartbeat reconcile facts.
for ev in ('UserPromptSubmit', 'Stop'):
    r = fixture()
    if ev == 'Stop':
        with patch.dict(os.environ,OBLIGATIONS_PR_STATES=json.dumps({'2261':'OPEN'}),OBLIGATIONS_LIVE='[]'):
            ob.hook({'hook_event_name':'Stop','session_id':'strict','cwd':str(r),'stop_hook_active':False,
                     'last_assistant_message':'Unchanged.'})
    with patch.dict(os.environ, OBLIGATIONS_PR_STATES=json.dumps({'2261': 'MERGED'}), OBLIGATIONS_LIVE='[]'):
        ob.hook({'hook_event_name': ev, 'session_id': 'strict', 'cwd': str(r), 'stop_hook_active': True,
                 'last_assistant_message': 'No action needed'})
        check(ob.store_state(r)[0]['work']['state'] == ('closed' if ev == 'Stop' else 'open'), ev + ' checks PRs only at Stop')
r = fixture()
with patch.dict(os.environ, OBLIGATIONS_PR_STATES=json.dumps({'2261': 'MERGED'}), OBLIGATIONS_LIVE='[]'):
    ob.heartbeat(r, 'strict', 't1')
    check(ob.store_state(r)[0]['work']['state'] == 'closed', 'heartbeat reconciles merged PR')
r = fixture()
with patch.dict(os.environ, OBLIGATIONS_LIVE=json.dumps([IDLE])), patch.object(ob, 'refused_config', return_value=[]):
    out = ob.hook({'hook_event_name': 'Stop', 'session_id': 'strict', 'cwd': str(r), 'stop_hook_active': True})
    check(out == '', 'first active continuation without a prior baseline allows unchanged work')
# A self-owned item ("t1", the default owner of a scheduled task) is not judged by an unrelated Herdr terminal
# addressed t1 (2026-12-13: a session holding an armed one-shot was blocked because the orchestrator went idle).
r = fixture(owner='t1')
with patch.dict(os.environ, OBLIGATIONS_LIVE=json.dumps([{**IDLE, 'address': 't1'}])), \
        patch.object(ob, 'refused_config', return_value=[]):
    out = ob.hook({'hook_event_name': 'Stop', 'session_id': 'strict', 'cwd': str(r), 'stop_hook_active': True})
    check('idle with open work' not in out, f'a self owner is not an idle terminal t1: {out}')
# Snapshot deadlines apply to all subprocess probes together.
s = snap(r); s.deadline = time.monotonic() - 1
with patch.object(ob.subprocess, 'run', side_effect=AssertionError('probe after deadline')):
    check(s.read(['hc', 'ls']) is None, 'exhausted budget starts no probe')
check(wl.inspect_terminal(BUSY, '›\nWorking (1s • esc to interrupt)')['verdict'] == 'RUNNING', 'Codex input prompt while busy is allowed')
check(wl.inspect_terminal(BUSY, '›')['verdict'] == 'STALLED', 'idle input prompt with stale status refuses')

# Review regressions: an Agent-tool owner is not a missing Herdr terminal.
r = fixture(owner='agent-live')
s = snap(r)
with patch.dict(os.environ, OBLIGATIONS_SUBAGENTS=json.dumps([
        {'agent': 'live', 'verdict': 'RUNNING', 'last_at': dt.datetime.fromtimestamp(T).isoformat()}])):
    ob.reconcile_obligations(s)
    check(s.rows[0]['owner'] == 'agent-live', 'Agent-tool owner is not re-owned by the Herdr inventory')
    with patch.object(ob, 'turn_window', return_value=(T - 1, '')), patch.object(ob, 'refused_config', return_value=[]):
        check(ob.continuation_gate(s, '#2261 ETA 21:10') == '', 'live Agent-tool worker this turn with ETA allows')
# A result is a named finding with evidence after the firing, never a progress note.
r = fixture('readout', pr='', task_id='cron1')
sched.save(r, [{**task, 'status': 'done', 'last_fired': dt.datetime.fromtimestamp(T - 1).isoformat()}])
with patch.dict(os.environ, SCHEDULED_TASKS_NOW=dt.datetime.fromtimestamp(T).isoformat()):
    sched.on_result(r, 'strict', 'Starting the readout; still running', T - 2)
    check(not sched.load(r)[0].get('result'), 'starting note never closes fired task')
    for progress in ('tests running', 'in progress', 'queued', 'not complete'):
        sched.on_result(r, 'strict', 'Task cron1 result: ' + progress + ' | evidence: https://example.test/job', T - 2)
        check(not sched.load(r)[0].get('result'), 'nonterminal result remains open: ' + progress)
    sched.on_result(r, 'strict', 'Task cron1 result: still running | evidence: https://example.test/job', T - 2)
    check(not sched.load(r)[0].get('result'), 'named progress note also never closes fired task')
    sched.on_result(r, 'strict', 'Task cron1 result: PASS | evidence: https://example.test/result', T - 2)
    check('PASS' in sched.load(r)[0]['result'], 'firing turn explicit result with evidence is recorded')
# A result posted in a LATER turn still closes the firing (2026-12-13: a background export finished after the firing
# turn ended, and CronList had cleared armed_session once the one-shot left the listing; the row stayed open for good).
r = fixture('readout', pr='', task_id='cron1')
sched.save(r, [{**task, 'armed_session': None, 'status': 'done', 'last_fired': dt.datetime.fromtimestamp(T - 3600).isoformat()}])
with patch.dict(os.environ, SCHEDULED_TASKS_NOW=dt.datetime.fromtimestamp(T).isoformat()):
    sched.on_result(r, 'strict', 'Task cron1 result: FAIL 6 of 8 archived | evidence: export log', T - 2)
    check('FAIL' in (sched.load(r)[0].get('result') or ''), 'later-turn result from the creating session is recorded')
    sched.save(r, [{**task, 'session': 'other', 'armed_session': None, 'status': 'done',
                    'last_fired': dt.datetime.fromtimestamp(T - 3600).isoformat()}])
    sched.on_result(r, 'strict', 'Task cron1 result: PASS | evidence: log', T - 2)
    check(not sched.load(r)[0].get('result'), 'another session cannot post the result')
# A self-owned item whose job this session is running passes Stop with an item ETA and the armed session wake.
r = fixture(owner='t1', pr='')
s = snap(r)
with patch.object(ob, 'refused_config', return_value=[]):
    check(ob.continuation_gate(s, 'work: export running, ETA '+FUTURE_ETA) == '', 'self owner with item ETA and armed wake allows')
    fresh_case('strict')
    check('work' in ob.continuation_gate(s, 'work: export running'), 'self owner without a recorded ETA refuses')
    (r / '.context' / 'scheduled-tasks.json').unlink()
    fresh_case('strict')
    check('work' in ob.continuation_gate(s, 'work: export running, ETA '+FUTURE_ETA), 'self owner with ETA but no wake refuses')
check(wl.inspect_terminal(BUSY, 'Old output: Working (1s • esc to interrupt)\n\n› Ask Codex to do anything')['verdict'] == 'STALLED',
      'quoted old busy text cannot hide the current idle prompt')
# Event listeners require exact executable, same native agent ancestry and repo target.
r = fixture(); s = snap(r)
origin = 'https://github.com/example/project.git\n'
processes = f'{os.getpid()} 500 python\n123 500 gh\n500 1 codex\n'

def process_read(command, *args, **kw):
    if command[:3] == ['ps', '-p', '123']:
        return '/usr/bin/gh Sat Dec 12 20:00:00 2026 gh event listen --repo example/project'
    if command[:2] == ['ps', '-A']:
        return processes
    return origin
with patch.object(s, 'read', side_effect=process_read):
    check(bool(ob._listener_identity(123, s)), 'same session gh event listener for exact repo has proof')
with patch.object(s, 'read', return_value='python Sat Dec 12 20:00:00 2026 python helper.py gh event listen --repo example/project'):
    check(ob._listener_identity(123, s) is None, 'argument text in a non-gh process is not a listener')
with patch.object(s, 'read', side_effect=lambda c, *a, **k: process_read(c, *a, **k).replace('--repo example/project', '--repo unrelated/project')):
    check(ob._listener_identity(123, s) is None, 'unrelated repository cannot arm this obligation')
with patch.object(s, 'read', side_effect=lambda c, *a, **k: process_read(c, *a, **k).replace('123 500 gh', '123 600 gh\n600 1 codex')):
    check(ob._listener_identity(123, s) is None, 'another native session listener cannot arm this obligation')
with patch.object(s, 'read', side_effect=lambda c, *a, **k: process_read(c, *a, **k).replace('123 500 gh', '123 600 gh\n600 500 codex')):
    check(ob._listener_identity(123, s) is None, 'nested sibling worker cannot borrow orchestrator listener proof')
s.rows[0]['wake'] = {'kind': 'gh-event', 'pid': 123, 'identity': 'same', 'expires': T + 5}
with patch.object(ob, '_listener_identity', return_value='different'):
    check(not ob.armed_wake(s.rows[0], s), 'reused PID with different birth cannot supply a wake')
# A slow root lookup uses the same deadline as the snapshot, not another six seconds.
r = fixture()
clock = [100.0]
real_root = ob._root

def slow_root(cwd):
    clock[0] += 5
    return real_root(cwd)
with patch.object(ob.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(ob, '_root', side_effect=slow_root), \
        patch.object(ob.ObligationSnapshot, 'observe', autospec=True, side_effect=lambda s: s) as obs, \
        patch.object(ob, 'continuation_gate', return_value='refuse'):
    ob.hook({'cwd': str(r), 'session_id': 'strict', 'hook_event_name': 'Stop', 'stop_hook_active': False})
    check(obs.call_args[0][0].deadline == 106.0, 'root lookup time is inside the shared snapshot deadline')
# Untagged legacy notes remain visible; tagged notes from another session never join this gate.
text = '## 2026-12-12T12:00:00Z · reconcile\n<!-- session: another -->\n- foreign -> open: preserve | owner: t8\n'
check(ob.ledger_items(text, T, True, 'strict')[0] == [], 'tagged foreign ledger notes are excluded')

r = fixture(); (r / ob.STORE).unlink()
(r / '.context' / 'intent-ledger.md').write_text('## ' + utc(1) + ' · reconcile\n- incomplete claim -> done: done | owner: t9\n')
s = snap(r, [IDLE])
check(any('evidence' in x['next'] for x in s.rows), 'delegated done without evidence stays open in the new gate')
# t1 review: scoped gates, compact human asks and bounded recovery.
with patch.object(ob, 'refused_config', return_value=[]):
    r = fixture(owner='simon')
    (r / ob.STORE).unlink()
    for i in range(58):
        ob.store_add(r, {'t': 'open', 'id': 'old-human-' + str(i), 'owner': 'simon', 'source': 'promise',
                         'item': 'old human ask ' + str(i), 'next': 'Simon decides', 'pr': ''})
    five_lines = ('Action needed: review your pending decisions.\n'
                  '- Older asks remain recorded.\n'
                  '- The list retains the exact item and next step.\n'
                  '- No repeated decisions needed.\n'
                  '- Reply on the item you choose.')
    s = snap(r)
    check(len(s.rows) == 58 and ob.continuation_gate(s, five_lines) == '',
          '58 legacy Simon rows plus a five-line Action needed block allow')
    ob.store_add(r, {'t': 'open', 'id': 'new-human', 'session': 'strict', 'owner': 'simon', 'source': 'promise',
                     'item': 'approve new production write', 'next': 'approve it', 'pr': ''})
    s = snap(r)
    check('new-human' in ob.continuation_gate(s, five_lines), 'new human steps need their actual reply words, not a command pointer')
    named = 'Action needed: reply yes for new-human production write.'
    check(ob.continuation_gate(s, named) == '', 'named reply words deliver the new human step')
    check(ob.continuation_gate(s, 'Unchanged.') == '',
          'acknowledged old and new Simon asks need no reprinted block')
    r = fixture(next="waiting on Simon's #2261 phone walk")
    s = snap(r, [IDLE])
    check(ob.continuation_gate(s, 'Action needed: complete the #2261 phone walk') == '',
          'idle terminal whose PR waits on Simon is human-blocked, not actionable idle work')
    # Legacy agent rows stay outside this session until a session-tagged update touches them.
    r = fixture(); (r / ob.STORE).unlink()
    ob.store_add(r, {'t': 'open', 'id': 'legacy', 'owner': 't9', 'source': 'promise',
                     'item': 'legacy agent work', 'next': 'finish it', 'pr': ''})
    s = snap(r, [IDLE]); ob.reconcile_obligations(s)
    check(ob.continuation_gate(s, '') == '' and len(ob.store_rows(r)) == 1,
          'untagged legacy work neither blocks this session nor gets auto-reowned by it')
    ob.store_add(r, {'t': 'update', 'id': 'legacy', 'session': 'strict', 'changes': {'next': 'resume this work'}})
    s = snap(r, [IDLE])
    check('legacy' in ob.continuation_gate(s, ''), 'session-tagged touch puts legacy work inside the gate')
    # Simultaneous notes cannot borrow another note's session by sharing its timestamp.
    stamp = utc(1)
    text = ('## ' + stamp + ' · reconcile\n- anonymous legacy -> open: preserve | owner: t9\n'
            '## ' + stamp + ' · reconcile\n<!-- session: strict -->\n- current ask -> open: finish | owner: t1\n')
    rows = ob.ledger_items(text, T, True, 'strict')[0]
    check({x['id']: x['session'] for x in rows} == {'anonymous legacy': '', 'current ask': 'strict'},
          'same-timestamp notes keep exact section provenance')
    # Changing instructions for the same IDs must not reset the refusal cap.
    r = fixture(); s = snap(r, [IDLE])
    verdicts = []
    for attempt in range(4):
        s.rows[0]['item'] = f'work, ETA {attempt}'
        s.rows[0]['next'] = f'new action {attempt}'
        verdicts.append(bool(ob.continuation_gate(s, 'No action needed')))
    check(verdicts == [True, False, False, False], 'at most one visible block per input turn despite follow-up changes')

    # Repeated unchanged state is admitted after one nudge, without a fabricated KPI miss.
    r = fixture(); s = snap(r, [IDLE])
    before_misses=len([e for e in ob.events() if e.get('kind')=='stop-miss'])
    verdicts=[bool(ob.continuation_gate(s,'No action needed')) for _ in range(4)]
    check(verdicts==[True,False,False,False],'one refusal per unchanged state per input turn')
    check(len([e for e in ob.events() if e.get('kind')=='stop-miss'])==before_misses,
          'deduplicated unchanged guidance never logs a give-up KPI miss')

r = fixture(); s = snap(r, [IDLE])
with patch.object(ob, 'refused_config', return_value=[]):
    for _ in range(3): ob.continuation_gate(s, '')
    rows = s.rows; s.rows = []
    check(ob.continuation_gate(s, '') == '', 'resolved finding set clears its intervention count')
    s.rows = rows
    s.turn_id='reopened'
    check('new or changed' in ob.continuation_gate(s, ''), 'reopened work receives a new bounded intervention set')
r = fixture(); (r / ob.STORE).unlink()
ob.store_add(r, {'t': 'open', 'id': 'manual-touch', 'owner': 't9', 'source': 'promise',
                 'item': 'legacy manually blocked ask', 'next': 'finish it', 'pr': ''})
import subprocess as _sp
p = _sp.run([sys.executable, str(Path(ob.__file__)), 'block', 'manual-touch', 'Simon phone walk',
             '--owner', 'simon', '--session', 'strict', '--root', str(r)], capture_output=True, text=True)
check(p.returncode == 0 and ob.store_state(r)[0]['manual-touch'].get('touched_session') == 'strict',
      'manual block CLI records which session touched the legacy ask')
s = snap(r)
with patch.object(ob, 'refused_config', return_value=[]):
    check('manual-touch' in ob.continuation_gate(s, ''), 'manually re-dated Simon ask requires naming this session')
    check(ob.continuation_gate(s, 'Action needed: finish manual-touch phone walk') == '',
          'named manually re-dated Simon ask permits Stop')
# A failed queue-ownership probe is diagnostic text, never another item ID.
r = fixture(); s = snap(r, [IDLE])
verdicts = []
for attempt in range(4):
    refusal = ['config queue ownership unavailable; next: inspect queue'] if attempt % 2 else []
    with patch.object(ob, 'refused_config', return_value=refusal):
        verdicts.append(bool(ob.continuation_gate(s, 'No action needed')))
check(verdicts == [True, False, False, False], f'repeated queue-unknown evidence is reported only once in the turn: {verdicts}')
r = fixture(); s = snap(r, [IDLE])
verdicts = []
for attempt in range(4):
    refusal = (['config queue ownership unavailable; next: inspect queue'] if attempt % 2 else
               [f'config-update/refused: changed reason {attempt}'])
    with patch.object(ob, 'refused_config', return_value=refusal):
        verdicts.append(bool(ob.continuation_gate(s, 'No action needed')))
check(verdicts == [True, False, False, False], f'changed branch reasons are new evidence; repeated unknown evidence stays quiet: {verdicts}')
with patch.object(ob, 'refused_config', return_value=[]):
    check(ob.continuation_gate(s, '') == '', 'verified empty queue removes branch findings without repeating unchanged work')

# An already-active continuation with no prior local marker seeds its baseline without remote probes.
r=fixture();mark_path=Path(_T)/'early-stop-mark.json'
with patch.object(ob,'_stop_mark',return_value=mark_path), patch.object(ob,'refused_config',return_value=[]), \
        patch.object(ob.ObligationSnapshot,'observe',side_effect=TimeoutError('probe must not run')) as observe:
    out=ob.hook({'hook_event_name':'Stop','stop_hook_active':True,'session_id':'strict','cwd':str(r),
                 'last_assistant_message':'Unchanged.'})
    check(out=='','active continuation allows before an unnecessary remote read')
    check(observe.call_count==0,'first active continuation never spends the observation budget')

# Exercise both installed hook entry points in isolated homes. No previous receipt can mask an error.
with tempfile.TemporaryDirectory() as case:
    import json
    import subprocess
    sid = 'answered-native'
    question = "ok what's waiting on me to merge"
    stamp = '2026-12-14T13:42:33Z'
    for complete in (False, True):
        repo = Path(case) / ('answered' if complete else 'unanswered')
        home = repo / 'home'
        home.mkdir(parents=True)
        subprocess.run(['git','init','-q',str(repo)],check=True)
        (repo/'.git/info/exclude').write_text('.context/\n')
        conf = Path(__file__).resolve().parent.parent
        env = dict(os.environ, HOME=str(home), AGENT_HOME=str(conf), AGENT_INTENT_LEDGER='on',
                   CLAUDE_PROJECT_DIR=str(repo), AGENT_MACHINE_HEALTH='off', OBLIGATIONS_LIVE='[]',
                   AGENT_OBLIGATION_EVENTS=str(home/'events.jsonl'), OBLIGATIONS_PR_STATES='{}')
        env.pop('AGENT_DELEGATED_WORKER',None)
        env.pop('AGENT_SESSION_RESUMED',None)
        env.pop('HC_TERMINAL_ID',None)
        ledger = repo / '.context' / 'intent-ledger.md'
        ledger.parent.mkdir()
        ledger.write_text(f'## {stamp} · ask · session {sid}\n\n```\n{question}\n```\n')
        trace = repo / 'transcript.jsonl'
        native = [dict(type='user',uuid='typed',origin={'kind':'human'},promptSource='typed',
                       turnOrigin='human',message={'content':question}),
                  dict(type='assistant',uuid='thinking',message={'stop_reason':'end_turn',
                       'content':[{'type':'thinking','thinking':'check'}]})]
        reply = 'These items are ready for your merge word.'
        if complete:
            native.append(dict(type='assistant',uuid='final',message={'stop_reason':'end_turn',
                               'content':[{'type':'text','text':reply}]}))
        trace.write_text(''.join(json.dumps(dict(row, sessionId=sid,timestamp=stamp))+'\n' for row in native))
        payload = json.dumps(dict(cwd=str(repo), session_id=sid, hook_event_name='Stop', stop_hook_active=False,
                                  transcript_path=str(trace),last_assistant_message=reply))
        cmds = (['bash',str(conf/'hooks/intent-ledger.sh'),'stop'],[sys.executable,str(conf/'bin/obligations.py'),'hook'])
        def native_stops():
            return [subprocess.run(cmd,input=payload,cwd=repo,env=env,text=True,capture_output=True,
                                   check=True).stdout.strip() for cmd in cmds]
        if complete:
            with ob.store_lock(repo):
                check(native_stops()==['',''] and not ob.store_rows(repo),
                      'real receipt-store contention defers both native Stop hooks without visible blocks or writes')
            check(any('store-lock-contention' in p.read_text() for p in home.rglob('*.deferred.json')),
                  'contended receipt recording leaves a local diagnostic')
        outputs = native_stops()
        if complete:
            check(outputs==['',''] and native_stops()==['',''], 'both native hooks stay quiet with a completed final')
            check(len([r for r in ob.store_rows(repo) if r['t']=='answer' and r['evidence']['reply']=='final'])==1,
                  'both native Stop hooks share one exact reply receipt')
        else:
            check('newer than its last reconciliation' in outputs[0] and 'give the ask a verdict' in outputs[1],
                  'reasoning-only end_turn reproduces both native missing-answer blocks')

# Input coverage remains separate from work completion and uses the exact native turn.
with tempfile.TemporaryDirectory() as tmp:
    import hashlib
    import json
    root = Path(tmp)
    sid = 'answers'
    trace = root / 'conversation.jsonl'
    first = "ok what's waiting on me to merge"
    second = 'Which one has a review?'
    def text_ask(sec, body):
        return f'## 2026-12-14T13:42:{sec:02}Z · ask · session {sid}\n\n```\n{body}\n```\n'
    def emit(sec, kind, ident, **data):
        with trace.open('a') as stream:
            stream.write(json.dumps(dict(type=kind, uuid=ident, sessionId=sid,
                         timestamp=f'2026-12-14T13:42:{sec:02}Z', **data))+'\n')
    def answer(sec, ident, body):
        emit(sec, 'assistant', ident, message={'stop_reason':'end_turn','content':[{'type':'text','text':body}]})
    payload = dict(session_id=sid,transcript_path=str(trace))
    ob.store_add(root, dict(t='open',id='merge-work',source='handoff',session=sid,
                            owner='t9',item='Review pending PR',pr='123',next='verify the PR'))
    ob.store_add(root, dict(t='block',id='merge-work',reason='waiting for reviewer',session=sid))
    ledger = text_ask(1, first) + text_ask(2, second)
    emit(1,'user','one',message={'content':first})
    emit(2,'attachment','two',attachment={'type':'queued_command','prompt':second})
    emit(3,'assistant','tool',message={'stop_reason':'tool_use','content':[{'type':'text','text':'Checking.'}]})
    check(not ob.reconcile_replies(root,ledger,payload), 'tool progress is not a final')
    answer(4,'final','Items A and B are ready. A has a review.')
    check(ob.reconcile_replies(root,ledger,payload), 'one completed reply covers both queued questions')
    check(ob.store_state(root)[0]['merge-work']['state']=='blocked',
          'an answer listing pending merges cannot complete blocked PR or worker obligations')
    receipts = [r for r in ob.store_rows(root) if r['t']=='answer']
    check(len(receipts)==2 and {r['evidence']['input'] for r in receipts}=={'one','two'}
          and all(r['evidence']['sha256']==hashlib.sha256(b'Items A and B are ready. A has a review.').hexdigest()
                  for r in receipts), 'exact input and nonempty final text have distinct durable references')
    ledger += text_ask(5, first)
    emit(5,'user','again',message={'content':first})
    check(not ob.reconcile_replies(root,ledger,payload), 'a repeated question needs a later answer')
    emit(6,'user','relay',origin={'kind':'agent'},message={'content':first})
    answer(7,'peer-reply','Worker finished.')
    check(not ob.reconcile_replies(root,ledger,payload), 'a reply to a peer is not an answer to Simon')
    # Two reports can have identical text and the same captured second. Their UUIDs still differ.
    duplicate = 'Which build is available?'
    same = text_ask(10, duplicate)
    emit(10,'user','same-first',message={'content':duplicate})
    answer(10,'same-final','Build A.')
    check(ob.reconcile_replies(root,same,payload), 'first same-second question is addressed')
    check(not ob.reconcile_replies(root,same+same,payload), 'second ledger occurrence cannot reuse a receipt')
    emit(10,'user','same-second',message={'content':duplicate})
    check(not ob.reconcile_replies(root,same+same,payload), 'repeated UUID needs its own final')
    answer(10,'same-final-2','Build B.')
    check(ob.reconcile_replies(root,same+same,payload), 'second UUID receives its own final')
    task = 'Merge the pending change'
    ledger += text_ask(8,task)
    emit(8,'user','work',message={'content':task})
    answer(9,'ack','I will merge it.')
    check(not ob.reconcile_replies(root,ledger,payload), 'the preceding unanswered question still needs its own reply')
    rows, _ = ob.collect(root, ledger, sid, facts={})
    check(any(r['source']=='request' and r['item']==task for r in rows) and
          not any(r['source']=='ask' and r['item']==task for r in rows),
          'the reply covers the input while a promised action remains ordinary open work')
    check(not ob.question_only('What failed? Then deploy the fix.'), 'multi-clause actionable work keeps its verdict')

# A normal prompt folds the store once and spends no live observation budget.
r = fixture(pr='')
with patch.object(ob, "store_state", wraps=ob.store_state) as folds, patch.object(ob.ObligationSnapshot,"observe") as observe:
    ob.hook({"hook_event_name":"UserPromptSubmit","session_id":"strict","cwd":str(r),"prompt":"continue"})
    check(folds.call_count == 1 and observe.call_count == 0, "ordinary prompt costs one local fold, zero observations")

for body, expected in (("PASS standard checks", False), ("done, preserved: abcdef1", False),
                       ("REPORT TO ORCHESTRATOR: please review output", True),
                       ("DATA REQUEST: sample data", True), ("READY: walk link https://example.test/walk", True)):
    rows = ob.record_handoffs(r, '<hc from="box/t3">'+body+'</hc>', "strict")
    check(bool(rows) == expected, "classify worker report "+body)
s = snap(r)
ob.settle_report_deliveries(s, "> box/t3 is ready")
check(sum(row.get("source")=="handoff" for row in s.rows)==3,"quoted report never settles delivery")
ob.settle_report_deliveries(s, "box/t3 delivered its walk link https://example.test/walk")
check(sum(row.get("source")=="handoff" for row in s.rows)==2 and any(row["id"]=="work" for row in s.rows),
      "delivering a report preserves underlying work, explicit requests and data requests")

# A fresh native queue entry is platform-owned waiting. Keep the order until actual merge.
with tempfile.TemporaryDirectory() as case:
    root = Path(case)
    sha = 'a' * 40
    order = dict(id='decision', action='merge', session='queue', status='pending', pr='2336', head=sha,
                 quote='merge after regression checks', ts='2026-12-14T13:48:00Z')
    with patch.object(ob,'_decisions',return_value=[order]), patch.object(ob,'_stop_mark',return_value=root/'gate.json'), \
            patch.object(ob,'refused_config',return_value=[]):
        snapshot = ob.ObligationSnapshot(root,'queue')
        for entry, auto, head, covered in ((dict(id='native'),None,sha,True),
                (None,dict(enabledAt='2026-12-14T13:48:01Z'),sha,True),
                (None,None,sha,False),(dict(id='stale'),None,'b'*40,False)):
            snapshot.prs={'2336':dict(state='OPEN',headRefOid=head,mergeQueueEntry=entry,autoMergeRequest=auto)}
            ob.reconcile_obligations(snapshot)
            row = next(r for r in snapshot.rows if r['id']=='o-decision')
            check(bool(row.get('platform_wait'))==covered, 'only fresh same-head platform work covers a merge order')
            if covered:
                check(row['next'].startswith('Follow #2336') and not ob.continuation_gate(snapshot,'Status.'),
                      'queued order remains open and cannot demand queueing again')
            else:
                check('queue #2336' in row['next'], 'ejection or a changed head restores actionable order')

        armed = dict(state='OPEN', headRefOid=sha, mergeQueueEntry=dict(id='native',headCommit=dict(oid=sha)))
        check(ob.queued_merge(dict(merge_order=True),armed), 'legacy empty authority head can observe an existing platform wait')
        check(not ob.queued_merge(dict(merge_order=True,order_head='b'*40), armed) and
              ob.queued_merge(dict(merge_order=True,order_head='b'*40,queue_head=sha), armed),
              'execution head tracks the platform wait independently of original authorization')
        check(ob.queued_merge(dict(merge_order=True,order_head=sha), dict(armed,mergeQueueEntry=dict(id='native',headCommit=dict(oid='c'*40)))),
              'a synthetic merge-group SHA does not invalidate a native queue entry on the matching PR')

        # A reply to the merge URL covers the typed request without duplicating its signed order.
        ask = 'merge https://github.com/example/project/pull/2336'
        ledger = '## 2026-12-14T13:48:00Z · ask · session queue\n\n```\n'+ask+'\n```\n'
        trace = root/'trace.jsonl'
        trace.write_text(''.join(json.dumps(dict(type=kind,uuid=kind,sessionId='queue',
                timestamp='2026-12-14T13:48:00Z',message=msg))+'\n' for kind,msg in (
                ('user',dict(content=ask)),('assistant',dict(stop_reason='end_turn',content='Queued.')))))
        with patch.object(ob,'_repo_url',return_value='https://github.com/example/project'):
            check(ob.reconcile_replies(root,ledger,dict(session_id='queue',transcript_path=str(trace))),
                  'native reply addresses a merge URL')
        check(not any(r.get('source')=='request' for r in ob.store_rows(root)),
              'existing merge order owns the work without a second self-owned task')

# Old quoted worker envelopes are evidence, while genuine transport remains actionable.
with tempfile.TemporaryDirectory() as case:
    root = Path(case)
    wire = '<hc from="worker">DATA REQUEST: provide the missing sample</hc>'
    prompt = '<pasted_content id="sample">'+wire+'</pasted_content id="sample">'
    real = ob.record_handoffs(root,prompt,'original')
    check(len(real)==1,'whole pasted worker transport retains a real data request')
    ob.store_add(root,dict(t='close',id=real[0]['id'],evidence='sample delivered'))
    check(not ob.record_handoffs(root,wire,'original'), 'duplicate closed report cannot acquire a new id')
    check(bool(ob.record_handoffs(root,wire.replace('missing sample','updated new sample'),'other')),
          'a different actionable report is retained')
    past_reply = 'The check still fires twice for the same answered question.'
    chat = '<pasted_content id="copied">more examples of it still happening '+past_reply+'\n❯ '+wire+'\n❯ merge #2336</pasted_content id="copied">'
    trace = root/'chat.jsonl'
    trace.write_text(json.dumps(dict(type='assistant',message={'content':past_reply,'stop_reason':'end_turn'}))+'\n')
    check(not ob.handoffs(chat) and not ob.handoffs('> '+wire) and not ob.handoffs('```\n'+wire+'\n```'),
          'terminal chat, Markdown quotations and fenced reports never mint worker work')
    check(ob.chat_comment(chat,str(trace))=='more examples of it still happening' and
          ob.chat_comment('Explain this.\n'+chat,str(trace))=='Explain this.',
          'only genuine commentary survives a fused or separate chat paste')
    subprocess.run(['git','init','-q',str(root)],check=True)
    (root/'.git/info/exclude').write_text('.context/\n')
    conf = Path(__file__).resolve().parent.parent
    env = dict(os.environ, HOME=str(root/'home'), AGENT_HOME=str(conf), AGENT_INTENT_LEDGER='on', CLAUDE_PROJECT_DIR=str(root))
    payload = dict(cwd=str(root),session_id='paste',transcript_path=str(trace))
    for supplied in (prompt,chat):
        subprocess.run(['bash',str(conf/'hooks/intent-ledger.sh'),'submit'],env=env,cwd=root,text=True,
                       input=json.dumps(dict(payload,prompt=supplied)),capture_output=True,check=True)
    ledger = (root/'.context/intent-ledger.md').read_text()
    check([r[2] for r in ob.ledger_asks(ledger,'paste')]==['more examples of it still happening'] and
          ledger.count('· peer · session paste')==2 and chat in ledger,
          'native intake preserves opaque history while recording exactly one genuinely new comment')

    check(not ob.record_handoffs(root,'<hc from="worker">REPORT TO ORCHESTRATOR: the confirmation finished successfully.</hc>','original'),
          'plain worker status needs no PASS keyword to remain quiet')

print("\n".join("FAIL " + f for f in FAILS) or f"obligations: PASS ({CHECKS} checks)")
sys.exit(1 if FAILS else 0)
