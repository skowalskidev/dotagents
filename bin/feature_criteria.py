#!/usr/bin/env python3
"""Retain accepted feature clauses across PRs; verify one current-head proof per clause.

The supervisor captures a JSON feature note through intent-ledger.sh. Private Git-common
metadata survives worktree cleanup. Export the baseline to an ignored worker checkout when
crossing machines; workers read it and return proof, never alter the supervisor's ledger.
Requirements traceability: https://learn.microsoft.com/en-us/azure/devops/pipelines/test/requirements-traceability
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import atomic_file

BASELINE = '.context/feature-criteria-baseline.json'
PROOF = '.context/feature-criteria-proof.json'


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True, stderr=subprocess.DEVNULL).strip()


def read_json(path, limit=1024 * 1024):
    path = Path(path)
    if limit is not None and path.stat().st_size > limit:
        raise ValueError('feature data exceeds 1 MiB')
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError('feature data must be a JSON object')
    return value


def identity(root):
    try:
        origin = git(root, 'remote', 'get-url', 'origin')
    except subprocess.CalledProcessError:
        origin = str(common(root))
    return hashlib.sha256(origin.encode()).hexdigest()


def common(root):
    return Path(git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir'))


def state(root):
    path = common(root) / 'agent-feature-criteria.json'
    if path.exists():
        # The writer accumulates many individually bounded feature notes. The repository's
        # complete history must not inherit a single note's size limit.
        data = read_json(path, limit=None)
        if data.get('repo') != identity(root) or data.get('version') != 1:
            raise ValueError('feature registry identity/schema mismatch')
        return data
    return dict(version=1, repo=identity(root), features={}, branches={}, prs={})


def clauses(rows):
    if not isinstance(rows, list):
        raise ValueError('criteria must be a list of source-tagged clauses')
    result = {}
    for row in rows:
        if not isinstance(row, dict) or any(not isinstance(row.get(k), str) or not row[k].strip()
                                           for k in ('id', 'text', 'source')):
            raise ValueError('each criterion needs id, text and its original source')
        if row['id'] in result:
            raise ValueError('duplicate criterion ID: ' + row['id'])
        result[row['id']] = row
    return result


def union(target, rows):
    for key, row in clauses(rows).items():
        if key in target and target[key] != row:
            raise ValueError('accepted clause changed under its existing ID: ' + key)
        target[key] = row


def capture(root, incoming):
    if os.environ.get('AGENT_DELEGATED_WORKER') == '1':
        raise ValueError('the supervisor captures feature criteria; workers return evidence only')
    incoming_clauses = list(clauses(incoming.get('criteria', [])).values())
    feature, pr = incoming.get('feature', ''), incoming.get('pr', '')
    parents = incoming.get('parents', [])
    if not isinstance(feature, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,95}', feature):
        raise ValueError('feature must be a stable lowercase slug')
    if not isinstance(pr, str) or not pr.strip() or not isinstance(parents, list) or any(not isinstance(p, str) or not p.strip() for p in parents):
        raise ValueError('feature needs its PR/source ID and parent PR/source IDs')
    branch = git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    import monitoring_only
    product=bool(monitoring_only.origin_slug(root)) and common(root).resolve()!=(Path.home()/'.agents/.git').resolve()
    plan_id=None
    if product and 'product_observation' not in incoming:
        import obligations
        original=obligations.store_state(obligations.product_root(root))[0].values()
        previous=[r for r in original if r.get('source')=='product' and r.get('state')=='open'
                  and r.get('feature')==feature and r.get('branch')==branch]
        if len(previous)!=1:
            raise ValueError('include product_observation with the accepted feature before implementation')
        plan_id=previous[0]['id']
    lock = common(root) / 'agent-feature-criteria.lock'
    with lock.open('a') as handle:
        os.chmod(lock, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        data = state(root)
        bound = data['branches'].get(branch)
        if bound and bound != feature:
            raise ValueError('branch already belongs to feature ' + bound + '; keep that ID and add the other parent clauses')
        collected = {}
        prior = data['features'].get(feature, {})
        union(collected, prior.get('criteria', []))
        for parent in parents:
            parent_feature = data['prs'].get(parent)
            if parent_feature:
                union(collected, data['features'][parent_feature]['criteria'])
            elif not any(c.get('parent') == parent for c in incoming_clauses):
                raise ValueError('parent baseline unavailable; restore its accepted clauses first: ' + parent)
        union(collected, incoming_clauses)
        if not collected:
            raise ValueError('a feature thread needs at least one accepted clause')
        all_parents = list(dict.fromkeys(prior.get('parents', []) + parents))
        if plan_id and {r['id']:r['criterion'] for r in previous[0]['criteria']}!={r['id']:r['text'] for r in collected.values()}:
            raise ValueError('changed acceptance requires a new generation of the product plan')
        baseline = dict(feature=feature, pr=pr, parents=all_parents, criteria=list(collected.values()), repo=data['repo'])
        data['features'][feature] = baseline
        data['branches'][branch] = feature
        data['prs'][pr] = feature
        atomic_file.write_text(common(root) / 'agent-feature-criteria.json', json.dumps(data, indent=2) + '\n', mode=0o600)
    if 'product_observation' in incoming:
        import obligations
        sid=os.environ.get('CLAUDE_CODE_SESSION_ID') or os.environ.get('CODEX_THREAD_ID') or incoming.get('session')
        plan_id=obligations.product_plan(root,incoming['product_observation'],sid)
    if plan_id:
        baseline['product_plan']=plan_id
    return baseline


def checkout(root, branch):
    if branch == git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD'):
        return Path(root)
    for block in git(root, 'worktree', 'list', '--porcelain').split('\n\n'):
        lines = block.splitlines()
        if 'branch refs/heads/' + branch in lines:
            return Path(lines[0].removeprefix('worktree '))
    raise ValueError('the feature branch has no local checkout for current-head evidence')


def baseline(root, branch=None):
    branch = branch or git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    data = state(root)
    feature = data['branches'].get(branch)
    result = data['features'].get(feature)
    try:
        owner = checkout(root, branch)
    except ValueError:
        if feature:
            raise
        return None
    snapshot = owner / BASELINE
    if snapshot.exists():
        supplied = read_json(snapshot)
        if supplied.get('repo') != data['repo']:
            raise ValueError('worker baseline belongs to another repository')
        if (not isinstance(supplied.get('feature'), str)
                or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,95}', supplied['feature'])
                or not clauses(supplied.get('criteria', []))):
            raise ValueError('worker baseline has no valid accepted feature clauses')
        if result and supplied.get('feature') != result['feature']:
            raise ValueError('worker baseline belongs to another feature')
        combined = clauses(result['criteria']) if result else {}
        union(combined, supplied.get('criteria', []))
        result = dict(supplied, criteria=list(combined.values()))
    return result


def check(root, proof=None, branch=None, head=None, required=False):
    root = Path(git(root, 'rev-parse', '--show-toplevel'))
    branch = branch or git(root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    expected = baseline(root, branch)
    if not expected:
        if required or proof or (Path(root) / PROOF).exists():
            raise ValueError('no feature baseline: recover parent criteria and record the feature thread first')
        return 'No feature thread registered; no inherited verdict asserted'
    if not clauses(expected.get('criteria', [])):
        raise ValueError('feature baseline has no accepted clauses')
    owner = checkout(root, branch)
    proof = Path(proof) if proof else owner / PROOF
    head = git(owner, 'rev-parse', (head or 'HEAD') + '^{commit}')
    if git(owner, 'rev-parse', 'HEAD') != head:
        raise ValueError('feature proof requires the branch checkout at the gated head')
    if not proof.exists():
        raise ValueError('missing current-head proof for inherited feature criteria')
    evidence = read_json(proof)
    if evidence.get('head') != head or evidence.get('feature') != expected['feature']:
        raise ValueError('feature proof is for another head or feature')
    rows = evidence.get('criteria', [])
    if not isinstance(rows, list) or any(not isinstance(r, dict) or not isinstance(r.get('id'), str) for r in rows):
        raise ValueError('proof criteria must be a list')
    by_id = {r.get('id'): r for r in rows}
    if len(by_id) != len(rows):
        raise ValueError('duplicate proof criterion IDs')
    gaps = []
    for criterion in expected['criteria']:
        row = by_id.get(criterion['id'], {})
        if row.get('verdict') != 'met' or row.get('method') not in ('test', 'screenshot'):
            gaps.append(criterion['id'])
            continue
        artifact = row.get('evidence', {})
        if not isinstance(artifact, dict) or not isinstance(artifact.get('path'), str):
            gaps.append(criterion['id'])
            continue
        path = (owner / artifact['path']).resolve()
        if (not path.is_relative_to(owner.resolve()) or not path.is_file()
                or not path.stat().st_size or path.stat().st_size > 100 * 1024 * 1024
                or artifact.get('sha256') != hashlib.sha256(path.read_bytes()).hexdigest()):
            gaps.append(criterion['id'])
    if gaps:
        raise ValueError('unproved accepted criteria: ' + ', '.join(gaps))
    return 'PASS feature criteria: ' + str(len(expected['criteria'])) + ' clauses at ' + head


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default='.')
    sub = parser.add_subparsers(dest='command', required=True)
    record = sub.add_parser('capture')
    record.add_argument('--input', required=True)
    sub.add_parser('export')
    verify = sub.add_parser('check')
    verify.add_argument('--proof')
    verify.add_argument('--branch')
    verify.add_argument('--head')
    verify.add_argument('--require', action='store_true')
    args = parser.parse_args(argv)
    try:
        root = Path(git(args.root, 'rev-parse', '--show-toplevel'))
        if args.command == 'capture':
            print(json.dumps(capture(root, read_json(args.input)), indent=2))
        elif args.command == 'export':
            found = baseline(root)
            if not found:
                raise ValueError('no feature baseline to export')
            print(json.dumps(found, indent=2))
        else:
            print(check(root, args.proof, args.branch, args.head, args.require))
        return 0
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print('feature criteria: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
