#!/usr/bin/env python3
"""bin/nightly_learning.py: the bookmark starts at the oldest log, a run collects only items newer than it
(oldest first, capped), skips learned and live sessions, advances only over finished items on success,
and the SessionStart line shows a summary once. No agent, launchd or network call."""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="nightly-learning-test-"))
os.environ["NIGHTLY_LEARNING_HOME"] = str(TMP)
os.environ["AGENT_SESSION_LEARNING_DIR"] = str(TMP / ".agents/state/session-learning")
os.environ["CLAUDE_PROJECTS_DIR"] = str(TMP / ".claude/projects")
os.environ["AGENT_MACHINE_REGISTRY"] = str(TMP / "machines.json")
os.environ["NIGHTLY_LEARNING_NOW"] = "2026-12-09T03:30:00"
spec = importlib.util.spec_from_file_location("nl", HERE / "nightly_learning.py")
nl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nl)
FAILS = []


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


NOW = nl.now()
DAY = 86400
proj = TMP / ".claude/projects/-proj"
proj.mkdir(parents=True)
(TMP / "machines.json").write_text(json.dumps({"machines": [{"name": "here", "local": True, "ssh": None}]}))


def transcript(sid, age_days, text="always link every PR with its full URL"):
    p = proj / f"{sid}.jsonl"
    rows = [{"type": "user", "message": {"role": "user", "content": text}, "origin": {"kind": "human"}},
            {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn", "content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": "npx playwright test"}}]}}]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    t = NOW - age_days * DAY
    os.utime(p, (t, t))
    return p


old = transcript("aaaaaaaa-0000-0000-0000-000000000001", 30)
mid = transcript("aaaaaaaa-0000-0000-0000-000000000002", 10)
new = transcript("aaaaaaaa-0000-0000-0000-000000000003", 2)
live = proj / "aaaaaaaa-0000-0000-0000-000000000004.jsonl"
live.write_text(old.read_text())
os.utime(live, (NOW - 600, NOW - 600))
empty = proj / "aaaaaaaa-0000-0000-0000-000000000005.jsonl"
empty.write_text(json.dumps({"type": "assistant", "message": {"content": "hi"}}) + "\n")
os.utime(empty, (NOW - 20 * DAY, NOW - 20 * DAY))

# init: the bookmark sits just before the oldest log, and a second init keeps it.
bm = nl.init_bookmark()
check(abs(bm["sources"]["claude-local"]["through"] - (NOW - 30 * DAY - 1)) < 2, f"init mark: {bm['sources']}")
check(nl.BOOKMARK.exists(), "bookmark file written")
bm2 = nl.init_bookmark()
check(bm2["createdAt"] == bm["createdAt"], "init twice keeps the first bookmark")

# collect: oldest first; the empty transcript passes without agent work; the live one holds its source.
run_dir = TMP / "run1"
m = nl.collect(run_dir, "normal", nl.load_bookmark())
by_path = {Path(i["path"]).name: i for i in m["items"]}
check(by_path.get(old.name, {}).get("status") == "agent", f"old item for the agent: {by_path.keys()}")
check(by_path.get(empty.name, {}).get("status") == "empty", "typed-nothing transcript passes as empty")
check(live.name not in by_path, "a transcript written in the last 2 h is held")
check("claude-local" in m["liveSourcesHeld"], "the live source is named")
check(m["chunks"] >= 1 and (run_dir / "chunks/chunk-001.md").exists(), "digest chunk written")
chunk = (run_dir / "chunks/chunk-001.md").read_text()
check("always link every PR" in chunk and '"heavyChecks": 1' in chunk, "digest holds typed text and signals")

# caps: one item over budget stops the source there; the backlog is counted.
saved = dict(nl.CAPS["normal"])
nl.CAPS["normal"]["tokens"] = 1
m_cap = nl.collect(TMP / "run-cap", "normal", nl.load_bookmark())
nl.CAPS["normal"].update(saved)
check(sum(1 for i in m_cap["items"] if i["status"] == "agent") == 1 and m_cap["capped"], f"cap: {m_cap['items']}")
check(m_cap["backlogAfter"] >= 2, f"backlog counted: {m_cap['backlogAfter']}")

# day-time runs take a quarter of the caps.
day = time.mktime(time.strptime("2026-12-09 12:00", "%Y-%m-%d %H:%M"))
check(nl.caps_for("normal", day)["tokens"] == nl.CAPS["normal"]["tokens"] // nl.DAY_SHARE, "day share")
check(nl.caps_for("catch-up", NOW)["tokens"] == nl.CAPS["catch-up"]["tokens"], "night catch-up caps")

# advance: only over the contiguous finished prefix; an unfinished middle item stops the mark.
agent = [i for i in m["items"] if i["status"] == "agent"]
ids = {i["id"] for i in agent if Path(i["path"]).name in (old.name, new.name)}  # mid not finished
bm = nl.advance(nl.load_bookmark(), m, ids)
mark = bm["sources"]["claude-local"]["through"]
check(abs(mark - (NOW - 20 * DAY)) < 2, f"mark stops before the unfinished item: {mark - NOW}")
bm = nl.advance(bm, m, {i["id"] for i in agent})
check(abs(bm["sources"]["claude-local"]["through"] - (NOW - 2 * DAY)) < 2, "all finished: mark at newest")

# finished(): a listed chunk finishes every item in it.
check(nl.finished({"processedChunks": ["chunk-001.md"]}, agent) == {i["id"] for i in agent}, "chunk list")
check(nl.finished({"processed": ["nope"]}, agent) == set(), "unknown ids ignored")

# A session learned after its last write passes as covered; one resumed after its record is read again.
sl = nl._session_learning()
sl.record(mid.stem, "done", "test")
check(nl.learned_after(mid.stem, NOW - 10 * DAY), "record after last write = covered")
os.utime(mid, (NOW + 60, NOW + 60))
check(not nl.learned_after(mid.stem, NOW + 60), "write after the record = read again")

# A delegated worker's transcript (recorded empty at its first prompt) passes whatever its last write.
sl.record(old.stem, "empty", "delegated worker")
check(nl.learned_after(old.stem, NOW + 3600), "empty record = covered")
own = transcript("aaaaaaaa-0000-0000-0000-000000000006", 5, "Read /x/.agents/state/nightly-learning/runs/1/prompt.md and follow it exactly.")
check(nl.digest("claude-local", own, NOW - 5 * DAY)[0] == "", "the job's own run is never digested")

# gate: a success within 20 h skips a scheduled start; a manual run is never held by it.
os.environ["AGENT_IDENTITY_FILE"] = str(TMP / "identity.json")
(TMP / "identity.json").write_text("{}")
recent = {"lastSuccess": nl.iso(NOW - 3600)}
why = nl.gate(recent, "launchd")
check("already succeeded" in why or "not the home machine" in why, f"gate recent: {why}")
check("already succeeded" not in nl.gate(recent, "manual"), "manual ignores the same-day gate")

# notBefore holds every launchd start before it (install's RunAtLoad), never a manual one.
held = {"notBefore": "2026-12-09T04:00:00"}
why = nl.gate(held, "launchd")
check("held until" in why or "not the home machine" in why, f"notBefore gate: {why}")
check("held until" not in nl.gate(held, "manual"), "manual ignores notBefore")
check("held until" not in nl.gate({"notBefore": "2026-12-09T03:00:00"}, "launchd"), "past notBefore runs")

# SessionStart line: a new summary shows once, then nothing.
nl.write_summary({"at": nl.iso(NOW), "status": "ok", "line": "OK: two fixes landed", "landed": ["abc1234"]})
line = nl.session_line()
check(line.startswith("NIGHTLY LEARNING: OK: two fixes landed"), f"summary line: {line}")
check(nl.session_line() == "", "summary shown once")

# The plist runs the calendar slot and at load, at background priority, and names this script.
pl = nl.plist_text()
for needle in ("<key>StartCalendarInterval</key>", "<key>RunAtLoad</key><true/>", "nightly_learning.py",
               f"<integer>{nl.RUN_HOUR}</integer>", "<string>Background</string>"):
    check(needle in pl, f"plist has {needle}")

# The agent prompt keeps the run config-only and holds safeguard changes.
for needle in ("Config only", "Never touch", "production", "Hold, do not land", "learning_durability.py",
               "/sk:work-does-this-make-sense-to-build", "Waste finder", "re-shoot after a merge order",
               "KPIS.md"):
    check(needle in nl.PROMPT, f"prompt has {needle}")

# The launchd run ends with the machine's cleanup tick, after the learning (the learn-first gates read its
# records); a manual or dry run never sweeps (2026-12-10: merged worktrees sat for days in a long session).
order, real = [], (nl.learn, nl.cleanup)
nl.learn = lambda *a: order.append("learn") or 0
nl.cleanup = lambda: order.append("cleanup") or "ok"
nl.run("launchd")
check(order == ["learn", "cleanup"], f"launchd run order: {order}")
order.clear()
nl.run("manual")
nl.run("launchd", dry_run=True)
check(order == ["learn", "learn"], f"manual and dry runs swept: {order}")
nl.learn, nl.cleanup = real

shutil.rmtree(TMP, ignore_errors=True)
if FAILS:
    print("FAIL\n" + "\n".join(FAILS))
    sys.exit(1)
print("ok: nightly_learning")
