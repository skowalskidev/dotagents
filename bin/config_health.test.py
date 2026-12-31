#!/usr/bin/env python3
"""bin/config_health.py both ways: every broken-part class it exists for is found, and a healthy config,
a stale session's old failure and a one-session blip stay silent. Transcript failures arrive through the event log
(bin/config_events.py, state under the throwaway HOME), so they outlive a deleted transcript and age out of the
window; a failing extractor is itself reported. Runs in a throwaway HOME."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

TOOL = Path(__file__).with_name("config_health.py")


def run(home, *args, launchctl=""):
    fake = Path(home) / "launchctl.txt"
    fake.write_text(launchctl)
    env = dict(os.environ, CONFIG_HEALTH_HOME=str(home), CONFIG_HEALTH_LAUNCHCTL=str(fake),
               CONFIG_HEALTH_CLAUDE="/usr/bin/false", CONFIG_HEALTH_QUEUE=str(Path(home) / "queue"),
               CLAUDE_MODEL_CATALOG_DIR=str(Path(home) / "catalog"))
    p = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


def make_home(tmp):
    home = Path(tmp)
    agents = home / ".agents"
    (agents / "hooks").mkdir(parents=True)
    (agents / "state").mkdir()
    good = agents / "hooks" / "good.sh"
    good.write_text("#!/bin/bash\nexit 0\n")
    good.chmod(0o755)
    badpy = agents / "hooks" / "broken.py"
    badpy.write_text("#!/usr/bin/env python3\ndef (:\n")
    badpy.chmod(0o755)
    noexec = agents / "hooks" / "noexec.sh"
    noexec.write_text("#!/bin/bash\n")
    settings = {"hooks": {"PreToolUse": [{"hooks": [
        {"command": "$HOME/.agents/hooks/good.sh"},
        {"command": "$HOME/.agents/hooks/missing.sh"},
        {"command": "$HOME/.agents/hooks/broken.py"},
        {"command": "$HOME/.agents/hooks/noexec.sh"},
        {"command": "python3 $HOME/.agents/hooks/good.sh --flag SECRET_ARG"}]}]}}
    (agents / "settings.json").write_text(json.dumps(settings))
    venv = home / "tool" / ".venv" / "bin"
    venv.mkdir(parents=True)
    os.symlink(str(home / "gone" / "python3.99"), str(venv / "python"))
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {
        "venvtool": {"command": str(venv / "python"), "args": ["--token", "SECRET_ARG"]},
        "fine": {"command": "/bin/sh"},
        "remote": {"type": "http", "url": "https://example.invalid"}}}))
    proj = home / ".claude" / "projects" / "p"
    proj.mkdir(parents=True)
    now = time.time()

    def hook_err(ts, cmd, event="Stop"):
        return {"timestamp": iso(ts), "cwd": "/w", "attachment": {"type": "hook_non_blocking_error", "hookEvent": event,
                "hookName": event, "command": cmd, "stderr": "Traceback\nKeyError: 'x'", "exitCode": 1}}

    def hook_ok(ts, cmd, event="Stop"):
        return {"timestamp": iso(ts), "cwd": "/w", "attachment": {"type": "hook_success", "hookEvent": event,
                "hookName": event, "command": cmd, "stderr": "", "exitCode": "0"}}

    def mcp_err(ts, name, err):
        return {"timestamp": iso(ts), "attachment": {"type": "deferred_tools_delta", "failedMcpServers": [
                {"name": name, "errorCode": err.split(":")[0], "error": err}]}}

    sessions = {
        "s1.jsonl": [hook_err(now - 600, "$HOME/.agents/bin/crashy.py hook"), mcp_err(now - 600, "dead", "CONNECTION_CLOSED"),
                     mcp_err(now - 500, "blip", "CONNECTION_CLOSED"), mcp_err(now - 400, "blip", "CONNECTION_CLOSED"),
                     mcp_err(now - 300, "blip", "CONNECTION_CLOSED"),
                     mcp_err(now - 200, "repaired", "ENOENT: no such file or directory, posix_spawn '/bin/sh'")],
        "s2.jsonl": [hook_err(now - 300, "$HOME/.agents/bin/crashy.py hook"), mcp_err(now - 300, "dead", "CONNECTION_CLOSED"),
                     mcp_err(now - 250, "repaired", "ENOENT: no such file or directory, posix_spawn '/bin/sh'"),
                     hook_err(now - 90000, "$HOME/.agents/bin/old.py hook"), hook_err(now - 90000, "$HOME/.agents/bin/old.py")],
        # healed: crashed in two sessions, then ran clean after the repair (auto-resolves)
        # halfhealed: crashed on Stop and UserPromptSubmit, ran clean only on UserPromptSubmit (still broken)
        "s3.jsonl": [hook_err(now - 900, "$HOME/.agents/bin/healed.py hook"),
                     hook_err(now - 900, "$HOME/.agents/bin/halfhealed.py hook"),
                     hook_err(now - 890, "$HOME/.agents/bin/halfhealed.py hook", "UserPromptSubmit")],
        "s4.jsonl": [hook_err(now - 800, "$HOME/.agents/bin/healed.py hook"),
                     hook_err(now - 800, "$HOME/.agents/bin/halfhealed.py hook"),
                     hook_ok(now - 700, "$HOME/.agents/bin/healed.py hook"),
                     hook_ok(now - 700, "$HOME/.agents/bin/halfhealed.py hook", "UserPromptSubmit")],
    }
    for name, recs in sessions.items():
        (proj / name).write_text("".join(json.dumps(r) + "\n" for r in recs) + "not json\n")
    return home


# Hook kills per UTC day and the sessions they hit, from the real event log of 11-22 Dec 2026.
RECORDED = {
    ("hooks/connector-first-guard.py", "Stop"): {15: (140, 2), 16: (600, 2), 17: (499, 3), 18: (58, 2), 19: (2, 2),
                                                 20: (19, 3), 21: (307, 2), 22: (2, 1)},
    ("hooks/config-status.sh", "SessionStart"): {11: (8, 8), 12: (19, 17), 13: (4, 4), 14: (30, 28), 15: (11, 11),
                                                 16: (35, 32), 17: (47, 47), 18: (3, 3), 20: (1, 1), 21: (2, 2)},
    ("bin/quota_resume.py", "PreToolUse"): {12: (8, 4), 14: (2, 1), 15: (5, 2), 16: (3, 2), 17: (21, 6), 20: (6, 1),
                                            21: (18, 9)},
    ("hooks/orchestrator-walk-guard.py", "PreToolUse"): {12: (6, 3), 17: (17, 5), 20: (6, 1), 21: (12, 6)},
}
PR_READ_FAILURES = {11: 11, 12: 72, 13: 19, 14: 10, 15: 15, 16: 1003, 17: 2582, 18: 683, 19: 48, 20: 918, 21: 1351}
DAY0 = 1796860800  # 2026-12-10T00:00:00Z


def module(home):
    """config_health loaded on a throwaway home, for checks that need its clock."""
    env = {"CONFIG_HEALTH_HOME": str(home), "CONFIG_HEALTH_QUEUE": str(Path(home) / "queue"),
           "CONFIG_HEALTH_LAUNCHCTL": str(Path(home) / "launchctl.txt")}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    (Path(home) / "launchctl.txt").write_text("")
    try:
        spec = importlib.util.spec_from_file_location("config_health_under_test", TOOL)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    return mod


def behaviour_after_landing(check):
    """A landing nobody read in a day is one health line, told to the config lead once (KPIS.md 4)."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        home = make_home(tmp)
        state, now = home / ".agents" / "state", time.time()
        (state / "auditor").mkdir()
        (state / "auditor" / "clauses.json").write_text(json.dumps({"C5": {"state": "live", "live_at": now - 26 * 3600, "events": []}}))
        def landing(sha, ago, clause):
            return {"sha": sha, "real_use": {"at": now - ago * 3600, "clauses": {clause: "the next walk"}, "kept": {}}}
        (state / "outcomes.json").write_text(json.dumps({"a": landing("abc12345def", 25, "C5"), "b": landing("fff00000aaa", 1, "C6")}))
        rc, line = run(home, "session-line")
        check("an unread landing is one health line", "kpi:real-use-after-landing" in line and "1 landing(s) unread, oldest abc12345: C5 no result" in line
              and "C6" not in line, line)
        import outcome_verification
        other = state / "other.json"
        other.write_text('{"x":1}')  # one line, so a rewrite of the same data still shows
        with mock.patch.object(outcome_verification, "state_path", lambda: other):
            h, sent = module(tmp), []
            check("a store that is not this config's is never written", h.tell_unread(send=lambda text: sent.append(text) or True) == 0
                  and other.read_text() == '{"x":1}' and not sent, other.read_text())
        old, os.environ["AGENT_OUTCOME_STATE"] = os.environ.get("AGENT_OUTCOME_STATE"), str(state / "outcomes.json")
        try:
            h, sent = module(tmp), []
            check("nobody there: nothing counts as told", h.tell_unread(send=lambda text: False) == 0 and h.tell_unread(send=lambda text: sent.append(text) or True) == 1,
                  str(sent))
            check("the message names the landing, the clause and its event", "abc12345: C5 no result; shows when: the next walk" in sent[0], sent[0])
            check("told once", h.tell_unread(send=lambda text: sent.append(text) or True) == 0 and len(sent) == 1, str(sent))
        finally:
            os.environ.pop("AGENT_OUTCOME_STATE") if old is None else os.environ.__setitem__("AGENT_OUTCOME_STATE", old)


def bash_runner(check):
    """A guard that fails inside hooks/bash-guards.py is a broken part under its own name, until it runs clean again."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        h, now = module(tmp), time.time()
        (h.PROJECTS).mkdir(parents=True, exist_ok=True)
        h.EVENTS.mkdir(parents=True, exist_ok=True)
        log = h.EVENTS / "bash-guards.jsonl"
        row = dict(component="hooks/g.py", hook_event="PreToolUse")
        rows = [dict(row, kind="hook_error", outcome="error", reason="KeyError: 'x'", ts=iso(now - 600 + i), session_id=f"s{i}") for i in range(3)]
        log.write_text("".join(json.dumps(r) + "\n" for r in rows) + "cut off")
        found = {f["part"]: f for f in h.transcript_findings()}
        check("a guard failing inside the Bash runner is a broken part", found.get("hooks/g.py", {}).get("sessions") == 3, found)
        with open(log, "a") as fh:
            fh.write("\n" + json.dumps(dict(row, kind="hook_ok", ts=iso(now - 60), session_id="s9")) + "\n")
        check("and repaired after its next clean run", "hooks/g.py" not in {f["part"] for f in h.transcript_findings()})
        (Path(tmp) / ".agents" / "settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "$HOME/.agents/hooks/bash-guards.sh"}]}]}}))
        broken = {f["part"] for f in h.static_findings()}
        check("a missing Bash hook or runner is a broken part", {"hooks/bash-guards.sh", "hooks/bash-guards.py"} <= broken, sorted(broken))
        with open(log, "a") as fh:
            fh.write(json.dumps(dict(row, component="hooks/bash-guards.py", kind="hook_error", outcome="error", reason="exit 1", ts=iso(now - 50), session_id="s1")) + "\n")
        check("one failed run of the runner is seen at once", "hooks/bash-guards.py" in {f["part"] for f in h.transcript_findings()})
        with open(log, "a") as fh:
            fh.write(json.dumps(dict(row, component="hooks/bash-guards.py", kind="hook_ok", ts=iso(now - 40), session_id="s2")) + "\n")
        check("and gone after its next clean run", "hooks/bash-guards.py" not in {f["part"] for f in h.transcript_findings()})
        check("a missing guard catalog is a broken part", "contracts/bash_guards.json" in {f["part"] for f in h.static_findings()})
        (Path(tmp) / ".agents" / "settings.json").write_text(json.dumps({"hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": "$HOME/.agents/hooks/bash-after.sh"}]}]}}))
        broken = {f["part"] for f in h.static_findings()}
        check("the hook after a command, its runner and its list are seen the same way",
              {"hooks/bash-after.sh", "hooks/bash-guards.py", "contracts/bash_after.json"} <= broken and "contracts/bash_guards.json" not in broken,
              sorted(broken))


def replay(check):
    """The checks run at the end of each recorded day: every real failure on its first day, no load peak."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        h = module(tmp)
        events = [{"kind": "hook_error", "outcome": "timed_out", "component": comp, "hook_event": ev, "reason": "ran 10041 ms",
                   "ts": iso(DAY0 + (day - 10) * 86400 + 60 + i), "session_id": f"s{i % sessions}"}
                  for (comp, ev), days in RECORDED.items() for day, (n, sessions) in days.items() for i in range(n)]
        h.config_events.update = lambda **_: None
        h.config_events.freshness = lambda *_: ""
        h.config_events.hook_ok = lambda *_: {}
        h.config_events.query = lambda kinds, since, state: [e for e in events if h.config_events.parse_ts(e["ts"]) >= since]
        (Path(tmp) / "queue").mkdir()
        with open(Path(tmp) / "queue" / "work-queue-hook.log", "w") as fh:
            for day, n in PR_READ_FAILURES.items():
                for i in range(n):
                    at = time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(DAY0 + (day - 10) * 86400 + 60 + i * 30))
                    fh.write(f"{at} open_prs /r: GitHub PR inventory timed out after 5.0 s; holding cached facts (15 PRs)\n")
        got = {}
        whole = h._tail
        h._tail = lambda path, limit: whole(path, 8 << 20)  # the day under test is not the log's end here
        for day in range(11, 23):
            now = DAY0 + (day - 10) * 86400 + 86399
            h._now = lambda now=now: now
            got[day] = {f["part"].split("/")[-1] for f in h.transcript_findings() + h.outcome_findings(now)}
        guard, status, prs = "connector-first-guard.py timeout", "config-status.sh timeout", "work_queue.py PR read"
        want = {11: set(), 12: set(), 13: set(), 14: {status}, 15: {guard}, 16: {guard, status, prs},
                17: {guard, status, prs}, 18: {guard, prs}, 19: set(), 20: {prs}, 21: {guard, prs}, 22: set()}
        for day in want:
            check(f"replay {day} Dec", got[day] == want[day], f"want {sorted(want[day])}, got {sorted(got[day])}")


def outcomes(check):
    """Parts that exit 0 and still miss their outcome, and the life of a repair item."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        home, now = Path(tmp), time.time()
        h = module(tmp)
        (home / "queue").mkdir()
        (home / ".agents" / "bin").mkdir(parents=True)
        (home / ".agents" / "state").mkdir()
        rows = [{"state": "running", "started_at": now - 2 * 86400}] * 11 + [{"state": "queued", "at": now - 9 * 86400}]
        (home / "queue" / "parked.json").write_text(json.dumps(rows))
        sample = lambda part, result: json.dumps({"t": "observation-sample", "part": part, "result": result, "at": iso(now - 60)})
        (home / ".agents" / "state" / "orchestrator-log.jsonl").write_text(
            "\n".join([sample("deploys", "unknown")] * 30 + [sample("queue", "unknown")] * 29 + [sample("queue", "pass")]) + "\n")
        kpi = home / ".agents" / "bin" / "kpi.py"
        kpi.write_text("raise TypeError('float and str')\n")
        fails = [{"kind": "mcp_failed", "outcome": "failed", "component": "mcp:gate", "reason": "Connection closed",
                  "error_class": "CONNECTION_CLOSED", "ts": iso(now - 600), "session_id": f"s{i}"} for i in range(3)]
        h.config_events.update = lambda **_: None
        h.config_events.freshness = lambda *_: ""
        h.config_events.query = lambda *_: fails
        answer = [False]
        h.probe_mcp = lambda name: answer[0]
        h.queue_is_here = lambda: False
        check("the old copy on a server is no queue", "bin/work_queue.py rows" not in [f["part"] for f in h.outcome_findings()])
        h.queue_is_here = lambda: True
        parts = h.scan(deep=True)["parts"]
        check("rows running for days are a missed outcome", "bin/work_queue.py rows" in parts, str(sorted(parts)))
        check("a part that never returns a reading is broken", "observation:deploys" in parts and "observation:queue" not in parts, str(sorted(parts)))
        text_log = home / ".agents" / "state" / "agent-text.jsonl"
        held = lambda: [f["why"] for f in h.outcome_findings() if f["part"] == "bin/agent_sends.py"]
        refused = [{"at": now - 600 * i, "kind": "unproven", "id": str(i)} for i in range(3)]
        text_log.write_text("".join(json.dumps(r) + "\n" for r in refused))
        check("refused agent texts alone are no finding", not held(), str(held()))
        text_log.write_text("".join(json.dumps(r) + "\n" for r in refused + [{"at": now - 8 * 86400, "kind": "his", "id": "o"}]))
        check("a mistake older than a week is no finding", not held(), str(held()))
        text_log.write_text("".join(json.dumps(r) + "\n" for r in refused + [{"at": now - 60, "kind": "his", "id": "1"}]))
        check("a refused text that was his is named", len(held()) == 1 and "1 of 3 texts" in held()[0], str(held()))
        text_log.unlink()
        pass_file, runs, looks = (home / ".agents" / "state" / p for p in ("supervisor/asks-pass.json", "auditor/ask-runs.jsonl", "auditor/log.jsonl"))
        broken = lambda: sorted(f["part"].split("/")[-1] for f in h.check_findings())
        check("a machine that never offers the checks is quiet", not broken())
        for p in (pass_file, runs):
            p.parent.mkdir(parents=True, exist_ok=True)
        def case(name, offered, rows, want, looked=()):
            pass_file.write_text(json.dumps({"/shop": now - offered}))
            runs.write_text("".join(json.dumps({"at": now - at, "ok": ok, "error": "" if ok else "TimeoutExpired"}) + "\n" for at, ok in rows))
            looks.write_text("".join(json.dumps({"by": "itself", "at": iso(now - at), **row}) + "\n" for at, row in looked))
            check(name, broken() == want, str(h.check_findings()))
        case("a good run two hours ago is healthy", 60, [(50000, False), (7000, True)], [])
        case("a first offer a minute ago is no finding", 60, [], [])
        case("an offer that left no record is broken", 2400, [], ["ask_audit.py"])
        case("a good run seven hours ago is healthy", 2400, [(7 * 3600, True)], [])
        case("no record two hours after it was due is broken", 2400, [(11 * 3600, True)], ["ask_audit.py"])
        case("work that starts again after two free days is no finding", 60, [(172800, True)], [])
        case("only failed runs for half a day are broken", 60, [(60000, True), (50000, False), (900, False)], ["ask_audit.py"])
        case("failures that began an hour ago are no finding yet", 60, [(7000, True), (3600, False)], [])
        case("nobody at work is no finding", 90000, [(500000, True), (400000, False)], [])
        case("plan looks that never get an answer are broken", 60, [(600, True)], ["auditor.py"], [(900 * i, {"failed": True}) for i in (3, 2, 1)])
        case("one answered look is healthy", 60, [(600, True)], [], [(2700, {"failed": True}), (1800, {"skipped": "limit"}), (900, {"findings": []})])
        shutil.rmtree(runs.parent)
        pass_file.unlink()
        log = home / ".agents" / "state" / "orchestrator-log.jsonl"
        fresh = log.read_text()
        silent = lambda: any("observer" in f["part"] for f in h.outcome_findings())
        check("an observer that ticked a minute ago is running", not silent())
        log.write_text(json.dumps({"t": "observation-sample", "part": "queue", "result": "pass", "at": iso(now - 600)}) + "\n")
        check("a 10-minute gap is quiet", not silent())
        log.write_text(json.dumps({"t": "observation-sample", "part": "queue", "result": "pass", "at": iso(now - 6000)}) + "\n"
                       + json.dumps({"t": "observation-stop", "at": iso(now - 5900)}) + "\n")
        check("a stopped observer with no work since is quiet", not silent())
        with log.open("a") as fh:
            fh.write(json.dumps({"t": "placement", "at": iso(now - 60)}) + "\n")
        check("an observer stopped and never restarted while work goes on is broken", silent())
        log.write_text((json.dumps({"t": "other", "at": iso(now - 9000), "pad": "x" * 990}) + "\n") * 4500
                       + json.dumps({"t": "placement", "at": iso(now - 60)}) + "\n")
        check("a last reading older than the log tail is broken", silent())
        log.write_text(json.dumps({"t": "other", "at": iso(now - 9000)}) + "\n")
        check("a machine that never ran the observer is quiet", not silent())
        log.write_text(fresh)
        check("a crashing status command is broken", "TypeError" in parts.get("bin/kpi.py units", {}).get("why", ""), str(parts.get("bin/kpi.py units")))
        check("a server that does not connect now is broken", "mcp:gate" in parts, str(sorted(parts)))
        check("a quick scan keeps the deep findings", {"observation:deploys", "bin/kpi.py units"} <= set(h.scan()["parts"]))
        answer[0] = True
        check("a server that connects when probed is not broken", "mcp:gate" not in h.scan(deep=True)["parts"])
        check("a quick scan trusts the last probe", "mcp:gate" not in h.scan()["parts"])
        early = [dict(f) for f in fails]
        fails[:] = [dict(f, ts=iso(time.time() + 1)) for f in early]
        clock = h._now
        h._now = lambda: clock() + 5
        again = h.scan()["parts"].get("mcp:gate", {})
        check("a server that fails after its good probe is broken again", "failed again after" in again.get("why", ""), str(again))
        h.session_line()
        kept = json.loads(h.STATE_JSON.read_text())["parts"]["mcp:gate"]["why"]
        check("a session start does not rewrite a carried item", kept == again["why"], kept)
        h._now = clock
        fails[:] = early
        h.scan(deep=True)
        fails *= 1
        fails += [dict(fails[0], session_id=f"t{i}") for i in range(9)]
        flaky = h.scan(deep=True)["parts"].get("mcp:gate", {})
        check("a server failing many session starts is broken though it connects", "12 sessions" in flaky.get("why", ""), str(flaky))
        # the repair item: unowned, owned, still open after a claim, lapsed, closed by its check, back again
        state = json.loads(h.STATE_JSON.read_text())
        check("new items have no owner", "bin/kpi.py units" in h.unowned(state))
        h.own("bin/kpi.py units", "t9", "read the epoch row")
        state = h.scan(deep=True)
        check("a claim survives a scan and does not close the item", "bin/kpi.py units" in state["parts"]
              and "bin/kpi.py units" not in h.unowned(state) and "owned by t9" in h._line(state["parts"]["bin/kpi.py units"]))
        real = h._now
        h._now = lambda: real() + 49 * 3600
        check("a claim lapses, so a dead owner's item returns", "bin/kpi.py units" in h.unowned(state))
        h._now = real
        for bad in (("nope", "t9", "x"), ("bin/kpi.py units", " ", "x"), ("bin/kpi.py units", "t9", "")):
            try:
                h.own(*bad)
                check(f"own refuses {bad}", False)
            except SystemExit:
                check("own refuses an unknown item or an empty field", True)
        # a claim made while a long scan runs is kept; a session start saves what it adds and drops what was repaired
        slow_query = h.config_events.query
        def claimed_meanwhile(*args):
            h.own("observation:deploys", "t8", "read the observer")
            return slow_query(*args)
        h.config_events.query = claimed_meanwhile
        check("a claim made during a scan is kept", h.scan(deep=True)["parts"]["observation:deploys"].get("claimedBy") == "t8")
        h.config_events.query = slow_query
        rows_file = home / "queue" / "parked.json"
        rows_file.write_text("[]")
        check("a session start drops a repaired quick item", "work_queue.py rows" not in h.session_line())
        rows_file.write_text(json.dumps(rows))
        check("a session start shows and saves a new quick item", "work_queue.py rows" in h.session_line()
              and "owned by t7" in h.own("bin/work_queue.py rows", "t7", "read the rows"))
        kpi.write_text("print('ok')\n")
        state = h.scan(deep=True)
        check("only a passing check closes an item", "bin/kpi.py units" not in state["parts"] and "bin/kpi.py units" in state["closed"])
        kpi.write_text("raise SystemExit(3)\n")
        back = h.scan(deep=True)["parts"]["bin/kpi.py units"]
        check("an item that returns is marked and needs a new owner", back.get("recurred") == 1 and not h.owned(back), str(back))


def red_on_main(check):
    """A red criterion that no undo takes back stands as a repair item until main passes again."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        h, now = module(tmp), time.time()
        kept = Path(tmp) / ".agents" / ".git" / "agent-config-postmerge.jsonl"
        check("a machine that lands nothing is quiet", h.main_findings() == [])
        kept.parent.mkdir(parents=True)
        old = {"result": "red-before", "failing": ["a-check"], "at": iso(now - 7200)}
        stuck = {"result": "fail", "failing": ["b-check"], "revert": None, "at": iso(now - 3600)}
        for name, rows, want in (
                ("red before its landings is an item", [old], ["a-check"]),
                ("an undo that conflicted is one too", [old, stuck], ["a-check", "b-check"]),
                ("a landing that was undone is none", [dict(stuck, revert="c" * 40)], []),
                ("the undo at the next try closes it", [stuck, dict(stuck, revert="c" * 40)], []),
                ("a repair on main closes its own criterion only", [old, stuck, {"result": "repaired", "failing": ["b-check"]}], ["a-check"]),
                ("a run without a verdict closes nothing", [old, {"result": "unknown", "failing": ["a-check"]}], ["a-check"]),
                ("the next green run closes it", [old, stuck, {"result": "pass"}], [])):
            kept.write_text("".join(json.dumps(r) + "\n" for r in rows))
            got = h.main_findings()
            check(name, [c for c in ("a-check", "b-check") if any(c in f["why"] for f in got)] == want and len(got) == bool(want), str(got))
        kept.write_text(json.dumps(old) + "\n")
        parts = h.scan()["parts"]
        check("it waits for an owner like every other item", "main:suite" in parts and "main:suite" in h.unowned({"parts": parts})
              and abs(parts["main:suite"]["firstSeen"] - (now - 7200)) < 2, str(parts.get("main:suite")))
        kept.write_text(json.dumps({"result": "pass"}) + "\n")
        check("a green run takes it off the list", "main:suite" not in h.scan()["parts"])


def compiled_once(check):
    """26 Dec 2026: 62 unchanged files were compiled at every session start, 1.4 s. The result is kept per file version."""
    spec = importlib.util.spec_from_file_location("health_compiled", TOOL)
    health = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(health)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        health.REPO = Path(tmp) / "repo"
        hook = Path(tmp) / "hook.py"
        hook.write_text("x = 1\n")
        check("a good file passes", health.check_command(f"python3 {hook}") is None)
        with mock.patch("importlib.machinery.SourceFileLoader.source_to_code", side_effect=AssertionError("compiled again")):
            check("an unchanged file is not compiled again", health.check_command(f"python3 {hook}") is None)
        check("nothing is written beside the checked file", not (Path(tmp) / "__pycache__").exists())
        hook.write_text("x = = 1\n")
        check("a file that broke since is found", "does not compile (line 1)" in str(health.check_command(f"python3 {hook}")))


def startup(check):
    """hooks/config-status.sh prints this report. Recorded 2026-12-23: killed at its 10 s cap in 35 starts, because its
    branch and health reads ran one after another; each start then lost every line."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        repo = Path(tmp) / ".agents"
        (repo / "bin").mkdir(parents=True)
        reads = repo / "state" / "session-start"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "GIT_"))}
        env["HOME"] = tmp

        def git(*args):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                           env=env, check=True, capture_output=True)

        def stub(name, body):
            (repo / "bin" / name).write_text("import sys, time\n" + body)

        def start(**budget):
            """`calm`: a budget that a busy test machine cannot use up."""
            began = time.monotonic()
            text = subprocess.run(["bash", str(TOOL.parent.parent / "hooks" / "config-status.sh")], env={**env, **budget}, text=True,
                                  capture_output=True, stdin=subprocess.DEVNULL, timeout=60).stdout
            return text, time.monotonic() - began

        def settle():
            end = time.monotonic() + 30
            while list(reads.glob("*.lock")) and time.monotonic() < end:
                time.sleep(0.05)

        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "base")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        for name in ("open", "landed"):
            git("checkout", "-q", "-b", f"config-update/{name}", "main")
            git("commit", "-q", "--allow-empty", "-m", name)
        git("checkout", "-q", "main")
        branches = "config-update/open\\tidle {0} min\\nconfig-update/landed\\tidle {0} min"
        def stubs(age, wait):
            stub("config_branches.py", f"time.sleep({wait})\nprint(sys.argv[-1] + '-read')\nprint('{branches.format(age)}')\n")
            stub("config_land_queue.py", f"time.sleep({wait})\nprint('config-update/open\\twaiting {age} min\\tnot queued')\n")
            stub("config_health.py", f"time.sleep({wait})\nprint('CONFIG BROKEN fixture {age}')\n")
        calm = {"AGENT_START_BUDGET_S": "30"}
        stubs(11, 0)
        text, _ = start(**calm)
        check("a quick start shows each branch report and the health report", all(
            x in text for x in ("LANDABLE (", "ADOPTABLE (", "LANDING LAG", "idle 11 min", "waiting 11 min", "CONFIG BROKEN fixture 11")), text)
        check("alerts come before the branch lists, which can pass the host's 10,000 character cap",
              0 < text.find("CONFIG BROKEN fixture") < text.find("NOT on main yet"), text)
        check("a quick start marks nothing as old", "still running" not in text, text)
        shutil.copy(TOOL.parent / "orchestrator_log.py", repo / "bin")
        env["AGENT_ORCHESTRATOR_LOG"] = str(Path(tmp) / "log.jsonl")
        start()
        for _ in range(100):
            if Path(env["AGENT_ORCHESTRATOR_LOG"]).exists():
                break
            time.sleep(0.05)
        rows = [json.loads(line) for line in Path(env["AGENT_ORCHESTRATOR_LOG"]).read_text().splitlines()] \
            if Path(env["AGENT_ORCHESTRATOR_LOG"]).exists() else []
        check("a start leaves one row with its seconds", [(r["t"], r["seconds"] <= 8) for r in rows] == [("session-start", True)], str(rows))
        check("the row says which part held it", all(0 <= r[part] <= r["seconds"] for r in rows for part in ("learning", "update", "reads")), str(rows))
        settle()
        git("update-ref", "refs/remotes/origin/main", "config-update/landed")
        stubs(22, 9)
        text, took = start()
        check("reads that only inform hold a start for 3 s, never the whole budget", took < 6, f"{took:.1f} s")
        check("a slow start shows the last finished reports, marked", all(
            x in text for x in ("LANDABLE (", "waiting 11 min", "CONFIG BROKEN fixture 11", "this start's read is still running")), text)
        check("a branch that landed since the read is dropped", "config-update/open\\tidle" in text
              and "config-update/landed\\tidle" not in text, text)
        settle()
        stubs(33, 0)
        check("a slow read still finishes for the next start", (reads / "health.txt").exists() and "fixture 22" in (reads / "health.txt").read_text())
        check("a finished read leaves no lock", not list(reads.glob("*.lock")))
        check("the next quick start is fresh again", "CONFIG BROKEN fixture 33" in start(**calm)[0])
        # Recorded 2026-12-24: 23 more starts killed at 10 s, "ran 10271 ms". The link repair and the settings step still ran in line.
        def activation(age, wait):
            stub("settings_split.py", f"if sys.argv[1] == 'session-start':\n    time.sleep({wait})\n    print('config fixture {age}')\n")
            (repo / "bin" / "agents-link.sh").write_text(f'[ "$1" = repair ] || exit 0\nsleep {wait}\necho "relinked {age}"\n')
        settle()
        activation(44, 0)
        text, _ = start(**calm)
        check("a quick start shows the link repair and the activation", "LINKS REPAIRED (bin/agents-link.sh):\nrelinked 44" in text.replace("\\n", "\n")
              and "CONFIG ACTIVATION" in text and "config fixture 44" in text and "still running" not in text, text)
        settle()
        activation(55, 5)
        text, took = start()
        check("a slow link repair and settings step share that budget", took < 8.5, f"{took:.1f} s")
        check("they show their last finished result, marked", "config fixture 44" in text and "this start's read is still running" in text, text)
        settle()
        check("they still finish for the next start", "config fixture 55" in (reads / "activate.txt").read_text())
        activation(66, 1)
        git("update-ref", "refs/remotes/origin/main", "config-update/open")
        git("config", "remote.origin.url", str(repo))
        git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        git("config", "branch.main.remote", "origin")
        git("config", "branch.main.merge", "refs/heads/main")
        stub("config_health.py", "import pathlib\nprint('CONFIG BROKEN fixture', 'after' if 'fixture 66' in "
             "pathlib.Path(sys.argv[0]).parents[1].joinpath('state/session-start/activate.txt').read_text() else 'before')\n")
        check("with commits to bring in, no read starts before the fast-forward ended", "CONFIG BROKEN fixture after" in start(**calm)[0])
        settle()


def main():
    failures, passes = [], 0

    def check(label, ok, detail=""):
        nonlocal passes
        if ok:
            passes += 1
        else:
            failures.append(f"{label}: {detail[:400]}")

    bash_runner(check)
    behaviour_after_landing(check)
    replay(check)
    outcomes(check)
    startup(check)
    red_on_main(check)
    compiled_once(check)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        home = make_home(tmp)
        rc, out = run(home, "scan")
        check("scan exits 1 when broken", rc == 1, out)
        for want in ("hooks/missing.sh", "file missing", "hooks/broken.py", "does not compile", "hooks/noexec.sh",
                     "not executable", "mcp:venvtool", "broken symlink", "recreate that virtualenv",
                     "bin/crashy.py", "2 sessions", "mcp:dead", "bin/halfhealed.py"):
            check(f"finds {want}", want in out, out)
        for bad in ("hooks/good.sh", "mcp:fine", "mcp:remote", "bin/old.py", "mcp:blip", "mcp:repaired", "SECRET_ARG",
                    "bin/healed.py"):
            check(f"silent on {bad}", bad not in out, out)
        state = json.loads((home / ".agents" / "state" / "config-health.json").read_text())
        check("state keeps streaks", "hooks/missing.sh" in state["parts"] and state["parts"]["hooks/missing.sh"]["firstSeen"] > 0)
        lessons = home / ".agents" / "state" / "config-health.md"
        check("lessons file lists open parts", lessons.exists() and "- open · config health · hooks/missing.sh" in lessons.read_text())
        m1 = lessons.stat().st_mtime_ns
        time.sleep(0.05)
        run(home, "scan")
        check("unchanged findings keep the lessons mtime", lessons.stat().st_mtime_ns == m1)
        rc, line = run(home, "session-line")
        check("session-line names broken parts", rc == 0 and line.startswith("CONFIG BROKEN (") and "hooks/missing.sh" in line, line)
        check("session-line orders config parts first", line.find("hooks/missing.sh") < line.find("mcp:dead"), line)
        # repair everything: findings clear, resolved parts are listed, lessons file goes away
        (home / ".agents" / "hooks" / "missing.sh").write_text("#!/bin/bash\n")
        (home / ".agents" / "hooks" / "missing.sh").chmod(0o755)
        (home / ".agents" / "hooks" / "broken.py").write_text("#!/usr/bin/env python3\n")
        (home / ".agents" / "hooks" / "noexec.sh").chmod(0o755)
        (home / ".claude.json").write_text(json.dumps({"mcpServers": {"fine": {"command": "/bin/sh"}}}))
        for f in (home / ".claude" / "projects" / "p").iterdir():
            f.unlink()
        rc, out = run(home, "scan")
        check("repaired parts listed as resolved", "resolved: hooks/missing.sh" in out, out)
        check("events outlive their deleted transcripts", "bin/crashy.py" in out and "mcp:dead" in out, out)
        rc, out = run(home, "scan", "--hours", "0.001")  # the failures age out of the window
        check("clean config exits 0", rc == 0 and "0 broken" in out, out)
        check("aged-out failures listed as resolved", "resolved: bin/crashy.py" in out, out)
        check("lessons file removed when clean", not lessons.exists())
        rc, line = run(home, "session-line")
        check("session-line silent when clean", rc == 0 and line.strip() == "", line)
        # heartbeat: a failed scheduled job and a nightly run with no recent success are broken
        jobs = "PID\tStatus\tLabel\n-\t0\tcom.agents.nightly-learning\n-\t78\tcom.agents.quota-resume\n-\t5\tcom.other.x\n"
        rc, out = run(home, "scan", "--hours", "0.001", launchctl=jobs)
        check("finds a failed com.agents job", "launchd:com.agents.quota-resume" in out and "status 78" in out, out)
        check("ignores other launchd jobs", "com.other.x" not in out, out)
        rc, out = run(home, "scan", "--hours", "0.001", launchctl=jobs.replace("78", "0"))
        check("clean jobs pass", rc == 0, out)
        # a new model release: the global effortLevel does not reach it, so a missing entry is a broken part
        def catalog(*ids):
            (home / "catalog").mkdir(exist_ok=True)
            (home / "catalog" / "a-cc.json").write_text(json.dumps({"catalog": {"config": {"models": [
                {"id": i, "section": "main", "runtime": {"default_effort": "medium"}} for i in ids]}}}))
        settings = home / ".agents" / "settings.json"
        kept = json.loads(settings.read_text())
        settings.write_text(json.dumps(dict(kept, effortLevel="high", modelSettings={
            "claude-opus-9-1": {"effortLevel": "high"}})))
        catalog("claude-opus-9-1")
        rc, out = run(home, "scan", "--hours", "0.001")
        check("a model with an effort entry passes", rc == 0, out)
        catalog("claude-opus-9-2")
        rc, out = run(home, "scan", "--hours", "0.001")
        check("a new model with no effort entry is broken", rc == 1 and "effort:claude-opus-9-2" in out
              and "instead of high" in out, out)
        rc, line = run(home, "session-line")
        check("session start names the missing effort entry", "effort:claude-opus-9-2" in line, line)
        settings.write_text(json.dumps(kept))
        (home / "catalog" / "a-cc.json").unlink()
        # the extractor itself: an update that cannot write is a broken part, never a silent gap
        events = home / ".agents" / "state" / "config-events"
        events.chmod(0o500)
        try:
            rc, out = run(home, "scan", "--hours", "0.001")
        finally:
            events.chmod(0o700)
        check("a failing extractor is reported", rc == 1 and "bin/config_events.py" in out and "update failed" in out,
              out)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        home = Path(tmp)  # no config at all: never crashes, never claims health it cannot see
        rc, line = run(home, "session-line")
        check("empty home does not crash", rc == 0 and "Traceback" not in line, line)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        home = make_home(tmp)
        history = home / ".agents" / "state" / "kpi-history.jsonl"
        def day(ago):
            return {"t": "day-kpi", "day": time.strftime("%Y-%m-%d", time.localtime(time.time() - ago * 86400)), "orchestrator": True,
                    "ten": {str(n): {"miss": n == 3} for n in range(1, 11)}}
        history.write_text(json.dumps(day(1)) + "\n")
        rc, out = run(home, "scan", "--hours", "0.001")
        check("one missed day is no item", "kpi:adherence" not in out, out)
        history.write_text(json.dumps(day(2)) + "\n" + json.dumps(day(1)) + "\n")
        rc, out = run(home, "scan", "--hours", "0.001")
        check("a number missed two days running is one item", "kpi:adherence" in out and "3 speed" in out, out)
    for f in failures:
        print("FAIL", f)
    print(f"{passes} pass, {len(failures)} fail")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
