#!/usr/bin/env python3
"""Public-safe replays of local changes being offered while GitHub still shows the old result."""
import datetime as dt
import json
import unittest
from unittest.mock import Mock, patch

import ship_evidence as se
import overview
import pr_status
import work_queue
import outbound_message
import io
import os
import contextlib
import sys
import obligations
import tempfile
from pathlib import Path
import record_sync

A, B = 'a' * 40, 'b' * 40
IMAGE = 'https://github.com/user-attachments/assets/example-picture'
VIDEO = 'https://github.com/user-attachments/assets/example-video'
POINT = 'The new button and status note are visible together.'
ASK = dict(id='f' * 64, at=200)


def published(head=B, captured=220, reviewed=240, asks=(ASK,)):
    body = (f'## Test matrix (head {head})\nLight tier\n'
            f'## Screenshots (head {head})\n{POINT}\n![After]({IMAGE})\n'
            f'## Verification runs (head {head})\n{VIDEO}\n')
    media = [dict(kind=kind, url=url, head=head, at=captured, checked_at=reviewed,
                  paths=['src/Button.tsx', 'fixtures/state.json'])
             for kind, url in [('pictures', IMAGE), ('video', VIDEO)]]
    proof = dict(asks={a['id']: POINT for a in asks}, media=media)
    return dict(number=42, state='OPEN', headRefOid=head, body=se.prepare_body(body, head, asks, proof, reviewed),
                updatedAt='2027-01-01T00:00:00Z', lastEditedAt='1970-01-01T00:04:00Z',
                createdAt='1970-01-01T00:01:00Z',
                files=dict(nodes=[dict(path='src/Button.tsx')], pageInfo=dict(hasNextPage=False)))


class Publication(unittest.TestCase):
    def test_material_question_remains_a_relevant_ask_in_batch_and_single_reads(self):
        words = ('https://github.com/example/repo/pull/42 We should probably warn the customer '
                 'about duplicates, right? Also, should this not be a button?')
        self.assertTrue(obligations.question_only(words), 'control must reproduce the unchanged old reader')
        with patch('decision_ledger.policy_roots', return_value=['/fixture']), \
             patch.object(obligations, '_ledger_text', return_value='native ledger'), \
             patch.object(obligations, 'store_state', return_value=({}, {})), \
             patch.object(obligations, 'ledger_asks', return_value=[(200, 'fixture-session', words)]):
            batch = se.relevant_asks('/fixture', 'example/repo')
            one = se.relevant_asks('/fixture', 'example/repo', 42)
        self.assertEqual(batch['42'], one)
        self.assertEqual(len(one), 1)
        self.assertFalse(se.material_request('Is the test suite green?'))

    def test_a_new_material_ask_invalidates_a_previously_green_cached_read(self):
        pull = dict(number=42, reviewCurrent=[], reviewRefresh=False)
        with patch.object(se, 'relevant_asks', return_value={'42': [ASK]}):
            se.invalidate_after_read('/fixture', 'example/repo', [pull], 150)
        self.assertTrue(pull['reviewCurrent'])
        self.assertTrue(pull['reviewRefresh'])
        other = dict(number=43, reviewCurrent=[])
        with patch.object(se, 'relevant_asks', return_value={'42': [ASK]}):
            se.invalidate_after_read('/fixture', 'example/repo', [other], 150)
        self.assertEqual(other['reviewCurrent'], [])

    def test_local_B_with_pictures_and_notes_cannot_offer_hosted_A(self):
        hosted = published(A, asks=(), reviewed=150, captured=100)
        self.assertIn('not the pushed', se.current_review(hosted, B, [ASK], ['src/Button.tsx'], now=300)[0])
        self.assertTrue(se.current_review(hosted, A, [ASK], ['src/Button.tsx'], now=300))
        # The real handback omitted a SHA and ran in another checkout. Even a perfectly
        # valid A receipt must not become evidence for the unspoken local B.
        with patch('monitoring_only.origin_slug', return_value='example/repo'):
            observe = Mock(return_value=[])
            why = se.claim_problem('/different-checkout', '#42 is ready. Reply `merge 42`.', observe)
            self.assertIn('proposed version was not identified', why)
            observe.assert_not_called()

    def test_current_pushed_body_media_and_ask_pass(self):
        self.assertEqual(se.current_review(published(), B, [ASK], ['src/Button.tsx'], now=300), [])

    def test_local_media_or_changed_body_or_new_ask_cannot_pass(self):
        original = published()
        for pull, asks in [(dict(original, body=original['body'].replace(IMAGE, '/tmp/new.png')), [ASK]),
                           (dict(original, body=original['body'] + '\nSuperseded note'), [ASK]),
                           (original, [dict(id='e' * 64, at=260)])]:
            self.assertTrue(se.current_review(pull, B, asks, ['src/Button.tsx'], now=300))

    def test_unchanged_media_keeps_actual_capture_and_needs_scope_proof(self):
        pull = published(B, captured=100)
        record = json.loads(se.CURRENT.search(pull['body'])[1])
        for point in record['media']:
            point.update(head=A, reuse='Source and fixture content stayed identical.')
        pull['body'] = se.CURRENT.sub('', pull['body']).rstrip() + '\n\n<!-- review-current: ' + json.dumps(record) + ' -->\n'
        equal = Mock(return_value=True)
        self.assertEqual(se.current_review(pull, B, [ASK], ['src/Button.tsx'], equal, now=300), [])
        self.assertEqual(equal.call_args.args, (A, B, ['src/Button.tsx', 'fixtures/state.json']))
        self.assertTrue(se.current_review(pull, B, [ASK], ['src/Button.tsx'], now=300))

    def test_nonvisual_and_existing_unmodified_visual_PR_need_no_new_marker(self):
        pull = dict(headRefOid=B, body=f'## Test matrix (head {B})\nBackend log formatting.',
                    updated_at=250, lastEditedAt=None, createdAt=250)
        self.assertEqual(se.current_review(pull, B, [ASK], [], now=300), [])
        old = published(B, asks=())
        old['body'] = se.CURRENT.sub('', old['body'])
        self.assertEqual(se.current_review(old, B, [], ['src/Button.tsx'], now=300), [])

    def test_conditions_other_threads_negation_and_inline_merge_reply(self):
        for text in ['#42 is not ready.', 'I cannot call #42 ready.', 'If #42 is ready, merge it.', '> #42 is ready.',
                     'Example: #42 is ready.', 'Nothing else is ready, but #42 needs investigation.',
                     'https://github.com/other/repo/pull/42 is ready.']:
            self.assertEqual(se.readiness_claims(text, 'example/repo'), {}, text)
        self.assertIn('42', se.readiness_claims('When tests finish we can decide. #42 is ready now.', 'example/repo'))
        self.assertIn('42', se.readiness_claims('Reply `merge 42`.', 'example/repo'))
        self.assertEqual(se.readiness_claims(f'Ready: merge #42 at {B}. Reply `merge 42`.', 'example/repo')['42'], B)

    def test_ordinary_chat_pre_send_check_action_reads_publication(self):
        with patch.object(sys, 'stdin', io.StringIO('Nothing needed from you.\n#42 is ready.')), \
             patch.object(se, 'claim_problem', return_value='hosted version A is older than proposed B') as checked, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(outbound_message.main(['check-action', '-']), 1)
        checked.assert_called_once()
        self.assertIn('hosted version A', output.getvalue())

    def test_unknown_is_not_a_worker_refresh_or_a_merge(self):
        p = dict(number=42, state='OPEN', reviewCurrent=['scope unread'], reviewRefresh=False, isDraft=False)
        self.assertIsNone(work_queue.pr_assignment(p, {}))
        for more in [dict(reviewRefresh=True, finishLineSafety=dict(state='hold')), dict(reviewRefresh=True)]:
            self.assertIsNone(work_queue.pr_assignment(dict(p, **more), {'42': 'hold'}))
        request = work_queue.pr_assignment(dict(p, reviewRefresh=True), {})
        self.assertIn('/sk:ship-update-pr', request[1])
        self.assertIn('push the proposed head', request[1])
        self.assertIn('no merge or close is authorized', request[1])

    def test_real_inventory_to_queue_to_stored_overview_uses_one_binding_read(self):
        route = Mock(login='owner')
        pull = published(A, asks=(), reviewed=150, captured=100)
        pull.update(title='Button change', url='https://github.com/example/repo/pull/42', isDraft=False,
                    author=dict(login='owner'), headRefName='feature/button', mergeStateStatus='CLEAN',
                    commits=dict(nodes=[dict(commit=dict(oid=A, statusCheckRollup=None))]))
        route.graphql.return_value = [dict(data=dict(viewer=dict(login='owner'), search=dict(issueCount=1, nodes=[pull])))]
        with patch.object(se, 'relevant_asks', return_value={'42': [ASK]}) as bindings, \
             patch.object(overview, 'screen_rule', return_value=lambda p: p.endswith('.tsx')):
            prs = pr_status.authored_check_rollups(route, 'example/repo')
            se.annotate('/fixture', 'example/repo', prs, route)
            se.annotate('/fixture', 'example/repo', prs, route)  # send_prs sees the queue cache
        bindings.assert_called_once_with('/fixture', 'example/repo')
        self.assertNotIn('_review_body', prs[0])
        self.assertTrue(prs[0]['reviewRefresh'])
        self.assertIn('Refresh review proof', work_queue.pr_assignment(prs[0], {})[0])
        with patch('boundaries.without_other', side_effect=lambda value, profile: value), \
             patch('record_sync.private', return_value=False):
            rows = overview.rows_of(prs, '2027-01-01T00:00:00Z', 'personal')
        self.assertEqual(rows[0]['data']['reviewCurrent'], prs[0]['reviewCurrent'])
        now = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
        pick = dict(pr=42, at='2026-12-31T00:00:00Z', by='lead', data=dict(pick='merge', member='Button', why='Clearer action', head=A))
        result = overview.item(dict(picks=[pick]), rows[0], now)
        self.assertEqual(result['group'], 'wait')
        self.assertEqual(result['ours'], '')


class PlainCaptureEvidence(unittest.TestCase):
    C = 'c' * 40

    def plain(self):
        pull = published(B)
        pull['body'] = se.CURRENT.sub('', pull['body']) + (
            '\nThe screenshots were recaptured on `aaaaaaaaaa`. '
            'The video and original export ran on `ccccccccc`. '
            'The final code changes only server-side processing and its tests. '
            'The web tree and shared dependencies are unchanged. '
            'The fixture produced byte-identical results on the final head. '
            'Web tests and type checking carry over from the unchanged site at `ddddddddd`.\n')
        return pull

    def comparison(self, paths=()):
        compare = se.CaptureComparison('/fixture', 'example/repo', None,
                                       lambda p: p.endswith('.tsx'), self.plain()['body'])
        compare.changes = Mock(return_value=list(paths))
        return compare

    def test_real_prose_keeps_distinct_capture_heads_without_marker(self):
        pull = self.plain()
        compare = self.comparison(['backend/processing.ts', 'backend/_shared/transport.ts', 'processing.test.ts'])
        self.assertEqual(se.current_review(pull, B, [ASK], ['web/Button.tsx'], compare, now=300), [])
        self.assertEqual([call.args[:2] for call in compare.changes.call_args_list],
                         [('aaaaaaaaaa', B), ('ccccccccc', B)])

    def test_headings_unrelated_sha_and_comment_bump_do_not_cover_followup(self):
        pull = published()
        pull['body'] = se.CURRENT.sub('', pull['body']) + '\nTests ran on `ddddddddd`.'
        pull['updatedAt'] = '2027-01-02T00:00:00Z'
        bad = se.current_review(pull, B, [ASK], ['web/Button.tsx'], now=300)
        self.assertTrue(any('pictures need one unambiguous' in row for row in bad))
        self.assertTrue(any('video need one unambiguous' in row for row in bad))

    def test_fresh_ask_invalidates_prose_even_with_equal_runtime(self):
        pull = self.plain()
        pull['lastEditedAt'] = '1970-01-01T00:04:00Z'
        pull['updatedAt'] = '1970-01-01T00:04:30Z'  # a comment after the fresh ask
        bad = se.current_review(pull, B, [dict(ASK, at=260)], ['web/Button.tsx'], self.comparison(), now=300)
        self.assertIn('hosted description predates a relevant follow-up ask', bad)

    def test_full_runtime_sibling_shared_dependency_fixture_and_unknown_changes_fail(self):
        for path in ['web/Sibling.ts', 'web/Button.tsx', 'shared/transport.ts', 'package.json',
                     'pnpm-lock.yaml', 'fixtures/state.json', 'backend/fixtures/state.json',
                     'backend/config.ts', 'unknown/runtime.ts']:
            with self.subTest(path=path):
                bad = se.current_review(self.plain(), B, [ASK], ['web/Button.tsx'], self.comparison([path]), now=300)
                self.assertTrue(any('runtime tree changed' in row for row in bad))

    def test_older_media_require_explicit_reuse_and_ambiguous_captures_fail(self):
        pull = self.plain()
        pull['body'] = pull['body'].replace('dependencies are unchanged', 'dependencies were tested')
        self.assertTrue(se.current_review(pull, B, [ASK], ['web/Button.tsx'], self.comparison(), now=300))
        pull = self.plain()
        pull['body'] += '\nThe screenshots were captured on `' + B + '`.'
        self.assertTrue(any('unambiguous' in row for row in se.current_review(
            pull, B, [ASK], ['web/Button.tsx'], self.comparison(), now=300)))

    def test_media_attachment_must_have_its_kind_in_its_own_section(self):
        pull = self.plain()
        pull['body'] = pull['body'].replace(f'![After]({IMAGE})', IMAGE)
        self.assertTrue(any('no hosted pictures attachment' in row for row in se.current_review(
            pull, B, [ASK], ['web/Button.tsx'], self.comparison(), now=300)))

    def test_hosted_comparison_requires_actual_capture_merge_base_full_head_and_complete_files(self):
        good = dict(status='ahead', base_commit=dict(sha=A), merge_base_commit=dict(sha=A),
                    commits=[dict(sha=B)], files=[])
        for diff, expected in [(good, True), (dict(good, status='diverged'), False),
                               (dict(good, merge_base_commit=dict(sha=self.C)), False),
                               (dict(good, commits=[dict(sha=self.C)]), False),
                               (dict(good, files=[dict(filename='backend/a.ts')] * 300), False),
                               (dict(good, truncated=True), False)]:
            with self.subTest(diff=diff), patch('monitoring_only.origin_slug', return_value='other/repo'):
                compare = se.CaptureComparison('/fixture', 'example/repo', Mock(return_value=diff),
                                               lambda p: p.endswith('.tsx'), self.plain()['body'])
                self.assertEqual(compare('aaaaaaaaaa', B, ['web/Button.tsx']), expected)

    def test_unhosted_sibling_capture_cannot_pass_using_local_objects(self):
        route = Mock(side_effect=RuntimeError('unknown commit'))
        with patch.object(se.subprocess, 'run', side_effect=AssertionError('no local Git')) as git:
            compare = se.CaptureComparison('/worker', 'example/repo', route,
                                           lambda p: p.endswith('.tsx'), self.plain()['body'])
            self.assertFalse(compare(A, B, ['web/Button.tsx']))
        git.assert_not_called()
        self.assertIn('retake this media kind on a known pushed commit', compare.problem)

    def test_hosted_unchanged_pictures_and_current_video_pass(self):
        pull = self.plain()
        pull['body'] = pull['body'].replace('`ccccccccc`', '`' + B + '`')
        diff = dict(status='ahead', base_commit=dict(sha=A), merge_base_commit=dict(sha=A),
                    commits=[dict(sha=B)], files=[dict(filename='backend/processing.ts')])
        route = Mock(return_value=diff)
        compare = se.CaptureComparison('/fixture', 'example/repo', route,
                                       lambda p: p.endswith('.tsx'), pull['body'])
        self.assertEqual(se.current_review(pull, B, [ASK], ['web/Button.tsx'], compare, now=300), [])
        route.assert_called_once_with(['api', f'repos/example/repo/compare/aaaaaaaaaa...{B}'])

    # Learning capture-visible-scope-20270102: a selected content tree does not
    # promote its service ancestor into the captured surface. Test inputs still count.
    def scoped_pull(self, files):
        pull = self.plain()
        pull['body'] = pull['body'].replace('`ccccccccc`', '`' + B + '`')
        pull['files']['nodes'] = [dict(path=p) for p in files]
        return pull

    def scoped_route(self, pull, changed):
        diff = dict(status='ahead', base_commit=dict(sha=A), merge_base_commit=dict(sha=A),
                    commits=[dict(sha=B)], files=[dict(filename=p) for p in changed])
        def read(args):
            if '/compare/' in args[1]:
                return diff
            if '/files?' in args[1]:
                return [dict(filename=p['path']) for p in pull['files']['nodes']]
            return dict(pull, state='open', head=dict(sha=B))
        return Mock(side_effect=read)

    def scoped_reviews(self, pull, changed):
        # Use the real screen rule, including the shared ui-text selection. Both
        # provider routes must apply the same test exclusion and tree comparison.
        with patch('monitoring_only.project_manifest', return_value=({}, None)), \
             patch.object(se, 'relevant_asks', return_value={'42': [ASK]}):
            direct = se.observe_current('/fixture', 'example/repo', 42, B,
                                        route=self.scoped_route(pull, changed), asks=[ASK])
            inventory = dict(pull)
            se.annotate('/fixture', 'example/repo', [inventory], self.scoped_route(pull, changed))
        return direct, inventory['reviewCurrent']

    def test_shared_ui_text_does_not_make_server_processing_visible(self):
        pull = self.scoped_pull(['web/components/Button.tsx',
                                 'service/functions/_shared/ui-text/en/example.ts'])
        changed = ['service/functions/_shared/transport.ts', 'service/functions/module/index.ts',
                   'service/functions/module/answer_test.ts', 'service/functions/module/model.ts',
                   'service/functions/module/model_test.ts']
        self.assertTrue(se.reuse_proof(pull['body']))
        self.assertEqual(self.scoped_reviews(pull, changed), ([], []))

    def test_content_siblings_runtime_inputs_and_unknowns_still_require_recapture(self):
        pull = self.scoped_pull(['web/components/Button.tsx',
                                 'service/functions/_shared/ui-text/en/example.ts'])
        for path in ['service/functions/_shared/ui-text/fr/sibling.ts',
                     'service/functions/_shared/ui-text/data.json', 'web/components/Sibling.ts',
                     'web/generated/page.html', 'shared/runtime.ts', 'unknown/runtime.ts',
                     'service/functions/module/schema.sql', 'tests/fixtures/state.json',
                     'e2e/mock-data/foo.json', 'web/__tests__/fixtures/state.json',
                     'web/tests/seed.json', 'tests/package.json', 'backend/fixtures/state.json',
                     'service/functions/module/mock-data.json', 'pnpm-lock.yaml']:
            with self.subTest(path=path):
                for bad in self.scoped_reviews(pull, [path]):
                    self.assertTrue(any('runtime tree changed' in row for row in bad), bad)

    def test_test_only_changes_never_count_as_visible_or_runtime_changes(self):
        tests = ['web/Button.test.tsx', 'web/Button.spec.ts', 'web/answer_test.ts',
                 'web/answer_test.mjs', 'web/tests/Only.tsx', 'web/nested/__tests__/Only.tsx',
                 'service/functions/_shared/ui-text/en/example_test.ts',
                 'service/functions/_shared/ui-text/tests/Only.ts', 'ios/Feature/FooTests.swift',
                 'tests/fixtures/state.test.ts', 'e2e/mock-data/foo_test.ts']
        pull = self.scoped_pull(['web/components/Button.tsx',
                                 'service/functions/_shared/ui-text/en/example.ts'] + tests)
        self.assertEqual(self.scoped_reviews(pull, tests), ([], []))
        # Excluding tests is independent of reuse prose and of the supplied screen rule.
        compare = se.CaptureComparison('/fixture', 'example/repo', None, lambda p: True, '')
        compare.changes = Mock(return_value=tests)
        self.assertTrue(compare(A, B, tests))
        # A test-only PR owes no media on either route, even when it is TSX or ui-text.
        pull = self.scoped_pull(tests)
        pull['body'] = f'## Test matrix (head {B})\nOnly unit tests changed.'
        self.assertEqual(self.scoped_reviews(pull, tests), ([], []))

    def test_ordinary_visible_trees_keep_runtime_siblings_in_scope(self):
        for tree in ['web', 'src', 'site']:
            pull = self.scoped_pull([tree + '/components/Button.tsx'])
            for bad in self.scoped_reviews(pull, [tree + '/runtime.ts']):
                self.assertTrue(any('runtime tree changed' in row for row in bad), bad)

    def test_verified_short_target_prefix_needs_no_reuse_prose(self):
        pull = self.plain()
        pull['body'] = pull['body'][:pull['body'].index('The screenshots were recaptured')] + (
            'The screenshots were captured on `' + B[:10] + '`. '
            'The video ran on `' + B[:10] + '`.')
        diff = dict(status='identical', base_commit=dict(sha=B), merge_base_commit=dict(sha=B), files=[])
        route = Mock(return_value=diff)
        compare = se.CaptureComparison('/fixture', 'example/repo', route,
                                       lambda p: p.endswith('.tsx'), pull['body'])
        self.assertEqual(se.current_review(pull, B, [ASK], ['web/Button.tsx'], compare, now=300), [])
        route.assert_called_once()

    def test_body_creation_provenance_and_missing_edit_time_never_use_comment_time(self):
        pull = self.plain()
        pull.update(lastEditedAt=None, createdAt=150, updatedAt=270)
        self.assertIn('hosted description predates a relevant follow-up ask', se.current_review(
            pull, B, [ASK], ['web/Button.tsx'], self.comparison(), now=300))
        pull['createdAt'] = 240
        self.assertEqual(se.current_review(pull, B, [ASK], ['web/Button.tsx'], self.comparison(), now=300), [])
        pull.pop('lastEditedAt')
        self.assertIn('hosted description edit time is unverified', se.current_review(
            pull, B, [ASK], ['web/Button.tsx'], self.comparison(), now=300))
        for value in ('', 'unknown', float('nan')):
            self.assertIsNone(se.body_edit_time(dict(pull, lastEditedAt=value)))

    def test_rest_body_edit_read_is_bound_to_repository_body_and_head(self):
        pull = dict(number=42, body='Published body', head=dict(sha=B))
        fact = dict(number=42, body=pull['body'], headRefOid=B, createdAt=100, lastEditedAt=240)
        route = Mock()
        route.graphql.return_value = dict(data=dict(repository=dict(nameWithOwner='example/repo', pullRequest=fact)))
        se.read_body_edit(route, 'example/repo', 42, pull)
        self.assertEqual(se.body_edit_time(pull), 240)
        self.assertTrue(route.graphql.call_args.kwargs['verify_viewer'])
        for field, wrong in [('body', 'Other body'), ('headRefOid', A), ('number', 43)]:
            with self.subTest(field=field):
                route.graphql.return_value['data']['repository']['pullRequest'] = dict(fact, **{field: wrong})
                with self.assertRaises(ValueError):
                    se.read_body_edit(route, 'example/repo', 42, pull)

    def test_unknown_local_only_video_names_sha_and_worker_action_without_refresh_assignment(self):
        pull = self.plain()
        route = Mock(side_effect=RuntimeError('private provider diagnostics'))
        with patch('monitoring_only.origin_slug', return_value='other/repo'), \
             patch.object(se, 'relevant_asks', return_value={'42': [ASK]}), \
             patch.object(overview, 'screen_rule', return_value=lambda p: p.endswith('.tsx')):
            se.annotate('/fixture', 'example/repo', [pull], route)
        why = '\n'.join(pull['reviewCurrent'])
        self.assertIn('video capture ccccccccc', why)
        self.assertIn('retake this media kind on a known pushed commit', why)
        self.assertNotIn('private provider diagnostics', why)
        self.assertFalse(pull['reviewRefresh'])
        # A confirmed new ask still owns a refresh even when capture objects are missing.
        pull = self.plain()
        pull['lastEditedAt'] = '1970-01-01T00:02:30Z'
        with patch('monitoring_only.origin_slug', return_value='other/repo'), \
             patch.object(se, 'relevant_asks', return_value={'42': [ASK]}), \
             patch.object(overview, 'screen_rule', return_value=lambda p: p.endswith('.tsx')):
            se.annotate('/fixture', 'example/repo', [pull], route)
        self.assertTrue(pull['reviewRefresh'])


class AskGeneration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='ship-ask-generation-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'checkout'
        self.other = Path(temp.name) / 'unrelated'
        (self.root / '.context').mkdir(parents=True)
        self.other.mkdir()
        self.ledger = Path(temp.name) / 'canonical-ledger.md'
        self.ledger.write_text('initial ask\n')
        self.local = record_sync.path_of(self.root, 'obligations')
        self.local.write_text('')
        self.buffer = Path(temp.name) / 'shared-buffer'
        self.buffer.write_text('')
        self.cache = Path(temp.name) / 'prs.json'
        for target, options in [
                ('decision_ledger.policy_roots', dict(return_value=[self.root, self.other])),
                ('obligations.ledger_path', dict(side_effect=lambda root: self.ledger if root == self.root else self.other / 'absent.md')),
                ('record_sync.fresh', dict(return_value=None)),
                ('record_sync.old', dict(return_value='')),
                ('record_sync.is_shared', dict(side_effect=lambda root: root == self.root)),
                ('record_sync.known', dict(return_value=('personal', 'example/repo'))),
                ('record_sync.buffer_file', dict(return_value=self.buffer))]:
            mocked = patch(target, **options)
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_poll_uses_marks_without_reading_store_or_ledger_content(self):
        with patch.object(Path, 'read_text', side_effect=AssertionError('content read')):
            first = se.ask_generation(self.root, 'example/repo')
            self.assertEqual(first, se.ask_generation(self.root, 'example/repo'))
        # The unrelated checkout has neither store nor ledger; its absence is stable.
        self.local.write_text('{"t":"open","id":"new-binding"}\n')
        second = se.ask_generation(self.root, 'example/repo')
        self.assertNotEqual(first, second)
        self.ledger.write_text('initial ask\na follow-up ask\n')
        self.assertNotEqual(second, se.ask_generation(self.root, 'example/repo'))

    def test_freshened_shared_buffer_invalidates_green_cache_once(self):
        held = dict(repo='example/repo', viewer='owner', ok=True, at=work_queue.time.time(),
                    read_at=150, prs=[dict(number=42, url='https://github.com/example/repo/pull/42',
                                           reviewCurrent=[], reviewRefresh=False)])
        self.cache.write_text(json.dumps(held))
        with patch.object(work_queue, '_pr_cache', return_value=self.cache), \
             patch('monitoring_only.origin_slug', return_value='example/repo'), \
             patch.object(work_queue, 'read_pr_cache', side_effect=lambda *args: json.loads(self.cache.read_text())), \
             patch.object(se, 'relevant_asks', return_value={}) as asks, \
             patch.dict(os.environ):
            # Do not let an inherited PR fixture bypass the real cache branch.
            os.environ.pop('WORK_QUEUE_PRS', None)
            self.assertEqual(work_queue.open_prs(self.root)[0]['reviewCurrent'], [])
            self.assertEqual(work_queue.open_prs(self.root)[0]['reviewCurrent'], [])
            self.assertEqual(asks.call_count, 1)
            asks.return_value = {'42': [ASK]}
            def refreshed(root):
                if root == self.root:
                    self.buffer.write_text('other-machine\t1\t{"t":"open","id":"binding"}\n')
            with patch('record_sync.fresh', side_effect=refreshed):
                pull = work_queue.open_prs(self.root)[0]
            self.assertTrue(pull['reviewCurrent'])
            self.assertTrue(pull['reviewRefresh'])
            work_queue.open_prs(self.root)
            self.assertEqual(asks.call_count, 2)

    def test_failures_do_not_leave_cached_pr_ready(self):
        held = dict(repo='example/repo', viewer='owner', ok=True, at=work_queue.time.time(),
                    prs=[dict(number=42, url='https://github.com/example/repo/pull/42',
                              reviewCurrent=[], reviewRefresh=False)])
        with patch.object(work_queue, '_pr_cache', return_value=self.cache), \
             patch('monitoring_only.origin_slug', return_value='example/repo'), \
             patch.object(work_queue, 'read_pr_cache', side_effect=lambda *args: json.loads(self.cache.read_text())), \
             patch.dict(os.environ):
            os.environ.pop('WORK_QUEUE_PRS', None)
            for target, options in [('record_sync.mark', dict(side_effect=PermissionError('unreadable store'))),
                                    ('record_sync.old', dict(return_value='shared read failed')),
                                    ('obligations.ledger_path', dict(side_effect=PermissionError('unreadable ledger')))]:
                self.cache.write_text(json.dumps(held))
                with self.subTest(target=target), patch(target, **options):
                    pull = work_queue.open_prs(self.root)[0]
                self.assertTrue(pull['reviewCurrent'])
                self.assertFalse(pull['reviewRefresh'])
                self.assertIsNone(work_queue.pr_assignment(pull, {}))


if __name__ == '__main__':
    unittest.main()
