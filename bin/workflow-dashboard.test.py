#!/usr/bin/env python3
"""Regression tests for completion, concurrent updates and portable evidence."""
import copy
from contextlib import contextmanager
import importlib.util
import json
import os
import subprocess
import sys
import threading
import unittest.mock
from pathlib import Path
import shutil
import tempfile
import unittest

DASHBOARD_SCRIPT = Path(__file__).with_name('workflow-dashboard.py').resolve()
# A CLI run that inherits the live session's id would resolve that session's root and touch its plan.
os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
spec = importlib.util.spec_from_file_location('dashboard', DASHBOARD_SCRIPT)
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)

@contextmanager
def workspace_fixture(**kwargs):
    """Keep root discovery inside this fixture even when TMPDIR has a Git ancestor."""
    with tempfile.TemporaryDirectory(**kwargs) as name:
        (Path(name) / '.git').mkdir()
        (Path(name) / '.git/HEAD').write_text('ref: refs/heads/main\n')  # what Git needs to call it a checkout
        yield name


def fixture():
    return {'schemaVersion': 1, 'title': 'Test task', 'engine': 'current', 'gauntlet': True,
            'referenceMode': 'none', 'inspiration': '', 'optionsConfirmedAt': d.now(),
            'revision': 1, 'updatedAt': d.now(), 'phase': 'running', 'iteration': 0,
            'maxIterations': 10, 'sections': [{'id': 'one', 'title': 'One', 'status': 'todo',
            'artifactRevision': 1, 'criteria': [{'id': 'c1', 'text': 'Outcome', 'passed': False}]}]}


def passed():
    s = fixture()
    section = s['sections'][0]
    section['status'] = 'done'
    section['criteria'][0].update(passed=True, evidence='test.log: pass')
    section['judge'] = {'agentId': 'critic', 'builderId': 'builder', 'verdict': 'pass',
                        'artifactRevision': 1, 'reference': 'Approved target', 'evidence': 'judge.json'}
    return s


class DashboardTests(unittest.TestCase):
    def test_workspace_fixture_stays_inside_its_boundary_beneath_a_checkout(self):
        with workspace_fixture() as parent:
            parent = Path(parent)
            with workspace_fixture(dir=parent) as nested:
                root = Path(nested)
                self.assertEqual(d.workspace_root(root), root.resolve())
                context = root / '.context'
                context.mkdir()
                plan = context / 'existing-plan.md'
                plan.write_text('```dashboard-state\n' + json.dumps(passed()) + '\n```\n')
                resumed, created = d.initialize(root)
                self.assertFalse(created)
                self.assertEqual(resumed, plan.resolve())
            self.assertFalse((parent / '.context').exists(), 'fixture escaped into its Git ancestor')

    def test_init_and_link_from_a_nested_worktree_reuse_the_session_plan(self):
        with workspace_fixture() as td:
            base = Path(td).resolve()
            root, nested = base / 'repo', base / 'repo' / '.context' / 'build' / 'wt2'
            root.mkdir()
            git = ['git', '-c', 'user.email=t@example.invalid', '-c', 'user.name=t']
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            subprocess.run([*git, '-C', str(root), 'commit', '-q', '--allow-empty', '-m', 'init'], check=True)
            nested.parent.mkdir(parents=True)
            subprocess.run(['git', '-C', str(root), 'worktree', 'add', '-q', str(nested), '-b', 'wt2'],
                           check=True, capture_output=True)
            env = {**os.environ, 'CLAUDE_CODE_SESSION_ID': 'nested-session', 'CLAUDE_PROJECT_DIR': str(root),
                   'AGENT_SESSION_ROOT_DIR': str(base / 'roots')}
            outputs = [subprocess.run([sys.executable, str(DASHBOARD_SCRIPT), command, '--root', str(where)],
                                      capture_output=True, text=True, env=env, cwd=where)
                       for command, where in (('init', root), ('init', nested), ('link', nested))]
            for cli in outputs:
                self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn('DASHBOARD_STATUS=reused', outputs[1].stdout)
            self.assertIn('PLAN_PATH=' + str(root / '.context'), outputs[2].stdout)
            self.assertEqual(list((nested / '.context').glob('*-plan.md')) if (nested / '.context').exists() else [], [])

    def test_analysis_lifecycle_is_preserved_and_needs_no_extra_judge(self):
        with workspace_fixture() as td:
            root = Path(td)
            (root / '.context').mkdir()
            plan = root / '.context' / 'existing-plan.md'
            original = passed()
            d.atomic_write(plan, '# Existing work\n\n```dashboard-state\n' + json.dumps(original) + '\n```\n')
            resumed, created = d.initialize(root)
            self.assertFalse(created)
            self.assertEqual(resumed, plan.resolve())
            _, _, state = d.read_plan(plan)
            self.assertEqual(len(state['sections']), 2)
            removed = copy.deepcopy(state)
            removed['sections'].pop()
            with self.assertRaisesRegex(ValueError, 'Retain after-run-analysis'):
                d.update(plan, removed, state['revision'])
            analysis = state['sections'][1]
            analysis['status'] = 'done'
            analysis['criteria'][0].update(passed=True, evidence='report.md')
            state['phase'] = 'complete'
            updated = d.update(plan, state, state['revision'])
            self.assertEqual(updated['phase'], 'complete')
            self.assertEqual(analysis['judge']['verdict'], 'pending')
            analysis['current'] = {'kind': 'text', 'label': 'Implementation'}
            with self.assertRaisesRegex(ValueError, 'reserved'):
                d.validate(state)

    def test_legacy_after_run_plan_migrates_instead_of_contradicting(self):
        # The exact shape an engine before the end-of-session learning step wrote: intake plus the old
        # after-run item and skeleton task line. read refused it as "reserved", and update refused
        # dropping it as "Retain", so the plan was unrepairable.
        legacy_text = d.LEGACY_AFTER_RUN_TEXTS[0]
        state = {'schemaVersion': 1, 'title': 'Session task', 'planPath': '.context/legacy-plan.md',
                 'revision': 1, 'updatedAt': '2026-11-18T17:47:23+00:00', 'phase': 'planning',
                 'engine': 'current', 'gauntlet': False, 'referenceMode': 'none', 'inspiration': '',
                 'optionsConfirmedAt': None, 'iteration': 0, 'maxIterations': 1, 'sections': [
                     {'id': 'task-intake', 'title': 'Task intake',
                      'summary': 'The task record exists; replace this intake section with the approved work.',
                      'status': 'todo', 'artifactRevision': 1,
                      'next': 'Record the approved task, sources and acceptance criteria.',
                      'criteria': [{'id': 'task-intake-1', 'passed': False, 'evidence': '',
                                    'text': 'The approved task and its acceptance criteria are recorded.'}],
                      'judge': {'verdict': 'pending'}},
                     {'id': 'after-run-analysis', 'title': 'After-run analysis',
                      'summary': 'Run after the requested work; retain this item when replacing task intake.',
                      'status': 'todo', 'artifactRevision': 1,
                      'next': 'Apply references/session-performance.md after the task and verification.',
                      'criteria': [{'id': 'after-run-analysis-1', 'text': legacy_text, 'passed': False,
                                    'evidence': ''}],
                      'judge': {'verdict': 'pending'}}]}
        prose = ('# Session task\n\n## Tasks\n\n- Record the approved scope and acceptance criteria.\n'
                 + d.LEGACY_AFTER_RUN_TASK_LINES[0] + '\n\n## Dashboard state\n\n')
        current = d.after_run_section()
        with workspace_fixture() as td:
            root = Path(td)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            (root / '.context').mkdir()
            plan = root / '.context' / 'legacy-plan.md'
            d.atomic_write(plan, prose + '```dashboard-state\n' + json.dumps(state, indent=2) + '\n```\n')
            for command in ('link', 'init', 'state'):
                args = [str(plan)] if command == 'state' else ['--root', str(root)]
                cli = subprocess.run([sys.executable, str(DASHBOARD_SCRIPT), command, *args],
                                     capture_output=True, text=True, cwd=root)
                self.assertEqual(cli.returncode, 0, command + ': ' + cli.stderr)
            content, _, migrated = d.read_plan(plan)
            self.assertEqual(migrated['revision'], 2, 'init persists the migration once')
            self.assertNotIn(legacy_text, content)
            self.assertNotIn(d.LEGACY_AFTER_RUN_TASK_LINES[0], content)
            self.assertIn(d.AFTER_RUN_TASK_LINE, content)
            analysis = migrated['sections'][1]
            self.assertEqual(analysis['criteria'][0]['text'], current['criteria'][0]['text'])
            self.assertEqual(analysis['title'], current['title'])
            self.assertEqual(analysis['status'], 'todo')
            self.assertEqual(migrated['sections'][0], state['sections'][0])
            # A caller echoing the legacy wording back is migrated, not refused as "reserved".
            echoed = copy.deepcopy(state)
            echoed['sections'][1]['criteria'][0].update(passed=True, evidence='learning note')
            echoed['sections'][1]['status'] = 'done'
            updated = d.update(plan, echoed, migrated['revision'])
            self.assertEqual(updated['sections'][1]['criteria'][0]['text'], current['criteria'][0]['text'])
            self.assertEqual(updated['sections'][1]['criteria'][0]['evidence'], 'learning note')
            dropped = copy.deepcopy(updated)
            dropped['sections'].pop()
            with self.assertRaisesRegex(ValueError, 'Retain after-run-analysis'):
                d.update(plan, dropped, updated['revision'])

    def test_intake_keeps_deferred_analysis_until_reported(self):
        with workspace_fixture() as td:
            root = Path(td)
            plan, _ = d.initialize(root, title='Work first', slug='task')
            _, _, state = d.read_plan(plan)
            ids = [section['id'] for section in state['sections']]
            self.assertEqual(ids, ['task-intake', 'after-run-analysis'])
            state['sections'][0]['status'] = 'done'
            state['sections'][0]['criteria'][0].update(passed=True, evidence='Task verified')
            state['phase'] = 'complete'
            with self.assertRaisesRegex(ValueError, 'Complete requires every section done'):
                d.update(plan, state, state['revision'])
            state['sections'][1]['status'] = 'done'
            state['sections'][1]['criteria'][0].update(passed=True, evidence='Local report.md')
            updated = d.update(plan, state, state['revision'])
            self.assertEqual(updated['phase'], 'complete')

    def test_review_section_requires_html_or_image_target(self):
        state = fixture()
        state['sections'][0]['status'] = 'review'
        with self.assertRaisesRegex(ValueError, 'A review section needs its proposal embedded'):
            d.validate(state)
        with workspace_fixture() as tmp:
            base = Path(tmp)
            (base / 'm.html').write_text('<p>Mock</p>')
            state['sections'][0]['target'] = {'kind': 'html', 'label': 'Mock', 'path': 'mockups/m.html', 'source': 'x'}
            (base / 'mockups').mkdir()
            (base / 'mockups' / 'm.html').write_text('<p>Mock</p>')
            d.validate(state)

    def test_run_waits_for_options_and_names_need_platforms(self):
        s = fixture(); s['optionsConfirmedAt'] = None
        with self.assertRaisesRegex(ValueError, 'Select run options'): d.validate(s)
        s['phase'] = 'planning'; d.validate(s)
        s['optionsConfirmedAt'] = d.now(); s['referenceMode'] = 'names'
        with self.assertRaisesRegex(ValueError, 'Name the selected platforms'): d.validate(s)
        s['inspiration'] = 'Linear, Stripe'; s['phase'] = 'running'; d.validate(s)

    def test_ordinary_running_task_needs_no_loop_options(self):
        s = fixture()
        s.update(gauntlet=False, engine='current', optionsConfirmedAt=None)
        d.validate(s)
        s['engine'] = 'ralph'
        with self.assertRaisesRegex(ValueError, 'Select run options'):
            d.validate(s)

    def test_init_writes_declined_options_table_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '.git').mkdir()
            plan, _ = d.initialize(root, slug='declined')
            text = plan.read_text()
            self.assertEqual(text.count('## Declined options'), 1)
            self.assertIn('| Option | Cost of not doing it | Re-raise when |', text)

    def test_automatic_intake_creates_one_dashboard_without_loop_options(self):
        with workspace_fixture() as tmp:
            root = Path(tmp)
            barrier = threading.Barrier(4)
            results = []

            def initialize(index):
                barrier.wait()
                results.append(d.initialize(root, slug='session-' + str(index)))

            threads = [threading.Thread(target=initialize, args=(index,)) for index in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(sum(created for _, created in results), 1)
            first_plan = results[0][0]
            self.assertTrue(all(plan == first_plan for plan, _ in results))
            self.assertEqual(len(list((root / '.context').glob('*-plan.md'))), 1)
            self.assertEqual(list((root / '.context').glob('*-dashboard.html')), [], 'a chat builds no page by itself')
            state = d.read_plan(first_plan)[2]
            self.assertEqual((state['engine'], state['gauntlet'], state['optionsConfirmedAt']),
                             ('current', False, None))
            d.validate(state)

    def test_done_needs_all_criteria_and_judge(self):
        s = fixture()
        s['sections'][0]['status'] = 'done'
        with self.assertRaisesRegex(ValueError, 'every criterion'): d.validate(s)
        s['sections'][0]['criteria'][0].update(passed=True, evidence='test.log')
        with self.assertRaisesRegex(ValueError, 'judge pass'): d.validate(s)
        s['gauntlet'] = False
        d.validate(s)

    def test_no_self_judging_or_stale_pass(self):
        for key, value in [('agentId', 'builder'), ('artifactRevision', 0), ('reference', '')]:
            s = passed()
            s['sections'][0]['judge'][key] = value
            with self.assertRaises(ValueError): d.validate(s)

    def test_missing_evidence_and_loose_ends(self):
        s = passed(); s['sections'][0]['criteria'][0]['evidence'] = ''
        with self.assertRaises(ValueError): d.validate(s)
        s = fixture(); s['phase'] = 'complete'
        with self.assertRaisesRegex(ValueError, 'every section done'): d.validate(s)
        s['phase'] = 'paused'; d.validate(s)

    def test_generated_target_requires_current_user_approval(self):
        s = passed()
        s['sections'][0]['target'] = {'kind': 'text', 'label': 'AI target', 'text': 'Draft', 'origin': 'generated', 'targetRevision': 2}
        with self.assertRaisesRegex(ValueError, 'explicit approval'): d.validate(s)
        s['sections'][0]['target']['approval'] = {'by': 'user', 'targetRevision': 1, 'evidence': 'User confirmed v1'}
        with self.assertRaisesRegex(ValueError, 'explicit approval'): d.validate(s)
        s['sections'][0]['target']['approval']['targetRevision'] = 2
        d.validate(s)

    def test_reject_duplicates_and_bad_schema(self):
        s = fixture(); s['sections'].append(copy.deepcopy(s['sections'][0]))
        with self.assertRaises(ValueError): d.validate(s)
        s = fixture(); s['schemaVersion'] = 2
        with self.assertRaises(ValueError): d.validate(s)

    def test_atomic_revision_conflict_and_judge_invalidation(self):
        with workspace_fixture() as tmp:
            p = Path(tmp) / 'task-plan.md'
            s = passed()
            (Path(tmp) / 'target.png').write_bytes(b'fake-png-bytes')
            s['sections'][0]['target'] = {'kind': 'image', 'label': 'Target', 'path': 'target.png', 'source': 'Review'}
            p.write_text('UNCHANGED NARRATIVE\n```dashboard-state\n'+json.dumps(s)+'\n```\n')
            new = copy.deepcopy(s); new['sections'][0]['artifactRevision'] = 2
            result = d.update(p, new, 1)
            self.assertEqual(result['sections'][0]['status'], 'review')
            self.assertEqual(result['sections'][0]['judge']['verdict'], 'pending')
            self.assertTrue(p.read_text().startswith('UNCHANGED NARRATIVE\n'))
            with self.assertRaisesRegex(ValueError, 'Revision conflict'): d.update(p, new, 1)
            self.assertEqual(d.read_plan(p)[2]['revision'], 2)

    def test_update_repairs_a_hand_edited_invalid_section_status(self):
        # A delegated worker once wrote a run phase ("running") as a section status; validate,
        # init and update all failed and the supervisor had to patch the JSON by hand.
        with workspace_fixture() as tmp:
            p = Path(tmp) / 'task-plan.md'
            broken = fixture()
            broken['sections'].append({'id': 'copy-v2', 'title': 'Copy', 'status': 'running',
                                       'artifactRevision': 1,
                                       'criteria': [{'id': 'c1', 'text': 'Copy', 'passed': False}]})
            p.write_text('NARRATIVE\n```dashboard-state\n' + json.dumps(broken) + '\n```\n')
            cli = subprocess.run([sys.executable, str(DASHBOARD_SCRIPT), 'validate', str(p)],
                                 capture_output=True, text=True)
            self.assertNotEqual(cli.returncode, 0)
            self.assertIn("Section 'copy-v2': Unknown section status 'running'", cli.stderr)
            self.assertIn('update <plan> --input', cli.stderr)
            invalid = copy.deepcopy(broken)
            with self.assertRaisesRegex(ValueError, "Section 'copy-v2': Unknown section status"):
                d.update(p, invalid, 1)
            fixed = copy.deepcopy(broken)
            fixed['sections'][1]['status'] = 'doing'
            state_file = Path(tmp) / 'fixed.json'
            state_file.write_text(json.dumps(fixed))
            repaired = subprocess.run([sys.executable, str(DASHBOARD_SCRIPT), 'update', str(p),
                                       '--input', str(state_file), '--expect-revision', '1'],
                                      capture_output=True, text=True)
            self.assertEqual(repaired.returncode, 0, repaired.stderr)
            state = d.read_plan(p)[2]
            self.assertEqual((state['revision'], state['sections'][1]['status']), (2, 'doing'))
            self.assertTrue(p.read_text().startswith('NARRATIVE\n'))

    def test_add_section_fills_every_required_field_and_keeps_analysis_last(self):
        with workspace_fixture() as td:
            root = Path(td)
            plan, _ = d.initialize(root)
            run = lambda *args: subprocess.run([sys.executable, str(DASHBOARD_SCRIPT), 'add-section', str(plan), *args],
                                               capture_output=True, text=True)
            cli = run('--id', 'widget-preview', '--title', 'Widget preview', '--summary', 'Preview the widget on the simulator.',
                      '--next', 'Boot the simulator.', '--criterion', 'Simulator shows the widget.', '--criterion', 'Hold released.')
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn('ADDED_SECTION=widget-preview', cli.stdout)
            state = d.read_plan(plan)[2]
            self.assertEqual(state['revision'], 2)
            self.assertEqual([s['id'] for s in state['sections']], ['task-intake', 'widget-preview', 'after-run-analysis'])
            added = state['sections'][1]
            self.assertEqual((added['status'], added['artifactRevision'], added['judge'], added['next']),
                             ('todo', 1, {'verdict': 'pending'}, 'Boot the simulator.'))
            self.assertEqual([(c['id'], c['passed']) for c in added['criteria']],
                             [('widget-preview-1', False), ('widget-preview-2', False)])
            # Omitting criteria still yields one criterion, from the summary, so validate never rejects it.
            self.assertEqual(d.new_section('x', 'X', 'Summary.', 'Next.')['criteria'][0]['text'], 'Summary.')
            duplicate = run('--id', 'widget-preview', '--title', 'Again', '--summary', 's', '--next', 'n')
            self.assertNotEqual(duplicate.returncode, 0)
            self.assertIn("'widget-preview' already exists", duplicate.stderr)
            partial = run('--id', 'other', '--title', 'Other')
            self.assertNotEqual(partial.returncode, 0)
            self.assertIn('needs --id, --title, --summary and --next', partial.stderr)
            self.assertEqual(d.read_plan(plan)[2]['revision'], 2)
            # A hand-written update error points at the command that knows the whole shape.
            broken = copy.deepcopy(d.read_plan(plan)[2])
            broken['sections'][1]['status'] = 'active'
            with self.assertRaisesRegex(ValueError, "Section 'widget-preview': Unknown section status 'active'.*add-section"):
                d.update(plan, broken, broken['revision'])
            self.assertEqual(run('--id', 'second-part', '--title', 'Two', '--summary', 's', '--next', 'n').returncode, 0)

    def test_modes_preserve_plan_identity_and_evidence(self):
        with workspace_fixture() as tmp:
            p = Path(tmp) / 'task-plan.md'; s = passed()
            p.write_text('```dashboard-state\n'+json.dumps(s)+'\n```\n')
            new = copy.deepcopy(s); new['engine'] = 'ralph'
            result = d.update(p, new, 1)
            self.assertEqual(result['sections'], s['sections'])
            self.assertEqual(len(list(Path(tmp).glob('*-plan.md'))), 1)

    def test_standing_orders_regenerate_from_ledger_and_stay_outside_tasks(self):
        import decision_ledger as dl
        import human_record
        with workspace_fixture() as tmp, unittest.mock.patch.object(human_record,'verify_standing_event',return_value=True), \
                unittest.mock.patch.dict(os.environ,{'DECISION_LEDGER_HOME':str(Path(tmp)/'keys')}):
            root=Path(tmp);(root/'.context').mkdir()
            quote='always use remotes first'
            event=dict(message=quote,event_id='fixture',session='fixture',ts='2026-12-14T01:00:00Z',transcript='fixture')
            entry, = dl.policy_rows(event)
            dl.append(root,{**event,**entry})
            p=root/'.context'/'test-plan.md'
            p.write_text('# Work\n\n## Tasks\n\n- Merge #101 once.\n\n```dashboard-state\n'+json.dumps(fixture())+'\n```\n')
            d.current_plan(p.parent)
            text=p.read_text();self.assertLess(text.index('## Standing orders'),text.index('## Tasks'))
            standing=text.split('## Standing orders',1)[1].split('## Tasks',1)[0]
            self.assertIn(quote,standing);self.assertNotIn('#101',standing)
            p.write_text(text.replace(quote,'agent-forged policy'))
            d.current_plan(p.parent)
            self.assertIn(quote,p.read_text());self.assertNotIn('agent-forged policy',p.read_text())
            p.write_text('# Work\n\nIntro.\n\n## Objective\n\nFinish the review.\n\n```dashboard-state\n'+json.dumps(fixture())+'\n```\n')
            with unittest.mock.patch.object(human_record,'verify_standing_event',return_value=False):
                d.current_plan(p.parent)
            text=p.read_text()
            self.assertLess(text.index('Intro.'),text.index('## Standing orders'))
            self.assertLess(text.index('## Standing orders'),text.index('## Objective'))
            self.assertIn('unverified source',text)
            self.assertIn(quote,text)

    def test_a_deleted_worktree_folder_leaves_the_dashboard_working(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'repo'; root.mkdir()
            def git(*args): subprocess.run(['git','-C',str(root),*args],check=True,capture_output=True)
            git('init','-q'); git('remote','add','origin','https://github.com/example/demo.git')
            git('-c','user.name=t','-c','user.email=t@example.com','commit','-q','--allow-empty','-m','a')
            git('worktree','add','-q',str(Path(tmp)/'gone'),'-b','gone'); shutil.rmtree(Path(tmp)/'gone')
            plan,_=d.initialize(root)
            text=plan.read_text()
            self.assertEqual(d.current_plan(root),plan)
            self.assertIn('the orders still hold',text); self.assertNotIn('No active standing orders',text)
            self.assertEqual(text.count('## Standing orders'),1)

    def test_link_regenerates_one_canonical_dashboard_and_rejects_ambiguity(self):
        with workspace_fixture() as tmp:
            root = Path(tmp)
            context = root / '.context'
            context.mkdir()

            def write_plan(name, phase):
                state = fixture()
                state.update(gauntlet=False, optionsConfirmedAt=None, phase=phase)
                if phase == 'complete':
                    state['sections'][0]['status'] = 'done'
                    state['sections'][0]['criteria'][0].update(passed=True, evidence='verified')
                path = context / name
                path.write_text('```dashboard-state\n' + json.dumps(state) + '\n```\n')
                return path

            completed = write_plan('old-plan.md', 'complete')
            active = write_plan('current-plan.md', 'running')
            self.assertEqual(d.discover_plan(root), active.resolve())
            cli = subprocess.run(
                [sys.executable, str(DASHBOARD_SCRIPT), 'link', '--root', str(root)],
                capture_output=True, text=True,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn('PLAN_PATH=' + str(active.resolve()), cli.stdout)
            self.assertEqual(list(context.glob('*.html')), [], 'no page is built')
            other = write_plan('other-plan.md', 'planning')
            with self.assertRaisesRegex(ValueError, 'Multiple active dashboard plans'):
                d.discover_plan(root)
            positional = subprocess.run(
                [sys.executable, str(DASHBOARD_SCRIPT), 'link', str(active), '--root', str(root)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(positional.returncode, 0)
            self.assertIn('link finds the workspace plan itself', positional.stderr)
            other.unlink()
            active.unlink()
            self.assertEqual(d.discover_plan(root), completed.resolve())

    def test_link_and_init_report_an_invalid_plan_instead_of_skipping_it(self):
        with workspace_fixture() as tmp:
            root = Path(tmp)
            context = root / '.context'
            context.mkdir()
            (context / 'notes-plan.md').write_text('# not a dashboard plan\n')
            state = fixture()
            state.update(gauntlet=False, optionsConfirmedAt=None, phase='executing')
            bad = context / 'session-plan.md'
            bad.write_text('```dashboard-state\n' + json.dumps(state) + '\n```\n')
            with self.assertRaisesRegex(ValueError, 'failed validation(.|\n)*session-plan.md: Unknown phase'):
                d.discover_plan(root)
            cli = subprocess.run(
                [sys.executable, str(DASHBOARD_SCRIPT), 'link', '--root', str(root)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(cli.returncode, 0)
            self.assertIn('Unknown phase', cli.stderr)
            self.assertIn('expected one of: blocked, complete, paused, planning, running', cli.stderr)
            self.assertNotIn('No dashboard plan found', cli.stderr)
            with self.assertRaisesRegex(ValueError, 'Unknown phase'):
                d.initialize(root)
            self.assertEqual(sorted(p.name for p in context.glob('*-plan.md')), ['notes-plan.md', 'session-plan.md'])

    def test_link_and_init_report_a_plan_that_lost_its_state_block(self):
        # A whole-file rewrite that drops the trailing block must fail loudly, never read as "no plan"
        # and never let init create a second plan beside it.
        variants = {
            'lock of an earlier write': lambda context: (context / 'session-plan.md.lock').write_text(''),
            'heading kept, block dropped': None,
            'malformed fence': None,
        }
        bodies = {
            'lock of an earlier write': '# Plan\n\n## Tasks\n\n- rewritten without the state block\n',
            'heading kept, block dropped': '# Plan\n\n## Dashboard state\n\n(lost)\n',
            'malformed fence': '# Plan\n\n```dashboard-state\n{"revision": 1}\n',
        }
        for label, body in bodies.items():
            with self.subTest(label), workspace_fixture() as tmp:
                root = Path(tmp)
                context = root / '.context'
                context.mkdir()
                (context / 'notes-plan.md').write_text('# not a dashboard plan\n')
                (context / 'session-plan.md').write_text(body)
                if variants[label]:
                    variants[label](context)
                with self.assertRaisesRegex(ValueError, r'session-plan\.md: .*restore its trailing `## Dashboard state`'):
                    d.discover_plan(root)
                for command in ('link', 'init'):
                    cli = subprocess.run(
                        [sys.executable, str(DASHBOARD_SCRIPT), command, '--root', str(root)],
                        capture_output=True, text=True,
                    )
                    self.assertNotEqual(cli.returncode, 0, command)
                    self.assertIn(str((context / 'session-plan.md').resolve()), cli.stderr)
                    self.assertIn('workflow-dashboard.py update', cli.stderr)
                    self.assertNotIn('No dashboard plan found', cli.stderr)
                self.assertEqual(sorted(p.name for p in context.glob('*-plan.md')),
                                 ['notes-plan.md', 'session-plan.md'])

    def test_unrelated_plan_file_without_dashboard_trace_is_still_skipped(self):
        with workspace_fixture() as tmp:
            root = Path(tmp)
            context = root / '.context'
            context.mkdir()
            (context / 'notes-plan.md').write_text('# not a dashboard plan\n')
            with self.assertRaisesRegex(ValueError, 'No dashboard plan found'):
                d.discover_plan(root)
            plan, created = d.initialize(root)
            self.assertTrue(created)
            self.assertEqual(plan.name, 'session-task-plan.md')
            self.assertIn('Machine-owned: keep this section and its block', plan.read_text())
            self.assertEqual(d.discover_plan(root), plan)

    def test_handoff_stamps_manifest_and_resolves_back_same_machine(self):
        with workspace_fixture() as tmp:
            root = Path(tmp)
            context = root / '.context'
            context.mkdir()
            plan = context / 'demo-plan.md'
            state = fixture()
            state.update(engine='ralph', gauntlet=True, phase='running', iteration=3)
            plan.write_text('SOURCE NARRATIVE\n```dashboard-state\n' + json.dumps(state) + '\n```\n')

            def cli(*args):
                return subprocess.run([sys.executable, str(DASHBOARD_SCRIPT), *args],
                                      capture_output=True, text=True)

            first = cli('handoff', str(plan), '--by', 'agent-A', '--note', 'quota wall')
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn('HANDOFF_HOP=1', first.stdout)
            info = d.read_plan(plan)[2]['handoff']
            self.assertEqual((info['hop'], info['by'], info['note']), (1, 'agent-A', 'quota wall'))
            self.assertEqual(Path(info['plan']).resolve(), plan.resolve())
            # Chainable: a second handoff advances the hop from the one living plan.
            second = cli('handoff', str(plan), '--by', 'agent-B')
            self.assertIn('HANDOFF_HOP=2', second.stdout)
            self.assertEqual(d.read_plan(plan)[2]['handoff']['hop'], 2)
            for target in (str(plan), plan.resolve().as_uri()):
                with self.subTest(target=target):
                    resolved = cli('resolve', '--target', target)
                    self.assertEqual(resolved.returncode, 0, resolved.stderr)
                    self.assertIn('PLAN_PATH=' + str(plan.resolve()), resolved.stdout)
                    self.assertIn('ENGINE=ralph', resolved.stdout)
                    self.assertIn('GAUNTLET=true', resolved.stdout)
                    self.assertIn('ITERATION=3', resolved.stdout)
                    self.assertIn('HANDOFF_HOP=2', resolved.stdout)
            missing = cli('resolve', '--target', str(context / 'nope-plan.md'))
            self.assertNotEqual(missing.returncode, 0)
            served = cli('resolve', '--target', 'http://127.0.0.1:4747/p?plan=' + str(plan))
            self.assertIn('no web address', served.stderr)
            plain = cli('resolve', '--target', str(context / 'notes.txt'))
            self.assertNotEqual(plain.returncode, 0)

    def test_nothing_serves_or_builds_a_page_any_more(self):
        """Simon, 25 Dec 2026: "remove all of the gooey and all of the apps"."""
        self.assertFalse((DASHBOARD_SCRIPT.parent.parent / 'apps').is_dir() and
                         list((DASHBOARD_SCRIPT.parent.parent / 'apps').glob('*/package.json')))
        for word in ('serve', 'stop', 'export'):
            refused = subprocess.run([sys.executable, str(DASHBOARD_SCRIPT), word, 'x-plan.md'], capture_output=True, text=True)
            self.assertIn('invalid choice', refused.stderr)

    def test_invalid_update_does_not_advance_plan(self):
        with workspace_fixture() as tmp:
            p = Path(tmp)/'task-plan.md'; s = fixture()
            p.write_text('```dashboard-state\n'+json.dumps(s)+'\n```\n')
            original = p.read_bytes()
            s['sections'][0]['current'] = {'kind': 'image', 'label': 'Missing', 'path': 'no.png', 'source': 'Capture'}
            with self.assertRaisesRegex(ValueError, 'Missing file'): d.update(p, s, 1)
            self.assertEqual(p.read_bytes(), original)

    def test_missing_asset_and_multiple_blocks_fail(self):
        with workspace_fixture() as tmp:
            p = Path(tmp)/'task-plan.md'; s = fixture()
            s['sections'][0]['target'] = {'kind': 'image','label': 'Missing','path': 'missing.png','source': 'Capture'}
            block = '```dashboard-state\n'+json.dumps(s)+'\n```\n'
            p.write_text(block)
            with self.assertRaisesRegex(ValueError, 'Missing file'): d.check_files(p, d.read_plan(p)[2])
            p.write_text(block+block)
            with self.assertRaisesRegex(ValueError, 'exactly one'): d.read_plan(p)

    def test_links_validate_needs_label_and_path(self):
        for bad_links in (
            [{'path': 'a.txt'}],
            [{'label': 'A'}],
            [{'label': '', 'path': 'a.txt'}],
            [{'label': 'A', 'path': ''}],
            'not-a-list',
            [{'label': 'A', 'path': 'a.txt'}, {'path': 'b.txt'}],
        ):
            with self.subTest(bad_links=bad_links):
                s = fixture()
                s['sections'][0]['links'] = bad_links
                with self.assertRaisesRegex(ValueError, 'Link needs a label and a path'):
                    d.validate(s)
        s = fixture()
        s['sections'][0]['links'] = [{'label': 'Report', 'path': 'report.txt'}]
        s['sections'][0]['links'].append({'label': 'Extra', 'path': 'x.txt'})
        # A well-formed links list passes schema validation on its own (file existence is a
        # check_files concern).
        d.validate(s)

if __name__ == '__main__': unittest.main()
