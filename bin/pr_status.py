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


def gh_json(cli, root, *args):
    result = subprocess.run([cli, *args], cwd=root, text=True, capture_output=True, timeout=120)
    if result.returncode:
        # Avoid printing provider responses or credential-bearing CLI stderr.
        raise RuntimeError(f"GitHub read failed ({result.returncode}); check the resolved connector route")
    data = json.loads(result.stdout)
    if isinstance(data, dict) and data.get("errors"):
        raise RuntimeError("GitHub returned GraphQL errors; inventory is incomplete")
    return data


def search(cli, root, query):
    pages = gh_json(cli, root, "api", "graphql", "--paginate", "--slurp",
                    "-f", "query=" + QUERY, "-f", "search=" + query)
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


def collect(cli, root, repo, session_prs, now):
    repo = gh_json(cli, root, "repo", "view", *([repo] if repo else []),
                   "--json", "nameWithOwner")["nameWithOwner"]
    login = gh_json(cli, root, "api", "user")["login"]
    authored = search(cli, root, f"repo:{repo} is:pr is:open author:{login}")
    reviewing = search(cli, root, f"repo:{repo} is:pr is:open review-requested:{login}")
    merged = search(cli, root, f"repo:{repo} is:pr is:merged author:{login} merged:>={(now - timedelta(days=1)).date()}")
    merged = [pr for pr in merged if datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00"))
              .astimezone(now.tzinfo).date() == now.date()]
    rows = {pr["number"]: pr for pr in authored + reviewing + merged}
    for number in session_prs:
        if number not in rows:
            # pr view uses the same fields, except commits rollups need the GraphQL shape above.
            owner, name = repo.split("/", 1)
            query = 'query { repository(owner: %s, name: %s) { pullRequest(number: %d) { %s } } }' % (
                json.dumps(owner), json.dumps(name), number, FIELDS)
            data = gh_json(cli, root, "api", "graphql", "-f", "query=" + query)
            pr = data["data"]["repository"]["pullRequest"]
            if not pr:
                raise RuntimeError(f"Session PR #{number} could not be read")
            rows[number] = pr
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
