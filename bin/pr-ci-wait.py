#!/usr/bin/env python3
"""Wait on a pull request's CI for one head commit, and say why when it cannot finish.

The one way to wait on PR CI after a push (references/git-pr-deploy.md § After a push, and after
merging the base in). It refuses the two quiet states an ad-hoc loop reads as done:

  * a PR that conflicts with its base: GitHub starts no pull_request run, so "no checks reported"
    lasts forever. Exit 3 at once with a merge-time note.
  * no workflow run for the head sha yet: "no checks" is never done. Exit 4 after --start-min.

A repository whose head commit defines no GitHub Actions workflow (no `.github/workflows/*.yml` or
`*.yaml`) and reports no check has no CI to wait on: exit 7 at once, so `hooks/intent-ledger.sh gate
PASS` takes the local gate list recorded for that head in place of CI rather than blocking forever.

--once reads the PR and its checks a single time and exits with the same codes, 6 meaning a check is
still pending: the CI-green leg of `hooks/intent-ledger.sh gate PASS`.

Checks are judged by the newest entry per check identity (latest_checks in
bin/ci_checks.py, imported, not copied), so a cancelled run superseded by a rerun never
fails the wait. Standard library only; needs gh.

--any run:<id> merge:<pr> ... waits for the first of many workflow runs and merges with ONE GraphQL question for
all of them (cost 1 point, from GitHub's GraphQL limit). `gh run watch` asks for every job again on each round: 171
requests a round on one deploy run, every 3 seconds by default, from the 5,000 an hour that all agents of one
account share (25 Dec 2026: nine watchers emptied it twice).

GitHub permits skipped/neutral checks for branch rules. This waiter also proves execution:
known PR-description checks alone never pass, and --require checks must finish SUCCESS.
The default recognizes only explicit metadata names; use qualified required job names for
authoritative scope. An arbitrary successful name does not prove the project's whole gate list ran.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_CONFLICT, EXIT_NO_RUN, EXIT_HEAD_MOVED, EXIT_TIMEOUT = 0, 1, 2, 3, 4, 5, 6
EXIT_NO_WORKFLOWS = 7  # the head defines no workflow and reports no check: there is no CI to wait on
EXIT_PENDING = EXIT_TIMEOUT  # --once: a check is still running, the same state a wait times out in
TRANSIENT_RE = re.compile(r"HTTP 5\d\d|\b50[0234]\b|Bad Gateway|Service Unavailable|Gateway Time-?out|"
                          r"timed out|connection reset|EOF", re.I)
GH_ATTEMPTS = 4
SHA_RE = re.compile(r"[0-9a-f]{7,40}")
# A token without checks read access (a fine-grained PAT) gets this on the PR's statusCheckRollup while
# the Actions API stays readable: the checks are then read from each run's jobs.
ROLLUP_DENIED_RE = re.compile(r"Resource not accessible by (personal access token|integration)")

from ci_checks import latest_checks, metadata_only, workflow_name, PASSED_CONCLUSIONS
from pr_status import HEAD_CHECK_FIELDS, head_check_rollup


class GhError(Exception):
    pass


def gh_json(args: list):
    """Run gh and parse its JSON stdout; retry a transient 5xx or network error up to GH_ATTEMPTS times."""
    delay = float(os.environ.get("PR_CI_WAIT_RETRY_SEC", "5"))
    err = ""
    for attempt in range(1, GH_ATTEMPTS + 1):
        p = subprocess.run(["gh", *args], capture_output=True, text=True)
        if p.returncode == 0:
            try:
                return json.loads(p.stdout or "null")
            except json.JSONDecodeError as e:
                raise GhError(f"gh {' '.join(args[:2])} printed non-JSON: {e}")
        err = (p.stderr or p.stdout).strip()
        if not TRANSIENT_RE.search(err) or attempt == GH_ATTEMPTS:
            break
        print(f"gh {' '.join(args[:2])} transient error (attempt {attempt}/{GH_ATTEMPTS}): {err[:160]}",
              file=sys.stderr)
        time.sleep(delay * attempt)
    raise GhError(f"gh {' '.join(args[:2])} failed: {err[:300]}")


def read_pr(repo: str, pr: int) -> dict:
    owner, name = repo.split("/", 1)
    query = """query HeadChecks($owner:String!, $name:String!, $number:Int!) {
      repository(owner:$owner, name:$name){pullRequest(number:$number){
        mergeable mergeStateStatus headRefOid %s}}}""" % HEAD_CHECK_FIELDS
    try:
        result = gh_json(["api", "graphql", "-f", "query=" + query, "-f", "owner=" + owner,
                          "-f", "name=" + name, "-F", "number=" + str(pr)]) or {}
        found = ((result.get("data") or {}).get("repository") or {}).get("pullRequest") or {}
        observed = head_check_rollup(found)
        if result.get("errors") or observed is None:
            raise GhError("incomplete check rollup for the requested PR head")
        return {**found, "statusCheckRollup": observed[1]}
    except GhError as e:
        if not ROLLUP_DENIED_RE.search(str(e)):
            raise
    found = gh_json(["pr", "view", str(pr), "--repo", repo,
                     "--json", "mergeable,mergeStateStatus,headRefOid"]) or {}
    return {**found, "checksFromJobs": True}


def job_checks(repo: str, runs: list) -> list:
    """Each job of each run as a CheckRun: the checks GitHub shows, read through the Actions API.
    A run with no job listed yet stands as one pending check, so it is never read as done."""
    checks = []
    for r in runs:
        view = gh_json(["run", "view", str(r.get("databaseId")), "--repo", repo, "--json", "jobs"]) or {}
        jobs = view.get("jobs") or []
        if not jobs and str(r.get("status") or "").lower() != "completed":
            jobs = [{"name": r.get("name") or "a run", "status": r.get("status") or "queued"}]
        for j in jobs:
            checks.append({"__typename": "CheckRun", "name": j.get("name") or "a job",
                           "workflowName": r.get("workflowName") or "", "event": r.get("event") or "",
                           "status": str(j.get("status") or "").upper(),
                           "conclusion": str(j.get("conclusion") or "").upper(),
                           "completedAt": j.get("completedAt") or "", "startedAt": j.get("startedAt") or ""})
    return checks


def status_checks(repo: str, sha: str) -> list:
    """The commit's statuses (deploy previews and other non-Actions checks) as StatusContexts. The rollup
    carries these; the jobs fallback must too, or a red external status would read as green. A denial here
    is a GhError, so the gate fails closed rather than passing without them."""
    found = gh_json(["api", f"repos/{repo}/commits/{sha}/status"]) or {}
    return [{"__typename": "StatusContext", "context": s.get("context") or "a status",
             "state": str(s.get("state") or "pending").upper()} for s in found.get("statuses") or []]


def read_runs(repo: str, sha: str) -> list:
    return gh_json(["run", "list", "--repo", repo, "--commit", sha, "--limit", "100",
                    "--json", "databaseId,status,conclusion,workflowName,name,event"]) or []


def workflow_count(repo: str, sha: str) -> int:
    """The workflow files (.yml/.yaml under .github/workflows) the commit defines. A 404 means none; any
    other failure is a GhError, so the caller fails closed rather than reading a fetch error as no CI."""
    try:
        found = gh_json(["api", f"repos/{repo}/contents/.github/workflows?ref={sha}"])
    except GhError as e:
        if re.search(r"HTTP 404|Not Found", str(e)):
            return 0
        raise
    if not isinstance(found, list):
        return 0
    return sum(1 for f in found if str(f.get("type") or "file") == "file"
               and str(f.get("name") or "").endswith((".yml", ".yaml")))


def conflicted(pr: dict) -> bool:
    return pr.get("mergeable") == "CONFLICTING" or pr.get("mergeStateStatus") == "DIRTY"


def merge_state(pr: dict) -> str:
    return f"mergeable={pr.get('mergeable') or 'UNKNOWN'} mergeStateStatus={pr.get('mergeStateStatus') or 'UNKNOWN'}"


def check_state(c: dict) -> str:
    """SUCCESS, SKIPPED, NEUTRAL, PENDING or a failing conclusion, for a CheckRun or a StatusContext."""
    if "state" in c and "status" not in c:
        state = str(c.get("state") or "PENDING").upper()
        return "PENDING" if state in ("PENDING", "EXPECTED") else state
    if str(c.get("status") or "").upper() != "COMPLETED":
        return "PENDING"
    return str(c.get("conclusion") or "PENDING").upper()


def check_name(c: dict) -> str:
    wf = workflow_name(c)
    name = c.get("name") or c.get("context") or "a check"
    return f"{wf} / {name}" if wf else name


def latest_runs(runs: list) -> list:
    """The newest run per workflow: a rerun or a superseding push replaces the older run."""
    newest: dict = {}
    for r in runs:
        key = (r.get("workflowName") or r.get("name") or "", r.get("event") or "")
        if key not in newest or int(r.get("databaseId") or 0) > int(newest[key].get("databaseId") or 0):
            newest[key] = r
    return list(newest.values())


def summary(sha: str, checks: list) -> str:
    counts: dict = {}
    for c in checks:
        s = check_state(c)
        counts[s] = counts.get(s, 0) + 1
    parts = ", ".join(f"{n} {s.lower()}" for s, n in sorted(counts.items()))
    failing = [check_name(c) for c in checks if check_state(c) not in PASSED_CONCLUSIONS | {"PENDING"}]
    line = f"{sha[:12]}: {len(checks)} checks ({parts or 'none'})"
    if failing:
        line += "; failing: " + ", ".join(sorted(failing))
    executed = sorted(check_name(c) for c in checks if check_state(c) == 'SUCCESS' and not metadata_only(c))
    if executed:
        line += '; executed: ' + ', '.join(executed)
    return line


ITEM_RE = re.compile(r"(run|merge):([1-9][0-9]*)")
FAILED_JOBS = ("checkRuns(first:15,filterBy:{checkType:LATEST,conclusions:"
               "[FAILURE,TIMED_OUT,CANCELLED,STARTUP_FAILURE,ACTION_REQUIRED]}){totalCount nodes{name}}")
LIMIT_RE = re.compile(r"rate limit", re.I)


def any_question(repo: str, suites: dict, items: list) -> str:
    """One GraphQL document for every item: a run by its check suite, a merge by its pull request."""
    owner, name = repo.split("/", 1)
    runs = [f'i{n}:node(id:{json.dumps(suites[item])}){{... on CheckSuite{{status conclusion {FAILED_JOBS}}}}}'
            for n, item in enumerate(items) if item in suites]
    merges = [f"i{n}:pullRequest(number:{item.split(':')[1]}){{state mergedAt isInMergeQueue mergeCommit{{oid}}}}"
              for n, item in enumerate(items) if item not in suites]
    asked = f"repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{{' '.join(merges)}}}" if merges else ""
    return "{rateLimit{cost remaining resetAt} " + " ".join(runs) + " " + asked + "}"


def any_verdict(item: str, found: dict):
    """(exit code, line) once this item is over, None while it is not."""
    if item.startswith("run:"):
        if str(found.get("status") or "").upper() != "COMPLETED":
            return None
        result, jobs = str(found.get("conclusion") or "UNKNOWN").upper(), found.get("checkRuns") or {}
        names = [n.get("name") or "a job" for n in jobs.get("nodes") or []]
        more = int(jobs.get("totalCount") or 0) - len(names)
        said = f"; failing: {', '.join(names)}{f' and {more} more' if more > 0 else ''}" if names else ""
        return (EXIT_OK if result in PASSED_CONCLUSIONS else EXIT_FAILED), f"{item} {result}{said}"
    state = str(found.get("state") or "").upper()
    if state == "MERGED":
        return EXIT_OK, f"{item} MERGED as {str((found.get('mergeCommit') or {}).get('oid') or '?')[:12]}"
    if state == "CLOSED":
        return EXIT_FAILED, f"{item} CLOSED without a merge"
    return None if found.get("isInMergeQueue") else (EXIT_FAILED, f"{item} OPEN and not in the merge queue")


def wait_any(args: argparse.Namespace) -> int:
    """Until the first item is over: its line, then what is left to wait for. A read that fails says nothing about an item."""
    items = list(dict.fromkeys(args.any))
    deadline = time.monotonic() + args.timeout_min * 60
    suites = {}
    for item in items:
        if item.startswith("run:"):  # one read per run at the start: its suite answers every later question
            run = gh_json(["api", f"repos/{args.repo}/actions/runs/{item.split(':')[1]}"]) or {}
            if not run.get("check_suite_node_id"):
                raise GhError(f"{item}: GitHub names no check suite for it")
            suites[item] = run["check_suite_node_id"]
    question, unread, limit = any_question(args.repo, suites, items), "", {}
    while True:
        try:
            reply = gh_json(["api", "graphql", "-f", "query=" + question]) or {}
            data = reply.get("data") or {}
            limit, unread = data.get("rateLimit") or limit, ""
            over = []
            for n, item in enumerate(items):
                found = (data if item in suites else data.get("repository") or {}).get(f"i{n}")
                if not found:
                    raise GhError(f"{item}: no answer from GitHub ({str(reply.get('errors') or 'nothing found')[:200]})")
                verdict = any_verdict(item, found)
                if verdict:
                    over.append((item, *verdict))
        except GhError as e:
            if not LIMIT_RE.search(str(e)):
                raise
            unread, over = str(e)[:200], []  # the limit is empty until its next hour: keep waiting, never read it as an end
        if over:
            for _, _, line in over:
                print(line)
            done = {item for item, _, _ in over}
            print("left: " + (" ".join(i for i in items if i not in done) or "nothing"))
            print(f"GraphQL limit: {limit.get('remaining', '?')} points left, this question costs {limit.get('cost', '?')}")
            return max(code for _, code, _ in over)
        if args.once or time.monotonic() >= deadline:
            print(("PENDING: " if args.once else f"TIMEOUT after {args.timeout_min:g} min, still open: ") + " ".join(items)
                  + (f"; last read failed: {unread}" if unread else ""))
            return EXIT_TIMEOUT
        time.sleep(args.poll_sec)


def parse_args(argv: list) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="pr-ci-wait.py",
        description="Wait until every CI check on a PR's head commit is terminal. Exit codes: "
                    "0 every check is acceptable and validation executed; 1 a check failed or was cancelled; "
                    "2 bad arguments or a gh failure after retries; 3 the PR conflicts with its base "
                    "(defer base integration until final merge prep); 4 no workflow run for the head sha within --start-min; "
                    "5 the PR head moved off --sha; 6 --timeout-min reached with checks still pending "
                    "(with --once: a check still pending); 7 the head defines no workflow and reports no "
                    "check, so there is no CI (the local gate list stands in).")
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--pr", type=int, help="pull request number")
    ap.add_argument("--any", nargs="+", metavar="ITEM", default=[],
                    help="run:<workflow run id> or merge:<pull request in the merge queue>, as many as you wait for: ends when "
                         "the first is over (0 passed or merged, 1 failed, closed or out of the queue) and names what is left")
    ap.add_argument("--sha", help="head commit to wait on, full or abbreviated (7-40 hex characters); "
                                  "default: the PR's current head")
    ap.add_argument("--require", action="append", default=[], metavar="CHECK",
                    help="a check that must finish SUCCESS on this head (repeatable, name or workflow / name); "
                         "skipped and neutral required checks never prove execution")
    ap.add_argument("--timeout-min", type=float, default=50.0,
                    help="overall wait, default 50 (keep it 5+ minutes under the background tool's cap)")
    ap.add_argument("--start-min", type=float, default=10.0,
                    help="how long to wait for the first workflow run for the sha, default 10")
    ap.add_argument("--poll-sec", type=float, help="seconds between polls, default 30, with --any 90")
    ap.add_argument("--once", action="store_true",
                    help="read the PR and its checks once and exit, without waiting; a failed check exits 1 "
                         "even while others still run, and a pass needs no second poll")
    args = ap.parse_args(argv)
    if "/" not in args.repo:
        ap.error("--repo must be owner/name")
    if bool(args.any) == bool(args.pr):
        ap.error("name either --pr <n> or --any <item> ...")
    if args.any and (args.sha or args.require):
        ap.error("--sha and --require belong to --pr")
    for item in args.any:
        if not ITEM_RE.fullmatch(item):
            ap.error(f"--any takes run:<id> or merge:<pr>, got {item!r}")
    if args.poll_sec is None:
        args.poll_sec = 90.0 if args.any else 30.0
    if args.sha is not None:
        args.sha = args.sha.strip().lower()
        if not SHA_RE.fullmatch(args.sha):
            ap.error(f"--sha must be a commit id of 7-40 hex characters, got {args.sha!r}")
    return args


def note_ci_time(sha: str, checks: list) -> None:
    """How long this head's checks took, from the first start to the last end, for the times we promise (bin/finish_time.py)."""
    try:
        from datetime import datetime
        import finish_time
        at = lambda field: [datetime.fromisoformat(c[field].replace("Z", "+00:00")).timestamp() for c in checks
                            if (c.get(field) or "0001").split("-")[0] != "0001"]
        starts, ends = at("startedAt"), at("completedAt")
        if starts and ends:
            finish_time.note_step("ci", sha, max(ends) - min(starts))
    except Exception:  # noqa: BLE001 - a missing time never changes a verdict on CI
        pass


def read_once_verdict(sha: str, checks: list, missing: list, pending: bool) -> int:
    """--once: a failed check wins over a pending one, so the gate names what to fix first."""
    if any(check_state(c) not in PASSED_CONCLUSIONS | {"PENDING"} for c in checks):
        print("FAILED " + summary(sha, checks))
        return EXIT_FAILED
    if pending or missing:
        print("PENDING " + summary(sha, checks)
              + (f"; required check not seen: {', '.join(missing)}" if missing else ""))
        return EXIT_PENDING
    unrun = sorted(check_name(c) for c in checks if check_state(c) == "SKIPPED" and not metadata_only(c))
    print("PASSED " + summary(sha, checks) + (f"; skipped, so NOT run: {', '.join(unrun)}" if unrun else ""))
    note_ci_time(sha, checks)
    return EXIT_OK


def missing_validation(checks: list, required: list) -> list:
    """Explicit required jobs are authoritative; otherwise reject known metadata-only green reports."""
    successful = [c for c in checks if check_state(c) == 'SUCCESS']
    missing = [name for name in required if not any(
        name in (check_name(c), c.get('name') or c.get('context')) for c in successful)]
    if not any(not metadata_only(c) for c in successful):
        missing.append('executed validation (only known PR metadata, skipped or neutral checks were reported)')
    return missing


def same_commit(sha: str, head: str) -> bool:
    """True when --sha (full, or an abbreviated prefix) names the PR head commit."""
    return head.lower().startswith(sha)


def wait(args: argparse.Namespace) -> int:
    start = time.monotonic()
    deadline = start + args.timeout_min * 60
    start_deadline = start + args.start_min * 60
    sha = args.sha
    clean_polls = 0
    workflows = None  # read once, the first time the head shows no run and no check
    while True:
        pr = read_pr(args.repo, args.pr)
        head = pr.get("headRefOid") or ""
        if conflicted(pr):
            print(f"CONFLICTING: PR #{args.pr} {merge_state(pr)}; GitHub starts no pull_request run on a "
                  f"conflicting PR. It joins main on his word: without one, hand it back as ready, joins on your word; with one, merge the base once, push and rerun required gates.")
            return EXIT_CONFLICT
        if not sha:
            sha = head
            if not sha:
                print(f"PR #{args.pr} reported no head commit", file=sys.stderr)
                return EXIT_USAGE
        if head and not same_commit(sha, head):
            print(f"HEAD MOVED: PR #{args.pr} head is {head[:12]}, not {sha[:12]}; wait on the new head.")
            return EXIT_HEAD_MOVED
        if len(sha) < 40:
            if not head:
                print(f"PR #{args.pr} reported no head commit to expand --sha {sha} against", file=sys.stderr)
                return EXIT_USAGE
            sha = head  # every read below needs the full id: gh run list --commit matches no prefix
        runs = latest_runs(read_runs(args.repo, sha))
        checks = latest_checks(job_checks(args.repo, runs) + status_checks(args.repo, sha)
                               if pr.get("checksFromJobs") else pr.get("statusCheckRollup") or [], sha)
        now = time.monotonic()
        missing: list = []
        if not runs and not checks:
            if workflows is None:
                workflows = workflow_count(args.repo, sha)
            if workflows == 0:
                print(f"NO WORKFLOWS: {args.repo} defines no GitHub Actions workflow at {sha[:12]} and reports "
                      f"no check, so no CI runs. The local gate list recorded for this head stands in "
                      f"(hooks/intent-ledger.sh note gatelist).")
                return EXIT_NO_WORKFLOWS
            if args.once or now >= start_deadline:
                waited = "" if args.once else f" after {args.start_min:g} min"
                print(f"NO RUN: no workflow run for {sha[:12]}{waited}; "
                      f"PR #{args.pr} {merge_state(pr)}. Read the merge state and the workflow triggers "
                      f"before any rerun or empty commit.")
                return EXIT_NO_RUN
        else:
            missing = missing_validation(checks, args.require)
            pending_runs = [r for r in runs if str(r.get("status") or "").lower() != "completed"]
            pending = [c for c in checks if check_state(c) == "PENDING"]
            if args.once:
                return read_once_verdict(sha, checks, missing, bool(pending_runs or pending or not checks))
            if checks and not pending_runs and not pending:
                failing = [c for c in checks if check_state(c) not in PASSED_CONCLUSIONS]
                if failing:
                    print("FAILED " + summary(sha, checks))
                    return EXIT_FAILED
                if not missing:
                    clean_polls += 1
                    # One more poll before passing: a workflow that registers late must not be missed.
                    if clean_polls >= 2:
                        print("PASSED " + summary(sha, checks))
                        note_ci_time(sha, checks)
                        return EXIT_OK
                else:
                    clean_polls = 0
            else:
                clean_polls = 0
        if now >= deadline:
            print(f"TIMEOUT after {args.timeout_min:g} min: " + summary(sha or "?", checks)
                  + (f"; required check not seen: {', '.join(missing)}" if missing else ""))
            return EXIT_TIMEOUT
        time.sleep(args.poll_sec)


def main(argv: list) -> int:
    args = parse_args(argv)
    try:
        return wait_any(args) if args.any else wait(args)
    except GhError as e:
        print(str(e), file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
