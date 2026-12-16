#!/usr/bin/env python3
"""Repository-wide PR answers retain every authored PR, beyond the session and first page."""
from datetime import datetime, timezone, timedelta
import importlib.util
import hashlib
import json
import os
import time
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
        def read(cli, root, *args):
            if args[0] == "repo":
                return {"nameWithOwner": "org/repo"}
            if args[1] == "user":
                return {"login": "owner"}
            return {"data": {"repository": {"pullRequest": pr(26)}}}
        with patch.object(ps, "gh_json", side_effect=read), patch.object(ps, "search", side_effect=[
                [pr(n) for n in range(1, 25)], [pr(24), pr(25)], [today, yesterday]]):
            data = ps.collect("gh", Path("."), None, [24, 26], NOW)
        self.assertEqual(data["authored_open"], list(range(1, 25)))
        self.assertEqual([r["number"] for r in data["prs"]], list(range(1, 28)))


def inventory_48():
    data = snapshot()
    data.update(authored_open=list(range(1, 49)), review_requested=[], session_prs=[], prs=[pr(n) for n in range(1, 49)])
    actions = {str(n): dict(head='abc', kind='merge', at=n, link=data['prs'][n-1]['url'],
                           detail='Ready for your merge word', replies=[f'merge #{n}']) for n in range(1, 10)}
    actions['1'].update(kind='feedback', detail='Fixed spacing · Look at the phone preview', replies=['reviewed #1'])
    actions['2'].update(kind='decision', detail='Keep or remove the label · Recommend keep', replies=['keep #2', 'remove #2'])
    data['prs'][4]['mergeQueueEntry'] = {'id':'queued'}
    for n, state in ((6, 'FAILURE'), (7, 'PENDING')):
        data['prs'][n-1]['commits']['nodes'][0]['commit']['statusCheckRollup']['state'] = state
    actions['9']['head'] = 'prior'
    data['prs'][-2]['updatedAt'] = '2026-12-01T00:00:00Z'
    data['prs'][-1]['mergeStateStatus'] = 'DIRTY'
    return data, dict(actions=actions, owners={'8':'worker-8'}, orders={'4'}, unknown=False)


class Orchestrator(unittest.TestCase):
    def test_all_48_authored_open_once_in_priority_order(self):
        data, facts = inventory_48()
        answer = ps.render_orchestrator(data, facts)
        for n in range(1, 49):
            self.assertEqual(answer.count(f'/pull/{n})'), 1)
        self.assertEqual([s for s in answer.splitlines() if s.startswith('## ')],
                         ['## Actionable (3)', '## Merging (2)', '## In progress (41)', '## Stale or conflicting (2)'])
        actions, rest = answer.split('## Merging')
        for n in range(4, 49):
            self.assertNotIn(f'| [#{n} ', actions)
        for phrase in ('phone preview', 'keep #2', 'remove #2', 'Recommend keep', 'merge #3'):
            self.assertIn(phrase, actions)
        self.assertIn('worker-8', rest)
        self.assertIn('Needs main merge at merge time', rest)

    def test_repository_projection_combines_native_sources_without_plan_filter(self):
        import obligations, decision_ledger
        data, facts = inventory_48()
        ready = [dict(facts['actions']['1'], pr='1'), dict(facts['actions']['2'], pr='2')]
        observed = dict(prs={'1': {'viewer':'owner'}, '2': {'viewer':'other'},
                             '3': {'headRefOid':'abc', 'standing_action':'merge','viewer':'owner'}},
                        workers=[dict(scope='project', pr='8', numbers=['8','2200'], address='worker-8', name='active')])
        decisions = [dict(action='merge', pr='4', status='queued')]
        with patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo'), \
                patch.object(decision_ledger,'policy_roots',return_value=[Path('.')]), \
                patch.object(obligations, 'needs_projection',
                             return_value=(ready, False, observed, {'17'}, decisions)) as projection:
            joined = ps.orchestrator_facts(Path('.'), data)
        projection.assert_called_once_with(Path('.'), '', refresh=True, roots=[Path('.')], inventory=data)
        self.assertEqual(set(joined['actions']), {'1'})
        self.assertEqual(joined['orders'], {'3','4'})
        self.assertEqual(joined['owners'], {'8':'worker-8', '17':'claimed worker'})
        self.assertTrue(joined['unknown'])
        ps.verify_answer(data, ps.render_orchestrator(data, joined))

    def test_source_failure_preserves_all_authored_rows_and_reports_unknown(self):
        data, facts = inventory_48()
        answer = ps.render_orchestrator(data, dict(facts, actions={}, unknown=True))
        self.assertIn('readiness is unverified', answer)
        ps.verify_answer(data, answer)

    def test_missing_final_page_even_when_reported_total_matches(self):
        page = {'data': {'search': {'issueCount': 1, 'nodes': [pr(1)], 'pageInfo': {'hasNextPage': True}}}}
        with patch.object(ps, 'gh_json', return_value=[page]), self.assertRaisesRegex(RuntimeError,'incomplete'):
            ps.search('resolved-gh', Path('.'), 'query')

    def test_explicit_individual_scope_reads_only_that_pr(self):
        with patch.object(ps, 'gh_json', side_effect=[{'nameWithOwner':'org/repo'}, {'login':'owner'}]), \
                patch.object(ps, 'pull_request', return_value=pr(19)), patch.object(ps, 'search') as search:
            data = ps.collect('resolved-gh', Path('.'), None, [], NOW, individual=19)
        self.assertEqual([row['number'] for row in data['prs']], [19])
        search.assert_not_called()

    def test_routed_authored_scope_ignores_session_subset_and_ambient_identity(self):
        import obligations
        rows = inventory_48()[0]['prs']
        calls = []
        def read(command, limit=1.0, env=None):
            calls.append(command)
            if 'resolve' in command:
                self.assertIn('github.read', command)
                return json.dumps({'routes':[dict(kind='cli', provider='github', route='test')]})
            if '-c' in command:
                return 'owner'
            if 'auth' in command:
                self.assertNotIn('GH_TOKEN', env)
                self.assertIn('owner', command)
                return 'fixture'
            if 'record' in command:
                return 'recorded'
            self.assertNotIn('GH_REPO', env)
            self.assertEqual(env['GH_TOKEN'], 'fixture')
            viewer = {'login':'owner'}
            if '--paginate' in command:
                self.assertIn('search=repo:org/repo is:pr is:open author:owner', command)
                return json.dumps([dict(data=dict(viewer=viewer, search=dict(nodes=r, issueCount=48,
                                 pageInfo=dict(hasNextPage=i==0)))) for i,r in enumerate((rows[:24],rows[24:]))])
            return json.dumps({'data':{'viewer':viewer, 'repository':{'nameWithOwner':'org/repo'}}})
        with patch.dict(os.environ, GH_REPO='other/org', GH_TOKEN='wrong-fixture'), \
                patch.object(obligations, '_repo_url',return_value='https://github.com/org/repo'), \
                patch.object(obligations.GithubReader, 'read', side_effect=read), \
                patch.object(ps, 'gh_json', side_effect=AssertionError('used ambient CLI')):
            data = ps.collect('unused', Path('.'), None, [1], NOW, authored_only=True)
            with self.assertRaisesRegex(ValueError, 'origin'):
                ps.collect('unused', Path('.'), 'other/org', [], NOW, authored_only=True)
        self.assertEqual(data['authored_open'], list(range(1,49)))
        self.assertEqual(sum('record' in c and 'ok' in c for c in calls), 2)

    def test_route_rejects_and_records_wrong_viewer(self):
        import obligations
        reader = obligations.GithubReader(Path('.'), time.monotonic()+5)
        route = {'routes':[dict(kind='cli', provider='github', route='test')]}
        with patch.object(reader,'read', side_effect=[json.dumps(route), 'owner', 'fixture',
                          json.dumps({'data':{'viewer':{'login':'outsider'}}}), 'recorded']) as read:
            self.assertIsNone(reader.github_read('{viewer{login}}','github.read', verify_viewer=True))
        self.assertIn('fail', read.call_args.args[0])

    def test_equal_pr_numbers_in_other_projects_do_not_claim_the_local_pr(self):
        import obligations, work_queue, worker_launch
        project = hashlib.sha256(b'org/repo').hexdigest()
        remote = dict(address='remote/t1', cwd='/same/path', labels={'queue.pr':'8'})
        with patch.object(worker_launch, 'registry_machine', return_value={'local':False}), \
                patch.object(work_queue, 'project_key', side_effect=AssertionError('used remote cwd')):
            self.assertIsNone(obligations.worker_project(remote, {}))
            self.assertEqual(obligations.worker_project(remote, {'remote/t1':{project}}), project)
            remote['labels']['queue.repo'] = 'other/repo'
            self.assertNotEqual(obligations.worker_project(remote, {}), project)
            self.assertIsNone(obligations.worker_project(remote, {'remote/t1':{project}}))


class QuestionHistory(unittest.TestCase):
    def test_three_questions_with_individual_answers_and_latest_correction(self):
        import obligations, tempfile, uuid
        from datetime import datetime
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            sid=str(uuid.uuid4())
            path=root/'fixture.jsonl'
            qs=['How does #1 retry?', 'Who can approve #1?', 'What changed in #1?']
            prompt=' '.join(qs)
            response='1. It retries twice.\n2. The maintainer approves.\n3. The timeout changed.\nReview finding — added: retry metrics — counters emitted'
            events=[]; ledger=[]
            for minute,words,answer in [(1,prompt,response),(2,qs[0],'Correction: it retries three times.'),
                    (3,'Does #2 log failures?','API_KEY=fixture-secret'),(4,'What changed in #22?','Private unrelated answer')]:
                stamp=f'2026-12-14T10:0{minute}:00Z'
                ledger.append(f'## {stamp} · ask · session {sid}\n```\n{words}\n```\n')
                events.extend([dict(type='event_msg',timestamp=stamp,payload=dict(type='user_message',message=words)),
                     dict(type='response_item',payload=dict(type='message',role='assistant',phase='final_answer',
                          content=[dict(type='output_text',text=answer)])),
                     dict(type='event_msg',payload=dict(type='task_complete',last_agent_message=answer))])
            repeat='2026-12-14T10:05:00Z'
            ledger.append(f'## {repeat} · ask · session {sid}\n```\n{qs[0]}\n```\n')
            events.append(dict(type='event_msg',timestamp=repeat,payload=dict(type='user_message',message=qs[0])))
            path.write_text(json.dumps(dict(type='session_meta',payload=dict(id=sid,cwd=str(root))))+'\n'+''.join(json.dumps(e)+'\n' for e in events))
            (root/'.context').mkdir()
            ledger.append(f'## 2026-12-14T11:00:00Z · reconcile\n<!-- session: {sid} -->\n'
                          '- Review finding #1 extra timer -> done: not implemented, previous logic already caps it\n')
            (root/'.context/intent-ledger.md').write_text(''.join(ledger))
            import human_record
            with patch.object(human_record,'_codex_rollout',return_value=str(path)):
                contexts=ps.pr_context([root],[1,2])
                result=contexts['1']
            lines=ps.context_lines(result,True,'Current-head checks pass','abc')
            self.assertEqual(len(result['questions']),3)
            self.assertTrue(any(q['q']==qs[0] and q['corrected'] and 'three times' in q['a'] for q in result['questions']))
            for idx,answer in ((1,'maintainer'),(2,'timeout')):
                self.assertTrue(any(q['q']==qs[idx] and answer in q['a'] for q in result['questions']))
            self.assertNotIn('fixture-secret',str(contexts))
            self.assertNotIn('unrelated answer',str(lines))
            self.assertEqual(contexts['2']['questions'][0]['a'],'')
            self.assertIn('Ready to merge: Yes',lines[-1])
            self.assertTrue(any('Latest repeat awaits an attributable reply' in line and 'three times' in line for line in lines))
            self.assertIn('counters emitted',lines[-1])
            self.assertTrue(any(f['title']=='retry metrics' and f['state']=='added' for f in result['findings']))
            omitted=next(f for f in result['findings'] if 'extra timer' in f['title'])
            self.assertEqual((omitted['state'],omitted['resolved']),('not added',True))
            self.assertNotIn('Added: not implemented',lines[-1])

    def test_footer_reads_precomputed_context_and_preserves_ready_only_filter(self):
        import obligations
        ready=dict(id='id',pr='3',kind='merge',head='abc',target='#3',detail='Green',replies=['merge #3'],
                   link='https://github.com/org/repo/pull/3')
        context=dict(questions=[dict(q='Does it retry?',a='Twice',corrected=True)], findings=[])
        cache={'pr_context':{'3':context}}
        with patch.object(obligations,'needs_projection',return_value=([ready],False,cache,set(),[])), \
                patch.object(ps,'pr_context',side_effect=AssertionError('footer read transcript')):
            rows,unknown=obligations.needs_view(Path('.'),'sid')
            footer=obligations.needs_text(rows,unknown)
            self.assertIn('Corrected answer: Twice',footer)
            self.assertIn('Ready to merge: Yes',footer)
            context['findings'].append(dict(title='Research retry timing',state='pending',reason='Measurements running'))
            self.assertEqual(obligations.needs_view(Path('.'),'sid')[0],[])

    def test_explicit_merge_and_review_handbacks_respect_pending_findings(self):
        import obligations
        data,facts=inventory_48()
        row=data['prs'][2]
        open_finding=dict(title='Timeout tests',state='not added',reason='Worker is adding coverage')
        history={'findings':[open_finding]}
        facts['history']={'3':history}
        answer=ps.render(data,{'3':dict(head='abc',gate='PASS',ready=True)},facts)
        shown=next(line for line in answer.splitlines() if '| [#3 ' in line)
        self.assertIn('Ready to merge: No',shown)
        self.assertNotIn('merge #3',shown)
        facts['actions']['3'].update(id='choice',kind='feedback',replies=['reviewed #3'])
        self.assertNotIn('| [#3 ',ps.render_orchestrator(data,facts).split('## Merging')[0])
        action=dict(facts['actions']['3'],pr='3')
        with patch.object(obligations,'needs_projection',return_value=([action],False,{'pr_context':{'3':history}},set(),[])):
            self.assertEqual(obligations.needs_view(Path('.'),'sid')[0],[])
            action['kind']='decision'
            self.assertEqual(obligations.needs_view(Path('.'),'sid')[0],[])
            open_finding.update(decision_id='choice',reason='Choose the timeout policy')
            self.assertEqual(obligations.needs_view(Path('.'),'sid')[0][0]['id'],'choice')
        state,resolved=ps.finding_disposition('done','not implemented, previous logic already caps it')
        self.assertEqual((state,resolved),('not added',True))
        self.assertEqual(ps.finding_disposition('done','not implemented'),('not added',False))
        self.assertEqual(ps.finding_disposition('done','already covered by current tests'),('not added',True))
        open_finding.update(state=state,resolved=resolved,reason='previous logic already caps it')
        self.assertFalse(ps.pending_findings(history,'abc'))
        self.assertNotIn('Added: not implemented',str(ps.context_lines(history,True,'Checks pass','abc')))

    def test_findings_and_status_use_same_head_and_worker(self):
        data,facts=inventory_48()
        key='3'
        context=dict(questions=[],findings=[dict(title='Review retry backoff',state='not added',reason='Worker updating tests')])
        facts['history']={key:context}
        facts['owners'][key]='worker'
        answer=ps.render_orchestrator(data,facts)
        row=next(line for line in answer.splitlines() if '| [#3 ' in line)
        self.assertIn('Ready to merge: No',row)
        self.assertIn('Worker updating tests',row)
        self.assertNotIn('merge #3',row)
        del facts['owners'][key]
        self.assertNotIn('| [#3 ',ps.render_orchestrator(data,facts).split('## Merging')[0])
        context['findings'][0].update(state='added',reason='Capped retry backoff',head='abc')
        answer=ps.render_orchestrator(data,facts)
        row=next(line for line in answer.splitlines() if '| [#3 ' in line)
        self.assertIn('Ready to merge: Yes',row)
        self.assertIn('Added: Capped retry backoff',row)
        self.assertIn('merge #3',row)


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
                         ("being built: verify landing gate / reviews (main merge runs before merge)", "pass", "yes"))
        self.assertEqual(ps.status({**p, "isDraft": True}, {}, NOW)[0], "draft parked")
        self.assertEqual(ps.status({**p, "autoMergeRequest": {"enabledAt": "now"}}, {}, NOW)[0], "merging")
        self.assertIn("stale >7 days", ps.status({**p, "updatedAt": "2026-12-01T00:00:00Z"}, {}, NOW)[0])
        state, ci, conflict, owner = ps.status(p, dict(head="abc", blocked_reason="owner review", owner="reviewer"), NOW)
        self.assertEqual((state, owner), ("blocked: owner review", "reviewer"))
        self.assertEqual(ps.status({**p, "commits": {"nodes": []}}, {}, NOW)[1], "unknown / no checks")
        self.assertEqual(ps.status({**p, "mergeable": "UNKNOWN"}, {}, NOW)[2], "unknown")

    def test_dirty_but_gated_is_ready_with_only_an_ending_fyi(self):
        p = {**pr(1), 'mergeStateStatus': 'DIRTY', 'mergeable': 'CONFLICTING'}
        proof = dict(head='abc', ready=True, gate='PASS')
        self.assertEqual(ps.status(p, proof, NOW)[0], 'ready for your word: `merge #1` (main merge runs before merge)')
        self.assertEqual(ps.status(p, {**proof, 'blocked_reason': 'needs main brought in'}, NOW)[0],
                         'ready for your word: `merge #1` (main merge runs before merge)')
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
