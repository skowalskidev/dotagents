#!/usr/bin/env python3
"""ask_watch.py: an open ask of Simon's with no live owner and no movement is relaunched and surfaced.
Replays 2026-12-21: the merge order for #2561 was claimed by the merge lane at 11:15, never launched, and sat
two hours as `running` with no worker; and a typed data request left with no owner."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
_T = Path(tempfile.mkdtemp())
os.environ['AGENT_MACHINE_REGISTRY'] = str(_T / 'machines.json')
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location('ask_watch', HERE / 'ask_watch.py')
aw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aw)
import github_fake  # noqa: E402

T0 = 1797851381.0                      # 11:09 UTC, the order's ledger time
NOW = T0 + 124 * 60
ORDER = {'id': 'o-af8a8b08', 'source': 'decision', 'owner': 't1', 'pr': '2561', 'since': T0, 'merge_order': True,
         'item': 'Simon\'s merge order #2561: "merge https://github.com/org/app/pull/2561"',
         'next': 'queue #2561', 'status': 'overdue', 'kind': 'self'}
PR = {'number': 2561, 'state': 'OPEN', 'headRefOid': 'c5b5ceb4'}
CLAIMED = {'label': 'merge-2561', 'state': 'running', 'priority': 'high', 'worker': None, 'to': 'server',
           'decision_id': '056f1abeef664a4db9568a92b4d8402d', 'started_at': T0 + 6 * 60}
REQUEST = {'id': 'work-ask-c942bbed4856', 'source': 'request', 'owner': 'orchestrator', 'pr': '', 'since': T0,
           'item': 'pull the last 30 days of redemptions per tier into tiers.csv for APP-7', 'next': 'Complete the requested action',
           'status': 'overdue', 'kind': 'self'}
DEAD = lambda worker: False             # noqa: E731
LIVE = lambda worker: True              # noqa: E731


def run(items, rows, prs=(PR,), state=None, ts=NOW, alive=DEAD, apply=True):
    return aw.watch(items, rows, list(prs), ts, alive, {} if state is None else state, apply=apply,
                    ctx={'boundary': 'work', 'cwd': '/repo'})


class MergeOrder(unittest.TestCase):
    def test_claimed_never_launched_is_relaunched_and_surfaced(self):
        lines, launches, reclaims, rows, _ = run([ORDER], [dict(CLAIMED)])
        self.assertEqual(launches, [CLAIMED['decision_id']])
        self.assertEqual(reclaims, [])
        self.assertTrue(lines[0].startswith('ORDER NOT MOVING #2561 (124 min'), lines)
        self.assertIn('relaunched claim 056f1abe', lines[0])

    def test_vanished_row_is_recreated(self):
        lines, launches, _, rows, _ = run([ORDER], [])
        row = next(r for r in rows if r['label'] == 'merge-2561')
        self.assertEqual((row['state'], row['priority'], row['merge_lane'], row['ask_id']),
                         ('queued', 'high', True, 'o-af8a8b08'))
        self.assertIn('gh pr merge 2561 --auto --match-head-commit', row['brief'])
        self.assertIn('ORDER NOT MOVING #2561', lines[0])

    def test_an_order_that_names_no_pull_request_starts_nobody(self):
        for pr in ('', None):
            lines, launches, _, rows, _ = run([dict(ORDER, pr=pr, item='Simon\'s merge order #?: "so merge if ready"')], [])
            self.assertIn('no worker is started on it', lines[0])
            self.assertEqual((launches, rows), ([], []))

    def test_a_row_two_workers_could_not_close_is_surfaced_not_relaunched(self):
        held = dict(CLAIMED, state='queued', attempts=2, last_claim={'worker': 'server/t9'}, discovery_hold='two workers ended')
        lines, launches, _, rows, _ = run([ORDER], [held])
        self.assertIn('2 workers ended without closing it; read the last one (server/t9)', lines[0])
        self.assertEqual((launches, rows[0].get('discovery_hold')), ([], 'two workers ended'))
        row = dict(rows[0])
        self.assertTrue(row['tried_on'][1])
        blind = dict(row, tried_on=[ORDER['next'], None])
        self.assertTrue(aw.tried_out(blind, ORDER, {'headRefOid': 'first read'}))   # the first head it ever saw
        self.assertEqual(blind['tried_on'][1], 'first read')
        self.assertTrue(aw.tried_out(row, ORDER, {}))    # a failed PR read is not a new head
        self.assertFalse(aw.tried_out(row, ORDER, {'headRefOid': 'new head'}))
        self.assertNotIn('attempts', row)

    def test_an_ask_written_down_late_waits_for_a_verdict(self):
        late = dict(REQUEST, late=True)
        lines, launches, _, rows, _ = run([late], [])
        self.assertEqual((launches, rows), ([], []), 'a recovered ask makes no queue row')
        self.assertIn('triage them', lines[0])
        self.assertTrue(run([REQUEST], [])[3], 'an ask of today still gets its row')

    def test_done_row_reopened_while_order_open(self):
        _, _, _, rows, _ = run([ORDER], [dict(CLAIMED, state='done', worker='t9')])
        row = rows[0]
        self.assertEqual(row['state'], 'queued')
        self.assertNotIn('decision_id', row)
        self.assertNotIn('worker', row)

    def test_held_queue_row_is_promoted(self):
        lines, _, _, rows, _ = run([ORDER], [{'label': 'ob o-af8a8b08', 'state': 'queued', 'priority': 'normal',
                                              'discovery_hold': 'fresh project PR read unavailable'}])
        self.assertEqual((rows[0]['priority'], rows[0]['merge_lane']), ('high', True))
        self.assertNotIn('discovery_hold', rows[0])
        self.assertIn('promoted', lines[0])

    def test_live_worker_or_armed_merge_is_left_alone(self):
        live = dict(CLAIMED, worker='server/t5')
        self.assertEqual(run([ORDER], [live], alive=LIVE)[0], [])
        for at_github in (github_fake.ARMED, github_fake.QUEUED):
            self.assertEqual(run([ORDER], [], prs=[github_fake.row(2561, **at_github)])[0], [])

    def test_a_conflict_or_a_red_check_on_auto_merge_goes_on_in_the_queues_own_row(self):
        for stopped in (dict(mergeStateStatus='DIRTY'), dict(conclusion='FAILURE')):
            held = {'label': 'ob o-af8a8b08', 'state': 'queued', 'discovery_hold': 'GitHub has it'}
            own = {'label': '#2561 change', 'state': 'queued', 'priority': 'normal', 'source_id': 'org/app/pr/2561'}
            lines, _, _, rows, _ = run([ORDER], [held, own], prs=[github_fake.row(2561, **github_fake.ARMED, **stopped)])
            self.assertIn('promoted queue row "#2561 change"', lines[0])
            self.assertEqual([(r['label'], r.get('discovery_hold')) for r in rows], [('ob o-af8a8b08', 'GitHub has it'), ('#2561 change', None)])

    def test_live_terminal_named_for_the_pr_owns_it(self):
        """t1 relaunched #2561 by hand as merge-2561 while claim 056f1abe sat unbound: no duplicate launch."""
        for term in ({'address': 'server/t139', 'name': 'merge-2561', 'state': 'live'},
                     {'address': 'server/t140', 'name': 'pr-fix', 'labels': {'queue.pr': '2561'}}):
            lines, launches, _, rows, _ = aw.watch([ORDER], [dict(CLAIMED)], [PR], NOW, DEAD, {}, apply=True,
                                                   terms=[term])
            self.assertEqual((lines, launches), ([], []))
        other = {'address': 'server/t141', 'name': 'merge-25610', 'state': 'live'}
        self.assertEqual(aw.watch([ORDER], [dict(CLAIMED)], [PR], NOW, DEAD, {}, apply=True, terms=[other])[1],
                         [CLAIMED['decision_id']])
        gone = {'address': 'server/t139', 'name': 'merge-2561', 'state': 'exited'}
        self.assertEqual(aw.watch([ORDER], [dict(CLAIMED)], [PR], NOW, DEAD, {}, apply=True, terms=[gone])[1],
                         [CLAIMED['decision_id']])

    def test_merged_pr_is_skipped(self):
        self.assertEqual(run([ORDER], [], prs=[{'number': 9999}])[0], [])

    def test_inside_interval_waits_then_fires(self):
        fresh = dict(ORDER, since=NOW - 10 * 60)
        state = {}
        self.assertEqual(run([fresh], [], state=state)[0], [])
        self.assertEqual(run([fresh], [], state=state, ts=NOW + 21 * 60)[0][0][:23], 'ORDER NOT MOVING #2561 ')

    def test_movement_resets_the_clock(self):
        state = {}
        run([ORDER], [dict(CLAIMED)], state=state, apply=False)
        moved = dict(ORDER, next='CI running on new head')
        self.assertEqual(run([moved], [dict(CLAIMED)], state=state, ts=NOW + 60)[0], [])

    def test_repair_gives_the_owner_a_fresh_interval(self):
        state = {}
        run([ORDER], [dict(CLAIMED)], state=state)
        self.assertEqual(run([ORDER], [dict(CLAIMED)], state=state, ts=NOW + 5 * 60)[0], [])

    def test_report_only_without_apply(self):
        lines, launches, _, rows, _ = run([ORDER], [dict(CLAIMED)], apply=False)
        self.assertEqual(launches, [])
        self.assertIn('fix: work_queue.py check --apply', lines[0])


class NonPrAsk(unittest.TestCase):
    def test_the_advice_fits_the_ask(self):
        advice = lambda item, rows=(), **kw: run([item], [dict(r) for r in rows], **kw)[0][0].split(' -> ')[1]
        self.assertEqual(advice(REQUEST, apply=False), 'answer it, close it with his words, or hand it out: work_queue.py check --apply')
        for text in ('by ready i mean the tests are green not only written', 'And by green i meant every one of them passes'):
            lines, launches, _, rows, _ = run([dict(REQUEST, item=text)], [])
            self.assertIn('answer it in your next reply', lines[0])
            self.assertEqual((launches, rows), ([], []), text)
        for text in ('i mean merge the export page today', 'send the report by noon, i mean the short one'):
            self.assertFalse(aw.conversational(dict(REQUEST, item=text)), text)

    def test_words_without_a_next_step_are_told_and_nobody_is_started(self):
        import obligations
        lines, launches, _, rows, _ = run([dict(REQUEST, source='request', next=obligations.TYPED_NEXT)], [])
        self.assertIn('no worker is started on it', lines[0])
        self.assertEqual((launches, rows), ([], []))

    def test_the_watch_on_asks_starts_nobody_the_queue_would_hold(self):
        import work_queue
        for item, hold in ((dict(REQUEST, item='pull the last 30 days of redemptions per tier'), work_queue.NAMELESS_HOLD), (dict(REQUEST, source='scheduled'), work_queue.CHECK_HOLD), (dict(REQUEST, source='reply-watch'), work_queue.READER_HOLD)):
            with patch.object(aw, 'is_ask', return_value=True):
                lines, launches, _, rows, _ = run([item], [])
            self.assertIn(hold, lines[0])
            self.assertEqual((launches, rows), ([], []))

    def test_a_row_that_waits_for_his_answer_is_told_and_never_started_again(self):
        row = dict(label='ob ' + REQUEST['id'], state='waiting-human', on='his pick of the price')
        lines, launches, _, rows, _ = run([REQUEST], [dict(row)])
        self.assertIn('waits for: his pick of the price', lines[0])
        self.assertEqual((launches, rows), ([], [row]))
        rows = run([REQUEST], [dict(row, on=None)])[3]    # a wait that names nothing is no reason to stand still
        self.assertEqual(rows[0]['state'], 'queued')

    def test_unanswered_data_request_is_queued_and_surfaced(self):
        lines, _, _, rows, _ = run([REQUEST], [])
        self.assertTrue(lines[0].startswith('ASK NOT MOVING: pull the last 30 days'), lines)
        row = rows[0]
        self.assertEqual((row['label'], row['state'], row['priority']), ('ob work-ask-c942bbed4856', 'queued', 'high'))
        self.assertIn('delivered evidence', row['brief'])
        self.assertIn('Source: ', row['brief'])
        brief = aw.ask_brief(dict(REQUEST, session='sess-1', **{'from': 'box/t3'}))
        self.assertIn('from box/t3, session sess-1', brief)
        merge = aw.merge_brief(dict(REQUEST, pr=7, merge_order=True))
        self.assertIn('Report to your lead', merge)
        self.assertIn('a risk, or no answer in 10 minutes also goes to the Orchestrator', merge)
        self.assertNotIn('nobody but your parent', merge)
        for text in ('ok then finish the refund test', 'do all that https://github.com/org/app/pull/7 now please ok'):
            self.assertFalse(aw.conversational(dict(REQUEST, item=text)), text)

    def test_chat_question_is_surfaced_not_relaunched(self):
        for text in ('tldr', 'so will this be safe against the store review gap?', 'ok then finish it all to completion'):
            lines, _, _, rows, _ = run([dict(REQUEST, item=text)], [])
            self.assertEqual(rows, [])
            self.assertIn('answer it in your next reply', lines[0])

    def test_human_only_and_old_asks_are_not_relaunched(self):
        lines, _, _, rows, _ = run([dict(REQUEST, status='simon')], [])
        self.assertEqual((lines, rows), ([], []))
        old = dict(REQUEST, since=NOW - 3 * 86400)
        lines, _, _, rows, _ = run([old], [], state={})
        self.assertEqual(rows, [])
        self.assertIn('over 24 h old', lines[0])

    def test_repairs_are_capped_newest_first(self):
        asks = [dict(REQUEST, id='work-ask-%d' % i, since=T0 + i) for i in range(5)]
        lines, _, _, rows, _ = run(asks, [])
        self.assertEqual([r['label'] for r in rows], ['ob work-ask-4', 'ob work-ask-3', 'ob work-ask-2'])
        self.assertEqual(sum('next check repairs it' in ln for ln in lines), 2)

    def test_the_parts_of_his_messages_never_push_an_order_off_the_list_and_start_no_worker(self):
        import obligations
        parts = [dict(REQUEST, id='work-ask-p-%d' % i, item='add the export button to page %d' % i, next=obligations.TYPED_NEXT, since=T0 + 60 + i) for i in range(20)]
        lines, launches, _, rows, _ = run([*parts, ORDER], [])
        self.assertIn('ORDER NOT MOVING', lines[0])
        self.assertFalse([r for r in rows if r['label'].startswith('ob work-ask-p')], 'no worker for a part')

    def test_closed_ask_leaves_the_state(self):
        state = {}
        run([REQUEST], [], state=state)
        self.assertIn(REQUEST['id'], state)
        run([], [], state=state)
        self.assertEqual(state, {})


class Actions(unittest.TestCase):
    def test_launch_and_reclaim_commands(self):
        calls = []
        aw.run_actions(['c1'], ['c2'], start=lambda argv, log: calls.append(argv[2:]))
        self.assertEqual(calls, [['launch', '--claim', 'c1', '--path', 'check --apply'], ['reclaim', '--claim', 'c2', '--confirmed-absent']])

    def test_uncertain_launch_is_reclaimed(self):
        _, launches, reclaims, _, _ = run([ORDER], [dict(CLAIMED, launch_attempted=True)])
        self.assertEqual((launches, reclaims), ([], [CLAIMED['decision_id']]))


if __name__ == '__main__':
    unittest.main()
