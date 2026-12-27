#!/usr/bin/env python3
"""Offline regression tests for bin/pr-ci-wait.py, with gh stubbed. Standard library only."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "pr-ci-wait.py"
FAILS = []
SHA = "a" * 40

# The stub answers PR and run reads from a scenario file: the Nth call of each kind
# gets the Nth response, the last one repeating. A response is {"out": <json>} or {"rc", "err"}.
STUB = r'''#!/usr/bin/env python3
import json, os, sys
kind = ("pr" if sys.argv[1:3] == ["api", "graphql"] else
        "suite" if any("/actions/runs/" in a for a in sys.argv) else
        "workflows" if any("contents/.github/workflows" in a for a in sys.argv) else
        "status" if sys.argv[1:2] == ["api"] else {("pr", "view"): "pr", ("run", "list"): "runs", ("run", "view"): "runview"}.get(tuple(sys.argv[1:3]), "other"))
scenario = json.load(open(os.environ["STUB_SCENARIO"]))
if kind == "pr" and scenario.get("deny_rollup") and "statusCheckRollup" in " ".join(sys.argv):
    sys.stderr.write("GraphQL: Resource not accessible by personal access token (repository.pullRequest.statusCheckRollup)")
    sys.exit(1)
state_path = os.environ["STUB_SCENARIO"] + ".count"
counts = json.load(open(state_path)) if os.path.exists(state_path) else {}
n = counts.get(kind, 0)
counts[kind] = n + 1
json.dump(counts, open(state_path, "w"))
with open(os.environ["STUB_SCENARIO"] + ".calls", "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
# A head defines one workflow unless the scenario says otherwise, so "no run" stays a quiet state.
seq = scenario.get(kind) or ([{"out": {"statuses": []}}] if kind == "status" else
                             [{"out": [{"name": "ci.yml", "type": "file"}]}] if kind == "workflows" else
                             [{"rc": 1, "err": "unexpected gh call: " + " ".join(sys.argv[1:])}])
r = seq[min(n, len(seq) - 1)]
if "out" in r:
    out = r["out"]
    if sys.argv[1:3] == ["api", "graphql"] and "rateLimit" not in " ".join(sys.argv):
        out = {"data": {"repository": {"pullRequest": out}}}
    print(json.dumps(out))
sys.stderr.write(r.get("err", ""))
sys.exit(r.get("rc", 0))
'''


def pr(rollup, mergeable="MERGEABLE", state="CLEAN", head=SHA):
    observed = None if rollup is None else {"contexts": {"totalCount": len(rollup), "nodes": rollup}}
    commits = {"nodes": [{"commit": {"oid": head, "statusCheckRollup": observed}}]}
    return {"out": {"mergeable": mergeable, "mergeStateStatus": state, "headRefOid": head,
                    "commits": commits}}


def check(name, status="COMPLETED", conclusion="SUCCESS", wf="ci", t="2026-11-12T10:00:00Z"):
    return {"__typename": "CheckRun", "name": name, "checkSuite": {"workflowRun": {"workflow": {"name": wf}}}, "status": status,
            "conclusion": conclusion if status == "COMPLETED" else "", "completedAt": t, "startedAt": t}


def runs(*statuses):
    return {"out": [{"databaseId": i + 1, "status": s, "conclusion": "", "workflowName": f"wf{i}",
                     "name": f"wf{i}"} for i, s in enumerate(statuses)]}


CASES = 0


def run_case(name, scenario, args, want_rc, want_text, want_run_sha=None):
    global CASES
    CASES += 1
    with tempfile.TemporaryDirectory() as d:
        stub = Path(d) / "gh"
        stub.write_text(STUB)
        stub.chmod(0o755)
        sc = Path(d) / "scenario.json"
        sc.write_text(json.dumps(scenario))
        env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "STUB_SCENARIO": str(sc),
               "PR_CI_WAIT_RETRY_SEC": "0",
               "AGENT_STEP_TIMES": os.environ.get("AGENT_STEP_TIMES") or f"{d}/steps.jsonl"}
        p = subprocess.run([sys.executable, str(SCRIPT), "--repo", "owner/name", "--pr", "7",
                            "--poll-sec", "0", *args], capture_output=True, text=True, env=env, timeout=60)
        out = p.stdout + p.stderr
        if p.returncode != want_rc or want_text not in out:
            FAILS.append(f"{name}: rc={p.returncode} (want {want_rc}), want '{want_text}' in:\n{out}")
        if want_run_sha:
            calls_path = Path(str(sc) + ".calls")
            calls = [json.loads(line) for line in calls_path.read_text().splitlines()] if calls_path.exists() else []
            shas = [c[c.index("--commit") + 1] for c in calls if c[:2] == ["run", "list"]]
            if not shas or any(s != want_run_sha for s in shas):
                FAILS.append(f"{name}: gh run list --commit got {shas}, want only {want_run_sha}")


def any_case(name, answers, items, want_rc, want, calls=None, args=(), suite=None):
    """--any against the stub: the wanted exit code and lines, and how many requests of each kind it made."""
    global CASES
    CASES += 1
    with tempfile.TemporaryDirectory() as d:
        stub, sc = Path(d) / "gh", Path(d) / "scenario.json"
        stub.write_text(STUB)
        stub.chmod(0o755)
        sc.write_text(json.dumps({"suite": suite or [{"out": {"check_suite_node_id": "CS_1"}}], "pr": answers}))
        p = subprocess.run([sys.executable, str(SCRIPT), "--repo", "owner/name", "--poll-sec", "0", *args, "--any", *items], text=True, timeout=60,
                           capture_output=True, env={**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "STUB_SCENARIO": str(sc), "PR_CI_WAIT_RETRY_SEC": "0"})
        out, count = p.stdout + p.stderr, Path(str(sc) + ".count")
        made = json.loads(count.read_text()) if count.exists() else {}
        if p.returncode != want_rc or any(w not in out for w in want) or calls and made != calls:
            FAILS.append(f"{name}: rc={p.returncode} (want {want_rc}), requests {made} (want {calls}), want {want} in:\n{out}")


def answer(*items, **merges):
    """One GraphQL reply: items by their place, merges by theirs under the repository."""
    return {"out": {"data": {"rateLimit": {"cost": 1, "remaining": 4000}, **{f"i{n}": i for n, i in enumerate(items) if i}, "repository": merges}}}


def many() -> None:
    going, green = {"status": "IN_PROGRESS", "conclusion": None}, {"status": "COMPLETED", "conclusion": "SUCCESS", "checkRuns": {"totalCount": 0, "nodes": []}}
    red = {"status": "COMPLETED", "conclusion": "FAILURE", "checkRuns": {"totalCount": 3, "nodes": [{"name": "unit"}, {"name": "e2e"}]}}
    queued, merged = {"state": "OPEN", "isInMergeQueue": True}, {"state": "MERGED", "isInMergeQueue": False, "mergeCommit": {"oid": "b" * 40}}
    any_case("one question a round for three items, until the first is over", [answer(going, going, i2=queued), answer(going, green, i2=queued)],
             ["run:1", "run:2", "merge:7"], 0, ["run:2 SUCCESS", "left: run:1 merge:7", "4000 points left"], {"suite": 2, "pr": 2})
    any_case("a failed run names its jobs", [answer(red)], ["run:1"], 1, ["run:1 FAILURE; failing: unit, e2e and 1 more", "left: nothing"])
    any_case("two that end together are both said, the failure decides", [answer(green, red)], ["run:1", "run:2"], 1, ["run:1 SUCCESS", "run:2 FAILURE"])
    any_case("a cancelled run is no pass", [answer(dict(green, conclusion="CANCELLED"))], ["run:1"], 1, ["CANCELLED"])
    any_case("a merge says its commit", [answer(i0=merged)], ["merge:7"], 0, ["merge:7 MERGED as bbbbbbbbbbbb"], {"pr": 1})
    any_case("a closed one failed", [answer(i0={"state": "CLOSED"})], ["merge:7"], 1, ["CLOSED without a merge"])
    any_case("one the queue dropped ends the wait", [answer(i0=queued), answer(i0={"state": "OPEN", "isInMergeQueue": False})], ["merge:7"], 1, ["not in the merge queue"])
    empty = {"rc": 1, "err": "GraphQL: API rate limit already exceeded for user"}
    any_case("an empty limit is waited out, never read as an end", [empty, answer(green)], ["run:1"], 0, ["run:1 SUCCESS"])
    any_case("and named when the time is over", [empty], ["run:1"], 6, ["still open: run:1", "rate limit"], args=["--timeout-min", "0"])
    any_case("an item GitHub does not answer for is an error", [answer()], ["run:1"], 2, ["no answer from GitHub"])
    any_case("a run without a suite is an error", [answer(green)], ["run:1"], 2, ["no check suite"], suite=[{"out": {}}])
    any_case("--once reads once", [answer(going)], ["run:1"], 6, ["PENDING: run:1"], {"suite": 1, "pr": 1}, ["--once"])
    for items, args in ((["run:x"], []), (["7"], []), (["run:1"], ["--pr", "7"]), (["run:1"], ["--sha", SHA])):
        any_case("wrong words are refused before any request", [answer(green)], items, 2, ["error:"], args=args)


def main() -> int:
    many()
    green = [check("preflight"), check("test")]
    run_case("conflicting PR exits 3 with the instruction",
             {"pr": [pr([], mergeable="CONFLICTING", state="DIRTY")]}, [], 3, "Needs main merge at merge time")
    run_case("DIRTY merge state alone counts as a conflict",
             {"pr": [pr([], mergeable="UNKNOWN", state="DIRTY")]}, [], 3, "CONFLICTING")
    run_case("no run for the sha within the start window exits 4 with the merge state",
             {"pr": [pr([])], "runs": [{"out": []}]}, ["--start-min", "0"], 4, "mergeStateStatus=CLEAN")
    with tempfile.TemporaryDirectory() as d:  # the time from the first start to the last end is kept for later promises
        log = Path(d) / "steps.jsonl"
        os.environ["AGENT_STEP_TIMES"] = str(log)
        timed = [dict(check("unit"), startedAt="2026-11-12T10:00:00Z", completedAt="2026-11-12T10:03:00Z"),
                 dict(check("e2e"), startedAt="2026-11-12T10:01:00Z", completedAt="2026-11-12T10:08:00Z"),
                 dict(check("skipped", conclusion="SKIPPED"), startedAt="0001-01-01T00:00:00Z", completedAt="0001-01-01T00:00:00Z")]
        for args in ([], ["--once"]):
            run_case("green CI leaves its time", {"pr": [pr(timed)], "runs": [runs("completed")]}, args, 0, "3 checks")
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        if [(r["step"], r["seconds"]) for r in rows] != [("ci", 480)]:
            FAILS.append(f"CI's time was not kept once: {rows}")
        os.environ["AGENT_STEP_TIMES"] = "/dev/null/none"
        run_case("an unwritable log changes no verdict", {"pr": [pr(timed)], "runs": [runs("completed")]}, [], 0, "3 checks")
        del os.environ["AGENT_STEP_TIMES"]
    run_case("all green exits 0 with counts",
             {"pr": [pr(green)], "runs": [runs("completed")]}, [], 0, "2 checks (2 success)")
    run_case("one failure exits 1 and names it",
             {"pr": [pr([check("preflight"), check("test", conclusion="FAILURE")])],
              "runs": [runs("completed")]}, [], 1, "failing: ci / test")
    run_case("'no checks reported' is never done: waits, then passes once checks appear",
             {"pr": [pr([]), pr([]), pr(green)], "runs": [{"out": []}, {"out": []}, runs("completed")]},
             ["--start-min", "5"], 0, "PASSED")
    run_case("'no checks reported' with a run already started keeps waiting to its own timeout",
             {"pr": [pr([])], "runs": [runs("in_progress")]}, ["--timeout-min", "0.002"], 6, "TIMEOUT")
    run_case("gh 503 then success retries and passes",
             {"pr": [{"rc": 1, "err": "HTTP 503: Service Unavailable"}, pr(green)],
              "runs": [runs("completed")]}, [], 0, "transient error")
    run_case("a non-transient gh error exits 2 without retrying",
             {"pr": [{"rc": 1, "err": "HTTP 404: Not Found"}, pr(green)]}, [], 2, "404")
    def jobs(*pairs):
        return {"out": {"jobs": [{"name": n, "status": st, "conclusion": c} for n, st, c in pairs]}}
    run_case("a token denied the check rollup reads each run's jobs and passes when all succeeded",
             {"deny_rollup": True, "pr": [pr(None)], "runs": [runs("completed")],
              "runview": [jobs(("site", "completed", "success"), ("ios", "completed", "skipped"))]},
             [], 0, "2 checks (1 skipped, 1 success)")
    run_case("a token denied the check rollup still fails on a failed job and names it",
             {"deny_rollup": True, "pr": [pr(None)], "runs": [runs("completed")],
              "runview": [jobs(("site", "completed", "success"), ("deno", "completed", "failure"))]},
             [], 1, "failing: wf0 / deno")
    run_case("a token denied the check rollup still fails on a red commit status (a deploy preview)",
             {"deny_rollup": True, "pr": [pr(None)], "runs": [runs("completed")],
              "runview": [jobs(("site", "completed", "success"))],
              "status": [{"out": {"statuses": [{"context": "preview", "state": "failure"}]}}]},
             [], 1, "failing: preview")
    run_case("a token denied the check rollup and the statuses fails closed",
             {"deny_rollup": True, "pr": [pr(None)], "runs": [runs("completed")],
              "runview": [jobs(("site", "completed", "success"))],
              "status": [{"rc": 1, "err": "HTTP 403: Resource not accessible by personal access token"}]},
             [], 2, "403")
    run_case("a token denied the check rollup reads a run with no job yet as pending",
             {"deny_rollup": True, "pr": [pr(None)], "runs": [runs("queued")], "runview": [{"out": {"jobs": []}}]},
             ["--once"], 6, "")
    run_case("pending checks past the timeout exit 6",
             {"pr": [pr([check("test", status="IN_PROGRESS")])], "runs": [runs("in_progress")]},
             ["--timeout-min", "0.002"], 6, "1 pending")
    run_case("a cancelled run superseded by a passing rerun passes",
             {"pr": [pr([check("test", conclusion="CANCELLED", t="2026-11-12T09:00:00Z"),
                         check("test", t="2026-11-12T10:00:00Z")])], "runs": [runs("completed")]},
             [], 0, "1 checks (1 success)")
    old = dict(check("same", conclusion="FAILURE", wf="", t="2026-11-12T09:00:00Z"),
               checkSuite={"app": {"id": "external-red"}})
    new = dict(check("same", wf=""), checkSuite={"app": {"id": "external-green"}})
    run_case("same-name external apps keep their own required results",
             {"pr": [pr([old, new])], "runs": [{"out": []}]}, ["--once", "--require", "same"], 1, "failing: same")
    partial = pr([check("same")])
    partial["out"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["totalCount"] = 101
    run_case("an incomplete native check page cannot verify the head",
             {"pr": [partial]}, ["--once"], 2, "incomplete check rollup")
    queued = check("required-test", status="QUEUED", t="0001-01-01T00:00:00Z")
    for pair in ([queued, check("required-test")], [check("required-test"), queued]):
        run_case("an untimed queued attempt holds an older success in either order",
                 {"pr": [pr(pair)], "runs": [{"out": []}]}, ["--once", "--require", "required-test"], 6, "PENDING")
    running = check("required-test", status="IN_PROGRESS")
    for conclusion in ("SUCCESS", "FAILURE"):
        completed = check("required-test", conclusion=conclusion)
        for pair in ([running, completed], [completed, running]):
            run_case("tied pending and " + conclusion + " attempts keep the gate pending",
                     {"pr": [pr(pair)], "runs": [{"out": []}]}, ["--once", "--require", "required-test"], 6, "PENDING")
    run_case("an older running attempt cannot hold a completed rerun",
             {"pr": [pr([check("test"), check("test", status="IN_PROGRESS", t="2026-11-12T09:00:00Z")])],
              "runs": [runs("completed")]}, ["--once"], 0, "1 checks (1 success)")
    run_case("green on another commit cannot clear a failed current attempt",
             {"pr": [pr([check("test", conclusion="FAILURE", t="2026-11-12T09:00:00Z"),
                         dict(check("test"), headSha="b" * 40)])], "runs": [runs("completed")]},
             ["--once"], 1, "failing: ci / test")
    run_case("a required check not yet registered holds the wait",
             {"pr": [pr([check("meta")])], "runs": [runs("completed")]},
             ["--require", "preflight", "--timeout-min", "0.002"], 6, "required check not seen: preflight")
    run_case("a head that moved off --sha exits 5",
             {"pr": [pr(green, head="b" * 40)]}, ["--sha", SHA], 5, "HEAD MOVED")
    head = "91ae5c6c1e96" + "0" * 28
    run_case("an abbreviated --sha that prefixes the head passes and reads runs by the full sha",
             {"pr": [pr(green, head=head)], "runs": [runs("completed")]}, ["--sha", "91AE5C6C1"], 0,
             "PASSED 91ae5c6c1e96", want_run_sha=head)
    run_case("an abbreviated --sha that does not prefix the head exits 5",
             {"pr": [pr(green, head=head)]}, ["--sha", "91ae5c6c2"], 5, "HEAD MOVED")
    run_case("a non-hex --sha is a usage error before any gh call",
             {}, ["--sha", "main"], 2, "7-40 hex characters")
    run_case("a --sha shorter than 7 characters is a usage error",
             {}, ["--sha", "91ae5c"], 2, "7-40 hex characters")
    # --once: one read, no wait. The stub's second response would differ, so a second poll shows.
    run_case("--once all green exits 0 on a single read",
             {"pr": [pr(green), pr([check("test", conclusion="FAILURE")])], "runs": [runs("completed")]},
             ["--once"], 0, "PASSED")
    run_case('a skipped job beside green ones is named as not run',
             {'pr': [pr([*green, check('mobile tests', conclusion='SKIPPED')])], 'runs': [runs('completed')]}, ['--once'], 0, 'skipped, so NOT run: ')
    metadata = [check('PR metadata'), check('preflight', conclusion='SKIPPED'), check('tests', conclusion='SKIPPED')]
    run_case('draft metadata success with skipped validation is not CI proof',
             {'pr': [pr(metadata)], 'runs': [runs('completed')]}, ['--once'], 6, 'executed validation')
    run_case('wait mode also rejects metadata-only proof',
             {'pr': [pr(metadata)], 'runs': [runs('completed')]}, ['--timeout-min', '0'], 6, 'executed validation')
    run_case('requiring a metadata job cannot turn skipped validation into proof',
             {'pr': [pr(metadata)], 'runs': [runs('completed')]},
             ['--once', '--require', 'PR metadata'], 6, 'executed validation')
    for conclusion in ('SKIPPED', 'NEUTRAL'):
        run_case('explicit required check must execute: '+conclusion,
                 {'pr': [pr([check('preflight', conclusion=conclusion), check('other tests')])],
                  'runs': [runs('completed')]}, ['--once', '--require', 'preflight'], 6, 'preflight')
    for name in ('PR metadata', 'Validate PR body', 'Pull request title check'):
        run_case('known metadata boundary: '+name,
                 {'pr': [pr([check(name)])], 'runs': [runs('completed')]}, ['--once'], 6, 'executed validation')
    run_case('metadata integration tests remain real executed checks',
             {'pr': [pr([check('metadata integration tests')])], 'runs': [runs('completed')]}, ['--once'], 0, 'PASSED')
    run_case('generic metadata workflow validation is not code execution proof',
             {'pr': [pr([check('validate', wf='PR metadata')])], 'runs': [runs('completed')]},
             ['--once'], 6, 'executed validation')
    run_case('only neutral or skipped checks do not prove execution',
             {'pr': [pr([check('tests', conclusion='NEUTRAL'), check('ios', conclusion='SKIPPED')])],
              'runs': [runs('completed')]}, ['--once'], 6, 'executed validation')
    run_case('terminal failed validation exits before waiting for successful proof',
             {'pr': [pr([check('tests', conclusion='FAILURE')])], 'runs': [runs('completed')]},
             ['--timeout-min', '0'], 1, 'FAILED')
    run_case('successful required validation permits nonapplicable skips',
             {'pr': [pr([check('preflight'), check('ios', conclusion='SKIPPED')])],
              'runs': [runs('completed')]}, ['--once', '--require', 'ci / preflight'], 0, 'PASSED')
    run_case("--once a failed check exits 1 and names it, even with another still running",
             {"pr": [pr([check("preflight", status="IN_PROGRESS"), check("test", conclusion="FAILURE")])],
              "runs": [runs("in_progress")]}, ["--once"], 1, "failing: ci / test")
    run_case("--once a cancelled check exits 1",
             {"pr": [pr([check("test", conclusion="CANCELLED")])], "runs": [runs("completed")]},
             ["--once"], 1, "failing: ci / test")
    run_case("--once a pending check exits 6 without waiting",
             {"pr": [pr([check("test", status="IN_PROGRESS")]), pr(green)], "runs": [runs("in_progress")]},
             ["--once"], 6, "PENDING")
    run_case("--once a run started but no check reported yet exits 6",
             {"pr": [pr([])], "runs": [runs("in_progress")]}, ["--once"], 6, "PENDING")
    run_case("--once a missing required check exits 6",
             {"pr": [pr([check("meta")])], "runs": [runs("completed")]},
             ["--once", "--require", "preflight"], 6, "required check not seen: preflight")
    run_case("--once no run for the sha exits 4 at once",
             {"pr": [pr([])], "runs": [{"out": []}]}, ["--once"], 4, "NO RUN")
    # A repo with no workflow at the head has no CI: exit 7 at once, in --once and in a wait, so the
    # ship gate takes the local gate list instead of blocking forever (the fix for a no-CI app repo whose
    # every head recorded BLOCKED "no CI").
    run_case("--once a head with no workflows directory exits 7",
             {"pr": [pr([])], "runs": [{"out": []}], "workflows": [{"rc": 1, "err": "gh: Not Found (HTTP 404)"}]},
             ["--once"], 7, "NO WORKFLOWS")
    run_case("a wait on a head whose workflows directory holds no yml exits 7 without waiting",
             {"pr": [pr([])], "runs": [{"out": []}], "workflows": [{"out": [{"name": "README.md", "type": "file"}]}]},
             ["--start-min", "10"], 7, "NO WORKFLOWS")
    run_case("--once a failed workflow lookup fails closed, never no-CI",
             {"pr": [pr([])], "runs": [{"out": []}], "workflows": [{"rc": 1, "err": "HTTP 403: Forbidden"}]},
             ["--once"], 2, "403")
    run_case("--once a head with no workflow but a red external status still fails",
             {"pr": [pr([{"__typename": "StatusContext", "context": "preview", "state": "FAILURE"}])],
              "runs": [{"out": []}], "workflows": [{"rc": 1, "err": "HTTP 404"}]}, ["--once"], 1, "FAILED")
    run_case("--once a head that moved off --sha exits 5",
             {"pr": [pr(green, head="b" * 40)]}, ["--once", "--sha", SHA], 5, "HEAD MOVED")
    run_case("--once a conflicting PR exits 3",
             {"pr": [pr(green, mergeable="CONFLICTING", state="DIRTY")]}, ["--once"], 3, "CONFLICTING")
    run_case("--once a gh failure exits 2",
             {"pr": [{"rc": 1, "err": "HTTP 404: Not Found"}]}, ["--once"], 2, "404")
    for f in FAILS:
        print("FAIL", f)
    print(f"pr-ci-wait: {CASES - len(FAILS)}/{CASES} cases pass")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
