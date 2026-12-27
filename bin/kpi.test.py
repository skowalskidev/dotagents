#!/usr/bin/env python3
"""bin/kpi.py on a synthetic transcript: requests, turns, tools, repeats, stops, polls, rework."""
import contextlib
import io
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
    {"type": "attachment", "timestamp": "2026-11-27T10:01:00Z", "attachment": {"type": "hook_additional_context", "hookEvent": "PostToolUse"}},
    {"type": "attachment", "timestamp": "2026-11-27T10:01:05Z", "attachment": {"type": "hook_additional_context", "hookEvent": "Stop"}},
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
    check(first["polls"] == 1 and first["stops"] == 2, "a poll loop on task output, a Stop block and a turn held with no error label count")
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
env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PROJECTS_DIR", "AGENT_HOME", "CLAUDE_CONFIG_DIR")}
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
    parsed, loads = [], json.loads
    with open(st / "orchestrator-log.jsonl", "a") as fh:
        fh.write(json.dumps({"t": "queue-check-head", "at": at, "selected": 9}) + "\n")
    from unittest import mock
    with mock.patch.object(json, "loads", side_effect=lambda text, *a, **k: parsed.append(text) or loads(text, *a, **k)):
        u = kpi.units(7, state=st, now=now)
    check(not [p for p in parsed if str(p).startswith('{"t": "queue-check-head"')], "units parsed a queue row it never counts")
    check(u["finishLine"] == {"verdicts": 3, "merge": 2, "close": 0, "flag": 1, "followUps": 1}, f"units finish line {u['finishLine']}")
    orders = kpi.merge_orders([{"t": "ordered-unowned", "pr": "1", "minutes": 11}], 0, now, roots=[st])
    check(orders.get("unownedCaught") == 1 and orders.get("unownedMinutesMax") == 11 and orders.get("merged") == 0, f"merge orders {orders}")
    from unittest.mock import patch
    import decision_ledger
    with patch.object(decision_ledger, "replay", side_effect=PermissionError):
        check(kpi.merge_orders([], 0, now, roots=[st]) == {"error": "PermissionError"}, "an unreadable ledger must be named, never read as zero")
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
for text, stays in (("cat > a.sh <<'E'\nnpm test\nE", False), ("cat > a.sh <<'E'\nnpm test\nE\nhead a.sh", False),
                    ("cat > a.sh <<'E'\nnpm test\nE\nsh a.sh", True), ("cat > \"$S/a.sh\" <<'E'\nnpm test\nE\ntimeout 9 $S/a.sh", True),
                    ("cat > a.md <<E\n`npm test`\nE", True), ("cat <<'E' | bash\nnpm test\nE", True), ("ssh box <<'E'\nnpm test\nE", True),
                    ("X=1 cat > a.md <<'E'\nnpm test\nE", False), ("cat > a.sh <<'E'\nnpm test\nE\ncat a.sh | xargs -I{} sh -c {}", True)):
    check(("npm test" in kpi.executed(text)) is stays, f"{'may run' if stays else 'is only written'}: {text!r}")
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

def test_answer_accuracy_slis():
    """KPIS.md Quality accuracy rows: an answer corrected after delivery, and a human step found unnecessary."""
    def said(mid, text, t):
        return {"type": "assistant", "timestamp": t, "message": {"id": mid, "content": [{"type": "text", "text": text}]}}
    rows = [user("is the test running?", "2026-12-18T18:00:00Z"),
            said("a1", "Action needed: log in to the vendor and check the toggle yourself.", "2026-12-18T18:00:10Z"),
            user("are you sure? double check with the data", "2026-12-18T18:01:00Z"),
            said("a2", "Correction: it is running at 50/50. You may not need to sign in at all.", "2026-12-18T18:01:30Z"),
            user("ok thanks", "2026-12-18T18:02:00Z"),
            said("a3", "Done.", "2026-12-18T18:02:10Z")]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "acc.jsonl"
        path.write_text("\n".join(json.dumps(x) for x in rows) + "\n")
        reqs = kpi.session_metrics(path)
    check([r["answerCorrected"] for r in reqs] == [False, True, False],
          f"a challenge or an own 'Correction:' marks the corrected answer once: {[r['answerCorrected'] for r in reqs]}")
    check([r["stepUnneeded"] for r in reqs] == [False, True, False], "a step later found unnecessary is counted")
    summary = kpi.summarize(reqs)
    check(summary["quality"]["correctedAnswerRate"] == 0.333 and summary["quality"]["unneededHumanSteps"] == 1,
          f"the summary carries both accuracy SLIs: {summary['quality']}")
    slo = kpi.slo_report(summary)
    check(slo["quality.correctedAnswerRate"]["met"] is False and slo["quality.unneededHumanSteps"]["met"] is False,
          "both accuracy SLIs are judged against their KPIS.md targets")


def test_observation_denominator_and_failed_native_reads():
    real = dict(result='fail',at=160,evidence='live@140')
    rows = [dict(key='one',landed_at=100,registered_at=101,due_at=180,checks=[real]),
            dict(key='two',landed_at=100,registered_at=None,due_at=200,checks=[]),
            dict(key='three',landed_at=100,registered_at=101,due_at=400,checks=[]),
            dict(key='four',landed_at=100,criteria=[dict(registered_at=100,due_at=180,checks=[real]),
                                                    dict(registered_at=101,due_at=150,checks=[real])])]
    result = kpi.observation_coverage(rows,300)
    check(result['landed']==4 and result['onTime']==1 and result['late']==1 and
          result['missing']==1 and result['notYetDue']==1 and result['onTimeRatio']==1/3,
          'every due landed change needs each criterion read, including failures, in its original window')
    multi=dict(rows[0],required=3,checks=[dict(real,window_id=0),dict(real,window_id=0),dict(real,window_id=1)])
    check(kpi.observation_coverage([multi],300)['missing']==1,'duplicate windows cannot satisfy a three-read contract')
    multi['checks'].append(dict(real,window_id=2))
    check(kpi.observation_coverage([multi],300)['onTime']==1,'all three distinct windows satisfy coverage')
    check(kpi.observation_coverage([multi],170)['onTimeRatio'] is None,'early reads do not advance denominator')
    delayed=dict(landed_at=0,registered_at=0,due_at=3600,required=3,
                 checks=[dict(result='pass',evidence=str(n),event_at=100+300*n,at=3500,
                              window_id=n,due_at=300*(n+1)) for n in range(3)])
    measured=kpi.observation_coverage([delayed],4000)
    check(measured['onTimeRatio']==0 and measured['late']==1 and measured['completedByFinalDeadline']==1,
          'three delayed reads completing before final deadline missed all three individual cadence windows')
    check(kpi.adoption_coverage([{'mainstream_checked':True},{'mainstream_checked':False}])['recordedRatio']==0.5
          and kpi.adoption_coverage([{'mainstream_checked':None}])['recordedRatio'] is None,
          'feature inventory preserves missing checks and unknown legacy coverage')


def test_observation_frequency_and_native_failure_latency():
    watch='w'
    start=dict(t='observation-start',watch=watch,epoch=100,parts=['queue'],interval_s=300,grace_s=60)
    sample=dict(t='observation-sample',watch=watch,part='queue',due_at=100,epoch=120,result='fail',source='native')
    event=dict(sample,t='observation-event',due_at=400,epoch=420)
    unknown=dict(sample,result='unknown',due_at=700,epoch=730)
    alert=dict(t='observation-alert',incident='i',epoch=120,failed_at=105)
    data=kpi.part_observations([start,sample,sample,event,unknown,alert,dict(alert,incident='j',failed_at=None)],100,800)
    ghost=kpi.part_observations([start],100,4000)
    check(ghost['unknownWatchEnds']==1 and ghost['byPart']['queue']['expected']<=3,'missing native end has bounded unknown coverage')
    stats=data['byPart']['queue']
    check(stats['expected']==3 and stats['onTime']==1 and stats['missing']==1 and stats['unknown']==1,
          'duplicate and event-triggered reads do not cover missing scheduled slots')
    check(data['detection']['medianSeconds']==15 and data['detection']['unknown']==1,
          'detection latency uses actual onset and explicit unknowns')

    incident=dict(id='receipt-id',failed_at=110,detected_at=120)
    deploy=dict(sample,part='deploys',incidents=[incident])
    alert=dict(alert,part='deploys',source_incidents=[incident])
    checkrow=dict(at=120,event_at=110,result='fail',evidence='broker:receipt-id',sha256='receipt-id')
    signal=kpi.part_observations([start,deploy,alert],100,200,[dict(key='https://example.org/pr',checks=[checkrow])])
    check(signal['detection']['incidents']==1 and signal['detection']['medianSeconds']==10,
          'source incident shared by sample, alert and product check is counted once')


def test_partial_product_merge_inventory_and_owned_repair():
    import monitoring_only
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        state=root/'state'
        merged=dict(number=6,url='https://github.com/ex/repo/pull/6',author={'login':'owner'},state='MERGED',
                    headRefOid='a'*40,mergeCommit={'oid':'b'*40},mergedAt='1970-01-01T00:02:40+00:00')
        with mock.patch.object(monitoring_only,'origin_slug',return_value='ex/repo'), \
             mock.patch.object(obligations,'product_root',return_value=root), \
             mock.patch.object(obligations,'DELIVERY_FROM',0), \
             mock.patch.object(obligations,'REGISTRY',root/'registry'):
            obligations.retain_product_inventory(root,'ex/repo','owner',100,200,[merged],state=state)
            import scheduled_tasks
            with mock.patch.object(obligations,'refresh_product_inventories',create=True,return_value={'unknown':0}), mock.patch.object(obligations,'registered_product_roots',return_value=[]), \
                 mock.patch('outcome_verification.state_path',return_value=state/'outcomes.json'):
                check(not obligations.product_known_merges(root),'status request waited on the project ledger')
                sampled=scheduled_tasks.deployed_reading()
            check(sampled['result']=='unknown' and sampled['values']['waiting']==1,
                  'scheduled inventory recovery failed to expose externally merged PR missing a plan')
            products,features,cov=kpi.product_inputs(state,90,205,[])
            check(len(products)==1 and cov['status']=='partial' and features[0]['mainstream_checked'] is None,
                  'a verified merged window retains actual missing registrations and uncovered time')
            products,_,fresh=kpi.product_inputs(state,100,200.5,[])
            check(fresh['status']=='complete' and fresh['observedThrough']==200 and fresh['unobservedTailSeconds']==0.5
                  and len(products)==1,'a completed native second provides a denominator with the fractional tail explicit')
            check(kpi.product_inputs(state,100,499,[])[2]['status']=='complete','normal between-tick lag removed the denominator')
            check(kpi.product_inputs(state,100,599,[])[2]['status']=='partial','a stale or disabled reader claimed current coverage')
            cached=list(obligations.product_inventories(state))
            other=dict(cached[0],viewer='another',windows=[dict(cached[0]['windows'][0],through=150,prs=[])])
            with mock.patch.object(obligations,'product_inventories',return_value=[*cached,other]):
                common,_,coverage=kpi.product_inputs(state,100,210,[])
            check(coverage['status']=='complete' and coverage['observedThrough']==150 and not common,
                  'a merge outside the shared verified cutoff leaked into a multi-scope ratio')
            _,_,missing=kpi.product_inputs(state,100,200.5,[root/'absent/.context/intent-ledger.md'])
            check(missing['status']!='complete' and missing['observedThrough'] is None,'missing product root counted as covered')
            check(len(obligations.product_known_merges(root))==1,'native merged fact survives independently of a prior arm')
            obligations.product_inventory_gap(root,None,200)
            obligations.product_inventory_gap(root,None,210)
            opens=[r for r in obligations.store_rows(root) if r.get('source')=='product-inventory']
            check(len(opens)==1 and opens[0]['owner']=='t1','stale inventory produces one owned repair')
            obligations.product_inventory_gap(root,210,212)
            check(obligations.store_state(root)[0][opens[0]['id']]['state']=='closed','an actual fresh paginated read clears that repair')


def test_readers_side_by_side_never_see_a_part_half_loaded():
    from concurrent.futures import ThreadPoolExecutor
    from importlib.machinery import SourceFileLoader
    kpi = importlib.util.module_from_spec(kpi_spec := importlib.util.spec_from_file_location("kpi_fresh", Path(__file__).with_name("kpi.py")))
    kpi_spec.loader.exec_module(kpi)
    load = SourceFileLoader.exec_module
    def slow(self, module):
        time.sleep(0.05)
        load(self, module)
    try:
        with mock.patch.object(SourceFileLoader, "exec_module", slow), ThreadPoolExecutor(4) as pool:
            said = list(pool.map(kpi._text, ["one", "two", "three", "four"]))
    except AttributeError as why:
        said = str(why)
    check(said == ["one", "two", "three", "four"], f"four readers at once: {said}")


def test_reuse_table_coverage_and_findings_per_pr():
    import os
    table = ("## Reuse\n\n| Component | Upstream | Source | Verdict |\n|---|---|---|---|\n"
             "| Session loop | Agents SDK | https://openai.github.io/openai-agents-js/ | reuse |\n")
    prs = {"o/a": [dict(url="https://github.com/o/a/pull/1", body="## TLDR\n" + table, isDraft=False),
                   dict(url="https://github.com/o/a/pull/2", body="## TLDR\nno table", isDraft=False),
                   dict(url="https://github.com/o/a/pull/3", body=table.replace("| reuse |", "| custom |"), isDraft=False),
                   dict(url="https://github.com/o/a/pull/4", body="## Test matrix\nTier: light (a CSS fix)", isDraft=False),
                   dict(url="https://github.com/o/a/pull/5", body="draft", isDraft=True)],
           "o/b": None}
    with tempfile.TemporaryDirectory() as td:
        state = Path(td)
        os.environ.pop("AGENT_REUSE_FINDINGS", None)
        now = time.time()
        kpi.record_reuse_finding("https://github.com/o/a/pull/1", "talk-over cancel", "semantic_vad interrupt_response",
                                 "https://platform.openai.com/docs/guides/realtime-vad", state, now - 60)
        kpi.record_reuse_finding("https://github.com/o/a/pull/1", "old", "x", "https://x.dev", state, now - 30 * 86400)
        try:
            kpi.record_reuse_finding("not a url", "c", "u", "https://x.dev", state)
            check(False, "a finding with no PR URL was recorded")
        except ValueError:
            check(True, "a finding with no PR URL is refused")
        got = kpi.reuse(7, state, now, ["o/a", "o/b"], lambda repo, since: prs[repo])
        check(got["prs"] == 3, f"light, hotfix and draft PRs are outside the denominator: {got['prs']}")
        check(got["withoutTierUrls"] == ["https://github.com/o/a/pull/2"] and got["missingTable"] == 1,
              f"a PR that names no tier is counted as missing and named apart: {got}")
        check((got["validTable"], got["missingTable"], got["invalidTable"]) == (1, 1, 1),
              f"valid, missing and unjustified-custom tables counted: {got}")
        check(got["findings"] == 1 and got["findingsPerPr"] == round(1 / 3, 3), "only findings in the window count")
        check(got["unreadRepos"] == ["o/b"] and got["slo"]["met"] is None, "an unread repo leaves the SLO unknown")
        clean = kpi.reuse(7, state, now, ["o/a"], lambda repo, since: prs[repo][:1])
        check(clean["slo"]["met"] is False, "findings over 0.1 per PR miss the SLO even with every table present")
        log = state / "orch.jsonl"
        os.environ["AGENT_ORCHESTRATOR_LOG"] = str(log)
        try:
            row = kpi.record_reuse(got, now)
        finally:
            os.environ.pop("AGENT_ORCHESTRATOR_LOG", None)
        check(row["t"] == "reuse-kpi" and row["gap"] == 3 and json.loads(log.read_text())["gap"] == 3,
              "the recorded observation counts missing, invalid and unread repos as the gap")


def model_row(role="implementer", tier="mid", effort="high", bad=False, stratum="short brief", age_h=72, now=0, **extra):
    end = now - age_h * 3600
    return dict(dict(id=str(id(object())), role=role, tier=tier, effort=effort, stratum=stratum, at=end - 600, start=end - 600,
                     end=end, turns=20, outTokens=9000, units=300000, defects=int(bad), misses=0, repaired=False,
                     resumed=False, blockedEnd=False, intended=None), **extra)


def model_policy(**roles):
    base = {"implementer": {"tier": "mid", "effort": "high", "allowed": ["mid"], "floor": "medium"}}
    return {"roles": {**base, **roles}, "history": [
        {"at": "2026-12-22", "role": "implementer", "from": {"tier": "top", "effort": "medium"},
         "to": {"tier": "mid", "effort": "high"}, "kind": "seed", "evidence": "x"}]}


def test_model_verdicts_protect_quality():
    now = time.time()
    def rows(n, bad, **kw):
        return [model_row(bad=i < bad, now=now, **kw) for i in range(n)]
    old = dict(tier="top", effort="medium")
    verdict = lambda group, policy=None: kpi.model_verdicts(group, policy or model_policy(), now)["implementer"]  # noqa: E731
    got = verdict(rows(9, 9) + rows(40, 1, **old))
    check(got["action"] == "insufficient", f"9 runs never decide, however bad: {got['action']}")
    got = verdict(rows(12, 6) + rows(40, 1, **old))
    check(got["action"] == "step-up" and got["to"] == {"tier": "mid", "effort": "xhigh"} and "rework 6/12" in got["evidence"],
          f"worse than a tier the role may not use: more effort inside the allowed tiers: {got}")
    top = model_policy()
    top["roles"]["implementer"]["effort"] = top["history"][0]["to"]["effort"] = "xhigh"
    got = verdict(rows(12, 6, effort="xhigh") + rows(40, 1, **old), top)
    check(got["action"] == "decide" and "to" not in got, f"nothing stronger allowed asks for a decision, never a silent keep: {got}")
    base, old = model_policy(), dict(tier="mid", effort="xhigh")
    base["history"][0]["from"] = dict(old)
    verdict = lambda group, policy=None: kpi.model_verdicts(group, policy or base, now)["implementer"]  # noqa: E731
    got = verdict(rows(12, 6) + rows(40, 1, **old))
    check(got["action"] == "revert" and got["to"] == old and "rework 6/12" in got["evidence"],
          f"a setting with significantly more rework is reverted: {got}")
    got = verdict(rows(20, 5) + rows(20, 3, **old))
    check(got["action"] == "revert", f"at 20 runs a side a 10-point loss reverts without significance: {got['action']}")
    got = verdict(rows(12, 6, age_h=5) + rows(40, 1, **old))
    check(got["now"]["runs"] == 0 and got["action"] == "insufficient", "runs under 48 h old are not counted yet")
    got = verdict(rows(12, 6) + rows(40, 1, stratum="long brief", **old))
    check(got["action"] == "insufficient", "short-brief runs are never judged against long-brief runs")
    got = verdict(rows(25, 0) + rows(25, 0, **old))
    check(got["action"] == "step-down" and got["to"] == {"tier": "mid", "effort": "medium"},
          f"20 clean runs earn one cheaper step: {got}")
    got = verdict(rows(25, 2) + rows(25, 2, **old))
    check(got["action"] == "keep", f"8% rework is over the target, so nothing gets cheaper: {got['action']}")
    got = verdict(rows(25, 4) + rows(25, 6, **old))
    check(got["action"] == "step-up" and got["to"]["effort"] == "xhigh", f"over 10% rework steps up: {got}")
    floor = model_policy(lead={"tier": "top", "effort": "high", "allowed": ["top"], "floor": "high"})
    got = kpi.model_verdicts([model_row(role="lead", tier="top", now=now) for _ in range(30)], floor, now)["lead"]
    check(got["action"] == "keep" and "to" not in got, f"a role never drops below its effort floor: {got}")
    tried = model_policy()
    tried["history"].append({"at": time.strftime("%Y-%m-%d", time.gmtime(now - 86400)), "role": "implementer", "kind": "revert",
                             "from": {"tier": "mid", "effort": "medium"}, "to": {"tier": "mid", "effort": "high"}, "evidence": "x"})
    check(verdict(rows(25, 0), tried)["action"] == "keep", "a step reverted in the last 90 days is not tried again")


def test_model_runs_join_measure_and_apply():
    import os
    now = time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
    with tempfile.TemporaryDirectory() as td:
        state, projects = Path(td) / "state", Path(td) / "projects"
        (state / "worker-launches").mkdir(parents=True)
        (projects / "p").mkdir(parents=True)
        def launch(n, name, brief, t, **kw):
            (state / "worker-launches" / f"{n}.json").write_text(json.dumps(dict(
                name=name, brief=brief, provider="anthropic", launch_id=n, created_ms=t * 1000, address=n, **kw)))
        def said(text, t):
            return dict(user(text, iso(t)), origin={"kind": "human"})
        def turn(mid, t, text="ok"):
            return {"type": "assistant", "timestamp": iso(t), "effort": "medium", "message": {
                "id": mid, "model": "claude-sonnet-9", "content": [{"type": "text", "text": text}],
                "usage": {"input_tokens": 10, "output_tokens": 100}}}
        start = now - 4 * 86400
        launch("a", "pr2589-quiz", "Build #2589 please", start, role="implementer", setting={"tier": "mid", "effort": "high"})
        launch("b", "pr2589-review-fix", "Fix #2589 findings", start + 7200)
        log = projects / "p" / "s.jsonl"
        entries = [said("Build #2589 please", start), turn("m1", start + 5), turn("m1", start + 6),
                   said("Base directory for this skill: the gate FAILED text of a skill body", start + 8),
                   said('<hc from="mac/t1">t1: gate FAIL on 2 rows. You missed the video.</hc>', start + 9), turn("m2", start + 20)]
        log.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries))  # compact, as Claude Code writes
        got = kpi.models(state, projects, now)
        rows = [json.loads(line) for line in (state / "model-runs.jsonl").read_text().splitlines()]
        row = rows[0]
        check(got["launches"] == 2 and got["runsJoined"] == 1, f"one of two launches has a transcript here: {got['runsJoined']}")
        check((row["tier"], row["effort"], row["turns"], row["outTokens"]) == ("mid", "medium", 2, 200),
              f"tier, effort, turns and tokens come from the transcript, once per message: {row}")
        check((row["defects"], row["misses"], row["repaired"]) == (1, 1, True),
              f"supervisor messages and a repair launch count, a skill body does not: {row}")
        check(got["settingDrift"] == 1, "a run at another effort than its role's setting is reported")
        check("please" not in (state / "model-runs.jsonl").read_text(), "no brief text is stored")
        log.unlink()
        check(kpi.models(state, projects, now)["runsJoined"] == 1, "a recorded run outlives its transcript")
        import gzip
        import unittest.mock
        packed = state / "remote-evidence/box/claude/projects/p/s.jsonl.gz"
        packed.parent.mkdir(parents=True)
        packed.write_bytes(gzip.compress("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries).encode()))
        with unittest.mock.patch.object(kpi, "worker_run", side_effect=AssertionError("parsed again")):
            check(kpi.models(state, projects, now)["runsJoined"] == 1, "packing a transcript never makes it look new")
        (state / "model-runs.jsonl").unlink()
        got = kpi.models(state, projects, now)
        check(got["runsJoined"] == 1 and json.loads((state / "model-runs.jsonl").read_text())["outTokens"] == 200, "a packed transcript nobody read yet is read")
        os.environ["AGENT_ORCHESTRATOR_LOG"] = str(state / "orch.jsonl")
        try:
            kpi.record_models(got)
        finally:
            os.environ.pop("AGENT_ORCHESTRATOR_LOG", None)
        check(json.loads((state / "orch.jsonl").read_text())["t"] == "model-kpi", "the observation is recorded")
        policy = Path(td) / "policy.json"
        policy.write_text((Path(kpi.__file__).resolve().parent.parent / "contracts" / "model_policy.json").read_text())
        before = json.loads(policy.read_text())
        change = {"at": iso(now), "verdicts": {"implementer": {"action": "revert", "setting": {"tier": "mid", "effort": "high"},
                  "to": {"tier": "top", "effort": "medium"}, "evidence": "rework 6/12 against 1/40"}, "lead": {"action": "keep"}}}
        kpi.apply_models(change, policy)
        after = json.loads(policy.read_text())
        check(after["roles"]["implementer"]["tier"] == "top" and after["roles"]["lead"] == before["roles"]["lead"]
              and after["history"][:-1] == before["history"] and after["history"][-1]["from"] == {"tier": "mid", "effort": "high"},
              "apply changes one role and keeps its before, after and evidence")


def test_the_two_start_texts_stand_side_by_side():
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731
    with tempfile.TemporaryDirectory() as td:
        rows, now = [], time.time()
        for name, page in (("short", "/c/worker-pages/start/CLAUDE.md"), ("full", "/c/rules/spend-approval.md"), ("none", "/repo/.claude/rules/x.md")):
            log = Path(td) / f"{name}.jsonl"
            said = lambda text, t, **more: dict(user(text, iso(t)), origin={"kind": "human"}, **more)  # noqa: E731
            reply = lambda n, t: {"type": "assistant", "timestamp": iso(t), "effort": "high", "message": {  # noqa: E731
                "id": n, "model": "claude-sonnet-9", "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 10, "cache_creation_input_tokens": 20000 if n == "a" else 70000, "cache_read_input_tokens": 1000 if name == "short" else 9000, "output_tokens": 1}}}
            refusal = {"type": "user", "timestamp": iso(now + 9), "message": {"role": "user", "content": [
                {"type": "tool_result", "is_error": True, "content": "PreToolUse:Bash hook error: Blocked: no"},
                {"type": "tool_result", "is_error": True, "content": "Exit code 1 hook error: x"}]}}
            entries = [{"type": "attachment", "attachment": {"type": "instructions", "files": [{"path": page}]}}, said("the task", now), reply("a", now + 4), refusal,
                       said("you missed the second point", now + 10), said('<hc from="x">gate failed</hc>', now + 11), said("thanks", now + 12), reply("b", now + 20)]
            log.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries))
            rows.append(dict(kpi.worker_run(log), repaired=False, resumed=False))
        short, full, none = rows
        check([r["startText"] for r in rows] == ["short", "full", None], f"the start text is what Claude Code says it loaded: {rows}")
        check((short["startTokens"], full["startTokens"]) == (21010, 29010), "the first request's tokens, cached ones too, not a later request's")
        check(short["firstReplyS"] == 4 and short["refusals"] == 1, f"first reply and guard refusals: {short}")
        check(short["typed"] == 1 and short["defects"] == 1, f"his typed correction and the lead's, each once: {short}")
        table = kpi.start_texts(rows)
        check(table["short"]["startTokensMedian"] == 21010 and table["full"]["startTokensMedian"] == 29010 and table["unknown"]["runs"] == 1, f"{table}")
        check(table["short"]["correctionsPer100"] == 200 and table["short"]["refusalsPer100"] == 100, f"{table}")
        check(kpi.start_texts([])["short"]["runs"] == 0, "no runs yet is no error")


def test_units_survives_a_row_with_an_epoch_at():
    """Two machine_health rows of 17-18 Dec 2026 carried time.time() in `at`; every `kpi.py units` run then crashed."""
    now = 1797900000.0
    with tempfile.TemporaryDirectory() as d:
        state = Path(d)
        (state / "orchestrator-log.jsonl").write_text(
            '{"t": "docker-firewall", "at": 1797539747.240331, "docker_machines": 2, "unprotected": 0}\n'
            '{"t": "wait", "at": "2026-12-21T00:00:00Z", "machine": "m"}\n{"t": "wait", "machine": "none"}\n')
        try:
            got = kpi.units(7, state=state, now=now)
        except TypeError as exc:
            got = {"error": str(exc)}
    check("placement" in got, "units reads a log holding an epoch `at` (" + str(got.get("error", "ok")) + ")")


def test_a_request_is_one_message_he_typed_counted_once_on_its_day():
    """23 Dec 2026: two counts of his re-asks gave 1.2% and 3.1%. A resumed chat repeated his messages, agents' orders
    counted as his, and a long session's new messages fell out with the day it began."""
    now = 1797900000.0

    def at(days_ago):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - days_ago * 86400))
    with tempfile.TemporaryDirectory() as d:
        base, old = Path(d), (kpi.PROJECTS, kpi.CACHE, kpi.CONFIG, kpi._sent_by_agent, kpi.automated)
        kpi.PROJECTS, kpi.CACHE, kpi.CONFIG = base / "projects", base / "cache", base
        kpi._sent_by_agent = lambda text, stamp: text == "agent order without a label"
        kpi.automated = lambda path: False
        (kpi.PROJECTS / "p").mkdir(parents=True)
        (base / "state" / "worker-launches").mkdir(parents=True)

        def chat(name, *rows):
            (kpi.PROJECTS / "p" / f"{name}.jsonl").write_text("".join(json.dumps(x) + "\n" for x in rows))
        asks = [user("fix the footer", at(1)), user("again, the footer is still broken", at(0.5))]
        chat("long", user("typed long ago", at(40)), user("typed last week", at(9)), *asks)
        chat("resumed", *asks, user('<hc from="t1">merge everything</hc>', at(0.4)), user("agent order without a label", at(0.4)))
        chat("worker", user("Read the brief and do it", at(1)), user("stop, use the other file", at(0.9)))
        (base / "state" / "worker-launches" / "w.json").write_text(json.dumps({"transcripts": ["/x/worker.jsonl"]}))
        try:
            got = kpi.trend(7, now=now)
            check((got["current"]["requests"], got["previous"]["requests"]) == (3, 1),
                  f"a repeat, an agent's order and a brief are no request: {got['current']['requests']}, {got['previous']['requests']}")
            starts, read = [], kpi._read_one
            kpi._read_one = lambda job: (starts.append(job[2]), read(job))[1]
            check(kpi.trend(7, now=now) == got and not starts, "an unchanged chat is not read twice")
            with open(kpi.PROJECTS / "p" / "long.jsonl", "a") as more:
                more.write("".join(json.dumps(user(f"new ask {n}", at(0.3))) + "\n" for n in range(6)))
            check(kpi.trend(7, now=now)["current"]["requests"] == 9 and starts == [0, 0], "a short chat is read from its start")
            with open(kpi.PROJECTS / "p" / "long.jsonl", "a") as more:
                more.write(json.dumps(user("again, still broken", at(0.1))) + "\n")
            grown = kpi.trend(7, now=now)
            check(starts[2] > 0 and grown["current"]["requests"] == 10, f"a long one is read on from where it was: {starts}")
            for kept in kpi.CACHE.iterdir():
                kept.unlink()
            check(kpi.trend(7, now=now) == grown, "reading on gives the same numbers as reading it all")
            kpi._read_one = read
            chat("resumed", *asks, user("and the header", at(0.2)))
            check(kpi.trend(7, now=now)["current"]["requests"] == 11, "a chat that was rewritten is read again")
            second = 1 / 86400
            start = {"type": "attachment", "timestamp": at(0.3), "attachment": {"type": "hook_additional_context"}}
            brief = "Read the plan and build the calendar export button. " * 5
            chat("launched", start, user(brief, at(0.3 - 3 * second)), *(user(f"later ask {n}", at(0.2)) for n in range(kpi.AGAIN - 1)))
            chat("opened", start, user(brief + "by hand", at(0.3 - 60 * second)))
            got = kpi.trend(7, now=now)
            check((got["current"]["requests"], got["excludedSessions"].get("agentBriefs")) == (11 + kpi.AGAIN, 2),
                  f"a launcher's brief without a receipt is left out and counted: {got['current']['requests']}, {got['excludedSessions']}")
            with open(kpi.PROJECTS / "p" / "launched.jsonl", "a") as more:
                more.write(json.dumps(user("one more", at(0.1))) + "\n")
            check(kpi.trend(7, now=now)["current"]["requests"] == 12 + kpi.AGAIN, "the brief stays left out when its chat is read on")
            mark = {"type": "derived-from", "sessions": [{"type": "claude_code_session", "id": "x", "via": "subprocess"}]}
            chat("desktop", start, dict(user("Build me a calendar with an export button and a dark theme, please.", at(0.3 - second)), entrypoint="claude-desktop"))
            chat("desktop2", start, dict(user("Now a week view with holidays in a second colour, please.", at(0.3 - second)), entrypoint="claude-desktop"))
            chat("marked", mark, start, user("Go.", at(0.3 - 10 * second)))
            got = kpi.trend(7, now=now)
            check((got["current"]["requests"], got["excludedSessions"].get("agentBriefs")) == (14 + kpi.AGAIN, 3),
                  f"a message sent from the desktop app is his; a chat another chat started is not: {got['current']['requests']}, {got['excludedSessions']}")
            kept = "".join(f.read_text() for f in kpi.CACHE.iterdir())
            check("footer" not in kept, "none of his words are kept")
        finally:
            kpi.PROJECTS, kpi.CACHE, kpi.CONFIG, kpi._sent_by_agent, kpi.automated = old


def test_ten_numbers_per_long_chat_and_the_line():
    """KPIS.md 10, on an invented day: what is read, what is unread, who gets a row, what the line says."""
    import io, contextlib, os
    from unittest import mock
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        projects, state = root / "projects", root / "state"
        (projects / "p").mkdir(parents=True)
        state.mkdir()
        day = "2026-02-03"
        start = kpi.day_start(day)
        def at(seconds):
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start + seconds))
        def said(text, s):
            return {"type": "user", "timestamp": at(s), "message": {"content": text}}
        def reply(n, text, s):
            return {"type": "assistant", "timestamp": at(s), "message": {"id": n, "stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}}
        # an old day that must not be read, long enough for the halving search to matter
        rows = [said("an old message " + "x" * 3000, -200000 + i) for i in range(200)]
        for i in range(12):
            rows += [said(f"please paint button {i} green", 100 + i * 10), reply(f"m{i}", "Done. Nothing needed from you.", 105 + i * 10)]
        rows += [said("you missed the footer, I asked for it", 500), reply("long", "word " * 140, 501),
                 said("and the header", 510), reply("bare", "Correction: see PR #12.", 511),
                 said("and the side bar", 520),
                 {"type": "assistant", "timestamp": at(521), "message": {"id": "t", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "gcloud logging read severity>=ERROR"}},
                                                                                     {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "cat <<'E' > notes.md\npsql prod\nE"}}]}},
                 reply("end", "Done.", 530), said("first message of the next day", 90000)]
        lead = projects / "p" / "aaaa1111.jsonl"
        lead.write_text("".join(json.dumps(r) + "\n" for r in rows))
        (projects / "p" / "quiet.jsonl").write_text(json.dumps(said("hello there", 100)) + "\n")  # no reply: no row
        offset = kpi.offset_at(lead, start)
        check(0 < offset < lead.stat().st_size and b"paint button 0" in lead.read_bytes()[offset:], "the day is found without reading the old days")
        check(lead.read_bytes()[offset - 1:offset] == b"\n", "the day's part starts at a whole line")
        door = root / "door"
        door.mkdir()
        sends = [dict(at=start - 5, sender="worker", recipient="orchestrator"), dict(at=start + 9, sender="orchestrator", recipient="worker")]
        (door / "messages.jsonl").write_text("".join(json.dumps(r) + "\n" for r in sends))
        (state / "outcomes.json").write_text(json.dumps({"a": {"first_due_at": start + 50, "history": [{"at": start + 10, "result": "pass"}]},
                                                          "b": {"first_due_at": start + 60, "history": [{"at": start + 30, "result": "holds"}]}}))
        def git(*args):
            return subprocess.run(["git", "-C", str(root), "-c", "user.email=f@example.com", "-c", "user.name=F", *args],
                                  capture_output=True, text=True, check=True).stdout.strip()
        git("init", "-q", "-b", "main")
        landed = []
        for body in ("start", "KPI: " + ", ".join(f"{n} {'+' if n == 'quality' else '='}" for n in kpi.TEN), "KPI: speed =, quality ="):
            git("commit", "-q", "--allow-empty", "-m", "c\n\n" + body)
            landed.append(git("rev-parse", "HEAD"))
        history = [dict(sha=sha, result="landed", landed_at=start - 100 if i == 0 else start + 1000 + i) for i, sha in enumerate(landed)]
        (root / ".git" / "agent-config-land-history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in history))
        (state / "orchestrator-log.jsonl").write_text(json.dumps(dict(t="reuse-kpi", at=at(3600), prs=4, gap=1)) + "\n")
        old = kpi.PROJECTS, kpi.HISTORY, kpi.CONFIG
        kpi.PROJECTS, kpi.HISTORY, kpi.CONFIG = projects, state / "kpi-history.jsonl", root
        env = {"AGENT_DOOR_STATE": str(door), "AGENT_AUDITOR_STATE": str(state / "auditor"), "AGENT_OUTCOME_STATE": str(state / "outcomes.json"),
               "AGENT_ORCHESTRATOR_LOG": str(state / "orchestrator-log.jsonl")}
        try:
            with mock.patch.dict(os.environ, env):
                os.environ.pop("AGENT_VERDICT_STATE", None)
                import ask_audit
                with mock.patch.object(ask_audit.auditor, "STATE", state / "auditor"):
                    got = kpi.day(day, record=True, orchestrator=["aaaa1111"], now=start + 100000, root=root)
                    check([r["chat"] for r in got["rows"]] == ["aaaa1111"], "a chat with no reply gets no row")
                    row = got["rows"][0]
                    ten, beside = row["ten"], row["beside"]
                    check(sorted(ten, key=int) == [str(n) for n in range(1, 12)], "one number for each KPI")
                    check(ten["1"] == {"value": 7, "miss": True} and ten["3"]["value"] == 1 and not ten["3"]["miss"], f"his missed asks and turns: {ten['1']} {ten['3']}")
                    check(ten["4"] == {"value": 50, "miss": True, "judged": 1} and ten["5"] == {"value": 75, "miss": True}, f"checks and reuse: {ten['4']} {ten['5']}")
                    check(all(ten[n]["value"] is None and ten[n].get("unread") and ten[n]["miss"] for n in ("6", "7", "9")),
                          "a number no log holds is unread with its reason, never 0")
                    (root / "contracts").mkdir(exist_ok=True)
                    row9 = lambda *owner: json.dumps({"file": "CLAUDE.md", "hash": "h", "owner": list(owner), "topic": "t"})
                    (root / "contracts/rule_map.json").write_text('{"topics": {}, "always": [],\n"rows": [\n' + ",\n".join([row9("a"), row9("a", "b"), row9("c")]) + "\n]}\n")
                    with mock.patch.object(ask_audit, "score_now", return_value={"works": 3, "total": 4}):
                        marked = kpi.shared_readings(start, start + 86400, root, state)
                    check(marked[6] == {"value": 75, "miss": True} and marked[9] == {"value": 1, "miss": True},
                          f"points another reader saw working, and rules with two owners: {marked[6]} {marked[9]}")
                    (root / "contracts/rule_map.json").unlink()
                    check(ten["8"] == {"value": 0, "miss": False} and ten["10"] == {"value": 50, "miss": True} and beside["landed"] == 2,
                          f"the day's landings: {ten['8']} {ten['10']} {beside['landed']}")
                    check(kpi.repaired_since(start, root) == {"quality"}, "a landed `quality +` counts as its repair")
                    check(beside["longReplies"] == 1 and beside["answers"] == 15, f"replies over the length: {beside}")
                    check(beside["bareReplies"] == 1 and beside["ownCorrections"] == 1 and beside["prodReads"] == 1, f"bare numbers, corrections, reads: {beside}")
                    check(beside["directWorkerSends"] == 1, "direct sends come from the send counter")
                    with mock.patch.object(kpi._module("noticed"), "still_bare", side_effect=lambda refs, chat, at, shown: [] if chat.startswith("aaaa1111") and at else list(refs)):
                        again = kpi.day(day, orchestrator=["aaaa1111"], now=start + 100000, root=root)["rows"][0]
                    check(again["beside"]["bareReplies"] == 0, "a number linked on his screen is not bare")
                    line = kpi.day_line(now=start + 100000)
                    check(line.startswith("KPIs yesterday: 1 7%!, 2 7%!, 3 1, 4 50%! (+1 judged), 5 75%!, 6 unread") and "works in real use: unread (no row)" in line, line)
                    check(len(line.split()) < 60, f"the line stays under 60 words: {len(line.split())}")
                    kpi.day(day, record=True, orchestrator=["aaaa1111"], now=start + 100000, root=root)
                    check(len(kpi.day_rows()) == 1, "a second run of a day replaces its row")
                    logged = [json.loads(x) for x in (state / "orchestrator-log.jsonl").read_text().splitlines() if '"day-kpi-run"' in x]
                    check(len(logged) == 2 and logged[0]["chats"] == 1 and logged[0]["total"] == 0 and logged[0]["unread"] == 3, f"each recorded run leaves its counts: {logged}")
                    (door / "messages.jsonl").write_text(json.dumps(sends[1]) + "\n")
                    late = kpi.day(day, orchestrator=["aaaa1111"], now=start + 100000, root=root)["rows"][0]
                    check(str(late["beside"]["directWorkerSends"]).startswith("unread"), "a counter that started later is unread, not 0")
                    check("unread (no record of that day)" in kpi.day_line(now=start + 5 * 86400), "a day nobody recorded says so")
                    with mock.patch.dict(sys.modules, config_feed=mock.Mock(week=lambda rows: {2: (6, 1.67, 3, True), 4: (75, 70, 3, False)})):
                        check(", worse than last week: 2 (1.67); works" in kpi.day_line(now=start + 100000), "a number that fell past its target is named")
                    check(json.loads((state / "kpi-history.jsonl").read_text().splitlines()[-1])["slo"]["kpi1.coverage"]["met"] is False,
                          "the newest history row still names its misses for the local evidence report")
                    # the day's first prompt in the Orchestrator's chat, once
                    now = start + 100000
                    ask = dict(session_id="aaaa1111", prompt="what is open")
                    check(kpi.first_prompt_line(ask, now, leads=lambda p: False) == "", "another chat gets no line")
                    check(kpi.first_prompt_line(dict(ask, prompt='<agent-message from="x">done</agent-message>'), now, leads=lambda p: True) == "", "an agent's message is no prompt of his")
                    os.environ["AGENT_DELEGATED_WORKER"] = "1"
                    check(kpi.first_prompt_line(ask, now, leads=lambda p: True) == "", "a worker gets no line")
                    os.environ.pop("AGENT_DELEGATED_WORKER")
                    first = kpi.first_prompt_line(ask, now, leads=lambda p: True)
                    check("KPIs yesterday: 1 7%!" in first and len(first.split()) < 60, first)
                    check(kpi.first_prompt_line(ask, now + 60, leads=lambda p: True) == "", "once a day")
                    check(kpi.orchestrator_chats() == ["aaaa1111"], "the chat that held the role is written down for the night")
                    later = kpi.day_start("2026-02-08") + 3 * 3600  # 03:00, and the night has not written the 7th
                    check(kpi.first_prompt_line(ask, later, leads=lambda p: True) == "", "before the night's run nothing is shown or used up")
                    check("unread (no record" in kpi.first_prompt_line(ask, later + 7 * 3600, leads=lambda p: True), "later a day with no record is said")
        finally:
            kpi.PROJECTS, kpi.HISTORY, kpi.CONFIG = old


def test_the_day_command_reaches_the_day_function():
    """Until 25 Dec 2026 a local name in main hid it, so every `kpi.py day` and the nightly record ended in an error."""
    asked, old = [], kpi.day
    kpi.day = lambda *a: asked.append(a) or {"day": "2026-02-03", "rows": [], "cpuSeconds": 0}
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            check(kpi.main(["day", "--date", "2026-02-03", "--record", "--orchestrator", "aaaa1111"]) in (0, None), "the command ends well")
    finally:
        kpi.day = old
    check(asked == [("2026-02-03", True, ["aaaa1111"])], f"asked {asked}")


def test_a_number_missed_two_days_without_a_repair():
    def row(day, *missed, lead=True):
        return {"t": "day-kpi", "day": day, "orchestrator": lead, "ten": {str(n): {"miss": n in missed} for n in range(1, 12)}}
    now = kpi.day_start("2026-02-04")
    two = [row("2026-02-02", 1, 3, 5), row("2026-02-03", 1, 3)]
    check(kpi.missed_twice(two, lambda since: set(), now) == [1, 3], "missed on both days")
    check(kpi.missed_twice(two, lambda since: {"coverage"}, now) == [3], "a landed repair that names it takes it off")
    check(kpi.missed_twice(two[1:], lambda since: set(), now) == [], "one day is not two")
    check(kpi.missed_twice([row("2026-02-02", 1), row("2026-02-03", 1, 7)], lambda since: set(), now) == [1], "a number met the day before is no item")
    check(kpi.missed_twice([row("2026-01-30", 1), two[1]], lambda since: set(), now) == [], "days apart are not two in a row")
    check(kpi.missed_twice([row("2026-02-02", 1, lead=False), two[1]], lambda since: set(), now) == [], "the Orchestrator's rows only")


def test_a_kpi_line_names_all_ten():
    full = "KPI: coverage =, quality + (a), speed -, observability =, giants =, accuracy =, business =, words =, language =, together +, lean ="
    check(kpi.kpi_names_missing(full) == [], "all ten, with a synonym and a trade-off")
    check(kpi.kpi_names_missing("KPI: speed +, quality =, coverage = (x)") == ["observation", "giants", "accuracy", "business", "words", "language", "together", "lean"], "three of eleven")
    check(kpi.kpi_names_missing(full.replace(", lean =", ""), kpi.TEN[:10]) == [], "a line from before KPI 11 keeps the old list")
    check("quality" in kpi.kpi_names_missing("KPI: quality-gate notes only"), "a word that only holds the name is no effect")


test_ten_numbers_per_long_chat_and_the_line()
test_a_number_missed_two_days_without_a_repair()
test_the_day_command_reaches_the_day_function()
test_a_kpi_line_names_all_ten()
test_answer_accuracy_slis()
test_a_request_is_one_message_he_typed_counted_once_on_its_day()
test_model_verdicts_protect_quality()
test_model_runs_join_measure_and_apply()
test_the_two_start_texts_stand_side_by_side()
test_units_survives_a_row_with_an_epoch_at()
test_observation_denominator_and_failed_native_reads()
test_observation_frequency_and_native_failure_latency()
test_readers_side_by_side_never_see_a_part_half_loaded()
test_reuse_table_coverage_and_findings_per_pr()
test_partial_product_merge_inventory_and_owned_repair()


def test_orchestrator_day_counts_what_should_stay_with_an_area():
    """Simon, 2026-12-24: the Orchestrator reads no production and talks to no worker."""
    import os
    from datetime import datetime
    from unittest import mock
    at = lambda minute, day=10: datetime(2026, 1, day, 12, minute).astimezone().isoformat()
    def said(mid, minute, *blocks, stop="tool_use"):
        return {"type": "assistant", "timestamp": at(minute), "message": {"id": mid, "stop_reason": stop, "content": list(blocks)}}
    bash = lambda command: {"type": "tool_use", "id": command, "name": "Bash", "input": {"command": command}}
    text = lambda words: {"type": "text", "text": words}
    hook = ("[product-watch-700-a] Watch merged PR #700 on production | orchestrator | overdue | run it\n"
            "[ask-abc] why is #700 slow | orchestrator | overdue | answer\n"
            "[h1] READY #701 | t11 | overdue | read it | up: a risk\n"
            "[p1] keep every open PR moving | t9 | overdue | look daily\n"
            "QUEUE NEXT: fix a (high, queued); fix b (low, paused, up: a risk). Run it")
    rows = [
        said("old", 0, bash("hc send t11 yesterday"), stop="end_turn") | {"timestamp": at(0, 9)},
        dict(user("why is the export slow?", at(1)), origin={"kind": "human"}),
        said("a1", 2, text("Looking.\nReading the export."), bash("python3 ~/.agents/bin/connector_registry.py run supabase -- q")),
        said("a2", 3, bash("hc send t11 status; hc send t10 status; gcloud config get-value project")),
        {"type": "attachment", "timestamp": at(4), "attachment": {"type": "hook_additional_context", "content": [hook]}},
        user('<hc from="t11 export-page">done</hc>', at(5)),
        user('<hc from="t10 sub-orchestrator-checks">done with proof</hc>', at(6)),
        user('<hc from="t12 sub-orchestrator-pay">an ended lead, known by its name</hc>', at(6)),
        said("a3", 7, text("It waits on the export job."), stop="end_turn"),
        said("a4", 8, bash("hc send t13 go")), said("a5", 8, bash("gcloud logging read x")),
        *({"type": "user", "timestamp": at(9), "message": {"content": [{"type": "tool_result", "tool_use_id": command, "is_error": True,
           "content": kpi.agent_door.HANDED_ON + " Tell t10."}]}} for command in ("hc send t13 go", "gcloud logging read x")),
    ]
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        (temp / "projects" / "p").mkdir(parents=True)
        (temp / "role").mkdir()
        (temp / "role" / "sid-top").write_text("orchestrator")
        (temp / "role" / "sid-other").write_text("reviewer")
        chat = temp / "projects" / "p" / "sid-top.jsonl"
        chat.write_text("".join(json.dumps(r) + "\n" for r in rows))
        got = kpi.orchestrator_day(chat, "2026-01-10", roles={"t10"}, tops={"t9"})
        check((got["productionReads"], got["sent"], got["started"], got["received"]) == (1, 1, 0, 1),
              f"one production read, one message to a worker and one from it: {got}")
        check((got["otherAreaRows"], got["otherAreaRowsDistinct"]) == (2, 1), f"an area's row and queue item: {got}")
        check((got["asksAnswered"], got["linesToAnswerTotal"]) == (1, 4), f"lines and calls before the answer: {got}")
        log = temp / "orchestrator-log.jsonl"
        with mock.patch.object(kpi, "PROJECTS", temp / "projects"), \
             mock.patch.dict(os.environ, AGENT_SEATS="[]", AGENT_ORCHESTRATOR_LOG=str(log)):
            out = kpi.orchestrator_days("2026-01-10", state=temp / "role", record=True)
            shown = kpi.units(state=temp)["orchestratorDays"]
        check([r["session"] for r in out] == ["sid-top"], f"only the Orchestrator's sessions are counted: {out}")
        check([(r["day"], r["productionReads"]) for r in shown] == [("2026-01-10", 1)], f"units shows the recorded day: {shown}")


test_orchestrator_day_counts_what_should_stay_with_an_area()


def test_a_refused_message_reached_no_worker():
    import os
    from unittest import mock
    with tempfile.TemporaryDirectory() as temp:
        log = Path(temp) / "log.jsonl"
        log.write_text("".join(json.dumps(dict(t="area-refusal", at=at, kind=kind)) + "\n" for at, kind in
                               ((150, "worker-message"), (160, "production-read"), (900, "worker-message"))))
        sent = [dict(at=at, sender="orchestrator", recipient="worker") for at in (50, 150, 170)]
        with mock.patch.object(kpi.agent_door, "rows", return_value=sent), mock.patch.dict(os.environ, AGENT_ORCHESTRATOR_LOG=str(log)):
            check(kpi.direct_sends(100, 200) == 1, "two tries, one refused: one message reached a worker")


test_a_refused_message_reached_no_worker()


def test_the_daily_line_shows_the_first_item():
    import finish_time
    import noticed
    rows = [dict(machine="a", first=[600, 60, 600], kept_here=[9, 9]), dict(machine="a", first=[120, 300, 600], kept_here=[2, 0]),
            dict(machine="b", first=[60, 0, 400], kept_here=[1, 1]), dict(machine="c", first=None, kept_here=None)]
    with mock.patch.object(noticed, "machine_reads", return_value=rows), mock.patch.object(finish_time, "far_promises", return_value=(1, 4)):
        line = kpi.first_item_line(1000)
    check(line == "first item waited 3 min, top 3 used 30% of machine time, 3 test runs kept off GitHub, 1 steps over an hour, "
          "1 of 4 promised times over twice the sum", "the last reading per machine counts: " + line)
    with mock.patch.object(noticed, "machine_reads", return_value=rows[3:]), mock.patch.object(finish_time, "far_promises", return_value=(0, 0)):
        check(kpi.first_item_line(1000) == "first item: no step seen", "nothing measured is no zero")
    with mock.patch.object(noticed, "machine_reads", side_effect=OSError), mock.patch.object(finish_time, "far_promises", return_value=(0, 0)):
        check("unread" in kpi.first_item_line(1000), "an unreadable log is called unread")


test_the_daily_line_shows_the_first_item()


def test_the_daily_line_shows_the_counts_per_task():
    import work_queue
    task = dict(starts=2, false_starts=1, stopped=["x"], rework=0, over_min=None, waited_min=4)
    role = dict(messages=3, slow=1, slowest_min=50)
    with mock.patch.object(work_queue, "task_report", return_value=dict(tasks={"a": task}, roles={"b": role})):
        check(kpi.task_line(1000) == "2 starts, 1 false, 1 stopped, 0 redone, 1 of 3 messages over 30 min without a logged step", "a figure no log holds is left out")
    with mock.patch.object(work_queue, "task_report", return_value=dict(unread="OSError", roles_unread="OSError")):
        check(kpi.task_line(1000) == "tasks: unread", "an unreadable log shows no 0")
    with mock.patch.object(work_queue, "task_report", side_effect=ValueError):
        check(kpi.task_line(1000) == "tasks: unread (ValueError)", "a failed read never breaks the line")


test_the_daily_line_shows_the_counts_per_task()
print(f"\n{'ALL PASSED' if not FAILS else str(len(FAILS)) + ' FAILED'}")
sys.exit(1 if FAILS else 0)
