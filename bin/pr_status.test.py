#!/usr/bin/env python3
"""Repository-wide PR answers retain every authored PR, beyond the session and first page."""
from datetime import datetime, timezone, timedelta
import contextlib
import importlib.util
import hashlib
import json
import os
import re
import time
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("pr_status", Path(__file__).with_name("pr_status.py"))
ps = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ps)
os.environ['PR_STATUS_PRINTS'] = os.path.join(__import__('tempfile').mkdtemp(prefix='pr-prints-'), 'last-print.json')  # never the live one


def words(row):
    """A row without its links, as read."""
    return re.sub(r'\[([^\]]+)\]\([^)\s]*\)', r'\1', row)


def columns(row):
    """The cells behind the PR's own, as read: (his words and the answers, his reply) or (…, what is left, ready about)."""
    return tuple(words(row).strip('| ').split(' | ')[1:])


def table_of(answer, number):
    """Which of the three tables holds this PR."""
    return next(name for name, table in ps.split_glance_tables(answer)[0].items() if f'| [PR #{number} ' in table)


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


@contextlib.contextmanager
def quick_inventory_fixture(delay=0, *, timeout=False, viewer='owner', repo='org/repo'):
    """Real route/collector code, with every connector and CLI boundary replaced by inert fixtures."""
    import connector_registry as cr, guarded_rollback as gr, orchestrator_log
    steps = []
    def native(argv, **options):
        began = time.monotonic()
        time.sleep(delay)
        if argv[1:3] == ['auth', 'token']:
            phase, payload = 'named profile', 'fixture-local-only'
        elif argv[1:3] == ['api', 'user']:
            phase, payload = 'verified viewer', json.dumps(dict(login='owner'))
        else:
            query = next(word[6:] for word in argv if word.startswith('query='))
            phase = 'inventory' if 'search(query:' in query else 'separate repository identity'
            if timeout:
                raise ps.subprocess.TimeoutExpired('synthetic short read', options['timeout'])
            data = dict(viewer=dict(login=viewer), repository=dict(nameWithOwner=repo))
            if phase == 'inventory':
                data['search'] = dict(issueCount=1, nodes=[pr(101, body='Effect: +3 buyers a week (90 a week x 3% x 10% lift)')], pageInfo=dict(hasNextPage=False))
                data['others'] = dict(issueCount=1, nodes=[dict(number=7, title='Their change', url='https://github.com/org/repo/pull/7', author=dict(login='kim'))])
                payload = json.dumps([dict(data=data)])
            else:
                payload = json.dumps(dict(data=data))
        steps.append(dict(phase=phase, seconds=time.monotonic()-began))
        return ps.subprocess.CompletedProcess(argv, 0, payload, '')
    with patch('monitoring_only.origin_slug', return_value='org/repo'), \
            patch.object(cr, 'resolve', return_value=([dict(provider='github', route='fixture')], None, None)), \
            patch.object(cr, 'locate', return_value=({}, dict(cli=dict(name='gh', profile='owner')), None)), \
            patch.object(cr, 'route_windows', return_value=[]), patch.object(cr, 'quiet_block', return_value=False), \
            patch.object(cr, 'record') as records, patch.object(gr.subprocess, 'run', side_effect=native) as calls, \
            patch.object(orchestrator_log, '_append') as events:
        yield calls, records, events, steps


@contextlib.contextmanager
def native_ledger_fixture():
    import tempfile, intent_intake
    with tempfile.TemporaryDirectory(prefix='status-native-ledger-') as folder:
        base = Path(folder)
        root, home = base/'repo', base/'home'
        root.mkdir()
        home.mkdir()
        with patch.dict(os.environ, {'DECISION_LEDGER_HOME': str(base/'keys'), 'AGENT_HOME': str(base/'config')}):
            def write_ask(text, *, at=None):
                target = root/'.context'/'intent-ledger.md'
                payload = dict(cwd=str(root), session_id='fixture', prompt=text, origin=dict(kind='human'))
                with patch('pathlib.Path.home', return_value=home), \
                        patch.dict(os.environ, {'AGENT_DELEGATED_WORKER': '0', 'AGENT_SESSION_RESUMED': '0',
                                                'AGENT_INTENT_LEDGER': 'on'}), \
                        patch.object(intent_intake, 'location', return_value=(root, target, False)):
                    result = intent_intake.fast_submit(payload, record=dict(at=at if at is not None else time.time()))
                if result is None:
                    raise AssertionError('the native intent writer did not record its fixture')
            yield root, write_ask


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
        pages = [{"data": {"viewer":{"login":"owner"},"search": {"issueCount": 124, "nodes": [pr(n) for n in ns]}}}
                 for ns in (range(1, 101), range(101, 125))]
        route = Mock(login="owner")
        route.graphql.return_value = pages
        self.assertEqual(len(ps.search(route, "query")), 124)
        route.graphql.assert_called_once_with(ps.QUERY, search="query", timeout=120, verify_viewer=True)
        route.graphql.return_value = pages[:1]
        with self.assertRaisesRegex(RuntimeError, "100 of 124"):
            ps.search(route, "query")
        route.graphql.return_value = [{"errors": [{"message": "unavailable"}]}]
        with self.assertRaisesRegex(RuntimeError, "GraphQL errors"):
            ps.search(route, "query")

    def test_native_queue_rollup_uses_complete_current_head_and_checked_author(self):
        route = Mock(login='owner')
        head = 'a' * 40
        def collect(oid=head, count=1, author='owner', repo='org/repo', **more):
            check = dict(id='check', name='test', status='COMPLETED', conclusion='SUCCESS')
            commit = dict(oid=oid, statusCheckRollup=dict(state='SUCCESS', contexts=dict(totalCount=count, nodes=[check])))
            item = dict(pr(1), headRefOid=head, author=dict(login=author), commits=dict(nodes=[dict(commit=commit)]), **more)
            route.graphql.return_value = [dict(data=dict(viewer=dict(login='owner'), search=dict(issueCount=1, nodes=[item])))]
            return ps.authored_check_rollups(route, repo)[0]
        self.assertEqual(collect()['checkRollupHead'], head)
        self.assertIn('checkSuite{app{id}', route.graphql.call_args.args[0])
        # What the queue ranks by, and no body kept.
        for fact, landing in (({}, None), (dict(autoMergeRequest=dict(enabledAt='x')), 'armed'), (dict(mergeQueueEntry=dict(id='x'), autoMergeRequest=dict(enabledAt='x')), 'queued')):
            got = collect(**fact, body='Text.\nEffect: -40 buyers a week (measured on 3 Dec)')
            self.assertEqual((got['effect'], got['landing']), (-40, landing))
            self.assertFalse({'body', 'mergeQueueEntry', 'autoMergeRequest'} & set(got))
        self.assertIn(' body ', route.graphql.call_args.args[0])
        self.assertIsNone(collect(body='No line.')['effect'])
        for candidate in (collect(oid='b'*40), collect(count=2)):
            self.assertEqual(candidate['statusCheckRollup'], [])
            self.assertNotIn('checkRollupState', candidate)
        for fields in (dict(author='other'), dict(repo='other/repo')):
            with self.assertRaisesRegex(RuntimeError, 'verified account or repository'):
                collect(**fields)
        # 2026-12-22 10:21Z: search still listed a PR merged seconds earlier, with its live state.
        rows = [pr(1), dict(pr(2), state='MERGED'), dict(pr(3), state='CLOSED')]
        self.assertEqual([p['number'] for p in ps.authored_open(rows, 'org/repo', 'owner')], [1])
        for bad in (dict(pr(2), state='MERGED', author=dict(login='other')), dict(pr(2), author=None),
                    dict(pr(2), url='https://github.com/other/repo/pull/2'), dict(pr(2), state=None)):
            with self.assertRaisesRegex(RuntimeError, 'Authored inventory'):
                ps.authored_open([pr(1), bad], 'org/repo', 'owner')
        mismatched = dict(pr(1), commits=dict(nodes=[dict(commit=dict(oid='elsewhere', statusCheckRollup=dict(state='SUCCESS')))]))
        self.assertEqual(ps.ci_state(mismatched), 'unknown / no checks')

    def test_collect_unions_scopes_and_deduplicates(self):
        today = {**pr(27), "state": "MERGED", "mergedAt": "2026-12-13T18:00:00Z"}
        yesterday = {**pr(28), "state": "MERGED", "mergedAt": "2026-12-13T10:00:00Z"}
        route = Mock(login="owner")
        route.graphql.return_value = {"data": {"repository": {"pullRequest": pr(26)}}}
        with patch("monitoring_only.origin_slug",return_value="org/repo"), patch("guarded_rollback.github",return_value=route), patch.object(ps, "search", side_effect=[
                [pr(n) for n in range(1, 25)], [pr(24), pr(25)], [today, yesterday]]) as searched:
            retain = Mock()
            data = ps.collect("gh", Path("."), None, [24, 26], NOW, retain_merged=retain)
        self.assertEqual(retain.call_args.args[1:], ("org/repo","owner",datetime(2026,12,13,tzinfo=timezone.utc).timestamp(),NOW.timestamp(),[today,yesterday],[]))
        self.assertIn("mergeCommit { oid }", ps.QUERY)
        self.assertTrue(all(call.args[0] is route for call in searched.call_args_list))
        self.assertIn("author:owner", searched.call_args_list[0].args[1])
        self.assertEqual(data["authored_open"], list(range(1, 25)))
        self.assertEqual([r["number"] for r in data["prs"]], list(range(1, 28)))

    def test_inventory_write_failure_keeps_verified_status(self):
        route=Mock(login='owner')
        capture=Mock(side_effect=BlockingIOError('busy'))
        extra={**pr(8),'state':'MERGED','mergedAt':'2026-12-14T10:00:00Z'}
        with patch('monitoring_only.origin_slug',return_value='org/repo'), \
             patch('guarded_rollback.github',return_value=route),patch.object(ps,'pull_request',return_value=extra), \
             patch.object(ps,'search',side_effect=[[pr(1)],[],[]]):
            rows=ps.collect('gh',Path('.'),None,[8],NOW,retain_merged=capture)
        self.assertEqual(capture.call_args.args[-2:],([], [extra]))
        self.assertEqual([r['number'] for r in rows['prs']],[1,8])

    def test_quiet_merge_read_preserves_external_and_scoped_ownership(self):
        import obligations
        route=Mock(login='owner')
        route.graphql.return_value={'data':{'viewer':{'login':'owner'},'repository':{'nameWithOwner':'org/repo'}}}
        external=dict(pr(7),state='MERGED',author={'login':'another-user'})
        merged=dict(pr(6),state='MERGED')
        with patch('monitoring_only.origin_slug',return_value='org/repo'),patch('guarded_rollback.github',return_value=route) as provider, \
             patch.object(ps,'search',return_value=[merged]) as search,patch.object(ps,'pull_request',return_value=external), \
             patch.object(obligations,'retain_product_inventory') as retain:
            deadline=time.monotonic()+3
            got=ps.refresh_merged(Path('.'),1000,2000,deadline,[7])
            self.assertEqual(got,[merged,external])
            self.assertIn('author:owner merged:',search.call_args.args[1])
            self.assertEqual(retain.call_args.args[-2:],([merged],[external]))
            provider.assert_called_with(Path('.'),'github.read',deadline=deadline)
            route.graphql.return_value['data']['repository']=None
            with self.assertRaisesRegex(ValueError,'scope'):
                ps.refresh_merged(Path('.'),1000,2000,deadline)
            self.assertEqual(retain.call_count,1)

    def test_foreign_repository_is_refused_before_resolving_credentials(self):
        with patch("monitoring_only.origin_slug",return_value="org/repo"),patch("guarded_rollback.github") as route:
            with self.assertRaisesRegex(ValueError,"canonical GitHub origin"):
                ps.collect("gh", Path("."), "other/repo", [], NOW)
            route.assert_not_called()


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
            self.assertEqual(sum(line.startswith(f'| [#{n} ') for line in answer.splitlines()), 1)
        self.assertEqual([s for s in answer.splitlines() if s.startswith('## ')],
                         ['## Actionable (3)', '## Merging (2)', '## In progress (41)', '## Stale or conflicting (2)'])
        actions, rest = answer.split('## Merging')
        for n in range(4, 49):
            self.assertNotIn(f'| [#{n} ', actions)
        for phrase in ('phone preview', 'keep #2', 'remove #2', 'Recommend keep', 'merge #3'):
            self.assertIn(phrase, actions)
        self.assertIn('worker-8', rest)
        self.assertIn('Needs main merge at merge time', rest)

    def test_all_repeats_in_status_and_footer_link_to_observed_inventory(self):
        import obligations
        data,facts=inventory_48()
        context={'questions':[dict(q='Does #3 depend on #7?',a='Yes, #7 is staged.',corrected=False)]}
        facts['history']={'3':context}
        expected='Q: Does [#3](https://github.com/org/repo/pull/3) depend on [#7](https://github.com/org/repo/pull/7)?'
        status=ps.render_orchestrator(data,facts)
        footer=obligations.needs_text([dict(facts['actions']['3'],pr='3',target='#3',context=context,
             pr_urls={str(pr['number']):pr['url'] for pr in data['prs']})])
        for rendered in (status,footer):
            self.assertIn(expected,rendered)
            self.assertIn('‘[merge #3](https://github.com/org/repo/pull/3)’',rendered)
            self.assertIn('Yes, [#7](https://github.com/org/repo/pull/7) is staged.',rendered)
        self.assertEqual(ps.link_pr_mentions('other/repo#7 and #99',{'7':data['prs'][6]['url']}),
                         'other/repo#7 (link unavailable) and #99 (link unavailable)')

    def test_explicit_and_generic_and_footer_render_the_same_references(self):
        import obligations
        data,facts=inventory_48()
        pr3,pr7=data['prs'][2]['url'],data['prs'][6]['url']
        question=f'Are [#3 and #7]({pr3}) related?'
        answer='See step #7 at line #3 or ask about #99.'
        context={'questions':[dict(q=question,a=answer,corrected=False)]}
        facts['history']={'3':context}
        row=dict(facts['actions']['3'],pr='3',target='#3',context=context,pr_urls={'3':pr3,'7':pr7})
        for rendered in (ps.render(data,projection=facts),ps.render_orchestrator(data,facts),obligations.needs_text([row])):
            self.assertIn(f'Are [#3]({pr3}) and [#7]({pr7}) related?',rendered)
            self.assertIn('See step #7 at line #3 or ask about #99 (link unavailable).',rendered)
            self.assertEqual(ps.reference_formatter()(rendered)[1],[])

    def test_status_keeps_links_with_code_and_distinguishes_runs_from_prs(self):
        import obligations
        data, facts = inventory_48()
        pr = data['prs'][6]['url']
        run = 'https://github.com/org/repo/actions/runs/7'
        question = f'Did [#7 fix `npm test`]({pr}) land?'
        answer = f'CI run #7, workflow run #7, PR #7 and CI run [#7]({run}).'
        context = {'questions': [dict(q=question, a=answer, corrected=False)]}
        facts['history'] = {'3': context}
        row = dict(facts['actions']['3'], pr='3', target='#3', context=context,
                   pr_urls={'3': data['prs'][2]['url'], '7': pr})
        expected = (f'CI run #7 (link unavailable), workflow run #7 (link unavailable), '
                    f'PR [#7]({pr}) and CI run [#7]({run}).')
        for rendered in (ps.render(data, projection=facts), ps.render_orchestrator(data, facts),
                         obligations.needs_text([row])):
            self.assertIn(question, rendered)
            self.assertIn(expected, rendered)
            self.assertEqual(ps.reference_formatter()(rendered)[1], [])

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
        route=Mock(login='owner')
        route.graphql.return_value=[{'data':{'viewer':{'login':'owner'},'search':{'issueCount':1,'nodes':[pr(1)],'pageInfo':{'hasNextPage':True}}}}]
        with self.assertRaisesRegex(RuntimeError,'incomplete'):
            ps.search(route,'query')

    def test_explicit_individual_scope_reads_only_that_pr(self):
        route=Mock(login='owner')
        with patch('monitoring_only.origin_slug',return_value='org/repo'),patch('guarded_rollback.github',return_value=route), patch.object(ps,'pull_request',return_value=pr(19)), patch.object(ps,'search') as search:
            data=ps.collect('gh',Path('.'),None,[],NOW,individual=19)
        self.assertEqual([row['number'] for row in data['prs']],[19])
        search.assert_not_called()

    def test_routed_authored_scope_ignores_session_subset_and_ambient_identity(self):
        rows=inventory_48()[0]['prs']
        viewer={'login':'owner'}
        route=Mock(login='owner')
        route.graphql.side_effect=[dict(data=dict(viewer=viewer,repository=dict(nameWithOwner='org/repo'))),
            [dict(data=dict(viewer=viewer,search=dict(nodes=r,issueCount=48,pageInfo=dict(hasNextPage=i==0))))
             for i,r in enumerate((rows[:24],rows[24:]))]]
        with patch.dict(os.environ,GH_REPO='other/org',GH_TOKEN='wrong-fixture'),patch(
                'monitoring_only.origin_slug',return_value='org/repo'),patch('guarded_rollback.github',return_value=route) as resolve:
            retain=Mock()
            data=ps.collect('gh',Path('.'),None,[1],NOW,authored_only=True,retain_merged=retain)
            retain.assert_not_called()
            with self.assertRaisesRegex(ValueError,'origin'):
                ps.collect('gh',Path('.'),'other/org',[],NOW,authored_only=True)
        self.assertEqual(resolve.call_args.args,(Path('.'),'github.read'))
        self.assertEqual(data['authored_open'],list(range(1,49)))
        self.assertEqual(route.graphql.call_args_list[1].kwargs['search'],'repo:org/repo is:pr is:open author:owner')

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
            import guarded_rollback
            import os
            route = Mock()
            route.job_log.side_effect = lambda repo, job, end: guarded_rollback.bounded_job_log(
                root, {"PATH":str(root)+os.pathsep+os.defpath}, repo, job, end)
            def observe(text):
                (root/'log').write_text(text)
                return ps.job_base_diagnostic(route,'o/r',c,time.monotonic()+2)
            base='2026-12-16T00:00:00.001Z ##[error]main is not an ancestor of HEAD\n'
            self.assertTrue(observe(base+'##[error]Process completed with exit code 1.'))
            self.assertFalse(observe(base+'##[error]permission denied'))
            self.assertFalse(observe('echo "main is not an ancestor"\n##[error]Process completed with exit code 1.'))
            self.assertFalse(observe(base+('x'*140000)))

    def test_bounded_selector_read_confirms_only_exact_current_head_base_diagnosis(self):
        from unittest.mock import Mock, patch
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
            route=Mock()
            route.graphql.return_value={'data':{'r0':{'p':fact}}}
            ps.observe_base_failures(route,[p],2,repo='o/r')
            self.assertLessEqual(route.graphql.call_args.kwargs['timeout'],2)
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
            route=Mock()
            ps.observe_base_failures(route,[foreign],2,repo='o/r')
            route.graphql.assert_not_called()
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


class EverySourceHistory(unittest.TestCase):
    """The fix for 35 of 39 PRs showing no Q&A while the orchestrator's own transcript held it (2026-12-17)."""

    def _transcript(self, home, root, sid, events):
        d = home / '.claude' / 'projects' / ps._encoded(root)
        d.mkdir(parents=True)
        path = d / (sid + '.jsonl')
        path.write_text(''.join(json.dumps(dict(e, sessionId=sid, cwd=str(root))) + '\n' for e in events))
        return path

    def test_fixture_transcript_question_and_answer_yield_a_qa_row_with_conclusion_first(self):
        import tempfile, uuid
        with tempfile.TemporaryDirectory() as tmp:
            home, root = Path(tmp) / 'home', (Path(tmp) / 'repo').resolve()
            root.mkdir()
            sid = str(uuid.uuid4())
            user = lambda t, at: dict(type='user', timestamp=at, message=dict(role='user', content=t))
            said = lambda t: dict(type='assistant', message=dict(role='assistant', stop_reason='end_turn',
                                                                 content=[dict(type='text', text=t)]))
            self._transcript(home, root, sid, [
                user('2408 What countdown choice?', '2026-12-17T09:00:00Z'),
                said('- #2408: the paywall countdown is a 24-hour timer per visitor; recommend keeping it.'),
                dict(type='user', timestamp='2026-12-17T09:05:00Z', origin=dict(kind='peer'),
                     message=dict(role='user', content='#2408 peer says ship it?')),
                user('Simon: "fix 2408"\nMy reading: rerun the countdown tests for #2408?', '2026-12-17T09:30:00Z'),
                said('#2408 brief acknowledged.'),
                user('is #2408 ready to merge?', '2026-12-17T10:00:00Z'),
                dict(type='assistant', message=dict(role='assistant', stop_reason='tool_use', content=[
                    dict(type='tool_use', name='Bash', input=dict(command='gh pr view 2408'))])),
                said('Yes: #2408 is green at its current head and ready for `merge #2408`.'),
            ])
            with patch('pathlib.Path.home', return_value=home):
                found, unread = ps.transcript_history([root], {'2408', '2419'}, budget=30)
            self.assertEqual(unread, 0)
            rows = found['2408']
            self.assertEqual([r['q'] for r in rows], ['2408 What countdown choice?', 'is #2408 ready to merge?'])
            self.assertIn('24-hour timer', rows[0]['a'])
            self.assertTrue(all(r['verified'] for r in rows))
            self.assertEqual(found['2419'], [])
            context = ps.merge_history(dict(questions=[], findings=[]), rows, [], [])
            lines = ps.context_lines(context, False, 'Current readiness unverified', 'abc')
            self.assertTrue(lines[0].startswith('Conclusion: Yes: #2408 is green'))
            self.assertTrue(any(l.startswith('Q: 2408 What countdown choice? · A: #2408: the paywall countdown') for l in lines))
            self.assertNotIn('peer says', str(lines))

    def test_a_question_finds_its_answer_past_colleague_messages_and_keeps_the_later_one(self):
        import tempfile, uuid
        repo = 'https://github.com/org/repo/pull/'
        with tempfile.TemporaryDirectory() as tmp:
            home, root = Path(tmp) / 'home', (Path(tmp) / 'repo').resolve()
            root.mkdir()
            at = lambda t: f'2026-12-23T{t}:00Z'
            user = lambda t, x: dict(type='user', timestamp=at(t), message=dict(role='user', content=x))
            queued = lambda t, x: dict(type='attachment', timestamp=at(t), attachment=dict(type='queued_command', commandMode='prompt', prompt=x))
            said = lambda t, x: dict(type='assistant', timestamp=at(t), message=dict(role='assistant', stop_reason='end_turn', content=[dict(type='text', text=x)]))
            self._transcript(home, root, str(uuid.uuid4()), [
                user('09:44', '#2745 /sk:meta-verify-best-most-popular-approaches-online Okay. Um, does this make sense? Do other apps do this?'),
                queued('09:45', '<hc from="t9">[from t9] #2745 is pushed, CI runs.</hc>'),
                queued('09:46', 'show me the new table'),
                queued('09:48', '#2727 I recall that trials get locked out, so does this not interfere with that'),
                said('09:57', f'**Your part:** two replies, `merge 2745` and `yes`.\n\n- **[#2745]({repo}2745):** Yay, it makes sense.\n'
                              f'- **[#2727]({repo}2727):** it does not touch the trial cut-off.\n\n**Your call:** Should I merge #2745 (`merge 2745`)?'),
                user('10:07', '<hc from="t9">[from t9] #2727 fixed.</hc>'),
                said('10:18', f'**[#2727]({repo}2727) is ready, with the trial cut-off protected.**'),
                said('10:19', '#2727 and #2745: trials, cut-off, both in the queue.'),
                said('10:19', '#2727: all green, waiting for its deploy.'),
                user('10:20', 'and the weather?'),
                said('10:22', 'Sunny.\n**Still open with you:** `merge 2727`, `merge 2745` and `picks yes`.'),
                queued('10:24', "you're still not providing links Still open with you: `merge 2727`, `merge 2745` and `picks yes`."),
                user('10:30', 'Next: #2745.'),
                said('10:31', '#2745 is next in line.'),
            ])
            with patch('pathlib.Path.home', return_value=home):
                found, _ = ps.transcript_history([root], {'2745', '2727'}, budget=30)
        got = {n: [(r['q'], r['a'], r['later']) for r in rows] for n, rows in found.items()}
        self.assertEqual(got['2745'], [('#2745 Okay. Um, does this make sense? Do other apps do this?', '#2745: Yay, it makes sense.', ''),
                                       ('Next: #2745.', '', '')])
        self.assertEqual([r['source'] for r in found['2745']], ['session', 'said'], 'a bare remark is his words, not a question')
        (q, a, later), = got['2727']
        self.assertIn('does this not interfere', q)
        self.assertEqual((a, later), ('#2727: it does not touch the trial cut-off.', '#2727 is ready, with the trial cut-off protected.'))
        asked = dict(q='Do other apps do this?', a='', at=ps.obligations_stamp(at('09:44')) + 1)
        context = ps.merge_history(dict(questions=[asked], findings=[]), found['2745'], [], [])
        self.assertFalse(any('unverified' in l for l in ps.context_lines(context, False, 'x') if l.startswith('Q:')))
        lines = ps.context_lines(ps.merge_history(dict(questions=[], findings=[]), found['2727'], [], []), False, 'x')
        self.assertEqual(lines[0], 'Conclusion: #2727 is ready, with the trial cut-off protected.')
        self.assertTrue(any(' · Later: #2727 is ready' in l for l in lines))

    def test_a_link_typed_with_http_names_its_pr(self):
        import obligations
        with patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo'):
            self.assertEqual(ps.prompt_prs('http://github.com/org/repo/pull/2745 does this make sense?', Path('/r'), {'2745'}), {'2745'})

    def test_answer_never_comes_from_a_line_about_another_pr_and_url_questions_dedupe(self):
        reply = 'Action needed: none\n- The replay for #2382 passes.\n- The fixes are in at 86194b653.\nReply ‘merge #2408’.'
        self.assertEqual(ps.answer_for(reply, '2408', True), 'The fixes are in at 86194b653.')
        self.assertEqual(ps.answer_for('- #2382 passes.', '2408', True), '')
        a = ps.question_for('should https://github.com/org/repo/pull/2425 have a variant?', '2425')
        b = ps.question_for('should [#2425](https://github.com/org/repo/pull/2425) have a variant?', '2425')
        self.assertEqual(a, b)
        self.assertEqual(a, 'should #2425 have a variant?')

    def test_decisions_and_pr_comments_join_the_history(self):
        comments = dict(nodes=[dict(author=dict(login='teammate'), body='Does this cover the Android widget?', createdAt='2026-12-16T09:00:00Z'),
                               dict(author=dict(login='owner'), body='Yes, the widget reads the same endpoint.', createdAt='2026-12-16T10:00:00Z')])
        rows = ps.comment_history(dict(comments=comments))
        self.assertEqual((rows[0]['q'], rows[0]['a']), ('Does this cover the Android widget?', 'Yes, the widget reads the same endpoint.'))
        decision = dict(action='merge', status='pending', quote='merge 2408', at=ps.obligations_stamp('2026-12-17T11:00:00Z'))
        context = ps.merge_history(dict(questions=[], findings=[]), [], [decision], rows)
        self.assertTrue(ps.context_lines(context, False, 'x')[0].startswith('Conclusion: your merge order (pending)'))

    def test_worker_ready_report_at_current_head_with_live_clean_state_reads_ready(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp)
            (reports / 't9-pr3.md').write_text('# t9 pr3: READY #3 abc1234ef\n')
            evidence = ps.readiness_evidence([], reports)
        data, facts = inventory_48()
        for p in data['prs']:
            p['headRefOid'] = 'abc1234ef0000000000000000000000000000000'
        facts['actions'] = {}
        facts['owners'] = {'3': 'worker-3'}
        facts['ready'] = evidence
        row = next(l for l in ps.render_orchestrator(data, facts).splitlines() if '| [#3 ' in l)
        self.assertIn('Ready to merge: Yes', row)
        self.assertIn('merge #3', row)
        data['prs'][2]['isDraft'] = True
        row = next(l for l in ps.render_orchestrator(data, facts).splitlines() if '| [#3 ' in l)
        self.assertIn('Ready to merge: No', row)


class QaTelemetry(unittest.TestCase):
    def test_qa_counts_are_recorded_and_a_failed_write_keeps_the_answer(self):
        import tempfile, orchestrator_log
        data, facts = inventory_48()
        facts['history'] = {'3': dict(questions=[dict(q='Ready?', a='Yes', at=1)], findings=[], unread=2)}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'AGENT_ORCHESTRATOR_LOG': tmp + '/log.jsonl'}):
            row = ps.record_qa(data, facts)
            self.assertEqual((row['t'], row['rows'], row['with_qa'], row['unread']), ('pr-status-qa', 48, 1, 2))
            self.assertEqual(json.loads(Path(tmp, 'log.jsonl').read_text())['with_qa'], 1)
        answer = ps.render_orchestrator(data, facts)
        with patch.object(orchestrator_log, '_append', side_effect=OSError('disk full')):
            self.assertIsNone(ps.record_qa(data, facts))
        self.assertEqual(answer, ps.render_orchestrator(data, facts))


class StatusReplyRefusals(unittest.TestCase):
    TABLE = '| PR | State |\n|---|---|\n' + ''.join(f'| [#{n} T](u) | being built |\n' for n in (1, 2, 3))

    def _payload(self, tmp, ran):
        events = [dict(type='user', sessionId='s', message=dict(role='user', content='status?'))]
        if ran:
            events.append(dict(type='assistant', sessionId='s', message=dict(role='assistant', content=[
                dict(type='tool_use', name='Bash', input=dict(command='python3 ~/.agents/bin/pr_status.py --orchestrator --root .'))])))
        path = Path(tmp) / 't.jsonl'
        path.write_text(''.join(json.dumps(e) + '\n' for e in events))
        return dict(session_id='s', transcript_path=str(path))

    def test_status_reply_without_a_fresh_run_is_refused(self):
        import obligations, tempfile
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'AGENT_DELEGATED_WORKER': ''}):
            self.assertIn('without a pr_status.py run', obligations.status_reply_reason(self.TABLE, self._payload(tmp, False)))
            self.assertEqual(obligations.status_reply_reason(self.TABLE, self._payload(tmp, True)), '')

    def test_waiting_on_simon_row_without_context_or_reply_words_is_refused(self):
        import obligations, tempfile
        bare = '| [#2408 Paywall](u) | Needs your decision: What countdown choice? | pass | Simon |\n\nYour call\n1. What countdown choice?'
        full_q = ('Should the paywall show a 24-hour countdown that resets for each new visitor? Reply ‘countdown #2408’ '
                  '(timer shown, may lift conversion) or ‘no countdown #2408’ (static page). Recommend countdown.')
        full = f'| [#2408 Paywall](u) | Needs your decision: {full_q} | pass | Simon |\n\nYour call\n1. {full_q}'
        no_words = full.replace('‘countdown #2408’', 'countdown').replace('‘no countdown #2408’', 'none')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'AGENT_DELEGATED_WORKER': ''}):
            payload = self._payload(tmp, True)
            self.assertIn('context', obligations.status_reply_reason(bare, payload))
            self.assertIn('reply words', obligations.status_reply_reason(no_words, payload))
            self.assertEqual(obligations.status_reply_reason(full, payload), '')
            self.assertIn('no Questions or Your call block',
                          obligations.status_reply_reason(full.split('\n\nYour call')[0], payload))


class QuestionsGlance(unittest.TestCase):
    def test_status_starts_with_the_table_that_needs_him(self):
        data, facts = inventory_48()
        self.assertTrue(ps.render_orchestrator(data, facts).startswith(
            '**1. Needs you: 3**\n\n| PR | Your words and the answers | What you reply |\n'))

    def data(self):
        data, facts = inventory_48()
        facts['history'] = {str(p['number']): dict(questions=[], unread=0) for p in data['prs']}
        return data, facts

    def table(self, data, facts):
        answer = ps.render_orchestrator(data, facts)
        self.assertTrue(answer.startswith('**1. Needs you: '))
        return ps.split_glance_table(answer)[0]

    def test_every_authored_pr_once_in_both_tables_and_missing_or_duplicate_glance_fails(self):
        data, facts = self.data()
        answer = ps.render_orchestrator(data, facts)
        table, detail = ps.split_glance_table(answer)
        for p in data['prs']:
            self.assertEqual(sum(line.startswith(f"| [PR #{p['number']} ") and ']('+p['url']+')' in line
                                 for line in table.splitlines()), 1)
        one = next(l for l in table.splitlines() if l.startswith('| [PR #'))
        for changed in (answer.replace(one+'\n', '', 1), answer.replace(one, one+'\n'+one, 1)):
            with self.assertRaisesRegex(ValueError, 'coverage failed'):
                ps.verify_answer(data, changed, require_glance=True)
        with self.assertRaisesRegex(ValueError, 'questions table missing'):
            ps.verify_answer(data, detail, require_glance=True)

    def test_every_pair_stands_in_the_row_oldest_first_and_none_is_counted_away(self):
        data, facts = self.data()
        facts['history']['20']['questions'] = [dict(q=f'Is choice {i} retained?', a='Yes.' if i != 2 else '', at=i)
                                               for i in range(1, 9)]
        row = next(l for l in self.table(data, facts).splitlines() if l.startswith('| [PR #20 '))
        lines = columns(row)[0].split('<br>')
        self.assertEqual([line for line in lines if not line.startswith('→')], [f'**You:** Is choice {i} retained?' for i in range(1, 9)])
        self.assertEqual(lines[:4], ['**You:** Is choice 1 retained?', '→ Yes.', '**You:** Is choice 2 retained?', '→ **not answered yet**'])
        self.assertEqual(lines[4:6], ['**You:** Is choice 3 retained?', '**You:** Is choice 4 retained?'], 'one answer to several in a row stands once')
        self.assertEqual(lines[-1], '→ Yes.')
        self.assertNotIn(' more', row)

    def row_of(self, table, n):
        return next(l for l in table.splitlines() if l.startswith(f'| [PR #{n} '))

    def test_closes_stand_last_and_never_read_ready_to_merge(self):
        """24 Dec 2026: two PRs to close stood on top, one of them "Ready to merge: Yes" beside "Close now"."""
        data, facts = self.data()
        data['prs'][0]['effect'], data['prs'][6]['effect'], data['prs'][8]['effect'] = 40, 5, 9
        facts['ready'] = {str(n): {('gate', data['prs'][n-1]['headRefOid'][:40].ljust(7, '0'))} for n in (1, 7)}
        for n in (1, 7, 9):
            data['prs'][n-1].update(headRefOid=data['prs'][n-1]['headRefOid'].ljust(7, '0'), isDraft=False, reviewDecision='APPROVED',
                                    commits=pr(n)['commits'])
        facts['replies'] = {'1': dict(words=['close 1', 'keep 1'], pick='close 1', left='', at=1, since=1, question='Close it?')}
        facts['replies']['1']['question'] = 'The new screen already does this, close it?'
        rows = lambda: [int(n) for n in re.findall(r'^\| \[PR #(\d+) ', ps.split_glance_tables(ps.render_orchestrator(data, facts))[0]['needs'], re.M)]
        self.assertEqual((rows()[0], rows()[-1]), (7, 1), 'the close stands last although its number is the largest')
        row = self.row_of(self.table(data, facts), 1)
        self.assertNotIn('Merge it', row)
        self.assertIn('‘close 1’ (my pick): is dropped', words(row))
        facts['replies']['1'].update(words=['keep 1', 'close 1'], pick='keep 1')
        self.assertEqual(rows()[0], 1, 'only his pick to close puts it last')

    def test_a_pr_folded_into_another_says_so(self):
        data, facts = self.data()
        facts['folded'] = {'7': '9'}
        table = self.table(data, facts)
        row = columns(self.row_of(table, 7))
        self.assertIn('closes with #9', row[1])
        work = ps.split_glance_tables(ps.render_orchestrator(data, facts))[0]['work']
        self.assertEqual(re.findall(r'^\| \[PR #(\d+) ', work, re.M)[-1], '7')

    def test_folded_is_read_from_git_and_stacked_is_not_folded(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            git = lambda *a: ps.subprocess.run(['git', '-C', tmp, '-c', 'user.name=t', '-c', 'user.email=t@t', *a], check=True,
                                               capture_output=True, text=True).stdout.strip()
            commit = lambda text: git('commit', '-q', '--allow-empty', '-m', text)
            git('init', '-q', '-b', 'main'); commit('base'); git('update-ref', 'refs/remotes/origin/main', 'HEAD')
            git('checkout', '-q', '-b', 'link'); commit('link')
            git('checkout', '-q', '-b', 'host', 'main'); commit('host'); git('merge', '-q', '--no-ff', '-m', 'join', 'link')
            git('checkout', '-q', '-b', 'stacked', 'host'); commit('on top')
            git('checkout', '-q', '-b', 'apart', 'main'); commit('apart')
            row = lambda n, name, base='main': dict(pr(n), headRefOid=git('rev-parse', name), headRefName=name, baseRefName=base)
            prs = [row(1, 'link'), row(2, 'host'), row(4, 'apart')]
            self.assertEqual(ps.folded_into(tmp, prs), {'1': '2'})
            self.assertEqual(ps.folded_into(tmp, [row(2, 'host'), row(3, 'stacked', 'host'), row(4, 'apart')]), {}, 'its base is a PR of its own')
            git('checkout', '-q', 'host'); commit('more'); git('checkout', '-q', 'stacked'); git('merge', '-q', '-m', 'refresh', 'host')
            self.assertEqual(ps.folded_into(tmp, [row(2, 'host'), row(3, 'stacked', 'host')]), {}, 'a refreshed base is no fold')
            git('update-ref', 'refs/remotes/origin/main', 'link')
            self.assertEqual(ps.folded_into(tmp, prs), {}, 'a merged branch is in every newer one')
            self.assertEqual(ps.folded_into(tmp, prs + [dict(pr(5), headRefOid='1'*40)]), {}, 'a head this checkout lacks')
        self.assertEqual(ps.folded_into(tmp, prs), {}, 'no repository')

    def test_a_gate_run_by_anyone_on_this_machine_is_proof_at_its_head(self):
        """24 Dec 2026: the Sub-orchestrator's gate passed at two heads and the table said "no proof at this head"."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'AGENT_ORCHESTRATOR_LOG': tmp + '/log.jsonl'}):
            self.assertEqual(ps.gate_passes('org/repo'), {})
            run = lambda n, head, result, repo='org/repo': json.dumps(dict(repo=repo, pr=n, head=head, result=result))
            Path(tmp, 'landing-gates.jsonl').write_text('\n'.join([
                run(1, 'a'*40, 'FAIL'), run(1, 'a'*40, 'PASS'), run(2, 'b'*40, 'PASS'), run(2, 'b'*40, 'FAIL'),
                run(3, 'c'*40, 'PASS', 'other/repo'), 'broken', '[]', run(4, 'd'*40, 'PASS', 'Org/Repo')]) + '\n')
            self.assertEqual(ps.gate_passes('org/repo'), {'1': {('gate', 'a'*40)}, '4': {('gate', 'd'*40)}}, 'the newest run at a head decides')
            self.assertFalse(ps.ready_at_head(ps.gate_passes('org/repo'), 1, 'e'*40), 'another head needs its own run')

    def test_none_unread_and_other_authors_are_distinct(self):
        data, facts = self.data()
        facts['history']['1']['questions'] = [dict(q='Should this label stay?', a='Yes.', at=1,
                                                    source='PR comment', author='other')]
        facts['history']['2']['unread'] = 2
        table = self.table(data, facts)
        rows = {n: next(l for l in table.splitlines() if l.startswith(f'| [PR #{n} ')) for n in (2, 12)}
        self.assertEqual(columns(rows[2])[0], 'not read yet')
        self.assertEqual(columns(rows[12])[0], '-')
        self.assertNotIn('Should this label stay?', table)
        facts['history']['1']['questions'] = ps.comment_history(dict(comments=dict(nodes=[
            dict(author=dict(login='OWNER'), body='Should the saved choice stay?', createdAt=NOW.isoformat()),
            dict(author=dict(login='other'), body='Yes. It stays.', createdAt=NOW.isoformat())])))
        self.assertNotIn('Should the saved choice stay?', self.table(data, facts))
        self.assertIn('Should the saved choice stay?', ps.split_glance_table(ps.render_orchestrator(data, facts))[1])

    def test_question_words_only_shorten_at_sentence_end_and_titles_drop_code_names(self):
        data, facts = self.data()
        first = 'Can the saved choice still be restored after closing and reopening this view?'
        facts['history']['1']['questions'] = [dict(q='compact label?', verbatim_q=first+' '+('Extra context. '*30),
                                                  a='Yes. The choice is retained.', at=1)]
        data['prs'][0]['title'] = 'fix(cache): preserve the saved choice in cache.py'
        row = self.row_of(self.table(data, facts), 1)
        self.assertIn(first, row)
        self.assertNotIn('compact label?', row)
        self.assertNotIn('cache.py', row)
        self.assertNotIn('fix(cache)', row)
        self.assertEqual(ps.sentence_excerpt(first, limit=20), first[:20].rsplit(' ', 1)[0]+'…')

    def test_exact_action_words_keep_the_given_recommendation_first(self):
        data, facts = self.data()
        row = next(l for l in self.table(data, facts).splitlines() if l.startswith('| [PR #2 '))
        self.assertLess(row.index('keep #2'), row.index('remove #2'))
        self.assertEqual(columns(row), ('-', '**Keep or remove the label · Recommend keep**<br>‘keep #2’: stays open and is finished<br>‘remove #2’'))
        self.assertEqual(columns(next(l for l in self.table(data, facts).splitlines() if l.startswith('| [PR #48 '))),
                         ('-', 'newest version not proven yet', 'no time yet'))

    def test_new_pr_and_changed_head_stay_visible_without_old_action(self):
        data, facts = self.data()
        import copy
        old = dict(snapshot=copy.deepcopy(data), facts=facts, questions_at=10)
        data['prs'][2]['headRefOid'] = 'new'
        data['prs'].append(pr(49))
        data['authored_open'].append(49)
        projected = ps.cached_projection(data, old, live=True)
        table = self.table(data, projected)
        for number in (3, 49):
            row = next(l for l in table.splitlines() if l.startswith(f'| [PR #{number} '))
            self.assertIn('its proof is being checked again', row)
            self.assertNotIn(f'merge #{number}', row)
        self.assertIn('not read yet', next(l for l in table.splitlines() if l.startswith('| [PR #49 ')))

    def test_saved_merge_reply_never_reappears_even_at_same_head(self):
        data, facts = self.data()
        saved = dict(snapshot=data, facts=facts, questions_at=10)
        projected = ps.cached_projection(data, saved, live=True)
        self.assertNotIn('merge #3', ps.render_orchestrator(data, projected))
        self.assertNotIn('2', projected['actions'])
        self.assertIn('2', projected['refreshing'])

    def test_cache_is_private_not_in_the_project_and_serializes_ready_sets(self):
        import tempfile
        data, facts = self.data()
        facts['ready'] = {'3': {('report', 'abc1234')}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(ps, 'facts_path', return_value=Path(tmp)/'state'/'view.json'), \
                patch('monitoring_only.origin_slug', return_value='org/repo'):
            ps.save_facts(Path(tmp), data, facts)
            path = ps.facts_path(Path(tmp))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            saved = ps.saved_facts(Path(tmp))
            self.assertEqual(saved['phase'], 'complete')
            self.assertIsNotNone(saved['refresh_end_at'])
            self.assertEqual(saved['snapshot']['authored_open'], data['authored_open'])

    def test_saved_view_prints_before_slow_refresh_and_only_bounds_live_inventory_first(self):
        import argparse, contextlib, io
        data, facts = self.data()
        saved = dict(snapshot=data, facts=facts, questions_at=time.time()-60)
        args = argparse.Namespace(root=Path('.'), snapshot=None, repo=None, gh='gh', history_seconds=120)
        output = io.StringIO()
        marks = []
        def slow_refresh(*unused):
            self.assertIn('**1. Needs you: ', output.getvalue())
            marks.append(('printed', time.monotonic()))
            time.sleep(.15)
            marks.append(('refresh finished', time.monotonic()))
        with patch.object(ps, 'saved_facts', return_value=saved), \
                patch.object(ps, 'collect', side_effect=TimeoutError('slow live inventory')), \
                patch.object(ps, 'orchestrator_facts', side_effect=AssertionError('policy before first print')), \
                patch.object(ps, 'new_chat_rows', return_value=None), \
                patch.object(ps, 'refresh_facts_in_background', side_effect=slow_refresh), \
                patch.object(ps, 'record_qa'), contextlib.redirect_stdout(output):
            self.assertEqual(ps.fast_orchestrator(args), 0)
        self.assertLess(marks[0][1], marks[1][1])
        self.assertIn('as of ', output.getvalue())
        read_at = datetime.fromtimestamp(saved['questions_at']).astimezone()
        clock_format = '%H:%M' if read_at.date() == datetime.now().astimezone().date() else '%d %b %H:%M'
        self.assertIn('Questions as of '+read_at.strftime(clock_format),
                      output.getvalue())

    def test_cold_view_reads_only_the_inventory_and_marks_history_unread(self):
        import argparse, contextlib, io
        data, facts = self.data()
        args = argparse.Namespace(root=Path('.'), snapshot=None, repo=None, gh='gh', history_seconds=120)
        output = io.StringIO()
        began = time.monotonic()
        with patch.object(ps, 'saved_facts', return_value=None), patch.object(ps, 'collect', return_value=data) as collect, \
                patch.object(ps, 'refresh_facts_in_background'), patch.object(ps, 'record_qa'), \
                contextlib.redirect_stdout(output):
            self.assertEqual(ps.fast_orchestrator(args), 0)
        self.assertTrue(collect.call_args.kwargs['inventory_only'])
        self.assertLessEqual(collect.call_args.kwargs['deadline']-began, ps.FIRST_LIST_SECONDS+.1)
        table = ps.split_glance_table(output.getvalue())[0]
        rows = [columns(l) for l in table.splitlines() if l.startswith('| [PR #')]
        self.assertEqual([len(rows), {row[0] for row in rows}], [len(data['prs']), {'not read yet'}])

    def test_interrupted_refresh_has_published_list_actions_and_newest_chat_progress(self):
        import tempfile
        data, facts = self.data()
        saved = dict(snapshot=data, facts=facts, questions_at=10)
        with tempfile.TemporaryDirectory() as tmp, patch.object(ps, 'facts_path', return_value=Path(tmp)/'view.json'), \
                patch('monitoring_only.origin_slug', return_value='org/repo'):
            def interrupted(root, snapshot, seconds, *, progress, history_deadline=None):
                self.assertEqual(json.loads(ps.facts_path(root).read_text())['phase'], 'list')
                progress(dict(facts, history={}), 'actions')
                actions = json.loads(ps.facts_path(root).read_text())
                self.assertEqual(actions['phase'], 'actions')
                self.assertEqual(actions['facts']['actions'], facts['actions'])
                recent = dict(questions=[dict(q='Can it restore the choice?', a='Yes.', at=100)], unread=1)
                progress(dict(facts, history={'3': recent}), 'chats')
                raise RuntimeError('interrupted fixture')
            with patch.object(ps, 'saved_facts', return_value=saved), \
                    patch.object(ps, 'orchestrator_facts', side_effect=interrupted):
                with self.assertRaisesRegex(RuntimeError, 'interrupted fixture'):
                    ps.full_orchestrator_facts(Path(tmp), data, 120)
            last = json.loads(ps.facts_path(Path(tmp)).read_text())
            self.assertEqual(last['phase'], 'chats')
            self.assertEqual(last['facts']['history']['3']['questions'][0]['a'], 'Yes.')
            self.assertIsNone(last['refresh_end_at'])
            self.assertIsNotNone(last['refresh_started_at'])

    def test_a_chat_older_than_a_pr_cannot_hide_its_questions(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, age in (('old', 10), ('mid', 2000), ('new', 3000)):
                (root/(name+'.jsonl')).touch()
                os.utime(root/(name+'.jsonl'), (age, age))
            def turns(path, backlog, **options):
                if path.name != 'new.jsonl':
                    raise RuntimeError('still being read')
                return [(NOW.isoformat(), str(root), 'Can #101 retain the choice?', {'101': ['Yes.']})]
            opened = lambda at: datetime.fromtimestamp(at, timezone.utc).isoformat()
            prs = [dict(number=101, createdAt=opened(2500)), dict(number=102, createdAt=opened(1000)), dict(number=103)]
            shown = []
            with patch.object(ps, 'repo_transcripts', return_value=[root/'new.jsonl', root/'mid.jsonl', root/'old.jsonl']), \
                    patch.object(ps, 'transcript_turns', side_effect=turns), \
                    patch.object(ps, 'prompt_prs', return_value={'101'}):
                got = ps.pr_context([root], [101, 102, 103], prs=prs, history_budget=30,
                                    progress=lambda rows: shown.append({n: h['unread'] for n, h in rows.items()}))
            self.assertEqual({n: h['unread'] for n, h in got.items()}, {'101': 0, '102': 1, '103': 2})
            self.assertEqual(shown[-1], {'101': 0, '102': 1, '103': 2})
            self.assertTrue(ps.was_read(got['101']))
            self.assertEqual({h['chats_unread'] for h in got.values()}, {2}, 'words he typed about anything still count every chat')

    def test_newest_chat_is_published_before_an_older_unread_chat(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root/'old.jsonl', root/'new.jsonl'
            old.touch()
            new.touch()
            os.utime(old, (10, 10))
            os.utime(new, (20, 20))
            seen, checkpoints, clock = [], [], [0]
            def turns(path, backlog, **options):
                seen.append(path.name)
                clock[0] += 5.1
                return [(NOW.isoformat(), str(root), 'Can #101 retain the choice?',
                         {'101': ['Yes. The choice is retained.']})]
            with patch.object(ps, 'repo_transcripts', return_value=[old, new]), \
                    patch.object(ps, 'transcript_turns', side_effect=turns), \
                    patch.object(ps, 'prompt_prs', return_value={'101'}), \
                    patch.object(ps.time, 'monotonic', side_effect=lambda: clock[0]):
                ps.transcript_history([root], {'101'}, progress=lambda rows, unread, **info: checkpoints.append(
                    (list(seen), unread, rows['101'][0]['a'])))
            self.assertEqual(checkpoints[0], (['new.jsonl'], 1, 'Yes. The choice is retained.'))
            self.assertEqual(checkpoints[-1][1], 0)

    def test_one_cold_chat_longer_than_budget_stays_unread_and_refresh_completes(self):
        import tempfile, obligations, decision_ledger, transcript_index, typed_messages
        data, facts = self.data()
        clock, chunks = [100], []
        streams = Mock()
        streams.lines.return_value = []
        def cold_chunk(*unused):
            clock[0] += 6  # one cold index chunk exceeds the five seconds left for chats
            chunks.append(clock[0])
            return ps._turn_init(), streams, len(chunks) == 1
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chat = root/'cold.jsonl'
            chat.touch()
            with patch.object(ps, 'saved_facts', return_value=None), \
                    patch.object(ps, 'facts_path', return_value=root/'view.json'), \
                    patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo'), \
                    patch.object(decision_ledger, 'policy_roots', return_value=[root]), \
                    patch.object(obligations, 'needs_projection', return_value=([], False, {}, {}, [])), \
                    patch.object(obligations, '_ledger_text', return_value=''), \
                    patch.object(obligations, 'ledger_asks', return_value=[]), \
                    patch.object(obligations, 'store_state', return_value=({}, {})), \
                    patch.object(ps, 'decision_history', return_value={}), \
                    patch.object(ps, 'readiness_evidence', return_value={}), \
                    patch.object(ps, 'repo_transcripts', return_value=[chat]), \
                    patch.object(typed_messages, '_transcript_index', return_value=transcript_index), \
                    patch.object(transcript_index, '_fold_chunk', side_effect=cold_chunk), \
                    patch.object(ps.time, 'monotonic', side_effect=lambda: clock[0]):
                result = ps.full_orchestrator_facts(root, data, 120, deadline=115)
            self.assertEqual(result['history']['1']['unread'], 1)
            self.assertEqual(len(chunks), 1, 'a deferred fold must resume its saved chunk on a later refresh')
            saved = json.loads((root/'view.json').read_text())
            self.assertEqual(saved['phase'], 'complete')
            self.assertIsNotNone(saved['refresh_end_at'])

    def test_named_table_is_exempt_but_other_long_reply_and_current_choice_still_fail(self):
        import reply_shape, obligations
        data, facts = self.data()
        facts['history']['1']['questions'] = [dict(q='Does this need your decision?', a='No.', at=1)]
        Path(os.environ['PR_STATUS_PRINTS']).unlink(missing_ok=True)
        table = self.table(data, facts)
        said = 'Nothing needed from you.\n\n'+table
        self.assertEqual(reply_shape.problems(said), {})
        payload = dict(session_id='fixture', transcript_path='')
        with patch.dict(os.environ, {'AGENT_DELEGATED_WORKER': '0'}), \
                patch.object(obligations, 'ran_pr_status_this_turn', return_value=True):
            self.assertEqual(obligations.status_reply_reason(said, payload), '')
            self.assertIn('question', obligations.status_reply_reason(said+'\n#1 needs your decision.', payload))
            self.assertIn('question', obligations.status_reply_reason(said.replace(ps.GLANCE_HEADER,
                '| PR | Some other questions | Reply |'), payload))
        with patch.dict(os.environ, {'AGENT_DELEGATED_WORKER': '0'}), \
                patch.object(obligations, 'ran_pr_status_this_turn', return_value=False):
            self.assertIn('pr_status.py run', obligations.status_reply_reason(said, payload))
        self.assertIn('long', reply_shape.problems('Nothing needed from you. '+('many words '*200)))

    def test_single_pr_and_session_status_do_not_overwrite_full_saved_inventory(self):
        import argparse, contextlib, io, sys, tempfile
        data, facts = self.data()
        subset = dict(data, prs=[pr(101)], authored_open=[101])
        with tempfile.TemporaryDirectory() as tmp, patch.object(ps, 'facts_path', return_value=Path(tmp)/'view.json'), \
                patch('monitoring_only.origin_slug', return_value='org/repo'), \
                patch('obligations._repo_url', return_value='https://github.com/org/repo'):
            root = Path(tmp)
            ps.save_facts(root, data, facts)
            before = ps.facts_path(root).read_bytes()
            for scope in (['--pr', '101'], []):
                with patch.object(sys, 'argv', ['pr_status.py', '--root', str(root)]+scope), \
                        patch.object(ps, 'collect', return_value=subset), \
                        patch.object(ps, 'orchestrator_facts', return_value=facts), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(ps.main(), 0)
                self.assertEqual(ps.facts_path(root).read_bytes(), before)
            output = io.StringIO()
            args = argparse.Namespace(root=root, snapshot=None, repo=None, gh='gh', history_seconds=120)
            with patch.object(ps, 'collect', return_value=data), patch.object(ps, 'record_qa'), \
                    patch.object(ps, 'refresh_facts_in_background'), contextlib.redirect_stdout(output):
                self.assertEqual(ps.fast_orchestrator(args), 0)
            self.assertEqual(len(re.findall(r'(?m)^\| \[PR #', ps.split_glance_table(output.getvalue())[0])), len(data['prs']))

    def test_merge_reply_needs_live_matching_head_complete_recent_saved_facts_and_original_gate(self):
        import copy
        data, facts = self.data()
        saved = dict(snapshot=copy.deepcopy(data), facts=facts, questions_at=time.time(),
                     phase='complete', refresh_end_at=time.time())
        table = self.table(data, ps.cached_projection(data, saved, live=True))
        self.assertIn('merge #3', next(l for l in table.splitlines() if l.startswith('| [PR #3 ')))
        variants = [(dict(saved, phase='actions'), True), (dict(saved, refresh_end_at=time.time()-601), True),
                    (saved, False)]
        for candidate, live in variants:
            table = self.table(data, ps.cached_projection(data, candidate, live=live))
            row = next(l for l in table.splitlines() if l.startswith('| [PR #3 '))
            self.assertIn('its proof is being checked again', row)
            self.assertNotIn('merge #3', row)
        data['prs'][2]['commits']['nodes'][0]['commit']['statusCheckRollup']['state'] = 'FAILURE'
        table = self.table(data, ps.cached_projection(data, saved, live=True))
        self.assertNotIn('merge #3', table)
        self.assertEqual(columns(next(l for l in table.splitlines() if l.startswith('| [PR #3 ')))[1:], ('checks fail', 'no time yet'))

    def test_chat_budget_reserves_ten_seconds_inside_the_existing_refresh_deadline(self):
        import obligations, decision_ledger
        data, facts = self.data()
        with patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo'), \
                patch.object(decision_ledger, 'policy_roots', return_value=[Path('.')]), \
                patch.object(obligations, 'needs_projection', return_value=([], False, {}, {}, [])), \
                patch.object(ps, 'readiness_evidence', return_value={}), \
                patch.object(ps, 'pr_context', return_value={}) as history, patch.object(ps.time, 'monotonic', return_value=100):
            for deadline, budget in ((115, 5), (105, 0)):
                ps.orchestrator_facts(Path('.'), data, 120, history_deadline=deadline)
                self.assertEqual(history.call_args.kwargs['history_budget'], budget)
                self.assertNotIn('viewer', history.call_args.kwargs, 'the detailed groups retain other authors')

    def test_progress_writes_are_throttled_and_zero_budget_is_unread(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root/'chat.jsonl'
            path.touch()
            with patch.object(ps, 'repo_transcripts', return_value=[path]*100), \
                    patch.object(ps, 'transcript_turns', return_value=[]), \
                    patch.object(ps.time, 'monotonic', return_value=100):
                progress = Mock()
                ps.transcript_history([root], {'101'}, budget=60, progress=progress)
                self.assertEqual(progress.call_count, 1, 'only the ending write is due within five seconds')
                rows, unread = ps.transcript_history([root], {'101'}, budget=0, progress=Mock())
                self.assertEqual(unread, 100)

    def test_dictated_sentence_cuts_at_two_hundred_characters_without_rewording(self):
        original = 'can this retain the saved choice '*50
        shortened = ps.sentence_excerpt(original)
        self.assertLessEqual(len(shortened), 201)
        self.assertTrue(shortened.endswith('…'))
        self.assertTrue(original.startswith(shortened[:-1]))
        self.assertNotEqual(shortened[-2], ' ')

    def test_known_questions_do_not_repeat_unread_label_and_chat_count_is_below_table(self):
        data, facts = self.data()
        facts['history']['1'] = dict(questions=[dict(q='Does the choice stay?', a='Yes.', at=1)], unread=23)
        answer = ps.render_orchestrator(data, facts)
        table, rest = ps.split_glance_table(answer)
        row = next(l for l in table.splitlines() if l.startswith('| [PR #1 '))
        self.assertNotIn('not read yet', row)
        self.assertIn('23 chats not read yet.', rest)

    def test_failed_save_is_logged_once_without_losing_the_answer(self):
        import contextlib, io
        data, facts = self.data()
        output = io.StringIO()
        with patch.object(ps, 'saved_facts', return_value=None), \
                patch.object(ps, 'save_facts', side_effect=OSError('disk full')) as save, \
                patch.object(ps, 'orchestrator_facts', return_value=facts), contextlib.redirect_stderr(output):
            result = ps.full_orchestrator_facts(Path('.'), data, 120)
        self.assertEqual(save.call_count, 1)
        self.assertIn('could not be saved', output.getvalue())
        self.assertTrue(ps.render_orchestrator(data, result).startswith('**1. Needs you: '))

    def test_partial_questions_preserve_fresh_findings_changes_and_resolutions(self):
        import tempfile
        data, old = self.data()
        old['history']['3'] = dict(questions=[dict(q='Does the choice stay?', a='Yes.', at=1)],
            findings=[dict(title='old finding', state='pending', resolved=False)], change='old change', unread=1)
        saved = dict(snapshot=data, facts=old, questions_at=time.time(), phase='complete', refresh_end_at=time.time())
        with tempfile.TemporaryDirectory() as tmp, patch.object(ps, 'facts_path', return_value=Path(tmp)/'view.json'), \
                patch.object(ps, 'saved_facts', return_value=saved):
            for findings in ([dict(title='new finding', state='pending', resolved=False)], []):
                fresh = dict(old, history={'3': dict(questions=[], findings=findings, change='new change', unread=1)})
                with patch.object(ps, 'orchestrator_facts', return_value=fresh):
                    result = ps.full_orchestrator_facts(Path(tmp), data, 120)
                context = result['history']['3']
                self.assertEqual(context['findings'], findings)
                self.assertEqual(context['change'], 'new change')
                self.assertEqual(context['questions'][0]['q'], 'Does the choice stay?')
                table = self.table(data, result)
                row = next(l for l in table.splitlines() if l.startswith('| [PR #3 '))
                self.assertEqual('merge #3' in row, not findings)

    def test_merged_pr_history_is_removed_from_projection_and_saved_state(self):
        import tempfile
        data, facts = self.data()
        facts['history']['99'] = dict(questions=[], unread=700)
        saved = dict(snapshot=data, facts=facts, questions_at=time.time())
        projected = ps.cached_projection(data, saved, live=True)
        self.assertNotIn('99', projected['history'])
        self.assertNotIn('700 chats', ps.render_orchestrator(data, projected))
        with tempfile.TemporaryDirectory() as tmp, patch.object(ps, 'facts_path', return_value=Path(tmp)/'view.json'):
            ps.save_facts(Path(tmp), data, facts)
            self.assertNotIn('99', json.loads((Path(tmp)/'view.json').read_text())['facts']['history'])

    def test_partial_refresh_keeps_the_last_complete_private_file(self):
        import tempfile
        data, facts = self.data()
        with tempfile.TemporaryDirectory() as tmp, patch.object(ps, 'facts_path', return_value=Path(tmp)/'view.json'), \
                patch('monitoring_only.origin_slug', return_value='org/repo'):
            root = Path(tmp)
            ps.save_facts(root, data, facts)
            complete = root/'view.complete.json'
            self.assertTrue(complete.is_file(), 'a partial refresh needs the last complete facts beside it')
            before = complete.read_bytes()
            ps.save_facts(root, data, dict(facts, history={}), phase='list')
            self.assertEqual(complete.read_bytes(), before)
            self.assertEqual(complete.stat().st_mode & 0o777, 0o600)
            saved = ps.saved_facts(root)
            self.assertEqual(saved['phase'], 'list')
            self.assertEqual(saved['last_complete']['phase'], 'complete')

    def test_every_action_kind_requires_the_same_fresh_complete_live_head(self):
        import copy
        data, facts = self.data()
        for kind, replies in (('decision', ['keep #2', 'remove #2']), ('feedback', ['inspect #2']),
                              ('close', ['close #2']), ('merge', ['merge #2'])):
            facts['actions']['2'].update(kind=kind, replies=replies)
            saved = dict(snapshot=copy.deepcopy(data), facts=facts, phase='complete',
                         refresh_end_at=time.time(), questions_at=time.time())
            projected = ps.cached_projection(data, saved, live=True)
            self.assertEqual(projected['actions']['2']['replies'], replies)
            for candidate, live in ((dict(saved, refresh_end_at=time.time()-601), True), (saved, False),
                                    (dict(saved, phase='actions'), True)):
                projected = ps.cached_projection(data, candidate, live=live)
                self.assertNotIn('2', projected['actions'])
                row = next(l for l in self.table(data, projected).splitlines() if l.startswith('| [PR #2 '))
                self.assertIn('its proof is being checked again', row)

    def test_expired_ready_report_says_refreshing_without_an_explicit_action(self):
        import copy
        data, facts = self.data()
        data['prs'][2]['headRefOid'] = 'abc1234ef'
        facts['actions'] = {}
        facts['ready'] = {'3': {('report', 'abc1234')}}
        saved = dict(snapshot=copy.deepcopy(data), facts=facts, phase='complete',
                     refresh_end_at=time.time()-601, questions_at=time.time())
        row = next(l for l in self.table(data, ps.cached_projection(data, saved, live=True)).splitlines()
                   if l.startswith('| [PR #3 '))
        self.assertIn('its proof is being checked again', row)
        self.assertNotIn('merge #3', row)

    def test_native_decision_and_intent_writers_invalidate_only_new_appended_input(self):
        import decision_ledger
        data, facts = self.data()
        with native_ledger_fixture() as (root, write_ask):
            for action in ('hold', 'merge'):
                saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root])),
                             phase='complete', refresh_end_at=time.time())
                decision_ledger.append(root, dict(t='decision', id=action, action=action, pr='3',
                                       ts='2026-12-01T00:00:00+00:00'))
                self.assertEqual(ps.local_changes_since_save(root, saved, data), {'3'})
            for text in ('keep #3', 'make the label clearer on #3'):
                saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root])),
                             phase='complete', refresh_end_at=time.time())
                write_ask(text, at=time.time()-86400)
                changed = ps.local_changes_since_save(root, saved, data)
                self.assertEqual(changed, {'3'})
                self.assertNotIn('3', ps.cached_projection(data, saved, live=True, changed=changed)['actions'])

    def test_a_view_that_an_older_version_saved_still_prints_its_tables(self):
        import argparse, decision_ledger, io
        data, facts = self.data()
        with native_ledger_fixture() as (root, write_ask):
            decision_ledger.append(root, dict(t='decision', id='x', action='hold', pr='3', ts='2026-12-01T00:00:00+00:00'))
            old = [{k: v for k, v in row.items() if k != 'last'} for row in ps.ledger_positions([root])]  # as saved before 27 Dec 2026
            saved = dict(snapshot=data, facts=dict(facts, ledger_positions=old), phase='complete', refresh_end_at=time.time(), questions_at=time.time())
            with self.assertRaises(KeyError):
                ps.local_changes_since_save(root, saved, data)
            args = argparse.Namespace(root=root, snapshot=None, repo=None, gh='gh', history_seconds=120, details=False)
            with patch.object(ps, 'saved_facts', return_value=saved), patch.object(ps, 'collect', return_value=data), \
                    patch.object(ps, 'refresh_facts_in_background'), patch.object(ps, 'record_qa'), contextlib.redirect_stdout(io.StringIO()) as said:
                self.assertEqual(ps.fast_orchestrator(args), 0)
            self.assertIn('[PR #3 ', said.getvalue())
            self.assertNotIn('could not be rendered', said.getvalue())

    def test_native_input_appended_during_projection_uses_its_position_not_its_old_stamp(self):
        import obligations, decision_ledger
        data, facts = self.data()
        with native_ledger_fixture() as (root, write_ask):
            def projection(*unused, **options):
                write_ask('keep #3', at=time.time()-86400)
                decision_ledger.append(root, dict(t='decision', id='delayed', action='hold', pr='2',
                                       ts='2026-12-01T00:00:00+00:00'))
                return [], False, {}, {}, []
            with patch.object(decision_ledger, 'policy_roots', return_value=[root]), \
                    patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo'), \
                    patch.object(obligations, 'needs_projection', side_effect=projection), \
                    patch.object(ps, 'pr_context', return_value={}), patch.object(ps, 'readiness_evidence', return_value={}):
                fresh = ps.orchestrator_facts(root, data)
            saved = dict(snapshot=data, facts=fresh, phase='complete', refresh_end_at=time.time())
            self.assertEqual(ps.local_changes_since_save(root, saved, data), {'2', '3'})

    def test_non_pr_actions_remain_visible_but_stale_reply_words_do_not(self):
        data, facts = self.data()
        facts['other_actions'] = [dict(target='Account choice', link='https://example.com/choice',
            detail='Choose the account label', replies=['keep label', 'remove label'])]
        saved = dict(snapshot=data, facts=facts, phase='complete', questions_at=time.time(), refresh_end_at=time.time())
        answer = ps.render_orchestrator(data, ps.cached_projection(data, saved, live=True))
        self.assertIn('keep label', answer)
        saved['refresh_end_at'] -= 601
        answer = ps.render_orchestrator(data, ps.cached_projection(data, saved, live=True))
        self.assertIn('Account choice', answer)
        self.assertIn('being refreshed', answer)
        self.assertNotIn('keep label', answer)

    def test_question_link_targets_never_enter_displayed_or_checked_words(self):
        data, facts = self.data()
        for target in ('https://example.com/?token=fixture', 'https://example.com/?%74oken%3Dfixture'):
            raw = f'Can #101 retain [this choice]({target})?'
            self.assertEqual(ps.question_for(raw, '101', verbatim=True), 'Can #101 retain this choice?')
            facts['history']['1']['questions'] = [dict(q='Can this choice stay?', verbatim_q=raw, a='Yes.', at=1)]
            answer = ps.render_orchestrator(data, facts)
            self.assertNotIn(target, answer)
            self.assertNotIn('token=fixture', answer)

    def test_whitespace_characters_cannot_break_the_questions_or_detail_rows(self):
        data, facts = self.data()
        for separator in ('\u2028', '\u0085', '\f'):
            facts['history']['1']['questions'] = [dict(q='Does'+separator+'this choice stay?', a='Yes.', at=1)]
            answer = ps.render_orchestrator(data, facts)
            self.assertNotIn(separator, answer)
            self.assertIn('Does this choice stay?', answer)
            ps.verify_answer(data, answer, require_glance=True)

    def test_render_failure_still_starts_one_refresh(self):
        import argparse, contextlib, io
        data, facts = self.data()
        args = argparse.Namespace(root=Path('.'), snapshot=None, repo=None, gh='gh', history_seconds=120)
        saved = dict(snapshot=data, facts=facts, questions_at=time.time())
        with patch.object(ps, 'saved_facts', return_value=saved), patch.object(ps, 'collect', return_value=data), \
                patch.object(ps, 'render_orchestrator', side_effect=ValueError('broken cached row')), \
                patch.object(ps, 'refresh_facts_in_background') as refresh, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ps.fast_orchestrator(args), 1)
        refresh.assert_called_once()

    def test_typed_question_survives_same_login_comment_with_the_same_words(self):
        data, facts = self.data()
        native = dict(q='Does this choice stay?', a='The native answer.', at=1, source='session')
        comment = dict(native, a='The comment answer.', at=2, source='PR comment', author='owner')
        facts['history']['1'] = ps.merge_history(dict(questions=[]), [native], [], [comment])
        table, details = ps.split_glance_table(ps.render_orchestrator(data, facts))
        self.assertIn('The native answer.', table)
        self.assertNotIn('The comment answer.', table)
        self.assertIn('The comment answer.', details)

    def test_old_open_question_is_shown_beside_the_answered_questions(self):
        data, facts = self.data()
        facts['history']['20']['questions'] = [dict(q=f'Can choice {n} stay?', a='Yes.' if n > 1 else '', at=n)
                                                for n in range(1, 6)]
        row = next(l for l in self.table(data, facts).splitlines() if l.startswith('| [PR #20 '))
        for n in range(1, 6):
            self.assertIn(f'choice {n}', row)
        self.assertIn('choice 1 stay?<br>→ **not answered yet**', row)

    def test_question_clock_keeps_actual_read_time_and_adds_date_when_not_today(self):
        import tempfile
        data, facts = self.data()
        stamp = time.time()-86400
        context = dict(questions=[], findings=[], unread=0, questions_at=stamp)
        fresh = dict(facts, history={'3': context})
        def finished(*unused, progress, **options):
            progress(fresh, 'chats')
            return fresh
        with tempfile.TemporaryDirectory() as tmp, patch.object(ps, 'facts_path', return_value=Path(tmp)/'view.json'), \
                patch.object(ps, 'saved_facts', return_value=None), patch.object(ps, 'orchestrator_facts', side_effect=finished):
            result = ps.full_orchestrator_facts(Path(tmp), data, 120)
            saved = json.loads((Path(tmp)/'view.json').read_text())
        self.assertEqual(saved['questions_at'], stamp)
        projected = ps.cached_projection(data, saved, live=False)
        self.assertIn('Questions as of '+datetime.fromtimestamp(stamp).astimezone().strftime('%d %b %H:%M'),
                      ps.render_orchestrator(data, projected))

    def test_quick_list_combines_repository_identity_without_dropping_viewer_or_origin_checks(self):
        with quick_inventory_fixture() as (calls, records, events, steps):
            data = ps.collect('gh', Path('/fixture'), None, [], NOW, authored_only=True, inventory_only=True,
                              deadline=time.monotonic()+3)
        self.assertEqual(data['authored_open'], [101])
        self.assertEqual((data['prs'][0]['effect'], 'body' in data['prs'][0]), (3, False), 'the one number is kept, the text is not')
        self.assertEqual([p['number'] for p in data['others']['nodes']], [7], 'other people come in the same call')
        self.assertIn('is:open -author:owner', ' '.join(map(str, calls.call_args_list[-1].args[0])))
        self.assertEqual([step['phase'] for step in steps], ['named profile', 'verified viewer', 'inventory'])
        self.assertEqual(calls.call_count, 3)
        for changes in (dict(viewer='other'), dict(repo='other/repo')):
            with quick_inventory_fixture(**changes), self.assertRaises(RuntimeError):
                ps.collect('gh', Path('/fixture'), None, [], NOW, authored_only=True, inventory_only=True,
                           deadline=time.monotonic()+3)

    def test_short_list_timeout_is_deferred_not_a_failed_route(self):
        with quick_inventory_fixture(timeout=True) as (calls, records, events, steps), \
                self.assertRaises(ps.subprocess.TimeoutExpired):
            ps.collect('gh', Path('/fixture'), None, [], NOW, authored_only=True, inventory_only=True,
                       deadline=time.monotonic()+3)
        self.assertFalse(any(call.args[2] == 'fail' for call in records.call_args_list))
        event = events.call_args.args[0][0]
        self.assertEqual({key: event[key] for key in ('t', 'outcome', 'provider', 'route')},
                         dict(t='pr-status-list', outcome='deferred', provider='github', route='fixture'))
        self.assertIn('at', event, 'native outcomes need a timestamp to survive the log age filter')

    def test_normal_route_timeouts_still_fail_and_write_routes_cannot_defer(self):
        import guarded_rollback as gr
        with quick_inventory_fixture(timeout=True) as (calls, records, events, steps):
            route = gr.github('/fixture', 'github.read')
            with self.assertRaises(ps.subprocess.TimeoutExpired):
                route.graphql('query { viewer { login } }')
            self.assertTrue(any(call.args[2] == 'fail' for call in records.call_args_list))
            events.assert_not_called()
        with self.assertRaises(ValueError):
            gr.github('/fixture', 'github.write', advisory_timeout=True)

    def test_long_ordinary_link_targets_are_not_unnamed_secrets(self):
        data, facts = self.data()
        links = ['https://github.com/org/repo/pull/101/files#diff-'+'a'*64,
                 'https://github.com/org/repo/commit/'+'b'*40,
                 'https://example.com/tickets/'+'c'*70]
        for target in links:
            question = f'Can #101 retain [this choice]({target})?'
            self.assertEqual(ps.question_for(question, '101', verbatim=True), 'Can #101 retain this choice?')
            answer = ps.answer_for(f'Yes. See [the checked change]({target}).', '101', True)
            self.assertIn('the checked change', answer)
            facts['history']['1']['questions'] = [dict(q='Can this choice stay?', verbatim_q=question, a=answer, at=1)]
            table = self.table(data, facts)
            self.assertIn('this choice', table)
            self.assertNotIn(target, table)
        self.assertEqual(ps.plain_line('x'*45), '', 'the non-link forty-character check remains')

    def test_bare_urls_show_only_their_host_and_pr_urls_keep_the_number(self):
        data, facts = self.data()
        targets = ['https://github.com/org/repo/commit/'+'b'*40,
                   'https://example.com/tickets/'+'c'*70,
                   'https://example.com/?sig='+'s'*43,
                   'https://hooks.example.com/services/'+'w'*43,
                   'https://share.example.com/'+'r'*43]
        for target in targets:
            question = 'Can this choice use '+target+'?'
            facts['history']['1']['questions'] = [dict(q='Can this choice stay?', verbatim_q=question,
                                                       a='Yes. See '+target, at=1)]
            table = self.table(data, facts)
            self.assertIn('Can this choice use ', table)
            self.assertNotIn(target, table)
            self.assertNotIn('/services/', table)
            self.assertNotIn('?sig=', table)
            self.assertIn(__import__('urllib.parse', fromlist=['urlsplit']).urlsplit(target).hostname, table)
        self.assertEqual(ps.plain_line('See https://github.com/org/repo/pull/101.'), 'See #101.')
        for text in ('token=fixture', 'api_key=fixture', 'password=fixture', 'x'*40):
            self.assertEqual(ps.plain_line(text), '')

    def test_native_ledger_question_with_a_long_link_keeps_its_words_without_the_target(self):
        import obligations
        target = 'https://github.com/org/repo/pull/101/files#diff-'+'a'*64
        with native_ledger_fixture() as (root, write_ask):
            write_ask(f'Does #3 retain [these files]({target})?')
            with patch.object(obligations, 'store_state', return_value=({}, {})), \
                    patch.object(ps, 'history_source', return_value=(None, False)), \
                    patch.object(ps, 'decision_history', return_value={}):
                context = ps.pr_context([root], [3])['3']
            self.assertEqual(context['questions'][0]['q'], 'Does #3 retain these files?')
            self.assertNotIn(target, json.dumps(context))

    def test_status_questions_preserve_replies_but_an_unnumbered_order_invalidates_them(self):
        data, facts = self.data()
        with native_ledger_fixture() as (root, write_ask):
            for question in ('what can i merge now?', 'ok show my q and as'):
                saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root])),
                             phase='complete', refresh_end_at=time.time())
                write_ask(question)
                self.assertEqual(ps.local_changes_since_save(root, saved, data), set())
            facts['actions']['2']['replies'] = ['show my chosen label']
            for order in ('merge the ready changes', 'what can i merge now? then merge all', 'show my chosen label'):
                saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root])),
                             phase='complete', refresh_end_at=time.time())
                write_ask(order)
                self.assertEqual(ps.local_changes_since_save(root, saved, data),
                                 {str(pr['number']) for pr in data['prs']} | {''})

    def test_show_my_is_only_a_local_table_question_and_header_work_stays_actionable(self):
        import obligations
        requests = ('show my name in the header', 'show my balance in the menu', 'show my avatar beside the title')
        for request in requests:
            self.assertFalse(obligations.question_only(request))
        self.assertFalse(obligations.question_only('ok show my q and as'))
        data, facts = self.data()
        with native_ledger_fixture() as (root, write_ask):
            for question in ('ok show my q and as', 'show my questions and answers', 'please show my q&as?',
                             'show my questions', 'show my answers', 'show my prs', 'show my status'):
                saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root])),
                             phase='complete', refresh_end_at=time.time())
                write_ask(question)
                self.assertEqual(ps.local_changes_since_save(root, saved, data), set())
            for request in requests:
                saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root])),
                             phase='complete', refresh_end_at=time.time())
                write_ask(request+' for #3')
                self.assertEqual(ps.local_changes_since_save(root, saved, data), {'3'})
            facts['actions']['2']['replies'] = ['show my q and as']
            for order in ('show my q and as', 'ok show my q and as then merge all'):
                saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root])),
                             phase='complete', refresh_end_at=time.time())
                write_ask(order)
                self.assertEqual(ps.local_changes_since_save(root, saved, data),
                                 {str(pr['number']) for pr in data['prs']} | {''})

    def test_worker_listing_timeout_is_not_verified_instead_of_nothing_or_a_refresh_loop(self):
        import obligations, decision_ledger, machine_allocator
        data, facts = self.data()
        data['prs'][2]['headRefOid'] = 'abc1234ef'
        row = dict(id='waiting-merge', pr='3', owner='simon', session='fixture', root='/fixture',
                   needs_you=dict(kind='merge', head='abc1234ef', ready_at=time.time()-1))
        reader = obligations.GithubReader(Path('/fixture'), time.monotonic()+20)
        payload = json.dumps(dict(data=dict(viewer=dict(login='owner'), repository={'p3': data['prs'][2]})))
        with patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo'), \
                patch.object(obligations, 'ObligationSnapshot', return_value=reader), \
                patch.object(reader, 'github_read', return_value=payload), \
                patch.object(decision_ledger, 'policy_states', return_value={}), \
                patch('monitoring_only.spec_for', return_value=(None, None)), \
                patch.object(machine_allocator, 'run_hc', side_effect=ps.subprocess.TimeoutExpired('hc ls', 3)) as listing:
            cache = obligations.needs_observations(Path('/fixture'), 'fixture', [row], inventory=[3])
        self.assertIsNone(cache['workers'])
        ready, unknown = obligations.eligible_needs([row], [], cache, [], time.time(), include_head=True)
        self.assertEqual(ready, [])
        self.assertTrue(unknown)
        fresh = dict(facts, actions={}, unknown=unknown, workers_missing=cache['workers'] is None)
        saved = dict(snapshot=data, facts=fresh, phase='complete', refresh_end_at=time.time())
        table = self.table(data, ps.cached_projection(data, saved, live=True))
        output = next(line for line in table.splitlines() if line.startswith('| [PR #3 '))
        self.assertTrue(output.endswith('; not verified | no time yet |'), output)
        self.assertNotIn('merge #3', output)
        listing.assert_called_once()

    def test_one_unknown_handback_keeps_another_checked_ready_reply_and_unrelated_nothing(self):
        import obligations, decision_ledger, tempfile
        data, facts = self.data()
        data['prs'][2]['headRefOid'] = 'abc1234ef'
        now = time.time()
        row = dict(id='unverified-four', pr='4', owner='simon', session='fixture', root='/fixture',
                   needs_you=dict(kind='merge', head='abc', ready_at=now-1))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo'), \
                    patch.object(obligations, 'context_directory', return_value=root/'context'), \
                    patch.object(obligations, 'needs_candidates', return_value=([row], [])), \
                    patch.object(obligations, 'needs_observations', return_value=dict(at=now, workers=[], prs={})), \
                    patch.object(obligations, 'current_claims', return_value=set()), \
                    patch.object(decision_ledger, 'status_decisions', return_value=[]), \
                    patch.object(decision_ledger, 'policy_roots', return_value=[root]), \
                    patch.object(ps, 'ledger_positions', return_value=[]), \
                    patch.object(ps, 'pr_context', return_value={str(p['number']): dict(questions=[], findings=[], unread=0)
                                                                 for p in data['prs']}), \
                    patch.object(ps, 'readiness_evidence', return_value={'3': {('report', 'abc1234')}}):
                fresh = ps.orchestrator_facts(root, data)
        self.assertEqual(fresh['actions'], {})
        self.assertTrue(fresh['unknown'])
        saved = dict(snapshot=data, facts=fresh, phase='complete', refresh_end_at=now)
        table = self.table(data, ps.cached_projection(data, saved, live=True))
        rows = {n: next(line for line in table.splitlines() if line.startswith('| [PR #'+n+' '))
                for n in ('1', '3', '4', '6')}
        self.assertIn('merge #3', rows['3'])
        self.assertEqual(columns(rows['3'])[1:], ('**Merge it now?**<br>‘merge #3’: goes live once its checks pass',))
        self.assertTrue(rows['4'].endswith('; not verified | no time yet |'))
        self.assertTrue(rows['1'].endswith('| newest version not proven yet | no time yet |'))
        self.assertTrue(rows['6'].endswith('| checks fail | no time yet |'))
        no_checks = json.loads(json.dumps(data))
        no_checks['prs'][3]['commits']['nodes'][0]['commit']['statusCheckRollup'] = None
        four = next(line for line in self.table(no_checks, ps.cached_projection(no_checks, saved, live=True)).splitlines()
                    if line.startswith('| [PR #4 '))
        self.assertTrue(four.endswith('| no checks seen; not verified | no time yet |'), 'a handback on a PR without checks is unknown, not nothing')
        for mutate, end in ((lambda pr: pr.update(isDraft=True), '| draft | no time yet |'),
                (lambda pr: pr['commits']['nodes'][0]['commit']['statusCheckRollup'].update(state='FAILURE'), '| checks fail | no time yet |'),
                (lambda pr: pr.update(autoMergeRequest={'enabledAt': 'fixture'}), '| in the merge queue | no time yet |')):
            changed = json.loads(json.dumps(data))
            mutate(changed['prs'][3])
            table = self.table(changed, ps.cached_projection(changed, saved, live=True))
            fourth = next(line for line in table.splitlines() if line.startswith('| [PR #4 '))
            self.assertTrue(fourth.endswith(end), fourth)
        # His merge word with a condition of its own is no plain order: its row says what to prove, his newer word ends it.
        word = lambda at, **more: dict(dict(id='w', pr='4', action='merge', status='pending', ts=at, quote="if this doesn't regress the page then merge #4"), **more)  # noqa: E731
        kept = word('2026-12-01T00:00:00+00:00', condition='when_ready', condition_text="if this doesn't regress the page")
        for rows, shown in (([kept], True), ([kept, word('2026-12-02T00:00:00+00:00', condition='now', quote='merge #4')], False), ([dict(kept, status='executed')], False)):
            with patch.object(decision_ledger, 'status_decisions', return_value=rows):
                facts = json.loads(json.dumps(saved['facts'], default=list))
                facts['history'] = {**(facts.get('history') or {}), '4': {'decisions': ps.decision_history([root], ['4'])['4']}}
            table = self.table(data, dict(saved['facts'], history=facts['history']))
            fourth = next(line for line in table.splitlines() if line.startswith('| [PR #4 '))
            self.assertEqual("| conditional, prove first: if this doesn't regress the page; newest version" in fourth, shown, fourth)

    def test_gone_worktree_keeps_policy_closed_and_prints_its_recovery_without_pruning(self):
        import tempfile, decision_ledger, obligations
        data, facts = self.data()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gone = root/'gone-worktree'
            listing = b'worktree '+os.fsencode(root)+b'\0worktree '+os.fsencode(gone)+b'\0'
            def origin(path):
                return 'org/repo' if Path(path) == root else ''
            with patch.object(ps, 'facts_path', return_value=root/'view.json'), \
                    patch('monitoring_only.origin_slug', side_effect=origin), \
                    patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo'), \
                    patch.object(decision_ledger, '_run', return_value=ps.subprocess.CompletedProcess([], 0, listing, b'')) as native:
                ps.save_facts(root, data, facts)
                result = ps.full_orchestrator_facts(root, data, 120)
                saved = ps.saved_facts(root)
                projected = ps.cached_projection(data, saved, live=True)
                answer = ps.render_orchestrator(data, projected)
            self.assertTrue(result['source_unavailable'])
            self.assertNotEqual(saved['phase'], 'complete')
            self.assertIn('A worktree folder is gone:', answer)
            self.assertIn('`git worktree prune`', answer)
            self.assertIn('`'+str(root)+'`', answer)
            self.assertTrue(all('prune' not in call.args[0] for call in native.call_args_list))

    def test_every_row_says_refreshing_when_fresh_complete_facts_are_unavailable(self):
        data, facts = self.data()
        # Every PR has a saved reply that waits for its check. A PR without one says nothing (TableContent).
        facts['actions'] = {str(p['number']): dict(kind='merge', head=p['headRefOid'], at=1, replies=[f"merge #{p['number']}"])
                            for p in data['prs']}
        for saved, live in ((None, True), (dict(snapshot=data, facts=facts, phase='complete',
                refresh_end_at=time.time()-601), True), (dict(snapshot=data, facts=facts, phase='complete',
                refresh_end_at=time.time()), False)):
            rows = self.table(data, ps.cached_projection(data, saved, live=live)).splitlines()
            rows = [row for row in rows if row.startswith('| [PR #')]
            self.assertEqual(len(rows), len(data['prs']))
            quiet = {int(re.match(r'\| \[PR #(\d+)', row)[1]) for row in rows if 'being checked again' not in row}
            self.assertLessEqual(quiet, {4, 5}, 'only one that merges by itself says nothing')
            self.assertFalse(any('merge #' in row for row in rows), 'a saved merge word waits for its check')

    def test_policy_and_ledger_read_failure_do_not_replace_last_complete_facts(self):
        import tempfile, decision_ledger, obligations
        data, facts = self.data()
        with tempfile.TemporaryDirectory() as tmp, patch.object(ps, 'facts_path', return_value=Path(tmp)/'view.json'), \
                patch('monitoring_only.origin_slug', return_value='org/repo'), \
                patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo'):
            root = Path(tmp)
            for mode in ('policy', 'ledger'):
                ps.save_facts(root, data, facts, questions_at=123)
                before = (root/'view.complete.json').read_bytes()
                failure = (patch.object(decision_ledger, 'policy_roots', side_effect=decision_ledger.PolicyStateUnavailable('fixture'))
                           if mode == 'policy' else patch.object(ps, 'orchestrator_facts', side_effect=PermissionError('fixture ledger')))
                with failure, contextlib.redirect_stderr(__import__('io').StringIO()):
                    ps.full_orchestrator_facts(root, data, 120)
                current = json.loads((root/'view.json').read_text())
                self.assertNotEqual(current['phase'], 'complete')
                self.assertEqual(current['questions_at'], 123)
                self.assertEqual((root/'view.complete.json').read_bytes(), before)

    def test_replaced_or_truncated_native_ledger_invalidates_saved_action_words(self):
        import obligations, decision_ledger
        data, facts = self.data()
        with native_ledger_fixture() as (root, write_ask):
            write_ask('keep #3')
            path = obligations.ledger_path(root)
            for replacement in (False, True):
                saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root])),
                             phase='complete', refresh_end_at=time.time())
                if replacement:
                    new = path.with_suffix('.replacement')
                    new.write_text('')
                    os.replace(new, path)
                else:
                    path.write_text('')
                self.assertEqual(ps.local_changes_since_save(root, saved, data),
                                 {str(pr['number']) for pr in data['prs']} | {''})
                write_ask('keep #3')

    def test_unbound_bookkeeping_and_nonanswer_asks_do_not_invalidate_all_worktrees(self):
        import decision_ledger
        data, facts = self.data()
        with native_ledger_fixture() as (root, write_ask):
            saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root])),
                         phase='complete', refresh_end_at=time.time())
            for n in range(20):
                decision_ledger.append(root, dict(t='surfaced', id=str(n), pr=''))
            write_ask('what is the status?')
            self.assertEqual(ps.local_changes_since_save(root, saved, data), set())
            write_ask('keep')
            self.assertEqual(ps.local_changes_since_save(root, saved, data),
                             {str(pr['number']) for pr in data['prs']} | {''})

    def test_unbound_native_merge_in_another_recorded_worktree_invalidates_all(self):
        import decision_ledger
        data, facts = self.data()
        with native_ledger_fixture() as (root, write_ask):
            other = root.parent/'other-worktree'
            other.mkdir()
            saved = dict(snapshot=data, facts=dict(facts, ledger_positions=ps.ledger_positions([root, other])),
                         phase='complete', refresh_end_at=time.time())
            decision_ledger.append(other, dict(t='decision', id='global', action='merge', pr='',
                                              target_text='all ready changes'))
            self.assertEqual(ps.local_changes_since_save(root, saved, data),
                             {str(pr['number']) for pr in data['prs']} | {''})


class TableContent(unittest.TestCase):
    """2026-12-24: the table was fast and its words were wrong. The PR numbers are the ones measured that day."""
    LINK = 'https://github.com/org/repo/pull/'

    def setUp(self):
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.root = Path(tmp.name)/'home', (Path(tmp.name)/'repo').resolve()
        self.reports = self.home/'.local/state/agents/worker-reports'
        self.reports.mkdir(parents=True)
        self.root.mkdir()
        self.clock = 0
        patcher = patch('pathlib.Path.home', return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        import obligations
        origin = patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo')
        origin.start()
        self.addCleanup(origin.stop)

    def at(self):
        self.clock += 1
        return datetime.fromtimestamp(time.time()-7200+self.clock, timezone.utc).isoformat().replace('+00:00', 'Z')

    def typed(self, text):
        return dict(type='user', timestamp=self.at(), origin=dict(kind='human'), message=dict(role='user', content=text))

    def said(self, text):
        return dict(type='assistant', timestamp=self.at(), message=dict(role='assistant', stop_reason='end_turn',
                                                                       content=[dict(type='text', text=text)]))

    def history(self, *events, wanted):
        import uuid
        sid = str(uuid.uuid4())
        folder = self.home/'.claude/projects'/ps._encoded(self.root)
        folder.mkdir(parents=True, exist_ok=True)
        (folder/(sid+'.jsonl')).write_text(''.join(json.dumps(dict(e, sessionId=sid, cwd=str(self.root)))+'\n' for e in events))
        return ps.transcript_history([self.root], set(wanted), budget=30)[0]

    def later_read(self, since, *events, wanted=('2706', '2757')):
        """What a read of the chats changed since then finds, and how often it asked Git for the repository's name."""
        self.history(*events, wanted=wanted)
        import obligations
        with patch.object(obligations, '_repo_url', return_value='https://github.com/org/repo') as asked:
            return ps.transcript_history([self.root], set(wanted), budget=30, since=since)[0], asked.call_count

    def view(self, *numbers, saved=True, live=True, error=None, state=None, details=False, read_at=None, **facts):
        """The printed answer of a fast call over these PRs, and its exit code."""
        import argparse, io
        data = dict(snapshot(), prs=[dict(pr(n), **(state or {})) for n in numbers], authored_open=list(numbers),
                    review_requested=[], session_prs=[])
        facts = dict(dict(actions={}, other_actions=[], owners={}, orders=[], unknown=False, ready={}, ledger_positions=[],
                          history={str(n): dict(questions=[], unread=0) for n in numbers}), **facts)
        stored = dict(snapshot=json.loads(json.dumps(data)), facts=facts, phase='complete', questions_at=read_at or time.time(),
                      refresh_end_at=time.time()) if saved else None
        began = time.monotonic()
        def collect(*unused, deadline, **options):
            if error and deadline-began < error or not live:
                raise TimeoutError('the list needs more time')
            return data
        output = io.StringIO()
        args = argparse.Namespace(root=self.root, snapshot=None, repo=None, gh='gh', history_seconds=120, details=details)
        with patch.object(ps, 'saved_facts', return_value=stored), patch.object(ps, 'collect', side_effect=collect), \
                patch.object(ps, 'refresh_facts_in_background'), patch.object(ps, 'record_qa'), \
                patch.object(ps, 'local_changes_since_save', return_value=set()), contextlib.redirect_stdout(output):
            code = ps.fast_orchestrator(args)
        return output.getvalue(), code

    def row(self, answer, number):
        return next(l for l in ps.split_glance_table(answer)[0].splitlines() if l.startswith(f'| [PR #{number} '))

    def standing_list(self, name='questions-1.md'):
        path = self.reports/name
        path.write_text(f"""# Open questions

## 1. Ready
| Reply | What it does | Risk | What each reply does | Pick |
|---|---|---|---|---|
| **merge 2706** / **wait for a walk** | [#2706]({self.LINK}2706): drops the old top line for everyone | Not walked yet. After #2684 | **wait for a walk**: a person checks it first | merge 2706 |

## 2. A decision
| Reply | Question | What each reply does | Pick |
|---|---|---|---|
| **layout yes** / changes | [#2684]({self.LINK}2684): do you like this new card? [Picture](https://pics.example/2684.png) | **layout yes**: it is built like this | layout yes |
| **close 1351**, **close 2048** / keep | [#1351]({self.LINK}1351) a sticky button most people already have; [#2048]({self.LINK}2048) a code scan nobody used | | close both |

## 3. Still working on, nothing needed yet
| PR | What is left |
|---|---|
| [#2798]({self.LINK}2798) side card | Checks |
| [#2339]({self.LINK}2339) form test | On hold on your word |

- #2816 lower bar (abc1234): `merge 2816` (rec) / `hold 2816`. Phone check before the merge.

- #2798 which side card should members see? `small card` (rec): one line high / `big card`: with the price. https://pics.example/2798.png
""")
        return path

    def test_a_later_read_takes_only_the_new_words_and_asks_git_once(self):
        """Every message of a changed chat started Git again, old ones too: one table took 101 s (24 Dec 2026)."""
        link = 'https://github.com/org/repo/pull/'
        old = self.typed(f'why does {link}2706 load slowly?')
        answered = self.said(f'[#2706]({link}2706) loads slowly because of the video.')
        waiting = self.typed(f'does {link}2757 change the button?')
        since = ps.obligations_stamp(waiting['timestamp']) + .5
        late = self.said('Yes, one bar is simpler. #2757 is being redesigned now.')
        new = self.typed(f'should {link}2706 wait?')
        found, asked = self.later_read(since, old, answered, waiting, late, new)
        self.assertEqual([row['q'] for row in found['2706']], ['should #2706 wait?'], 'the saved read holds the old one')
        self.assertEqual(len(found['2757']), 1, 'an old question whose answer is new is read again')
        self.assertIn('one bar is simpler', found['2757'][0]['a'])
        self.assertEqual(asked, 1)
        self.assertEqual(len(ps.transcript_history([self.root], {'2706'}, budget=30)[0]['2706']), 2, 'a full read keeps both')

    def test_a_row_without_the_time_of_its_answer_counts_for_two_days(self):
        now = time.time()
        stamp = lambda age: datetime.fromtimestamp(now-age, timezone.utc).isoformat()
        self.assertTrue(ps.changed_since(now, stamp(86400), {'1': ['a']}, None))
        self.assertFalse(ps.changed_since(now, stamp(3*86400), {'1': ['a']}, None))
        self.assertFalse(ps.changed_since(now, stamp(86400), {}, None))
        self.assertFalse(ps.changed_since(now, stamp(86400), {'1': ['a']}, {'1': stamp(3600)}))

    def test_reply_words_come_from_the_standing_list_and_no_words_mean_nothing(self):
        self.standing_list()
        for live in (True, False):  # the words are there even when the live list was too slow
            answer, _ = self.view(2706, 2684, 1351, 2048, 2798, 2339, 2816, 2820, live=live)
            for number, (ask, pick) in {  # the table, and its cell behind his words
                    2706: ('needs', '**Merge it now?**<br>‘merge 2706’ (my pick): goes live once its checks pass<br>‘wait for a walk’: a person checks it first, '
                           'not ready yet: newest version not proven yet'),
                    2684: ('needs', '**Do you like this new card?**<br>Look: Picture<br>‘layout yes’ (my pick): it is built like this<br>'
                           '‘changes’: you say what should change'),
                    1351: ('needs', '**A sticky button most people already have: close it?**<br>‘close 1351’ (my pick): is dropped, members keep what they have now<br>'
                           '‘keep’: stays open and is finished'),
                    2048: ('needs', '**A code scan nobody used: close it?**<br>‘close 2048’ (my pick): is dropped, members keep what they have now<br>'
                           '‘keep’: stays open and is finished'),
                    2816: ('needs', '**Merge it now?**<br>‘merge 2816’ (my pick): goes live once its checks pass<br>‘hold 2816’: stays open, nothing goes live, '
                           'not ready yet: newest version not proven yet'),
                    2798: ('needs', '**Which side card should members see?**<br>Look: picture or page<br>‘small card’ (my pick): one line high<br>‘big card’: with the price'),
                    2339: ('work', 'On hold on your word; newest version not proven yet'), 2820: ('work', 'newest version not proven yet')}.items():
                self.assertEqual((table_of(answer, number), columns(self.row(answer, number))[1]), (ask, pick), number)
            self.assertIn(f'‘[merge 2706]({self.LINK}2706)’', self.row(answer, 2706), 'the reply words are one link')
            self.assertIn('](https://pics.example/2684.png)', self.row(answer, 2684))
            self.assertNotIn('being checked again', ps.split_glance_table(answer)[0])

    def test_reply_words_come_from_the_orchestrators_own_replies_too(self):
        replies = {}
        self.history(self.typed('show me the open work'),
                     self.said('**Your call:** should #2806 go in? I recommend yes. Reply `merge 2806` or `shorter text`.'),
                     self.said('`merge 2806` is still open for you.'),
                     self.said('- `merge 2810` (recommended): it goes in tonight.\n- `hold 2810`: nothing changes.\nRun `gh pr view 2811`.'),
                     self.said('The worker is `card-worker-2811`. Your `merge 2816` is queued.'), wanted=[])
        import uuid
        worker = [self.typed('<hc from="t1">Read and do the brief.</hc>'), self.said('Reply `merge 2820` or `hold 2820`.')]
        self.history(*worker, wanted=[])
        ps.transcript_history([self.root], {'2806'}, budget=30, replies=replies)
        full = {n: row[1:] for n, row in ps.latest_asks(replies['asks']).items()}
        asked = {n: row[:3] for n, row in full.items()}
        self.assertEqual(asked, {'2806': [['merge 2806', 'shorter text'], 'merge 2806', 'Your call: should #2806 go in?'],
                                 '2810': [['merge 2810', 'hold 2810'], 'merge 2810', '']})
        self.assertEqual(full['2810'][3:], ['', {'merge 2810': 'it goes in tonight', 'hold 2810': 'nothing changes'}])
        said = [time.time(), *full['2806'][:4], {'shorter text': 'one line instead of three'}]
        answer, _ = self.view(2806, 2810, 2816, asked={'2806': [*said[:4], '[Both texts](https://pics.example/1.png)', said[-1]]})
        self.assertTrue(columns(self.row(answer, 2806))[1].startswith('**Your call: should #2806 go in?**<br>Look: Both texts<br>‘merge 2806’ (my pick): '), answer)
        self.assertIn('‘shorter text’: one line instead of three', columns(self.row(answer, 2806))[1])
        self.assertEqual(ps.ask_question('Your call on the lower bar:\n- `merge 2816`: it goes live.\n- `hold 2816`: it stays off.', '2816'),
                         'Your call on the lower bar', 'the line above the reply words is the question')

    def test_words_he_already_typed_are_no_longer_open(self):
        listed = self.standing_list()
        since = ps.standing_asks('org/repo')['2684']['since']
        self.assertGreater(since, 0)
        for text, open_still in (('layout yes', False), ('what does layout yes mean?', True), ('merge 2706', True)):
            answer, _ = self.view(2684, typed=[[since+60, text]])
            self.assertEqual('layout yes' in self.row(answer, 2684), open_still, text)
        answer, _ = self.view(2706, orders=['2706'])
        self.assertEqual(table_of(answer, 2706), 'merges')
        listed.write_text(listed.read_text().replace('org/repo', 'org/other'))
        self.assertEqual(ps.standing_asks('org/repo'), {}, 'a list about another repository has other PRs')

    def test_actionable_count_comes_from_the_reply_words(self):
        self.standing_list()
        now = time.time()
        asked = {n: [now, [f'merge {n}', f'hold {n}'], f'merge {n}'] for n in ('2811', '2810', '2806')}
        answer, _ = self.view(2339, 2747, 2798, 2806, 2810, 2811, 2816, asked=asked, details=True)
        self.assertIn('## Actionable (5)', answer)
        rows = [int(n) for n in re.findall(r'(?m)^\| \[PR #(\d+) ', answer)]
        self.assertEqual(sorted(rows), [2339, 2747, 2798, 2806, 2810, 2811, 2816])
        actionable = answer.split('## Actionable (5)')[1].split('## Merging')[0]
        self.assertEqual({int(n) for n in re.findall(r'(?m)^\| \[#(\d+) ', actionable)}, {2798, 2806, 2810, 2811, 2816})

    def test_agent_messages_are_never_shown_as_his_questions(self):
        rows = self.history(
            self.typed('Read and do /tmp/brief.md'),
            self.typed('From t17y: first this, then 2339. Is the page up? Send the numbers.'),
            self.typed('From t3c on #2339 (head abc1234): did all stages run?'),
            self.typed('Orchestrator, a note from t9 for #2747: which delay did you use?'),
            self.typed('is #2747 smooth on a small phone?'),
            self.said('Yes, #2747 is smooth on a small phone.'), wanted=['2339', '2747'])
        self.assertEqual(rows['2339'], [])
        self.assertEqual([r['q'] for r in rows['2747']], ['is #2747 smooth on a small phone?'])
        # A row that an older version saved is not shown either.
        old = dict(q='From t17y: is 2339 first?', a='', at=1, source='session')
        answer, _ = self.view(2339, history={'2339': dict(questions=[old], typed_questions=[old], unread=0)})
        self.assertEqual(columns(self.row(answer, 2339))[0], '-')

    def test_his_remarks_and_his_pasted_dictation_are_his_questions(self):
        rows = self.history(
            self.typed(f'On a wide window the page is broken, too wide next to the others {self.LINK}1968'),
            self.said('#1968: you are right, the page is too wide.'),
            self.typed('I think it should be a proper pop-up, please redraw it    #2684'),
            self.typed(f'[Image #7] {self.LINK}2798 I think when it is folded, the grey one. It should stay at the lower edge.'),
            self.typed(f'[Image #8] \n\n<pasted_content id="a1">\n{self.LINK}2706 So is the new door really safe and does it slow nobody down?\n'
                       '</pasted_content id="a1">\n\n<pasted_content id="a1">\n<hc from="t9">#2811 is this done?</hc>\n</pasted_content id="a1">'),
            self.typed('merge #2816 when ready'), self.typed('fine, i want to try #2810 myself, it should be up'),
            self.typed('<pasted_content id="b2">\nCan you look at #2811? The team asks.\n</pasted_content id="b2">'),
            wanted=['1968', '2684', '2798', '2706', '2811', '2816', '2810'])
        self.assertIn('the page is broken', rows['1968'][0]['q'])
        self.assertIn('should be a proper pop-up', rows['2684'][0]['q'])
        self.assertEqual(rows['2798'][0]['verbatim_q'],
                         '#2798 I think when it is folded, the grey one. It should stay at the lower edge.')
        self.assertIn('is the new door really safe', rows['2706'][0]['q'])
        self.assertEqual(rows['2811'], [], 'a colleague\'s words are not his')
        self.assertEqual([[(r['source'], r['q']) for r in rows[n]] for n in ('2816', '2810')],
                         [[('said', 'merge #2816 when ready')], [('said', 'fine, i want to try #2810 myself, it should be up')]])

    def test_an_answer_fits_its_question_or_the_row_says_not_answered_yet(self):
        rows = self.history(
            self.typed(f'{self.LINK}2468 Is there any way for me to test and see the wallet sheet?'),
            self.said("I'm leaving the background job running. It's the tunnel that serves your #2468 preview, and it's quiet."),
            self.typed('is it slowing down the first page #1606?'),
            self.said('#1606: the tunnel is quiet because tunnels print nothing.'),
            self.typed('will the slow start on #2706 also be fixed on phones?'),
            self.typed('and should #2706 keep the old picture?'),
            self.said('Yes, phones get the fix for the slow start too.\n\nNo, #2706 drops the old picture.'),
            wanted=['2468', '1606', '2706'])
        self.assertEqual([(r['a'], r['later']) for n in ('2468', '1606') for r in rows[n]], [('', ''), ('', '')])
        self.assertEqual([r['a'] for r in rows['2706']], ['Yes, phones get the fix for the slow start too.',
                                                       'No, #2706 drops the old picture.'])
        history = {n: dict(questions=rows[n], typed_questions=rows[n], unread=0) for n in ('2468', '1606')}
        answer, _ = self.view(2468, 1606, history=history)
        for number in (2468, 1606):
            self.assertIn('→ **not answered yet**', self.row(answer, number))
        self.assertNotIn('tunnel', ps.split_glance_table(answer)[0])

    def test_an_agents_text_without_its_tag_is_never_his_question(self):
        import agent_sends, typed_messages
        relayed = ('Orchestrator, two notes from t9b for #2747. 1) Which delay did you use? 2) Send the times.',
                   'Orchestrator, relaying from the #2747 owner (t9c): is the walk done?',
                   'Reviewer (t9d): thanks for #2747. Did the last row pass?', 'FYI from t9: does #2747 still wait?')
        his = ('orchestrator, what is the news from t9b on #2747. is it done?', 'the note from t9b, does it change #2747?',
               'Orchestrator, is #2747 smooth now?')
        self.assertEqual([typed_messages.own_text(t) for t in relayed], ['']*4)
        self.assertEqual([typed_messages.own_text(t) for t in his], list(his))
        # A send without any sign in its words is known from the note its machine kept.
        unsigned = 'did the second walk of #2747 end well, and where are the times?'
        with patch.dict(os.environ, AGENT_SENDS_STORE=str(self.home/'sends.jsonl')):
            events = [self.typed(t) for t in (*his, *relayed, unsigned)]
            agent_sends.note([('t1', unsigned)], now=ps.obligations_stamp(events[-1]['timestamp']))
            rows = self.history(*events, wanted=['2747'])['2747']
        self.assertEqual([r['verbatim_q'].split()[0] for r in rows], ['orchestrator,', 'the', 'Orchestrator,'])
        # A row an older version saved is dropped too, whatever it knew about the sender.
        for chat in (self.home/'.claude/projects').rglob('*.jsonl'):
            chat.unlink()
        old = [dict(q=t, a='', at=i, source='session') for i, t in enumerate(relayed)]
        answer, _ = self.view(2747, history={'2747': dict(questions=old, typed_questions=old, unread=0)})
        self.assertEqual(columns(self.row(answer, 2747))[0], '-')

    def refresh(self, *numbers, saved, reader):
        """What a table call shows while a background read runs, and after it ended."""
        data = dict(snapshot(), prs=[pr(n) for n in numbers], authored_open=list(numbers), review_requested=[], session_prs=[])
        saved, shown = dict(saved, snapshot=data), []
        def show():
            stored = dict(json.loads((self.home/'view.json').read_text()), last_complete=saved)
            facts = ps.cached_projection(data, stored, live=True)
            facts['replies'] = ps.open_replies(data, facts)
            shown.append(ps.render_orchestrator(data, facts))
        def read(root, snap, budget, *, progress, history_deadline=None):
            return reader(lambda facts: (progress(facts, 'chats'), show()))
        with patch.object(ps, 'facts_path', return_value=self.home/'view.json'), patch.object(ps, 'saved_facts', return_value=saved), \
                patch.object(ps, 'orchestrator_facts', side_effect=read), contextlib.redirect_stderr(__import__('io').StringIO()):
            ps.full_orchestrator_facts(self.root, data, 120)
            show()
        return shown

    def test_a_finished_read_says_none_and_an_unfinished_or_failed_one_never_does(self):
        base = dict(actions={}, other_actions=[], owners={}, orders=[], unknown=False, ready={}, ledger_positions=[], asked={}, typed=[])
        rows = lambda unread, *numbers: {str(n): dict(questions=[], typed_questions=[], unread=unread, questions_at=time.time()) for n in numbers}
        done = dict(facts=dict(base, history=rows(0, 2820)), phase='complete', questions_at=time.time()-60, refresh_end_at=time.time()-60)
        def running(show):
            show(dict(base, history=rows(700, 2820, 2823)))
            return dict(base, history=rows(0, 2820, 2823))
        during, after = self.refresh(2820, 2823, saved=done, reader=running)
        self.assertEqual(columns(self.row(during, 2820))[:2], ('-', 'newest version not proven yet'), 'the last finished read covered this PR')
        self.assertEqual(columns(self.row(during, 2823))[:2], ('not read yet', 'newest version not proven yet; chats not read yet'), 'a PR opened since then is not read yet')
        for number in (2820, 2823):
            self.assertEqual(columns(self.row(after, number))[:2], ('-', 'newest version not proven yet'))
        def out_of_time(show):
            return dict(base, history=rows(300, 2820, 2823))
        def failed(show):
            raise PermissionError('the ledger')
        for reader in (out_of_time, failed):
            answer = self.refresh(2820, 2823, saved=done, reader=reader)[-1]
            for number in (2820, 2823):
                self.assertEqual(columns(self.row(answer, number))[:2], ('not read yet', 'newest version not proven yet; chats not read yet'), reader.__name__)
        # A read that was killed never wrote its end.
        data = dict(snapshot(), prs=[pr(2820)], authored_open=[2820], review_requested=[], session_prs=[])
        for started, shown in ((time.time()-5, '-'), (time.time()-600, 'not read yet')):
            stored = dict(done, snapshot=data, phase='chats', refresh_started_at=started, refresh_end_at=None)
            facts = dict(ps.cached_projection(data, stored, live=True), replies={})
            self.assertEqual(columns(self.row(ps.render_orchestrator(data, facts), 2820))[0], shown)
        with patch.object(Path, 'iterdir', side_effect=PermissionError('the chats')):
            self.assertGreater(ps.transcript_history([self.root], {'2820'}, budget=5)[1], 0, 'an unreadable folder is unread')

    def test_open_words_from_unread_replies_never_read_as_nothing(self):
        history = {n: dict(questions=[], typed_questions=[], unread=700) for n in ('2806', '2810')}
        answer, _ = self.view(2806, 2810, history=history, asked={'2806': [time.time(), ['merge 2806', 'hold 2806'], 'merge 2806']})
        self.assertIn('‘merge 2806’ (my pick)', words(self.row(answer, 2806)))
        self.assertTrue(self.row(answer, 2810).endswith('; chats not read yet | no time yet |'), 'its words may stand in a reply not read yet')
        (self.reports/'questions-2.md').write_text(f'- #2810 rules ({self.LINK}2810): `merge 2810` (rec) / `change 2810`.\n')
        answer, _ = self.view(2806, 2810, history=history)
        self.assertEqual(table_of(answer, 2810), 'needs')
        with patch.object(Path, 'read_text', side_effect=PermissionError('the list')):
            answer, _ = self.view(2811)
        self.assertTrue(self.row(answer, 2811).endswith('; chats not read yet | no time yet |'), 'an unreadable list is unknown')

    def test_no_merge_pick_during_a_conflict_or_after_an_answer_that_says_not_yet(self):
        listed = self.standing_list()
        listed.write_text(listed.read_text().replace('wait for a walk', 'changes'))
        now = time.time()+60  # the answer below came after the list was written
        def view(answer='Yes, it is safe.', at=now-60, asked=None, **state):
            row = dict(q='is #2706 safe?', a=answer, at=at, answer_at=at+30, source='session')
            text, _ = self.view(2706, state=state, asked=asked or {}, details=True,
                                history={'2706': dict(questions=[row], typed_questions=[row], unread=0)})
            return text, words(self.row(text, 2706))
        text, row = view()
        self.assertIn('‘merge 2706’ (my pick)', row)
        self.assertIn('## Actionable (1)', text)
        for state in (dict(mergeable='CONFLICTING', mergeStateStatus='DIRTY'), dict(mergeable='UNKNOWN', mergeStateStatus='DIRTY')):
            text, row = view(**state)
            self.assertEqual((table_of(text, 2706), columns(row)[1]), ('work', 'merge conflicts (‘changes’ is still open); newest version not proven yet'))
            self.assertIn('## Actionable (0)', text)
        for answer in ("Please don't yet: a check still runs.", 'Do not merge #2706 yet.', '#2706 is not ready to merge.'):
            self.assertIn('| the last answer says not to merge yet (', view(answer)[1], answer)
            self.assertTrue(columns(view(answer)[1])[1].endswith('; last answer says wait'), answer)
        for answer in ("I don't merge without your word.", 'It merges without a problem.'):
            self.assertIn('‘merge 2706’ (my pick)', view(answer)[1], answer)
        # A newer ask of the orchestrator replaces that answer.
        asked = {'2706': [now-10, ['merge 2706', 'hold 2706'], 'merge 2706']}
        self.assertIn('‘merge 2706’ (my pick)', view('Do not merge yet.', asked=asked)[1])
        self.assertNotIn('my pick', view('Do not merge yet.', asked={'2706': [now-600, ['merge 2706'], 'merge 2706']})[1])
        # The same holds for a merge word that a handback or a READY report brings.
        for facts in (dict(actions={'2820': dict(kind='decision', head='abc1234ef', at=1, replies=['merge #2820', 'hold #2820'],
                                                 detail='Pick', link='https://example.test/2820')}),
                      dict(ready={'2820': [['report', 'abc1234']]})):
            row = dict(q='is #2820 safe?', a='Do not merge it yet.', at=now-60, answer_at=now-30, source='session')
            answer, _ = self.view(2820, state=dict(headRefOid='abc1234ef'), **facts,
                                  history={'2820': dict(questions=[row], typed_questions=[row], unread=0)})
            self.assertIn('| the last answer says not to merge yet', self.row(answer, 2820))

    def conflict_rows(self, table, *numbers, said=None, conflict=True):
        (self.reports/'questions-3.md').write_text('| Reply | Question | Pick |\n|---|---|---|\n'+table)
        rows = [dict(q='is it safe?', a=said, at=time.time()+60, answer_at=time.time()+90, source='session')] if said else []
        answer, _ = self.view(*numbers, state=dict(mergeable='CONFLICTING', mergeStateStatus='DIRTY') if conflict else {},
                              history={str(n): dict(questions=rows, typed_questions=rows, unread=0) for n in numbers})
        kind = lambda n: table_of(answer, n)
        cells = {n: columns(self.row(answer, n))[1] for n in numbers}
        # the reply words and the note behind the last one, or what is left
        return [' / '.join(re.findall(r'(‘[^’]+’(?: \(my pick\))?)', cells[n])) + (re.search(r', takes effect.*', cells[n]) or [''])[0]
                if kind(n) == 'needs' else cells[n].split(';')[0] for n in numbers]

    def test_a_choice_with_its_own_meaning_keeps_its_pick_during_a_conflict(self):
        table = (f'| **merge without Kim** / **wait for Kim** | [#1968]({self.LINK}1968), Kim has not answered, go on? **merge without Kim**: live today. **wait for Kim**: live after the answer | merge without Kim |\n'
                 f'| **merge 2806** / **short text only** | [#2806]({self.LINK}2806), is the [longer text](https://pics.example/t.png) fine? **short text only**: one line | merge 2806 |\n')
        words = ['‘merge without Kim’ (my pick) / ‘wait for Kim’', '‘merge 2806’ (my pick) / ‘short text only’']
        self.assertEqual(self.conflict_rows(table, 1968, 2806), [w+', takes effect once the conflicts are gone' for w in words])
        self.assertEqual(self.conflict_rows(table, 1968, 2806, conflict=False), words)
        self.assertEqual(self.conflict_rows(table, 1968, 2806, conflict=False, said='Do not merge yet.'),
                         [w+', takes effect once it can merge' for w in words])

    def test_a_conflict_never_changes_a_choice_to_close_or_keep(self):
        table = (f'| **close 1351**, **close 2048** / keep | [#1351]({self.LINK}1351) a button already there; [#2048]({self.LINK}2048) a scan nobody used | close both |\n'
                 f'| **close 2793** / **keep 2793** | [#2793]({self.LINK}2793), a guard no longer needed | close 2793 |\n'
                 f'| **close 2795** / **merge 2795** | [#2795]({self.LINK}2795), a message already sent | close 2795 |\n')
        words = ['‘close 1351’ (my pick) / ‘keep’', '‘close 2048’ (my pick) / ‘keep’', '‘close 2793’ (my pick) / ‘keep 2793’',
                 '‘close 2795’ (my pick) / ‘merge 2795’']
        for options in ({}, dict(conflict=False), dict(said='Do not merge yet.')):
            self.assertEqual(self.conflict_rows(table, 1351, 2048, 2793, 2795, **options), words)

    def test_a_bare_merge_pick_stays_hidden_during_a_conflict(self):
        table = (f'| **merge 2706** / **changes** | [#2706]({self.LINK}2706), a banner | merge 2706 |\n'
                 f'| **merge 2811** / **hold 2811** | [#2811]({self.LINK}2811), a search | merge 2811 |\n'
                 f'| **merge 2810** / **change 2810** | [#2810]({self.LINK}2810), a rule | merge 2810 |\n')
        self.assertEqual(self.conflict_rows(table, 2706, 2811, 2810),
                         [f'merge conflicts (‘{w}’ is still open)' for w in ('changes', 'hold 2811', 'change 2810')])

    def test_words_he_dictated_or_typed_without_a_number_reach_the_right_pr(self):
        """24 Dec 2026: four PRs he had just written about printed "none"."""
        rows = self.history(
            self.typed('<pasted_content id="a">\nok so for these %s2811 %s2816 So are you sure this was a real fault, and should we keep it? '
                       'However, for 2816. Is that not just a phone fault?\n</pasted_content id="a">' % (self.LINK, self.LINK)),
            self.said('**[#2811](%s2811) is a real fault.** Keep it.\n\n**[#2816](%s2816) is no phone fault either.**' % (self.LINK, self.LINK)),
            self.typed(f'merge {self.LINK}1968'), self.typed('also ensure to tell the team when deployed'),
            self.typed('merge and deploy for 25% and tell the team about this as well'), self.typed(f'I mean {self.LINK}2758'),
            self.typed('what about the weather?'),
            self.typed('t17y: hold the walk of #2795, a fix is coming'), self.typed(f't17y: please finish #2795, then tell me'),
            self.typed(f'<pasted_content id="b">\n**READY** {self.LINK}2795 should we merge it?\n- CI green\n</pasted_content id="b">'),
            self.typed(f'<pasted_content id="c">\n[from t9] {self.LINK}2795 is this done?\n</pasted_content id="c">'),
            wanted=['2811', '2816', '1968', '2758', '2795'])
        self.assertIn('are you sure this was a real fault', rows['2811'][0]['q'])
        self.assertEqual(rows['2816'][0]['verbatim_q'], 'ok so for these #2811 #2816 So are you sure this was a real fault, and should we keep it? '
                         'However, for 2816. Is that not just a phone fault?', 'his message stands whole in each row it names')
        self.assertIn('is no phone fault either', rows['2816'][0]['a'])
        self.assertEqual([r['q'] for r in rows['1968']], ['merge #1968', '#1968 also ensure to tell the team when deployed'])
        self.assertEqual([r['q'] for r in rows['2758']], ['#2758 merge and deploy for 25% and tell the team about this as well'])
        self.assertEqual(rows['2795'], [], 'an agent never speaks for him')
        for text in (f'READY {self.LINK}2795 every check passes, merge it?', f'[box/t9c] {self.LINK}2795 is the walk done?'):
            for sent in (text, f'<pasted_content id="e">\n{text}\n</pasted_content id="e">'):
                self.assertEqual(ps._own_words(sent), '', sent)
        import typed_messages, decision_ledger
        pasted = f'<pasted_content id="d">\nmerge {self.LINK}2811\n</pasted_content id="d">'
        self.assertTrue(ps._own_words(pasted))
        self.assertEqual(decision_ledger.explicit_orders(typed_messages.own_text(pasted)), [], 'shown, never an order')

    def test_a_follow_up_ends_after_five_minutes_and_after_a_message_about_two_prs(self):
        for gap, first, belongs in ((60, 'merge #2811', True), (600, 'merge #2812', False), (60, 'merge #2813 and #2816', False)):
            number = first[7:11]
            events = [self.typed(first)]
            self.clock += gap
            rows = self.history(*events, self.typed('also tell the team'), wanted=[number, '2816'])
            self.assertEqual(any('tell the team' in r['q'] for r in rows[number]), belongs, (gap, first))

    def test_an_order_says_done_or_doing_and_a_later_line_replaces_an_answer_only_to_correct_it(self):
        rows = self.history(
            self.typed('merge #2806'), self.said('#2806 is queued, third in line.'),
            self.typed('drop the grey line in #2789'), self.said('The grey line is removed from #2789.'),
            self.typed('close #2790'),
            self.typed('does #2811 keep the old search?'), self.said('Yes, #2811 keeps the old search.'),
            self.said('The old search in #2811 now runs its checks.'),
            self.typed('does #2816 keep the old search?'), self.said('Yes, #2816 keeps the old search.'),
            self.said('Correction: #2816 drops the old search on phones.'),
            self.typed('#2747 what changes for a member?'), self.said('#2747 changes two things for a member:\n- The grey line goes.\n- The limit goes.'),
            wanted=['2806', '2789', '2790', '2811', '2816', '2747'])
        last = {n: ps.glance_pairs(dict(typed_questions=r), n)[-1][2] for n, r in rows.items()}
        self.assertEqual(last['2806'], 'is queued, third in line.')
        self.assertEqual(last['2789'], 'The grey line is removed from #2789.')
        self.assertEqual(last['2790'], ps.UNANSWERED)
        self.assertEqual(last['2811'], 'Yes, #2811 keeps the old search.')
        self.assertEqual(last['2816'], 'Correction: #2816 drops the old search on phones.')
        self.assertEqual(last['2747'], 'changes two things for a member: The grey line goes. The limit goes.')
        rows = self.history(
            self.typed('merge when ready #2801'), self.said('I removed the first line and changed the old one.'),
            self.said('#2801 is ready to merge and only needs your yes.'),
            self.typed('merge #2802'), self.said('#2802 is merged and live.'), self.typed('i want to try #2803'), self.said('Done.'),
            self.typed('drop the old card too'), self.typed(f'I mean {self.LINK}2804'), self.typed(f'I mean {self.LINK}2804'),
            self.typed('merge #2805'), self.said('The live walk of #2805 is done.'),
            self.typed('merge #2807'), self.said('I removed the old line from #2807.'),
            wanted=['2801', '2802', '2803', '2804', '2805', '2807'])
        self.assertEqual({n: [pair[2] for pair in ps.glance_pairs(dict(typed_questions=r), n)] for n, r in rows.items()},
                         {'2801': ['is ready to merge and only needs your yes.'], '2802': ['is merged and live.'],
                          '2803': [ps.UNANSWERED], '2804': [ps.UNANSWERED],
                          '2805': ['The live walk of #2805 is done.'], '2807': [ps.UNANSWERED]})
        for later, shown in (('The old search is quicker now.', 'Yes, it stays.'), ('Correction: it goes.', 'Correction: it goes.')):
            row = dict(q='does the old search stay?', a='Yes, it stays.', later=later, at=1, source='session')
            self.assertEqual(ps.glance_pairs(dict(typed_questions=[row]), '7')[0][2], shown)
        # An order typed in a chat this read does not cover still shows, once.
        signed = [dict(action='hold', status='pending', quote='hold 2820 until Friday', at=5), dict(action='merge', status='done', quote='merge 2820', at=4)]
        self.assertEqual(ps.glance_pairs(dict(typed_questions=[], decisions=signed), '2820'), [(5, 'hold 2820 until Friday', 'held')])

    def test_his_words_are_never_cut_and_a_long_answer_ends_at_a_sentence(self):
        """"I want the verbatim questions and answers" (24 Dec 2026)."""
        words_ = 'Does the first screen keep '+'every single visible choice '*80+'?'
        reply = 'Yes, it stays.\n\n'+'It keeps the visible choice.\n'*80
        kept = ps.whole_answer(reply, '7', 'Yes, it stays.', True)
        self.assertLessEqual(len(kept), ps.ANSWER_KEPT)
        self.assertRegex(kept, r'^Yes, it stays\. .*choice\. \(cut here, the rest stands in the chat\)$')
        long = dict(q='x', verbatim_q=words_, a='Yes, it stays.', full=[kept], at=1, source='session')
        self.assertEqual(ps.glance_pairs(dict(typed_questions=[long]), '7'), [(1, words_, kept)])

    def test_rows_stand_by_their_effect_and_then_by_the_step_they_touch(self):
        lines = {'Effect: +12 buyers a week (400 a week x 30% x 10% lift)': 12, '**Effect:** -1,200 buyers a week lost until fixed (link)': -1200,
                 'Effect: +4 buyers a week': None, 'Some effect: +4 buyers': None, '': None, None: None,
                 'Text first.\n- Effect: +2.5 buyers a week (measured, link)\nMore.': 2.5}
        for body, number in lines.items():
            self.assertEqual(ps.effect_of(body), number, body)
        titles = {1: 'Agents answer without lectures', 2: 'Voice mode in the chat', 3: 'The upgrade card stays in view', 4: 'The first result has a lower bar',
                  5: 'A steadier sign-up screen', 6: 'Apple Pay on a computer', 7: 'A quiet fix', 8: 'A small gain', 9: 'A big gain', 10: 'The form loses buyers'}
        prs = [dict(number=n, title=t, effect={8: 2, 9: 40, 10: -3}.get(n)) for n, t in titles.items()]
        self.assertEqual([p['number'] for p in sorted(prs, key=lambda p: (ps.effect_rank(p), p['number']))], [10, 9, 8, 6, 5, 4, 3, 2, 1, 7])

    def test_other_peoples_open_prs_stand_grouped_per_person_with_links(self):
        others = dict(issueCount=5, nodes=[dict(number=n, title=f'[ABC-{n}] fix(app): Their change', url=f'{self.LINK}{n}', author=dict(login=who))
                                           for n, who in ((31, 'zoe'), (32, 'kim'), (33, 'kim'))])
        data = dict(snapshot(), prs=[pr(2706)], authored_open=[2706], review_requested=[], session_prs=[], others=others)
        facts = dict(actions={}, owners={}, orders=[], unknown=False, history={'2706': dict(questions=[], unread=0)})
        answer = ps.render_orchestrator(data, facts)
        lines = [l for l in answer.splitlines() if l.startswith('- ') and 'Their change' in l]
        self.assertEqual(lines, [f'- kim (2): [#33 Their change]({self.LINK}33), [#32 Their change]({self.LINK}32)', f'- zoe (1): [#31 Their change]({self.LINK}31)'])
        ps.verify_answer(data, answer, require_glance=True)

    def test_a_conflict_with_main_never_makes_a_proven_change_not_ready(self):
        behind = dict(mergeable='CONFLICTING', mergeStateStatus='DIRTY', headRefOid='abc1234ef')
        last = 'merging main in, then it comes to you'
        for state, left in ((behind, last), (dict(behind, mergeable='MERGEABLE', mergeStateStatus='BEHIND'), last),
                            (dict(headRefOid='abc1234ef'), '**Merge it now?**<br>‘merge #2820’: goes live once its checks pass'),
                            (dict(behind, isDraft=True), 'draft'), (dict(behind, headRefOid='fff'), 'newest version not proven yet'),
                            (dict(headRefOid='abc1234ef', reviewDecision='CHANGES_REQUESTED'), 'changes requested')):
            answer, _ = self.view(2820, state=state, ready={'2820': [['report', 'abc1234']]})
            self.assertEqual(columns(self.row(answer, 2820))[1], left, state)

    def test_a_conflict_beside_an_open_merge_word_is_no_answer_that_says_wait(self):
        self.reports.joinpath('questions-4.md').write_text(f'- #2820 rules ({self.LINK}2820): `merge 2820` (rec) / `hold 2820`.\n')
        dirty = dict(mergeable='CONFLICTING', mergeStateStatus='DIRTY', headRefOid='abc1234ef')
        answer, _ = self.view(2820, state=dirty, ready={'2820': [['report', 'abc1234']]})
        self.assertEqual(columns(self.row(answer, 2820)), ('-', 'merge conflicts (‘hold 2820’ is still open)', 'no time yet'))
        said = dict(q='is it safe?', a='Do not merge it yet.', at=time.time()+60, answer_at=time.time()+90, source='session')
        answer, _ = self.view(2820, state=dirty, ready={'2820': [['report', 'abc1234']]},
                              history={'2820': dict(questions=[said], typed_questions=[said], unread=0)})
        self.assertTrue(columns(self.row(answer, 2820))[1].endswith('; last answer says wait'))

    def test_what_reply_words_leave_behind_is_no_question(self):
        self.reports.joinpath('questions-5.md').write_text(f'- [#2820]({self.LINK}2820) · `share key` (rec) / `separate key`?\n')
        self.assertEqual(columns(self.row(self.view(2820)[0], 2820))[1].split(';')[0],
                         'the question to you still needs the question in plain words, what ‘share key’ does, what ‘separate key’ does')
        for line in ('- #2816: `merge 2816` / `hold 2816`?', '`merge 2816` · `hold 2816`?'):
            self.assertEqual(ps.ask_question(line, '2816'), '', line)

    def test_an_old_view_says_so_and_offers_no_merge_word(self):
        data = dict(snapshot(), prs=[dict(pr(3), headRefOid='abc1234ef')], authored_open=[3], review_requested=[], session_prs=[])
        facts = dict(actions={'3': dict(kind='merge', head='abc1234ef', at=1, replies=['merge #3'])}, owners={}, orders=[], unknown=False,
                     history={'3': dict(questions=[], unread=0)}, ready={})
        saved = dict(snapshot=data, facts=facts, phase='complete', questions_at=time.time()-1320, refresh_end_at=time.time()-1320)
        answer = ps.render_orchestrator(data, ps.cached_projection(data, saved, live=True))
        self.assertEqual(columns(self.row(answer, 3)), ('-', 'its proof is being checked again', 'no time yet'))
        self.assertIn('(22 min ago).', answer)

    def test_titles_are_eight_plain_words_at_most_without_a_ticket_number(self):
        for title, shown in (('[ABC-1] [ABC-2] The yearly plan covers two: a free seat for the partner', 'The yearly plan covers two: a free seat…'),
                             ('fix(cache): Keep the choice', 'Keep the choice')):
            self.assertEqual(ps.glance_heading(dict(number=1, title=title, url='u')), f'[PR #1 {shown}](u)')

    def test_a_row_for_him_holds_the_question_the_picture_and_what_each_reply_does(self):
        """"is there a decision required from me? ... give me the things to make the decision as well" (24 Dec 2026, on `build it`)."""
        import io
        ask = lambda text: self.reports.joinpath('questions-6.md').write_text(f'- [#2820]({self.LINK}2820) {text}\n')
        full = 'do you like the new look of this bar? [Picture](https://pics.example/bar.png) `build it` (rec): goes to the checks / `old bar`: stays as today.'
        cases = ((full, None), (full.replace('[Picture](https://pics.example/bar.png)', ''), 'a picture or preview'),
                 (full.replace('https://pics.example/bar.png', '/no/such/picture.png'), 'a picture or preview'),
                 (full.replace(f'https://pics.example/bar.png', f'{self.LINK}2820'), 'a picture or preview'),
                 (full.replace('do you like the new look of this bar?', ''), 'the question in plain words'),
                 (full.replace(': stays as today', ''), 'what ‘old bar’ does'), ('`build it` / `old bar`?', 'what ‘build it’ does'),
                 ('`close 2820` (rec) / `keep 2820`', 'why to close it'), ('nobody has used this door since May: `close 2820` (rec) / `keep 2820`', None))
        for text, gap in cases:
            bare = text.startswith('`build it`')
            ask(text)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                answer, _ = self.view(2820)
            self.assertEqual(table_of(answer, 2820), 'work' if bare else 'needs', text)
            if gap:
                self.assertIn(gap, columns(self.row(answer, 2820))[1].split('needs ' if bare else '<br>Missing here: ')[1])
                self.assertIn(gap, err.getvalue(), 'the agent that runs it is told what to add')
            if bare:
                self.assertNotIn('build it’', columns(self.row(answer, 2820))[1].replace('what ‘build it’ does', ''), 'the bare word is not offered')
            if not gap:
                self.assertEqual(err.getvalue(), '')
                self.assertNotIn('Missing here', answer)
        ask(full)
        self.assertEqual(columns(self.row(self.view(2820)[0], 2820))[1],
                         '**Do you like the new look of this bar?**<br>Look: Picture<br>‘build it’ (my pick): goes to the checks<br>‘old bar’: stays as today')
        ask(full.replace('https://pics.example/bar.png', str(self.reports)))
        self.assertEqual(table_of(self.view(2820)[0], 2820), 'needs', 'a folder of pictures that is there counts')

    def test_a_question_written_with_look_at_and_a_file_link_is_read_whole(self):
        """25 Dec 2026: four of six complete questions stood in "being worked on", because of a label, a link and one word."""
        import io
        picture = self.reports / 'three bars.png'
        picture.write_bytes(b'x')
        there, pr = 'file://' + str(picture).replace(' ', '%20'), f'{self.LINK}2820'
        cases = ((f'Should it compare the two plans again? Look at: [the PR text]({pr}), it changes no page. `yes` (rec): it merges tonight. `no`: it stays unsure.', 'needs'),
                 (f'Which bar should members see? Look at: [three bars]({there}). `bar 2` (rec): one line high. `bar 1`: with the price.', 'needs'),
                 (f'Which bar should members see? Look at: [three bars]({there}x). `bar 2` (rec): one line high. `bar 1`: with the price.', 'a picture or preview'),
                 (f'Which bar should members see? Look at: [the PR]({pr}). `bar 2` (rec): one line high. `bar 1`: with the price.', 'a picture or preview'),
                 (f'How should people pay? See {there} `two buttons` (rec): one each. `close 2820`: stays as it is, because the scan is already live.', 'needs'),
                 (f'Should we close it? Look at: [the PR]({pr}). `close 2820` (rec): closes it, because the main page has it already. `keep 2820`: it stays open.', 'needs'),
                 (f'Should we close it? Look at: [the PR]({pr}). `close 2820` (rec): closes it today. `keep 2820`: it stays open.', 'why to close it'))
        for text, gap in cases:
            self.reports.joinpath('questions-6.md').write_text(f'- [#2820]({pr}) {text}\n')
            with contextlib.redirect_stderr(io.StringIO()):
                answer, _ = self.view(2820)
            self.assertEqual(table_of(answer, 2820), 'needs', text)
            self.assertEqual((columns(self.row(answer, 2820))[1].split('Missing here: ')+['needs'])[1], gap, text)
        look, effects = ps.ask_details(cases[1][0], '2820', ['bar 2', 'bar 1'])
        self.assertEqual((look, effects), (f'[three bars]({there})', {'bar 2': 'one line high', 'bar 1': 'with the price'}))
        self.assertEqual(ps.asked_words('- #2820 was already recorded? `close 2820` (rec): closes it.'), {}, 'settled before the replies stays settled')
        self.assertEqual(ps.asked_words('- `merge 2820` is recorded already, your call stands.'), {})

    def test_each_pr_stands_in_the_table_its_next_step_belongs_to(self):
        self.reports.joinpath('questions-7.md').write_text(f'- [#2820]({self.LINK}2820) `merge 2820` (rec) / `hold 2820`\n')
        now = time.time()
        said = lambda text, at: dict(q=text, a='', at=at, source='session')
        history = {str(n): dict(questions=[], typed_questions=[], unread=0) for n in (2820, 2821, 2822, 2823, 2824, 2825)}
        history['2823']['typed_questions'] = [said('merge #2823', now+50)]
        history['2824']['typed_questions'] = [said('merge #2824', now+40)]
        history['2825']['typed_questions'] = [said('merge #2825', now+30), said('wait, do not merge #2825 yet', now+60)]
        data = {2821: dict(mergeQueueEntry=dict(id='x', position=2, estimatedTimeToMerge=600)), 2822: dict(autoMergeRequest=dict(enabledAt='2026-12-24T10:00:00Z'))}
        real = pr
        with patch.dict(globals(), pr=lambda n, **kw: dict(real(n, **kw), **data.get(n, {}))):
            answer, _ = self.view(2820, 2821, 2822, 2823, 2824, 2825, history=history, times={'2820': [now, now+3600]})
        tables = ps.split_glance_tables(answer)[0]
        numbers = {name: [int(n) for n in re.findall(r'(?m)^\| \[PR #(\d+) ', table)] for name, table in tables.items()}
        self.assertEqual(numbers, {'needs': [2820], 'work': [2825], 'merges': [2821, 2822, 2824, 2823]}, 'his queue first, then auto-merge, then his words, oldest first')
        self.assertIn(ps.clock_text(now+600), columns(self.row(answer, 2821))[2])
        self.assertIn('1. Needs you: 1', answer)

    def test_a_reply_with_changed_rows_is_named_by_row(self):
        import obligations
        self.standing_list()
        Path(os.environ['PR_STATUS_PRINTS']).unlink(missing_ok=True)
        answer, _ = self.view(2706, 2820, 2816)
        stored = json.loads(Path(os.environ['PR_STATUS_PRINTS']).read_text())
        self.assertEqual({n: name for n, (name, _) in stored[-1]['rows'].items()}, {'2706': 'needs', '2816': 'needs', '2820': 'work'})
        lines = {n: self.row(answer, n) for n in (2706, 2820, 2816)}
        work = answer[answer.index('**2. Being'):]
        for said, wrong in ((answer, ''), ('Two wait for you.\n\n'+answer, ''), (answer.replace(lines[2816]+'\n', ''), 'left out: #2816'),
                            (answer.replace(lines[2706], lines[2706].replace('a person checks it first', 'later')), 'rewritten: #2706'),
                            (answer.replace(lines[2820], lines[2820].replace('2820', '2821')), 'not printed: #2821'),
                            (answer[:answer.index('**2. Being')], ''), (work, 'left out: #2706, #2816'), ('no table here', ''),
                            (answer.replace('org/repo', 'org/other').replace('a person checks', 'nobody checks'), '')):
            self.assertIn(wrong, ps.changed_rows(said))
            self.assertEqual(bool(wrong), bool(ps.changed_rows(said)), said[:200])
        with patch.dict(os.environ, {'AGENT_DELEGATED_WORKER': '0'}), patch.object(obligations, 'ran_pr_status_this_turn', return_value=True):
            payload = dict(session_id='fixture', transcript_path='')
            self.assertEqual(obligations.status_reply_reason(answer, payload), '')
            self.assertIn('rewritten: #2706', obligations.status_reply_reason(answer.replace('a person checks it first', 'later'), payload))
        self.view(2706, 2820)
        self.assertEqual(ps.changed_rows(answer), '', 'another session printed since: the older print still counts')
        rows = json.loads(Path(os.environ['PR_STATUS_PRINTS']).read_text())
        Path(os.environ['PR_STATUS_PRINTS']).write_text(json.dumps([dict(row, at=time.time()-1900) for row in rows]))
        self.assertEqual(ps.changed_rows('x\n'+answer.replace('a person', 'nobody')), '', 'an old print judges nothing')

    def test_a_status_in_another_form_without_his_words_and_the_answers_is_refused(self):
        """28 Dec 2026: "still doesn't show the questions and answers for each one". The reply had made its own table: What, My pick, Reply."""
        import obligations
        Path(os.environ['PR_STATUS_PRINTS']).unlink(missing_ok=True)
        row = lambda n, q, a: dict(q=q, a=a, full=[a+' It costs nothing.'], at=time.time()-60, source='session')
        asked = {2706: ('is #2706 quick?', 'Yes, it is quick.'), 2816: ('does #2816 | the bar move?', 'No, it stands still.')}
        answer, _ = self.view(2706, 2816, 2820, history={str(n): dict(questions=[], typed_questions=[row(n, *asked[n])] if n in asked else [], unread=0)
                                                         for n in (2706, 2816, 2820)})
        own = '**1. Needs you**\n\n| What | My pick | Reply |\n|---|---|---|\n' + ''.join(
            f'| [#{n}]({self.LINK}{n}): a change | Merge | `merge {n}` / `leave {n}` |\n' for n in (2706, 2816, 2820))
        as_list = '# 1. Needs you\n\n' + ''.join(f'**[#{n}]({self.LINK}{n}): a change**\n- **You:** "is … quick"\n' for n in (2706, 2816)) + \
                  f'\n# 2. Being worked on\n\n- [#2820]({self.LINK}2820): a change\n'
        told = own + '\n'.join(line.replace('<br>', '\n') for n in (2706, 2816) for line in [self.row(answer, n).split(' | ')[1]])
        two = '\n'.join(own.splitlines()[:6])
        for said, left_out in ((own, '#2706, #2816'), (as_list, '#2706, #2816'), (told, ''), (answer, ''), (two, ''),
                               (told.replace('It costs nothing.', '', 1), '#2706'), (own.replace('org/repo', 'org/other'), ''),
                               (f'Next up:\n- 18:30: [#2706]({self.LINK}2706)\n- 19:00: [#2816]({self.LINK}2816)\n- 20:00: [#2820]({self.LINK}2820)', '')):
            self.assertEqual(ps.changed_rows(said), left_out and 'your row leaves out his words and the answers: '+left_out, said)
        with patch.dict(os.environ, {'AGENT_DELEGATED_WORKER': '0'}), patch.object(obligations, 'ran_pr_status_this_turn', return_value=True):
            self.assertIn('leaves out his words and the answers: #2706, #2816', obligations.status_reply_reason(own, dict(session_id='fixture', transcript_path='')))

    def ask(self, text, days=0):
        import asked_questions, obligations
        (self.root/obligations.STORE).parent.mkdir(parents=True, exist_ok=True)
        (self.root/obligations.STORE).touch()
        return asked_questions.note(self.root, 'chat', text, time.time()-60-days*86400, ())

    def test_a_question_without_a_pull_request_stands_in_the_first_table_until_he_answers(self):
        """28 Dec 2026: a question about no PR was asked once and stood in no status after it."""
        Path(os.environ['PR_STATUS_PRINTS']).unlink(missing_ok=True)
        self.ask('Which bird house do we hang up? Reply `oak house` (my pick) or `tin house`.', days=2)
        self.ask('Should the shop take a new paywall for $40 a month? Reply `wall yes` (my pick) or `wall no`.\n- `wall yes`: people pay first.\n- `wall no`: nothing changes.')
        with contextlib.redirect_stderr(__import__('io').StringIO()):
            answer, _ = self.view(2706, 2820, asked=self.asked(_2706=['merge 2706', 'hold 2706']))
        rows = ps.split_glance_tables(answer)[0]['needs'].splitlines()[2:]
        self.assertEqual(['wall yes' in rows[0], '#2706' in rows[1], 'oak house' in rows[2]], [True]*3, 'by effect: '+answer)
        self.assertIn(f'**{ps.GLANCE_TITLES["needs"]}: 3**', answer)
        self.assertIn('| **Should the shop take a new paywall for $40 a month?**<br>‘wall yes’ (my pick): people pay first<br>‘wall no’: nothing changes |', rows[0])
        self.assertIn(', **2 days ago**', rows[2])
        self.assertNotIn('ago', rows[0])
        self.assertIn('Missing here: what ‘oak house’ does, what ‘tin house’ does', rows[2])
        ending = answer.split(ps.AGAIN)[1].strip().splitlines()
        self.assertEqual([line[:3] for line in ending], ['1. ', '2. ', '3. '])
        self.assertEqual(ending[2], '3. Which bird house do we hang up? ‘oak house’ or ‘tin house’')
        # The Stop check
        self.assertEqual(ps.changed_rows(answer), '')
        without = answer.replace(rows[2]+'\n', '')
        self.assertEqual(ps.changed_rows(without), 'open questions to him left out or shortened: ‘oak house’', 'its short line at the end is no row')
        self.assertIn('‘wall yes’', ps.changed_rows(answer.replace('people pay first', 'pay')))
        self.assertEqual(ps.changed_rows('Nothing needed from you. #2706 is live.'), '', 'no status answer')
        self.assertIn('‘oak house’', ps.changed_rows('**1. Needs you: 1**\n\n- the shop: `wall yes` or `wall no`'))
        import outbound_message
        self.assertEqual(outbound_message.decision_question_problems(ps.split_glance_table(answer)[1]), [])
        # A word in some other chat takes nothing off the list; the close in the store does.
        self.assertIn('oak house', self.view(2706, 2820, typed=[(time.time(), 'tin house it is')])[0])
        import asked_questions
        asked_questions.settle(self.root, [dict(t=time.time(), sid='chat', text='tin house it is')])
        self.assertNotIn('oak house', self.view(2706, 2820)[0])

    def test_the_stop_check_looks_only_at_a_status_and_asks_for_no_answered_question(self):
        """The outside reader, 28 Dec 2026: "The swing is live." with one table row was held for a question it had nothing to do with."""
        import asked_questions, obligations
        Path(os.environ['PR_STATUS_PRINTS']).unlink(missing_ok=True)
        self.ask('Which bird house do we hang up? Reply `oak house` (my pick) or `tin house`.')
        self.ask('Should I buy the bench? Reply `yes` or `no`.')
        self.ask('Should I paint the wall? Reply `yes` or `no`.')
        answer, _ = self.view(2706, 2820)
        for said in ('The swing is live.\n\n| PR | State |\n|---|---|\n| #2706 | live |', 'The section says Needs you: 1 now.', 'This needs you to look at 2 things.',
                     'You chose the oak house. Done.\n\n| #2706 | live |', '**Needs you**\n\n1. Reply `merge 2706`.', '**Your part:**\n1. Needs you to test the page.'):
            self.assertEqual(ps.missing_asks(said), '', said)
        self.assertIn('‘oak house’', ps.missing_asks('**Needs you: 1**\n\n- Should I buy the bench? Should I paint the wall?'), 'a list by hand is a status')
        row = next(line for line in answer.splitlines() if 'paint the wall' in line and line.startswith('| '))
        self.assertEqual(ps.missing_asks(answer.replace(row+'\n', '')), 'open questions to him left out or shortened: ‘yes’', 'the other yes/no question does not stand for it')
        without = '\n'.join(line for line in answer.splitlines() if not (line.startswith('| ') and 'bird house' in line))
        with patch.object(obligations, '_root', return_value=self.root):
            payload = dict(session_id='chat', cwd=str(self.root))
            self.assertIn('‘oak house’', ps.changed_rows(without, lambda: obligations.open_question_ids(payload)))
            asked_questions.settle(self.root, [dict(t=time.time(), sid='chat', text='oak house')])
            self.assertEqual(ps.changed_rows(without, lambda: obligations.open_question_ids(payload)), '', 'he answered it since the print')

    def test_the_count_of_missing_questions_can_be_wrong(self):
        """The outside reader, 28 Dec 2026: the signal wrote "missing 0" as a constant."""
        import orchestrator_log
        self.ask('Which bird house do we hang up? Reply `oak house` (my pick) or `tin house`.')
        self.ask('**#2706: the swing**\n- Reply: `swing up` or `drop swing`')
        self.ask('Should I buy the bench for #41234? Reply `yes` or `no`.')
        answer, _ = self.view(2706, asked=self.asked(_2706=['swing up', 'drop swing']))
        self.assertEqual(ps.count_open(self.root, answer), dict(open=3, missing=0), 'one stands in the row of its pull request, one names a pull request without a link')
        without = '\n'.join(line for line in answer.splitlines() if 'bird house' not in line)
        self.assertEqual(ps.count_open(self.root, without), dict(open=3, missing=1))
        log = Path(self.root)/'log.jsonl'
        with patch.dict(os.environ, {'AGENT_ORCHESTRATOR_LOG': str(log)}):
            ps.record_sent(self.root, 'Nothing needed from you.')
            ps.record_sent(self.root, without)
        self.assertEqual([(r['t'], r['sent'], r['missing']) for r in map(json.loads, log.read_text().splitlines())], [('pr-status-qa', True, 1)])
        import asked_questions
        with patch.object(asked_questions, 'open_rows', side_effect=OSError('locked')):
            self.assertEqual(ps.count_open(self.root, answer), dict(open=None, missing=None), 'unread is not zero')

    def test_open_questions_of_another_machine_are_said_to_be_missing(self):
        import asked_questions
        self.ask('Which bird house do we hang up? Reply `oak house` (my pick) or `tin house`.')
        with patch.object(asked_questions, 'elsewhere', return_value={'box': 2}):
            self.assertIn('2 open questions to you on box are not shown here.', self.view(2706)[0])
        self.assertNotIn('not shown here', self.view(2706)[0])

    def test_what_he_wrote_about_a_question_stands_in_its_row(self):
        import asked_questions
        self.ask('Which bird house do we hang up? Reply `oak house` (my pick) or `tin house`.')
        asked_questions.settle(self.root, [dict(t=time.time(), sid='chat', text='is the oak house heavy?')])
        self.assertIn('You wrote about this, and it was not read as an answer: “is the oak house heavy?”', self.view(2706)[0])

    def test_a_question_about_a_listed_pr_stands_once(self):
        self.ask('**#2706: the swing**\n- Reply: `swing up` or `drop swing`')
        self.assertIn('| About ', self.view(2706)[0], 'its PR row asks nothing')
        self.assertNotIn('| About ', self.view(2706, asked=self.asked(_2706=['swing up', 'drop swing']))[0])

    def test_questions_that_cannot_be_read_are_said_to_be_missing(self):
        import asked_questions
        with patch.object(asked_questions, 'open_rows', side_effect=OSError('locked')):
            self.assertIn('have no pull request could not be read', self.view(2706)[0])

    def test_an_ask_to_merge_that_we_took_back_is_off_until_it_is_asked_again(self):
        """28 Dec 2026: "please don't merge it yet" came two minutes after the ask, and the ask stood in the status for hours."""
        ask, other = self.said('Should I merge #2706 now? Reply `merge 2706` or `leave 2706`.'), self.said('Which text on #2759? Reply `short text` or `long text`.')
        back = self.said(f"**Please don't merge [#2706]({self.LINK}2706) yet.** We found a fault.\n\nDon't merge #2759 yet either.")
        again = self.said('Should I merge #2706 now? Reply `merge 2706` or `leave 2706`.')
        for events, words in (((ask, other, back), []), ((ask, back, again), ['merge 2706', 'leave 2706'])):
            replies = {}
            self.history(self.typed('go on'), *events, wanted=['2706', '2759'])
            newest = max((self.home/'.claude/projects'/ps._encoded(self.root)).glob('*.jsonl'), key=lambda p: p.stat().st_mtime_ns)
            ps.transcript_turns(newest, replies=replies)
            asked = ps.latest_asks(replies['asks'])
            self.assertEqual(asked['2706'][1], words)
        self.assertEqual(ps.latest_asks([['2026-12-20T10:00:00Z', '2759', ['short text', 'long text'], ''], ['2026-12-20T11:00:00Z', '2759', [], '']])['2759'][1],
                         ['short text', 'long text'], 'another choice stays')
        off, _ = self.view(2706, asked={'2706': [time.time(), [], '', '', '', {}]})
        self.assertIn('you were told not to merge it yet', self.row(off, 2706))

    def test_free_words_beside_a_copy_of_the_ask_leave_it_open_with_his_words_in_the_row(self):
        """The outside reader, 28 Dec 2026: one remark beside a copy of three questions closed all three. An ask that stays by mistake costs a line."""
        copy = 'What the bar looks like\n- Reply: short text (my pick) or long text '
        for words, still in (('The second one, it reads better.', True), ('I need more context. Tell me what it is.', True), ('why?', True), ('', True)):
            said = dict(q='x', verbatim_q=copy+words, a='', at=time.time()-10, source='said')
            answer, _ = self.view(2759, asked={'2759': [time.time()-60, ['short text', 'long text'], '', 'Which text do people read there?', '', {}]}, history={'2759': dict(questions=[], typed_questions=[said], unread=0)})
            self.assertEqual(table_of(answer, 2759) == 'needs', still, words)
            self.assertIn(words, self.row(answer, 2759))
        ask = dict(words=['short text', 'long text'], since=5)
        self.assertEqual([ps._answered('2759', ask, [(9, text)]) for text in ('short text', 'What the bar looks like: short text (my pick) or long text')], [True, False],
                         'both reply words are a copy of the ask')

    def test_a_report_of_an_agent_without_its_label_is_never_shown_as_his(self):
        """28 Dec 2026: a reminder of our own program and a worker's report stood behind "You:"."""
        reports = ('[from the nightly net] 1 rows new or changed; 0 are asks he typed.\n- h12 | owner t9 | #2747, is the comparison there?',
                   '#2747 abc12345f: the text is ready, nothing pushed. Only the walk is open. #2706 def45678a: 32 pass, 0 fail.',
                   '#2747: pushed once, head 0123456789abcdef0123456789abcdef01234567. Does the page still wait?')
        his = 'is #2747 the one in /tmp/shots/0a1b2c3d4e/bar.png?'
        rows = self.history(*(self.typed(t) for t in (*reports, his)), wanted=['2747', '2706'])
        self.assertEqual([r['verbatim_q'] for r in rows['2747']], [his])
        self.assertEqual(rows['2706'], [])
        quoted = self.history(self.said('#2816 is ready at abc12345f and waits for your word.'),
                              self.typed('#2816 is ready at abc12345f and waits for your word.\nwhat does that mean?'), wanted=['2816'])
        self.assertIn('what does that mean?', quoted['2816'][0]['verbatim_q'], 'a line of ours that he quotes is no report')
        old = [dict(q=t, verbatim_q=t, a='', at=i, source='session') for i, t in enumerate(reports)]
        self.assertEqual(ps.glance_pairs(dict(typed_questions=old), '2747'), [], 'a row an older version saved')

    def test_a_message_about_several_prs_shows_each_row_its_own_part(self):
        """28 Dec 2026: one message about four PRs stood whole in four rows."""
        link = self.LINK
        message = (f"I don't get {link}2811 explain it\n{link}2816 Well, isn't this helpful? It says there are 402 new rows. So should we close it?\n"
                   f'{link}2820 Is it slow? None of them may slow the start.')
        rows = self.history(self.typed(f'[Image #7]\n<pasted_content id="a">\n{message}\n</pasted_content id="a">'),
                            self.said('#2811, explained: it saves the choice.'), wanted=['2811', '2816', '2820'])
        self.assertEqual({n: [r['verbatim_q'] for r in found] for n, found in rows.items()}, {
            '2811': ["I don't get #2811 explain it None of them may slow the start."],
            '2816': ["#2816 Well, isn't this helpful? It says there are 402 new rows. So should we close it? None of them may slow the start."],
            '2820': ['#2820 Is it slow? None of them may slow the start.']})
        for text, parts in (('This is wrong. Fix it #2811. This is fine. Merge it #2816.', ('This is wrong. Fix it #2811.', 'This is fine. Merge it #2816.')),
                            ('Look at these:\n#2811 good\n#2816 bad', ('Look at these:\n#2811 good', 'Look at these:\n#2816 bad')),
                            ('is #2811 needed once #2816 is in? I doubt it.', ('is #2811 needed once #2816 is in? I doubt it.',)*2)):
            self.assertEqual(tuple(ps.his_part(text, n) for n in ('2811', '2816')), parts)
        # What he ordered is still read in the whole message: a hold behind the second PR holds the first one too.
        held = self.history(self.typed('merge #2811.\n#2816 is not done. Wait, do not merge #2811 yet'), wanted=['2811', '2816'])['2811']
        self.assertEqual(ps.merge_word_at(dict(typed_questions=held), '2811'), 0)

    def test_words_after_a_message_about_something_else_belong_to_no_pr(self):
        """28 Dec 2026: "and this can also ..." went on about a pasted message without a number, and stood at the PR named before it."""
        paste = lambda text: self.typed(f'<pasted_content id="a">\n{text}\n</pasted_content id="a">')
        thread = f'Kim Doe  [6:46 PM]\nHey, I opened a draft {self.LINK}2820\nyou can take it over\nSam Roe  [6:53 PM]\nthanks'
        rows = self.history(self.typed('merge #2811 when it is done'), paste('And maybe the server should say by itself what it can take'),
                            self.typed('And this can also go for everything else'), wanted=['2811'])['2811']
        self.assertEqual([r['q'] for r in rows], ['merge #2811 when it is done'])
        rows = self.history(self.typed('merge #2816'), paste('<hc from="t9">the walk is done</hc>'), self.typed('and this goes to the team'), wanted=['2816'])['2816']
        self.assertEqual(len(rows), 2, "an agent's message between ends nothing")
        self.assertEqual(self.history(paste(thread), wanted=['2820'])['2820'], [], 'a copied chat thread holds the words of others')

    def test_an_answer_stands_with_all_its_lines_and_none_about_another_pr(self):
        rows = self.history(
            self.typed('does #2811 keep the choice?'),
            self.said('#2706 is live.\n\n**#2811 keeps the choice:**\n- It saves the first answer.\n- It asks once\n\nIt costs nothing.\n\nYour part: reply `merge 2811`.\n\n**Separately:** the disk is full.\n\n'
                      '#2816 waits for its walk.\n- One row is open.'),
            self.typed('is #2816 slow? and is #2820 slow?'),
            self.said("**#2816: no.** It loads later.\n\nIt was measured twice.\n\n**#2820: yes, it's slow.**\n- The list loads first.\n  - 2 s on a phone.\n\n**Money:** nothing new."),
            wanted=['2811', '2816', '2820'])
        shown = {n: ps.glance_pairs(dict(typed_questions=r), n)[-1][2] for n, r in rows.items()}
        self.assertEqual(shown, {'2811': 'keeps the choice: It saves the first answer. It asks once · It costs nothing.',
                                 '2816': 'no. It loads later. It was measured twice.',
                                 '2820': "yes, it's slow. The list loads first. 2 s on a phone."})
        self.assertEqual(rows['2811'][0]['a'], '#2811 keeps the choice: It saves the first answer. It asks once', 'the line that decides stays by itself')

    def test_the_parts_of_an_answered_message_are_not_listed_as_open(self):
        """28 Dec 2026: the ledger had split one message, 14 s later, and each part stood as "not answered yet" beside its answer."""
        whole = dict(q='is the bar wide?', verbatim_q='is the bar wide? and is it slow?', a='No, it is narrow.', at=1000, source='session')
        parts = [dict(q='and is it slow?', a='', at=1014), dict(q='is there a picture?', a='', at=1014), dict(q='and is it slow?!', a='', at=9000)]
        merged = ps.merge_history(dict(questions=parts), [whole], [], [])
        self.assertEqual([q['q'] for q in merged['typed_questions']], ['is the bar wide?', 'is there a picture?', 'and is it slow?!'])

    def test_an_ask_in_a_table_of_ours_reaches_him_and_names_what_is_missing(self):
        """28 Dec 2026: 13 rows with an open question stood in "being worked on"."""
        replies = {}
        table = (f'**1. Needs you**\n\n| What | My pick | Reply |\n|---|---|---|\n| [#2811]({self.LINK}2811): save the first choice of a member | Merge, it is the most urgent | `merge 2811` / `leave 2811` |\n'
                 f'| [#2816]({self.LINK}2816): find the door behind a visit | Once checks pass | `yes 2816` / `leave 2816` |\n')
        self.history(self.said(f'**Your part:**\n1. `merge 2811`: saves the choice for everyone ([#2811]({self.LINK}2811)).\n2. `merge 2820 and note` (my pick), or just `merge 2820` ([#2820]({self.LINK}2820)).'),
                     self.said(table), wanted=['2811', '2816', '2820'])
        ps.transcript_history([self.root], {'2811', '2816', '2820'}, budget=30, replies=replies)
        asked = ps.latest_asks(replies['asks'])
        self.assertEqual(asked['2811'][3:], ['save the first choice of a member. My pick: Merge, it is the most urgent', '', {'merge 2811': 'saves the choice for everyone (#2811)'}])
        now = time.time()
        with contextlib.redirect_stderr(__import__('io').StringIO()):
            answer, _ = self.view(2811, 2816, 2820, asked={n: [now, *row[1:]] for n, row in asked.items()})
        cells = {n: columns(self.row(answer, n))[1].replace(', not ready yet: newest version not proven yet', '') for n in (2811, 2816, 2820)}
        self.assertEqual({table_of(answer, n) for n in cells}, {'needs'})
        self.assertEqual(cells, {
            2811: '**Save the first choice of a member. My pick: Merge, it is the most urgent**<br>‘merge 2811’: saves the choice for everyone (#2811)<br>‘leave 2811’: stays open, nothing goes live',
            2816: '**Find the door behind a visit. My pick: Once checks pass**<br>‘yes 2816’<br>‘leave 2816’: stays open, nothing goes live<br>Missing here: what ‘yes 2816’ does',
            2820: '**Merge it now?**<br>‘merge 2820 and note’ (my pick)<br>‘merge 2820’: goes live once its checks pass<br>'
                  'Missing here: the question in plain words, what ‘merge 2820 and note’ does'})

    def test_a_copy_of_the_print_and_a_table_without_replies_never_hide_the_list_of_asks(self):
        listed = self.reports/'questions-1.md'
        listed.write_text(f'- [#2811]({self.LINK}2811) Which lower bar should members see? `bar 2` (rec): one line high. `bar 1`: with the price.\n\n'
                          f'| Question | Money |\n|---|---|\n| #2811 `bar 1` / `bar 2` | about 3 a week |\n')
        time.sleep(.01)
        (self.reports/'questions-and-answers.md').write_text(f'## [#2811 A bar]({self.LINK}2811)\n**You:** is it nice?\n\n→ Yes.\n')
        ask = ps.standing_asks('org/repo')['2811']
        self.assertEqual((ask['words'], ask['pick'], ask['effects']), (['bar 2', 'bar 1'], 'bar 2', {'bar 2': 'one line high', 'bar 1': 'with the price'}))
        self.assertIn('Which lower bar', ask['question'])

    def test_his_words_reach_their_answer_in_every_form_he_used_on_24_december(self):
        rows = self.history(
            self.typed(f'[Image #550]should the buttons stand below each other? {self.LINK}2048'), self.typed(f'or one button for {self.LINK}2048?'),
            self.said('Agreed on both, tonight.'),
            self.typed('what else is open?'), self.said('**#2339** which form felt better? `better`, `worse` or `same`.'),
            self.typed('better on the code screen'), self.said('**You liked the new one more.** What you felt:\n\n- The keyboard closes by itself.\n\nNo, the code screen is not better on every phone yet.'),
            self.typed(f'{self.LINK}2798 keep the small row at the bottom'),
            self.said('| PR | Words | Next |\n|---|---|---|\n| [#2798](u) card | Keep the small row? → the small row stays at the bottom | tonight |'),
            wanted=['2048', '2339', '2798'])
        self.assertEqual({r['a'] for r in rows['2048']}, {'Agreed on both, tonight.'})
        self.assertNotIn('550', rows, 'a picture is no pull request')
        self.assertEqual([(r['verbatim_q'], r['a']) for r in rows['2339']], [('#2339 better on the code screen', 'You liked the new one more. What you felt: The keyboard closes by itself.')])
        self.assertEqual(rows['2798'][-1]['a'], 'the small row stays at the bottom')

    def test_a_time_our_reply_named_is_the_time_shown(self):
        at = datetime(2026, 12, 24, 20, 0).astimezone().timestamp()
        for text, clock in (('#2820 is ready about 23:30.', (24, 23, 30)), ('#2820 is ready at 01:30.', (25, 1, 30)), ('#2820 failed at 19:10.', None)):
            got = {n: due for n, _, due in ps.promised_times(text, datetime.fromtimestamp(at, timezone.utc).isoformat())}
            moment = datetime.fromtimestamp(got['2820']).astimezone() if '2820' in got else None
            self.assertEqual(moment and (moment.day, moment.hour, moment.minute), clock, text)

    def test_first_call_without_saved_data_lists_every_pr_and_exits_zero(self):
        self.standing_list()
        answer, code = self.view(2706, 2820, saved=False, error=6)  # the list needs six seconds on a busy Mac
        self.assertEqual(code, 0)
        self.assertIn('| not read yet | **Merge it now?**<br>‘merge 2706’ (my pick)', words(self.row(answer, 2706)))
        self.assertIn('its proof is being checked again', self.row(answer, 2820))
        warm, code = self.view(2706, 2820, error=5)
        self.assertEqual(code, 0)
        self.assertNotIn('Saved PR list', warm, 'a warm call waits long enough for the live list')

    # 2026-12-24, 19:27: the first real run after a landing. The view was 90 minutes old, so his newest words on five PRs
    # were missing; one row offered pieces of a link as reply words; and the answer was 34 KB long.
    def chat(self, *events):
        return self.history(*events, wanted=['1'])

    def asked(self, **asks):
        return {n[1:]: [time.time()-7300, words, words[0], ''] for n, words in asks.items()}

    def five(self):
        link = self.LINK
        self.chat(
            self.typed(f'#2758\nmerge and deploy for 25% and tell the team about this as well'),
            self.said("#2758 at 25%: not merged yet. It conflicts with newer checkout code."),
            self.typed(f'merge when ready {link}2706'),
            self.said('#2706: has 5 conflicts to fix first, then it merges.'),
            self.typed(f'<pasted_content id="a1">\nthis can be simplified into 1 bar with a saved label, redesign it to look simple {link}2757\n</pasted_content id="a1">'),
            self.said('Yes, one bar is simpler. #2757 is being redesigned now.'),
            self.typed(f'<pasted_content id="a2">\n{link}2759 great also include it in the settings. When people click on the grade, there should be a tool tip\n</pasted_content id="a2">'),
            self.said('#2759: the tool tip comes, with up to 3 next steps.'),
            self.typed(f'<pasted_content id="a3">\n{link}2684 Make sure the bot reads every suggestion. Once you are done, then merge this\n</pasted_content id="a3">'),
            self.said('#2684: the bot reads every suggestion and reports in its channel.'))
        return self.view(2706, 2757, 2759, 2684, 2758, read_at=time.time()-7250, asked=self.asked(  # read before he typed these
            _2706=['merge 2706', 'changes'], _2757=['merge 2757', 'hold 2757'], _2684=['design yes', 'changes']),
            history={'2706': dict(unread=0, questions=[dict(q='Is #2706 safe?', a="Please don't merge it yet.", at=time.time()-9000,
                                                            answer_at=time.time()-8990, source='session')]),
                     **{str(n): dict(questions=[], unread=0) for n in (2757, 2759, 2684, 2758)}})[0]

    def test_his_newest_words_on_the_five_prs_stand_in_the_first_answer(self):
        answer = self.five()
        for number, words in ((2706, 'merge when ready'), (2757, 'simplified into 1 bar'), (2759, 'include it in the settings'),
                              (2684, 'reads every suggestion'), (2758, 'merge and deploy for 25%')):
            with self.subTest(number=number):
                self.assertIn(words, self.row(answer, number))
        self.assertIn('Questions as of '+datetime.now().astimezone().strftime('%H:%M'), answer)
        self.assertNotIn('min ago', answer)

    def test_his_later_word_closes_the_older_ask_and_the_older_answer(self):
        answer = self.five()
        for number in (2706, 2757, 2684):
            with self.subTest(number=number):
                self.assertNotIn('‘', self.row(answer, number))
                self.assertNotIn('says not to merge yet', self.row(answer, number))

    def test_an_ask_repeated_after_his_merge_word_is_not_shown_again(self):
        self.chat(self.typed(f'merge when ready {self.LINK}2706'), self.said('#2706: queued.'),
                  self.typed(f'merge {self.LINK}2757'), self.typed(f"actually don't merge {self.LINK}2757"))
        later = time.time()-60
        answer = self.view(2706, 2757, asked={str(n): [later, [f'merge {n}', 'changes'], '', ''] for n in (2706, 2757)})[0]
        self.assertNotIn('‘', self.row(answer, 2706))
        self.assertIn('‘changes’', self.row(answer, 2757))

    def test_a_long_dictated_message_is_shown_though_its_first_words_ask_nothing(self):
        self.chat(self.typed(f'<pasted_content id="a4">\n{self.LINK}2759 great also show it when clicked on the settings inline maybe at the top also '
                             'in some cases it looks off with the layout whereas in most it looks good. And when people click on the grade, '
                             'there should be a tool tip\n</pasted_content id="a4">'))
        self.assertIn('great also show it', self.row(self.view(2759)[0], 2759))

    def test_a_merge_order_of_his_outranks_an_older_answer_that_says_wait(self):
        asked = dict(q='is #2706 safe?', a="Please don't merge it yet.", at=100, answer_at=110, source='session')
        for text, at, wait in (('merge when ready #2706', 200, False), ('merge when ready #2706', 105, True),
                               ('can you merge #2706?', 200, True), ("don't merge #2706", 200, True)):
            said = dict(q=text, verbatim_q=text, a='', at=at, source='said')
            self.assertEqual(ps.not_yet(dict(typed_questions=[asked, said])), wait, (text, at))

    def test_another_choice_or_a_question_of_his_leaves_the_ask_open(self):
        self.chat(self.typed(f'should we change the color {self.LINK}2757 ?'), self.said('#2757: no.'),
                  self.typed(f'fix the color {self.LINK}2759'), self.said('#2759: done.'))
        answer = self.view(2757, 2759, asked=self.asked(_2757=['merge 2757', 'hold 2757'], _2759=['short text', 'long text']))[0]
        self.assertIn('hold 2757', self.row(answer, 2757))
        self.assertIn('‘short text’', self.row(answer, 2759))

    def test_a_chat_that_could_not_be_read_is_named_and_keeps_the_old_time(self):
        import transcript_index
        self.chat(self.typed(f'merge when ready {self.LINK}2706'))
        with patch.object(ps, 'transcript_turns', side_effect=transcript_index.Deferred('catching up')):
            answer = self.view(2706)[0]
        self.assertIn('1 chats changed since then and are not read yet', answer)
        with patch.object(ps, 'new_chat_rows', side_effect=OSError('folder')):
            self.assertIn('1 chats changed since then', self.view(2706)[0])

    def test_a_killed_refresh_no_longer_hides_what_was_read(self):
        data = dict(snapshot(), prs=[pr(12)], authored_open=[12], review_requested=[], session_prs=[])
        saved = dict(snapshot=data, facts=dict(history={'12': dict(questions=[], unread=0)}), phase='actions',
                     refresh_started_at=time.time()-900, questions_at=time.time()-900)
        self.assertTrue(ps.cached_projection(data, saved, live=True)['history']['12']['read_failed'])
        new = dict(rows={}, replies={}, unread=0, at=time.time())
        with patch.object(ps, 'facts_path', return_value=self.home/'view.json'):
            saved = ps.with_new_chats(self.root, saved, data, new)
        self.assertNotIn('read_failed', ps.cached_projection(data, saved, live=True)['history']['12'])

    def test_a_pr_opened_after_the_saved_read_counts_as_read(self):
        data = dict(snapshot(), prs=[dict(pr(12), createdAt='2099-01-01T00:00:00Z'), dict(pr(13), createdAt='2020-01-01T00:00:00Z')])
        saved = dict(facts={}, questions_at=time.time())
        history = ps.with_new_chats(self.root, saved, data, dict(rows={}, replies={}, unread=1, at=1))['facts']['history']
        self.assertTrue(ps.was_read(history['12']))
        self.assertFalse(ps.was_read(history['13']))

    def test_the_read_is_kept_unless_a_newer_one_was_saved(self):
        view = self.home/'view.json'
        data = dict(snapshot(), prs=[pr(12)])
        saved = dict(saved_at=5, questions_at=7, snapshot=data, facts=dict(history={}))
        for on_disk, kept in ((5, 99), (6, 7)):
            view.write_text(json.dumps(dict(saved, saved_at=on_disk)))
            with patch.object(ps, 'facts_path', return_value=view):
                ps.with_new_chats(self.root, saved, data, dict(rows={}, replies={}, unread=0, at=99))
            self.assertEqual(json.loads(view.read_text())['questions_at'], kept)

    def test_a_note_whose_first_cell_is_a_link_offers_no_reply_words(self):
        (self.reports/'questions-1.md').write_text(f"""## 1. Ready
| Reply | What it does | Pick |
|---|---|---|
| **merge 2789** / **hold 2789** | [#2789]({self.LINK}2789) | merge 2789 |
| [#2789]({self.LINK}2789) | the sub heading goes first, then `merge 2789` |
| **merge 2706** / **changes** | [#2706]({self.LINK}2706) | merge 2706 |
""")
        asks = ps.standing_asks('org/repo')
        self.assertNotIn('2789', asks)
        self.assertEqual(asks['2706']['words'], ['merge 2706', 'changes'])

    def test_a_closed_pr_gets_its_link_and_a_ticket_stays_plain(self):
        urls = {'2789': self.LINK+'2789'}
        self.assertEqual(ps.link_pr_mentions('[POI-12] after #2512, not #2999, step #300 or #41', urls),
                         f'[POI-12] after [#2512]({self.LINK}2512), not #2999 (link unavailable), step #300 or #41 (link unavailable)')

    def test_the_short_answer_is_the_table_and_every_ask_and_the_rest_comes_on_request(self):
        import argparse, io
        ask = dict(target='nightly pass', link='https://example.com/x', detail='May it run?', replies=['yes', 'no'], at=1)
        answer = self.view(2706, other_actions=[ask])[0]
        self.assertIn('[nightly pass](https://example.com/x) May it run?', answer)
        self.assertNotIn('## Actionable', answer)
        self.assertIn('2706', self.row(answer, 2706))
        data = dict(snapshot(), prs=[pr(2706)], authored_open=[2706], review_requested=[], session_prs=[], glance_required=True)
        ps.verify_answer(data, answer)
        with self.assertRaises(ValueError):
            ps.verify_answer(data, answer+f'\n| [#7 x]({self.LINK}7) | a | b | c |')
        with self.assertRaises(ValueError):
            ps.verify_answer(dict(data, prs=[pr(2706), pr(2707)], authored_open=[2706, 2707]), answer)

    def test_an_old_open_question_is_written_down_and_no_longer_compared(self):
        state, lines = ps._turn_init(), []
        class Out:
            def append(self, name, line): lines.append((name, line))
        ask = dict(type='user', timestamp='2026-12-20T10:00:00Z', origin=dict(kind='human'), message=dict(role='user', content='Is #2706 safe?'))
        reply = lambda at: dict(type='assistant', timestamp=at, message=dict(stop_reason='end_turn', content=[dict(type='text', text='#2706 is safe.')]))
        ps._turn_step(state, ask, Out())
        ps._turn_step(state, reply('2026-12-20T10:01:00Z'), Out())
        self.assertEqual(len(state['open']), 1)
        ps._turn_step(state, reply('2026-12-21T10:01:00Z'), Out())
        self.assertEqual(state['open'], [])
        rows = [json.loads(line) for name, line in lines if name == 'turns']
        self.assertEqual([(row[2], row[3]) for row in rows], [('Is #2706 safe?', {'2706': ['#2706 is safe.']})])


if __name__ == "__main__":
    unittest.main()
