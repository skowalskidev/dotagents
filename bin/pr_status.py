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

from ci_checks import latest_checks

FIELDS = """number title url state isDraft updatedAt mergedAt headRefOid mergeCommit { oid }
author { login } mergeable mergeStateStatus reviewDecision
mergeQueueEntry { id } autoMergeRequest { enabledAt }
commits(last: 1) { nodes { commit { oid messageHeadline statusCheckRollup { state } } } }"""
SEARCH = """query($search: String!, $endCursor: String) {
  viewer { login }
  search(query: $search, type: ISSUE, first: 100, after: $endCursor) {
    issueCount nodes { ... on PullRequest { %s } }
    pageInfo { hasNextPage endCursor }
  }
}"""
QUERY = SEARCH % FIELDS


def search(route, query, *, document=QUERY):
    expected_viewer = route.login
    pages = route.graphql(document, search=query, timeout=120, verify_viewer=True)
    rows, expected = {}, None
    for index, page in enumerate(pages):
        if page.get("errors"):
            raise RuntimeError("GitHub returned GraphQL errors; inventory is incomplete")
        if expected_viewer and page['data']['viewer']['login'].casefold() != expected_viewer.casefold():
            raise RuntimeError('Authenticated account changed during pagination')
        found = page["data"]["search"]
        expected = found["issueCount"] if expected is None else expected
        if expected != found["issueCount"]:
            raise RuntimeError("GitHub total changed during pagination; inventory is incomplete")
        if found.get('pageInfo', {}).get('hasNextPage') is True and index == len(pages) - 1:
            raise RuntimeError("Missing continuation page; inventory is incomplete")
        for pr in found["nodes"]:
            rows[pr["number"]] = pr
    if expected is None or len(rows) != expected:
        raise RuntimeError(f"Incomplete PR inventory: fetched {len(rows)} of {expected}; narrow the repo/date query")
    return list(rows.values())


FAILURES = {'FAILURE', 'ERROR', 'TIMED_OUT', 'ACTION_REQUIRED', 'STARTUP_FAILURE', 'CANCELLED', 'STALE'}
BASE_NOTE = 'needs main merge at merge time'
BASE_ERROR = re.compile(r'(?:error:\s*)?(?:origin/)?main is not an ancestor(?: of (?:HEAD|the PR head|this (?:branch|commit)|[0-9a-f]{7,40}))?[.!]?', re.I)


CHECK_RUN_FIELDS = "id name status conclusion startedAt completedAt detailsUrl checkSuite{app{id} workflowRun{event workflow{name}}}"
STATUS_FIELDS = "id context state createdAt"
HEAD_CHECK_FIELDS = """commits(last:1){nodes{commit{oid statusCheckRollup{state contexts(first:100){totalCount nodes{
... on CheckRun{%s} ... on StatusContext{%s}}}}}}}""" % (CHECK_RUN_FIELDS, STATUS_FIELDS)
QUEUE_FIELDS = "number title url state isDraft headRefOid mergeStateStatus author{login} " + HEAD_CHECK_FIELDS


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


def authored_check_rollups(route, repo):
    """Get GitHub's aggregate and individual attempts from the same authenticated head read."""
    prs = search(route, f"repo:{repo} is:pr is:open author:{route.login}", document=SEARCH % QUEUE_FIELDS)
    for pr in prs:
        if (not matches_repo(pr, repo) or pr.get("state") != "OPEN" or
                (pr.get("author") or {}).get("login", "").casefold() != route.login.casefold()):
            raise RuntimeError("Queue inventory differs from the verified account or repository")
        observed = head_check_rollup(pr)
        pr.pop("commits", None)
        pr["statusCheckRollup"] = []
        if observed is not None:
            state, checks = observed
            pr.update(statusCheckRollup=checks, checkRollupHead=pr["headRefOid"], checkRollupState=state)
    return prs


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
                pr=pull_request(route,repo,number)
                if pr.get('state')=='MERGED':
                    extras.append(pr)
    obligations.retain_product_inventory(root,repo,login,floor.timestamp(),cutoff.timestamp(),rows,extras)
    return rows+extras


def collect(cli, root, repo, session_prs, now, *, authored_only=False, individual=None, retain_merged=None, retain_scope=None):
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
    login = route.login
    if retain_scope:
        try:
            retain_scope(root,repo,login,([individual] if individual else session_prs))
        except (ValueError,OSError,subprocess.SubprocessError):
            pass
    if individual is not None:
        pr = pull_request(route,repo,individual)
        observe_base_failures(route,[pr],3,repo=repo)
        authored = [individual] if pr['state']=='OPEN' and pr['author']['login'].casefold()==login.casefold() else []
        return dict(repo=repo,viewer=login,at=now.isoformat(),prs=[pr],authored_open=authored,
                    review_requested=[],session_prs=[individual])
    if authored_only:
        owner,name=repo.split('/')
        identity=route.graphql('query {viewer{login} repository(owner:%s,name:%s){nameWithOwner}}' %
                               (json.dumps(owner),json.dumps(name)),verify_viewer=True)['data']
        if (identity['viewer']['login'].casefold()!=login.casefold() or
                identity['repository']['nameWithOwner'].casefold()!=repo.casefold()):
            raise RuntimeError('Authenticated account or repository differs from the checkout origin')
    authored = search(route, f"repo:{repo} is:pr is:open author:{login}")
    if any(not matches_repo(pr,repo) or pr['state']!='OPEN' or pr['author']['login'].casefold()!=login.casefold()
           for pr in authored):
        raise RuntimeError('Authored inventory differs from the verified account or repository')
    if authored_only:
        observe_base_failures(route,authored,3,repo=repo)
        return dict(repo=repo,viewer=login,at=now.isoformat(),prs=authored,
                    authored_open=sorted(pr['number'] for pr in authored),review_requested=[],session_prs=[])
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
            verified = (current_merge_handback(pr,action) and n not in projection.get('owners',{}) and
                        n not in projection.get('orders',set()))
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
    text = ' '.join(text.split())
    if 'github.com/' in text:
        url = obligations._repo_url(root) + '/pull/' + number
        text = re.sub(re.escape(url)+r'(?![\w/#?-])', '#'+number, text)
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


def pr_context(roots, numbers, session='', handbacks=None):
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
        ledger_text = obligations._ledger_text(root)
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
    return {n:dict(questions=sorted(items.values(),key=lambda item:item['at']),
                   findings=list(findings[n].values())) for n,items in history.items()}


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


def current_merge_handback(pr, action):
    return (action.get('kind') == 'merge' and action.get('head') == pr.get('headRefOid') and
            pr.get('state') == 'OPEN' and not pr.get('isDraft') and ci_state(pr) == 'pass' and
            not pr.get('autoMergeRequest') and not pr.get('mergeQueueEntry') and pr.get('mergeable') == 'MERGEABLE' and
            pr.get('mergeStateStatus') in ('CLEAN','HAS_HOOKS') and
            pr.get('reviewDecision') not in ('REVIEW_REQUIRED','CHANGES_REQUESTED'))


def context_lines(context, ready, reason, head=None):
    lines = ['Q: '+item['q']+' · '+('Corrected answer: ' if item['corrected'] else 'A: ')+
             (item['a'] or 'Answer unverified')+(' · Latest repeat awaits an attributable reply' if item.get('pending') else '')
             for item in context.get('questions',[])]
    if not lines:
        lines.append('Q&A: No verified question history available.')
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


def orchestrator_facts(root, snapshot):
    """Join native handbacks and signed orders to the inventory without filtering its rows."""
    import obligations
    import decision_ledger
    if obligations._repo_url(root).casefold() != ('https://github.com/' + snapshot['repo']).casefold():
        raise ValueError('checkout and inventory repository differ')
    try:
        sources = decision_ledger.policy_roots(root, snapshot['repo'])
    except decision_ledger.PolicyStateUnavailable:
        return dict(actions={}, other_actions=[], owners={}, orders=set(), unknown=True)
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
    history = pr_context(sources,[pr['number'] for pr in snapshot['prs']])
    for pr in snapshot['prs']:
        number = str(pr['number'])
        if number in history:
            history[number]['change'] = commit_summary(pr,root)
    return dict(actions={r['pr']: r for r in verified if r['pr']},
                other_actions=[r for r in verified if not r['pr']], owners=owners, orders=orders, unknown=unknown,
                history=history)


@lru_cache(maxsize=1)
def reference_formatter():
    import runpy
    return runpy.run_path(str(Path(__file__).resolve().parents[1]/'hooks/bare-reference-guard.py'))['transform_references']


def link_pr_mentions(text, urls):
    return reference_formatter()(text, urls)[0]


def pr_heading(pr, urls):
    number, title = pr['number'], pr['title']
    linked = link_pr_mentions(title,urls)
    if linked != title or '[' in title or '`' in title:
        return f"[#{number}]({pr['url']}) {cell(linked)}"
    return f"[#{number} {cell(title)}]({pr['url']})"


def reply_links(words, urls):
    replies = []
    for word in words:
        ref = re.fullmatch(r'[^/#\[\]]*?(?<!\w)#(\d+)',word)
        label = link_pr_mentions(word,urls)
        if ref and ref[1] in urls:
            token = '#'+ref[1]
            url = urls[ref[1]]
            if label.endswith('['+token+']('+url+')'):
                label = '['+word+']('+url+')'
        replies.append('‘'+label+'’')
    return ' or '.join(replies)


def render_orchestrator(snapshot, facts):
    now = datetime.fromisoformat(snapshot['at'])
    urls = {str(pr['number']):pr['url'] for pr in snapshot['prs']}
    groups = {name: [] for name in ('Actionable', 'Merging', 'In progress', 'Stale or conflicting')}
    for pr in snapshot['prs']:
        n = str(pr['number'])
        action = facts['actions'].get(n)
        owner = facts['owners'].get(n)
        ci = ci_state(pr)
        history = facts.get('history',{}).get(n,{})
        unfinished = pending_findings(history,pr['headRefOid'],action)
        if unfinished and action:
            action = None
        stale = now - datetime.fromisoformat(pr['updatedAt'].replace('Z', '+00:00')) > timedelta(days=7)
        refresh = pr.get('mergeable') == 'CONFLICTING' or pr.get('mergeStateStatus') in ('DIRTY', 'BEHIND')
        if pr['state'] != 'OPEN':
            raise ValueError('Authored open inventory changed during collection')
        if pr.get('autoMergeRequest') or pr.get('mergeQueueEntry') or n in facts['orders']:
            group, detail = 'Merging', 'Merge ordered or queued'
        elif owner:
            group, detail = 'In progress', 'Worker owns this PR'
        elif (action and action['head'] == pr['headRefOid'] and ci == 'pass' and not pr['isDraft']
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
            detail = 'Stale over 7 days' if stale else 'Base refresh pending'
        else:
            group = 'In progress'
            detail = ('Draft' if pr['isDraft'] else 'Fix failing checks' if ci == 'fail' else
                      'Waiting for checks' if ci == 'pending' else 'Current readiness unverified')
        if refresh:
            detail += ' · Needs main merge at merge time'
        merge_ready = group == 'Actionable' and current_merge_handback(pr,action)
        if merge_ready:
            reason = 'Current-head handback and required checks pass'
        elif group == 'Actionable':
            reason = 'Your review is pending' if action['kind']=='feedback' else 'Your decision is pending'
        else:
            reason = detail
        context = context_lines(history,merge_ready,reason,pr.get('headRefOid'))
        detail += ''.join('<br>• '+line for line in context)
        row = f"| {pr_heading(pr,urls)} | {cell(link_pr_mentions(detail,urls))} | {ci} | {cell(owner or 'Owner unconfirmed')} |"
        groups[group].append((-(action['at'] if group == 'Actionable' else 0), pr['number'], row))
    lines = [f"{snapshot['repo']} · {len(snapshot['authored_open'])} authored open PRs"]
    for group, rows in groups.items():
        lines.extend(['', f"## {group} ({len(rows) + (len(facts.get('other_actions', [])) if group == 'Actionable' else 0)})", ''])
        if rows:
            lines.extend(['| PR | State / reply words | CI | Owner |', '|---|---|---|---|'])
            lines.extend(row for _, _, row in sorted(rows))
        if group == 'Actionable':
            for action in facts.get('other_actions', []):
                replies = reply_links(action['replies'],urls)
                lines.append(f"- [{action['target']}]({action['link']}) {link_pr_mentions(action['detail'],urls)} · Reply {replies}")
        if group == 'Actionable' and facts['unknown']:
            lines.append('Current readiness is unverified for some items.')
    answer = '\n'.join(lines)
    verify_answer(snapshot, answer)
    return answer


def verify_answer(snapshot, answer):
    """Reject the reported failure: a session subset substituted for the full inventory."""
    expected = {pr["url"] for pr in snapshot["prs"]}
    numbers = {pr["number"] for pr in snapshot["prs"]}
    required = set(snapshot["authored_open"]) | set(snapshot["review_requested"]) | set(snapshot["session_prs"])
    if required - numbers:
        raise ValueError("PR status inventory dropped required PRs")
    counts = Counter(re.findall(r"^\| \[#[0-9]+[^\n]*?\]\(([^)]+)\)", answer, re.M))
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
        snapshot = collect(args.gh, args.root, args.repo, args.session_pr, datetime.now().astimezone(),
                           authored_only=args.orchestrator, individual=args.pr, retain_merged=obligations.retain_product_inventory,
                           retain_scope=obligations.retain_product_scope)
        evidence = json.loads(args.evidence.read_text()) if args.evidence else {}
        if args.snapshot:
            args.snapshot.write_text(json.dumps(snapshot, indent=2) + "\n")
        if args.orchestrator:
            print(render_orchestrator(snapshot, orchestrator_facts(args.root.resolve(), snapshot)))
        else:
            same_repo = obligations._repo_url(args.root).casefold() == ('https://github.com/'+snapshot['repo']).casefold()
            projection = orchestrator_facts(args.root.resolve(), snapshot) if same_repo else {}
            print(render(snapshot, evidence, projection))
        return 0
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"PR status unavailable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
