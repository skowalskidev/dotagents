#!/usr/bin/env python3
"""Complete repository PR inventory through the resolved GitHub CLI route. Read-only."""
from __future__ import annotations

import argparse
from collections import Counter
from functools import lru_cache
from datetime import datetime, timedelta, timezone
import json
import os
import time
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit

import overview
from ci_checks import latest_checks

FIELDS = """number title url state isDraft createdAt lastEditedAt updatedAt mergedAt headRefOid headRefName baseRefName mergeCommit { oid }
author { login } body mergeable mergeStateStatus reviewDecision
files(first:100){nodes{path} pageInfo{hasNextPage}}
mergeQueueEntry { id position estimatedTimeToMerge } autoMergeRequest { enabledAt }
commits(last: 1) { nodes { commit { oid messageHeadline statusCheckRollup { state } } } }
comments(last: 30) { nodes { author { login } body createdAt } }"""
SEARCH = """query($search: String!, $endCursor: String) {
  viewer { login }
  search(query: $search, type: ISSUE, first: 100, after: $endCursor) {
    issueCount nodes { ... on PullRequest { %s } }
    pageInfo { hasNextPage endCursor }
  }
}"""
QUERY = SEARCH % FIELDS


# The PR body holds its one effect number (skill ship-pr § The Effect line). A line without its proof in brackets counts as none.
EFFECT = re.compile(r'^\W*Effect:\W*?([+\-−–])\s*~?(\d[\d,.]*)\s+buyers? a week\b[^\n(]*\([^)\n]{3,}', re.I | re.M)


def effect_of(body):
    """Buyers a week from the PR's own Effect line: above 0 for a gain, below 0 for buyers lost now; None without one."""
    found = EFFECT.search(body or '')
    try:
        number = float(found[2].rstrip('.,').replace(',', '')) if found else 0
    except ValueError:
        return None
    return (number if found[1] == '+' else -number) if number else None


def without_body(pr):
    """The row with what the list needs of its text in place of the text."""
    if 'body' in pr:
        body = pr.pop('body')
        pr['_review_body'] = body  # consumed before persistence by ship_evidence.annotate
        pr.update(overview.of_body(body), effect=effect_of(body), shots=overview.shots_of(body))
    return pr


def search(route, query, *, document=QUERY, timeout=120, expected_repo=None, aside=None):
    expected_viewer = route.login
    pages = route.graphql(document, search=query, timeout=timeout, verify_viewer=True)
    rows, expected = {}, None
    for index, page in enumerate(pages):
        if page.get("errors"):
            raise RuntimeError("GitHub returned GraphQL errors; inventory is incomplete")
        if expected_viewer and page['data']['viewer']['login'].casefold() != expected_viewer.casefold():
            raise RuntimeError('Authenticated account changed during pagination')
        if expected_repo and (page['data'].get('repository') or {}).get('nameWithOwner', '').casefold() != expected_repo.casefold():
            raise RuntimeError('Authenticated repository differs from the checkout origin')
        found = page["data"]["search"]
        expected = found["issueCount"] if expected is None else expected
        if expected != found["issueCount"]:
            raise RuntimeError("GitHub total changed during pagination; inventory is incomplete")
        if found.get('pageInfo', {}).get('hasNextPage') is True and index == len(pages) - 1:
            raise RuntimeError("Missing continuation page; inventory is incomplete")
        if aside is not None:
            aside.update({k: v for k, v in page['data'].items() if k == 'others' and v})
        for pr in found["nodes"]:
            rows[pr["number"]] = without_body(pr)
    if expected is None or len(rows) != expected:
        raise RuntimeError(f"Incomplete PR inventory: fetched {len(rows)} of {expected}; narrow the repo/date query")
    return list(rows.values())


FAILURES = {'FAILURE', 'ERROR', 'TIMED_OUT', 'ACTION_REQUIRED', 'STARTUP_FAILURE', 'CANCELLED', 'STALE'}
BASE_NOTE = 'joins on your word'  # a branch behind or in conflict takes main in after his merge word, never before
BASE_ERROR = re.compile(r'(?:error:\s*)?(?:origin/)?main is not an ancestor(?: of (?:HEAD|the PR head|this (?:branch|commit)|[0-9a-f]{7,40}))?[.!]?', re.I)


CHECK_RUN_FIELDS = "id name status conclusion startedAt completedAt detailsUrl checkSuite{app{id} workflowRun{event workflow{name}}}"
STATUS_FIELDS = "id context state createdAt"
HEAD_CHECK_FIELDS = """commits(last:1){nodes{commit{oid statusCheckRollup{state contexts(first:100){totalCount nodes{
... on CheckRun{%s} ... on StatusContext{%s}}}}}}}""" % (CHECK_RUN_FIELDS, STATUS_FIELDS)
QUEUE_FIELDS = ("number title body url state isDraft createdAt lastEditedAt updatedAt headRefName headRefOid mergeStateStatus author{login} "
                "files(first:100){nodes{path} pageInfo{hasNextPage}} "
                "mergeQueueEntry{id} autoMergeRequest{enabledAt} " + HEAD_CHECK_FIELDS)


def head_check_rollup(pr):
    """Return complete contexts bound to this head, including a verified empty rollup."""
    nodes = (pr.get("commits") or {}).get("nodes") or []
    commit = (nodes[-1].get("commit") or {}) if nodes else {}
    if not commit.get("oid") or commit["oid"] != pr.get("headRefOid") or "statusCheckRollup" not in commit:
        return None
    rollup = commit["statusCheckRollup"]
    if rollup is None:
        return (None, [])
    contexts = rollup.get("contexts") or {}
    checks = contexts.get("nodes")
    if (not isinstance(checks, list) or contexts.get("totalCount") != len(checks) or
            not all(isinstance(c, dict) for c in checks)):
        return None
    return (rollup.get("state"), checks)


def authored_open(rows, repo, login):
    """The rows of an `is:open author:` search that are open now. Search answers from an index that lags the PR
    itself, so a PR merged seconds ago is still listed, carrying its live state MERGED: that row left the
    inventory and is dropped. A row of another repository or author is a boundary failure and still raises.
    WHY: 2026-12-22, #2630 merged at 10:21:27Z between two reads and the whole inventory was refused."""
    if any(not matches_repo(pr, repo) or
           ((pr.get("author") or {}).get("login") or "").casefold() != login.casefold() for pr in rows):
        raise RuntimeError("Authored inventory differs from the verified account or repository")
    unknown = [pr["number"] for pr in rows if pr.get("state") not in ("OPEN", "MERGED", "CLOSED")]
    if unknown:
        raise RuntimeError("Authored inventory has no readable state for PR " + ", ".join(map(str, unknown)))
    return [pr for pr in rows if pr["state"] == "OPEN"]


def github_wait(pr):
    """Where GitHub has the merge in hand: "queued" in the merge queue, "armed" on auto-merge, or None. Whoever asks a row for this asks here: the queue's
    rows hold the answer as `landing`, a row with GitHub's own two fields gives it from them. The queue looked for the fields in its own rows and
    never saw one, so until 31 Dec 2026 it offered no conflict on auto-merge as work and called a healthy one an order that does not move."""
    return pr["landing"] if "landing" in pr else "queued" if pr.get("mergeQueueEntry") else "armed" if pr.get("autoMergeRequest") else None


def authored_check_rollups(route, repo):
    """Get GitHub's aggregate and individual attempts from the same authenticated head read."""
    prs = authored_open(search(route, f"repo:{repo} is:pr is:open author:{route.login}",
                               document=SEARCH % QUEUE_FIELDS), repo, route.login)
    return [with_checks(pr) for pr in prs]


def with_checks(pr):
    observed = head_check_rollup(pr)
    pr.pop("commits", None)
    # The queue ranks by the effect number (search kept it from the body) and by who has the merge in hand.
    pr["landing"] = github_wait(pr)
    for field in ("mergeQueueEntry", "autoMergeRequest"):
        pr.pop(field, None)
    pr["statusCheckRollup"] = []
    if observed is not None:
        state, checks = observed
        pr.update(statusCheckRollup=checks, checkRollupHead=pr["headRefOid"], checkRollupState=state)
    return pr


def by_number(route, repo, numbers):
    """The same rows for pull requests named by number, whoever opened them and in any state, in one read."""
    owner, name = repo.split("/")
    got = route.graphql("query {repository(owner:%s,name:%s){%s}}" % (json.dumps(owner), json.dumps(name), " ".join(
        f"p{int(n)}:pullRequest(number:{int(n)}){{{QUEUE_FIELDS}}}" for n in numbers)), timeout=60)["data"]["repository"]
    return [with_checks(without_body(pr)) for pr in got.values() if pr]


def failed_checks(pr):
    if pr.get('checkRollupHead') and pr['checkRollupHead'] != pr.get('headRefOid'):
        return []
    return [c for c in latest_checks(pr.get('statusCheckRollup') or [], pr.get('headRefOid'))
            if c.get('status', 'COMPLETED') == 'COMPLETED' and
            (c.get('conclusion') or c.get('state') or '').upper() in FAILURES]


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


def job_base_diagnostic(route, repo, check, deadline):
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
    messages = []
    try:
        log = route.job_log(repo, link[1], deadline)
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return False
    for line in log.splitlines():
        line = re.sub(r'^\d{4}-\d\d-\d\dT[\d:.]+Z\s+', '', line).strip()
        if line.startswith('##[error]'):
            messages.append(line[len('##[error]'):].strip())
        elif BASE_ERROR.fullmatch(line):
            messages.append(line)
        elif re.match(r'(?:fatal:|error:|permission denied|authentication failed|traceback )',line,re.I):
            return False
    return (any(BASE_ERROR.fullmatch(m) for m in messages) and
            all(BASE_ERROR.fullmatch(m) or re.fullmatch(r'Process completed with exit code 1\.?',m) for m in messages))


def observe_base_failures(route, prs, timeout, *, repo):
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
      totalCount nodes{... on CheckRun{%s annotations(first:5){totalCount nodes{annotationLevel message}}}
      ... on StatusContext{%s}}}}}}}""" % (CHECK_RUN_FIELDS, STATUS_FIELDS)
    parts = ['r%d:repository(owner:%s,name:%s){p:pullRequest(number:%d){%s}}' %
             (i,json.dumps(owner),json.dumps(name),int(number),fields)
             for i,(_, (owner,name,number)) in enumerate(refs)]
    try:
        reply = route.graphql('{'+ ' '.join(parts) +'}',timeout=max(.001,deadline-time.monotonic()))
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
            failed = failed_checks({'statusCheckRollup': checks, 'headRefOid': commit['oid']})
            if (failed and all(select_work(c) for c in failed) and
                    all(re.fullmatch(r'https://github\.com/'+re.escape(repo)+r'/actions/runs/\d+/job/\d+',c.get('detailsUrl') or '',re.I)
                        and (base_diagnostic(c) or job_base_diagnostic(route,repo,c,deadline)) for c in failed)):
                ids = {c.get('detailsUrl') for c in failed}
                if None in ids or '' in ids:
                    continue
                observed = failed_checks(pr)
                if 'statusCheckRollup' in pr and (not all(select_work(c) for c in observed) or
                        {c.get('detailsUrl') for c in observed} != ids):
                    continue
                pr['baseFailureChecks'] = sorted(ids)
    except (OSError,ValueError,KeyError,TypeError,RuntimeError,subprocess.TimeoutExpired):
        return


def matches_repo(pr, repo):
    return (isinstance(pr,dict) and str(pr.get('number','')).isdigit() and
            str(pr.get('url','')).casefold() == f"https://github.com/{repo}/pull/{pr['number']}".casefold())


def pull_request(route, repo, number):
    owner, name = repo.split("/", 1)
    query = 'query { repository(owner: %s, name: %s) { pullRequest(number: %d) { %s } } }' % (
        json.dumps(owner), json.dumps(name), number, FIELDS)
    pr = route.graphql(query)["data"]["repository"]["pullRequest"]
    if not matches_repo(pr,repo) or pr["number"] != number:
        raise RuntimeError(f"PR #{number} could not be read from the verified repository")
    return pr


def refresh_merged(root,start,end,deadline,tracked=()):
    """Background-only reconciled merged inventory, with the same native provider and identity checks."""
    import guarded_rollback
    import monitoring_only
    import obligations
    repo=monitoring_only.origin_slug(root)
    if not repo:
        raise ValueError('missing repository origin')
    route=guarded_rollback.github(root,'github.read',deadline=deadline)
    login=route.login
    owner,name=repo.split('/')
    identity=route.graphql('query {viewer{login} repository(owner:%s,name:%s){nameWithOwner}}' % (json.dumps(owner),json.dumps(name)),verify_viewer=True)['data']
    if (identity.get('repository') or {}).get('nameWithOwner','').casefold()!=repo.casefold() or identity['viewer']['login'].casefold()!=login.casefold():
        raise ValueError('unverified read scope')
    floor=datetime.fromtimestamp(start,timezone.utc).replace(microsecond=0)
    cutoff=datetime.fromtimestamp(end,timezone.utc).replace(microsecond=0)
    rows=search(route,f'repo:{repo} is:pr is:merged author:{login} merged:{floor.isoformat()}..{cutoff.isoformat()}')
    extras=[]
    if tracked:
        shift=(int(end//300)*4)%len(tracked)
        seen={r['number'] for r in rows}
        for number in (tracked[shift:]+tracked[:shift])[:4]:
            if number not in seen and time.monotonic()<deadline:
                try:
                    pr=pull_request(route,repo,number)
                except (OSError,RuntimeError,ValueError,KeyError,TypeError,subprocess.SubprocessError):
                    break   # out of time: the merges found above are written all the same (31 Dec 2026: six looks in a row lost them), this one is asked again
                if pr.get('state')=='MERGED':
                    extras.append(pr)
    obligations.retain_product_inventory(root,repo,login,floor.timestamp(),cutoff.timestamp(),rows,extras)
    return rows+extras


def collect(cli, root, repo, session_prs, now, *, authored_only=False, individual=None, retain_merged=None, retain_scope=None,
            inventory_only=False, deadline=None):
    import guarded_rollback
    import monitoring_only
    import shutil
    origin = monitoring_only.origin_slug(root)
    if not origin or repo and repo.casefold() != origin.casefold():
        raise ValueError("PR inventory requires the checkout's canonical GitHub origin")
    if cli != 'gh' and shutil.which(cli) != shutil.which('gh'):
        raise ValueError("PR inventory requires the resolved GitHub CLI")
    repo = origin
    deadline = deadline if deadline is not None else time.monotonic()+120
    route_options = dict(advisory_timeout=True) if inventory_only else {}
    route = guarded_rollback.github(root, 'github.read', deadline=deadline, **route_options)
    login = route.login
    if retain_scope:
        try:
            retain_scope(root,repo,login,([individual] if individual else session_prs))
        except (ValueError,OSError,subprocess.SubprocessError):
            pass
    if individual is not None:
        pr = pull_request(route,repo,individual)
        import ship_evidence
        ship_evidence.annotate(root, repo, [pr], route)
        observe_base_failures(route,[pr],3,repo=repo)
        authored = [individual] if pr['state']=='OPEN' and pr['author']['login'].casefold()==login.casefold() else []
        return dict(repo=repo,viewer=login,at=now.isoformat(),prs=[pr],authored_open=authored,
                    review_requested=[],session_prs=[individual])
    if authored_only and not inventory_only:
        owner,name=repo.split('/')
        identity=route.graphql('query {viewer{login} repository(owner:%s,name:%s){nameWithOwner}}' %
                               (json.dumps(owner),json.dumps(name)),verify_viewer=True)['data']
        if (identity['viewer']['login'].casefold()!=login.casefold() or
                identity['repository']['nameWithOwner'].casefold()!=repo.casefold()):
            raise RuntimeError('Authenticated account or repository differs from the checkout origin')
    options = {}
    if inventory_only:
        owner, name = repo.split('/')
        identity = ('viewer { login } repository(owner:%s,name:%s){nameWithOwner} others: search(query:%s,type:ISSUE,first:100)'
                    '{issueCount nodes{... on PullRequest{number title url author{login}}}}' % (json.dumps(owner), json.dumps(name),
                    json.dumps(f'repo:{repo} is:pr is:open -author:{login}')))
        document = (SEARCH % FIELDS.split('comments(')[0]).replace('viewer { login }', identity)
        aside = {}
        options = dict(aside=aside, document=document, timeout=max(.01, deadline-time.monotonic()), expected_repo=repo)
    authored = authored_open(search(route, f"repo:{repo} is:pr is:open author:{login}", **options), repo, login)
    import ship_evidence
    if inventory_only:
        for pr in authored:
            pr.pop('_review_body', None)
            pr['reviewCurrent'] = ['hosted review proof awaits the full facts read']
    elif authored_only:
        ship_evidence.annotate(root, repo, authored, route)
    if authored_only:
        if not inventory_only:
            observe_base_failures(route,authored,3,repo=repo)
        return dict(repo=repo,viewer=login,at=now.isoformat(),prs=authored,
                    authored_open=sorted(pr['number'] for pr in authored),review_requested=[],session_prs=[],
                    **(dict(others=aside.get('others')) if inventory_only else {}))
    reviewing = search(route, f"repo:{repo} is:pr is:open review-requested:{login}")
    start = datetime.combine((now - timedelta(days=1)).date(), datetime.min.time(), tzinfo=timezone.utc)
    queried = search(route, f"repo:{repo} is:pr is:merged author:{login} merged:>={start.date()}")
    if not all(matches_repo(pr,repo) for pr in authored+reviewing+queried):
        raise RuntimeError("PR inventory returned a row outside the verified repository")
    merged = [pr for pr in queried if datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00"))
              .astimezone(now.tzinfo).date() == now.date()]
    rows = {pr["number"]: pr for pr in authored + reviewing + merged}
    for number in session_prs:
        if number not in rows:
            rows[number] = pull_request(route,repo,number)
    if retain_merged is not None:
        # The OPEN-only and single-PR routes never certify a coverage window.
        extra = [rows[n] for n in set(session_prs) if rows[n].get('state') == 'MERGED']
        try:
            retain_merged(root,repo,login,start.timestamp(),now.timestamp(),queried,extra)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError):
            pass  # Existing receipts expire and the observation timer owns the missing-inventory obligation.
    observe_base_failures(route, [p for p in rows.values() if p.get('state')=='OPEN'], 3, repo=repo)
    ship_evidence.annotate(root, repo, list(rows.values()), route)
    return {"repo": repo, "viewer": login, "at": now.isoformat(),
            "authored_open": sorted(pr["number"] for pr in authored),
            "review_requested": sorted(pr["number"] for pr in reviewing),
            "session_prs": sorted(set(session_prs)), "prs": [rows[n] for n in sorted(rows)]}


def ci_state(pr):
    nodes = (pr.get("commits") or {}).get("nodes") or []
    commit = (nodes[-1].get("commit") or {}) if nodes else {}
    if commit.get("oid") and pr.get("headRefOid") and commit["oid"] != pr["headRefOid"]:
        return "unknown / no checks"
    rollup = commit.get("statusCheckRollup") or {}
    return {"SUCCESS": "pass", "PENDING": "pending", "EXPECTED": "pending",
            "FAILURE": "fail", "ERROR": "fail"}.get(rollup.get("state"), "unknown / no checks")


def status(pr, evidence, now):
    owner = evidence.get("owner") or (pr.get("author") or {}).get("login") or "unassigned"
    # Evidence about another head cannot certify readiness or a running merge.
    proof = evidence if evidence.get("head") == pr.get("headRefOid") else {}
    publication = pr.get('reviewCurrent')
    ci = ci_state(pr)
    conflict = {"CONFLICTING": "yes", "MERGEABLE": "no"}.get(pr.get("mergeable"), "unknown")
    routine_reason = bool(re.fullmatch(r'(?:needs? main brought in|behind (?:main|base)|conflicts? with (?:main|base)|merge conflicts|dirty|behind|main merge needed|joins on your word)',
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
        label = (f"ready for your word: `merge #{pr['number']}`" if publication == [] else
                 'being built: refresh hosted review proof' if publication else 'being built: hosted review version unverified')
    else:
        reason = "CI pending" if ci == "pending" else "verify landing gate / reviews"
        label = "being built: " + (proof.get("remaining") or reason)
    updated = datetime.fromisoformat(pr["updatedAt"].replace("Z", "+00:00"))
    if state == "OPEN" and now - updated > timedelta(days=7):
        label += "; stale >7 days"
    if state == 'OPEN' and refresh and not label.startswith('merging'):
        label += f" ({BASE_NOTE})"
    return label, ci, conflict, owner


def cell(value):
    return ' '.join(str(value).split()).replace("|", "\\|")


def render(snapshot, evidence=None, projection=None):
    evidence = evidence or {}
    urls = {str(pr['number']):pr['url'] for pr in snapshot['prs']}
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
        if projection is not None:
            n = str(pr['number'])
            action = projection.get('actions',{}).get(n) or {}
            verified = ((current_merge_handback(pr,action) and n not in projection.get('owners',{}) or
                         (live_merge_clean(pr) or waits_only_on_main(pr)) and ready_at_head(projection.get('ready',{}),n,pr.get('headRefOid')))
                        and n not in projection.get('orders',set()))
            context = projection.get('history',{}).get(n,{})
            blockers = pending_findings(context,pr.get('headRefOid'),action)
            if blockers:
                verified = False
                if state.startswith(('ready for your word','needs your decision')):
                    state = 'Outstanding finding: '+', '.join(blockers)
            reason = 'Current-head handback and required checks pass' if verified else state
            if not verified and state.startswith('ready for your word'):
                reason = state = 'Current-head merge readiness unverified'
            state += ''.join('<br>• '+line for line in context_lines(context,verified,reason,pr.get('headRefOid')))
        if state.startswith('ready for your word:'):
            word = f"merge #{pr['number']}"
            state = state.replace(f'`{word}`', reply_links([word],urls))
        lines.append(f"| {pr_heading(pr,urls)} | {cell(link_pr_mentions(state,urls))} | {ci} | {cell(owner)} |")
    if not snapshot["prs"]:
        lines.append("No matching PRs.")
    lines += ["", f"Coverage: {len(snapshot['authored_open'])} authored open; "
              f"{len(snapshot['review_requested'])} review requested; {len(snapshot['prs'])} unique rows."]
    answer = "\n".join(lines)
    verify_answer(snapshot, answer)
    return answer


def safe_history_line(text, number, root):
    """Only compact prose belonging to this PR is eligible for reproduction."""
    import decision_ledger, human_record, obligations
    text = plain_line(text, len(text)+1)
    if (not text or decision_ledger.sensitive(text) or human_record._SENSITIVE.search(text)
            or re.search(r'`{3}|<[^>]+>|https?://|[A-Za-z0-9_-]{40,}|[\w.-]+/[\w.-]+#\d+', text)
            or obligations.user_pr_refs(text, root) - {number}):
        return ''
    return (text if len(text) <= 190 else text[:187].rsplit(' ', 1)[0] + '…')


def question_parts(text):
    import obligations
    parts = re.split(r'(?<=\?)\s+|\n+', text)
    return [re.sub(r'^\s*(?:[-*]|\d+[.)])\s+', '', part).strip() for part in parts
            if '?' in part or obligations.question_only(part)]


def history_turns(path, sid, root, codex, limit):
    """Read bounded main-thread turns. Tools, peer prompts and intermediate replies are boundaries."""
    import obligations, typed_messages
    index = obligations._transcript_index()
    current, candidate, answer = None, '', ''
    bound = True
    for raw in reversed(list(index.reverse_lines(str(path), max_bytes=limit))):
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        frame = event.get('payload' if codex else 'message') or {}
        if not isinstance(frame, dict) or event.get('isSidechain'):
            continue
        if codex:
            if kind == 'turn_context' and frame.get('cwd'):
                bound = Path(frame['cwd']).resolve() == Path(root).resolve()
                if not bound:
                    current, candidate, answer = None, '', ''
            if not bound:
                continue
            if kind == 'response_item' and frame.get('role') == 'assistant' and frame.get('phase') == 'final_answer':
                candidate = '\n'.join(part['text'] for part in (frame.get('content') or [])
                                      if isinstance(part,dict) and part.get('type')=='output_text' and isinstance(part.get('text'),str))
                continue
            if kind == 'event_msg' and frame.get('type') == 'task_complete':
                delivered = frame.get('last_agent_message') or ''
                answer = candidate if candidate == delivered else ''
                continue
            if kind != 'event_msg' or frame.get('type') != 'user_message':
                continue
            prompt = frame.get('message') or ''
        else:
            if event.get('sessionId') != sid:
                continue
            if kind == 'assistant':
                content = frame.get('content') or []
                if frame.get('stop_reason') == 'end_turn' and isinstance(content, list) and all(
                        isinstance(part,dict) and part.get('type') == 'text' for part in content):
                    answer = index.content_text(content)
                continue
            if kind in ('system','attachment') and (event.get('subtype') == 'stop_hook_feedback' or 'stop hook feedback' in str(event).lower()):
                answer = ''
                continue
            queued = kind == 'attachment' and (event.get('attachment') or {}).get('type') == 'queued_command'
            if kind != 'user' and not queued:
                continue
            data = event['attachment'] if queued else event
            prompt = index.content_text(data.get('prompt') if queued else frame.get('content'))
            if not prompt:
                continue
            if ('stop hook feedback' in prompt.lower() or event.get('isMeta') or data.get('isMeta')
                    or not typed_messages.typed_origin(data) or event.get('turnOrigin') not in (None, 'human')
                    or event.get('promptSource') not in (None,'typed','queued','queued_command')
                    or Path(event.get('cwd') or '/').resolve() != Path(root).resolve()):
                current, candidate, answer = None, '', ''
                continue
        if current:
            yield (*current, answer)
        words = obligations.own_words(typed_messages.own_text(prompt))
        current = (obligations._stamp(event.get('timestamp') or ''), words) if words else None
        candidate, answer = '', ''
    if current:
        yield (*current, answer)


def history_source(root, sid, overrides):
    import human_record, uuid
    try:
        if str(uuid.UUID(sid)) != sid:
            return None, False
        candidates = {row['evidence']['transcript'] for row in overrides.values()
                      if row.get('session') == sid and isinstance(row.get('evidence'),dict) and row['evidence'].get('transcript')}
        candidates.update(str(p) for p in (Path.home()/'.claude'/'projects').glob('*/'+sid+'.jsonl'))
        for name in sorted(candidates):
            try:
                path, _ = human_record._standing_path(name, sid, root)
                return path, False
            except (ValueError, OSError):
                continue
        name = human_record._codex_rollout(sid)
        if name:
            path = Path(name)
            if path.resolve(strict=True) != path:
                return None, False
            with path.open('rb') as stream:
                meta = json.loads(stream.readline(65536))
            frame = meta.get('payload') or {}
            if (meta.get('type') == 'session_meta' and frame.get('id') == sid and not isinstance(frame.get('source'),dict) and
                    Path(frame.get('cwd') or '/').resolve() == Path(root).resolve()):
                return path, True
    except (ValueError, OSError, TypeError, KeyError):
        pass
    return None, False


def finding_disposition(lifecycle, detail):
    """A completed finding can document implementation or a reason for omission."""
    if lifecycle not in ('done','closed','dropped','superseded'):
        return 'not added', False
    omitted = re.search(r"\b(?:not (?:added|implemented|applied|needed|required)|already (?:covered|implemented|handled)|"
                        r"no (?:change|implementation) (?:needed|required)|(?:deliberately|intentionally) (?:omitted|skipped)|"
                        r"out of scope|(?:previous|existing|current) (?:logic|behavior|behaviour|tests?) (?:already )?(?:covers?|caps?|handles?))\b",detail,re.I)
    if lifecycle == 'dropped' or omitted:
        outstanding = re.search(r"\b(?:not yet|not (?:added|implemented|applied) yet|still pending|remains open|work remaining)\b",detail,re.I)
        reason_missing = re.fullmatch(r"(?:was )?not (?:added|implemented|applied)[.! ]*",detail,re.I)
        return 'not added', bool(detail and not outstanding and not reason_missing)
    if re.match(r"^(?:(?:the )?(?:change|fix|finding) (?:was |is )?)?(?:added|fixed|implemented|applied)\b",detail,re.I):
        return 'added', True
    return 'unverified', False


def pr_context(roots, numbers, session='', handbacks=None, *, prs=None, history_budget=0.0, max_backlog=4 * 1024 * 1024,
               progress=None, replies=None):
    """Rebuild from existing typed ledgers and verified native turn pairs, without keeping a new journal."""
    import obligations
    wanted = set(map(str, numbers))
    history = {n: {} for n in wanted}
    if not wanted:
        return {}
    findings = {n:{} for n in wanted}
    remaining = 8 * 1024 * 1024
    deadline = time.monotonic()+3
    for root in roots:
        ledger_text = obligations._ledger_text(root, strict=True) if progress else obligations._ledger_text(root)
        asks = obligations.ledger_asks(ledger_text, session)
        for stamp, lines, owner_session in obligations.reconciles(ledger_text, with_session=True):
            if session and owner_session != session:
                continue
            for line in lines:
                match = re.match(r'^-\s*(.+?)\s*->\s*(open|blocked|done|dropped|superseded)\s*:\s*([^|]*)',line,re.I)
                if not match or not re.search(r'\b(?:research|review) finding\b',match[1],re.I):
                    continue
                refs = obligations.user_pr_refs(match[1],root)
                if len(refs)!=1 or not refs <= wanted:
                    continue
                n = next(iter(refs))
                title = safe_history_line(match[1],n,root)
                why = safe_history_line(match[3],n,root)
                if title:
                    state, resolved = finding_disposition(match[2].lower(),why)
                    findings[n][('reconcile',title.casefold())]=dict(title=title,state=state,reason=why,resolved=resolved)
        obligations_by_id, receipts = obligations.store_state(root)
        verified = {}
        if any((row.get('needs_you') or {}).get('changed') for row in obligations_by_id.values()):
            closed = any(row.get('state')=='closed' and (row.get('needs_you') or {}).get('changed')
                         for row in obligations_by_id.values())
            source_rows = (handbacks if handbacks is not None and not closed else
                           obligations.needs_candidates(root,session,historical=True)[0])
            verified = {row['id']:row['needs_you'] for row in source_rows if row.get('root')==str(root)}
        for row in obligations_by_id.values():
            number = str(row.get('pr') or '')
            if number not in wanted or (session and row.get('session') != session):
                continue
            item = str(row.get('item') or '')
            if not re.search(r'\b(?:research|review|finding|feedback)\b',item,re.I) and not (row.get('needs_you') or {}).get('changed'):
                continue
            if READY_REPORT.search(item):
                continue  # a worker's READY hand-back is readiness evidence (readiness_evidence), never an open finding
            title = safe_history_line(item,number,root)
            if not title:
                continue
            proof = verified.get(row['id'],{})
            added = proof.get('changed') if proof.get('kind') == 'feedback' else ''
            reason = safe_history_line(row.get('reason') or row.get('next') or '',number,root)
            disposition, resolved = finding_disposition(row.get('state'),reason)
            change = safe_history_line(added or '',number,root)
            if change and not (disposition=='not added' and resolved):
                disposition, resolved, reason = 'added', True, change
            finding = dict(title=title,state=disposition,reason=reason,resolved=resolved,
                           head=proof.get('head') if disposition=='added' and change else None)
            if (row.get('needs_you') or {}).get('kind')=='decision' and obligations.owner_kind(row.get('owner'))=='simon':
                finding['decision_id'] = row['id']
            findings[number][(str(root),row['id'])] = finding
        sessions = {}
        for stamp, sid, text in asks:
            sessions.setdefault(sid, []).append((stamp, text))
        for sid, ledger in sessions.items():
            if not any(obligations.user_pr_refs(text, root) & wanted for _,text in ledger):
                continue
            path, codex = history_source(root,sid,receipts) if remaining and time.monotonic()<deadline else (None,False)
            turns = {}
            if path:
                try:
                    limit = min(path.stat().st_size, remaining, 2 * 1024 * 1024)
                except OSError:
                    limit = 0
                remaining -= limit
                for stamp, prompt, reply in history_turns(path,sid,root,codex,limit):
                    if time.monotonic()>=deadline:
                        break
                    for part in obligations.split_asks(prompt):
                        turns.setdefault(part, []).append((stamp,prompt,reply))
            for stamp, text in ledger:
                matches = [r for r in turns.get(text, []) if r[0] and stamp and abs(r[0]-stamp)<=5]
                prompt, reply = matches[0][1:] if len(matches)==1 else (text,'')
                named = obligations.user_pr_refs(prompt,root)
                if len(named)==1 and named <= wanted:
                    n=next(iter(named))
                    for earlier in (history[n].values() if 'correction to ' in reply.casefold() else ()):
                        correction=re.search(r'(?im)^\s*(?:[-*]\s*)?correction to [“\"‘]?' +
                                             re.escape(earlier['q']) + r'[”\"’]?\s*[:—-]\s*([^\n]+)',reply)
                        if correction and (stamp or 0)>=earlier['at']:
                            corrected=safe_history_line(correction[1],n,root)
                            if corrected:
                                earlier.update(a=corrected,corrected=True,answer_at=stamp or 0,pending=False)
                    for state, title, why in re.findall(r'(?im)^\s*(?:[-*]\s*)?(?:review|research) finding\s*[—–:·-]\s*(added|not added|pending)\s*[:—-]\s*(.+?)(?:\s+[—·]\s+(.+))?$',reply):
                        title = safe_history_line(title,n,root)
                        why = safe_history_line(why,n,root)
                        if title:
                            disposition = state.casefold()
                            resolved = disposition=='not added' and finding_disposition('done',why)==('not added',True)
                            findings[n][('reported',title.casefold())]=dict(title=title,state=disposition,reason=why,resolved=resolved)
                # A full status table or Needs you footer is never an answer to a scoped question.
                answer_body = re.split(r'(?m)^(?:#{1,4}\s+)?Needs you\s*$|^\|\s*PR\s*\|',reply,maxsplit=1)[0].strip()
                answer_body = '\n'.join(line for line in answer_body.splitlines() if not re.match(
                    r'^\s*(?:[-*]\s*)?(?:review|research) finding\s*[—–:·-]',line,re.I))
                parts = question_parts(text)
                all_parts = question_parts(prompt)
                numbered = {int(idx):line for idx,line in re.findall(r'(?m)^\s*(\d+)[.)]\s+([^\n]+)', answer_body)}
                for part in parts:
                    refs = obligations.user_pr_refs(part,root) or obligations.user_pr_refs(prompt,root)
                    if len(refs)!=1 or not refs <= wanted:
                        continue
                    n = next(iter(refs))
                    q = safe_history_line(part,n,root)
                    if not q:
                        continue
                    answer = ''
                    if all_parts.count(part)==1 and len(numbered)==len(all_parts) and set(numbered)==set(range(1,len(all_parts)+1)):
                        answer = numbered[all_parts.index(part)+1]
                    elif len(all_parts)==1 and len(answer_body)<=1600 and not re.search(r'(?m)^#|^\|',answer_body):
                        answer = answer_body
                    else:
                        # Match a quoted question and its own explicitly delimited answer.
                        hit = re.search(re.escape(part)+r'\s*(?:[—–:-]|\nA:)\s*([^\n]+)',answer_body,re.I)
                        if hit:
                            answer=hit[1]
                        else:
                            # An unnumbered answer needs a topic unique to this question and this answer.
                            others=set().union(*(obligations._tokens(other) for other in all_parts if other!=part))
                            terms={w for w in obligations._tokens(part)-others if w.isalpha() and len(w)>3}
                            bullets=re.findall(r'(?m)^\s*[-*]\s+([^\n]+)',answer_body)
                            matched=[line for line in bullets if terms & obligations._tokens(line)]
                            if len(matched)==1 and len(bullets)==len(all_parts):
                                answer=matched[0]
                    answer=safe_history_line(answer,n,root)
                    key=' '.join(part.casefold().split())
                    item = history[n].setdefault(key,dict(q=q,a='',corrected=False,at=0,answer_at=0))
                    ts = stamp or 0
                    item['at'] = max(item['at'],ts)
                    if answer and ts >= item['answer_at']:
                        changed = bool(item['a'] and item['a']!=answer)
                        explicit = bool(re.search(r'\b(?:correction|corrected|actually)\b',answer,re.I))
                        item.update(a=answer,answer_at=ts,corrected=changed or explicit or item['corrected'])
                    item['pending'] = bool(item['a'] and item['at']>item['answer_at'])
    contexts = {n:dict(questions=sorted(items.values(),key=lambda item:item['at']),
                       findings=list(findings[n].values())) for n,items in history.items()}
    # Every other source of the PR's history: all repository transcripts, signed decisions, PR comments.
    decisions = decision_history(roots, wanted)
    by_number = {str(pr.get('number')): pr for pr in (prs or [])}
    read_clock, waiting = [None], []
    def unread_for(n, unread):
        """The unread chats that can name this PR: those changed after it was opened. The folder itself unread: all."""
        born = obligations_stamp((by_number.get(n) or {}).get('createdAt') or '')
        return min(unread, sum(at >= born for at in waiting)) if born and waiting else unread
    def joined(sessions, unread, read_at=None):
        read_clock[0] = read_at
        result = {}
        for n in contexts:
            result[n] = merge_history(contexts[n], sessions.get(n, []), decisions.get(n, []),
                                      comment_history(by_number.get(n, {})))
            result[n].update(unread=unread_for(n, unread), chats_unread=unread)
            result[n]['questions_at'] = read_at
        return result
    options = dict(progress=lambda rows, unread, **info: progress(joined(rows, unread, **info))) if progress else {}
    if replies is not None:
        options['replies'] = replies
    options['waiting'] = waiting
    sessions, unread = transcript_history([Path(r) for r in roots], wanted, budget=history_budget,
                                          max_backlog=max_backlog, **options) if history_budget or progress else ({}, 0)
    for n in contexts:
        contexts[n] = merge_history(contexts[n], sessions.get(n, []), decisions.get(n, []),
                                    comment_history(by_number.get(n, {})))
        contexts[n].update(unread=unread_for(n, unread), chats_unread=unread)
        if read_clock[0] is not None:
            contexts[n]['questions_at'] = read_clock[0]
    return contexts


# --- Question history from every native transcript of this repository --------------------------------
# The ledger-matched reader above sees only intent-ledger asks and the last 2 MB of one transcript, so an
# orchestrator transcript of hundreds of MB kept 35 of 39 PRs at "No verified question history" (2026-12-17).
# This fold reads every Claude transcript of the repository's checkouts once through the incremental
# transcript index (bin/transcript_index.py) and keeps only turns whose typed prompt names a PR.
PR_TURNS_FOLD = 'pr-turns'
PR_TURNS_VERSION = '8'  # an ask of ours that a later "don't merge it yet" took back; rebuild old rows once
PR_MENTION = re.compile(r'(?<![\w/.-])#?\d{3,6}\b|/pull/\d+|\bPR\s+\d+', re.I)


# An orchestrator's `hc send` into a worker terminal lands as a typed prompt. Its brief carries the markers the
# orchestrator-status skill mandates for every brief, so a prompt carrying one is an agent's words, never Simon's.
BRIEF_MARKERS = re.compile(r"\bMy reading:|Report to your parent|REPORT TO ORCHESTRATOR|\bhc (?:send|run)\b|"
                           r"When done, run your end-of-session|^\s*Simon(?:\s*\([^)]*\))?:\s*[\"“']|^\s*Simon asks\b|^\s*(?:Make|Create) a fresh worktree",
                           re.I | re.M)
BRIEF_MIN_CHARS = 2000  # a typed question is short; a pasted brief or plan is not a question about one PR


HIS_MAX_CHARS = 8000    # a long message he typed in his own chat is no brief (24 Dec 2026: one of 3,065 characters was dropped)
ANSWER_KEPT = 1500      # an answer keeps all its lines up to here, and says so when it is cut
ANSWER_OPEN_S = 86400  # a status line days later answers no question
SAID_KEPT = 20         # newest replies kept, to drop what he pasted back from them


# A terminal another agent opened: its first message is a brief. Its typed-looking messages are mostly agents' words.
WORKER_OPENING = re.compile(r'\A\s*(?:<hc\b|<agent-worker-role|Read and do\b|You are\b)', re.I)


def _turn_init():
    return {'open': [], 'said': [], 'worker': None, 'last': None, 'asks': {}}


# A long message he typed or dictated reaches the transcript as a pasted block. It is SHOWN as his when nothing else but
# pictures stands in the message, the block names a PR by its link, and it is neither an agent's message nor a formatted
# text copied from elsewhere (2026-12-23: a safety question about one PR was dropped; 2026-12-24: one that opened with
# "ok so for these" was dropped too). Showing only: decision_ledger.py reads typed words, so a paste never orders anything.
PASTED_BLOCK = re.compile(r'<pasted_content\b[^>]*>([\s\S]*?)</pasted_content\b[^>]*>', re.I)
OPENS_WITH_PR = re.compile(r'\A\s*(?:/[a-z][\w:-]*\s+)*https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+\s+(?=[^\s<])', re.I)


NAMES_PR_LINK = re.compile(r'https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+', re.I)
COPIED_TEXT = re.compile(r'^\s*(?:[-*•]\s|\d+[.)]\s|#{1,6}\s|\||>|```)|\*\*|\]\(https?:|\[\d{1,2}:\d\d\s?[AP]M\]', re.M)  # the last: a chat thread
AGENT_OPENING = re.compile(r'\A\s*(?:<(?:hc|agent)\b|\[?(?:from\s+)?(?:[\w-]+/)?t\d[\da-z]{1,3}\b[^:\]\n]{0,60}[:\]]|(?:READY|BLOCKED|DONE)\b)')


def _own_words(text):
    import typed_messages
    own = typed_messages.own_text(text)
    if AGENT_OPENING.match(own):
        return ''
    own = re.sub(r'\[Image #\d+\] ?', '', own)  # a picture's number is no PR number
    if own.strip():
        return own
    blocks = (typed_messages.own_text(block) for block in PASTED_BLOCK.findall(text))
    return next((block for block in blocks if len(block) <= BRIEF_MIN_CHARS and not AGENT_OPENING.match(block) and
                 (OPENS_WITH_PR.match(block) or NAMES_PR_LINK.search(block) and not COPIED_TEXT.search(block))), own)


def _reports_a_result(text):
    """A worker's report that lost its label: it names a PR with a commit, PASS or READY (agent_sends.py). A file path holds no
    commit. 28 Dec 2026: "#12 abc1234: the text is ready, nothing pushed" stood as his words. Of 1,001 messages, 39 were reports."""
    import agent_sends
    return agent_sends.names_a_result(re.sub(r'\[Image #\d+\]|(?<!\S)[~/]\S+', ' ', text))


def _pasted_words(text):
    """He sent a pasted text that no agent wrote, shown at a PR or not."""
    import typed_messages
    return any((own := typed_messages.own_text(block)) and not AGENT_OPENING.match(own) for block in PASTED_BLOCK.findall(text))


# "I mean <link>" names the PR of the message before it; "also ..." without a number goes on about the PR just named.
MEANS = re.compile(r"\A\W*(?:(?:sorry|no|oh|ah)\W+)*(?:(?:i|that'?s|it'?s|this is)\s+)?(?:mean[ts]?|meant|for|about|on)?\W*"
                   r"(?:https?://\S+/pull/\d+\S*|#?\d{3,6})\W*\Z", re.I)
CARRIES_ON = re.compile(r"\A\W*(?:(?:ok(?:ay)?|oh)\W+)?(?:also|and|but|plus|or|then|it|that|this)\b", re.I)
FOLLOWS_S = 300
REPLIES_S = 3600  # a bare reply word belongs to an ask at most this old


def _reply_to(state, own, at):
    """The PR whose newest ask offered the word he now typed without a number ("it was better"), or ''. 24 Dec 2026: the ask
    for better, worse or same stood open after he had answered it."""
    if len(own.split()) > 8 or '?' in own or PR_MENTION.search(own):
        return ''
    said, now = ' ' + ' '.join(re.sub(r"[^\w' ]", ' ', own.casefold()).split()) + ' ', obligations_stamp(at)
    fits = [(stamp, n) for n, (stamp, words) in state['asks'].items() if 0 <= now-stamp <= REPLIES_S and any(f' {w.casefold()} ' in said for w in words)]
    return max(fits)[1] if fits else ''


def _follow_up(state, own, at):
    """`own` with the PR it belongs to, when the message only makes sense beside the one before it."""
    last, stamp, numbers = state.get('last'), obligations_stamp(at), _numbers(own) if PR_MENTION.search(own) else []
    near = last and 0 <= stamp - last['at'] <= FOLLOWS_S
    if near and numbers and not last['numbers'] and MEANS.match(own):
        own = f"#{numbers[-1]}\n{last['text']}"
    elif near and numbers == last['numbers'] and MEANS.match(own):
        return ''  # the same message, recorded twice
    elif near and not numbers and len(last['numbers']) == 1 and CARRIES_ON.match(own):
        numbers = last['numbers']
        own = f'#{numbers[0]}\n{own}'
    if own.strip():
        state['last'] = dict(at=stamp, text=own[:1000], numbers=numbers)
    return own


def _numbers(text):
    return list(dict.fromkeys(re.findall(r'(?:/pull/|(?<![\w/.-])#?)(\d{3,6})\b', text)))


def _turn_flush(state, streams, numbers=None, late=None):
    """Write the open questions down: all of them, those about one of `numbers` that already had a reply, or with `late`
    those older than ANSWER_OPEN_S at that time. No reply answers those, and one long chat held about 500 of them, which every
    reply was compared with (2026-12-24: the index of the newest chat never caught up)."""
    keep = []
    for q in state['open']:
        if (late - obligations_stamp(q['at']) > ANSWER_OPEN_S if late is not None else
                numbers is None or set(q['answers']) & set(numbers) and q['passed']):
            streams.append('turns', json.dumps([q['at'], q['cwd'], q['text'], q['answers'], q['worker'], q.get('answer_at', {}), q.get('full', {})]) + '\n')
        else:
            keep.append(q)
    state['open'] = keep


COMMON_WORDS = frozenset("""this that with from have then they when merge merged ready checks your what does will would should could there
    their these those here just like really actually also still some thing think about into only more than been were where which while make
    look want need sure okay because before after other them maybe very even being same""".split())


def _topic(text):
    """The words that carry a line's subject, without links, PR numbers and endings (trials = trial)."""
    words = re.findall(r"[a-z][a-z'-]{3,}", re.sub(r'https?://\S+', ' ', text.lower().replace('’', "'")))
    return {re.sub(r"(?:ing|ed|es|s)$", '', w) for w in words if w not in COMMON_WORDS and "'" not in w}


def table_answer(text, n, question, only):
    """The answer a status table of ours gave in PR n's row, as "his words → answer": the pair about this question."""
    for line in text.splitlines():
        if not line.lstrip().startswith('|') or n not in _numbers(line.split('|')[1] if line.count('|') > 1 else ''):
            continue
        pairs = [p.split('→', 1) for c in line.split('|')[2:] for p in re.split(r'<br>|(?<=[.?!”"])\s+(?=[^→]+→)', c) if '→' in p]
        fits = [(len(_topic(asked) & _topic(question)), said) for asked, said in pairs]
        best = max(fits, key=lambda row: row[0], default=(0, ''))
        return plain_line(best[1], ANSWER_KEPT) if best[0] else ''
    return ''


def _turn_reply(state, text, at):
    """A reply answers each open question whose PR it names, however many messages came between (2026-12-23: asked 09:44,
    answered 09:57 after 14 colleague messages, and shown as unanswered). The next reply may answer a one-PR question without
    the number. The first answer stays; the newest later line about that PR alone and the same topic (the correction) is kept
    beside it, a queue or status line is not."""
    for q in state['open']:
        for n, lines in q['answers'].items():
            only = len(q['answers']) == 1 and not q['passed']
            line = (plain_line(next((_with_list(text.splitlines(), l) for l in text.splitlines() if l.strip() and not ANSWER_SKIP.match(l)), ''),
                               ANSWER_KEPT) if q.get('reply') and not q['passed'] and not q.get('crossed') else  # the reply to his one word opens with what it means
                    order_report(text, n, only, q['text']) if q['order'] else
                    answer_for(text, n, only, q['text'], first=not q['passed'], earlier=lines[0] if lines else '',
                               direct=only and not q.get('crossed')))
            if not line and not lines and not q['order'] and not q['passed'] and '?' not in q['text']:
                line = order_report(text, n, False, q['text'])  # a wish is answered by what was done about it
            line = line or ('' if lines else table_answer(text, n, q['text'], only))
            if line and line not in lines and (not lines or not set(_numbers(line)) - {n}):
                q['answers'][n] = lines[:1] + [line]  # the line that decides
                full = q.setdefault('full', {})       # and all he was told with it
                full[n] = full.get(n, [])[:1] + [whole_answer(text, n, line, only, first=not q['passed'])]
                q.setdefault('answer_at', {})[n] = at
        q['passed'] = True


def _turn_step(state, e, streams):
    """One transcript entry: a typed prompt naming a PR opens a question, which stays open until he writes about that PR again."""
    import typed_messages
    kind, message = e.get('type'), e.get('message') or {}
    if e.get('isSidechain'):
        return state
    if kind == 'assistant':
        if message.get('stop_reason') == 'end_turn':
            text = typed_messages.part_text(message.get('content'))
            if text.strip():
                _turn_flush(state, streams, late=obligations_stamp(e.get('timestamp') or ''))
                _turn_reply(state, text, str(e.get('timestamp') or ''))
                for n, at, clock in promised_times(text, str(e.get('timestamp') or '')):
                    streams.append('times', json.dumps([n, at, clock]) + '\n')
                for n, asked in ({} if state['worker'] else asked_words(text)).items():
                    state['asks'] = dict(sorted({**state['asks'], n: [obligations_stamp(e.get('timestamp') or ''), asked[0]]}.items(),
                                                key=lambda row: -row[1][0])[:30])
                    streams.append('asks', json.dumps([str(e.get('timestamp') or ''), n, *asked, ask_question(text, n), *ask_details(text, n, asked[0])]) + '\n')
                for n in taken_back(text) if not state['worker'] else ():
                    streams.append('asks', json.dumps([str(e.get('timestamp') or ''), n, [], '', '', '', {}]) + '\n')
                state['said'] = [*state['said'], typed_messages._flat(text)][-SAID_KEPT:]
        return state
    text = None
    if kind == 'attachment':
        att = e.get('attachment') or {}
        origin = att.get('origin') if isinstance(att.get('origin'), dict) else {}
        if (att.get('type') == 'queued_command' and not att.get('isMeta') and att.get('commandMode') != 'task-notification'
                and origin.get('kind') not in ('task-notification', 'peer')):
            text = typed_messages._content_text(att.get('prompt') or '')
    elif (kind == 'user' and not e.get('isMeta') and not e.get('isCompactSummary') and typed_messages.typed_origin(e)):
        content = message.get('content')
        if isinstance(content, str):
            text = content
        elif isinstance(content, list) and not any(isinstance(x, dict) and x.get('type') == 'tool_result' for x in content):
            text = typed_messages.part_text(content)
    if text is None:
        return state
    if state['worker'] is None:
        state['worker'] = len(text) > BRIEF_MIN_CHARS or bool(BRIEF_MARKERS.search(text) or WORKER_OPENING.match(text))
    own = _own_words(text)
    if own and _reports_a_result(own) and _reports_a_result(typed_messages.strip_echoes(own, state['said'])):
        own = ''
    if not own and not state['worker'] and _pasted_words(text):
        state['last'] = None  # he spoke of something else: "and this also ..." goes on about that (28 Dec 2026)
    typed = typed_messages.own_text(text)
    answers = _reply_to(state, own, str(e.get('timestamp') or '')) if own and not state['worker'] else ''
    if answers:
        own = typed = f'#{answers}\n{own}'
    if typed and own and not state['worker'] and len(typed) <= TYPED_REPLY_CHARS:
        streams.append('typed', json.dumps([str(e.get('timestamp') or ''), typed]) + '\n')
    own = _follow_up(state, own, str(e.get('timestamp') or ''))
    if BRIEF_MARKERS.search(own):
        own = ''  # judged on the whole message: once our quoted lines are out, a brief can look like his words
    if own and not state['worker']:
        for q in state['open']:
            if set(_numbers(own)) != set(q['answers']):  # two messages in a row about one PR get one reply
                q['crossed'] = True  # the next plain "Yes" may answer this newer message
    whole = own
    own = typed_messages.strip_echoes(own, state['said']) if PR_MENTION.search(own) else ''
    if own and not PR_MENTION.search(own) and len(_numbers(whole)) <= 2 and whole.rstrip().endswith(own):
        own = ' '.join('#'+n for n in _numbers(whole)) + '\n' + own  # he quoted our line about the PR and wrote his words behind it
    if PR_MENTION.search(own):
        numbers = _numbers(own)
        _turn_flush(state, streams, numbers)
        state['open'].append({'at': str(e.get('timestamp') or ''), 'cwd': str(e.get('cwd') or ''), 'text': own[:HIS_MAX_CHARS],
                              'answers': {n: [] for n in numbers}, 'passed': False, 'worker': state['worker'],
                              'order': not his_ask(own[:HIS_MAX_CHARS], worker=state['worker']), 'reply': bool(answers)})
    return state


def _encoded(path):
    return re.sub(r'[^A-Za-z0-9]', '-', str(path))


def repo_transcripts(roots, days=45):
    """Every Claude transcript of the repository's checkouts and worktrees changed in the last `days` days."""
    base = Path.home() / '.claude' / 'projects'
    names = {_encoded(Path(r).resolve()) for r in roots}
    stems = {Path(r).resolve().name for r in roots[:1]}
    cutoff = time.time() - days * 86400
    found = []
    try:
        dirs = [d for d in base.iterdir() if d.is_dir()]
    except FileNotFoundError:
        return []
    for d in dirs:
        if d.name not in names and not any(name and d.name.startswith(name + '-') for name in names) \
                and not any(re.search(r'(?:^|-)' + re.escape(s) + r'(?:-|$)', d.name) for s in stems):
            continue
        for path in d.glob('*.jsonl'):
            try:
                if path.stat().st_mtime >= cutoff:
                    found.append(path)
            except OSError:
                continue
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def transcript_turns(path, max_backlog=None, *, budget_s=None, replies=None):
    """[(stamp, cwd, prompt, {pr: [first answer, newest later line]}, from a worker's terminal, {pr: time of the newest line},
    {pr: the same answers with all their lines})] for one transcript, incremental after the first read. `replies` also collects
    the reply words it asked him for and his short typed messages."""
    ti = __import__('typed_messages')._transcript_index()
    deadline = None if budget_s is None else time.monotonic()+budget_s
    options = dict(budget_s=budget_s) if budget_s is not None else {}
    state, streams = ti.fold(str(path), PR_TURNS_FOLD, PR_TURNS_VERSION, _turn_init, _turn_step, streams=('turns', 'asks', 'typed', 'times'),
                             max_bytes=max_backlog, **options)
    if deadline is not None and time.monotonic() >= deadline:
        raise ti.Deferred('question-history read is catching up')
    rows = []
    for line in streams.lines('turns'):
        if deadline is not None and time.monotonic() >= deadline:
            raise ti.Deferred('question-history read is catching up')
        try:
            rows.append(tuple(json.loads(line)))
        except ValueError:
            continue
    if replies is not None:
        for name in ('asks', 'typed', 'times'):
            replies.setdefault(name, []).extend(json.loads(line) for line in streams.lines(name))
    return rows + [(q['at'], q['cwd'], q['text'], q['answers'], q['worker'], q.get('answer_at', {}), q.get('full', {})) for q in state['open']]


def prompt_prs(text, root, wanted, repo=None):
    """PR numbers a typed prompt names: #N, PR N, this repo's PR URL, or a bare number that is an inventory PR."""
    import obligations
    text = re.sub(r'(?i)\bhttp://(?=github\.com/)', 'https://', text)  # as he pasted it on 2026-12-23
    refs = obligations.user_pr_refs(text, root, repo) & wanted
    stripped = obligations._strip_quoted(text)
    bare = {n for n in re.findall(r'(?<![\w/#.-])(\d{3,6})(?![\w/.-])', re.sub(r'https?://\S+', ' ', stripped))}
    return refs | (bare & wanted)


def _mentions(line, n):
    return bool(re.search(r'(?<![\w/.-])#?' + n + r'(?![\d])|/pull/' + n + r'(?!\d)', line))


def plain_line(text, limit=240):
    """One readable line: markdown links reduced to their label, PR URLs to #N, emphasis and bullets removed, secrets refused."""
    import decision_ledger, human_record
    from urllib.parse import urlsplit
    text = re.sub(r'\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)', r'\1', text or '')
    def link_label(match):
        url = match[0].rstrip('.,;:!?)]}')
        suffix = match[0][len(url):]
        pr = re.match(r'https?://github\.com/[\w.-]+/[\w.-]+/pull/(\d+)(?:\b|/)', url, re.I)
        try:
            label = '#'+pr[1] if pr else urlsplit(url).hostname or 'link'
        except ValueError:
            label = 'link'
        return label+suffix
    text = re.sub(r'https?://[^\s<>]+', link_label, text, flags=re.I)
    text = re.sub(r'<br>\s*•?', ' · ', text)
    text = re.sub(r'^\s*(?:[-*•]|\d+[.)])\s+', '', text)
    text = ' '.join(text.replace('**', '').replace('`', '').split())
    if not text or decision_ledger.sensitive(text) or human_record._SENSITIVE.search(text) or re.search(r'[A-Za-z0-9_-]{40,}', text):
        return ''
    return text if len(text) <= limit else text[:limit - 3].rsplit(' ', 1)[0] + '…'


ANSWER_SKIP = re.compile(r'^\s*(?:\*\*)?(?:#{1,6}\s|\||<|>|```|Still open|Action needed|No action needed|Your part|Nothing needed|Priority:|Needs you\b|Questions\b|Your call\b|'
                         r'You can archive|PR status|Coverage:)', re.I)


# He dictates, so a question often has no question mark: "so does this not interfere with that". An order or a remark is none.
QUESTION = re.compile(r"\?|\b(?:does|do|did|is|are|was|were|has|have|should|can|could|would|will|isn'?t|aren'?t|doesn'?t|don'?t)\s+"
                      r"(?:this|that|these|those|it|we|i|you|they|there|he|she|the)\b|(?:^|[.,;\n]\s*)(?:what|which|why|how|when|where|who)\b", re.I)


# What he wants changed is a question to the team too ("the wide view is broken"). A bare order (merge, hold, let me test) is none.
REMARK = re.compile(r"\b(?:i think|should|broken|wrong|confusing|instead|regress\w*|(?<!to )ensure|make sure|redesign|copy|fix|add|"
                    r"remove|change|same|(?:doesn'?t|isn'?t|didn'?t) (?:\w+ )?(?:look|show|work|fit|load|see)\w*|too (?:wide|big|small|long|slow|low|high|cold)|use \w+ to)\b|\bno sense\b", re.I)

WANTS_TO_TEST = re.compile(r'\bi (?:\w+ )?(?:should|want|would like|need)\b.{0,20}\b(?:test|try|see)\b', re.I)


def his_words(prompt, worker=False):
    """True for words of his own, a bare order included. An agent's message and a brief are not."""
    import human_record, typed_messages
    return not (len(prompt) > (BRIEF_MIN_CHARS if worker else HIS_MAX_CHARS) or BRIEF_MARKERS.search(prompt) or not typed_messages.own_text(prompt)
                or _reports_a_result(prompt) or human_record.is_brief(prompt, native=False))


def his_ask(prompt, *, worker=False):
    """True for his own question or change request. An agent's message, a brief and a bare order are not one."""
    if not his_words(prompt, worker):
        return False
    if worker and (not QUESTION.search(prompt) or re.match(r'\W*(?:orchestrator|reviewer)\b\s*[,:]', prompt, re.I)):
        return False  # in a worker's terminal another agent addresses it by its role
    return bool(QUESTION.search(prompt) or REMARK.search(prompt) and not WANTS_TO_TEST.search(prompt))


HIDDEN = '(his words hold a secret, so they are not printed)'


def his_text(prompt):
    """His whole message on one line: links to a PR become #N, pictures go, nothing is picked or cut (Simon, 24 Dec 2026:
    "I want the verbatim questions and answers")."""
    text = re.sub(r'(?:\s*[\u2500-\u257f]\s*)+', ' ', re.sub(r'\[Image #\d+\] ?', '', prompt))  # the lines of a table copied from the terminal
    skills = []
    def keep(match):  # a long skill name reads as a secret
        skills.append(match[0])
        return f'\u27e6{len(skills)-1}\u27e7'
    text = plain_line(re.sub(r'(?<!\S)/[a-z][\w-]*(?::[\w-]+)?(?!\S)', keep, text), len(text)+1)
    return re.sub(r'\u27e6(\d+)\u27e7', lambda m: skills[int(m[1])], text) or (HIDDEN if prompt.strip() else '')


PR_NAMED = re.compile(r'(?:/pull/|(?<![\w/&])#|\bPR\s+#?)(\d{3,6})\b', re.I)
ABOUT_ALL = re.compile(r'\b(?:all|both|any|none|each|neither) of (?:them|these|those)\b', re.I)


def his_part(prompt, n, named=()):
    """What a message about several PRs says on PR n: the sentences that name it and those that belong to them (28 Dec 2026: one
    message about four PRs stood whole in four rows). A sentence without a number goes on about the PR just named; where he
    writes the number at the end, it leads to the next one. Words before the first number, and "all of them", are about each."""
    about = lambda text: set(PR_NAMED.findall(text)) | set(_numbers(text)) & set(named)
    lines = [[p for p in re.split(r'(?<=[?.!])\s+', line) if p.strip()] for line in prompt.splitlines() if line.strip()]
    opening = next((p for pieces in lines for p in pieces if about(p)), '')
    if len(about(prompt)) < 2 or n not in about(prompt):
        return prompt
    leads = not re.match(r'\W*(?:PR\s+)?#?\d{3,6}\b|\W*(?:/[a-z][\w:-]*\s+)*https?://', opening, re.I)
    current, kept = None, []
    for pieces in lines:
        mine = []
        for at, piece in enumerate(pieces):
            later = next((about(p) for p in pieces[at:] if about(p)), None)
            numbers = about(piece) or (later if later and (leads or not current) else current)
            current = about(piece) or current
            if not numbers or n in numbers or ABOUT_ALL.search(piece):
                mine.append(piece)
        kept += [' '.join(mine)] if mine else []
    return '\n'.join(kept)


def question_for(prompt, n, *, verbatim=False, named=()):
    """The prompt's own words about PR n: its question sentences naming n, else its sentence naming n. Verbatim: all he said on it."""
    if verbatim:
        whole = his_text(prompt)
        return whole if whole == HIDDEN else his_text(his_part(prompt, n, named))
    prompt = re.sub(r'(?<!\S)/[a-z][\w-]*(?::[\w-]+)?(?!\S)', '', prompt)  # a skill he named: its long name read as a secret
    prompt = re.sub(r'\[Image #\d+\] ?', '', prompt)
    parts = [p.strip() for p in re.split(r'(?<=[?.!])\s+|\n+', prompt) if p.strip()]
    named = [p for p in parts if _mentions(p, n)]
    questions = [p for p in parts if '?' in p]
    alone = [i for i, p in enumerate(parts) if _mentions(p, n) and set(_numbers(p)) == {n} and i]
    if alone and len(set(_numbers(prompt))) > 1:
        pick = parts[alone[0]:alone[0]+2]  # a message about several PRs: the sentence about this one alone, and the next
        if len(pick) > 1 and set(_numbers(pick[1])) - {n}:
            pick = pick[:1]
    elif named and re.fullmatch(r'\W*(?:https?://\S+|#?\d+)\W*', named[0]) and len(parts) > 1:
        pick = named[:1] + (questions[:2] or parts[parts.index(named[0])+1:][:1])  # the link stands alone on its line
    elif named and any('?' in p for p in named):
        pick = [p for p in named if '?' in p]
    elif named and questions:
        # "2408 What countdown choice?": the number opens the message, the question follows it.
        pick = named[:1] + questions[:2]
    else:
        pick = named[:1] or parts[:1]
        for part in parts[parts.index(pick[0])+1:] if pick else ():
            if len(re.sub(r'https?://\S+|#\d+', '', ' '.join(pick))) >= 60:
                break
            pick = [*pick, part]  # a dictated remark is cut into short pieces: keep enough to know what he meant
    return plain_line(' '.join(dict.fromkeys(pick)), 220)  # the compact label of the details; the tables show all his words


DIRECT_ANSWER = re.compile(r"\A(?:[^\w]*(?:PR )?#\d+(?: \([^)]*\))?[^\w]*)?(?:yes|no|yay|nay|agreed|you'?re right|right|correct|neither|both|"
                           r"not yet|sorry|noted)\b", re.I)

# How the work is run, or a question back to him: never an answer about the change itself.
HOUSEKEEPING = re.compile(r"\bbackground (?:job|task)\b|\bstalled\b|\bgo(?:es)? idle\b|\b(?:worker|agent) was closed\b|"
                          r"^[\W\d]*(?:should|shall|may|can) (?:i|we)\b", re.I)


ORDER_STATE = re.compile(r"\b(?:merge[ds]?|merging|merge queue|queued|(?:is|goes|went|now) live|deploy\w*|on hold|held|holding|closed|done|"
                         r"ordered|changed|removed|added|built|building|dropped|wait(?:s|ing)|blocked|conflicts?|fixed|posted|told|sent|stays?)\b", re.I)
NOT_DONE = re.compile(r"\b(?:not|isn'?t|hasn'?t|haven'?t|until|once|will|I'?ll|being|queued|queue|in line|wait\w*|building|blocked|conflicts?|"
                      r"ordered|next|goes|merging|deploying|holding|still|now working|working on|ready to|needs? your)\b", re.I)
# An order to merge or deploy is reported by a merge state only, and only a finished one makes it done.
MERGE_ORDER = re.compile(r"(?<!don't )(?<!dont )(?<!not )\b(?:merge|deploy|ship)\b", re.I)
MERGE_STATE = re.compile(r"\b(?:merge[ds]?|merging|queued?|live|deploy\w*|on hold|held|blocked|conflicts?)\b", re.I)
MERGE_DONE = re.compile(r"\b(?:merged|deployed|(?:is|are|went|goes|now) live)\b", re.I)


def _body(reply):
    """A reply without the block that asks him."""
    return re.split(r'(?m)^(?:#{1,4}\s+|\*\*)?(?:Needs you|Questions|Your call|Still open)\b', reply or '', maxsplit=1)[0]


def order_report(reply, n, only, order=''):
    """What a delivered reply says became of his order about PR n: its line naming n with a state word, else (a first reply
    to a one-PR order) a line naming no PR."""
    body = _body(reply)
    state = MERGE_STATE if MERGE_ORDER.search(order.replace('’', "'")) else ORDER_STATE
    lines = [l for l in body.splitlines() if l.strip() and not ANSWER_SKIP.match(l) and not HOUSEKEEPING.search(l)
             and not REPLY_TOKEN.search(l) and state.search(l) and len(re.findall(r'[A-Za-z]{2,}', l)) > 2]
    return plain_line(_with_list(body.splitlines(), next((l for l in lines if _mentions(l, n)), '') or
                                 next((l for l in lines if only and not _numbers(l)), '')), ANSWER_KEPT)


def _with_list(lines, line):
    """A line that ends in a colon answers nothing by itself: the short list under it is the answer."""
    if not line.rstrip(' *_').endswith(':') or line not in lines:
        return line
    under = []
    for item in lines[lines.index(line)+1:]:
        if not item.strip() and not under:
            continue
        if not re.match(r'\s*(?:[-*•]|\d+[.)])\s', item) or len(under) == 3:
            break
        under.append(re.sub(r'^\s*(?:[-*•]|\d+[.)])\s+', '', item))
    return ' '.join([line, *under])


LIST_ITEM = re.compile(r'\s*(?:[-*•]|\d+[.)])\s')
OPENS_WITH = re.compile(r"\W*(?:[\w ,:()'’-]{0,30}:\W*)?(?:PR\s+)?#(\d{3,6})\b")  # "- **Ready:** #12, #13 ...", "- 18:30: #12"
ASIDE = re.compile(r'\W*(?:separately|by the way|unrelated)\b', re.I)  # what follows is about something else
CUT_NOTE = ' (cut here, the rest stands in the chat)'


def whole_answer(reply, n, line, only, *, first=True):
    """`line` with the lines of the reply that belong to it, joined (28 Dec 2026: an answer showed its first line only). The reply
    to a one-PR question is the answer up to where it turns to another PR. Else the answer is its line and the list under it, in
    a first reply also the plain paragraphs behind it."""
    lines = [l for l in _body(reply).splitlines() if l.strip()]
    plain = lambda l: plain_line(l, len(l)+1)
    at = next((i for i, l in enumerate(lines) if plain(l) and line.startswith(plain(l)[:200])), None)
    if at is None:
        return line  # the cell of a table is whole
    unlinked = [re.sub(r'\[([^\]]+)\]\([^)\s]*\)', r'\1', l) for l in lines]
    other = lambda i: (m := OPENS_WITH.match(unlinked[i])) and m[1] != n and not _mentions(unlinked[i], n)
    depth = lambda i: (bool(LIST_ITEM.match(lines[i])), len(lines[i])-len(lines[i].lstrip()))
    start, end = at, at+1
    if only:
        while start and not other(start-1):
            start -= 1
        above = depth(start-1) if start else None
        while above and start < at and depth(start) > above:
            start += 1  # the list under the other PR's line
        while end < len(lines) and not other(end) and not ASIDE.match(lines[end]):
            end += 1
    else:
        while end < len(lines) and not other(end) and not ANSWER_SKIP.match(lines[end]) and (
                depth(end) > depth(at) or first and not depth(at)[0] and not depth(end)[0] and not lines[end].startswith('**')):
            end += 1
    kept = [l for i, l in enumerate(lines[start:end], start) if i == at or not ANSWER_SKIP.match(l) and not HOUSEKEEPING.search(l)]
    shown, text = [plain(l) for l in kept], ''
    for part in filter(None, shown):
        text += (' ' if text[-1:] in '.:!?;,…' else ' · ') * bool(text) + part
    if not plain(text):
        return line
    if len(text) > ANSWER_KEPT:
        return sentence_excerpt(text, ANSWER_KEPT-len(CUT_NOTE)) + CUT_NOTE
    return text + CUT_NOTE * (not all(shown))  # a line that looks like a secret is left out


def answer_for(reply, n, only, question='', *, first=True, earlier='', direct=False):
    """The delivered reply's answer about PR n: its prose line naming n, else (one-PR prompt) a prose line naming no PR.
    With the question given, only a line that fits it counts: a plain yes or no in the first reply, else shared subject words
    (one in the first reply, two in a later one; a short follow-up may share one with the `earlier` answer).
    No fitting line means no answer (2026-12-24: a line about a preview's tunnel stood as the answer). With `direct` nothing of
    his came between: a reply that opens with yes, no or agreed answers him without repeating his subject."""
    lines = [l for l in _body(reply).splitlines() if l.strip() and not ANSWER_SKIP.match(l)]
    reply_only = re.compile(r'^[\s>*_-]*(?:reply|say)\b', re.I)
    named = [l for l in lines if _mentions(l, n)]
    prose = [l for l in named if not reply_only.match(l)]
    # A one-PR prompt may be answered without the number, never by a line about another PR.
    others = [l for l in lines if not re.search(r'(?<![\w/.-])#\d{3,6}\b|/pull/\d+', l) and not reply_only.match(l)]
    if question:
        prose = [l for l in prose if not HOUSEKEEPING.search(l)]
        others = [l for l in others if not HOUSEKEEPING.search(l)]
        subject, fits = _topic(question), []
        for l in prose + (others if only else []):
            text, names_it = plain_line(full := _with_list(lines, l), len(full)+1), l in prose
            if first:
                opens, shared = bool(DIRECT_ANSWER.match(text)), len(_topic(text) & subject)
                fit = shared >= (1 if names_it or opens and full == l else 2) or opens and (names_it or direct and l == lines[0])
            else:  # one sentence of a later reply must carry the subject, not words scattered over a status line
                opens, shared, fit = False, 0, False
                # Neither a cut list line nor a sentence that asks for his word answers him.
                sentences = re.split(r'(?<=[.?!])\s+', l) if text[-1:] in '.!?)' else []
                for about in (_topic(plain_line(x, len(x)+1)) for x in sentences if not REPLY_TOKEN.search(x)):
                    count = len(about & subject)
                    follow_up = earlier and count and 2 <= len(about & (subject | _topic(earlier))) >= .4 * len(about)
                    corrects = count and re.search(r'\b(?:correction|corrected|i was wrong)\b', l, re.I)
                    fit, shared = fit or count >= 2 or bool(follow_up or corrects), max(shared, count)
            if fit:
                fits.append((opens, shared, l))
        return plain_line(_with_list(lines, max(fits, key=lambda row: row[:2])[2]), ANSWER_KEPT) if fits else ''
    pick = (prose or (others if only else []) or named or [''])[0]
    return plain_line(pick, ANSWER_KEPT)


def changed_since(since, stamp, answers, answer_at):
    """True when the message or one of its answers is newer than `since`. An answered row without the time of its answer
    (written before 24 Dec 2026) counts for two days."""
    times = [obligations_stamp(at) for at in (answer_at or {}).values()]
    return obligations_stamp(stamp) >= (since if times or not answers else since - 2*86400) or any(at >= since for at in times)


def transcript_history(roots, wanted, *, budget=60.0, days=45, max_backlog=None, progress=None, replies=None, waiting=None,
                       since=None):
    """{pr: [question rows]} from every repository transcript, plus how many transcripts stayed unread. `waiting` is a list
    that holds the last change of each chat still unread: a chat older than a PR cannot name it (24 Dec 2026). With `since`
    only the chats changed after that time are read, the newest first."""
    import agent_sends
    wanted = set(map(str, wanted))
    found = {n: [] for n in wanted}
    if not wanted or not roots:
        return found, 0
    root = Path(roots[0])
    accepted = [Path(r).resolve() for r in roots]
    deadline = time.monotonic() + budget
    try:
        paths = repo_transcripts(roots, days)
    except OSError:
        return found, 1  # the chats folder could not be read: unknown, never "none"
    def modified(path):
        try:
            return path.stat().st_mtime
        except OSError:
            return time.time()  # its age is unknown: it may name every PR
    if since is not None:
        paths = [path for path in paths if modified(path) >= since]
    if progress or since is not None:
        # The background reader publishes useful recent answers before an old cold index can hold it.
        paths = sorted(paths, key=modified, reverse=True)
    ages = {path: modified(path) for path in paths} if waiting is not None else {}
    skipped = []
    def still(index):
        if waiting is not None:
            waiting[:] = [ages[path] for path in skipped + paths[index+1:]]
    unread = 0
    repo = __import__('obligations')._repo_url(root)  # once: a Git call per message made a table take 101 s (24 Dec 2026)
    last_published = time.monotonic()
    last_read_at = None
    for index, path in enumerate(paths):
        if time.monotonic() >= deadline:
            unread += 1
            skipped.append(path)
            continue
        try:
            options = dict(budget_s=max(0, deadline-time.monotonic())) if progress or since is not None else {}
            if replies is not None:
                options['replies'] = replies
            turns = transcript_turns(path, max_backlog, **options)
        except Exception:  # A busy or unreadable index leaves that transcript unread, never the inventory.
            unread += 1
            skipped.append(path)
            continue
        last_read_at = time.time()
        for stamp, cwd, prompt, answers, *worker in turns:
            if since is not None and not changed_since(since, stamp, answers, (worker[1:] or [None])[0]):
                continue  # the saved read holds it
            asked = his_ask(prompt, worker=any(worker[:1]))
            if not (asked or not any(worker[:1]) and his_words(prompt)) or agent_sends.noted(prompt, obligations_stamp(stamp)):
                continue  # the second: an agent's send that lost its label (bin/agent_sends.py)
            try:
                here = Path(cwd).resolve() if cwd else None
            except OSError:
                here = None
            if here is None or not any(here == r or r in here.parents for r in accepted):
                continue
            named = prompt_prs(prompt, root, wanted, repo)
            for n in named:
                q = question_for(prompt, n)
                if not q:
                    continue
                a, later = [*answers.get(n, []), '', ''][:2]
                part, whole = question_for(prompt, n, verbatim=True, named=named), his_text(prompt)
                found[n].append(dict(q=q, verbatim_q=part, **(dict(message=whole) if whole != part else {}),
                                    a=a, later=later, full=(worker[2:] or [{}])[0].get(n, []), at=obligations_stamp(stamp),
                                    answer_at=obligations_stamp((worker[1:] or [{}])[0].get(n)), corrected=bool(
                    re.search(r'\b(?:correction|corrected|actually)\b', a, re.I)), verified=bool(a),
                                    source='session' if asked else 'said'))
        if progress and time.monotonic()-last_published >= 5:
            still(index)
            progress(found, unread+len(paths)-index-1, read_at=last_read_at)
            last_published = time.monotonic()
    still(len(paths))
    if progress:
        progress(found, unread, read_at=last_read_at)
    return found, unread


# --- The exact words he can reply with ---------------------------------------------------------------
# Two places hold them: the orchestrator's standing list of open asks (the newest questions-*.md among the worker
# reports) and the orchestrator's own replies. Both are read as text, and nothing here gives an order.
TYPED_REPLY_CHARS = 300  # a reply word stands in a short message
REPLY_WORDS_DAYS = 7     # an older ask is stale, like an older PR
REPLY_TOKEN = re.compile(r"`([A-Za-z][\w ',#+-]{1,60})`(\s*\((?:rec|recommended|my pick)\b)?")
ASKS_HIM = re.compile(r"\breply\b|\byour call\b|\brecommend|\(rec\b|\bpick\b|\bwaits? for\b|\bstill open\b|`\s*(?:/|or)\s*`", re.I)
CODE_WORD = re.compile(r'\A(?:(?:gh|git|npm|npx|sudo|python3?)\b|[\da-f]{7,40}\Z|[\w+]+(?:-[\w+]+)+\Z)|_', re.I)  # a command, commit or slug
SAYS_WHAT = re.compile(r'`(?:\s*\((?:rec|recommended|my pick)\b[^)]*\))?\s*:')  # "`yes` (rec): it merges tonight"
SETTLED = re.compile(r"\b(?:noted|recorded|queued|in the queue|already|is merged|was merged)\b", re.I)
NOTHING_NEEDED = re.compile(r'\bnothing (?:is )?needed\b|\bstill working on\b', re.I)


CLOCK = re.compile(r"\b(?:ETA|by|about|around|before|until|at)\s+~?((?:\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*,? )?)([01]?\d|2[0-3]):([0-5]\d)\b", re.I)
READY_WORD = re.compile(r"\b(?:ready|done|finish\w*|build|live|merg\w*|test\w*|walk|film\w*|preview|ETA|expect\w*|deploy\w*)\b", re.I)


def promised_times(text, at):
    """[(pr, time of the reply, time it named)]: "ready about 23:40" on a line about one PR, only when still ahead at that time."""
    stamp, found = obligations_stamp(at), []
    for line in text.splitlines() if stamp else ():
        clock, numbers = CLOCK.search(line), list(dict.fromkeys(_numbers(REPLY_TOKEN.sub('', line))))
        if not clock or len(numbers) != 1 or not READY_WORD.search(line):
            continue
        said = datetime.fromtimestamp(stamp).astimezone()
        try:
            day = datetime.strptime(f"{clock[1].strip(' ,').title()} {said.year}", '%d %b %Y') if clock[1] else said
            due = said.replace(month=day.month, day=day.day, hour=int(clock[2]), minute=int(clock[3]), second=0, microsecond=0)
        except ValueError:
            continue
        if not clock[1] and due < said and said-due > timedelta(hours=12):
            due += timedelta(days=1)  # "about 00:30", said at 23:50
        if due > said:
            found.append((numbers[0], stamp, due.timestamp()))
    return found


def _add_words(found, numbers, tokens, pick=''):
    """Give each PR the words that name it, and the words that name no PR."""
    for n in numbers:
        own = [w for w in tokens if not set(_numbers(w)) - {n}]
        if own:
            words, chosen = found.get(n, ([], ''))
            chosen = chosen or next((w for w in own if w == pick), '')
            found[n] = (list(dict.fromkeys([*words, *own])), chosen)


def asked_words(text):
    """{pr: (reply words, recommended word)} from one reply or list: the marked words on a line that asks for them."""
    found = {}
    for line in text.splitlines():
        tokens = [(m[1].strip(), bool(m[2])) for m in REPLY_TOKEN.finditer(line)]
        tokens = [(w, rec) for w, rec in tokens if not CODE_WORD.search(w) and len(w.split()) <= 6]
        words = [w for w, _ in tokens]
        numbers = list(dict.fromkeys(n for w in words for n in _numbers(w)))
        opens = numbers and re.match(r'\s*(?:[-*]|\d+[.)])\s+`', line)  # "- `hold 12`: ..." under its question
        # "`close 12`: ..., the page is live already" says what a reply does. Only the words before the replies can settle an ask.
        head = line[:REPLY_TOKEN.search(line).start()] if tokens else ''
        settled = SETTLED.search(head if '?' in head and SAYS_WHAT.search(line) else line)
        if not tokens or line.lstrip().startswith('>') or settled or not (opens or ASKS_HIM.search(line)):
            continue
        if not numbers:
            numbers = _numbers(REPLY_TOKEN.sub('', line))[:1]  # "#12 card: `low` / `high`": the line opens with its PR
        pick = next((w for w, rec in tokens if rec), '')
        advised = re.search(r'\brecommend(?:ed)?:?\s+`([^`\n]+)`', line, re.I)
        if not pick and (advised or re.search(r'\bI recommend (?:yes|merging)\b', line, re.I)):
            pick = advised[1].strip() if advised else words[0]
        _add_words(found, numbers, words if len(numbers) == 1 else [w for w in words if _numbers(w)], pick)
    return found


def taken_back(text):
    """The PRs that a reply of ours says not to merge yet without asking about them: the older ask is off (28 Dec 2026)."""
    said = {n for line in text.replace('\u2019', "'").splitlines() if NOT_YET.search(line) and len(set(_numbers(line))) == 1 for n in _numbers(line)}
    return sorted(said - set(asked_words(text))) if said else []


def _says_something(text):
    """False for what a line keeps once its reply words are taken out, such as "· / ?"."""
    return len(re.findall(r'[A-Za-z]{2,}', text or '')) > 1


TABLE_RULE = re.compile(r'\s*\|[\s:|-]*-[\s:|-]*\Z')
ASK_LABEL = re.compile(r'\W*(?:your (?:part|call)|still open|action needed)\b(?:,[^?:]*)?\W*', re.I)  # it heads the ask, and asks nothing


def _cells(line):
    return [c.strip() for c in re.split(r'(?<!\\)\|', re.sub(r'\A\s*\||(?<!\\)\|\s*\Z', '', line))]


def ask_question(text, n):
    """The words that put the choice about PR n to him: the line's own question, else the line above its reply words. In a table
    without a question: what the row says beside the PR, and our pick."""
    lines, before, header = text.splitlines(), '', []
    for at, line in enumerate(lines):
        if TABLE_RULE.match(line) and at:
            header = _cells(lines[at-1])
        tokens = [m[1] for m in REPLY_TOKEN.finditer(line)]
        if tokens and (n in _numbers(' '.join(tokens)) or n in _numbers(line)) and n in asked_words(line):
            if line.lstrip().startswith('|'):
                # A row of a status table: only the cell that offers the words asks him. The others quote his own questions.
                row = _cells(line)
                cells = [re.split(r'→|<br>', c)[-1] for c in row if REPLY_TOKEN.search(c)]
                line = next((c for c in cells if not re.match(r'[\s·]*(?:Q|You(?: said)?):', c)), '')
                if n in _numbers(row[0]) and not REPLY_TOKEN.search(row[0]) and not re.match(r'\W*PR #', row[0]):
                    # "| #12: save the choice | Merge, it's urgent | `yes 12` |" under "| What | My pick | Reply |"
                    said = [re.sub(r'^\W*#?\d+\W*', '', plain_line(row[0], 400))]
                    said += [f'{name}: {plain_line(c, 200)}' for name, c in zip(header, row) if re.search(r'\bpick\b', name, re.I) and _says_something(c)]
                    before = '. '.join(x.rstrip('.') for x in said if _says_something(x))
            own = plain_line(re.sub(r'\bReply\b.*', '', REPLY_TOKEN.sub('', line)), 400)
            asked = [x for x in re.split(r'(?<=[.?!])\s+', own) if x.endswith('?')]
            asked = [x for x in asked if _says_something(x)]
            return (asked[-1] if asked else before).strip(' :')
        if line.strip() and not tokens:
            before = plain_line(line, 200)
            before = before if re.search(r'[?:]\W*$', line) and not ASK_LABEL.fullmatch(before) else ''
    return ''


# "A row stands on its own" (Simon, 24 Dec 2026, on a row that offered only "build it"): the question, what to look at and what
# each reply does. These replies mean the same on every PR.
KNOWN_REPLIES = ((r'merge(?: #?\d+)?', 'goes live once its checks pass'), (r'close(?: #?\d+)?', 'is dropped, members keep what they have now'),
                 (r'(?:hold|wait|later|not yet|leave(?= #?\d))(?: #?\d+)?', 'stays open, nothing goes live'), (r'changes?(?: #?\d+)?', 'you say what should change'),
                 (r'done|tested', 'you have tested it'), (r'keep(?: #?\d+)?', 'stays open and is finished'))
from outbound_message import LOOK_CHOICE as ABOUT_LOOKS  # one pattern for the tables and for a question in chat
A_REASON = re.compile(r"\b(?:because|since|already|no longer|replaced|covered|instead|only|nobody|never|still|while|not|isn't|0|without)\b", re.I)
A_LINK = re.compile(r'\[([^\]]+)\]\(((?:https?|file)://[^)\s]+)\)|((?:https?|file)://[^\s<>|)`]+)|(?<![\w:/])((?:~|/[\w.-]+)/[^\s<>|)`]+)')


def ask_details(text, n, words):
    """(what to look at, {reply word: what it does}) as this text states them, on the lines that offer the words or name the PR."""
    look, effects = '', {}
    for line in text.splitlines():
        for w in words:
            hit = re.search(r"(?:`|\*\*|[‘'\"“])" + re.escape(w) + r"(?:`|\*\*|[’'\"”])\**(?:\s*\((?:rec|recommended|my pick)\b[^)]*\))?\s*([:=(])\s*(?!(?:rec|recommended|my pick)\b)"
                            r"((?:(?!`|\*\*|‘|<br>|\|).)+)", line)
            said = plain_line(re.sub(r'(?<!\()https?://\S+', '', hit[2].split(')')[0] if hit[1] == '(' else hit[2]), 300).rstrip(' ,;/').removesuffix(' or').rstrip(' ,;.') if hit else ''
            if _says_something(said):
                effects.setdefault(w, said)
        if look or not (n in _numbers(line) or any(m[1] in words for m in REPLY_TOKEN.finditer(line))):
            continue
        for m in A_LINK.finditer(line):
            url = (m[2] or m[3] or m[4]).rstrip('.,;')
            here = m[4] and url or url.startswith('file://') and unquote(urlsplit(url).path)
            if re.search(r'/pull/\d+/?\Z|linear\.app/', url) or here and not Path(here).expanduser().exists():
                continue  # the PR's own page shows no picture, and a file that is gone shows nothing
            look = f"[{cell(m[1])}]({url})" if m[2] else f'[picture or page]({url})' if m[3] else url
            break
    return look, effects


def ask_gaps(ask):
    """What this ask still lacks before he can decide on it, in plain words. Empty when the row stands on its own."""
    words, question, about = ask['words'], ask.get('question') or '', ask.get('about') or ''
    known = [w for w in words if any(re.fullmatch(p, w, re.I) for p, _ in KNOWN_REPLIES)]
    own = [w for w in words if w not in known]
    gaps = []
    if own and len(re.findall(r"[A-Za-z][\w'-]+", question or about)) < 4:
        gaps.append('the question in plain words')
    advised = ask.get('pick') or words[0]
    if re.match(r'close\b', advised, re.I) and not A_REASON.search(f"{question} {about} {(ask.get('effects') or {}).get(advised, '')}"):
        gaps.append('why to close it')
    # "Look at:" is the label of a line in the list, not a question about looks.
    if own and ABOUT_LOOKS.search(re.sub(r'\blook at\b', '', ' '.join([question, about, *own]), flags=re.I)) and not ask.get('look'):
        gaps.append('a picture or preview')
    gaps += [f'what ‘{w}’ does' for w in own if w not in (ask.get('effects') or {})]
    return gaps


def bare_ask(ask):
    """Nothing but reply words of its own: "build it" (24 Dec 2026). He cannot decide on it, so it stays off his table. Every other
    ask reaches him with what is there, and the row names what is missing (28 Dec 2026: 13 rows were held back)."""
    return not (_says_something(ask.get('question')) or _says_something(ask.get('about')) or any(reply_effect(w, ask.get('effects') or {}) for w in ask['words']))


def reply_effect(word, effects):
    return effects.get(word) or next((text for pattern, text in KNOWN_REPLIES if re.fullmatch(pattern, word, re.I)), '')


def standing_asks(repo, reports_dir=None):
    """{pr: dict(words, pick, left, at, since)} from the newest standing list that names this repository's PRs."""
    reports = Path(reports_dir) if reports_dir else Path.home() / '.local' / 'state' / 'agents' / 'worker-reports'
    try:
        files = sorted(((f.stat().st_mtime, f) for f in reports.glob('questions-*.md')), reverse=True)
        at, text, path = next((at, text, f) for at, f in files if time.time() - at <= REPLY_WORDS_DAYS * 86400
                              for text in [f.read_text(errors='replace')] if f'github.com/{repo}/pull/'.casefold() in text.casefold()
                              and '**You:** ' not in text)  # a copy of our own print holds no asks (28 Dec 2026: it hid the list)
        since = getattr(path.stat(), 'st_birthtime', at)
    except StopIteration:
        return {}
    found, left, columns, idle, questions, abouts, details = {}, {}, [], False, {}, {}, {}
    rows = text.splitlines()
    for line, below in zip(rows, rows[1:]+['']):
        if line.startswith('#'):
            columns, idle = [], bool(NOTHING_NEEDED.search(line))
        if not line.startswith('|'):
            columns = [] if not line.strip() and not idle else columns
            for n, (words, pick) in asked_words(line).items():
                left.pop(n, None)
                found[n] = (words, pick)  # a later line replaces the earlier ask
                questions[n], details[n] = ask_question(line, n), ask_details(line, n, words)
                abouts[n] = re.sub(r'^\W*#?\d+\W*', '', plain_line(re.split(r'`|: ', re.sub(r'https?://\S+', '', line))[0], 400))
            continue
        cells = _cells(line)
        if any(c.casefold() in ('reply', 'pr') for c in cells) or TABLE_RULE.match(below):  # any other table asks nothing
            columns = [c.casefold() for c in cells]
            continue
        subject = next((_numbers(c) for c in cells if re.search(r'#\d{3,6}\b|/pull/\d+', c)), [])
        if idle:
            for n in subject[:1]:
                found.pop(n, None)
                left[n] = plain_line(cells[-1])
            continue
        if columns and columns[0] != 'reply':
            continue
        if re.search(r'\]\(|https?://', cells[0]):  # a link, so a note about that PR: its address was cut into reply words
            for n in subject[:1]:
                found.pop(n, None)
            continue
        words = [w.strip(' *`') for w in re.split(r'\s*/\s*|,\s*(?=\*\*)', cells[0]) if w.strip(' *`-:')]
        # The question ends at the last "?" of its cell: a link to a picture may follow it.
        asked = next((q for c in cells[1:] if (q := re.sub(r'^\W*#?\d{3,6}\W*', '', plain_line(re.sub(r'https?://\S+\?\S*', '', c), 400).rpartition('?')[0]))), '')
        asked = asked and asked+'?'
        about = {n: plain_line(part, 400) for c in reversed(cells[1:]) for part in c.split(';') for n in _numbers(part)[:1]}  # the first cell wins
        numbers = list(dict.fromkeys(n for w in words for n in _numbers(w))) or subject[:1]
        advice = cells[-1].strip(' *`').casefold()
        for n in numbers:
            own = [w for w in words if not set(_numbers(w)) - {n}]
            pick = next((w for w in own if w.casefold() == advice), '') or next(
                (w for w in own if advice and w.split()[0].casefold() == advice.split()[0]), '')
            left.pop(n, None)
            found.pop(n, None)
            _add_words(found, [n], own, pick)
            questions[n], details[n] = asked, ask_details(line, n, own)
            abouts[n] = re.sub(r'^\W*#?\d+\W*', '', about.get(n, ''))
    return {**{n: dict(words=[], pick='', left=why, at=at, since=since) for n, why in left.items()},
            **{n: dict(words=words, pick=pick, left='', at=at, since=since, question=questions.get(n, ''), about=abouts.get(n, ''),
                        look=details.get(n, ('', {}))[0], effects=details.get(n, ('', {}))[1])
               for n, (words, pick) in found.items()}}


def latest_asks(rows, before=None):
    """{pr: [stamp, words, pick, question]}: the newest ask in the replies. A short repeat keeps the fuller words before it."""
    latest = {n: list(row) for n, row in (before or {}).items()}
    for at, n, words, pick, *question in sorted(rows, key=lambda row: str(row[0])):
        old = latest.get(n)
        stamp = at if isinstance(at, (int, float)) else obligations_stamp(at)
        if old and stamp < old[0]:
            continue
        if not words and not (old and any(MERGE_WORD.match(w) for w in old[1]) and all(ONLY_MERGE.fullmatch(w) for w in old[1])):
            continue  # "don't merge it yet" takes back an ask about merging, no other choice
        if words and old and set(words) <= set(old[1]):
            fuller = [new or was for new, was in zip([*question, '', '', {}][:3], [*old[3:], '', '', {}][:3])]
            fuller[2] = {**([*old[3:], '', '', {}][2] or {}), **([*question, '', '', {}][2] or {})}
            words, pick, question = old[1], old[2] or pick, fuller
        elif old and set(words) & set(old[1]):  # other choices beside the same word: what was said of that word still holds
            asked, look, effects = [*question, '', '', {}][:3]
            was = [*old[3:], '', '', {}][:3]
            question = [asked or was[0], look or was[1], {**{w: t for w, t in (was[2] or {}).items() if w in words}, **(effects or {})}]
        latest[n] = [stamp, words, pick, *question]
    return latest


def latest_times(rows, before=None):
    """{pr: [time of the reply, time it named]} from the newest reply that named one."""
    latest = dict(before or {})
    for n, at, due in rows:
        if at >= latest.get(n, [0])[0]:
            latest[n] = [at, due]
    return latest


def _answered(n, ask, typed):
    """He typed one of the words after the ask. A question about the words is no answer, and two of them are a copy of the ask."""
    from asked_questions import spoken
    flat = lambda text: ' ' + ' '.join(re.sub(r"https?://\S+/pull/(\d+)|[^\w' ]", r' \1 ', text.casefold()).split()) + ' '
    for at, text in typed:
        if at <= ask['since'] or QUESTION.search(text):
            continue
        said = flat(text)
        if len(spoken({' '.join(flat(w).split()) for w in ask['words']}, said)) < 2 and any(flat(w) in said and (len(w.split()) > 1 or f' {n} ' in said) for w in ask['words']):
            return True
    return False


def _statements(text):
    """His words without the questions among them."""
    return ' '.join(x for x in re.split(r'(?<=[.?!])\s+|\n+', text) if not QUESTION.search(x))


def _spoken_since(ask, history):
    """He asked for a change on this PR after the ask, or his newest word on it orders the merge: asking for that word again
    is the repeat he complained about. Shown only: this gives no order. It closes an ask about merging or changes; any other
    choice stays open, because hiding his decision is the worse mistake."""
    merges = any(MERGE_WORD.match(w) and ONLY_MERGE.fullmatch(w) for w in ask['words'])
    if not merges and not all(ONLY_MERGE.fullmatch(w) for w in ask['words']) and 'changes' not in ask['words']:
        return False
    said = [(q.get('at', 0), _statements(whole_message(q))) for q in history.get('typed_questions', [])]
    at, newest = max(((at, text) for at, text in said if text), default=(0, ''))
    return bool(MERGE_ORDER.search(newest)) or at > ask['since'] and any(REMARK.search(text) for when, text in said if when > ask['since'])


def listed_times(snapshot, listed):
    """When each row of the standing list was first seen with these words, kept beside the saved view. The list is one file: a
    change in any row made all its asks the newest, and an old "close" stood over three newer choices (24 Dec 2026)."""
    try:
        import atomic_file
        path = Path.home()/'.agents'/'state'/'pr-status'/('asks-'+re.sub(r'\W+', '-', snapshot['repo'].casefold())+'.json')
        try:
            known = json.loads(path.read_text())
        except (OSError, ValueError):
            known = {}
        rows = {n: [ask['words'] or ask['left'], known[n][1] if n in known and known[n][0] == (ask['words'] or ask['left']) else
                    ask['at'] if known else ask['since']] for n, ask in listed.items()}
        if rows != known:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_file.write_text(path, json.dumps(rows), mode=0o600)
        return {n: at for n, (_, at) in rows.items()}
    except (OSError, KeyError, TypeError, IndexError):
        return {}


def open_replies(snapshot, facts, reports_dir=None):
    """{pr: dict(words, pick, left, at)} for every listed PR with words he can still reply, or a note that nothing is needed."""
    try:
        listed = standing_asks(snapshot['repo'], reports_dir)
    except OSError:
        listed, facts['asks_unread'] = {}, True
    first_seen = listed_times(snapshot, listed)
    typed = facts.get('typed', [])
    result = {}
    for pr in snapshot['prs']:
        n = str(pr['number'])
        ask = listed.get(n)
        said = facts.get('asked', {}).get(n)
        if said and time.time() - said[0] <= REPLY_WORDS_DAYS * 86400 and (not ask or said[0] > first_seen.get(n, ask['at'])):
            ask = dict(words=said[1], pick=said[2], left='' if said[1] else 'you were told not to merge it yet', at=said[0], since=said[0], question=(said[3:] or [''])[0],
                       about=(ask or {}).get('about', ''), look=([*said[3:], '', '', {}][1]), effects=[*said[3:], '', '', {}][2] or {})
            same = listed.get(n)
            if same and set(ask['words']) & set(same['words']):  # the list may hold what the short repeat in chat left out
                ask.update({k: ask[k] or same.get(k) for k in ('question', 'look')}, effects={**same.get('effects', {}), **ask['effects']})
        if not ask:
            continue
        history = facts.get('history', {}).get(n, {})
        closed = _answered(n, ask, typed) or _spoken_since(ask, history)
        ask = dict(ask, words=[] if closed else ask['words'])
        if n in facts.get('orders', ()) or pr.get('autoMergeRequest') or pr.get('mergeQueueEntry'):
            ask['words'] = [] if any(re.match(r'merge\b', w, re.I) for w in ask['words']) else ask['words']
        ask['words'].sort(key=lambda w: w != ask['pick'])
        ask['since'] = max(ask['since'], said[0] if said else 0)
        result[n] = ask
    return result


def obligations_stamp(text):
    try:
        return datetime.fromisoformat(str(text).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return 0


def decision_history(roots, wanted):
    """{pr: [decision rows]} from the signed decision ledger: merge orders, holds and cancellations Simon typed."""
    import decision_ledger
    out = {n: [] for n in map(str, wanted)}
    try:
        rows = decision_ledger.status_decisions([Path(r) for r in roots])
    except Exception:
        return out
    for row in rows:
        n = str(row.get('pr') or row.get('target') or '')
        if n not in out or row.get('kind') == 'standing':
            continue
        quote = plain_line(row.get('quote') or '', HIS_MAX_CHARS)
        if not quote:
            continue
        waits = row.get('action') == 'merge' and row.get('status') in ('pending', 'queued') and decision_ledger.unproven(row)
        out[n].append(dict(action=row.get('action') or '', status=row.get('status') or '', quote=quote,
                           at=obligations_stamp(row.get('ts') or ''), **({'condition': plain_line(waits, HIS_MAX_CHARS)} if waits else {})))
    return out


def comment_history(pr):
    """Question/answer pairs from the PR's own conversation: a human question, then the next other author's reply."""
    nodes = ((pr.get('comments') or {}).get('nodes') or [])
    rows = []
    for i, c in enumerate(nodes):
        who = ((c.get('author') or {}).get('login') or '')
        body = c.get('body') or ''
        if who.endswith('[bot]') or '?' not in body:
            continue
        original = next((l.strip() for l in body.splitlines()
                         if '?' in l and not re.match(r'^\s*(?:\||<|>|```)', l) and '<code>' not in l), '')
        question = plain_line(original, 220)
        reply = next((r for r in nodes[i + 1:] if ((r.get('author') or {}).get('login') or '') != who), None)
        answer = plain_line(next((l for l in (reply.get('body') or '').splitlines()
                                  if l.strip() and not ANSWER_SKIP.match(l)), ''), 240) if reply else ''
        if question:
            rows.append(dict(q=question, verbatim_q=plain_line(original, len(original)+1), author=who,
                             a=answer, at=obligations_stamp(c.get('createdAt') or ''), corrected=False,
                             verified=bool(answer), source='PR comment'))
    return rows


def merge_history(context, sessions, decisions, comments, *, typed=True):
    """Fold every source into one context; questions dedupe by text and keep the latest answer."""
    key_of = lambda text: ' '.join((text or '').casefold().split())
    answered = [(s['at'], key_of(whole_message(s))) for s in sessions if s.get('a')]
    questions = {key_of(q['q']): dict(q, verified=bool(q.get('a'))) for q in context.get('questions', [])
                 if q.get('a') or not any(abs(q.get('at', 0) - at) <= (60 if key_of(q['q']) in text else 5)
                                          for at, text in answered)}  # one message: its answered row covers it
    for q in sessions + comments:
        if typed and q.get('source') == 'said':
            continue  # his orders stand in the glance table only: the details show signed decisions
        key = key_of(q['q'])
        old = questions.get(key)
        if old is None or (q['at'] >= old.get('at', 0) and q.get('a')) or (not old.get('a') and q.get('a')):
            if old and old.get('a') and q.get('a') and old['a'] != q['a']:
                q = dict(q, corrected=True)
            questions[key] = q
    merged = dict(context)
    merged['questions'] = sorted(questions.values(), key=lambda q: q.get('at', 0))
    merged['decisions'] = sorted(decisions, key=lambda d: d['at'])
    if typed:
        # The detail groups keep comments. Their deduplication must not replace a typed question in the table.
        own = dict(context, questions=context.get('typed_questions', [q for q in context.get('questions', [])
                           if q.get('source') != 'PR comment']))
        merged['typed_questions'] = merge_history(own, [q for q in sessions if q.get('source') != 'PR comment'],
                                                  decisions, [], typed=False)['questions']
    return merged


def conclusion(context):
    """The latest verified answer or Simon's latest decision, whichever is newer."""
    answered = [q for q in context.get('questions', []) if q.get('a')]
    latest = max(answered, key=lambda q: q.get('at', 0), default=None)
    decided = max(context.get('decisions', []), key=lambda d: d['at'], default=None)
    if decided and (not latest or decided['at'] >= latest.get('at', 0)):
        return f"Conclusion: your {decided['action']} order ({decided['status']}): “{decided['quote']}”"
    if latest:
        return 'Conclusion: ' + (latest.get('later') or latest['a'])
    return ''


# --- Readiness evidence beyond the native handback ------------------------------------------------------
READY_REPORT = re.compile(r'\bREADY\b[^\n]*?#(\d+)\b[^\n]*?\b([0-9a-f]{7,40})\b')


def gate_passes(repo):
    """{pr: {('gate', head)}}: the heads whose newest landing-gate run passed, whoever ran it on this machine."""
    import orchestrator_log
    newest = {}
    try:
        lines = Path(orchestrator_log.log_path()).with_name('landing-gates.jsonl').read_text(errors='replace').splitlines()
    except OSError:
        return {}
    for line in lines:
        try:
            row = json.loads(line)
            if row.get('source', 'gate') == 'gate' and row['repo'].casefold() == repo.casefold():
                newest[str(row['pr']), row['head'].lower()] = row['result']
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    out = {}
    for (n, head), result in newest.items():
        if result == 'PASS':
            out.setdefault(n, set()).add(('gate', head))
    return out


def folded_into(root, prs):
    """{pr: the open PR whose branch it was merged into}. Git's own history says so, in one read. A branch started on top of
    another one holds that one's commits in its own first line, or names it as its base: stacked, not folded."""
    heads = {pr['headRefOid']: pr for pr in prs if pr.get('headRefOid')}
    main = [f'--glob=refs/remotes/origin/{name}' for name in ('[H]EAD', '[m]ain', '[m]aster')]  # without a bracket git reads name/*
    try:
        done = subprocess.run(['git', '-C', str(root), 'rev-list', '--parents', '--ignore-missing', *heads, '--not', *main],
                              capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return {}
    parents = {row[0]: row[1:] for row in map(str.split, done.stdout.splitlines())}
    found = {}
    for head, pr in heads.items():
        line, at = set(), head
        while at in parents:
            line.add(at)
            at = (parents[at] or [''])[0]
        seen, todo = set(), [head]
        while todo:
            at = todo.pop()
            if at not in seen and at in parents:
                seen.add(at)
                todo += parents[at]
        for inner in (seen - line) & heads.keys():
            if heads[inner].get('headRefName') != pr.get('baseRefName') or not pr.get('baseRefName'):
                found.setdefault(str(heads[inner]['number']), str(pr['number']))
    return found


def readiness_evidence(roots, reports_dir=None):
    """{pr: set(head prefixes)} a worker reported READY at, or a landing gate recorded PASS at.
    Sources: worker reports (references/parallelization.md § Herdr spaces) and each checkout's intent-ledger gates."""
    import importlib.util
    out = {}
    reports = Path(reports_dir) if reports_dir else Path.home() / '.local' / 'state' / 'agents' / 'worker-reports'
    try:
        files = list(reports.glob('*.md'))
    except OSError:
        files = []
    for f in files:
        try:
            head = f.read_text(errors='replace')[:4000]
        except OSError:
            continue
        for n, sha in READY_REPORT.findall(head):
            out.setdefault(n, set()).add(('report', sha.lower()))
    try:
        spec = importlib.util.spec_from_file_location('_ship_evidence', Path(__file__).with_name('ship_evidence.py'))
        evidence = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(evidence)
    except Exception:
        evidence = None
    import obligations
    for root in roots:
        try:
            rows = obligations.store_state(root)[0].values()
        except Exception:
            rows = ()
        for row in rows:
            for n, sha in READY_REPORT.findall(str(row.get('item') or '')):
                out.setdefault(n, set()).add(('report', sha.lower()))
        ledger = Path(root) / '.context' / 'intent-ledger.md'
        if evidence is None or not ledger.is_file():
            continue
        try:
            records = evidence._gate_records(ledger.read_text(errors='replace')) or []
        except Exception:
            continue
        for record in records:
            if record[2] == 'PASS' and re.fullmatch(r'[0-9a-f]{7,40}', str(record[1]).lower()):
                out.setdefault('*', set()).add(('gate', str(record[1]).lower()))
    return out


def ready_at_head(evidence, n, head):
    head = (head or '').lower()
    rows = set(evidence.get(str(n), ())) | set(evidence.get('*', ()))
    return bool(head) and any(head.startswith(sha) for _, sha in rows if len(sha) >= 7)


def live_merge_clean(pr):
    """Live GitHub state that lets the PR merge now: open, not draft, checks pass, mergeable and clean, no blocking review."""
    return (pr.get('state') == 'OPEN' and not pr.get('isDraft') and ci_state(pr) == 'pass' and
            pr.get('mergeable') == 'MERGEABLE' and pr.get('mergeStateStatus') in ('CLEAN', 'HAS_HOOKS') and
            pr.get('reviewDecision') not in ('REVIEW_REQUIRED', 'CHANGES_REQUESTED'))


def commit_summary(pr, root):
    commits = (pr.get('commits') or {}).get('nodes') or []
    commit = (commits[-1].get('commit') or {}) if commits else {}
    if not commit.get('oid') or commit['oid'] != pr.get('headRefOid'):
        return ''
    return safe_history_line(commit.get('messageHeadline') or '',str(pr.get('number')),root)


def pending_findings(context, head, action=None):
    pending = []
    for finding in context.get('findings',[]):
        if finding.get('head') and finding['head'] != head:
            pending.append(finding['title'])
        elif finding['state'] != 'added' and not finding.get('resolved'):
            if (action and action.get('kind')=='decision' and action.get('id') and
                    action['id']==finding.get('decision_id')):
                continue
            pending.append(finding['title'])
    return pending


def waits_only_on_main(pr):
    """Nothing but main stands against it: a conflict (GitHub runs no check then), or behind with green checks. It is
    asked about as it stands, tested on its own base, and joined after his word."""
    conflict = pr.get('mergeable') == 'CONFLICTING' or pr.get('mergeStateStatus') == 'DIRTY'
    return (pr.get('state') == 'OPEN' and not pr.get('isDraft') and
            pr.get('reviewDecision') not in ('CHANGES_REQUESTED', 'REVIEW_REQUIRED') and
            (conflict and ci_state(pr) != 'fail' or pr.get('mergeStateStatus') == 'BEHIND' and ci_state(pr) == 'pass'))


def current_merge_handback(pr, action):
    return (action.get('kind') == 'merge' and action.get('head') == pr.get('headRefOid') and
            pr.get('state') == 'OPEN' and not pr.get('isDraft') and ci_state(pr) == 'pass' and
            not pr.get('autoMergeRequest') and not pr.get('mergeQueueEntry') and pr.get('mergeable') == 'MERGEABLE' and
            pr.get('mergeStateStatus') in ('CLEAN','HAS_HOOKS') and
            pr.get('reviewDecision') not in ('REVIEW_REQUIRED','CHANGES_REQUESTED'))


QA_SHOWN = 5  # newest question rows per PR; the conclusion line carries the latest answer either way


def context_lines(context, ready, reason, head=None):
    lines = []
    concluded = conclusion(context)
    if concluded:
        lines.append(concluded)
    questions = context.get('questions',[])
    if len(questions) > QA_SHOWN:
        lines.append(f'Q&A: {len(questions) - QA_SHOWN} earlier questions not shown')
    lines += ['Q: '+item['q']+' · '+('Corrected answer: ' if item.get('corrected') else 'A: ')+
              (item['a'] or 'Answer unverified')+(' · Later: '+item['later'] if item.get('later') else '')+(' ('+item['source']+')' if item.get('source') == 'PR comment' else '')+
              (' · Latest repeat awaits an attributable reply' if item.get('pending') else '')
              for item in questions[-QA_SHOWN:]]
    lines += [f"Decision: {d['action']} ({d['status']}) · “{d['quote']}”" for d in context.get('decisions', [])[-3:]]
    if not questions and not context.get('decisions'):
        lines.append('Q&A: No question about this PR in any session transcript, decision or PR comment' +
                     (f" ({context['unread']} transcripts unread this run)" if context.get('unread') else '') + '.')
    added, pending = [], pending_findings(context, head)
    for finding in context.get('findings',[]):
        state = finding['state']
        if finding.get('head') and finding['head'] != head:
            state = 'unverified'
        detail = finding.get('reason') or ('verification missing' if state!='added' else '')
        lines.append('Finding · '+state+': '+finding['title']+(' · '+detail if detail else ''))
        if state == 'added':
            added.append(detail or finding['title'])
    verdict = 'Yes' if ready and not pending else 'No'
    why = ('Outstanding finding: '+', '.join(pending)) if pending else reason
    summary = ' · Added: '+'; '.join(added) if added else (
        ' · Latest change: '+context['change'] if context.get('change') else ' · Added changes unverified')
    lines.append('Ready to merge: '+verdict+' · '+why+summary)
    return lines


def orchestrator_facts(root, snapshot, history_budget=120.0, *, progress=None, history_deadline=None):
    """Join native handbacks and signed orders to the inventory without filtering its rows."""
    import obligations
    import decision_ledger
    if obligations._repo_url(root).casefold() != ('https://github.com/' + snapshot['repo']).casefold():
        raise ValueError('checkout and inventory repository differ')
    try:
        sources = decision_ledger.policy_roots(root, snapshot['repo'])
    except decision_ledger.PolicyStateUnavailable as error:
        notice = (f'A worktree folder is gone: `git worktree prune` in `{root}` clears it.'
                  if str(error) == 'a worktree folder is gone' else '')
        return dict(actions={}, other_actions=[], owners={}, orders=set(), unknown=True,
                    source_unavailable=True, source_notice=notice)
    positions = ledger_positions(sources)
    ready, unknown, observations, claims, decisions = obligations.needs_projection(
        root, '', refresh=True, roots=sources, inventory=snapshot)
    owners = {}
    for worker in observations.get('workers') or []:
        if worker.get('scope') != 'project':
            continue
        for number in obligations.worker_pr_numbers(worker):
            if number:
                owners[str(number)] = worker.get('address') or worker.get('name') or 'worker'
    for number in claims or ():
        if number.isdigit():
            owners.setdefault(number, 'claimed worker')
    orders = {str(d['pr']) for d in decisions if d.get('action') == 'merge' and
              d.get('status') in ('pending', 'queued') and d.get('pr')}
    observed = observations.get('prs', {})
    for pr in snapshot['prs']:
        number = str(pr['number'])
        fact = observed.get(number, {})
        identity_matches = (fact.get('headRefOid') == pr.get('headRefOid') and
                            fact.get('viewer') == snapshot['viewer'].casefold())
        if number in observations.get('policy_prs', []) and not identity_matches:
            unknown = True
        if (identity_matches and fact.get('standing_action') == 'merge'
                and not fact.get('policy_unknown')):
            orders.add(number)
    verified = []
    for row in ready:
        if row['pr'] and observed.get(row['pr'], {}).get('viewer') != snapshot['viewer'].casefold():
            unknown = True
        else:
            verified.append(row)
    facts = dict(actions={r['pr']: r for r in verified if r['pr']},
                 other_actions=[r for r in verified if not r['pr']], owners=owners, orders=orders,
                 unknown=unknown, workers_missing=observations.get('workers') is None,
                 unverified_prs=observations.get('unverified_prs', []),
                 history={}, ready={}, ledger_positions=positions,
                 source_unavailable=any(position.get('error') for position in positions))
    if progress:
        progress(facts, 'actions')
    def publish(history):
        progress(dict(facts, history=history), 'chats')
    options = dict(progress=publish) if progress else {}
    replies = {}
    if history_deadline is not None:
        history_budget = min(history_budget, max(0, history_deadline-time.monotonic()-10))
    history = pr_context(sources,[pr['number'] for pr in snapshot['prs']],prs=snapshot['prs'],
                         history_budget=history_budget,max_backlog=None, replies=replies, **options)
    for pr in snapshot['prs']:
        number = str(pr['number'])
        if number in history:
            history[number]['change'] = commit_summary(pr,root)
    cutoff = time.time() - REPLY_WORDS_DAYS * 86400
    typed = [(obligations_stamp(at), text) for at, text in replies.get('typed', [])]
    ready_rows = readiness_evidence(sources)
    for n, rows in gate_passes(snapshot['repo']).items():
        ready_rows[n] = ready_rows.get(n, set()) | rows
    return dict(facts, history=history, ready=ready_rows, folded=folded_into(root, snapshot['prs']), asked=latest_asks(row for row in replies.get('asks', []) if row[1] in history),
                typed=sorted(row for row in typed if row[0] >= cutoff), times=latest_times(replies.get('times', [])))


@lru_cache(maxsize=1)
def reference_formatter():
    import runpy
    return runpy.run_path(str(Path(__file__).resolve().parents[1]/'bin/reference_links.py'))['transform_references']


TICKET_UNAVAILABLE = re.compile(r'((?<![\w/.-])[A-Z][A-Z0-9]{1,5}-\d+) \(link unavailable\)')


def link_pr_mentions(text, urls):
    """Link each PR number. GitHub counts up over all PRs of a repository, so a number of 3 digits or more up to the newest
    listed one has a page too, closed or not. A ticket number without a known page stays plain."""
    base = next((m[1] for url in urls.values() if (m := re.match(r'(https://github\.com/[^/]+/[^/]+/pull/)\d+\Z', url))), '')
    newest = max((int(n) for n in urls if n.isdigit()), default=0)
    known = {n: base+n for n in re.findall(r'(?<![&#\w/])#(\d{3,6})\b', text or '') if base and int(n) <= newest}
    return TICKET_UNAVAILABLE.sub(r'\1', reference_formatter()(text, {**known, **urls})[0])


def pr_heading(pr, urls):
    number, title = pr['number'], pr['title']
    linked = link_pr_mentions(title,urls)
    if linked != title or '[' in title or '`' in title:
        return f"[#{number}]({pr['url']}) {cell(linked)}"
    return f"[#{number} {cell(title)}]({pr['url']})"


def reply_links(words, urls):
    replies = []
    for word in words:
        ref = re.fullmatch(r'[^/#\[\]]*?(?<!\w)#?(\d+)',word)
        label = link_pr_mentions(word,urls)
        if ref and ref[1] in urls and label == word:
            label = '['+word+']('+urls[ref[1]]+')'
        if ref and ref[1] in urls:
            token = '#'+ref[1]
            url = urls[ref[1]]
            if label.endswith('['+token+']('+url+')'):
                label = '['+word+']('+url+')'
        replies.append('‘'+label+'’')
    return ' or '.join(replies)


# Three tables (Simon, 24 Dec 2026): what waits for him, what is being worked on, what merges by itself.
GLANCE_HEADERS = {'needs': '| PR | Your words and the answers | What you reply |',
                  'work': '| PR | Your words and the answers | What is left | Ready about |',
                  'merges': '| PR | Your words and the answers | Still open | Merges about |'}
GLANCE_HEADER = GLANCE_HEADERS['needs']
GLANCE_TITLES = {'needs': '1. Needs you', 'work': '2. Being worked on', 'merges': '3. Merges by itself, in this order'}
GLANCE_TITLE = re.compile(r'\*\*(?:'+'|'.join(map(re.escape, GLANCE_TITLES.values()))+r'): (?:\d+|none)\*\*\Z')


AGAIN = '**Still waiting for your answer:**'  # the last lines of the status: every ask of table 1 once more, short


def split_glance_tables(text):
    """({name: table}, the remaining reply). Each named table at most once. No other table or prose gets an exemption."""
    lines, tables, rest, at = text.splitlines(), {}, [], 0
    names = {header: name for name, header in GLANCE_HEADERS.items()}
    while at < len(lines):
        if tables and lines[at] == AGAIN:
            at += 1
            while at < len(lines) and re.match(r'\d+\. ', lines[at]):
                at += 1
            continue
        name = names.get(lines[at])
        if not name:
            rest.append(lines[at])
            at += 1
            continue
        if name in tables:
            raise ValueError('Each status table must appear at most once')
        start = at
        at += 1
        while at < len(lines) and lines[at].startswith('|'):
            at += 1
        tables[name] = '\n'.join(lines[start:at])
    return tables, '\n'.join(line for line in rest if not (tables and GLANCE_TITLE.match(line)))


def split_glance_table(text):
    """The status tables as one text, and the remaining reply."""
    tables, rest = split_glance_tables(text)
    return ('\n'.join(tables[name] for name in GLANCE_HEADERS if name in tables), rest) if tables else ('', text)


def prints_path():
    return Path(os.environ.get('PR_STATUS_PRINTS') or Path.home()/'.agents'/'state'/'pr-status'/'last-print.json')


def _row_key(line):
    return re.sub(r'\W+', '', re.sub(r'\]\([^)]*\)', '', line).casefold())


def table_rows(text):
    """{pr: (table, its row as bare letters)} of the status tables in a text."""
    return {m[1]: (name, _row_key(line)) for name, table in split_glance_tables(text)[0].items() for line in table.splitlines()
            if (m := re.match(r'\| \[?(?:PR )?#(\d+)', line))}


def keep_print(answer, waiting=()):
    """The rows just printed, for the check of the reply that shows them. Several sessions print, so the last ten stay."""
    try:
        import atomic_file
        prints_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_file.write_text(prints_path(), json.dumps([*_prints()[-9:], dict(at=time.time(), repo=_table_repo(answer), rows=table_rows(answer),
                                                                                said=said_lines(answer), asks=[[r['id'], (r.get('replies') or r.get('reply_words') or [r['item'][:60]])[0], ask_parts(r)] for r in waiting or () if r.get('shown')])]), mode=0o600)
    except (OSError, ValueError):
        pass


def said_lines(text):
    """{pr: his words and the answers in its printed row, each line as bare letters}. "Not answered yet" is no answer."""
    return {m[1]: [_row_key(part) for part in _cells(line)[1].split('<br>') if part.startswith(('**You:**', '→')) and UNANSWERED not in part]
            for table in split_glance_tables(text)[0].values() for line in table.splitlines() if (m := re.match(r'\| \[?(?:PR )?#(\d+)', line))}


def ask_parts(row):
    """The question, what each reply does and the pick of a printed row without a PR, each as bare letters."""
    return [_row_key(part) for part in _cells(row['shown'])[-1].split('<br>')]


STATUS_TITLE = re.compile(r'(?mi)^[#*\s]*(?:\d\.\s*)?(?:needs you|being worked on|merges by itself[^:\n]*)\**\s*:\s*\**(?:\d+|none)\**\s*$')


def is_status(said):
    """The reply holds a table of the status, or one of its titles with its number. "Needs you" in a sentence or a step is none."""
    return bool(STATUS_TITLE.search(said) or any(header in said for header in GLANCE_HEADERS.values()))


def missing_asks(said, still=None):
    """The asks without a PR that the print held and a status reply leaves out. 28 Dec 2026: five of them were on no status he asked for.
    `still()`: the ids of the questions that are open now, so that one he answered since the print is not asked for."""
    if not is_status(said):
        return ''
    tables = split_glance_tables(said)[0]  # the short line at the end is no row, and two "yes" questions differ only in their question
    rows, letters, repo = status_rows(said), _row_key('\n'.join(tables.values()) or said), _table_repo(said)
    left = [[(ident, word) for ident, word, parts in kept['asks'] if any(part not in letters for part in parts)] for kept in _prints()
            if isinstance(kept.get('asks'), list) and (not repo or kept.get('repo') in ('', repo)) and (not rows or not kept['rows'] or rows & set(kept['rows']))]
    if not left or [] in left:
        return ''
    open_now = still() if still else None
    words = [word for ident, word in left[-1] if open_now is None or ident in open_now]
    return 'open questions to him left out or shortened: ' + ', '.join('‘'+word+'’' for word in words) if words else ''


def status_rows(text):
    """The PRs a reply gives a status row, in any table or, under the titles of the status, in any list."""
    lead = r'\s*\|' + (r'?\s*(?:[-*•#]+\s+)?' if re.search(r'\bneeds you\b', text, re.I) and re.search(r'\bbeing worked on\b', text, re.I) else r'\s*')
    return set(re.findall(r'(?m)^' + lead + r'\**\[?(?:PR\s+)?#(\d+)', text))


def missing_history(said):
    """The rows of a reply, in whatever form, that lack his words and the answers printed for them. 28 Dec 2026: a table of our own
    making, "What, My pick, Reply", passed the check without one of them."""
    rows, letters = status_rows(said), _row_key(said)
    repo = (re.search(r'github\.com/([\w.-]+/[\w.-]+)/pull/', said) or ['', ''])[1].casefold()
    found = [[n for n in sorted(rows, key=int) if any(part not in letters for part in kept['said'].get(n, []))] for kept in _prints()
             if len(rows) >= 3 and kept.get('said') and (not repo or kept.get('repo') == repo) and rows & set(kept['rows'])]
    return '' if not found or [] in found else 'your row leaves out his words and the answers: ' + ', '.join('#'+n for n in found[-1])


def _table_repo(text):
    return (re.search(r'\| \[?(?:PR )?#\d+[^\n]*?github\.com/([\w.-]+/[\w.-]+)/pull/', text) or ['', ''])[1].casefold()


def _prints():
    try:
        return [row for row in json.loads(prints_path().read_text()) if time.time()-row['at'] <= 1800]
    except (OSError, ValueError, KeyError, TypeError):
        return []




def sentence_excerpt(text, limit=200, whole=False):
    """Shorten only between complete sentences, keeping the original words. `whole` keeps the first one at any length."""
    sentences = re.split(r'(?<=[.!?])\s+', ' '.join(str(text or '').split()))
    kept = []
    for sentence in sentences:
        if not kept and not whole and len(sentence) > limit:
            return sentence[:limit].rsplit(' ', 1)[0]+'…'
        if kept and len(' '.join(kept+[sentence])) > limit:
            break
        kept.append(sentence)
    return ' '.join(kept)


def was_read(history):
    """A finished read covered this PR. Anything else is unknown, and the table never calls that "none" or "nothing"."""
    return 'questions' in history and not history.get('unread') and not history.get('read_failed')


NOT_YET = re.compile(r"\b(?:do not|don't) merge\b(?! (?:\w+ )?without)|\b(?:do not|don't) yet\b|\bnot (?:yet )?(?:ready|safe) to merge\b", re.I)
MERGE_WORD = re.compile(r'merge\b', re.I)
# "merge 12" against "changes" or "hold 12" asks only whether to merge. Any other word ("merge without a review", "close 12",
# "short text only") decides something of its own, and hiding his decision is the worse mistake.
ONLY_MERGE = re.compile(r'(?:merge|changes?|hold|leave|wait|later|not yet|no)(?: #?\d+)?', re.I)


def merge_gap(history, asked_at=0):
    """What is missing before he can be asked for a merge word, or ''. An ask newer than the answer replaces that answer.
    A conflict with main is nothing missing: it is joined after his word."""
    return 'the last answer says not to merge yet' if not_yet(history, asked_at) else ''


def not_yet(history, asked_at=0):
    """Whether the newest answer to a question of his says to wait, and no newer ask replaced it."""
    import typed_messages
    newest = max((q for q in history.get('typed_questions', history.get('questions', [])) if q.get('a') and q.get('source') not in ('PR comment', 'said')),
                 key=lambda q: q.get('at', 0), default={})
    text = (newest.get('later') or newest.get('a') or '').translate(typed_messages.APOSTROPHES)
    answered_at = newest.get('answer_at') or newest.get('at', 0) + ANSWER_OPEN_S  # an older row lacks it: the latest it can be
    ordered_at = max((q.get('at', 0) for q in history.get('typed_questions', []) if q.get('source') == 'said' and
                      MERGE_ORDER.search(_statements(whole_message(q)))), default=0)
    return bool(NOT_YET.search(text) and max(asked_at, ordered_at) <= answered_at)


ANSWER_SHOWN = 300  # our own question to him is shown in whole sentences up to here, the first one always
CORRECTS = re.compile(r"\b(?:correction|corrected|actually|no longer|i was wrong|you'?re right|instead|i'?d (?:close|merge|keep|hold|drop)|"
                      r"(?:do not|don'?t) (?:merge|close))\b", re.I)
UNANSWERED = '**not answered yet**'


def _bare(text, n=''):
    """`text` without the row's own number in front."""
    return re.sub(r'^(?:\W*#?' + n + r'\b[\s:,.*-]*)+(?=\S)', '', text) if n else text


def _short(text, limit, n=''):
    """Whole sentences up to `limit` characters, the first one always whole."""
    return sentence_excerpt(_bare(plain_line(text, len(text)+1), n), limit, whole=True)


def glance_pairs(history, n=''):
    """[(epoch, his words, the answer)]: every message of his, whole, oldest first, beside the reply that decided it."""
    import typed_messages
    pairs, seen = [], set()
    for q in history.get('typed_questions', history.get('questions', [])):
        words = q.get('verbatim_q') or q.get('q') or ''
        # Rows saved by an older version may still hold an agent's message.
        # The read judged his whole message; `words` is a part of it, and that part alone need not ask anything (2026-12-24).
        if q.get('source') == 'PR comment' or words != HIDDEN and not his_words(whole_message(q)):
            continue
        shown = _bare(words if words == HIDDEN else his_text(words), n)  # a row an older version saved may hold a raw link
        if not shown:
            continue
        first, later = q.get('a') or '', q.get('later') or ''
        corrected = bool(later and CORRECTS.search(later.translate(typed_messages.APOSTROPHES)))
        value = '' if q.get('pending') else later if corrected else first
        value = value and (q.get('full') or [])[corrected:corrected+1] or [value]  # with all its lines; an older row holds one
        seen.add(typed_messages._flat(whole_message(q)))
        pairs.append((q.get('at', 0), shown, UNANSWERED if not value[0] else _bare(plain_line(value[0], len(value[0])+1), n) or 'answer withheld'))
    for d in history.get('decisions', []):  # an order typed in a chat this read does not cover
        quote = typed_messages._flat(d.get('quote'))
        if d.get('status') in ('pending', 'queued', 'waiting') and quote and not any(quote[:60] in known or known in quote for known in seen):
            pairs.append((d.get('at', 0), _bare(d['quote'], n),
                          'held' if d.get('action') == 'hold' else f"your {d.get('action')} order is {d['status']}"))
    return sorted(pairs, key=lambda row: row[0])


def glance_cell(history, n, urls):
    """Every message of his on its own line, with the answer under it."""
    pairs = glance_pairs(history, n)
    lines = [link_pr_mentions(cell(f'**You:** {words}'), urls) +  # one reply to several messages in a row stands once, under the last
             ('' if at+1 < len(pairs) and answer != UNANSWERED and pairs[at+1][2] == answer else '<br>→ ' + link_pr_mentions(cell(answer), urls))
             for at, (_, words, answer) in enumerate(pairs)]
    if not lines and not was_read(history):
        lines.append('not read yet')
    return '<br>'.join(lines) or '-'


def whole_message(q):
    """All he typed in that message. His row shows the part on one PR; an order or a hold is read in the whole."""
    return q.get('message') or q.get('verbatim_q') or q.get('q') or ''


def merge_word_at(history, n):
    """When he ordered this merge in words that still stand, else 0. A hold he typed later takes them back."""
    import typed_messages
    at = 0
    for q in sorted(history.get('typed_questions', []), key=lambda q: q.get('at', 0)):
        words = whole_message(q)
        if q.get('source') == 'PR comment' or not his_words(words):
            continue
        if typed_messages.holds(words, n):
            at = 0
        elif typed_messages.explicit_order(words, n):
            at = q.get('at', 0) or 1
    return at


def clock_text(stamp, now=None):
    """A time in his zone, with the day when it is not today."""
    when, today = datetime.fromtimestamp(stamp).astimezone(), datetime.fromtimestamp(now or time.time()).astimezone()
    return when.strftime('%H:%M' if when.date() == today.date() else '%d %b %H:%M')


def ready_about(pr, facts):
    """The time GitHub's queue or our newest reply named. Never a guess."""
    entry, now = pr.get('mergeQueueEntry') or {}, time.time()
    if entry.get('estimatedTimeToMerge'):
        return clock_text(now+entry['estimatedTimeToMerge'])
    named = facts.get('times', {}).get(str(pr['number']))
    if not named or now-named[1] > 2*86400:
        return 'no time yet'
    return clock_text(named[1]) if named[1] > now else f'late, was {clock_text(named[1])}'


# A row without its own number stands below the rows with one, in this order. The word that comes first in the list wins.
EFFECT_STEPS = (r'\bpay(?:s|ing|ment\w*|wall\w*)?\b|check-?out|\bbuy\w*|\bplans?\b|\bpric\w+|\btrial|\bpurchas\w+|\bseats?\b',
                r'\bsign(?:s|ed)?[- ]?(?:up|in)\b|\blog[- ]?in\b|\bonboard\w*', r'\bfirst[- ](?:result|search|visit|time|run)\w*|\bdeals?\b|\bresults?\b',
                r'\bupgrad\w+', r'\bnotif\w+|\bemails?\b|\bcards?\b|\bmembers?\b|\bchat\b|\bvoice\b|\bsettings\b')


def effect_rank(pr):
    """Buyers lost now, then the largest expected gain, then no number by the step its title names."""
    effect = pr.get('effect')
    if effect:
        return (0 if effect < 0 else 1, -abs(effect))
    return (2, next((i for i, words in enumerate(EFFECT_STEPS) if re.search(words, pr['title'], re.I)), len(EFFECT_STEPS)))


def ask_rank(ask):
    """An ask without a PR stands among the pull requests by the same rule: its number of buyers, else the step its words name."""
    text = ' '.join([ask['question'] or ask['about'], *ask['words']])
    money = re.search(r'\$\s?\d|\brefund|\bcancel(?!led)', ' '.join([text, *(ask.get('effects') or {}).values()]), re.I)
    return effect_rank(dict(effect=ask.get('effect'), title=text + (' pay' if money else '')))


def glance_ask(row, now, urls):
    """The table-1 row of a question or act that has no PR row: (its ask, the row, its line at the end)."""
    from asked_questions import ALSO
    ask = dict(words=row.get('replies') or row.get('reply_words') or [], question=row.get('question') or '', about=row.get('about') or '', look=row.get('look') or '',
               effects=row.get('effects') or {}, pick=row.get('pick') or '', effect=row.get('effect'))
    if not ask['question'] and not ask['about']:
        ask['question'] = str(row.get('item') or '').partition(': ')[2] or str(row.get('item') or 'A question without words')
    ask['words'], now = sorted(ask['words'], key=lambda w: w != ask['pick']), datetime.now(now.tzinfo)
    at = datetime.fromtimestamp(row.get('ts') or time.time(), now.tzinfo)
    days = (now.date() - at.date()).days
    head = ('About ' + ', '.join('#'+n for n in row['prs']) + ', asked ' if row.get('prs') else 'No PR, asked ') + at.strftime('%d %b %H:%M') + (
        f', **{days} day{"s" * (days > 1)} ago**' if days else '')
    gaps = (ask_gaps(ask) if ask['words'] else []) + (['my pick'] if len(ask['words']) > 1 and not ask['pick'] else [])
    question = ask['question'] or ask['about']
    question = ('Not tried yet: ' if row.get('act') and not row.get('tried') else '') + question[:1].upper() + question[1:]
    linked = lambda text: link_pr_mentions(cell(text), urls)  # noqa: E731
    parts = [w for w in ask['effects'] if w not in ask['words']]  # what the parts of "build it, blue" mean
    short = _short(question, 110)
    shown = '<br>'.join('‘'+w+'’' + (' in it' if w in parts else '') + (' (my pick)' if w == ask['pick'] else '') + (f': {linked(does)}' if (does := reply_effect(w, ask['effects'])) else '') for w in [*ask['words'], *parts])
    context = ask['about'] if ask['question'] and ask['about'] not in question and len(question.split()) < 8 else ''  # a whole question needs no line beside it
    heard = f"<br>You wrote about this, and it was not read as an answer: “{linked(row['perhaps'])}”" if row.get('perhaps') else ''
    row['shown'] = (f"| {linked(head)} | {linked(context) or '-'} | **{linked(question)}**" + (f"<br>{ALSO}{linked(' · '.join(row['also']))}" if row.get('also') else '') + (f"<br>Look: {ask['look']}" if ask['look'] else '') + (f'<br>{shown}' if shown else '') +
                 heard + (f"<br>Missing here: {cell(', '.join(gaps))}" if gaps else '') + ' |')
    return ask, row['shown'], linked(short) + ('' if short[-1:] in '?.!' else ':') + (f" {' or '.join('‘'+w+'’' for w in ask['words'])}" if ask['words'] else '')


def waiting_asks(root, facts):
    """Every open question of the store to him (bin/asked_questions.py) that no PR row holds an ask for; None when it could not be read."""
    try:
        import asked_questions
        import obligations
        store, sid = obligations._root(str(root)), os.environ.get('CLAUDE_CODE_SESSION_ID', '')
        there = {n: ask['words'] for n, ask in (facts.get('replies') or {}).items() if ask.get('words')}
        rows = asked_questions.open_rows(store, there)
        chat = sid and any(r.get('session') == sid for r in rows) and next((Path.home()/'.claude/projects').glob(f'*/{sid}.jsonl'), None)
        if chat:  # this print runs in the chat that put them: what he typed there a moment ago counts
            asked_questions.catch_up(store, sid, str(chat))
            rows = asked_questions.open_rows(store, there)
        facts['waiting_elsewhere'] = asked_questions.elsewhere(store)
        return asked_questions.gathered(rows)
    except Exception:  # an odd row or a busy store: the answer says that they could not be read
        return None


def unshown(rows, text):
    """The open questions of the store that a status text holds neither as a row of their own nor in the row of their pull request."""
    from asked_questions import own
    tables = split_glance_tables(text)[0]
    lines = [line for table in tables.values() for line in table.splitlines()] if tables else text.splitlines()
    letters = _row_key('\n'.join(lines).replace(' (link unavailable)', ''))

    def stands(row):
        words = own(row.get('reply_words') or ())
        question = row.get('question') or row.get('about') or str(row.get('item') or '').partition(': ')[2] or str(row.get('item') or '')
        return _row_key(question) in letters or any(re.match(rf'\|\s*\[?(?:PR )?#{n}\b', line) and any(f'‘{w}’' in line.lower() for w in words)
                                                    for n in row.get('prs') or () for line in lines)
    return [row for row in rows if not stands(row)]


def count_open(root, text):
    """{open, missing}: how many questions are open to him in the store, and how many of them this text leaves out. None when unread."""
    try:
        import asked_questions
        import obligations
        rows = asked_questions.open_rows(obligations._root(str(root)))
        return dict(open=len(rows), missing=len(unshown(rows, text)))
    except Exception:
        return dict(open=None, missing=None)


def record_sent(root, said):
    """Count questions in the delivered status silently; this records facts and never continues Stop."""
    try:
        import orchestrator_log
        if is_status(said):
            orchestrator_log._append([dict(t='pr-status-qa', at=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), sent=True, **count_open(root, said))],
                                     orchestrator_log.log_path())
    except Exception:  # side work, as record_qa
        pass


def glance_heading(pr):
    title = re.sub(r'^(?:[\w-]+)(?:\([^)]*\))?!?:\s*', '', re.sub(r'^(?:\[[^\]]*\]\s*)+', '', pr['title']))
    title = re.sub(r'`[^`]*`|\b[\w./-]+\.(?:py|js|ts|tsx|sh|md|json)\b|\b\w+\([^)]*\)|\b\w*_\w+\b', '', title)
    words = title.strip(' :-').split() or 'Update this change'.split()
    title = ' '.join(words[:8]).rstrip(',:;(') + ('…' if len(words) > 8 else '')
    return f"[PR #{pr['number']} {cell(title)}]({pr['url']})"


def glance_ready(pr, facts, history, wait):
    """'Yes', or 'No: ' and the reason. Being behind main or in conflict with it is routine and never the reason."""
    n = str(pr['number'])
    ci, action = ci_state(pr), facts['actions'].get(n)
    if pr.get('mergeQueueEntry') or pr.get('autoMergeRequest'):
        return 'Yes, in the merge queue'
    if pr.get('reviewCurrent') != []:
        return 'No: ' + ('refresh hosted review proof' if pr.get('reviewCurrent') else 'hosted review version unverified')
    reason = ('draft' if pr['isDraft'] else 'checks fail' if ci == 'fail' else 'checks still run' if ci == 'pending' else
              'changes requested' if pr.get('reviewDecision') == 'CHANGES_REQUESTED' else
              'review required' if pr.get('reviewDecision') == 'REVIEW_REQUIRED' else
              'open review finding' if pending_findings(history, pr['headRefOid'], action) else
              'last answer says wait' if wait else
              'no checks seen' if ci != 'pass' and not waits_only_on_main(pr) else
              '' if (ready_at_head(facts.get('proven') or facts.get('ready', {}), n, pr['headRefOid']) or
                     action and action.get('kind') == 'merge' and action.get('head') == pr['headRefOid']) else
              'newest version not proven yet')
    return 'No: ' + reason if reason else 'Yes'


def glance_others(others):
    """Other people's open PRs, one line per person."""
    people = {}
    for pr in (others or {}).get('nodes') or []:
        if pr.get('number'):
            people.setdefault((pr.get('author') or {}).get('login') or 'unknown', []).append(pr)
    rows = []
    for name, prs in sorted(people.items(), key=lambda row: row[0].casefold()):
        links = [glance_heading(pr).replace('[PR #', '[#', 1) for pr in sorted(prs, key=lambda pr: -pr['number'])]
        rows.append(f"- {name} ({len(prs)}): {', '.join(links)}")
    left = (others or {}).get('issueCount', 0) - sum(map(len, people.values()))
    return rows + ([f'- Others: {left} more open, not listed'] if left > 0 else [])


def unanswered_lines(root):
    """The one line of messages to him without an answer in ROOT's profile (bin/unanswered.py), under the tables. It
    never costs the status."""
    try:
        import connector_fresh
        import unanswered
        said = unanswered.line(connector_fresh.profile_of(str(root)))
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return ['', said] if said else []


def facts_path(root):
    import hashlib
    import monitoring_only
    repo = monitoring_only.origin_slug(root)
    if not repo:
        raise ValueError('Saved PR facts require a canonical GitHub origin')
    key = hashlib.sha256((str(Path(root).resolve())+'\0'+repo.casefold()).encode()).hexdigest()
    return Path.home()/'.agents'/'state'/'pr-status'/(key+'.json')


def save_facts(root, snapshot, facts, *, phase='complete', questions_at=..., started_at=None):
    import atomic_file
    path = facts_path(root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = time.time()
    wanted = {str(pr['number']) for pr in snapshot['prs']}
    facts = dict(facts, history={n: h for n, h in facts.get('history', {}).items() if n in wanted})
    text = json.dumps(dict(snapshot=snapshot, facts=facts, saved_at=now,
                            phase=phase, questions_at=questions_at if questions_at is not ... else
                            (now if phase in ('chats', 'complete') else None),
                            refresh_started_at=started_at, refresh_end_at=now if phase == 'complete' else None),
                                           default=list)
    atomic_file.write_text(path, text, mode=0o600)
    if phase == 'complete':
        atomic_file.write_text(path.with_suffix('.complete.json'), text, mode=0o600)


def saved_facts(root):
    try:
        data = json.loads(facts_path(root).read_text())
        snapshot, facts = data['snapshot'], data['facts']
        import monitoring_only
        if (snapshot['repo'].casefold() != monitoring_only.origin_slug(root).casefold() or
                not snapshot['viewer'] or not isinstance(facts['history'], dict)):
            return None
        # A normal full inventory may also have review/session rows; the glance view is authored-open only.
        snapshot['prs'] = [p for p in snapshot['prs'] if p['number'] in snapshot['authored_open']]
        snapshot.update(review_requested=[], session_prs=[])
        checked = dict(snapshot, glance_required=False)
        verify_answer(checked, render(checked))
        if data.get('phase') != 'complete':
            try:
                complete = json.loads(facts_path(root).with_suffix('.complete.json').read_text())
                if (complete.get('phase') == 'complete' and complete['snapshot']['repo'] == snapshot['repo']
                        and complete['snapshot']['viewer'] == snapshot['viewer']):
                    data['last_complete'] = complete
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return data
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def cached_projection(snapshot, saved, *, live, changed=()):
    """Cached history is readable evidence, never authority for a merge reply."""
    facts = dict(actions={}, other_actions=[], owners={}, orders=set(), unknown=True, history={}, ready={})
    facts.update(cached=True, inventory_live=live, questions_at=saved.get('questions_at') if saved else None)
    authority = (saved if saved.get('phase') == 'complete' else saved.get('last_complete')) if saved else None
    before = authority['snapshot'] if authority else (saved['snapshot'] if saved else {})
    same_viewer = before.get('viewer', '').casefold() == snapshot['viewer'].casefold()
    old = (authority or saved)['facts'] if saved and same_viewer else {}
    current = saved['facts'] if saved and saved['snapshot']['viewer'].casefold() == snapshot['viewer'].casefold() else {}
    facts['source_notice'] = current.get('source_notice', '')
    if not same_viewer:
        facts['questions_at'] = None
    heads = {str(p['number']): p['headRefOid'] for p in before.get('prs', [])} if same_viewer else {}
    wanted = {str(pr['number']) for pr in snapshot['prs']}
    facts['history'] = {n: h for n, h in current.get('history', {}).items() if n in wanted}
    if saved and not saved.get('chats_read') and saved.get('phase') in ('list', 'actions', 'chats') and time.time()-(saved.get('refresh_started_at') or 0) > 2*REFRESH_SECONDS:
        facts['history'] = {n: dict(h, read_failed=True) for n, h in facts['history'].items()}  # that read was killed before its end
    facts['owners'] = current.get('owners', {})
    facts['asked'], facts['typed'] = current.get('asked', {}), current.get('typed', [])
    refreshing = set(changed) & wanted
    withheld = set() if authority else set(wanted)
    complete = bool(authority and authority.get('refresh_end_at') is not None
                    and 0 <= time.time()-authority['refresh_end_at'] <= 600 and same_viewer and live
                    and not current.get('source_unavailable'))
    if not complete:
        refreshing.update(wanted)
    ready = {n: {tuple(row) for row in rows} for n, rows in old.get('ready', {}).items()}
    facts['unknown'] = old.get('unknown', True) if complete else True
    facts['workers_missing'] = old.get('workers_missing', False)
    facts['unverified_prs'] = old.get('unverified_prs', [])
    for pr in snapshot['prs']:
        n = str(pr['number'])
        action = old.get('actions', {}).get(n)
        matches = heads.get(n) == pr['headRefOid'] and (not action or action.get('head') == pr['headRefOid'])
        eligible = complete and matches and n not in refreshing
        if not eligible:
            if action or ready_at_head(ready, n, pr['headRefOid']) or not matches:
                refreshing.add(n)
            if action or ready_at_head(ready, n, pr['headRefOid']):
                withheld.add(n)
        else:
            if action:
                facts['actions'][n] = action
            facts['ready'][n] = set(ready.get(n, ())) | set(ready.get('*', ()))
            if n in old.get('orders', []):
                facts['orders'].add(n)
    facts['other_actions'] = [dict(row, refreshing=not complete or '' in changed)
                              for row in old.get('other_actions', current.get('other_actions', []))]
    facts['refreshing'], facts['withheld'] = refreshing, withheld
    # The verdict column reads proof bound to its head. The reply word itself still waits for the refresh.
    facts['proven'] = {pr: rows | {('report', heads[pr])} if old.get('actions', {}).get(pr, {}).get('kind') == 'merge' and
                       old['actions'][pr].get('head') == heads.get(pr) else rows
                       for pr in wanted for rows in [set(ready.get(pr, ())) | set(ready.get('*', ()))]}
    facts['times'] = current.get('times', {})
    return facts


def ledger_positions(roots):
    import decision_ledger, obligations, record_sync, stat
    positions = []
    for root in roots:
        for kind, path in (('decisions', Path(root)/decision_ledger.STORE), ('asks', obligations.ledger_path(root))):
            row = dict(root=str(root), path=str(path), kind=kind, inode=None, size=0)
            if kind == 'decisions':  # lines, not bytes: they stand in the config database, not in one file
                size, last = record_sync.tip(root, 'decisions')
                positions.append(dict(row, size=size, last=last))
                continue
            try:
                if not stat.S_ISREG(path.stat().st_mode):
                    raise OSError('ledger is not a regular file')
                with path.open('rb') as stream:
                    st = os.fstat(stream.fileno())
                    row.update(inode=st.st_ino, size=st.st_size)
            except FileNotFoundError:
                pass
            except OSError:
                row['error'] = True
            positions.append(row)
    return positions


def local_changes_since_save(root, saved, snapshot):
    """Only bytes appended after the pre-projection cursors; no clock or projection replay."""
    if not saved:
        return set()
    import decision_ledger, obligations, record_sync
    authority = saved if saved.get('phase') == 'complete' else saved.get('last_complete', saved)
    facts = authority['facts']
    wanted = {str(pr['number']) for pr in snapshot['prs']}
    all_changed = wanted | {''}
    positions = facts.get('ledger_positions')
    if not positions:
        return all_changed
    changed = set()
    replies = [word.casefold() for row in list(facts.get('actions', {}).values())+facts.get('other_actions', [])
               for word in row.get('replies', [])]
    for position in positions:
        if position.get('error'):
            return all_changed
        path = Path(position['path'])
        source = Path(position['root'])
        try:
            if position['kind'] == 'decisions':
                size = position['size']
                if size and record_sync.made(''.join(record_sync.lines(source, 'decisions')[size - 1:size])) != position['last']:
                    return all_changed  # the line that was the last one then stands elsewhere now
                rows = decision_ledger.signed_rows(source, ('decision', 'bind', 'cancel', 'rearm', 'standing',
                                                          'standing-end'), after=position['size'], strict=True)
                for row in rows:
                    if row.get('t') == 'decision' and row.get('action') not in decision_ledger.ACTIONS:
                        return all_changed
                    number = str(row.get('pr') or row.get('target') or '')
                    changed.update({number} if number in wanted else all_changed)
                continue
            with path.open('rb') as stream:
                st = os.fstat(stream.fileno())
                if position['inode'] is not None and (st.st_ino != position['inode'] or st.st_size < position['size']):
                    return all_changed
                offset = position['size']
                stream.seek(offset)
                text = stream.read().decode('utf-8')
            if not text:
                continue
            asks = obligations.ledger_asks(text)
            if not asks and text.strip() and ('· ask ·' in text or not text.lstrip().startswith('## ')):
                return all_changed
            for _, _, ask in asks:
                refs = obligations.user_pr_refs(ask, source) & wanted
                normalized = ask.casefold().strip()
                table_question = bool(re.fullmatch(
                    r'(?:(?:ok(?:ay)?|so|hey|please)[, ]+)*show my (?:q and as|q&as?|questions(?: and answers)?|answers|prs|status)[.!?]*',
                    normalized))
                if (obligations.question_only(ask) or table_question) and normalized not in replies:
                    continue
                answer = any(word.startswith(normalized+' ') or word == normalized for word in replies)
                control = decision_ledger.DECISION_WORDS.search(ask)
                feedback = re.search(r'\b(?:change|fix|revise|remove|add|instead|wrong|broken|prefer|choose)\b', ask, re.I)
                if control or answer or (not obligations.question_only(ask) and (refs or feedback)):
                    changed.update(refs or all_changed)
        except FileNotFoundError:
            if position['inode'] is not None:
                return all_changed
        except (OSError, ValueError):
            return all_changed
    return changed


REFRESH_SECONDS = 60


def refresh_facts_in_background(root, history_seconds):
    from prompt_hook import deferred_context
    deferred_context('pr-status', dict(cwd=str(root), session_id='pr-status', hook_event_name='UserPromptSubmit'),
                     [sys.executable, str(Path(__file__).resolve()), '--orchestrator', '--refresh-facts',
                      '--root', str(root), '--history-seconds', str(history_seconds),
                      '--refresh-deadline', str(time.monotonic()+REFRESH_SECONDS)], budget=REFRESH_SECONDS, coalesce=False)


def render_orchestrator(snapshot, facts, details=True):
    """The three tables, how fresh they are and every ask that belongs to no PR; with `details` the grouped rows below."""
    now = datetime.fromisoformat(snapshot['at'])
    urls = {str(pr['number']):pr['url'] for pr in snapshot['prs']}
    groups = {name: [] for name in ('Actionable', 'Merging', 'In progress', 'Stale or conflicting')}
    glance, incomplete, again = {name: [] for name in GLANCE_HEADERS}, [], []
    for pr in snapshot['prs']:
        n = str(pr['number'])
        action = facts['actions'].get(n)
        owner = facts['owners'].get(n)
        ci = ci_state(pr)
        history = facts.get('history',{}).get(n,{})
        listed = facts.get('replies', {}).get(n)
        if listed and action and (action.get('at') or 0) > listed['at']:
            listed = None  # a newer verified handback carries its own words
        words = listed['words'] if listed else []
        unfinished = pending_findings(history,pr['headRefOid'],action)
        if unfinished and action:
            action = None
        stale = now - datetime.fromisoformat(pr['updatedAt'].replace('Z', '+00:00')) > timedelta(days=7)
        refresh = pr.get('mergeable') == 'CONFLICTING' or pr.get('mergeStateStatus') in ('DIRTY', 'BEHIND')
        if pr['state'] != 'OPEN':
            raise ValueError('Authored open inventory changed during collection')
        reported = (not unfinished and n not in facts.get('refreshing', set()) and
                    pr.get('reviewCurrent') == [] and
                    (live_merge_clean(pr) or waits_only_on_main(pr)) and not pr.get('autoMergeRequest') and
                    not pr.get('mergeQueueEntry') and ready_at_head(facts.get('ready', {}), n, pr['headRefOid']))
        ordered_at = 0 if words else merge_word_at(history, n)
        if ordered_at:  # he gave the word: asking for it again is the repeat he complained about
            reported = False
            if action and action.get('kind') == 'merge':
                action = None
        offered = words or (action or {}).get('replies') or ([f'merge #{n}'] if reported else [])
        note = gap = ''
        since = (listed or action or {}).get('since') or (action or {}).get('at') or 0
        if any(MERGE_WORD.match(w) for w in offered):
            gap = ('hosted review version needs verification or refresh' if pr.get('reviewCurrent') != [] else merge_gap(history, since))
            if gap and not all(ONLY_MERGE.fullmatch(w) for w in offered):
                if MERGE_WORD.match(offered[0]) or not any(re.match(r'close\b', w, re.I) for w in offered):  # the pick stands first
                    note = ', takes effect once it can merge'
            elif gap:
                still = [w for w in offered if not MERGE_WORD.match(w)]
                gap += f" ({reply_links(still, urls)} is still open)" if still else ''
                listed, words, action, reported = dict(words=[], pick='', left=gap, at=0), [], None, False
        gaps = ask_gaps(listed) if words else []
        if gaps:
            incomplete.append(f"#{n}: {', '.join(gaps)}")
        if gaps and bare_ask(listed):
            left = 'the question to you still needs ' + ', '.join(gaps)
            listed, words, gaps = dict(words=[], pick='', left=left, at=0), [], []
        if words:
            group, owner, action = 'Actionable', 'Simon', dict(kind='decision', at=listed['at'], replies=words)
            detail = 'Your reply is open · Reply ' + reply_links(words, urls)
        elif pr.get('autoMergeRequest') or pr.get('mergeQueueEntry') or n in facts['orders'] or ordered_at and not action:
            group, detail = 'Merging', 'Merge ordered or queued'
        elif listed:
            group, detail = 'In progress', 'Nothing needed yet' + (' · Left: ' + listed['left'] if listed['left'] else '')
            owner = owner or 'Orchestrator'
        elif reported and not (action and action.get('kind') == 'decision'):
            group = 'Actionable'
            tested = 'tested at this head' if waits_only_on_main(pr) else 'live checks pass'
            detail = (f"Ready at {pr['headRefOid'][:9]}: READY report or gate PASS at this head, {tested}"
                      ' · Reply ' + reply_links([f"merge #{n}"], urls))
            action = dict(kind='merge', head=pr['headRefOid'], at=0)
            owner = 'Simon'
        elif owner:
            group, detail = 'In progress', 'Worker owns this PR'
        elif (action and action['head'] == pr['headRefOid'] and ci == 'pass' and not pr['isDraft']
              and (action['kind'] != 'merge' or pr.get('reviewCurrent') == [])
              and (action['kind'] not in ('merge', 'close') or
                   (pr.get('mergeable') == 'MERGEABLE' and pr.get('mergeStateStatus') in ('CLEAN', 'HAS_HOOKS')
                    and pr.get('reviewDecision') not in ('REVIEW_REQUIRED', 'CHANGES_REQUESTED')))):
            group = 'Actionable'
            link = action['link']
            detail = action['detail'] + (' [Inspect](' + link + ')' if link != pr['url'] else '')
            detail += ' · Reply ' + reply_links(action['replies'],urls)
            owner = 'Simon'
        elif unfinished:
            group, detail = 'In progress', 'Outstanding finding: '+', '.join(unfinished)
        elif stale or refresh:
            group = 'Stale or conflicting'
            detail = 'Stale over 7 days' if stale else 'Behind or in conflict with main'
        else:
            group = 'In progress'
            detail = ('Draft' if pr['isDraft'] else 'Fix failing checks' if ci == 'fail' else
                      'Waiting for checks' if ci == 'pending' else 'Current readiness unverified')
        if refresh and group != 'Merging' and not ordered_at:
            detail += ' · Joins on your word'
        merge_ready = group == 'Actionable' and not words and (current_merge_handback(pr,action) or reported)
        if merge_ready:
            reason = 'Current-head handback and required checks pass'
        elif group == 'Actionable':
            reason = 'Your review is pending' if action['kind']=='feedback' else 'Your decision is pending'
        else:
            reason = detail
        verdict = glance_ready(pr, facts, history, bool(offered) and not_yet(history, since))
        if verdict == 'Yes' and not merge_ready:  # the table and the details never disagree
            merge_ready, reason = True, 'Checks and proof hold at this head' + (', joins on your word' if refresh else '')
        host = facts.get('folded', {}).get(n)
        first = (listed['pick'] if words and listed['pick'] in words else (words or (action or {}).get('replies') or [''])[0]) if group == 'Actionable' else ''
        closing = bool(re.match(r'close\b', first, re.I))
        if closing or host:  # "Yes" beside "Close now" confused the reader (24 Dec 2026): there is nothing left to merge
            merge_ready, reason = False, f'Its changes are in #{host}' if host else 'Offered to be closed'
            verdict = 'No: its changes are in ' + link_pr_mentions('#'+host, urls) if host else 'No: to be closed'
        context = context_lines(history,merge_ready,reason,pr.get('headRefOid'))
        detail += ''.join('<br>• '+line for line in context)
        row = f"| {pr_heading(pr,urls)} | {cell(link_pr_mentions(detail,urls))} | {ci} | {cell(owner or 'Owner unconfirmed')} |"
        groups[group].append((-(action.get('at') or 0 if group == 'Actionable' else 0), pr['number'], row))
        unverified = (facts['unknown'] and not action and not pr['isDraft'] and ci not in ('fail', 'pending')
                      and group != 'Merging' and (facts.get('workers_missing') or n in facts.get('unverified_prs', [])))
        # No words anywhere means nothing waits for him, once the replies that could hold them were read.
        read = group == 'Merging' or was_read(history) and not facts.get('asks_unread')
        replies = words or (action.get('replies', [f'merge #{n}']) if group == 'Actionable' and not listed else [])
        state = ''
        if not replies:
            if group != 'Merging' and not listed and n in facts.get('refreshing', set()):
                # Only a saved reply that waits for its check, or a first read, says so.
                state = ('its proof is being checked again' if n in facts.get('withheld', facts['refreshing']) else
                         '' if read else 'chats not read yet')
            elif unverified:
                state = 'not verified'
            elif not read:
                state = 'chats not read yet'
        newest = max((d for d in history.get('decisions', []) if d.get('action') == 'merge'), key=lambda d: d['at'], default={})
        waits = f"conditional, prove first: {newest['condition']}" if newest.get('condition') and verdict != 'Yes' else ''  # Yes is the PASS that shows it
        said, reason = glance_cell(history, n, urls), verdict.removeprefix('Yes').removeprefix('No: ').lstrip(', ')
        if replies:
            chosen = listed['pick'] if words and listed['pick'] in words else replies[0]
            effects, look = ((listed.get('effects') or {}, listed.get('look') or '') if words else
                             ({}, f"[look here]({action['link']})" if action.get('link') and action['link'] != pr['url'] else ''))
            shown = '<br>'.join(reply_links([w], urls) + (' (my pick)' if words and w == listed['pick'] else '') +
                                (f': {link_pr_mentions(cell(does), urls)}' if (does := reply_effect(w, effects)) else '') for w in replies)
            question, about = ((listed or {}).get(k) or '' for k in ('question', 'about'))
            about = about+': ' if _says_something(about) else ''
            question = question if _says_something(question) else (not words and action.get('kind') in ('decision', 'feedback') and
                                                          _short(action.get('detail') or '', ANSWER_SHOWN, n)) or (
                'Merge it now?' if MERGE_WORD.match(chosen) else about+'close it?' if re.match('close', chosen, re.I) else about+'which one?')
            question = _bare(question, n)
            question = question[:1].upper()+question[1:]
            if MERGE_WORD.match(chosen) and not note and not verdict.startswith('Yes'):
                note = f', not ready yet: {reason}'  # his word may stand before the proof does
            again.append(((closing or bool(host), effect_rank(pr), pr['number']), link_pr_mentions('#'+n, urls) + ': ' + _short(question, 110) + ' ' + ' or '.join(reply_links([w], urls) for w in replies)))
            glance['needs'].append(((closing or bool(host), effect_rank(pr), pr['number']),
                                    f"| {glance_heading(pr)} | {said} | **{link_pr_mentions(cell(question), urls)}**{('<br>Look: '+look) if look else ''}<br>{shown}{note}{('<br>Missing here: '+cell(', '.join(gaps))) if gaps else ''} |"))
        elif group == 'Merging':
            entry, auto = pr.get('mergeQueueEntry') or {}, pr.get('autoMergeRequest') or {}
            ordered = ordered_at or max((d['at'] for d in history.get('decisions', []) if d.get('action') == 'merge'), default=0)
            order = ((0, entry.get('position') or 0) if entry else (1, obligations_stamp(auto.get('enabledAt') or '')) if auto else
                     (2, ordered or time.time()))
            left = reason or ('' if verdict == 'Yes' else 'nothing seen')
            left = '; '.join(filter(None, (waits, left)))
            if not left and (pr.get('mergeable') == 'CONFLICTING' or pr.get('mergeStateStatus') == 'DIRTY'):
                left = 'conflicts with main'
            glance['merges'].append(((order, pr['number']), f"| {glance_heading(pr)} | {said} | {cell(left or '-')} | {ready_about(pr, facts)} |"))
        else:
            held = any(d.get('action') == 'hold' and d.get('status') in ('pending', 'waiting') for d in history.get('decisions', []))
            parts = [f'closes with {link_pr_mentions("#"+host, urls)}' if host else '', plain_line(gap or (listed or {}).get('left') or '', 2000),
                     'on hold on your word' if held else '', waits, '' if host else 'an open finding' if unfinished else reason, state]
            left = '; '.join(dict.fromkeys(cell(p) for p in parts if p)) or 'its last check, then it comes to you'
            glance['work'].append(((bool(host), effect_rank(pr), pr['number']), f"| {glance_heading(pr)} | {said} | {left} | {ready_about(pr, facts)} |"))
    waiting = facts.get('waiting', [])
    for row in waiting or []:  # after the pull requests of the same effect, the oldest first
        ask, line, short = glance_ask(row, now, urls)
        key = (False, ask_rank(ask), 10**7 + (row.get('ts') or 0))
        glance['needs'].append((key, line))
        again.append((key, short))
        if 'Missing here: ' in line:
            incomplete.append(f"‘{(ask['words'] or [ask['question']])[0]}’: {line.rpartition('Missing here: ')[2].rstrip(' |')}")
    if incomplete and facts.get('tell_gaps'):  # for the agent that runs this, not for him
        print('These asks are incomplete: table 1 names what is missing, and one with nothing but a reply word stays in table 2. '
              'Complete them in the newest questions-*.md, then run this again:\n' +
              '\n'.join(incomplete), file=sys.stderr)
    lines = []
    for name, rows in glance.items():
        lines += [f"**{GLANCE_TITLES[name]}: {len(rows) or 'none'}**", '']
        if rows:
            lines += [GLANCE_HEADERS[name], '|'+'---|'*(GLANCE_HEADERS[name].count('|')-1), *(row for _, row in sorted(rows)), '']
    lines += glance_others(snapshot.get('others'))
    lines += facts.get('unanswered') or []
    stamp = facts.get('questions_at')
    read_at = datetime.fromtimestamp(stamp).astimezone() if stamp is not None else None
    clock_format = '%H:%M' if read_at and read_at.date() == datetime.now().astimezone().date() else '%d %b %H:%M'
    questions_age = ('Questions as of '+read_at.strftime(clock_format)
                     if stamp is not None else ('Questions not read yet' if facts.get('cached') else 'Questions just read'))
    unread = max([h.get('unread', 0) for h in facts.get('history', {}).values()] or [0])
    if stamp is not None and (minutes := int((time.time()-stamp)//60)) >= 1:
        questions_age += f' ({minutes} min ago)' if minutes < 120 else f' ({minutes//60} h ago)'
    lines.extend([''] if lines[-1] else [])
    lines.append(questions_age+'.')
    if unread:
        lines.append(f'{unread} chats not read yet.')
    if facts.get('chats_behind'):
        lines.append(f"{facts['chats_behind']} chats changed since then and are not read yet: his newest words can be missing.")
    if waiting is None:
        lines.append('The open questions to you that have no pull request could not be read, so some can be missing here.')
    for machine, count in sorted((facts.get('waiting_elsewhere') or {}).items()):
        lines.append(f"{count} open question{'s' * (count > 1)} to you on {machine} {'are' if count > 1 else 'is'} not shown here.")
    if facts.get('source_notice'):
        lines.append(facts['source_notice'])
    brief = list(lines)
    lines.extend(['',
                  f"{snapshot['repo']} · {len(snapshot['authored_open'])} authored open PRs"])
    if facts.get('inventory_live') is False:
        lines.append('Saved PR list as of '+now.strftime('%H:%M')+'. Being refreshed.')
        brief.append(lines[-1])
    for group, rows in groups.items():
        lines.extend(['', f"## {group} ({len(rows) + (len(facts.get('other_actions', [])) if group == 'Actionable' else 0)})", ''])
        if rows:
            lines.extend(['| PR | State / reply words | CI | Owner |', '|---|---|---|---|'])
            lines.extend(row for _, _, row in sorted(rows))
        if group == 'Actionable':
            for action in facts.get('other_actions', []):
                ending = ('being refreshed' if action.get('refreshing') else 'Reply '+reply_links(action['replies'],urls))
                lines.append(f"- [{action['target']}]({action['link']}) {link_pr_mentions(action['detail'],urls)} · {ending}")
                brief.append(lines[-1])
        if group == 'Actionable' and facts['unknown']:
            lines.append('Current readiness is unverified for some items.')
    ending = ['', AGAIN, *(f'{i}. {line}' for i, (_, line) in enumerate(sorted(again), 1))] if again else []
    answer = '\n'.join(lines + ending)
    verify_answer(snapshot, answer, require_glance=True)
    return answer if details else '\n'.join(brief + ending)


def record_qa(snapshot, facts, answer='', root=None):
    """Counts only, for the acceptance observation (orchestrator-log.jsonl, t=pr-status-qa). Never fails the answer."""
    try:
        import orchestrator_log
        history = facts.get('history', {})
        with_qa = sum(1 for pr in snapshot['prs'] if (history.get(str(pr['number'])) or {}).get('questions'))
        pairs = [row for pr in snapshot['prs'] for row in glance_pairs(history.get(str(pr['number'])) or {})]
        unread = max([(h or {}).get('unread', 0) for h in history.values()] or [0])
        row = dict(t='pr-status-qa', at=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                   rows=len(snapshot['prs']), with_qa=with_qa, unread=unread, **count_open(root, answer),
                   pairs=len(pairs), unanswered=sum(row[2] == UNANSWERED for row in pairs),
                   cached=bool(facts.get('cached')))
        orchestrator_log._append([row], orchestrator_log.log_path())
        return row
    except Exception:  # Telemetry is side work: a failed write leaves the status answer unchanged.
        return None


def verify_answer(snapshot, answer, *, require_glance=False):
    """Reject the reported failure: a session subset substituted for the full inventory."""
    expected = {pr["url"] for pr in snapshot["prs"]}
    numbers = {pr["number"] for pr in snapshot["prs"]}
    required = set(snapshot["authored_open"]) | set(snapshot["review_requested"]) | set(snapshot["session_prs"])
    if required - numbers:
        raise ValueError("PR status inventory dropped required PRs")
    table, detail = split_glance_table(answer)
    if (require_glance or snapshot.get('glance_required')) and not table:
        raise ValueError('PR status coverage failed: questions table missing')
    rows = r"^\| \[#[0-9]+[^\n]*?\]\(([^)]+)\)"
    # The questions table alone is a whole answer; grouped rows below it are checked as soon as there is one.
    patterns = [(detail, rows)] if not table or re.search(rows, detail, re.M) else []
    if table:
        patterns.append((table, r"^\| \[PR #[0-9]+[^\n]*?\]\(([^)]+)\)"))
    for text, pattern in patterns:
        counts = Counter(re.findall(pattern, text, re.M))
        missing = expected - counts.keys()
        duplicated = [url for url in expected if counts[url] > 1]
        extra = counts.keys() - expected
        if missing or duplicated or extra:
            raise ValueError(f"PR status coverage failed: {len(missing)} missing, {len(duplicated)} duplicated, {len(extra)} extra")


# The live list takes 3.5 to 4.3 s on a busy Mac (2026-12-24). A 3 s limit always lost it: every row stayed "being refreshed".
LIVE_LIST_SECONDS = 7
FIRST_LIST_SECONDS = 25  # nothing is saved yet, so the list is the whole answer


NEW_CHATS_SECONDS = 7


def new_chat_rows(root, saved, wanted, budget=NEW_CHATS_SECONDS):
    """What the chats changed since the saved read say: the question rows, the reply words, his short messages, how many of
    those chats stayed unread, and when this read began. None without a saved read. The saved read knows the checkouts, so no
    Git call is made here."""
    since = (saved or {}).get('questions_at')
    if not since:
        return None
    began, replies = time.time(), {}
    roots = list(dict.fromkeys([str(root), *(row['root'] for row in saved['facts'].get('ledger_positions') or [])]))
    rows, unread = transcript_history(roots, wanted, budget=budget, replies=replies, since=since-5)
    return dict(rows=rows, replies=replies, unread=unread, at=began)


def with_new_chats(root, saved, snapshot, new):
    """The saved facts with those rows folded in, at the time of this read, and kept for the next one. A saved view 90 minutes
    old hid his merge word and three long messages (2026-12-24): the refresh ran only after a call, and was killed before it
    reached the chats. A chat that stayed unread keeps the old time, and the answer names it."""
    facts, wanted = saved['facts'], {str(pr['number']): pr for pr in snapshot['prs']}
    history = dict(facts.get('history', {}))
    for n, pr in wanted.items():
        # A PR opened after the saved read is named in no older chat.
        old = history.get(n) or dict(questions=[], unread=int(obligations_stamp(pr.get('createdAt') or '') < saved['questions_at']))
        history[n] = merge_history(old, new['rows'].get(n, []), old.get('decisions', []), [])
    asked = latest_asks((row for row in new['replies'].get('asks', []) if row[1] in wanted), facts.get('asked', {}))
    cutoff = time.time() - REPLY_WORDS_DAYS * 86400
    typed = {(at, text) for at, text in [*facts.get('typed', []), *((obligations_stamp(at), text) for at, text in
                                                                 new['replies'].get('typed', []))] if at >= cutoff}
    merged = dict(saved, facts=dict(facts, history=history, asked=asked, typed=sorted(typed),
                                    times=latest_times(new['replies'].get('times', []), facts.get('times', {}))))
    if new['unread']:
        return merged
    merged.update(questions_at=new['at'], chats_read=True)
    try:
        import atomic_file
        path = facts_path(root)
        if json.loads(path.read_text()).get('saved_at') == saved.get('saved_at'):  # a background read saved nothing newer
            atomic_file.write_text(path, json.dumps({k: v for k, v in merged.items() if k not in ('last_complete', 'chats_read')},
                                                    default=list), mode=0o600)
    except (OSError, ValueError, TypeError, AttributeError):
        pass  # the next call reads the same chats again
    return merged


def fast_orchestrator(args):
    """Print the saved facts with the chats changed since; only a cold cache waits for a bounded list. No policy read."""
    from concurrent.futures import ThreadPoolExecutor
    root = args.root.resolve()
    saved = saved_facts(root)
    live = True
    began = time.monotonic()
    reader = ThreadPoolExecutor(1)
    # The chats are read beside GitHub's list, so the answer takes no longer than the slower of the two.
    reading = reader.submit(new_chat_rows, root, saved, [pr['number'] for pr in saved['snapshot']['prs']]) if saved else None
    reader.shutdown(wait=False)
    try:
        snapshot = collect(args.gh, root, args.repo, [], datetime.now().astimezone(), authored_only=True, inventory_only=True,
                           deadline=time.monotonic()+(LIVE_LIST_SECONDS if saved else FIRST_LIST_SECONDS))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        live = False
        if saved:
            snapshot = saved['snapshot']
        else:
            print('PR list not read yet. Questions not read yet. Being refreshed.', flush=True)
            refresh_facts_in_background(root, args.history_seconds)
            return 1
    try:
        try:
            changed = local_changes_since_save(root, saved, snapshot)
        except (ValueError, TypeError, KeyError, AttributeError):  # saved by an older version: everything may have changed, and the tables still print
            changed = {str(pr['number']) for pr in snapshot['prs']} | {''}
        behind = 0
        try:
            new = reading.result() if reading else None
            if new and {str(pr['number']) for pr in snapshot['prs']} - set(new['rows']):  # a PR opened since: its index is warm now
                new = new_chat_rows(root, saved, [pr['number'] for pr in snapshot['prs']],
                                    max(1, NEW_CHATS_SECONDS-(time.monotonic()-began)))
            if new:
                saved, behind = with_new_chats(root, saved, snapshot, new), new['unread']
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            behind = 1  # the saved words stand, and the answer says that newer ones can be missing
        facts = cached_projection(snapshot, saved, live=live, changed=changed)
        facts['chats_behind'] = behind
        for n, rows in gate_passes(snapshot['repo']).items():  # a gate run since the saved read counts at once
            facts['proven'][n] = facts['proven'].get(n, set()) | rows
            if n not in facts['refreshing']:
                facts['ready'][n] = facts['ready'].get(n, set()) | rows
        facts['folded'] = folded_into(root, snapshot['prs'])
        facts['replies'] = open_replies(snapshot, facts)
        facts['waiting'] = waiting_asks(root, facts)
        facts['unanswered'] = unanswered_lines(root)
        snapshot['glance_required'] = facts['tell_gaps'] = True
        if args.snapshot:
            args.snapshot.write_text(json.dumps(snapshot, indent=2)+'\n')
        answer = render_orchestrator(snapshot, facts, details=getattr(args, 'details', False))
        print(answer, flush=True)
        keep_print(answer, facts['waiting'])
        record_qa(snapshot, facts, answer, root)
        return 0
    except (ValueError, TypeError, KeyError) as exc:
        print(f'PR questions are being refreshed; the saved view could not be rendered ({type(exc).__name__}: {str(exc)[:80]}).', flush=True)
        return 1
    finally:
        refresh_facts_in_background(root, args.history_seconds)


def full_orchestrator_facts(root, snapshot, history_seconds, *, deadline=None):
    started = time.time()
    saved = saved_facts(root)
    previous = cached_projection(snapshot, saved, live=True)
    last_questions_at = previous['questions_at']
    save_failed = False
    def store(facts, phase, questions_at=...):
        nonlocal save_failed
        if save_failed:
            return
        try:
            save_facts(root, snapshot, facts, phase=phase, questions_at=questions_at, started_at=started)
        except OSError:
            save_failed = True
            print('PR facts could not be saved; the answer is still shown.', file=sys.stderr)
    store(previous, 'list', previous['questions_at'])
    def publish(facts, phase):
        nonlocal last_questions_at
        wanted = {str(pr['number']) for pr in snapshot['prs']}
        history = {n: h for n, h in previous.get('history', {}).items() if n in wanted}
        kept = False
        for number, fresh in facts.get('history', {}).items():
            if number not in wanted:
                continue
            if fresh.get('unread') and number in history:
                questions = merge_history(dict(questions=history[number].get('questions', [])),
                                          fresh.get('questions', []), [], [])['questions']
                old_typed = history[number].get('typed_questions', [q for q in history[number].get('questions', [])
                                                                  if q.get('source') != 'PR comment'])
                new_typed = fresh.get('typed_questions', [q for q in fresh.get('questions', [])
                                                         if q.get('source') != 'PR comment'])
                typed_questions = merge_history(dict(questions=old_typed), new_typed, [], [], typed=False)['questions']
                fresh = dict(fresh, questions=questions, typed_questions=typed_questions)
                if phase == 'chats' and was_read(history[number]):
                    # This read still runs. Until it ends, what the last finished read covered stays covered, at its time.
                    fresh['unread'], kept = 0, True
            history[number] = fresh
        if facts.get('source_unavailable'):
            history = {n: dict(h, read_failed=True) for n, h in history.items()}
        # A chat read that is not finished adds to the saved reply words, and never drops them.
        partial = 'asked' not in facts or any(h.get('chats_unread', h.get('unread')) for h in facts.get('history', {}).values())
        asked = {n: row for n, row in (previous.get('asked', {}) if partial else {}).items() if n in wanted}
        current = dict(facts, history=history, asked=latest_asks(((at, n, *rest) for n, (at, *rest) in
                                                                  facts.get('asked', {}).items()), asked),
                       typed=(facts.get('typed') or previous.get('typed', [])) if partial else facts['typed'],
                       times={**(previous.get('times', {}) if partial else {}), **facts.get('times', {})})
        stamps = [h['questions_at'] for h in facts.get('history', {}).values() if h.get('questions_at') is not None]
        if stamps and not kept:
            last_questions_at = max(stamps)
        store(current, phase, last_questions_at)
        return current
    try:
        facts = orchestrator_facts(root, snapshot, history_seconds, progress=publish, history_deadline=deadline)
    except OSError:
        facts = dict(previous, source_unavailable=True, unknown=True)
        print('PR source read unavailable; the last complete facts are retained.', file=sys.stderr)
    if facts.get('source_unavailable'):
        facts = dict(facts, actions={}, ready={}, orders=set(), refreshing={str(pr['number']) for pr in snapshot['prs']})
    return publish(facts, 'partial' if facts.get('source_unavailable') else 'complete')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--repo", help="OWNER/REPO, default: repository at --root")
    parser.add_argument("--gh", default="gh", help="CLI executable from the resolved connector route")
    parser.add_argument("--session-pr", type=int, action="append", default=[])
    parser.add_argument("--evidence", type=Path, help="JSON keyed by PR number: head, owner, ready, gate, merging, blocked_reason, decision, remaining")
    parser.add_argument("--history-seconds", type=float, default=120.0,
                        help="Budget for reading every repository transcript's PR question history (incremental index)")
    parser.add_argument('--details', action='store_true', help='With --orchestrator: also print the grouped rows below the questions table')
    parser.add_argument('--refresh-facts', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--refresh-deadline', type=float, help=argparse.SUPPRESS)
    parser.add_argument("--snapshot", type=Path, help="Write the fetched inventory JSON for answer verification")
    parser.add_argument("--verify-answer", type=Path, help="Verify a final draft against the saved --snapshot; no service calls")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--pr", type=int, help="Read one explicitly requested PR")
    scope.add_argument("--orchestrator", action="store_true", help="Show all authored open PRs with verified actions first")
    args = parser.parse_args()
    try:
        if args.verify_answer:
            if not args.snapshot:
                parser.error("--verify-answer requires --snapshot")
            verify_answer(json.loads(args.snapshot.read_text()), args.verify_answer.read_text())
            print("PASS: every inventory PR appears exactly once")
            return 0
        import obligations
        if args.orchestrator and not args.refresh_facts:
            return fast_orchestrator(args)
        deadline = (args.refresh_deadline or time.monotonic()+60) if args.refresh_facts else None
        options = dict(deadline=deadline) if deadline is not None else {}
        snapshot = collect(args.gh, args.root, args.repo, args.session_pr, datetime.now().astimezone(),
                           authored_only=args.orchestrator, individual=args.pr, retain_merged=obligations.retain_product_inventory,
                           retain_scope=obligations.retain_product_scope, **options)
        if args.orchestrator:
            snapshot['glance_required'] = True
        evidence = json.loads(args.evidence.read_text()) if args.evidence else {}
        if args.snapshot:
            args.snapshot.write_text(json.dumps(snapshot, indent=2) + "\n")
        if args.orchestrator:
            facts = full_orchestrator_facts(args.root.resolve(), snapshot, args.history_seconds, deadline=deadline)
            facts['replies'] = open_replies(snapshot, facts)
            facts['waiting'] = waiting_asks(args.root.resolve(), facts)
            facts['unanswered'] = unanswered_lines(args.root.resolve())
            answer = render_orchestrator(snapshot, facts, details=args.details)
            print(answer)
            record_qa(snapshot, facts, answer, args.root.resolve())
        else:
            same_repo = obligations._repo_url(args.root).casefold() == ('https://github.com/'+snapshot['repo']).casefold()
            projection = orchestrator_facts(args.root.resolve(), snapshot, args.history_seconds) if same_repo else {}
            print(render(snapshot, evidence, projection))
        return 0
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"PR status unavailable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
