#!/usr/bin/env python3
"""Repository-wide PR answers retain every authored PR, beyond the session and first page."""
from datetime import datetime, timezone, timedelta
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("pr_status", Path(__file__).with_name("pr_status.py"))
ps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ps)
NOW = datetime(2026, 12, 14, 21, 16, tzinfo=timezone(timedelta(hours=7)))


def pr(n, **kw):
    return dict(number=n, title=f"Change {n}", url=f"https://github.com/org/repo/pull/{n}",
                state="OPEN", isDraft=False, updatedAt="2026-12-14T10:00:00Z", mergedAt=None,
                author={"login": "owner"}, headRefOid="abc", mergeable="MERGEABLE",
                mergeStateStatus="CLEAN", reviewDecision="APPROVED", autoMergeRequest=None,
                commits={"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}, **kw)


def snapshot():
    return dict(repo="org/repo", viewer="owner", at=NOW.isoformat(),
                authored_open=list(range(1, 25)), review_requested=[24, 25], session_prs=[26],
                prs=[pr(n) for n in range(1, 27)])


class Coverage(unittest.TestCase):
    def test_all_24_authored_prs_and_review_and_session_rows_once(self):
        data = snapshot()
        answer = ps.render(data)
        ps.verify_answer(data, answer)
        self.assertEqual(sum(line.startswith("| [#") for line in answer.splitlines()), 26)
        for n in range(1, 27):
            self.assertEqual(answer.count(f"/pull/{n})"), 1)

    def test_reported_13_row_session_subset_is_rejected(self):
        data = snapshot()
        answer = ps.render(data)
        subset = "\n".join(line for line in answer.splitlines()
                           if not any(line.startswith(f"| [#{n} ") for n in range(14, 27)))
        with self.assertRaisesRegex(ValueError, "13 missing"):
            ps.verify_answer(data, subset)
        with self.assertRaisesRegex(ValueError, "duplicated"):
            ps.verify_answer(data, answer + "\n" + answer.splitlines()[4])

    def test_dropped_inventory_pr_is_rejected_too(self):
        data = snapshot()
        data["prs"].pop(0)
        with self.assertRaisesRegex(ValueError, "dropped required"):
            ps.render(data)

    def test_search_paginates_and_checks_server_total(self):
        pages = [{"data": {"search": {"issueCount": 124, "nodes": [pr(n) for n in ns]}}}
                 for ns in (range(1, 101), range(101, 125))]
        with patch.object(ps, "gh_json", return_value=pages) as read:
            self.assertEqual(len(ps.search("resolved-gh", Path("."), "query")), 124)
            args = read.call_args.args
            self.assertIn("--paginate", args)
            self.assertIn("--slurp", args)
        with patch.object(ps, "gh_json", return_value=pages[:1]):
            with self.assertRaisesRegex(RuntimeError, "100 of 124"):
                ps.search("gh", Path("."), "query")
        with patch.object(ps, "gh_json", return_value=[{"errors": [{"message": "unavailable"}]}]):
            with self.assertRaisesRegex(RuntimeError, "GraphQL errors"):
                ps.search("gh", Path("."), "query")

    def test_collect_unions_scopes_and_deduplicates(self):
        today = {**pr(27), "state": "MERGED", "mergedAt": "2026-12-13T18:00:00Z"}
        yesterday = {**pr(28), "state": "MERGED", "mergedAt": "2026-12-13T10:00:00Z"}
        def read(cli, root, *args, **kwargs):
            if args[0] == "repo":
                return {"nameWithOwner": "org/repo"}
            if args[1] == "user":
                return {"login": "owner"}
            return {"data": {"repository": {"pullRequest": pr(26)}}}
        from types import SimpleNamespace
        with patch("monitoring_only.origin_slug",return_value="org/repo"), patch("guarded_rollback.github",return_value=SimpleNamespace(login="owner",environment={"ROUTE":"verified"})), patch.object(ps, "gh_json", side_effect=read), patch.object(ps, "search", side_effect=[
                [pr(n) for n in range(1, 25)], [pr(24), pr(25)], [today, yesterday]]) as searched:
            data = ps.collect("gh", Path("."), None, [24, 26], NOW)
        self.assertTrue(all(call.args[-1] == {"ROUTE":"verified"} for call in searched.call_args_list))
        self.assertIn("author:owner", searched.call_args_list[0].args[2])
        self.assertEqual(data["authored_open"], list(range(1, 25)))
        self.assertEqual([r["number"] for r in data["prs"]], list(range(1, 28)))

    def test_foreign_repository_is_refused_before_resolving_credentials(self):
        with patch("monitoring_only.origin_slug",return_value="org/repo"),patch("guarded_rollback.github") as route:
            with self.assertRaisesRegex(ValueError,"canonical GitHub origin"):
                ps.collect("gh", Path("."), "other/repo", [], NOW)
            route.assert_not_called()


class States(unittest.TestCase):
    def test_green_ci_alone_never_means_ready(self):
        p = pr(1)
        self.assertIn("verify landing gate", ps.status(p, {}, NOW)[0])
        proof = dict(head="abc", ready=True, gate="PASS")
        self.assertEqual(ps.status(p, proof, NOW)[0], "ready for your word: `merge #1`")
        self.assertIn("verify landing gate", ps.status(p, {**proof, "head": "old"}, NOW)[0])
        self.assertTrue(ps.status({**p, "mergeStateStatus": "BLOCKED"}, proof, NOW)[0].startswith('ready'))

    def test_blocked_draft_stale_and_merging_states(self):
        p = pr(1)
        self.assertEqual(ps.status({**p, "mergeable": "CONFLICTING"}, {}, NOW)[:3],
                         ("being built: verify landing gate / reviews (needs main merge at merge time)", "pass", "yes"))
        self.assertEqual(ps.status({**p, "isDraft": True}, {}, NOW)[0], "draft parked")
        self.assertEqual(ps.status({**p, "autoMergeRequest": {"enabledAt": "now"}}, {}, NOW)[0], "merging")
        self.assertIn("stale >7 days", ps.status({**p, "updatedAt": "2026-12-01T00:00:00Z"}, {}, NOW)[0])
        state, ci, conflict, owner = ps.status(p, dict(head="abc", blocked_reason="owner review", owner="reviewer"), NOW)
        self.assertEqual((state, owner), ("blocked: owner review", "reviewer"))
        self.assertEqual(ps.status({**p, "commits": {"nodes": []}}, {}, NOW)[1], "unknown / no checks")
        self.assertEqual(ps.status({**p, "mergeable": "UNKNOWN"}, {}, NOW)[2], "unknown")

    def test_exact_selector_job_log_and_mixed_errors(self):
        import tempfile
        import time
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            cli=root/'gh'
            cli.write_text('#!/bin/sh\n[ "$1 $2" = "api repos/o/r/actions/jobs/2/logs" ] || exit 2\ncat log\n')
            cli.chmod(0o700)
            c=dict(name='Select work',detailsUrl='https://github.com/o/r/actions/runs/1/job/2',
                   annotations=dict(totalCount=0,nodes=[]))
            def observe(text):
                (root/'log').write_text(text)
                return ps.job_base_diagnostic(str(cli),root,'o/r',c,time.monotonic()+2,{})
            base='2026-12-16T00:00:00.001Z ##[error]main is not an ancestor of HEAD\n'
            self.assertTrue(observe(base+'##[error]Process completed with exit code 1.'))
            self.assertFalse(observe(base+'##[error]permission denied'))
            self.assertFalse(observe('echo "main is not an ancestor"\n##[error]Process completed with exit code 1.'))
            self.assertFalse(observe(base+('x'*140000)))

    def test_bounded_selector_read_confirms_only_exact_current_head_base_diagnosis(self):
        from unittest.mock import patch
        import subprocess
        import json
        head='a'*40
        check=dict(name='Select work',conclusion='FAILURE',detailsUrl='https://github.com/o/r/actions/runs/1/job/2')
        def classify(messages,oid=head,other=None):
            p={**pr(1),'url':'https://github.com/o/r/pull/1','headRefOid':head,'statusCheckRollup':[check]}
            checks=[dict(check,annotations={'totalCount':len(messages),'nodes':[
                dict(annotationLevel='FAILURE',message=m) for m in messages]})]+([other] if other else [])
            rollup=dict(state='FAILURE',contexts={'totalCount':len(checks),'nodes':checks})
            fact=dict(headRefOid=oid,commits={'nodes':[{'commit':dict(oid=oid,statusCheckRollup=rollup)}]})
            response=json.dumps({'data':{'r0':{'p':fact}}})
            with patch.object(ps.subprocess,'run',return_value=subprocess.CompletedProcess([],0,response)) as gh:
                ps.observe_base_failures('gh','.',[p],2,repo='o/r',env={'ROUTE':'selected'})
                self.assertEqual(gh.call_args.kwargs['env'],{'ROUTE':'selected'})
                self.assertLessEqual(gh.call_args.kwargs['timeout'],2)
            return p
        p=classify(['main is not an ancestor','Process completed with exit code 1.'])
        self.assertEqual(p['baseFailureChecks'],[check['detailsUrl']])
        p['commits']={'nodes':[{'commit':{'statusCheckRollup':{'state':'FAILURE'}}}]}
        state,ci,*_=ps.status(p,{'head':head,'ready':True,'gate':'PASS'},NOW)
        self.assertEqual((state,ci),('awaiting merge prep (needs main merge at merge time)','fail'))
        for fields,label in (({'reviewDecision':'CHANGES_REQUESTED'},'being built: address review changes'),
                             ({'autoMergeRequest':{'enabledAt':'now'}},'merging')):
            actual, red, *_ = ps.status(dict(p,**fields),{},NOW)
            self.assertEqual((actual,red),(label+' (needs main merge at merge time)','fail'))
        with patch.object(ps.subprocess,'run',side_effect=AssertionError('foreign diagnostic read')):
            foreign=dict(p,url='https://github.com/other/repo/pull/1')
            foreign.pop('baseFailureChecks',None)
            ps.observe_base_failures('gh','.',[foreign],2,repo='o/r',env={'ROUTE':'selected'})
            self.assertNotIn('baseFailureChecks',foreign)

        for candidate in (classify(['main is not an ancestor','permission denied']),
                          classify(['Authentication failed']),classify(['main is not an ancestor'],oid='b'*40),
                          classify(['main is not an ancestor'],other=dict(name='unit',conclusion='FAILURE'))):
            self.assertNotIn('baseFailureChecks',candidate)

    def test_dirty_but_gated_is_ready_with_only_an_ending_fyi(self):
        p = {**pr(1), 'mergeStateStatus': 'DIRTY', 'mergeable': 'CONFLICTING'}
        proof = dict(head='abc', ready=True, gate='PASS')
        self.assertEqual(ps.status(p, proof, NOW)[0], 'ready for your word: `merge #1` (needs main merge at merge time)')
        self.assertEqual(ps.status(p, {**proof, 'blocked_reason': 'needs main brought in'}, NOW)[0],
                         'ready for your word: `merge #1` (needs main merge at merge time)')
        self.assertTrue(ps.status(p, {**proof, 'decision': 'choose the pricing rule'}, NOW)[0].startswith('needs your decision'))
        self.assertTrue(ps.status(p, {**proof, 'blocked_reason': 'provider login required'}, NOW)[0].startswith('blocked: provider login'))
        snapshot = dict(repo='org/repo', viewer='owner', at=NOW.isoformat(), authored_open=[1],
                        review_requested=[], session_prs=[], prs=[p])
        answer = ps.render(snapshot, {'1': proof})
        self.assertIn('ready for your word', answer)
        self.assertNotIn('DIRTY', answer)
        self.assertNotIn('Conflicts', answer)


if __name__ == "__main__":
    unittest.main()
