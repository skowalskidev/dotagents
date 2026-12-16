#!/usr/bin/env python3
"""Complete repository PR inventory through the resolved GitHub CLI route. Read-only."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
import time

FIELDS = """number title url state isDraft updatedAt mergedAt headRefOid
author { login } mergeable mergeStateStatus reviewDecision
mergeQueueEntry { id } autoMergeRequest { enabledAt }
commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }"""
QUERY = """query($search: String!, $endCursor: String) {
  viewer { login }
  search(query: $search, type: ISSUE, first: 100, after: $endCursor) {
    issueCount nodes { ... on PullRequest { %s } }
    pageInfo { hasNextPage endCursor }
  }
}""" % FIELDS


def gh_json(cli, root, *args):
    result = subprocess.run([cli, *args], cwd=root, text=True, capture_output=True, timeout=120)
    if result.returncode:
        # Avoid printing provider responses or credential-bearing CLI stderr.
        raise RuntimeError(f"GitHub read failed ({result.returncode}); check the resolved connector route")
    data = json.loads(result.stdout)
    if isinstance(data, dict) and data.get("errors"):
        raise RuntimeError("GitHub returned GraphQL errors; inventory is incomplete")
    return data


def search(cli, root, query, reader=None, expected_viewer=None):
    if reader:
        raw = reader.github_read(QUERY, 'github.read', variables={'search': query}, paginate=True, verify_viewer=True)
        if not raw:
            raise RuntimeError('Authenticated authored PR inventory is unavailable')
        pages = json.loads(raw)
    else:
        pages = gh_json(cli, root, "api", "graphql", "--paginate", "--slurp",
                    "-f", "query=" + QUERY, "-f", "search=" + query)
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


def pull_request(cli, root, repo, number):
    owner, name = repo.split("/", 1)
    query = 'query { repository(owner: %s, name: %s) { pullRequest(number: %d) { %s } } }' % (
        json.dumps(owner), json.dumps(name), number, FIELDS)
    data = gh_json(cli, root, "api", "graphql", "-f", "query=" + query)
    pr = data["data"]["repository"]["pullRequest"]
    if not pr:
        raise RuntimeError(f"PR #{number} could not be read")
    return pr


def collect(cli, root, repo, session_prs, now, *, authored_only=False, individual=None):
    if authored_only:
        import obligations
        origin = obligations._repo_url(root).removeprefix('https://github.com/')
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', origin) or (repo and origin.casefold() != repo.casefold()):
            raise ValueError('inventory requires the checkout GitHub origin')
        owner, name = origin.split('/')
        reader = obligations.GithubReader(root, time.monotonic() + 120)
        identity = reader.github_read('query {viewer{login} repository(owner:%s,name:%s){nameWithOwner}}' %
                                      (json.dumps(owner), json.dumps(name)), 'github.read', verify_viewer=True)
        if not identity:
            raise RuntimeError('Authenticated repository identity is unavailable')
        data = json.loads(identity)['data']
        if data['repository']['nameWithOwner'].casefold() != origin.casefold():
            raise RuntimeError('Authenticated repository differs from the checkout origin')
        login = data['viewer']['login']
        authored = search(None, root, f"repo:{origin} is:pr is:open author:{login}", reader, login)
        if any(pr['state'] != 'OPEN' or pr['author']['login'].casefold() != login.casefold()
               or pr['url'].casefold() != f"https://github.com/{origin}/pull/{pr['number']}".casefold() for pr in authored):
            raise RuntimeError('Authored inventory differs from the verified account or repository')
        return {"repo": origin, "viewer": login, "at": now.isoformat(), "prs": authored,
                "authored_open": sorted(pr["number"] for pr in authored), "review_requested": [], "session_prs": []}
    repo = gh_json(cli, root, "repo", "view", *([repo] if repo else []),
                   "--json", "nameWithOwner")["nameWithOwner"]
    login = gh_json(cli, root, "api", "user")["login"]
    if individual is not None:
        pr = pull_request(cli, root, repo, individual)
        authored = [individual] if pr['state'] == 'OPEN' and pr['author']['login'].casefold() == login.casefold() else []
        return {"repo": repo, "viewer": login, "at": now.isoformat(), "prs": [pr],
                "authored_open": authored, "review_requested": [], "session_prs": [individual]}
    authored = search(cli, root, f"repo:{repo} is:pr is:open author:{login}")
    reviewing = search(cli, root, f"repo:{repo} is:pr is:open review-requested:{login}")
    merged = search(cli, root, f"repo:{repo} is:pr is:merged author:{login} merged:>={(now - timedelta(days=1)).date()}")
    merged = [pr for pr in merged if datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00"))
              .astimezone(now.tzinfo).date() == now.date()]
    rows = {pr["number"]: pr for pr in authored + reviewing + merged}
    for number in session_prs:
        if number not in rows:
            rows[number] = pull_request(cli, root, repo, number)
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
    refresh = routine_reason or pr.get('mergeStateStatus') in ('DIRTY', 'BEHIND') or conflict == 'yes'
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
    elif ci == "fail":
        label = "being built: fix failing CI"
    elif pr.get("autoMergeRequest") or proof.get("merging"):
        label = "merging" + (" (waiting on CI)" if ci == "pending" else "")
    elif pr.get("reviewDecision") == "CHANGES_REQUESTED":
        label = "being built: address review changes"
    elif proof.get("ready") and proof.get("gate") == "PASS" and ci == "pass":
        label = f"ready for your word: `merge #{pr['number']}`"
    else:
        reason = "CI pending" if ci == "pending" else "verify landing gate / reviews"
        label = "being built: " + (proof.get("remaining") or reason)
    updated = datetime.fromisoformat(pr["updatedAt"].replace("Z", "+00:00"))
    if state == "OPEN" and now - updated > timedelta(days=7):
        label += "; stale >7 days"
    if state == 'OPEN' and refresh:
        label += " (main merge runs before merge)"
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
    return dict(actions={r['pr']: r for r in verified if r['pr']},
                other_actions=[r for r in verified if not r['pr']], owners=owners, orders=orders, unknown=unknown)


def render_orchestrator(snapshot, facts):
    now = datetime.fromisoformat(snapshot['at'])
    groups = {name: [] for name in ('Actionable', 'Merging', 'In progress', 'Stale or conflicting')}
    for pr in snapshot['prs']:
        n = str(pr['number'])
        action = facts['actions'].get(n)
        owner = facts['owners'].get(n)
        ci = ci_state(pr)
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
            detail += ' · Reply ' + ' or '.join('‘' + word + '’' for word in action['replies'])
            owner = 'Simon'
        elif stale or refresh:
            group = 'Stale or conflicting'
            detail = 'Stale over 7 days' if stale else 'Base refresh pending'
        else:
            group = 'In progress'
            detail = ('Draft' if pr['isDraft'] else 'Fix failing checks' if ci == 'fail' else
                      'Waiting for checks' if ci == 'pending' else 'Current readiness unverified')
        if refresh:
            detail += ' · Needs main merge at merge time'
        row = f"| [#{n} {cell(pr['title'])}]({pr['url']}) | {cell(detail)} | {ci} | {cell(owner or 'Owner unconfirmed')} |"
        groups[group].append((-(action['at'] if group == 'Actionable' else 0), pr['number'], row))
    lines = [f"{snapshot['repo']} · {len(snapshot['authored_open'])} authored open PRs"]
    for group, rows in groups.items():
        lines.extend(['', f"## {group} ({len(rows) + (len(facts.get('other_actions', [])) if group == 'Actionable' else 0)})", ''])
        if rows:
            lines.extend(['| PR | State / reply words | CI | Owner |', '|---|---|---|---|'])
            lines.extend(row for _, _, row in sorted(rows))
        if group == 'Actionable':
            for action in facts.get('other_actions', []):
                replies = ' or '.join('‘' + word + '’' for word in action['replies'])
                lines.append(f"- [{action['target']}]({action['link']}) {action['detail']} · Reply {replies}")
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
        snapshot = collect(args.gh, args.root, args.repo, args.session_pr, datetime.now().astimezone(),
                           authored_only=args.orchestrator, individual=args.pr)
        evidence = json.loads(args.evidence.read_text()) if args.evidence else {}
        if args.snapshot:
            args.snapshot.write_text(json.dumps(snapshot, indent=2) + "\n")
        if args.orchestrator:
            print(render_orchestrator(snapshot, orchestrator_facts(args.root.resolve(), snapshot)))
        else:
            print(render(snapshot, evidence))
        return 0
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"PR status unavailable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
