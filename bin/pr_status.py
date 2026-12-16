#!/usr/bin/env python3
"""Complete repository PR inventory through the resolved GitHub CLI route. Read-only."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
import selectors
import time
from pathlib import Path
import re
import subprocess
import sys

FIELDS = """number title url state isDraft updatedAt mergedAt headRefOid
author { login } mergeable mergeStateStatus reviewDecision
autoMergeRequest { enabledAt }
commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }"""
QUERY = """query($search: String!, $endCursor: String) {
  search(query: $search, type: ISSUE, first: 100, after: $endCursor) {
    issueCount nodes { ... on PullRequest { %s } }
    pageInfo { hasNextPage endCursor }
  }
}""" % FIELDS


def gh_json(cli, root, *args, env=None):
    result = subprocess.run([cli, *args], cwd=root, env=env, text=True, capture_output=True, timeout=120)
    if result.returncode:
        # Avoid printing provider responses or credential-bearing CLI stderr.
        raise RuntimeError(f"GitHub read failed ({result.returncode}); check the resolved connector route")
    data = json.loads(result.stdout)
    if isinstance(data, dict) and data.get("errors"):
        raise RuntimeError("GitHub returned GraphQL errors; inventory is incomplete")
    return data


def search(cli, root, query, env=None):
    pages = gh_json(cli, root, "api", "graphql", "--paginate", "--slurp",
                    "-f", "query=" + QUERY, "-f", "search=" + query, env=env)
    rows, expected = {}, None
    for page in pages:
        if page.get("errors"):
            raise RuntimeError("GitHub returned GraphQL errors; inventory is incomplete")
        found = page["data"]["search"]
        expected = found["issueCount"] if expected is None else expected
        for pr in found["nodes"]:
            rows[pr["number"]] = pr
    if expected is None or len(rows) != expected:
        raise RuntimeError(f"Incomplete PR inventory: fetched {len(rows)} of {expected}; narrow the repo/date query")
    return list(rows.values())


FAILURES = {'FAILURE', 'ERROR', 'TIMED_OUT', 'ACTION_REQUIRED', 'STARTUP_FAILURE', 'CANCELLED', 'STALE'}
BASE_NOTE = 'needs main merge at merge time'
BASE_ERROR = re.compile(r'(?:error:\s*)?(?:origin/)?main is not an ancestor(?: of (?:HEAD|the PR head|this (?:branch|commit)|[0-9a-f]{7,40}))?[.!]?', re.I)


def failed_checks(pr):
    return [c for c in pr.get('statusCheckRollup') or []
            if (c.get('conclusion') or c.get('state') or '').upper() in FAILURES]


def select_work(check):
    return (check.get('name') or '').casefold() == 'select work'


def base_diagnostic(check):
    annotations = check.get('annotations') or {}
    nodes = annotations.get('nodes') or []
    errors = [a.get('message') or '' for a in nodes if a.get('annotationLevel') == 'FAILURE']
    return (select_work(check) and annotations.get('totalCount') == len(nodes) and
            any(BASE_ERROR.fullmatch(m.strip()) for m in errors) and
            all(BASE_ERROR.fullmatch(m.strip()) or re.fullmatch(r'Process completed with exit code 1\.?',m.strip())
                for m in errors))


def job_base_diagnostic(cli, root, repo, check, deadline, env):
    """Read at most 128 KiB of one failed GitHub Actions job, sharing the diagnostic deadline."""
    link = re.fullmatch(r'https://github\.com/' + re.escape(repo) + r'/actions/runs/\d+/job/(\d+)',
                        check.get('detailsUrl') or '')
    annotations = check.get('annotations') or {}
    notes = annotations.get('nodes') or []
    if (not link or not select_work(check) or time.monotonic() >= deadline or
            annotations.get('totalCount') != len(notes) or any(
                a.get('annotationLevel')=='FAILURE' and not re.fullmatch(r'Process completed with exit code 1\.?',
                a.get('message') or '') for a in notes)):
        return False
    buf = bytearray()
    with subprocess.Popen([cli,'api',f'repos/{repo}/actions/jobs/{link[1]}/logs'],cwd=str(root),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as proc:
        try:
            with selectors.DefaultSelector() as poll:
                poll.register(proc.stdout, selectors.EVENT_READ)
                while len(buf) <= 131072:
                    left = deadline-time.monotonic()
                    if left <= 0 or not poll.select(left):
                        return False
                    data = os.read(proc.stdout.fileno(),8192)
                    if not data:
                        break
                    buf.extend(data)
            if len(buf)>131072 or proc.wait(timeout=max(.01,deadline-time.monotonic())):
                return False
        finally:
            if proc.poll() is None:
                proc.kill()
    messages = []
    for line in buf.decode('utf-8',errors='replace').splitlines():
        line = re.sub(r'^\d{4}-\d\d-\d\dT[\d:.]+Z\s+', '', line).strip()
        if line.startswith('##[error]'):
            messages.append(line[len('##[error]'):].strip())
        elif BASE_ERROR.fullmatch(line):
            messages.append(line)
        elif re.match(r'(?:fatal:|error:|permission denied|authentication failed|traceback )',line,re.I):
            return False
    return (any(BASE_ERROR.fullmatch(m) for m in messages) and
            all(BASE_ERROR.fullmatch(m) or re.fullmatch(r'Process completed with exit code 1\.?',m) for m in messages))


def observe_base_failures(cli, root, prs, timeout, *, repo, env):
    """One bounded read of failed heads. Retain only a verified diagnosis, never job logs."""
    if timeout < .5:
        return
    deadline = time.monotonic() + min(3,timeout)
    refs = []
    for pr in prs:
        failed = failed_checks(pr)
        if not (any(select_work(c) for c in failed) or ('statusCheckRollup' not in pr and ci_state(pr)=='fail')):
            continue
        link = re.fullmatch(r'https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)', pr.get('url') or '')
        if (link and (link[1]+'/'+link[2]).casefold() == repo.casefold() and link[3] == str(pr.get('number'))
                and re.fullmatch('[0-9a-f]{40}',pr.get('headRefOid') or '')):
            refs.append((pr,link.groups()))
    if not refs:
        return
    fields = """headRefOid commits(last:1){nodes{commit{oid statusCheckRollup{state contexts(first:40){
      totalCount nodes{... on CheckRun{name conclusion detailsUrl annotations(first:5){totalCount nodes{annotationLevel message}}}
      ... on StatusContext{context state}}}}}}}"""
    parts = ['r%d:repository(owner:%s,name:%s){p:pullRequest(number:%d){%s}}' %
             (i,json.dumps(owner),json.dumps(name),int(number),fields)
             for i,(_, (owner,name,number)) in enumerate(refs)]
    try:
        out = subprocess.run([cli,'api','graphql','-f','query={'+' '.join(parts)+'}'],cwd=str(root),
                             capture_output=True,text=True,env=env,timeout=max(.01,deadline-time.monotonic()))
        reply = json.loads(out.stdout) if out.returncode == 0 else {}
        if reply.get('errors'):
            return
        for i,(pr,(owner,name,_)) in enumerate(refs):
            fact = ((reply.get('data') or {}).get('r'+str(i)) or {}).get('p') or {}
            nodes = (fact.get('commits') or {}).get('nodes') or []
            commit = nodes[-1]['commit'] if nodes else {}
            rollup = commit.get('statusCheckRollup') or {}
            contexts = rollup.get('contexts') or {}
            checks = contexts.get('nodes') or []
            if (not fact.get('headRefOid') == commit.get('oid') == pr['headRefOid'] or
                    contexts.get('totalCount') != len(checks) or rollup.get('state') not in ('FAILURE','ERROR')):
                continue
            failed = failed_checks({'statusCheckRollup': checks})
            if (failed and all(select_work(c) for c in failed) and
                    all(re.fullmatch(r'https://github\.com/'+re.escape(repo)+r'/actions/runs/\d+/job/\d+',c.get('detailsUrl') or '',re.I)
                        and (base_diagnostic(c) or job_base_diagnostic(cli,root,repo,c,deadline,env)) for c in failed)):
                ids = {c.get('detailsUrl') for c in failed}
                if None in ids or '' in ids:
                    continue
                observed = failed_checks(pr)
                if 'statusCheckRollup' in pr and (not all(select_work(c) for c in observed) or
                        {c.get('detailsUrl') for c in observed} != ids):
                    continue
                pr['baseFailureChecks'] = sorted(ids)
    except (OSError,ValueError,KeyError,TypeError,subprocess.TimeoutExpired):
        return


def matches_repo(pr, repo):
    return (isinstance(pr,dict) and str(pr.get('number','')).isdigit() and
            str(pr.get('url','')).casefold() == f"https://github.com/{repo}/pull/{pr['number']}".casefold())


def collect(cli, root, repo, session_prs, now):
    import guarded_rollback
    import monitoring_only
    import shutil
    origin = monitoring_only.origin_slug(root)
    if not origin or repo and repo.casefold() != origin.casefold():
        raise ValueError("PR inventory requires the checkout's canonical GitHub origin")
    if cli != 'gh' and shutil.which(cli) != shutil.which('gh'):
        raise ValueError("PR inventory requires the resolved GitHub CLI")
    repo = origin
    route = guarded_rollback.github(root, 'github.read', deadline=time.monotonic()+120)
    login, env = route.login, route.environment
    authored = search(cli, root, f"repo:{repo} is:pr is:open author:{login}", env)
    reviewing = search(cli, root, f"repo:{repo} is:pr is:open review-requested:{login}", env)
    merged = search(cli, root, f"repo:{repo} is:pr is:merged author:{login} merged:>={(now - timedelta(days=1)).date()}", env)
    if not all(matches_repo(pr,repo) for pr in authored+reviewing+merged):
        raise RuntimeError("PR inventory returned a row outside the verified repository")
    merged = [pr for pr in merged if datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00"))
              .astimezone(now.tzinfo).date() == now.date()]
    rows = {pr["number"]: pr for pr in authored + reviewing + merged}
    for number in session_prs:
        if number not in rows:
            # pr view uses the same fields, except commits rollups need the GraphQL shape above.
            owner, name = repo.split("/", 1)
            query = 'query { repository(owner: %s, name: %s) { pullRequest(number: %d) { %s } } }' % (
                json.dumps(owner), json.dumps(name), number, FIELDS)
            data = gh_json(cli, root, "api", "graphql", "-f", "query=" + query, env=env)
            pr = data["data"]["repository"]["pullRequest"]
            if not pr or not matches_repo(pr,repo) or pr["number"] != number:
                raise RuntimeError(f"Session PR #{number} could not be read")
            rows[number] = pr
    observe_base_failures(cli, root, [p for p in rows.values() if p.get('state')=='OPEN'], 3, repo=repo, env=env)
    return {"repo": repo, "viewer": login, "at": now.isoformat(),
            "authored_open": sorted(pr["number"] for pr in authored),
            "review_requested": sorted(pr["number"] for pr in reviewing),
            "session_prs": sorted(set(session_prs)), "prs": [rows[n] for n in sorted(rows)]}


def ci_state(pr):
    nodes = (pr.get("commits") or {}).get("nodes") or []
    rollup = ((nodes[-1].get("commit") or {}).get("statusCheckRollup") if nodes else None) or {}
    return {"SUCCESS": "pass", "PENDING": "pending", "EXPECTED": "pending",
            "FAILURE": "fail", "ERROR": "fail"}.get(rollup.get("state"), "unknown / no checks")


def status(pr, evidence, now):
    owner = evidence.get("owner") or (pr.get("author") or {}).get("login") or "unassigned"
    # Evidence about another head cannot certify readiness or a running merge.
    proof = evidence if evidence.get("head") == pr.get("headRefOid") else {}
    ci = ci_state(pr)
    conflict = {"CONFLICTING": "yes", "MERGEABLE": "no"}.get(pr.get("mergeable"), "unknown")
    routine_reason = bool(re.fullmatch(r'(?:needs? main brought in|behind (?:main|base)|conflicts? with (?:main|base)|merge conflicts|dirty|behind|main merge needed)',
                                      str(proof.get('blocked_reason') or '').strip(), re.I))
    refresh = bool(pr.get('baseFailureChecks')) or routine_reason or pr.get('mergeStateStatus') in ('DIRTY', 'BEHIND') or conflict == 'yes'
    state = pr.get("state")
    if state == "MERGED":
        merged = datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00")).astimezone(now.tzinfo)
        label = "merged today" if merged.date() == now.date() else "merged " + str(merged.date())
    elif state == "CLOSED":
        label = "closed"
    elif proof.get("decision"):
        label = "needs your decision: " + proof["decision"]
    elif proof.get("blocked_reason") and not routine_reason:
        label = "blocked: " + proof["blocked_reason"]
    elif pr.get("isDraft"):
        label = "draft parked"
    elif ci == "fail" and not pr.get("baseFailureChecks"):
        label = "being built: fix failing CI"
    elif pr.get("autoMergeRequest") or proof.get("merging"):
        label = "merging" + (" (waiting on CI)" if ci == "pending" else "")
    elif pr.get("reviewDecision") == "CHANGES_REQUESTED":
        label = "being built: address review changes"
    elif ci == "fail" and pr.get("baseFailureChecks"):
        if proof.get("remaining"):
            label = "being built: " + proof["remaining"]
        elif pr.get("reviewDecision") == "REVIEW_REQUIRED":
            label = "awaiting required review"
        else:
            label = "awaiting merge prep"
    elif proof.get("ready") and proof.get("gate") == "PASS" and ci == "pass":
        label = f"ready for your word: `merge #{pr['number']}`"
    else:
        reason = "CI pending" if ci == "pending" else "verify landing gate / reviews"
        label = "being built: " + (proof.get("remaining") or reason)
    updated = datetime.fromisoformat(pr["updatedAt"].replace("Z", "+00:00"))
    if state == "OPEN" and now - updated > timedelta(days=7):
        label += "; stale >7 days"
    if state == 'OPEN' and refresh:
        label += f" ({BASE_NOTE})"
    return label, ci, conflict, owner


def cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def render(snapshot, evidence=None):
    evidence = evidence or {}
    now = datetime.fromisoformat(snapshot["at"])
    lines = [f"PR status: {snapshot['repo']} ({snapshot['viewer']}); {snapshot['at']}", "",
             "| PR | State / reply words | CI | Owner |", "|---|---|---|---|"]
    ranked = []
    groups = ('needs your decision', 'blocked', 'being built', 'merging', 'ready', 'draft parked', 'merged', 'closed')
    for pr in snapshot['prs']:
        facts = status(pr, evidence.get(str(pr['number']), {}), now)
        rank = next((i for i, prefix in enumerate(groups) if facts[0].startswith(prefix)), len(groups))
        ranked.append((rank, pr['number'], pr, facts))
    for _, _, pr, (state, ci, conflict, owner) in sorted(ranked, key=lambda r: r[:2]):
        lines.append(f"| [#{pr['number']} {cell(pr['title'])}]({pr['url']}) | "
                     f"{cell(state)} | {ci} | {cell(owner)} |")
    if not snapshot["prs"]:
        lines.append("No matching PRs.")
    lines += ["", f"Coverage: {len(snapshot['authored_open'])} authored open; "
              f"{len(snapshot['review_requested'])} review requested; {len(snapshot['prs'])} unique rows."]
    answer = "\n".join(lines)
    verify_answer(snapshot, answer)
    return answer


def verify_answer(snapshot, answer):
    """Reject the reported failure: a session subset substituted for the full inventory."""
    expected = {pr["url"] for pr in snapshot["prs"]}
    numbers = {pr["number"] for pr in snapshot["prs"]}
    required = set(snapshot["authored_open"]) | set(snapshot["review_requested"]) | set(snapshot["session_prs"])
    if required - numbers:
        raise ValueError("PR status inventory dropped required PRs")
    counts = Counter(re.findall(r"^\| \[#[0-9]+[^\n]*?\]\(([^)]+)\) \|", answer, re.M))
    missing = expected - counts.keys()
    duplicated = [url for url in expected if counts[url] > 1]
    if missing or duplicated:
        raise ValueError(f"PR status coverage failed: {len(missing)} missing, {len(duplicated)} duplicated")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--repo", help="OWNER/REPO, default: repository at --root")
    parser.add_argument("--gh", default="gh", help="CLI executable from the resolved connector route")
    parser.add_argument("--session-pr", type=int, action="append", default=[])
    parser.add_argument("--evidence", type=Path, help="JSON keyed by PR number: head, owner, ready, gate, merging, blocked_reason, decision, remaining")
    parser.add_argument("--snapshot", type=Path, help="Write the fetched inventory JSON for answer verification")
    parser.add_argument("--verify-answer", type=Path, help="Verify a final draft against the saved --snapshot; no service calls")
    args = parser.parse_args()
    try:
        if args.verify_answer:
            if not args.snapshot:
                parser.error("--verify-answer requires --snapshot")
            verify_answer(json.loads(args.snapshot.read_text()), args.verify_answer.read_text())
            print("PASS: every inventory PR appears exactly once")
            return 0
        snapshot = collect(args.gh, args.root, args.repo, args.session_pr, datetime.now().astimezone())
        evidence = json.loads(args.evidence.read_text()) if args.evidence else {}
        if args.snapshot:
            args.snapshot.write_text(json.dumps(snapshot, indent=2) + "\n")
        print(render(snapshot, evidence))
        return 0
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"PR status unavailable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
