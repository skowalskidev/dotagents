#!/usr/bin/env python3
"""bin/kpi.py on a synthetic transcript: requests, turns, tools, repeats, stops, polls, rework."""
import importlib.util
import json
import sys
import tempfile
import time
from pathlib import Path

spec = importlib.util.spec_from_file_location("kpi", Path(__file__).with_name("kpi.py"))
kpi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kpi)
FAILS = []


def check(cond, msg):
    print(("ok    " if cond else "FAIL  ") + msg)
    if not cond:
        FAILS.append(msg)


def user(text, t):
    return {"type": "user", "timestamp": t, "message": {"content": text}}


def tool(mid, name, t, **inp):
    return {"type": "assistant", "timestamp": t, "message": {"id": mid, "content": [
        {"type": "tool_use", "id": mid + name, "name": name, "input": inp}]}}


out = "/private/tmp/claude-501/x/tasks/abc.output"
lines = [
    user("change the header colour to blue", "2026-11-27T10:00:00Z"),
    tool("m1", "Edit", "2026-11-27T10:00:10Z", file_path="a.tsx"),
    tool("m2", "Bash", "2026-11-27T10:00:20Z", command="npx vitest run a.test.ts"),
    tool("m3", "Bash", "2026-11-27T10:00:30Z", command="npx vitest run a.test.ts"),  # repeat, no edit between
    tool("m3", "Bash", "2026-11-27T10:00:31Z", command=f"until grep -q x {out}; do sleep 5; done"),
    {"type": "user", "isMeta": True, "timestamp": "2026-11-27T10:01:00Z",  # as the harness writes it
     "message": {"content": "Stop hook feedback:\nreconcile"}},
    {"type": "attachment", "timestamp": "2026-11-27T10:01:00Z", "attachment": {"type": "hook_blocking_error"}},
    {"type": "attachment", "timestamp": "2026-11-27T10:02:00Z",
     "attachment": {"type": "queued_command", "prompt": "no, you didn't add the footer"}},
    tool("m4", "Agent", "2026-11-27T10:02:30Z", prompt="x"),
    user("<system-reminder>hook text</system-reminder>", "2026-11-27T10:03:00Z"),
    # a compaction summary recaps old asks ("I asked you to...") and is no request (2026-12-12: 20 of 37 re-asks)
    {**user("This session is being continued from a previous conversation. I asked you to fix X.",
            "2026-11-27T10:04:00Z"), "isCompactSummary": True},
    # a queued message holding a screenshot reads as its text only
    {"type": "attachment", "timestamp": "2026-11-27T10:05:00Z", "attachment": {"type": "queued_command", "prompt": [
        {"type": "image", "source": {"type": "base64", "data": "QUFB" * 1000}}, {"type": "text", "text": "looks good"}]}},
]
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "s.jsonl"
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    reqs = kpi.session_metrics(path)
    check(len(reqs) == 3, f"three typed messages (two queued mid-turn) are three requests; a harness block and a "
          f"compaction summary none: {len(reqs)}")
    check(not any("QUFB" in str(r) for r in reqs), "a queued screenshot's base64 leaked into a request")
    first, second = reqs[0], reqs[1]
    check(first["turns"] == 3 and first["tools"] == 4, f"turns count distinct message ids, tools every call: {first}")
    check(first["repeats"] == 1, "a check rerun with no edit in between counts once")
    check(first["polls"] == 1 and first["stops"] == 1, "a poll loop on task output and a Stop block count")
    check(not first["correction"] and second["correction"], "a correcting reply marks rework on its own request")
    check(not first["reask"] and second["reask"], "a reply saying an ask was missed marks a re-ask (coverage)")
    check(second["agents"] == 1, "a subagent launch counts")
    summary = kpi.summarize(reqs)
    check(summary["quality"]["reworkRate"] == 0.333 and summary["speed"]["repeatedChecks"] == 1,
          f"the summary carries both KPIs: {summary}")
    slo = kpi.slo_report(summary)
    check(slo["speed.polls"]["met"] is False and slo["speed.turnsMedian"]["met"] is True,
          f"each SLI is judged against its KPIS.md target: {slo}")
    check(summary["coverage"]["reAskRate"] == 0.333 and summary["speed"]["wallMinMedian"] is not None,
          "coverage is measured and wall time is reported (never an SLO)")
    check(kpi.check_segments("cat a.test.ts && grep vitest x") == [] and
          kpi.check_segments("cd pkg && CI=1 npx vitest run a.test.ts | tail -5") == [("pkg", "npx vitest run a.test.ts")],
          "reads are not checks; a check keeps its cd and drops the pipe")
    # Reads the cache guard denied as repeated checks on 2026-12-12: a bare assignment naming a test
    # file, a grep inside $(...), and a test name inside a quoted argument.
    for read in ("f=hooks/c.test.py; grep -n x $f",
                 'sed -n "$(grep -n x hooks/c.test.py | cut -d: -f1),+2p" hooks/c.test.py',
                 'n=$(grep -n "^def run(" hooks/g.test.py | cut -d: -f1); sed -n "$((n+2)),$((n+9))p" hooks/g.test.py',
                 'bash hooks/intent-ledger.sh gate "vitest and playwright passed"'):
        check(kpi.check_segments(read) == [], f"a read is not a check: {read} -> {kpi.check_segments(read)}")
    check(kpi.check_segments("out=$(python3 bin/x.test.py)") == [("", "python3 bin/x.test.py")],
          "a check inside a command substitution is still a check")

# A multi-day orchestrator transcript is measured, not skipped: the old 64 MB cap left out every orchestrator
# (11 sessions in the 14-day window on 2026-12-10). Its usual re-ask wording ("I already told you") counts.
with tempfile.TemporaryDirectory() as tmp:
    big = Path(tmp) / "orch.jsonl"
    pad = json.dumps({"type": "progress", "timestamp": "2026-12-08T10:00:01Z", "data": "x" * 1_000_000})
    with open(big, "w") as fh:
        fh.write(json.dumps(user("merge #12", "2026-12-08T10:00:00Z")) + "\n")
        for _ in range(70):
            fh.write(pad + "\n")
        fh.write(json.dumps(user("I already told you to merge it", "2026-12-08T11:00:00Z")) + "\n")
        fh.write(json.dumps(user("why is it idle? i told you to keep going", "2026-12-08T12:00:00Z")) + "\n")
    check(big.stat().st_size > 64 * 1024 * 1024, "the fixture is over the old 64 MB cap")
    reqs = kpi.session_metrics(big)
    check(reqs is not None and len(reqs) == 3, f"a transcript over 64 MB is streamed and measured: {reqs and len(reqs)}")
    check(reqs and [r["reask"] for r in reqs] == [False, True, True],
          f"'I already told you' and 'i told you' mark re-asks: {reqs and [r['reask'] for r in reqs]}")

# Transcripts are Claude Code's runtime data under ~/.claude/projects, never under the config root
# (~/.agents). Every reader of them defaults there; the 2026-11-28 move left three pointing at the config.
import os, re, subprocess
claude_projects = str(Path.home() / ".claude" / "projects")
env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PROJECTS_DIR", "AGENT_HOME")}
for mod in ("kpi.py", "session_learning.py"):
    probe = (f"import importlib.util;s=importlib.util.spec_from_file_location('m',{str(Path(__file__).with_name(mod))!r});"
             "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);print(m.PROJECTS)")
    got = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, env=env).stdout.strip()
    check(got == claude_projects, f"{mod} reads transcripts from ~/.claude/projects by default: {got}")
src = Path(__file__).with_name("config-metrics.py").read_text()
check(not re.search(r'os\.path\.join\(_CLAUDE,\s*"projects"\)', src) and '".claude", "projects"' in src,
      "config-metrics.py reads transcripts from ~/.claude/projects")

# units: every unit's own record in one view (KPIS.md § Units), the whole-system SLI from merged PRs.
with tempfile.TemporaryDirectory() as d:
    st = Path(d)
    (st / "local-capacity").mkdir()
    now = 1_800_000_000.0
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30 * 86400))
    rows = [{"at": at, "repo": "o/r", "pr": "1", "verdict": "MERGE", "reason": "green"},
            {"at": at, "repo": "o/r", "pr": "2", "verdict": "MERGE", "reason": "follow-up of #1, round 1"},
            {"at": at, "repo": "o/r", "pr": "3", "verdict": "FLAG", "reason": "design call"},
            {"at": old, "repo": "o/r", "pr": "4", "verdict": "CLOSE", "reason": "outside the window"}]
    (st / "finish-line-verdicts.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    log = [{"t": "snap", "at": at, "machine": "mac", "status": "idle"},
           {"t": "snap", "at": at, "machine": "box", "status": "working"},
           {"t": "wait", "at": at, "machine": "box", "space": "s", "seconds": 90, "reason": "busy"},
           {"t": "move", "at": at, "machine": "box", "to": "mac", "space": "m1", "handoff_s": 300, "stay_s": 1000, "move_s": 700},
           {"t": "moved", "at": at, "space": "m1", "actual_s": 900}]
    (st / "orchestrator-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in log))
    tele = [{"event": "deferred", "time": now - 100, "wait_seconds": 7200}, {"event": "handoff-sim", "time": now - 50}]
    (st / "local-capacity" / "telemetry.jsonl").write_text("".join(json.dumps(r) + "\n" for r in tele))
    u = kpi.units(7, state=st, now=now)
    check(u["finishLine"] == {"verdicts": 3, "merge": 2, "close": 0, "flag": 1, "followUps": 1}, f"units finish line {u['finishLine']}")
    check(u["placement"] == {"idleWhileAnotherWaited": 1, "movesFinished": 1, "movesThatLostTime": 1}, f"units placement {u['placement']}")
    check(u["admission"] == {"deferred": 1, "waitHours": 2.0, "handOffs": 1}, f"units admission {u['admission']}")
    check("wholeSystem" not in u, "units read GitHub without --with-gh")
    check(u["reviewBelt"]["items"] == 0 and u["reviewBelt"]["priorityInversions"] == 0, f"units review belt {u['reviewBelt']}")
    live = {"t": "live", "at": at, "label": "x", "to": "box/t1", "queued_s": 300, "outcome": "rerouted"}
    (st / "orchestrator-log.jsonl").write_text("".join(json.dumps(r) + "\n" for r in log + [live]))
    tr = st / "s.jsonl"
    tr.write_text(json.dumps({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - 7200))}) + "\n")
    mine = kpi.session_load_balancing(tr, state=st, now=now)
    check(mine["liveQueuedSMax"] == 300 and mine["slo"]["liveQueuedSMax"]["met"] is False,
          f"session load balancing reads its own window {mine}")
    tr.write_text(json.dumps({"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - 60))}) + "\n")
    check(kpi.session_load_balancing(tr, state=st, now=now)["liveItems"] == 0, "a later session counted an earlier live item")
    check(u["loadBalancing"]["liveItems"] == 0 and set(u["loadBalancing"]["slo"]) == {"liveQueuedSMax", "idleWhileParkedMin", "overloadMin"},
          f"units load balancing {u['loadBalancing']}")

# A sleep loop around a status read is a poll too (2026-12-03: 49 polls, a merge-queue sleep loop, repeated hc read).
for cmd in ("until gh pr view 12 --json state | grep -q MERGED; do sleep 30; done",
            "while true; do hc read t4; sleep 20; done",
            "for i in 1 2 3; do gh run view 99; sleep 60; done",
            "while true; do python3 ~/.agents/bin/config_land_queue.py status | grep x; sleep 240; done"):
    check(kpi.is_poll(cmd), f"a sleep loop around a status read must count as a poll: {cmd}")
for cmd in ("gh pr view 12 --json state", "hc wait --children any", "gh run watch 99", "hc read t4",
            "python3 ~/.agents/bin/config_land_queue.py wait --branch config-update/x"):
    check(not kpi.is_poll(cmd), f"a single read or an event wait is not a poll: {cmd}")

# A heredoc a program reads is data; one a shell reads runs (2026-12-02: a python - heredoc editing a
# script's loop text was refused as a poll).
DATA = "python3 - <<'EOF'\ns = 'for n in 1 2; do herdr-app ls; sleep 4; done'\nopen('x.sh', 'w').write(s)\nEOF\necho ok"
check(not kpi.is_poll(DATA), "a loop in a heredoc python reads is data, not a poll")
check(kpi.is_poll("bash <<'EOF'\nwhile true; do hc read t4; sleep 20; done\nEOF"), "a heredoc bash runs is a poll")
check(kpi.is_poll(DATA + "\nwhile true; do hc read t4; sleep 20; done"), "a loop after a data heredoc is still a poll")


# Per-ask close verdicts join the same private outcome history used by the completion check.
from unittest import mock
import outcome_verification
import obligations
with tempfile.TemporaryDirectory() as tmp:
    st=Path(tmp);ledger=st/'ledger.md';ledger.write_text('ledger')
    ask=dict(id='a',session='s',verdict='done',closed_at=100,closed=True,breach=False)
    with mock.patch.object(obligations,'registered',return_value=[str(ledger)]), \
         mock.patch.object(obligations,'ledger_asks',return_value=[(99,'s','fix it')]), \
         mock.patch.object(obligations,'ask_verdicts',return_value=[ask]), \
         mock.patch.object(outcome_verification,'read',return_value={}):
        result=kpi.units(state=st,now=110)['outcomes']
        check(result['observedBeforeCloseRatio']==0 and not result['observedBeforeCloseSloMet'],
              'a done verdict without a live outcome misses the 100% SLO')
        remote=st/'remote-evidence/worker/agents/state'
        remote.mkdir(parents=True)
        key=outcome_verification.record_id('s','a')
        remote.joinpath('outcomes.json').write_text(json.dumps({key:dict(session='s',ask='a',state='observed',
            registered_at=90,observed_at=99,history=[dict(result='observed',at=99)])}))
        result=kpi.units(state=st,now=110)['outcomes']
        check(result['observedBeforeCloseRatio']==1,'read-only remote proof reaches the same per-ask KPI join')

print(f"\n{'ALL PASSED' if not FAILS else str(len(FAILS)) + ' FAILED'}")
sys.exit(1 if FAILS else 0)
