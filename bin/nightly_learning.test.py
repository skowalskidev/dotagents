#!/usr/bin/env python3
"""bin/nightly_learning.py: the bookmark starts at the oldest log, a run collects only items newer than it
(oldest first, capped), skips learned and live sessions, advances only over finished items on success,
and the SessionStart line shows a summary once. No agent, launchd or network call."""
import importlib.util
import contextlib
import json
import os
import shutil
import sys
import tempfile
import time
import types
from pathlib import Path
from unittest.mock import patch
import subprocess
import atexit
_own = tempfile.mkdtemp(prefix='test-state-')  # never this machine's own records
os.environ.update(AGENT_MACHINE_HEALTH_STATE=_own + '/agent_machine_health_state')
atexit.register(shutil.rmtree, _own, True)
import machine_allocator

os.environ["AGENT_MACHINE_HEALTH"] = "off"  # never launch fleet work from offline fixtures
os.environ["AGENT_STEP_ASIDE"] = "off"  # upkeep under test never waits for the real machine
os.environ["AGENT_DEPS_UPDATE"] = "off"  # never upgrade the host's tools from offline fixtures
os.environ["AGENT_HERDR_UPDATE"] = "off"  # never inspect/update the launching host


HERE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="nightly-learning-test-"))
os.environ["NIGHTLY_LEARNING_HOME"] = str(TMP)
os.environ["AGENT_SESSION_LEARNING_DIR"] = str(TMP / ".agents/state/session-learning")
os.environ["CLAUDE_PROJECTS_DIR"] = str(TMP / ".claude/projects")
os.environ["AGENT_MACHINE_REGISTRY"] = str(TMP / "machines.json")
os.environ["AGENT_IDENTITY_FILE"] = str(TMP / "identity.json")  # never this machine's profiles, so never its chats
os.environ["NIGHTLY_LEARNING_NOW"] = "2026-12-09T03:30:00"
spec = importlib.util.spec_from_file_location("nl", HERE / "nightly_learning.py")
nl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nl)
from unittest import mock  # noqa: E402
with mock.patch.object(nl.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok    links: 0 of 3\nMISS  long: 1 of 3\n", "")):
    noticed_said = nl.noticed_kpi()
nl.noticed_kpi = lambda: "stub"  # the real one reads this host's chats
day_row = json.dumps([dict(productionReads=1, workerMessages=2, otherAreaRows=3, linesToAnswerMedian=4)])
with mock.patch.object(nl.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, day_row, "")):
    day_said = nl.orchestrator_kpi()
nl.orchestrator_kpi = lambda: "stub"
nl.day_kpi = lambda: "stub"
nl.rules_kpi = lambda: "stub"  # the real one reads this host's chats and asks a model
def real_night_line():
    """Every reader the night line names is imported: run the real function on stand-ins that touch nothing."""
    import types
    names = {"blocked_work": ["line"], "config_db_setup": ["nightly"], "config_feed": ["days", "talk"],
             "config_repair": ["nightly"], "item_sync": ["nightly"], "record_sync": ["nightly"]}
    told = []
    kept = {name: sys.modules.get(name) for name in (*names, "orchestrator_log")}
    try:
        sys.modules["orchestrator_log"] = types.SimpleNamespace(signal=lambda name, **said: told.append((name, said["ran"], said["failed"])))
        for name, calls in names.items():
            sys.modules[name] = types.SimpleNamespace(**{call: (lambda *a, said=f"{name}.{call}": said) for call in calls})
        line = nl.database_night()
        missing = [f"{n}.{c}" for n, calls in names.items() for c in calls if f"{n}.{c}" not in line]
        assert not missing, f"the night line lost {missing}: {line}"
        assert nl.last_round()["failed"] == [], nl.last_round()

        def broken(*a):
            raise TypeError("one field is missing")
        sys.modules["config_feed"].talk = broken
        line = nl.database_night()
        assert "config_feed: FAILED TypeError: one field is missing" in line and "blocked_work.line" in line, f"one step hid the others: {line}"
        assert nl.last_round()["failed"] == ["config_feed"], "the hourly check reads which step failed"
        assert told == [("night-steps", 7, 0), ("night-steps", 7, 1)], told
        for module, call, word in (("record_sync", "nightly", "a NOT SENT: no answer"), ("record_sync", "nightly", "a nothing waits here, DIFFERS: record_sync.py compare"),
                                   ("record_sync", "nightly", "a nothing waits here, NOT COMPARED: x"), ("config_feed", "days", "messages per finished row: unread"), ("item_sync", "nightly", "a items DIFFER: 2"),
                                   ("config_repair", "nightly", "FAILED Stop: x"), ("blocked_work", "line", "refused work UNREAD: OSError")):
            was = getattr(sys.modules[module], call)
            setattr(sys.modules[module], call, lambda *a, word=word: word)
            nl.database_night()
            assert set(nl.last_round()["failed"]) == {module, "config_feed"}, word
            setattr(sys.modules[module], call, was)
        for broken_file in ("null", "[]", "{}", "{"):
            nl.NIGHT_STEPS.write_text(broken_file)
            assert nl.last_round() == {}, broken_file
    finally:
        for name, module in kept.items():
            sys.modules.pop(name, None)
            if module is not None:
                sys.modules[name] = module


real_night_line()
nl.database_night = lambda: "stub"  # the real one reaches the live databases
real_online, nl.online_checks = nl.online_checks, lambda: "stub"  # it reads this host's chats
real_refusals, nl.refusals = nl.refusals, lambda: "stub"  # the real one reads this host's event log
nl.own_login = lambda: ("", "")  # a machine with one login: every source is read
FAILS = []


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


check(day_said == "1 production reads, 2 messages sent to workers, 3 rows of another area, 4 lines before an answer",
      f"the night says the Orchestrator's four counts: {day_said}")
check(noticed_said == "long: 1 of 3", f"the night names only what he would notice: {noticed_said}")
NOW = nl.now()
DAY = 86400
import config_events  # noqa: E402
import orchestrator_log  # noqa: E402


def test_refused_commands_are_counted_each_night():
    import guard_precision
    with mock.patch.object(config_events, "update"), mock.patch.object(guard_precision, "night", return_value="the number"):
        check(real_refusals() == "the number", "the night says the number of guard_precision.py")
    import ask_audit
    runs = [dict(component="skills/meta-verify-best-most", cwd_project=".agents"), dict(component="skills/meta-verify-best-most", cwd_project="shop"),
            dict(component="skills/other", cwd_project=".agents")]
    typed = [{"text": t} for t in ("verify that online please", "/sk:meta-verify-best-most-popular-approaches-online", "is the shop online now?")]
    with mock.patch.object(config_events, "query", return_value=runs), mock.patch.object(ask_audit, "read_chats", return_value=(typed, [])), \
         mock.patch.object(orchestrator_log, "signal") as counted:
        check(real_online() == "1 in a week, 2 asked for by him", "the config's own online checks beside his asks")
    check(counted.call_args == mock.call("online-checks", ran=1, asked=2), f"one row a night: {counted.call_args}")
    with mock.patch.object(config_events, "update", side_effect=OSError):
        check(real_refusals() == "failed: OSError", "a log that cannot be read stops no night")


test_refused_commands_are_counted_each_night()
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
later = time.time() + 3600  # after the record's real-clock recordedAt, whatever NOW is fixed to
os.utime(mid, (later, later))
check(not nl.learned_after(mid.stem, later), "write after the record = read again")

# A delegated worker's transcript (recorded empty at its first prompt) passes whatever its last write.
sl.record(old.stem, "empty", "delegated worker")
check(nl.learned_after(old.stem, NOW + 3600), "empty record = covered")
own = transcript("aaaaaaaa-0000-0000-0000-000000000006", 5, "Read /x/.agents/state/nightly-learning/runs/1/prompt.md and follow it exactly.")
check(nl.digest("claude-local", own, NOW - 5 * DAY)[0] == "", "the job's own run is never digested")

# gate: a success within 12 h skips a scheduled start; a manual run is never held by it.
os.environ["AGENT_IDENTITY_FILE"] = str(TMP / "identity.json")
(TMP / "identity.json").write_text(json.dumps({"profiles": {"personal": {"class": "personal", "owner": True}}}))
recent = {"lastSuccess": nl.iso(NOW - 3600)}
why = nl.gate(recent, "launchd")
check("already succeeded" in why or "not the home machine" in why, f"gate recent: {why}")
check("already succeeded" not in nl.gate(recent, "manual"), "manual ignores the same-day gate")
check("already succeeded" not in nl.gate({"lastSuccess": nl.iso(NOW - 19.5 * 3600)}, "launchd"), "a night that ended late never costs the next one")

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
check(not nl.session_line().startswith("NIGHTLY LEARNING:"), "summary shown once")

# The plist runs the calendar slot and at load, at background priority, and names this script.
pl = nl.plist_text()
for needle in ("<key>StartCalendarInterval</key>", "<key>RunAtLoad</key><true/>", "nightly_learning.py",
               f"<integer>{nl.RUN_HOUR}</integer>", "<string>Background</string>"):
    check(needle in pl, f"plist has {needle}")

# The agent prompt keeps the run config-only and holds safeguard changes.
for needle in ("Config only", "Never touch", "production", "Hold, do not land", "learning_durability.py",
               "/sk:work-does-this-make-sense-to-build", "Waste finder", "re-shoot after a merge order",
               "KPIS.md", "Land a hook or guard REPAIR only when all three hold", "a transcript, digest or lesson alone never counts",
               "every refusal, approval and permission stays exactly as it was",
               "KPIS.md", "config_health.py own",
               "Never claim an item just to silence it"):
    check(needle in nl.PROMPT, f"prompt has {needle}")

# A hook repair lands unattended only on mechanical evidence (Simon, 22 Dec 2026).
def hook_rule_cases():
    rule = " ".join(nl.PROMPT.split())
    for needle in ("Land a hook or guard REPAIR only when all three hold", "a transcript, digest or lesson alone never counts",
                   "a test fails on that recorded case before the change and passes after it",
                   "every refusal, approval and permission stays exactly as it was",
                   "Hold, do not land, every other change to a hook",
                   "anything that changes what is refused, approved or spent"):
        check(needle in rule, f"the hook rule keeps: {needle}")


hook_rule_cases()

# OK needs an owner on every open repair item (22 Dec 2026: the run said OK with parts down for a week).
def closure_cases():
    check(nl.headline(True, [], []) == "OK", "a clean night is OK")
    check(nl.headline(True, ["a"], []).startswith("OK, 1 repair(s) open with an owner"), "an owned repair is named beside OK")
    check(not nl.headline(True, ["a", "b"], ["b"]).startswith("OK") and "b" in nl.headline(True, ["a", "b"], ["b"]),
          "an unowned repair replaces OK and is named")
    check(nl.headline(False, [], []) == "FAILED", "a failed run stays FAILED")
    import config_health
    real_scan = config_health.scan
    try:
        config_health.scan = lambda **_: {"parts": {"x": {"claimedBy": "t9", "claimedAt": config_health._now()}, "y": {}}}
        check(nl.open_repairs() == (["x", "y"], ["y"]), f"open repairs split by owner: {nl.open_repairs()}")
        config_health.scan = lambda **_: 1 / 0
        check("scan failed" in nl.open_repairs()[1][0], "a scan that crashes is itself an unowned repair")
    finally:
        config_health.scan = real_scan


closure_cases()

# ---------------------------------------------------------------- replay of the 10 Dec 2026 backlog
# Measured that day: claude-local 3 weeks behind, the remote source (worker-box, herdr box-herdr)
# never processed because the item cap was spent on older local items, a long-lived session holding its
# source, a day-time catch-up making the 03:30 run skip ("already succeeded 16.9 h ago"), empty sessions
# never recorded (so the reaper retained them), and remote Codex sessions never pulled.
R = TMP / "replay"
os.environ["NIGHTLY_LEARNING_HOME"] = str(R)
os.environ["AGENT_SESSION_LEARNING_DIR"] = str(R / ".agents/state/session-learning")
os.environ["CLAUDE_PROJECTS_DIR"] = str(R / ".claude/projects")
os.environ["AGENT_MACHINE_REGISTRY"] = str(R / "machines.json")
spec = importlib.util.spec_from_file_location("nl2", HERE / "nightly_learning.py")
nl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nl)
nl.noticed_kpi = lambda: "stub"
nl.orchestrator_kpi = lambda: "stub"
nl.day_kpi = lambda: "stub"
nl.rules_kpi = lambda: "stub"  # the real one reads this host's chats and asks a model
nl.database_night = lambda: "stub"  # the real one reaches the live databases
real_refusals, nl.refusals = nl.refusals, lambda: "stub"  # the real one reads this host's event log
sl = nl._session_learning()
sl.STORE = R / ".agents/state/session-learning"
sl.PROJECTS = R / ".claude/projects"
R.mkdir(parents=True)
(R / "machines.json").write_text(json.dumps({"machines": [
    {"name": "here", "local": True, "ssh": None},
    {"name": "worker-box", "herdr": "box-herdr", "ssh": "worker-box", "local": False}]}))
lp = R / ".claude/projects/-proj"
rp = R / ".agents/state/remote-evidence/worker-box/claude/projects/-home-proj"
rc = R / ".agents/state/remote-evidence/worker-box/codex/sessions/2026/12/05"
for d in (lp, rp, rc):
    d.mkdir(parents=True)


def put(path, age_days, text="always link every PR with its full URL"):
    rows = [{"type": "user", "message": {"role": "user", "content": text}, "origin": {"kind": "human"}}]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    t = NOW - age_days * DAY
    os.utime(path, (t, t))
    return path


local = [put(lp / f"bbbbbbbb-0000-0000-0000-00000000000{i}.jsonl", 21 - i) for i in range(6)]
silent = lp / "bbbbbbbb-0000-0000-0000-000000000009.jsonl"
silent.write_text(json.dumps({"type": "assistant", "message": {"content": "hi"}}) + "\n")
os.utime(silent, (NOW - 19 * DAY, NOW - 19 * DAY))
longlived = put(lp / "bbbbbbbb-0000-0000-0000-00000000000a.jsonl", 0)
os.utime(longlived, (NOW - 60, NOW - 60))
remote = [put(rp / f"cccccccc-0000-0000-0000-00000000000{i}.jsonl", 10 - i) for i in range(3)]
codex = rc / "rollout-1.jsonl"
codex.write_text("\n".join(json.dumps(r) for r in [
    {"type": "session_meta", "payload": {"cwd": "/home/user/dev/x", "originator": "codex_tui"}},
    {"type": "event_msg", "payload": {"type": "user_message", "message": "keep the dashboard current"}}]) + "\n")
os.utime(codex, (NOW - 5 * DAY, NOW - 5 * DAY))

check("CLAUDE_CONFIG_DIR" not in nl.agent_env(), "one login: the agent starts on it")
srcs = nl.source_files()
check("remote:worker-box" in srcs and "remote-codex:worker-box" in srcs, f"remote sources: {sorted(srcs)}")
check("box-herdr" in nl.remote_names().get("remote:worker-box", []), f"herdr name maps: {nl.remote_names()}")
bm = {"version": 1, "sources": {"claude-local": {"through": NOW - 22 * DAY}, "remote:worker-box": {"through": 0},
                                 "remote-codex:worker-box": {"through": 0}}}

# The lag SLI sees 21 days and the SessionStart line alarms on it.
lg = nl.lag(bm)
check(lg["lagDays"] >= 20 and lg["sources"].get("remote:worker-box", {}).get("items") == 3, f"lag: {lg}")
nl._write_json(nl.BOOKMARK, bm)
check(nl.slo_warning(bm).startswith("LEARNING LAG:"), f"lag warning: {nl.slo_warning(bm)}")

# Fair share: with room for 3 agent items, the remote and remote Codex sources each get one.
nl.CAPS["catch-up"]["items"] = 3
m = nl.collect(R / "r1", "catch-up", bm)
agent = [i for i in m["items"] if i["status"] == "agent"]
srcs_taken = {i["source"] for i in agent}
check({"remote:worker-box", "remote-codex:worker-box", "claude-local"} <= srcs_taken,
      f"every source advances in a capped batch: {srcs_taken}")

# A live session is skipped, not a wall: items after it are still taken; the mark stays below it.
nl.CAPS["catch-up"]["items"] = 50
m = nl.collect(R / "r2", "catch-up", bm)
paths = {Path(i["path"]).name for i in m["items"]}
check(longlived.name not in paths and local[-1].name in paths, "live session skipped, later items taken")
agent = [i for i in m["items"] if i["status"] == "agent"]
skip = next(i for i in agent if Path(i["path"]).name == local[2].name)
done_ids = {i["id"] for i in agent if i is not skip}
bm2 = nl.advance(json.loads(json.dumps(bm)), m, done_ids)
cl = bm2["sources"]["claude-local"]
check(cl["through"] < skip["mtime"] and str(local[4]) in cl.get("done", {}), f"mark waits at the gap: {cl}")
m2 = nl.collect(R / "r3", "catch-up", bm2)
again = {Path(i["path"]).name for i in m2["items"] if i["source"] == "claude-local"}
check(local[2].name in again and local[4].name not in again, f"done items are not re-read: {again}")

# Coverage: empty sessions get a record (the reaper may clean them); remote records queue a write-back.
nl.record_sessions(m, done_ids, "test")
check(sl.covered(silent.stem), "an empty session is recorded covered")
check(sl.covered(remote[0].stem) and nl.WRITEBACK.exists(), "a remote session is recorded and queued for its machine")
queued = [json.loads(l) for l in nl.WRITEBACK.read_text().splitlines()]
check(all(q["host"] == "worker-box" for q in queued) and len(queued) == 3, f"write-back queue: {queued}")

# A remote session its own machine already learned passes as covered.
pulled = R / ".agents/state/remote-evidence/worker-box/agents/state/session-learning"
pulled.mkdir(parents=True)
(pulled / "cccccccc-0000-0000-0000-00000000000z.json").write_text(json.dumps({"verdict": "done", "recordedAt": nl.iso(NOW)}))
check(nl.learned_after("cccccccc-0000-0000-0000-00000000000z", NOW - DAY, "remote:worker-box"), "remote record covers")

# The same-day gate never holds a lagging backlog (the 10 Dec 03:30 skip).
recent = {"lastSuccess": nl.iso(NOW - 16.9 * 3600)}
why = nl.gate(recent, "launchd", lagging=True)
check("already succeeded" not in why, f"lagging run not held: {why}")

# The drain loop runs until 07:00 for a night start, one batch for a day start.
night = time.mktime(time.strptime("2026-12-10 03:30", "%Y-%m-%d %H:%M"))
noon = time.mktime(time.strptime("2026-12-10 12:00", "%Y-%m-%d %H:%M"))
check(nl._deadline("launchd", night) - night == 3.5 * 3600, "night batches until 07:00")
check(nl._deadline("launchd", noon) == noon, "a day-time start runs one batch")
check(nl._deadline("manual", noon) == noon and nl._deadline("manual", night) == night + 3.5 * 3600,
      "a manual run follows the same window")

# A quota soft stop crossed between batches ends the drain; under quota the loop keeps batching.
real_q, real_now = nl.quota_soft_stop, nl.now
nl.now = lambda: 0.0
nl.quota_soft_stop = lambda: ""
check(not nl.stop_batches(True, 3, 5, 100.0), "a healthy run under quota keeps batching")
nl.quota_soft_stop = lambda: "quota soft stop: claude at 96%"
check(nl.stop_batches(True, 3, 5, 100.0), "a quota soft stop mid-run ends the batches")
nl.quota_soft_stop = lambda: ""
check(nl.stop_batches(False, 3, 5, 100.0) and nl.stop_batches(True, 0, 5, 100.0)
      and nl.stop_batches(True, 3, 0, 100.0) and nl.stop_batches(True, 3, 5, -1.0),
      "failure, no agent items, a drained backlog or the deadline still stop")
nl.quota_soft_stop, nl.now = real_q, real_now

# A night the full limit skipped is made up the same day, only while the limit has room.
import quota_resume
def _made_up(five, week, code=0):
    windows = {"five_hour": {"pct": five, "resets_at": 9e12}, "seven_day": {"pct": week, "resets_at": 9e12}}
    with patch.object(quota_resume, "claude_windows", return_value=windows), patch.object(nl, "PLIST", Path(__file__)), \
            patch.object(nl.subprocess, "run", return_value=nl.subprocess.CompletedProcess([], code, "", "no job")) as ran:
        return nl.again(), [c.args[0][:2] for c in ran.call_args_list if c.args[0][0] == "launchctl"]
assert _made_up(12, 40) == ("started", [["launchctl", "kickstart"]]), _made_up(12, 40)
assert _made_up(60, 40) == _made_up(12, 90) == ("waits: the limit is needed for work now", [])
assert _made_up(12, 40, 3)[0] == "failed: no job"
for _said, _code in (("waits: the limit is needed for work now", 75), ("started", 0), ("failed: no job", 1)):
    with patch.object(nl, "again", return_value=_said):
        assert nl.main(["again"]) == _code, (_said, _code)

# Parking: an item passed over MAX_ATTEMPTS times goes to parked.jsonl and stops blocking its mark.
mm = {"items": [dict(skip, chunk="chunk-001.md"), {"id": "x", "source": "claude-local", "path": "/x", "mtime": skip["mtime"] + 1,
                                                    "status": "agent", "chunk": "chunk-002.md"}], "heldFrom": {}}
b = {"sources": {"claude-local": {"through": 0}}}
for _ in range(nl.MAX_ATTEMPTS):
    b = nl.advance(b, mm, {"x"})
check(b["sources"]["claude-local"]["through"] >= skip["mtime"] + 1 and nl.PARKED.exists(), f"parked: {b}")

# A record names the transcript version it analysed: a remote append after the pull is read again.
vr = R / "vrec.json"
vr.write_text(json.dumps({"verdict": "done", "recordedAt": nl.iso(NOW + DAY), "source": f"analyzed={NOW - DAY:.3f} x"}))
check(nl._record_after(vr, NOW - DAY) and not nl._record_after(vr, NOW - 3600), "analyzed version bounds coverage")
check(nl.source_mark({}, "remote-codex:worker-box", [codex]) == 0.0, "a new remote source starts at 0")

# An item alone in the first chunk that the agent never finishes is still parked after 3 runs.
solo = {"items": [{"id": "s", "source": "herdr-local", "path": "/s", "mtime": 5.0, "status": "agent",
                   "chunk": "chunk-001.md"}], "heldFrom": {}}
b3 = {"sources": {"herdr-local": {"through": 1.0}}}
for _ in range(nl.MAX_ATTEMPTS):
    b3 = nl.advance(b3, solo, set())
check(b3["sources"]["herdr-local"]["through"] == 5.0, f"lone failing item parked: {b3}")

# A new source with nothing finished keeps no mark (no crash on an empty prefix).
fresh = nl.advance({"sources": {}}, {"items": [{"id": "n", "source": "remote-codex:new", "path": "/n", "mtime": NOW,
                                                "status": "agent"}], "heldFrom": {}}, set())
check("through" not in fresh["sources"].get("remote-codex:new", {}), f"fresh source: {fresh}")

# Lesson dedupe: the same lesson twice is refused.
check(nl.lesson_add("Link every pull request with its full URL in hand-backs", "abc1234"), "first lesson recorded")
check(nl.lesson_match("In hand-backs, link every pull request with its full URL")["sha"] == "abc1234", "duplicate found")
check(not nl.lesson_add("Link every pull request with its full URL in every hand-back"), "duplicate refused")
check(nl.lesson_match("Run heavy checks once at convergence") == {}, "a different lesson is new")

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

# One rejected private route retains its writeback and cannot suppress a healthy host's row.
bad = {'name':'bad', 'ssh':'bad', 'ssh_options':{'UserKnownHostsFile':str(TMP/'missing-trust')}}
good = {'name':'good', 'ssh':'good'}
pending = [{'host':host, 'sid':'11111111-1111-1111-1111-111111111111', 'verdict':'done', 'analyzed':NOW}
           for host in ('bad','good')]
nl.WRITEBACK.parent.mkdir(parents=True, exist_ok=True)
nl.WRITEBACK.write_text(''.join(json.dumps(row)+'\n' for row in pending))
with patch.object(machine_allocator,'read_registry',return_value={'machines':[bad,good]}), \
     patch.object(nl.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')) as transport:
    result = nl.writeback()
    check(result == {'bad':'failed','good':1} and transport.call_count == 1,
          'Rejected SSH metadata aborted other writebacks or retried through an undeclared route')
    check([json.loads(line) for line in nl.WRITEBACK.read_text().splitlines()] == pending[:1],
          'Failed route writeback was lost or healthy writeback was retained')

# A host that left the registry (the 22 Dec 2026 row failed every night) is set aside, never retried or lost.
nl.WRITEBACK.write_text(json.dumps(dict(pending[0], host='left')) + '\n' + json.dumps(pending[1]) + '\n')
with patch.object(machine_allocator,'read_registry',return_value={'machines':[good]}), \
     patch.object(nl.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'','')):
    check(nl.writeback() == {'left':'retired','good':1}, 'a retired host row was retried')
retired = nl.WRITEBACK.with_name('remote-writeback-retired.jsonl')
check(not nl.WRITEBACK.exists() and json.loads(retired.read_text())['host'] == 'left', 'a retired host row was lost or kept queued')
nl.WRITEBACK.write_text(json.dumps(dict(pending[0], host='left')) + '\n')
with patch.object(machine_allocator,'read_registry',side_effect=OSError), \
     patch.object(nl.subprocess,'run',return_value=subprocess.CompletedProcess([],255,'','')):
    nl.writeback()
check(nl.WRITEBACK.exists(), 'an unreadable registry retired a row')

# The other machines sweep only on this machine's yes, so the nightly run gives it, and a failure there never stops the sweep here.
for broken in (None, OSError("no hc")):
    ran = []

    def fake_run(argv, **kw):
        ran.append(argv[2:])
        if broken and argv[2] == "fleet":
            raise broken
        return subprocess.CompletedProcess(argv, 0, "", "")
    with patch.object(nl.subprocess, "run", side_effect=fake_run):
        said = nl.cleanup()
    check(said == "ok" and ran == [["fleet", "--event", "Nightly", "--others"], ["tick", "--event", "Nightly"]], f"nightly cleanup ran {ran}: {said}")

# A config with a login of its own never spends another one, and never reads that one's chats (27 Dec 2026).
mine = TMP / "own-login"
(mine / "projects/-home-me--agents").mkdir(parents=True)
chat = put(mine / "projects/-home-me--agents/dddddddd-0000-0000-0000-000000000001.jsonl", 1)
for repo in ("dev/own/shop", "dev/acme/api"):
    (nl.HOME / repo / ".context").mkdir(parents=True)
    put(nl.HOME / repo / ".context/config-lessons.md", 1)
import boundaries  # noqa: E402
import quota_resume  # noqa: E402
with patch.object(nl, "own_login", return_value=("own", str(mine))), patch.dict(os.environ, CLAUDE_CONFIG_DIR="/acme-login"), \
        patch.object(boundaries, "origin", return_value=""), patch.object(boundaries, "profile_of", side_effect=lambda remote="", path="": "acme" if "acme" in path else "own"), \
        patch.object(quota_resume, "soft_stop", return_value=None) as asked:
    got = nl.source_files()
    check(got["claude-local"] == [chat] and [p.parent.parent.name for p in got["config-lessons"]] == ["shop"] and len(got) == 2, f"only its own: {got}")
    check(nl.agent_env()["CLAUDE_CONFIG_DIR"] == str(mine), "the agent starts on the config's login")
    nl.quota_soft_stop()
    check(asked.call_args.kwargs["folder"] == str(mine), "the meter of that login decides")

# ---------------------------------------------------------------- two logins, one job (29 Dec 2026)
STAND_IN = """import json, os, re, sys
from pathlib import Path
prompt = Path(sys.argv[1]).read_text()
manifest = json.loads(Path(re.search(r"Manifest: `([^`]+)`", prompt)[1]).read_text())
items = [i for i in manifest["items"] if i["status"] == "agent"]
with open(os.environ["STAND_IN_CALLS"], "a") as out:
    out.write(json.dumps({"login": os.environ.get("CLAUDE_CONFIG_DIR", ""), "profile": os.environ.get("AGENT_LEARNING_PROFILE", ""),
                          "key": os.environ.get("ANTHROPIC_API_KEY", ""), "chats": sorted(Path(i["path"]).stem for i in items),
                          "prompt": prompt.splitlines()[0], "ledgers": "obligations.py" in prompt}) + "\\n")
Path(re.search(r"Write `([^`]+)` as JSON", prompt)[1]).write_text(json.dumps(
    {"status": "ok", "processed": [i["id"] for i in items], "summary": "read the chats of shopco-api" if os.environ.get("AGENT_LEARNING_PROFILE") else "fine"}))
"""


def test_two_logins_learn_one_after_the_other_each_on_its_own():
    import subprocess as sp
    home = Path(tempfile.mkdtemp(prefix="nightly-logins-")).resolve()
    atexit.register(shutil.rmtree, str(home), True)
    own_dir, default_dir = home / ".claude-own", home / ".claude"
    env = {"HOME": str(home), "NIGHTLY_LEARNING_HOME": str(home), "AGENT_IDENTITY_FILE": str(home / "identity.json"),
           "AGENT_SESSION_LEARNING_DIR": str(home / ".agents/state/session-learning"), "AGENT_MACHINE_REGISTRY": str(home / "machines.json"),
           "CONFIG_REPAIR_STATE": str(home / "repair"), "QUOTA_LOGIN_FILE": str(home / ".claude.json"), "STAND_IN_CALLS": str(home / "calls.jsonl"),
           "AGENT_ORCHESTRATOR_LOG": str(home / "log.jsonl"), "ANTHROPIC_API_KEY": "not-a-key", "AGENT_HOME": str(home / ".agents"), "GIT_CONFIG_GLOBAL": "/dev/null"}
    (home / "identity.json").write_text(json.dumps({"configRepairLogins": ["shopco"], "profiles": {
        "me": {"class": "personal", "owner": True, "emails": ["me@example.invalid"], "logins": {"claude": str(own_dir)}},
        "shopco": {"class": "work", "match": ["ShopCo-Inc"], "emails": ["w@example.invalid"]}}}))
    (home / "machines.json").write_text(json.dumps({"machines": [{"name": "here", "local": True, "ssh": None},
                                                               {"name": "box", "local": False, "ssh": "box"}]}))
    own_dir.mkdir()
    (own_dir / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "me@example.invalid"}}))
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "w@example.invalid"}}))
    for folder, origin in ((".agents", "git@example.invalid:me/config.git"), ("dev/me/notes", "git@example.invalid:me/notes.git"),
                           ("dev/shop/shopco-api", "git@example.invalid:ShopCo-Inc/shopco-api.git")):
        (home / folder).mkdir(parents=True)
        sp.run(["git", "init", "-q", str(home / folder)], check=True)
        sp.run(["git", "-C", str(home / folder), "remote", "add", "origin", origin], check=True)
    mine, work = str(home / "dev/me/notes"), str(home / "dev/shop/shopco-api")

    def chat(login_dir, sid, *folders, age_h=5.0):
        path = login_dir / "projects" / "-p" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps({"type": "user", "cwd": folder, "origin": {"kind": "human"},
                                            "message": {"role": "user", "content": "always link the pull request"}}) + "\n" for folder in folders))
        os.utime(path, (NOW - age_h * 3600,) * 2)
        return path

    (home / "stand_in.py").write_text(STAND_IN)
    saved = {k: os.environ.get(k) for k in env}
    kept = {name: sys.modules.pop(name, None) for name in ("nightly_learning", "config_repair", "config_home")}
    try:
        os.environ.update(env)
        spec = importlib.util.spec_from_file_location("nightly_learning", HERE / "nightly_learning.py")
        m = sys.modules["nightly_learning"] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        import boundaries
        import config_repair
        import quota_resume
        boundaries.foreign_names.cache_clear()
        meters = {str(own_dir): ["", 10.0], "": ["", 10.0]}
        step = {"": 0.0, str(own_dir): 0.0}  # what one batch takes of the week
        calls = lambda: [json.loads(x) for x in (home / "calls.jsonl").read_text().splitlines()] if (home / "calls.jsonl").exists() else []  # noqa: E731

        def meter(folder=None, fresh=None):
            used = sum(1 for c in calls() if c["login"] == (folder or "")) * step[folder or ""]
            why, week = meters[folder or ""]
            return why, week + used

        def stop_of_own(runtime, windows=None, folder=None, model=None):
            why, week = meters[folder or ""]
            return ("seven_day", week, 0) if why else None

        def night():
            (home / "calls.jsonl").unlink(missing_ok=True)
            said = []
            with patch("builtins.print", side_effect=lambda *a, **k: said.append(" ".join(map(str, a)))):
                code = m.learn("manual")
            return code, "\n".join(said), calls()

        bm = lambda name="": json.loads((home / ".agents/state" / f"learning-bookmark{name}.json").read_text())  # noqa: E731
        import types
        with patch.object(config_repair, "meter", side_effect=meter), patch.object(quota_resume, "read_claude_meter", side_effect=lambda folder=None, **_: {"seven_day": {"pct": meter(folder)[1], "resets_at": 4102444800}}) as read, \
                patch.object(quota_resume, "soft_stop", side_effect=stop_of_own), patch.object(m, "pull_remotes", return_value={}), \
                patch.object(m, "writeback", return_value={}), \
                patch.object(m, "agent_command", side_effect=lambda prompt: [sys.executable, str(home / "stand_in.py"), str(prompt)]), \
                patch.object(m, "open_repairs", return_value=([], [])), patch.object(config_repair, "now", lambda: NOW), \
                patch.dict(sys.modules, {"config_home": types.SimpleNamespace(is_home=lambda: (True, "")),
                                         "config_health": types.SimpleNamespace(scan=lambda **_: None),
                                         "outcome_verification": types.SimpleNamespace(scan=lambda: None)}):
            chat(own_dir, "10000000-own", mine)
            chat(own_dir, "10000000-own-in-work", work)
            chat(own_dir, "10000000-own-gone", str(home / "gone"))
            old = chat(default_dir, "20000000-old", work, age_h=80)
            chat(default_dir, "20000000-work", work)
            chat(default_dir, "20000000-personal", mine)
            chat(default_dir, "20000000-mixed", work, mine)
            # A chat of the second profile pulled from a server: its folder there, no git origin.
            chat(home / ".agents/state/remote-evidence/box/claude", "30000000-server", work)

            # The first at its limit: the second still runs, on its own login and only on its own chats.
            meters[str(own_dir)] = ["seven_day is at 96 %", 96.0]
            code, said, ran = night()
            check(code == 0 and [(c["profile"], c["login"], c["chats"], c["key"]) for c in ran] == [("shopco", "", ["20000000-work"], "")],
                  f"only the second ran, on its login, on its chat of today: {ran} {said}")
            check(ran and not ran[0]["ledgers"], "its agent is sent to no record of another login")
            check("me: skipped (quota soft stop: seven_day at 96%)" in said and "shopco: " in said, f"each is named: {said}")
            check("1 chats of other machines not read" in said, f"a server's chat is counted: {said}")
            check("1 chats of another profile not read" in said and "1 chats of no clear profile not read" in said, f"left out and counted: {said}")
            check("read the chats of [other work]" in said and "shopco-api" not in said, f"its words reach the config's line without its names: {said}")
            check(bm().get("lastSuccess") is None and "96%" in bm()["lastSkip"]["why"], f"the first keeps its mark: {bm()}")
            check(bm("-shopco")["lastSuccess"] and bm("-shopco")["from"] == NOW - 27.5 * 3600 and old.exists(),
                  f"the second starts on the day it is switched on: {bm('-shopco')}")
            check(read.called, "a login nobody uses is read with /usage")
            rows = [json.loads(x) for x in (home / "log.jsonl").read_text().splitlines()]
            check([(r["further"], r["ran"]) for r in rows if r["t"] == "learning-login"] == [(False, False), (True, True)], f"one row a login: {rows}")
            status = m.login_status(m.passes()[1])
            check(status["lastSuccess"] and status["startedAt"], f"status says the second's own state: {status}")

            # The next run: the first has room again and 6 % of its week went to repairs. It still learns: only a further
            # login's learning stops at the share and is counted.
            meters[str(own_dir)], step[str(own_dir)], step[""] = ["", 10.0], 6.0, 5.0
            config_repair.log(what="try", key="x", login="me", room=6.0)
            chat(default_dir, "20000000-work-b", work, age_h=4.5)
            code, said, ran = night()
            check([(c["profile"], c["login"], c["chats"]) for c in ran] == [("", str(own_dir), ["10000000-own"]), ("shopco", "", ["20000000-work-b"])],
                  f"its own chats only, at 6 % used too: {ran} {said}")
            used = (config_repair.used_room(login="me"), config_repair.used_room(login="shopco"))
            check(used == (6.0, 5.0) and not [r for r in config_repair.runs(7) if r["what"] in ("learning", "hold") and r["login"] == "me"],
                  f"only the second's learning is counted: {used}")
            check("1 chats of other machines not read" in said, f"the server's chat is counted: {said}")
            import machine_allocator
            second = m.passes()[1]
            pulled = lambda: [k for k in m.source_files(second) if k.startswith("remote:")]
            with patch.object(machine_allocator, "quiet_active", return_value=True):
                quiet = pulled()
            check(pulled() == ["remote:box"] and quiet == [], f"a quiet machine is not read: {pulled()} {quiet}")
            chat(own_dir, "10000000-own-2", mine, age_h=4)
            chat(default_dir, "20000000-work-c", work, age_h=4)
            code, said, ran = night()
            check([c["chats"] for c in ran] == [["10000000-own-2"]] and "shopco: skipped (repairs and learning of 7 days used 5.0 %" in said,
                  f"the second stops at 5 %, the first goes on: {ran} {said}")
            check("30000000-server" not in str(ran) + str(bm()) + str(bm("-shopco")), "the server's chat is in no batch and no bookmark")

            # A fault in one pass leaves the other's mark right, and its own where it was.
            (home / "repair/runs.jsonl").unlink()
            step[str(own_dir)] = step[""] = 0.0
            chat(default_dir, "20000000-work-2", work, age_h=3.8)
            before, real = bm(), m.collect

            def broken(*a, **k):
                if not k["login"].further:
                    raise RuntimeError("boom")
                return real(*a, **k)
            with patch.object(m, "collect", side_effect=broken):
                code, said, ran = night()
            check(code == 1 and [c["chats"] for c in ran] == [["20000000-work-2", "20000000-work-c"]] or
                  code == 1 and [c["chats"] for c in ran] == [["20000000-work-c", "20000000-work-2"]], f"the second ran after the first crashed: {code} {ran} {said}")
            check(bm()["sources"] == before["sources"] and "boom" in bm()["lastSkip"]["why"], f"the crashed one's mark stayed: {bm()}")
            check("20000000-work-2" not in str(bm()) and bm("-shopco")["sources"]["claude-local"]["through"] == NOW - 3.8 * 3600, "the other's mark moved")

            # A login signed in to another account reads nothing and pays nothing.
            (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "me@example.invalid"}}))
            chat(default_dir, "20000000-work-3", work, age_h=3)
            chat(own_dir, "10000000-own-3", mine, age_h=3)
            code, said, ran = night()
            check([c["profile"] for c in ran] == [""] and "not signed in to an address of this profile" in said, f"wrong account: {ran} {said}")
            (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "w@example.invalid"}}))

            # The hourly retry starts the job for a login that is still due, only when that one has room.
            def retry():
                kicked = []
                with patch.object(m, "PLIST", Path(__file__)), patch.object(quota_resume, "claude_windows", return_value={}), \
                        patch.object(m.subprocess, "run", side_effect=lambda argv, **k: kicked.append(argv[1]) or sp.CompletedProcess(argv, 0, "", "")):
                    return m.again(), [w for w in kicked if w == "kickstart"]
            record = bm("-shopco")
            record.pop("lastSuccess")
            m._write_json(m.bookmark_of(m.passes()[1]), record)
            meters[""] = ["five_hour is at 99 %", 10.0]
            check(retry() == ("waits: the limit is needed for work now", []), "the due login is at its stop")
            meters[""] = ["", 10.0]
            check(retry() == ("started", ["kickstart"]), "the due login has room")

            # The start time can be pinned: nothing older than it is read.
            with patch("builtins.print"):
                check(m.main(["init", "--profile", "shopco", "--since", "2026-12-09T01:00:00"]) == 0 and m.main(["init", "--profile", "me"]) == 1,
                      "only a further login takes a start time")
            check(bm("-shopco")["from"] == NOW - 2.5 * 3600 and not bm("-shopco").get("lastSuccess"), f"pinned: {bm('-shopco')}")

            # A further login's lesson goes into a file of the config's own without that profile's names.
            with patch.dict(os.environ, {"AGENT_LEARNING_PROFILE": "shopco"}):
                m.lesson_add("Read the plan of shopco-api before every build of the thing", "abc1234")
            check("shopco" not in m.LESSONS.read_text(), m.LESSONS.read_text())
    finally:
        for key, value in saved.items():
            os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
        for name, module in kept.items():
            sys.modules.pop(name, None)
            if module is not None:
                sys.modules[name] = module


test_two_logins_learn_one_after_the_other_each_on_its_own()


@contextlib.contextmanager
def two_sides():
    """A throwaway machine: the config's own checkout and a notes folder (profile me, its own login folder), a work checkout
    (profile shopco, the default login), and a fresh copy of the module and of everything it asks."""
    import subprocess as sp
    with tempfile.TemporaryDirectory() as raw:
        home = Path(raw).resolve()
        own_dir, default_dir = home / ".claude-own", home / ".claude"
        for folder, origin in ((".agents", "me/config"), ("mine", "me/notes"), ("work", "ShopCo-Inc/shop")):
            sp.run(["git", "init", "-q", str(home / folder)], check=True)
            sp.run(["git", "-C", str(home / folder), "remote", "add", "origin", f"git@example.invalid:{origin}.git"], check=True)
        for folder in ("plain", "shop-notes"):
            (home / folder).mkdir()
        identity = {"configRepairLogins": ["shopco"], "profiles": {
            "me": {"class": "personal", "owner": True, "emails": ["me@example.invalid"], "logins": {"claude": str(own_dir)}},
            "shopco": {"class": "work", "match": ["ShopCo-Inc", str(home / "shop-notes")], "emails": ["w@example.invalid"]}}}
        (home / "identity.json").write_text(json.dumps(identity))
        (home / "machines.json").write_text(json.dumps({"machines": [{"name": "here", "local": True, "ssh": None}]}))
        own_dir.mkdir()
        (own_dir / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "me@example.invalid"}}))
        (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "w@example.invalid"}}))

        def chat(sid, *folders, age_h=5.0, login=own_dir):
            path = login / "projects" / "-p" / f"{sid}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(json.dumps({"type": "user", "cwd": str(f), "origin": {"kind": "human"},
                                                "message": {"role": "user", "content": "always link the pull request"}}) + "\n" for f in folders))
            os.utime(path, (NOW - age_h * 3600,) * 2)
            return path
        env = {"HOME": str(home), "NIGHTLY_LEARNING_HOME": str(home), "AGENT_IDENTITY_FILE": str(home / "identity.json"),
               "AGENT_SESSION_LEARNING_DIR": str(home / ".agents/state/session-learning"), "AGENT_MACHINE_REGISTRY": str(home / "machines.json"),
               "CONFIG_REPAIR_STATE": str(home / "repair"), "QUOTA_LOGIN_FILE": str(home / ".claude.json"), "GIT_CONFIG_GLOBAL": "/dev/null",
               "AGENT_ORCHESTRATOR_LOG": str(home / "log.jsonl"), "AGENT_HOME": str(home / ".agents")}
        kept = {name: sys.modules.pop(name, None) for name in ("nightly_learning", "config_repair", "config_home")}
        try:
            with patch.dict(os.environ, env):
                spec = importlib.util.spec_from_file_location("nightly_learning", HERE / "nightly_learning.py")
                m = sys.modules["nightly_learning"] = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(m)
                import boundaries
                import config_repair
                boundaries.foreign_names.cache_clear()
                boundaries.folder_profile.cache_clear()
                getattr(boundaries, "other_places", boundaries.folder_profile).cache_clear()
                yield types.SimpleNamespace(m=m, home=home, mine=home / "mine", work=home / "work", plain=home / "plain",
                                            own_dir=own_dir, default_dir=default_dir, chat=chat, identity=identity,
                                            repair=config_repair, boundaries=boundaries)
        finally:
            for name, module in kept.items():
                sys.modules.pop(name, None)
                if module is not None:
                    sys.modules[name] = module


def test_a_chat_that_moved_to_a_gone_or_foreign_folder_is_nobodys():
    with two_sides() as t:
        cases = {"stayed": [t.mine, t.mine], "plain folder": [t.mine, t.plain], "gone folder": [t.mine, t.home / "deleted"],
                 "other profile": [t.mine, t.work], "other profile by path": [t.mine, t.home / "shop-notes"]}
        got = {name: t.m.chat_side("claude-local", t.chat(name, *folders)) for name, folders in cases.items()}
        check(got == {"stayed": "me", "plain folder": "me", "gone folder": None, "other profile": None,
                      "other profile by path": None}, f"sides: {got}")


test_a_chat_that_moved_to_a_gone_or_foreign_folder_is_nobodys()


def test_a_chat_is_read_once_and_then_only_its_new_lines():
    """30 Dec 2026: the hourly look at the nightly run opened every chat whole, 46 s of a 50 s limit."""
    with two_sides() as t:
        m = t.m
        login, read = m.passes()[0], []
        chat = t.chat("grows", t.mine, t.plain, age_h=5)
        old = lambda: os.utime(chat, (NOW - 5 * 3600,) * 2)  # noqa: E731
        look = lambda: m.lag({}, {"claude-local": [chat]}, login)["unlearned"]  # noqa: E731
        check(look() == 1, "a chat of this login counts")
        kept = json.loads((m.RUNS / "chat-folders.json").read_text())
        check({path: row[:3] for path, row in kept.items()} == {str(chat): [chat.stat().st_ino, chat.stat().st_size, [str(t.mine), str(t.plain)]]}, f"kept: {kept}")
        m.FOLDERS.clear()  # the next process
        with patch.object(m, "CWD", types.SimpleNamespace(findall=lambda part: read.append(len(part)) or [])):
            check(look() == 1 and not any(read), f"nothing new, nothing read: {read}")
        with chat.open("a") as out:
            out.write(json.dumps({"cwd": str(t.work)}))
        old()
        check(look() == 0, "a line still being written counts already")
        with chat.open("a") as out:
            out.write("\n")
        old()
        m.FOLDERS.clear()
        check(look() == 0 and m.chat_folders("claude-local", chat) == [str(t.mine), str(t.plain), str(t.work)], "the new folder takes it from this login")
        text, other = chat.read_text(), str(t.plain)[:-1] + "_"
        chat.write_text(text.replace(str(t.plain), other))
        check(m.folders_named(chat) == [str(t.mine), other, str(t.work)], "a chat rewritten in place is read again")
        chat.write_text(text)
        (m.RUNS / "chat-folders.json").unlink()
        m.FOLDERS.clear()
        with patch.object(m, "FOLDERS_SAVE", 10):
            m.folders_named(chat)
        check((m.RUNS / "chat-folders.json").exists(), "a look that is ended before its end keeps what it read")
        chat.unlink()
        t.chat("other", t.mine, age_h=5)
        m.lag({}, {"claude-local": [chat.with_name("other.jsonl")]}, login)
        check(str(chat) not in json.loads((m.RUNS / "chat-folders.json").read_text()), "a chat that is gone leaves the list")


test_a_chat_is_read_once_and_then_only_its_new_lines()


def test_a_chat_start_takes_the_hourly_measure_until_the_next_run():
    with two_sides() as t:
        m, late = t.m, {"lagDays": 9.0, "unlearned": 3, "sources": {"claude-local": {"items": 3, "lagDays": 9.0}}}
        bm = {"lastRun": "one"}
        with patch.object(m, "load_bookmark", lambda: bm), patch.object(m, "lag", lambda *a: late), patch.object(m, "pending_count", lambda: 3):
            m.status()
        fine = {"lagDays": 0.0, "unlearned": 0, "sources": {}}
        with patch.object(m, "lag", lambda *a: measured.append(1) or fine), patch.object(m, "pending_count", lambda: 0):
            measured = []
            check("9.0d old" in m.slo_warning(bm) and not measured, "the hourly measure is taken")
            check(m.slo_warning({"lastRun": "two"}) == "" and measured, "a run since then: measured again")
            measured.clear()
            with patch.object(m, "now", lambda: NOW + 3 * 3600):
                check(m.slo_warning(bm) == "" and measured, "an old measure is none")


test_a_chat_start_takes_the_hourly_measure_until_the_next_run()


def test_a_listed_chat_that_is_another_profiles_leaves_and_a_session_start_opens_none():
    with two_sides() as t:
        m, login = t.m, t.m.passes()[0]
        late = t.home / "late"
        chat = t.chat("unclear", late, age_h=30)
        t.chat("newer", t.mine, age_h=5)

        def run(bm, name):
            manifest = m.collect(t.home / name, bm=bm, login=login)
            return manifest, m.advance(bm, manifest, {i["id"] for i in manifest["items"]}, t.home / "parked.jsonl")

        _, bm = run({"version": 1, "sources": {"claude-local": {"through": NOW - 100 * 3600}}}, "one")
        opened, real = [], m.chat_side
        with patch.object(m, "chat_side", lambda source, path: opened.append(path.stem) or real(source, path)):
            told = m.lag(bm, m.source_files(login), login)
        check("unclear" not in opened and told.get("skipped") == {"unclear": 1}, f"counted, not opened: {opened} {told}")
        sp = __import__("subprocess")
        sp.run(["git", "init", "-q", str(late)], check=True)
        sp.run(["git", "-C", str(late), "remote", "add", "origin", "git@example.invalid:ShopCo-Inc/late.git"], check=True)
        t.boundaries.folder_profile.cache_clear()
        manifest, bm = run(bm, "two")
        check(not [i for i in manifest["items"] if i["path"] == str(chat)] and "unclear" not in bm["sources"]["claude-local"],
              f"the other profile's: not read, off the list: {bm['sources']['claude-local']}")


test_a_listed_chat_that_is_another_profiles_leaves_and_a_session_start_opens_none()


def test_a_later_folder_is_judged_by_what_it_names_and_holds():
    with two_sides() as t:
        sp = __import__("subprocess")
        for folder, origin in (("dev/shop-api", "ShopCo-Inc/api"), ("notes-repo", "me/repo")):
            sp.run(["git", "init", "-q", str(t.home / folder)], check=True)
            sp.run(["git", "-C", str(t.home / folder), "remote", "add", "origin", f"git@example.invalid:{origin}.git"], check=True)
        sp.run(["git", "init", "-q", str(t.home / "bare-checkout")], check=True)
        for folder in ("shopco-export", "plain/sub", "bare-checkout/sub"):
            (t.home / folder).mkdir(parents=True, exist_ok=True)
        later = {"names the other profile": t.home / "shopco-export", "no origin": t.home / "bare-checkout/sub",
                 "above the other repositories": t.home / "dev", "far above them": t.home,
                 "deleted in my repo": t.home / "notes-repo/deleted/deep", "gone worktree": t.mine / ".claude/worktrees/x",
                 "deleted in the other repo": t.work / "deleted", "deleted outside": t.home / "plain/deleted",
                 "plain": t.home / "plain/sub"}
        got = {name: t.m.chat_side("claude-local", t.chat(name, t.mine, folder)) for name, folder in later.items()}
        stays = {"deleted in my repo", "gone worktree", "plain"}
        check(got == {name: "me" if name in stays else None for name in later}, f"sides: {got}")


test_a_later_folder_is_judged_by_what_it_names_and_holds()


def test_a_plain_folder_above_work_checkouts_anywhere_is_unclear():
    with two_sides() as t:
        sp = __import__("subprocess")
        for folder, origin in (("elsewhere/shop", "ShopCo-Inc/a"), (".herdr/worktrees/shop", "ShopCo-Inc/b"), ("up/a/b/shop", "ShopCo-Inc/c"),
                               ("code/shop", "ShopCo-Inc/d"), ("mine-only/notes", "me/e")):
            sp.run(["git", "init", "-q", str(t.home / folder)], check=True)
            sp.run(["git", "-C", str(t.home / folder), "remote", "add", "origin", f"git@example.invalid:{origin}.git"], check=True)
        (t.home / "linked").mkdir()
        (t.home / "linked/code").symlink_to(t.home / "code")
        for folder in ("empty/a/b", "mine-only/more"):
            (t.home / folder).mkdir(parents=True)
        later = {"beside": "elsewhere", "hidden": ".herdr", "three down": "up", "through a link": "linked",
                 "own only": "mine-only", "plain": "empty", "own checkout": "mine"}
        got = {name: t.m.chat_side("claude-local", t.chat(name, t.mine, t.home / folder)) for name, folder in later.items()}
        stays = {"own only", "plain", "own checkout"}
        check(got == {name: "me" if name in stays else None for name in later}, f"sides: {got}")
        with patch.object(t.m, "BELOW_MAX", 0):
            getattr(t.m, "checkouts_below", t.boundaries.folder_profile).cache_clear()
            big = [t.m.chat_side("claude-local", t.chat(f"big-{n}", t.mine, t.home / folder)) for n, folder in enumerate(("empty", "mine-only/notes"))]
        check(big == [None, "me"], f"a plain folder too big to look through is unclear, an own checkout is not: {big}")


test_a_plain_folder_above_work_checkouts_anywhere_is_unclear()


def test_an_unclear_chat_is_read_once_its_folder_is_known():
    with two_sides() as t:
        m, login = t.m, t.m.passes()[0]
        late = t.home / "late"
        chat = t.chat("unclear", late, age_h=30)
        t.chat("newer", t.mine, age_h=5)
        start = {"version": 1, "sources": {"claude-local": {"through": NOW - 100 * 3600}}}

        def run(bm, name):
            manifest = m.collect(t.home / name, bm=bm, login=login)
            got = sorted(Path(i["path"]).stem for i in manifest["items"] if i["status"] == "agent")
            return got, m.advance(bm, manifest, {i["id"] for i in manifest["items"]}, t.home / "parked.jsonl")

        got, bm = run(start, "one")
        entry = bm["sources"]["claude-local"]
        check(got == ["newer"] and entry["through"] == NOW - 5 * 3600, f"the mark moves on past it: {got} {entry}")
        check(list(entry.get("unclear") or {}) == [str(chat)], f"and it is kept on a list: {entry}")
        check(m.lag(bm, m.source_files(login), login)["skipped"] == {"unclear": 1}, "and counted")
        sp = __import__("subprocess")
        sp.run(["git", "init", "-q", str(late)], check=True)
        sp.run(["git", "-C", str(late), "remote", "add", "origin", "git@example.invalid:me/late.git"], check=True)
        t.boundaries.folder_profile.cache_clear()
        got, bm = run(bm, "two")
        entry = bm["sources"]["claude-local"]
        check(got == ["unclear"] and entry["through"] == NOW - 5 * 3600 and "unclear" not in entry,
              f"read once its folder is known, the mark where it was: {got} {entry}")
        with patch.object(m, "UNCLEAR_MAX", 2):
            for n in range(4):
                t.chat(f"lost-{n}", t.home / "nowhere", age_h=4 - n / 10)
            _, bm = run(bm, "three")
        kept = sorted(Path(p).stem for p in bm["sources"]["claude-local"]["unclear"])
        check(kept == ["lost-2", "lost-3"], f"the list is bounded, the newest stay: {kept}")
        for path in (t.own_dir / "projects" / "-p").glob("lost-*"):
            path.unlink()
        _, bm = run(bm, "four")
        check("unclear" not in bm["sources"]["claude-local"], f"a file that is gone leaves the list: {bm}")


test_an_unclear_chat_is_read_once_its_folder_is_known()


def test_a_further_logins_batch_fits_the_share_left_and_counts_whatever_happens():
    with two_sides() as t:
        import quota_resume
        m, cr = t.m, t.repair
        second = m.passes()[1]
        week, silent, held = {"pct": 10.0, "resets_at": 4102444800}, [], []

        def usage(folder=None, **_):
            if silent:
                raise RuntimeError("no answer")
            return {"seven_day": dict(week)}
        t.chat("40000000-0000-0000-0000-000000000001", t.work, login=t.default_dir)
        bm = m.start_bookmark(second, write=False)
        with patch.object(quota_resume, "read_claude_meter", side_effect=usage), patch.object(cr, "now", lambda: NOW), \
                patch.dict(sys.modules, {"config_home": types.SimpleNamespace(is_home=lambda: (True, ""))}):
            silent.append(1)
            with patch.object(cr, "meter", return_value=("", 10.0)):  # an old reading on file says there is room
                check("cannot be read now" in m.pays(second), f"no answer is no room: {m.pays(second)!r}")
            silent.clear()
            full = m.CAPS["normal"]["tokens"]
            caps = lambda left, mode="catch-up": m.collect(t.home / f"c{left}", mode, dict(bm), login=second, left=left)["caps"]["tokens"]
            check((caps(5.0), caps(0.5)) == (full, full // 10), f"no catch-up caps, and the cap shrinks: {caps(5.0)} {caps(0.5)}")
            with patch.dict(m.CAPS, {"normal": {"tokens": 10, "items": 5, "seconds": 60}}):
                taken = lambda left: [i["status"] for i in m.collect(t.home / f"o{left}", "normal", dict(bm), login=second, left=left)["items"]]
                check((taken(5.0), taken(2.5)) == (["agent"], []), f"a part-used share takes nothing that does not fit: {taken(2.5)}")

            def agent(run_dir, manifest, login):
                held.append(cr.used_room(login="shopco"))
                week["pct"] = 12.0
                return {"status": "ok", "summary": "s", "processed": [i["id"] for i in manifest["items"]]}
            night = lambda stamp: m.learn_login(second, "manual", True, False, 1, stamp, NOW)
            with patch.object(m, "run_agent", side_effect=agent):
                got = night("one")
            check((got["mode"], held, cr.used_room(login="shopco")) == ("normal", [5.0], 2.0),
                  f"all that is left is held before the start, then what was taken: {got['mode']} {held} {cr.used_room(login='shopco')}")

            def mute(run_dir, manifest, login):
                silent.append(1)
                return {"status": "ok", "summary": "s", "processed": [i["id"] for i in manifest["items"]]}
            t.chat("40000000-0000-0000-0000-000000000002", t.work, login=t.default_dir, age_h=4)
            with patch.object(m, "run_agent", side_effect=mute):
                night("two")
            check(cr.used_room(login="shopco") == 5.0, f"a meter that stops answering costs all that was held: {cr.used_room(login='shopco')}")


test_a_further_logins_batch_fits_the_share_left_and_counts_whatever_happens()


def test_a_broken_identity_reads_nothing_and_a_stray_entry_stops_nothing():
    with two_sides() as t:
        m = t.m
        t.chat("50000000-0000-0000-0000-000000000001", t.work, login=t.default_dir)
        path = t.home / "identity.json"
        path.write_text(json.dumps({**t.identity, "configRepairLogins": [{"name": "shopco"}, 7, "shopco"]}))
        try:
            names = [login.name for login in m.passes()]
        except TypeError as exc:
            names = str(exc)
        check(names == ["me", "shopco"], f"a stray entry is passed over: {names}")
        path.write_text(json.dumps({**t.identity, "configRepairLogins": 7}))
        try:
            check([login.name for login in m.passes()] == ["me"], "no list, no further login")
        except TypeError as exc:
            check(False, f"no list raised: {exc}")
        for text in ("{broken", "[1]", "{}", '{"profiles": {}}', '{"profiles": []}', '{"profiles": "me"}'):
            path.write_text(text)
            m.SUMMARY.unlink(missing_ok=True)
            logins = m.passes()
            check([m.source_files(login) for login in logins] == [{}], f"{text}: nothing is read: {m.source_files(logins[0])}")
            said = []
            with patch("builtins.print", side_effect=lambda *a, **k: said.append(" ".join(map(str, a)))), \
                    patch.object(m, "open_repairs", return_value=([], [])), patch.object(m, "agent_command") as agent, \
                    patch.dict(sys.modules, {"config_health": types.SimpleNamespace(scan=lambda **_: None),
                                             "outcome_verification": types.SimpleNamespace(scan=lambda: None)}):
                code = m.learn("manual")
            check(code == 1 and not agent.called and "identity.local.json cannot be read" in "\n".join(said) and not m.BOOKMARK.exists(),
                  f"{text}: the run says so and keeps no mark: {code} {said}")
            line = m.SUMMARY.read_text() if m.SUMMARY.exists() else ""
            check("identity.local.json cannot be read" in line, f"{text}: and the morning line says it: {line[:200]!r}")
            paid = t.repair.payer()
            check(paid[0] is None and "identity.local.json" in paid[1], f"{text}: no login pays for a repair: {paid}")


test_a_broken_identity_reads_nothing_and_a_stray_entry_stops_nothing()

shutil.rmtree(TMP, ignore_errors=True)
if FAILS:
    print("FAIL\n" + "\n".join(FAILS))
    sys.exit(1)
print("ok: nightly_learning")
