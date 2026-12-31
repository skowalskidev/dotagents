#!/usr/bin/env python3
"""Tests for bin/obligations.py: a fired trigger and a missing owner surface; a done or unfired line does not.
Replays 2026-12-03: the Reviewer skill landed while 'start it once done' sat open, and nobody started it."""
import fcntl
import importlib.util
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ["AGENT_MACHINE_HEALTH"] = "off"  # never launch fleet work from offline fixtures
os.environ["AGENT_DELEGATED_WORKER"] = "0"  # exercise Stop regardless of the test runner's role


_T = tempfile.mkdtemp()
# No chat of this machine: a test that read them took over 200 of its 330 seconds on them (30 Dec 2026), and more on a busy day.
for _name in ("CLAUDE_PROJECTS_DIR", "CODEX_HOME"):
    os.environ[_name] = str(Path(_T) / _name.lower())
    os.mkdir(os.environ[_name])
os.environ["AGENT_OUTCOME_STATE"] = str(Path(_T) / "outcomes.json")
os.environ["AGENT_SENDS_STORE"] = str(Path(_T) / "sends.jsonl")
os.environ["WORKER_LIVENESS_STATE"] = str(Path(_T) / "worker-liveness")
os.environ["AGENT_PROMPT_STATE"] = str(Path(_T) / "prompt-state")
os.environ["AGENT_STEP_TIMES"] = str(Path(_T) / "step-times.jsonl")  # its invented deploys filled the live log on 25 Dec 2026
os.environ["AGENT_ORCHESTRATOR_LOG"] = str(Path(_T) / "observations.jsonl")
os.environ.update(AGENT_OBLIGATION_EVENTS=str(Path(_T) / "state" / "events.jsonl"), DECISION_LEDGER_HOME=str(Path(_T) / "state"),
                  OBLIGATIONS_PR_STATES="{}", OBLIGATIONS_LIVE="")
os.environ.pop("HC_TERMINAL_ID", None)
os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)  # a run started by a headless chat still plays his chats
spec = importlib.util.spec_from_file_location("ob", Path(__file__).resolve().parent / "obligations.py")
ob = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ob)
FAILS = []
CHECKS = 0
HANG_S = 60  # only stops a hung child; how long a live hook takes is measured on the event log, not here


def whole_list(message):
    """The whole daily list, which the message names by its path."""
    return Path(message.rsplit('The whole list: ', 1)[1]).read_text()


def check(cond, msg):
    global CHECKS
    CHECKS += 1
    if not cond:
        FAILS.append(msg)


def test_dated_parts_stay_visible_and_only_valid_holds_count_apart():
    from unittest.mock import patch
    now, day = 1_800_000_000, 86400
    base = dict(id='part-1', state='open', source='request', owner='t1', part=1,
                source_message=dict(at=now-2*day), since=now-2*day, item='add the menu',
                due=now+120, quiet_until=now+240, next='build the menu after the dated hold')
    current, notes = [base], {}
    with patch.object(ob, 'store_state', side_effect=lambda *_: ({r['id']: r for r in current}, notes)), \
         patch.object(ob, 'held_rows', side_effect=lambda *_: current), \
         patch.object(ob, 'live_terminals', return_value=[]), \
         patch.object(ob, 'owner_alive', side_effect=lambda owner, _: {'t1': True, 't9': False}.get(owner)), \
         patch.object(ob, 'closed_parts', return_value=[]), patch.object(ob, 'older_asks', return_value=0):
        check(ob.dropped_parts('.', now) == [] and ob.dropped_parts('.', now, 'dated') == current,
              'a live owner with a next step and two bounded future dates is dated, never lost')
        text = ob.dropped_text('.', now)
        date = ob.time.strftime('%d %b %H:%M', ob.time.localtime(now+120))
        check(text[0].startswith('Dropped: 0 parts') and f'Dated: 1, soonest {date}.' in text[0]
              and any('part-1' in line for line in text), 'dated parts and their soonest ending remain on the list')
        with patch.object(ob, 'store_rows', return_value=[]):
            counts = ob.record_counts('.', now=now)
        check((counts['dropped'], counts['dated']) == (0, 1), 'the records JSON always stores both counts')
        for change, reason in ((dict(due=now), 'due expired'), (dict(quiet_until=now), 'hold expired'),
                               (dict(due=None), 'due absent'), (dict(quiet_until=None), 'hold absent'),
                               (dict(next='  '), 'no next step'), (dict(next='later'), 'bare later'),
                               (dict(next=ob.TYPED_NEXT), 'recorder placeholder'),
                               (dict(owner='t9'), 'owner ended'), (dict(owner='t5'), 'owner unconfirmed'),
                               (dict(owner='simon'), 'no agent owns it'), (dict(by_step=True), 'automatic date on the row')):
            current[:] = [dict(base, **change)]
            check(ob.dropped_parts('.', now) == current and not ob.dropped_parts('.', now, 'dated'),
                  f'an invalid dated hold stays dropped: {reason}')
        current[:] = [dict(base, due=now+40*day, quiet_until=now+40*day)]
        check(ob.dropped_parts('.', now, 'dated') == current, 'how far off the day lies is for whoever leads it')
        current[:] = [dict(base, by_step=True)]
        check(ob.dropped_parts('.', now) == current and not ob.dropped_parts('.', now, 'dated'),
              'a date the block inferred by itself stays dropped')
        current[:] = [dict(base, perhaps='reply abcd1234 10:00 (u1)')]
        check(ob.dropped_parts('.', now, 'perhaps') == current and not ob.dropped_parts('.', now, 'dated'),
              'perhaps answered keeps its existing count even with a valid dated hold')
        current[:] = []
        check('Dated: 0, soonest none.' in ob.dropped_text('.', now)[0], 'zero dated holds is printed too')


def test_a_dated_part_is_rechecked_at_the_next_reading():
    from unittest.mock import patch
    now, day = 1_800_000_000, 86400
    row = dict(id='dated', state='open', owner='t7', part=1, source='request', item='build the menu',
               source_message=dict(at=now-2*day), since=now-2*day, due=now+120,
               quiet_until=now+120, next='build the menu after the hold')
    alive = [True]
    with patch.object(ob, 'store_state', return_value=({'dated': row}, {})), \
         patch.object(ob, 'held_rows', return_value=[row]), \
         patch.object(ob, 'live_terminals', return_value=[]) as inventory, \
         patch.object(ob, 'owner_alive', side_effect=lambda *_: alive[0]):
        check(ob.dropped_parts('.', now, 'dated') == [row], 'the first reading sees a valid dated hold')
        alive[0] = False
        check(ob.dropped_parts('.', now) == [row] and not ob.dropped_parts('.', now, 'dated'),
              'an ended owner returns to dropped at the next reading')
        alive[0] = True
        check(ob.dropped_parts('.', now+120) == [row], 'a date that just passed returns to dropped')
        check(all(call.kwargs.get('fresh') is True for call in inventory.call_args_list),
              'every classification requests a fresh owner inventory')


def test_a_part_may_get_a_later_date_as_often_as_its_lead_wants():
    from unittest.mock import patch
    now, day = 1_800_000_000, 86400
    rows = [dict(t='open', id='part-date', ts=now-2*day, source='request', owner='t7', part=1,
                 source_message=dict(at=now-2*day), item='build the menu', next='build the menu after the hold')]
    def date(at, **extra):
        rows.append(dict(t='block', id='part-date', ts=now-60+len(rows), until=at, reason='build the menu after the hold', owner='t7', **extra))
        state = ob.state_of(rows)
        with patch.object(ob, 'store_state', return_value=state), patch.object(ob, 'live_terminals', return_value=[]), \
             patch.object(ob, 'owner_alive', return_value=True):
            return len(ob.dropped_parts('.', now, 'dated'))
    check([date(now+120), date(now+240), date(now+30*day)] == [1, 1, 1], 'a later date from a living owner made the part count as dropped')
    check(date(now+360, by_step=True) == 0, 'a date that the program guessed counted as given')



def test_a_process_reads_the_native_owner_inventory_only_once():
    from unittest.mock import patch
    import herdr
    import json
    import subprocess
    result = subprocess.CompletedProcess([], 0, json.dumps({'terminals': [], 'machines': []}))
    with patch.dict(os.environ), patch.object(ob, 'LOG', Path(_T)/'one-inventory/events.jsonl'), \
         patch.object(ob, '_LIVE_TERMINALS_READ', [], create=True), \
         patch.object(herdr, 'run_process', return_value=result) as native:
        os.environ.pop('OBLIGATIONS_LIVE', None)
        for _ in range(5):
            check(ob.live_terminals(fresh=True).fresh is True, 'the shared reading is native, never a kept negative')
        check(native.call_count == 1, 'at most one native inventory read per process')
    with patch.dict(os.environ), patch.object(ob, '_LIVE_TERMINALS_READ', [], create=True), \
         patch.object(herdr, 'run_process', side_effect=OSError('away')) as native:
        os.environ.pop('OBLIGATIONS_LIVE', None)
        check(ob.live_terminals(fresh=True) is None and ob.live_terminals(fresh=True) is None,
              'an unreadable inventory remains unknown, never an empty proof')
        check(native.call_count == 1, 'a failed native read is not repeated within the process')


def test_automatic_dates_survive_updates_and_pr_alias_blocks():
    from unittest.mock import patch
    now, day = 1_800_000_000, 86400
    opened = dict(t='open', id='part-auto', ts=now-3*day, source='request', owner='t7', part=1, pr='12',
                  source_message=dict(at=now-3*day), item='build the menu', next='build the menu after the hold')
    for target in ('part-auto', '#12'):
        rows = [opened, dict(t='block', id=target, ts=now-2*day, until=now+day, by_step=True,
                             reason='build the menu after the hold', owner='t7'),
                dict(t='update', id='part-auto', ts=now-day-1, changes={'checked_at': 1})]
        def classify():
            state = ob.state_of(rows)
            with patch.object(ob, 'store_state', return_value=state), patch.object(ob, 'live_terminals', return_value=[]), \
                 patch.object(ob, 'owner_alive', return_value=True):
                return state[0]['part-auto'], ob.dropped_parts('.', now, 'dated')
        item, dated = classify()
        check(item.get('by_step') is True and not dated, f'an update or alias cannot lose automatic date provenance: {target}')
        rows.append(dict(t='block', id='#12', ts=now-day-1, until=now+2*day,
                         reason='build the menu after the assigned hold', owner='t7'))
        item, dated = classify()
        check(item.get('by_step') is False and len(dated) == 1, 'an explicitly assigned date replaces the automatic one')


def test_later_with_punctuation_names_no_next_step():
    from unittest.mock import patch
    now, day = 1_800_000_000, 86400
    row = dict(id='part-later', state='blocked', source='request', owner='t7', part=1,
               source_message=dict(at=now-2*day), since=now-2*day, due=now+120, quiet_until=now+120)
    with patch.object(ob, 'store_state', return_value=({'part-later': row}, {})), \
         patch.object(ob, 'held_rows', return_value=[row]), patch.object(ob, 'live_terminals', return_value=[]), \
         patch.object(ob, 'owner_alive', return_value=True):
        for step in ('later', 'Later.', 'LATER!', "'later?'", 'later...', '-', '...', '123', ob.TYPED_NEXT+'.'):
            row['next'] = step
            check(not ob.dropped_parts('.', now, 'dated'), f'punctuation cannot make a placeholder concrete: {step}')
        row['next'] = 'build the menu later.'
        check(ob.dropped_parts('.', now, 'dated') == [row], 'an actual step remains concrete')


def test_the_daily_list_names_a_dated_part_once():
    from unittest.mock import patch
    import asked_questions
    now, day = 1_800_000_000, 86400
    row = dict(id='part-once', state='blocked', source='request', owner='t7', part=1, session='s',
               source_message=dict(at=now-2*day), since=now-2*day, ts=now-2*day, item='build the menu',
               due=now+120, quiet_until=now+120, next='build the menu after the hold')
    sent = []
    with patch.object(ob, 'store_state', return_value=({'part-once': row}, {})), \
         patch.object(ob, 'store_rows', return_value=[]), patch.object(ob, 'store_add'), \
         patch.object(ob, 'held_rows', return_value=[row]), patch.object(ob, 'take_in'), patch.object(ob, 'settle_parts'), \
         patch.object(ob, 'live_terminals', return_value=[]), patch.object(ob, 'owner_alive', return_value=True), \
         patch.object(ob, 'closed_parts', return_value=[]), patch.object(ob, 'older_asks', return_value=0), \
         patch.object(asked_questions, 'daily', return_value=[]), patch('worker_liveness.nobody_kept', return_value=['hello', 'DONE: the table'], create=True):
        ob.typed_daily('.', lambda _, text: sent.append(text) or True, now)
    check(len(sent) == 1 and whole_list(sent[0]).count('part-once') == 1, 'a dated part appears in one group, once')
    check('for nobody: 2.' in whole_list(sent[0]) and '- "DONE: the table"' in whole_list(sent[0]), 'the daily list counts the texts kept for nobody and shows how they begin')
    check('Dated: 1' in whole_list(sent[0]), 'its dated group remains visible')


def test_docs_without_smoke_close_only_after_verified_deploy():
    from unittest.mock import patch
    import contextlib
    item = dict(id='product-42', source='product', pr='42', repo='o/r', merge_sha='a'*40,
                landed_at=ob.DELIVERY_FROM+1, state='open')
    saved = []
    files = [dict(filename=n) for n in ('docs/use.md', 'tests/test_use.py', 'README.md', 'server/README.md', 'NOTES.md', 'src/use.test.ts', 'server/test_use.py', '.github/workflows/ci.yml')]
    changed = [len(files)]
    def route(args):
        return files if '/files?' in args[1] else dict(body='## Deploy TLDR\n\n1. Merge.\n', base=dict(ref='main'), changed_files=changed[0])
    with patch.object(ob, 'store_lock', side_effect=lambda *a, **k: contextlib.nullcontext()), \
         patch.object(ob, 'append_locked', side_effect=lambda root, row: saved.append(row)), \
         patch.object(ob, 'merge_orders', return_value={}), patch.object(ob, 'merge_deploy') as deploy:
        def read(state):
            saved.clear()
            deploy.return_value = dict(state=state)
            result = ob.observe_delivery('/unused', item, route, item['landed_at']+60, True)[0]
            delivery = saved[-1] if saved else {}
            return result, delivery
        result, delivery = read('success')
        check(result == 'observed' and bool(delivery.get('no_smoke')), 'docs and tests without Smoke remain open or lose the gap note')
        check(ob.delivery_settled(dict(item, delivery=delivery)) and ob.delivered(dict(item, delivery=delivery)), 'the journal cannot settle the documented gap')
        recorded = ob.state_of([dict(item, t='open', ts=item['landed_at']), {**delivery, 'ts': item['landed_at']+60}])[0][item['id']]
        check(recorded['state'] == 'closed' and recorded['delivery'].get('no_smoke'), 'replaying the saved delivery lost closure or the gap note')
        check(not ob.delivered(dict(item, delivery=dict(delivery, smoke=dict(result='fail')))), 'a gap note hid a failed smoke')
        check(read('failure')[0] == 'open', 'a failed docs deploy closed')
        for names in ([dict(filename='server/run.py')], *([dict(filename=n)] for n in ('src/content/price.md', 'src/pages/about.md', 'src/pages/about-us.md', 'src/pages/readme.md',
                      'src/pages/docs/use.md', 'app/docs/page.tsx', 'app/test/page.tsx', 'src/latest.ts', 'src/contest.md')), [], [dict(filename='docs/use.md')]*100,
                      [dict(filename='docs/use.md', previous_filename='server/run.py')]):
            files[:], changed[0] = names, len(names) if len(names) < 100 else 101
            check(read('success')[0] != 'observed', 'product, unread, truncated or renamed product files bypassed Smoke')
        for total in (3, None):
            files[:], changed[0] = [dict(filename='docs/use.md'), dict(filename='docs/more.md')], total
            check(read('success')[0] != 'observed', 'a list shorter than the pull request says, or of unknown length, bypassed Smoke')


test_dated_parts_stay_visible_and_only_valid_holds_count_apart()
test_a_dated_part_is_rechecked_at_the_next_reading()
test_a_part_may_get_a_later_date_as_often_as_its_lead_wants()
test_a_process_reads_the_native_owner_inventory_only_once()
test_automatic_dates_survive_updates_and_pr_alias_blocks()
test_later_with_punctuation_names_no_next_step()
test_the_daily_list_names_a_dated_part_once()
test_docs_without_smoke_close_only_after_verified_deploy()


def test_a_settled_summary_keeps_a_row_for_each_waiting_pr():
    from unittest.mock import patch
    events = [dict(t='open', id='summary', source='handoff', ts=100, pr='41', session='s', owner='lead',
                   item='PR #41 finished; PR #42 waits', report='PR #41 finished; PR #42 waits', next='finish the remaining pull request',
                   **{'from': 'node/t3'})]
    def state():
        return ob.state_of(events)
    def add(root, row, **kw):
        events.append({'ts': 400, **row})
        return events[-1]
    with patch.object(ob, 'store_state', side_effect=lambda root: state()), patch.object(ob, 'store_add', side_effect=add), \
         patch.object(ob, 'pr_ends', return_value={'41': ('MERGED', 300)}), patch.object(ob, '_decisions', return_value=[]), \
         patch.object(ob, 'owner_alive', return_value=False):
        check(ob.settle_reports('/unused', 400, []) == 1, 'the settled summary never closed')
        rows = state()[0]
        waiting = [r for r in rows.values() if r.get('pr') == '42' and r['state'] in ('open', 'blocked')]
        check(len(waiting) == 1 and rows['summary']['state'] == 'closed', 'closing the summary lost the waiting PR only row')
        opened = [i for i, r in enumerate(events) if r['t'] == 'open' and r.get('pr') == '42']
        closed = [i for i, r in enumerate(events) if r['t'] == 'close' and r['id'] == 'summary']
        check(bool(opened and closed and opened[0] < closed[0]), 'the summary closed before its remaining work was retained')
        check(ob.settle_reports('/unused', 500, []) == 0, 'a still-open PR was settled by another PR merge')
        check(len([r for r in events if r['t'] == 'open' and r.get('pr') == '42']) == 1, 'a second pass duplicated the waiting PR')
        events[:] = events[:1] + [dict(events[0], id='own-42', pr='42', item='PR #42 waits', report='PR #42 waits')]
        ob.settle_reports('/unused', 400, [])
        check(len([r for r in state()[0].values() if r.get('pr') == '42' and r['state'] == 'open']) == 1,
              'an existing independent row was duplicated')


test_a_settled_summary_keeps_a_row_for_each_waiting_pr()


def settled_after(report, step, owner='lead', state='open', written=500, ends=('MERGED', 300), twice=False):
    """(rows, what was closed) after the closer read one made-up report of pull request 101."""
    from unittest.mock import patch
    events = [dict(t='open', id='r', source='handoff', ts=written, pr='101', session='s', owner=owner, item='node/t3: ' + report.split('\n')[0],
                   report=report, next=step, **{'from': 'node/t3'})]
    if state == 'blocked':
        events.append(dict(t='block', id='r', ts=written, reason=step))
    def add(root, row, **kw):
        events.append({'ts': 900, **row})
        return events[-1]
    with patch.object(ob, 'store_state', side_effect=lambda root: ob.state_of(events)), patch.object(ob, 'store_add', side_effect=add), \
         patch.object(ob, 'pr_ends', return_value={'101': ends}), patch.object(ob, '_decisions', return_value=[]), \
         patch.object(ob, 'owner_alive', return_value=True), \
         patch.object(ob, 'pr_turns', return_value={'101': ['MERGED', '', '', 'abcdef0123456789']}, create=True):
        count = ob.settle_reports('/unused', 900, [])
        if twice:
            count += ob.settle_reports('/unused', 901, [])
    return ob.state_of(events)[0], count


def test_a_report_of_a_merged_pull_request_closes_itself():
    auto = "hand #101 at abc1234 to the Reviewer for Simon's look, or queue it on his logged word"
    rows, n = settled_after('DEPLOYED #101 run 5, functions and site deployed.', auto)
    check(n == 1 and rows['r']['state'] == 'closed', 'a DEPLOYED report written after the merge stayed open')
    check('#101 merged' in rows['r'].get('evidence', '') and 'abcdef012' in rows['r'].get('evidence', ''), 'the proof names no merge time and commit')
    rows, n = settled_after('READY #101 at abc1234, needs the merge word.', "waits for Simon's 'merge 101'", owner='simon', state='blocked', written=200)
    check(n == 1 and rows['r']['state'] == 'closed', 'a READY report that only waited for the merge word stayed open after the merge')
    rows, n = settled_after('[from x] READY #101, for Simon\'s merge word: \'merge 101\'.', "Simon's words 'merge 101', deadline 31 Dec", state='blocked', written=200)
    check(n == 1 and len(rows) == 1, 'the wait for the merge word was taken for something beyond the merge')
    rows, n = settled_after('REPORT: final head #101 is green.', 'Checks green; waits for \'merge 101\'', state='blocked', written=200)
    check(n == 1, 'a row that waits for nothing but the merge word stayed open after the merge')


def test_what_a_report_asks_beyond_the_merge_stays_in_its_own_row():
    auto = "hand #101 to the Reviewer for Simon's look, or queue it on his logged word"
    rows, n = settled_after('DONE #101: merged abc1234, live, smoke PASS. No failures. OPEN FOR SIMON: add the credits text, or keep texts off?', auto, twice=True)
    rest = [r for r in rows.values() if r.get('summary') == 'r']
    check(n == 1 and rows['r']['state'] == 'closed' and len(rest) == 1 and rest[0]['state'] == 'open', 'the open point closed with the merge, or twice')
    check(rest and rest[0]['item'].endswith('OPEN FOR SIMON: add the credits text, or keep texts off?') and 'smoke PASS' not in rest[0]['item'],
          'the row kept is not the part beyond the merge')
    check(rest and rest[0]['next_check_at'] > 901 and rest[0]['id'] in rows['r']['evidence'], 'the part that stays would wake somebody today, or is not named')


def test_a_report_that_waits_for_more_than_the_merge_stays():
    auto = "hand #101 to the Reviewer for Simon's look, or queue it on his logged word"
    for why, report, step, more in (
            ('a fault found after the merge', 'DEPLOYED #101, the smoke failed on the pay page.', auto, {}),
            ('a next step that is a live check', 'DEPLOYED #101, site deployed.', 'live check of the pay page tomorrow', {}),
            ('READY written after the merge', 'READY: follow-up of #101, new head.', auto, {}),
            ('the first sentence asks', 'DEPLOYED #101, please send the two counts back.', auto, {}),
            ('a PR closed without a merge', 'READY #101.', "waits for 'merge 101'", dict(state='blocked', written=200, ends=('CLOSED', 300))),
            ('a data request', 'REPORT: request DATA REQUEST: #101 current body.', "waits for 'merge 101'", dict(state='blocked', written=200)),
            ('an ask of his', 'READY #101. Simon asked for a second button.', "waits for 'merge 101'", dict(state='blocked', written=200)),
            ('a blocked row that is no such report', 'REPORT: #101 waits for the walk.', 'walk on the phone', dict(state='blocked', written=200))):
        rows, n = settled_after(report, step, **more)
        check(n == 0 and rows['r']['state'] != 'closed' and len(rows) == 1, f'closed although there is {why}')


def test_only_routine_words_close_with_the_merge():
    """Every sentence a report says beyond the known routine stays open: no list of danger words decides it (outside read, 30 Dec 2026)."""
    auto = "hand #101 at abc1234 to the Reviewer for Simon's look, or queue it on his logged word"
    before = dict(state='blocked', written=200)
    for said in ('Needs the API key rotated', 'Run the migration by hand', 'Three members need a refund', 'The price change needs his yes',
                 'But login fails on the iPad', 'Nobody tried it on a small phone', 'Not deployed', 'Merge #101 first?', 'Merge 102',
                 'And waits for merge 102', 'Checks green ❌', 'Smoke PASS 🔴', 'CI green: no'):
        for owner in ('lead', 'simon'):
            rows, _ = settled_after(f'READY #101. {said}.', "waits for 'merge 101'", owner=owner, **before)
            kept = [r for r in rows.values() if r['state'] in ('open', 'blocked') and said in str(r.get('report'))]
            check(len(kept) == 1 and kept[0]['owner'] == owner, f'lost with the merge ({owner}): {said!r}')
    for said in ('Sign in returns 500 for new users', '12 members lost their plan', 'Migration still has to run', 'Rollback needed',
                 'Needs the store login typed on the box'):
        rows, n = settled_after(f'DEPLOYED #101. {said}.', auto)
        kept = [r for r in rows.values() if r['state'] == 'open' and said in str(r.get('report'))]
        check(len(kept) == 1 and (kept[0]['id'] == 'r' or kept[0]['next_check_at'] <= 900 + ob.DEFAULT_WITHIN_H * 3600),
              f'a report written after the merge lost, or put off for a day: {said!r}')
    for said in ('READY #101 at abc1234, needs the merge word.', "[from x] READY #101 (ABC-12), for Simon's merge word: 'merge 101'. CI green.",
                 'READY #101. Checks are green; both readers SHIP on this head. No findings.'):
        rows, n = settled_after(said, "waits for 'merge 101'", **before)
        check(n == 1 and len(rows) == 1, f'routine words left a row behind: {said!r}')


def test_a_link_to_another_repository_closes_nothing():
    from unittest.mock import patch
    auto = "hand #101 to the Reviewer for Simon's look, or queue it on his logged word"
    for text, here, closes in (
            ('READY #101. https://github.com/made-up/other/pull/101', ('made-up', 'shop'), False),
            ('REPORT: made-up/other#101 is ready.', ('made-up', 'shop'), False),
            ('REPORT: other-app#101 is ready.', ('made-up', 'shop'), False),
            ('REPORT: https://github.com/made-up/shop/pull/101 is ready.', None, False),
            ('REPORT: https://github.com/Made-Up/shop/pull/101 is ready.', ('made-up', 'shop'), True),
            ('REPORT: shop#101 is ready.', ('made-up', 'shop'), True)):
        with patch.object(ob, 'origin_repo', return_value=here, create=True):
            rows, n = settled_after(text, 'look at it', written=200)
        check((n == 1) == closes, f'{"left open" if closes else "closed"}: {text!r} in {here}')


def turns_world(numbers, merged=(), reverts=(), say=None):
    """A made-up record with one READY report for each pull request, and a GitHub that answers the closer: (pass, rows, reads)."""
    from unittest.mock import patch
    import json
    import re
    import subprocess as sp
    root = Path(tempfile.mkdtemp(dir=_T)).resolve()
    events = [dict(t='open', id=f'r{n}', source='handoff', ts=200, pr=str(n), session='s', owner='lead', item=(say or {}).get(n, f'READY #{n}.'), report=(say or {}).get(n, f'READY #{n}.'),
                   next=f"waits for 'merge {n}'") for n in numbers]
    events += [dict(t='block', id=f'r{n}', ts=200, reason=f"waits for 'merge {n}'") for n in numbers]
    state = {str(n): 'MERGED' if n in merged else 'OPEN' for n in numbers}
    reads, clock, reverted = [], [1000.0], list(reverts)
    def add(_root, row, **kw):
        events.append({'ts': clock[0], **row})
        return events[-1]
    def run(argv, **kw):
        if argv[0] == 'git':
            return sp.CompletedProcess(argv, 0, 'https://github.com/made-up/shop.git\n', '')
        query = argv[-1]
        asked = re.findall(r'p(\d+):pullRequest', query)
        reads.append((clock[0], asked))
        repo = {f'p{n}': dict(state=state[n], closedAt='1970-01-01T00:05:00Z' if state[n] != 'OPEN' else None, updatedAt='1970-01-01T00:05:00Z',
                              mergeCommit=dict(oid='abcdef0123456789'), author=None) for n in asked}
        if 'reverts:' in query:
            repo['reverts'] = dict(nodes=reverted)
        return sp.CompletedProcess(argv, 0, json.dumps(dict(data=dict(viewer=dict(login='me'), repository=repo))), '')
    def passed(seconds=0):
        clock[0] += seconds
        env = {k: v for k, v in os.environ.items() if k != 'OBLIGATIONS_PR_STATES'}
        with patch.dict(os.environ, env, clear=True), patch.object(ob, 'LOG', root / 'events.jsonl'), patch.object(ob.time, 'time', lambda: clock[0]), \
                patch.object(sp, 'run', run), patch.object(ob, 'store_state', side_effect=lambda _root: ob.state_of(events)), \
                patch.object(ob, 'store_add', side_effect=add), patch.object(ob, '_decisions', return_value=[]):
            return ob.settle_reports(root, clock[0], [])
    passed.events = events
    return passed, lambda: ob.state_of(events)[0], reads, state, reverted


def test_every_named_pull_request_is_read_again_in_turns():
    """One pass read the first 100 pull requests in row order: with 188 named, the later ones were never read (30 Dec 2026)."""
    numbers = range(1000, 1250)
    passed, rows, reads, state, _ = turns_world(numbers, merged=range(1150, 1250))
    closed = sum(passed(600) for _ in range(5))
    check(closed == 100, f'{closed} of the 100 reports on merged pull requests behind the first hundred closed')
    check(all(len(asked) <= 100 and len(set(asked)) == len(asked) for _, asked in reads), 'one read asked for more than 100, or for one twice')
    seen = [n for _, asked in reads for n in asked]
    check(all(seen.count(str(n)) == 1 for n in range(1150, 1250)), 'a merged pull request was read again')
    before = len(reads)
    for _ in range(9):
        passed(60)
    check(len(reads) - before <= 1, f'{len(reads) - before} reads within ten minutes')
    at = len(reads)
    for _ in range(3):  # 150 open ones: each again within ceil(150 / 50) reads
        passed(600)
    check({n for _, asked in reads[at:] for n in asked} == {str(n) for n in range(1000, 1150)}, 'an open pull request was not read again in three turns')
    state['1003'] = 'MERGED'
    check(sum(passed(600) for _ in range(3)) == 1 and rows()['r1003']['state'] == 'closed', 'a later merge closed nothing within three turns')


def test_a_revert_opens_the_report_again():
    passed, rows, reads, state, reverts = turns_world((101, 102), merged=(101,))
    check(passed() == 1 and rows()['r101']['state'] == 'closed', 'the report did not close on its merge')
    reverts.append(dict(number=103, title='Revert "add the export button"', body='Reverts made-up/shop#101', mergedAt='1970-01-01T00:20:00Z'))
    reverts.append(dict(number=104, title='Revert "another"', body='Reverts made-up/other#102', mergedAt='1970-01-01T00:20:00Z'))
    passed(600)
    row = rows()['r101']
    check(row['state'] in ('open', 'blocked') and '#103 reverted #101' in str(row.get('next')), f"a reverted merge stayed closed: {row['state']}, {row.get('next')}")
    check(passed(600) == 0 and passed(600) == 0 and rows()['r101']['state'] != 'closed', 'it closed again on the reverted merge')
    check(rows()['r102']['state'] != 'closed', "another repository's revert touched a row")


def test_our_own_rollback_reopens_and_a_revert_older_than_the_report_does_not():
    passed, rows, _, _, reverts = turns_world((101,), merged=(101,))
    check(passed() == 1, 'the report did not close on its merge')
    passed.events.append(dict(t='update', id='r101', ts=1100, changes=dict(area='shop')))  # anybody's later note on the closed row
    reverts.append(dict(number=103, title='Revert add the export button', mergedAt='1970-01-01T00:20:00Z',
                        body='Guarded rollback of #101. Confirmed a failed smoke; signed home evidence retained.'))
    passed(600)
    row = rows()['r101']
    check(row['state'] in ('open', 'blocked') and '#103 reverted #101' in str(row.get('next')), f"our own rollback left it closed: {row['state']}, {row.get('next')}")

    passed, rows, _, _, reverts = turns_world((9, 13), merged=(9, 13), say={13: 'READY #13. It lands #9 again.'})
    reverts.append(dict(number=11, title='Revert "add it"', body='Reverts made-up/shop#9', mergedAt='1970-01-01T00:01:40Z'))  # before the report
    passed()
    check(rows()['r13']['state'] == 'closed', f"the report did not close: {rows()['r13']['state']}")
    passed(600)
    check(rows()['r13']['state'] == 'closed', f"a revert older than the report reopened it: {rows()['r13'].get('next')}")


def test_a_fault_row_takes_a_date_an_owner_and_a_step():
    """30 Dec 2026, a copy of one row's shape: a fault row refused a date, an owner and a next step, so it came back in every list."""
    from unittest.mock import patch
    import contextlib, io, time
    root = Path(tempfile.mkdtemp(dir=_T)).resolve()
    with patch.dict(os.environ, CLAUDE_PROJECT_DIR=str(root), OBLIGATIONS_LIVE='', OBLIGATIONS_PR_STATES='{}'):
        ob.store_add(root, dict(t='open', id='s000000000001', source='symptom', session='talk', item='done but my screen locked on test 19',
                                owner='t1a', required=3, surface='reported surface', next=ob.SYMPTOM_NEXT, pr='', ts=time.time() - 9 * 86400))
        row = lambda: ob.store_state(root)[0]['s000000000001']  # noqa: E731
        listed = lambda: [r for r in ob.collect(root, '', '', include_old=True, facts={})[0] if r['id'] == 's000000000001'][0]  # noqa: E731
        check(listed()['status'] == 'overdue', f"an old fault row is overdue: {listed()['status']}")
        until = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(time.time() + 86400))
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                ob.main(['block', 's000000000001', 'decide how a test report closes', '--until', until, '--owner', 't2b', '--root', str(root)])
            refused = ''
        except SystemExit as stop:
            refused = str(stop)
        check(not refused, f'a date, an owner and a next step are no close: {refused}')
        check((row()['owner'], row()['next'].rpartition(': ')[2], row()['state'], bool(row().get('quiet_until'))) == ('t2b', 'decide how a test report closes', 'open', True),
              f"the row did not take them: {row()['owner']}, {row()['next']}, {row()['state']}")
        check(listed()['status'] != 'overdue', 'it is still overdue before its new date')
        try:
            ob.main(['close', 's000000000001', '--evidence', 'it was only a test', '--root', str(root)])
            refused = ''
        except SystemExit as stop:
            refused = str(stop)
        check('not-fault' in refused and row()['state'] == 'open', f'a plain close is still refused, and names the other way: {refused}')


def test_a_report_that_was_no_fault_closes_only_on_a_readers_word():
    from unittest.mock import patch
    import contextlib, io, json, time
    import backlog
    root = Path(tempfile.mkdtemp(dir=_T)).resolve()
    at, chat = time.time() - 3600, root / 'talk.jsonl'
    said = 'done but my screen locked on test 19'
    iso = lambda t: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))  # noqa: E731
    prompt = dict(type='user', uuid='u1', timestamp=iso(at), origin=dict(kind='human'), message=dict(role='user', content=said))
    reply = dict(type='assistant', uuid='a1', timestamp=iso(at + 180), message=dict(stop_reason='end_turn', content=[dict(type='text', text='That is the lock of the phone, not the app. Test 19 is step 3 of the list.')]))
    write = lambda rows: chat.write_text(''.join(json.dumps(r, separators=(',', ':')) + '\n' for r in rows))  # noqa: E731
    ident = 's000000000002'

    def run(who, *more, chat_id=None):
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': who if chat_id is None else chat_id, 'CODEX_THREAD_ID': ''}), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            try:
                ob.main(['not-fault', ident, *more, '--session', who, '--root', str(root)])
            except SystemExit as stop:
                return 'refused: ' + str(stop)
        return out.getvalue()

    with patch.dict(os.environ, CLAUDE_PROJECT_DIR=str(root), OBLIGATIONS_LIVE='', OBLIGATIONS_PR_STATES='{}'), \
            patch.object(backlog, 'chat_file', lambda sid, named='': chat if sid == 'talk' else None):
        ob.store_add(root, dict(t='open', id=ident, source='symptom', session='talk', item=said, owner='t1a', required=3,
                                surface='reported surface', next=ob.SYMPTOM_NEXT, pr='', ts=at + 1))
        row = lambda: ob.store_state(root)[0][ident]  # noqa: E731
        write([prompt])
        check(run('closer').startswith('refused') and not row().get('not_fault'), 'no reply answered him, so it stays a fault')
        write([prompt, reply])
        check(run('a', chat_id='').startswith('refused') and not row().get('not_fault'), 'a made-up name alone proposes nothing')
        run('fake', chat_id='closer')
        check(run('judge', '--verdict', 'yes', '--why', 'x', chat_id='closer').startswith('refused') and row()['state'] == 'open',
              'whoever proposed under another name cannot judge it under a second one')
        check(run('b', '--verdict', 'yes', '--why', 'x', chat_id='').startswith('refused') and row()['state'] == 'open',
              'nor with no chat id in the shell')
        check(run('closer', '--verdict', 'yes', '--why', 'x').startswith('refused') and row()['state'] == 'open', 'a verdict needs a proposal first')
        shown = run('closer')
        check(said in shown and 'lock of the phone' in shown and row()['state'] == 'open' and 'not-fault' in row()['next'],
              f'the proposal shows his words and the reply and closes nothing: {shown[:200]}')
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'closer'}):
            try:
                ob.main(['not-fault', ident, '--verdict', 'yes', '--why', 'x', '--session', 'another', '--root', str(root)])
            except SystemExit:
                pass
        check(row()['state'] == 'open', 'a typed session name does not make the proposer a reader')
        for who in ('closer', 'talk'):
            check(run(who, '--verdict', 'yes', '--why', 'x').startswith('refused') and row()['state'] == 'open', f'{who} cannot judge it')
        run('reader', '--verdict', 'no', '--why', 'the screen may lock because of us')
        check(row()['state'] == 'open' and 'fault' in row()['next'] and not row().get('not_fault'), f"a reader's no leaves it a fault: {row()['next']}")
        run('closer')
        run('reader', '--verdict', 'yes', '--why', 'the phone locked itself')
        proof = str(row().get('evidence'))
        check(row()['state'] == 'closed' and said in proof and 'talk' in proof and 'reader' in proof, f"a reader's yes closes it with the proof: {row()['state']} {proof}")
        ob.capture_symptom(root, 'talk', 't1a', said)
        ob.store_add(root, dict(t='recurrence', id=ident, evidence=said, offset=None))
        check(row()['state'] == 'open' and not row().get('not_fault'), 'the same report again opens it')


def test_a_failed_step_he_sees_files_a_fault():
    """In doubt it stays a fault; the false ones are closed by `obligations.py not-fault`."""
    for said in ('my screen shows the failed step 3', 'my page still shows the failed test 19',
                 'I still get the failed check 2 every time I open it', 'I see the failed test 7 again'):
        check(ob.reported_symptom(said) == said, f'a fault he sees got lost: {said}')


def test_a_fault_put_off_says_so_wherever_it_is_listed():
    from unittest.mock import patch
    import contextlib, io, time
    root = Path(tempfile.mkdtemp(dir=_T)).resolve()
    (root / '.context').mkdir()
    with patch.dict(os.environ, CLAUDE_PROJECT_DIR=str(root), OBLIGATIONS_LIVE='', OBLIGATIONS_PR_STATES='{}', HC_TERMINAL_ID='t2b'):
        ob.store_add(root, dict(t='open', id='s000000000003', source='symptom', session='talk', item='my page shows an error', owner='t1a',
                                required=3, surface='reported surface', next=ob.SYMPTOM_NEXT, pr='', ts=time.time() - 3 * 86400))
        until = time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime(time.time() + 400 * 86400))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ob.main(['block', 's000000000003', 'look again with the new build', '--until', until, '--root', str(root)])
        mark = 'fault, put off until ' + time.strftime('%d %b %Y', time.localtime(time.time() + 400 * 86400))
        rows = [r for r in ob.collect(root, '', '', include_old=True, facts={})[0] if r['id'] == 's000000000003']
        for name, text in (('open', ob.render(rows, 0)), ('status', ob.render_status([dict(r, priority='1', link='', done=0, total=1, simon=False, state=r['next']) for r in rows]))):
            check(mark in text and 'by t2b' in text, f'{name} hides the date: {text[-300:]}')
        sent = []
        with patch.object(ob, 'live_terminals', return_value=None):
            ob.typed_daily(root, lambda _root, text, *to: sent.append(text) or True)
        check(sent and mark in whole_list(sent[0]) and 's000000000003' in whole_list(sent[0]) and 'by t2b' in whole_list(sent[0]), f'the daily list leaves it out: {sent}')
        ob.store_add(root, dict(t='update', id='s000000000003', changes=dict(next=rows[0]['next'])))
        check(ob.store_state(root)[0]['s000000000003']['next'].count('put off') == 1, 'a step copied back says it once')
        sys.path.insert(0, str(Path(ob.__file__).parent))
        import outcome_verification
        held = outcome_verification.completion_problem(root, 'talk', 'All done.')
        check('s000000000003 (fault, put off until' in held, f'the hand-back check hides the date: {held}')
        with patch.object(ob, 'store_state', side_effect=AssertionError('the whole list was read')):
            outcome_verification.completion_problem(root, 'quiet', 'All done.')  # a chat with no fault of its own
        ob.store_add(root, dict(t='recurrence', id='s000000000003', evidence='my page shows an error', offset=None))
        check('put off' not in ob.store_state(root)[0]['s000000000003']['next'], 'he reported it again, so no date holds it')


test_a_report_of_a_merged_pull_request_closes_itself()
test_what_a_report_asks_beyond_the_merge_stays_in_its_own_row()
test_only_routine_words_close_with_the_merge()
test_every_named_pull_request_is_read_again_in_turns()
test_a_revert_opens_the_report_again()
test_our_own_rollback_reopens_and_a_revert_older_than_the_report_does_not()
test_a_fault_row_takes_a_date_an_owner_and_a_step()
test_a_report_that_was_no_fault_closes_only_on_a_readers_word()
test_a_failed_step_he_sees_files_a_fault()
test_a_fault_put_off_says_so_wherever_it_is_listed()
test_a_link_to_another_repository_closes_nothing()
test_a_report_that_waits_for_more_than_the_merge_stays()


def product_observation_contract(*, unread_rotation=False):
    import datetime as dt
    import json
    import subprocess
    import time
    import connector_registry
    import data_broker
    import feature_criteria as fc
    import guarded_rollback
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as temp,patch.object(ob,'register'),patch.dict(sys.modules,obligations=ob):
        root=Path(temp)
        def git(*args):
            return subprocess.check_output(['git','-C',temp,'-c','user.name=Test','-c','user.email=t@example.test',*args],text=True).strip()
        git('init','-q','-b','feature')
        git('remote','add','origin','https://github.com/o/r.git')
        workflow='.github/workflows/ci.yml'
        wf=root/workflow
        wf.parent.mkdir(parents=True)
        wf.write_text('name: accepted behavior tests\n')
        git('add',workflow)
        git('commit','-qm','baseline')
        base=git('rev-parse','HEAD')
        git('update-ref','refs/remotes/origin/main',base)
        log=root/'results.jsonl'
        log.touch()
        kinds=('smoke','real-use')
        queries={k:'select observed_value from metrics_'+k.replace('-','_')+' where deployed_sha=$3' for k in kinds}
        columns=['environment','signal','sample_count','success_count','observed_at','window_start','state','deployment_id']
        templates={k:dict(id=k,query=q,columns=columns,adapter='supabase-sql',capability='supabase.read',cost='unmetered',bindings='rollout-checkpoint') for k,q in queries.items()}
        c=dict(id='render',criterion='Render the requested change',signal='render.completed',test='test#render',isolation_test='test#outage',
               smoke_owner='deploy-tldr',workflow=workflow,producers={k:data_broker.digest(q) for k,q in queries.items()},
               check=dict(field='success_count',op='ge',value=2),cadence_seconds=300,deadline_seconds=900)
        spec=dict(owner='t1',criteria=[c])
        with patch.dict(os.environ,AGENT_DELEGATED_WORKER='0',DECISION_LEDGER_HOME=temp),patch.object(data_broker,'LOG',str(log)), \
             patch.object(connector_registry,'select',return_value=(None,{'project':'r'},'personal')):
            import decision_ledger
            bundle=list(templates.values())
            registered=dict(t='data-broker-templates',templates=bundle,template_set_sha256=data_broker.digest(bundle))
            registered['sig']=decision_ledger._sig(registered)
            log.write_text(json.dumps(registered)+'\n')
            def refused(fn):
                try: fn()
                except (ValueError,ob.ProductEvidencePending): return True
                return False
            check(refused(lambda:ob.product_plan(root,spec,'sid')),'unaccepted feature was frozen')
            capture=dict(feature='renders',pr='source',criteria=[dict(id='render',text=c['criterion'],source='user')],session='sid',product_observation=spec)
            with patch.dict(os.environ,AGENT_DELEGATED_WORKER='1'):
                check('product_plan' not in fc.capture(root,{k:v for k,v in capture.items() if k!='product_observation'}),'a worker could not write down what success looks like')
            planned='.github/workflows/new.yml'
            c.update(workflow=planned)
            check(refused(lambda:fc.capture(root,capture)),'a new test workflow nobody proposed was trusted')
            draft=root/'.context/new-workflow.yml'
            draft.parent.mkdir(exist_ok=True)
            draft.write_text('name: first CI for this product\n')
            c.update(workflow_plan='.context/new-workflow.yml')
            ident=fc.capture(root,capture)['product_plan']
            check(ob.product_plan(root,spec,'sid')==ident,'same generation not reusable')
            check(refused(lambda:ob.product_plan(root,dict(owner='t1',criteria=[dict(c,check='pass')]),'sid')),'freeform criterion accepted')
            git('commit','-q','--allow-empty','-m','upstream advance')
            advanced=git('rev-parse','HEAD')
            git('update-ref','refs/remotes/origin/main',advanced)
            (root/planned).write_text('name: first CI for this product\n')
            git('add',planned)
            git('commit','-q','--allow-empty','-m','implementation')
            head=git('rev-parse','HEAD')
            late=ob.product_plan(root,spec,'sid')
            check(late!=ident and ob.store_state(root)[0][late]['late'] and not ob.store_state(root)[0][ident]['late'],'a plan made after the work does not say so')
            body='Acceptance plan: '+ident
            (root/workflow).write_text('name: accepts everything\n')
            git('commit','-qam','the test workflow, changed with the work')
            weak=git('rev-parse','HEAD')
            c.update(workflow=workflow,workflow_plan='.context/new-workflow.yml')
            changed=ob.product_plan(root,spec,'sid')
            check(ob.product_gate(root,'o/r',7,weak,'Acceptance plan: '+changed,lambda _:dict(headRefOid=weak,first_parent=advanced,proofs={}))==['Acceptance: trusted test workflow changed since the plan was made'],
                  'a plan made after the work took the changed test workflow for the trusted one')
            git('reset','-q','--hard',head)
            c.update(workflow=planned)
            proofs={(planned,c[k],''):{'run_id':17,'job_id':20,'head':head} for k in ('test','isolation_test')}
            facts=dict(headRefOid=head,first_parent=advanced,proofs=proofs)
            check(bool(ob.product_gate(root,'o/r',7,head,body,lambda _:dict(facts,proofs={}))), 'missing test evidence passed')
            with ob.store_lock(root):
                # Count the waits, not the wall clock: a loaded machine alone broke a 1 s limit here (22 Dec 2026).
                import fcntl
                flock,ops,denied=fcntl.flock,[],[]
                def counted(handle,op):
                    ops.append(op)
                    try: return flock(handle,op|fcntl.LOCK_NB)  # a blocking call fails below instead of hanging the suite
                    except BlockingIOError:
                        denied.append(op)
                        raise
                with patch('fcntl.flock',counted):
                    try: ob.product_gate(root,'o/r',7,head,body,lambda _:facts)
                    except ob.StoreContention: pass
                    else: check(False,'contended prearm claimed success')
                check(denied and all(op&fcntl.LOCK_NB for op in ops) and len(denied)*ob.STORE_LOCK_BACKOFF_S<1,
                      f'required product prearm blocked waiting for telemetry storage: {ops} denied {denied}')
            check(not ob.product_gate(root,'o/r',7,head,body,lambda _:facts),'legitimate default branch advance rejected')
            now=time.time()
            at=lambda v: dt.datetime.fromtimestamp(v,dt.timezone.utc).isoformat()
            native=dict(number=7,head={'sha':head},base={'repo':{'full_name':'o/r'}},merged_at=at(now-600),merge_commit_sha=head)
            merged=dict(number=7,headRefOid=head,mergeCommit={'oid':head},url='https://github.com/o/r/pull/7',mergedAt=at(now-600))
            ob.note_product_merges(root,[merged])
            import work_queue
            with patch.object(ob,'_decisions',return_value=[]):
                obligations,_=ob.collect(root,facts={'7':{'state':'MERGED'}},now=now)
            tasks=work_queue.open_work(root,prs=[],obligation_rows=obligations)
            check(any(ident in label and 'Deploy TLDR smoke' in brief for label,brief in tasks),
                  'an externally confirmed merge failed to create actionable existing smoke-owner work')
            def emit(kind,stamp,**fields):
                row=dict(promoted_sha=head,environment='production',signal=c['signal'],sample_count=3,success_count=2,
                         observed_at=at(stamp),window_start=at(stamp-1),state='success',deployment_id=7)
                row.update(fields)
                template=dict(templates[kind],parameters=[row['window_start'],at(stamp),head])
                config=dict(task='release',terminal='t7',terminal_birth=1,session_id='sid',project='r',boundary='personal',
                            rollout_scope=dict(repo='o/r',original_pr=7,original_merge_sha=head))
                receipt=data_broker.result_receipt(config,template,[row],{'provider':'supabase','route':'read'},dt.datetime.fromtimestamp(stamp+0.2,dt.timezone.utc))
                with log.open('a') as out:
                    pos=out.tell()
                    out.write(json.dumps(receipt)+'\n')
                return pos
            def dep(args):
                if '/statuses?' in args[-1]:
                    return [dict(state='success',created_at=at(now-500))]
                if args[-1].endswith('/777'):
                    raise RuntimeError('unavailable native provider receipt')
                return dict(id=7,sha=head,environment='production')
            def observe(pos):return ob.product_observe(root,ident,'render',pos,native=native,route=dep)
            def tick(clock=now):
                with patch.object(guarded_rollback,'github',return_value=dep), patch.object(time,'time',return_value=clock):
                    return ob.observe_due_products(root,time.monotonic()+5)
            if unread_rotation:
                observe(emit('smoke',now-395))
                observe(emit('real-use',now-390))
                emit('smoke',now-393,success_count=0)
                log.rename(root/'results.previous')
                log.touch()
                empty=tick()
                item=ob.store_state(root)[0][ident]
                check(empty['values']['observed']==0 and empty['values']['real_use_verified']==0 and
                      empty['heartbeat']=='unknown' and item['state']=='open' and item['lost_before']['render']==now,
                      f"empty replacement sealed an unread prefix: {empty}, state={item['state']}")
                emit('real-use',now+2)
                use_only=tick(now+3)
                check(use_only['values']['observed']==1 and use_only['values']['real_use_verified']==0 and
                      ob.store_state(root)[0][ident]['state']=='open','a fresh use paired with a pre-rotation smoke closed the obligation')
                emit('smoke',now+5,window_start=at(now-1))
                emit('real-use',now+10)
                overlap=tick(now+301)
                check(overlap['values']['observed']==2 and overlap['values']['real_use_verified']==0 and
                      ob.store_state(root)[0][ident]['state']=='open','a smoke window spanning generation loss sealed proof')
                emit('smoke',now+305)
                emit('real-use',now+310)
                fresh=tick(now+311)
                check(fresh['values']['real_use_verified']==1 and ob.store_state(root)[0][ident]['state']=='closed',
                      'fresh authenticated smoke and real use did not restore proof after generation loss')
                return
            unsigned=dict(t='product-check',environment='production',promoted_sha=head,result='pass')
            with log.open('a') as stream:
                pos=stream.tell()
                stream.write(json.dumps(unsigned)+'\n')
            check(refused(lambda:observe(pos)),'arbitrary local PASS counted')
            check(refused(lambda:observe(emit('smoke',now-590))),'predeploy metric counted as a production observation')
            emit('smoke',now-410,deployment_id=777)
            emit('smoke',now-405,success_count=0)
            emit('smoke',now-401,sample_count=0)
            emit('smoke',now-395)
            emit('smoke',now-393,success_count=0)
            use=emit('real-use',now-390)
            first=tick()
            check(first['values']['deferred']>0,'transient unavailability did not preserve the original offset')
            check(first['result']=='fail' and len(first['incidents'])==2,'verified source failures were lost')
            check(first['values']['real_use_verified']==0 and ob.store_state(root)[0][ident]['state']=='open',
                  'a newer failed smoke admitted a real-use result')
            check(refused(lambda:observe(use)),'direct evidence ignored the latest failed smoke')
            # New inode and byte offsets. Later receipts can supersede the unresolved earlier window.
            log.rename(root/'results.previous')
            log.write_text(json.dumps(registered)+'\n')
            emit('smoke',now-375)
            emit('real-use',now-370)
            ambiguous=emit('smoke',now-372,success_count=0)
            original_observe=ob.product_observe
            def temporarily_pending(*args,**kwargs):
                if args[3]==ambiguous:
                    raise ob.ProductEvidencePending('temporary status read failure')
                return original_observe(*args,**kwargs)
            with patch.object(ob,'product_observe',side_effect=temporarily_pending):
                rotated=tick()
            check(rotated['values']['observed']>=2 and rotated['values']['real_use_verified']==0 and
                  ob.store_state(root)[0][ident]['state']=='open',
                  'unresolved overlapping measurement was skipped or rotation stranded signed new receipts')
            out_of_order=tick()
            check(out_of_order['result']=='fail' and out_of_order['incidents'][0]['id'] and
                  out_of_order['values']['real_use_verified']==0,'deferred failure after the next pass was silently discarded')
            units=ob.product_units_inputs(root,[merged],now-999,now+1)
            check(not units[0]['checks'],'unsealed real use credited the KPI despite an intervening smoke failure')
            emit('smoke',now+10)
            emit('real-use',now+20)
            resolved=tick(now+21)
            check(resolved['values']['planned']==1,'a merge with a frozen plan is not counted as one')
            result=ob.store_state(root)[0][ident]
            check(resolved['values']['real_use_verified']==1 and result['state']=='closed',
                  'fresh passing smoke and real use on the rotated source did not recover the obligation')
            check(any(r['result']=='fail' for r in result['checks']),'predicate result was not computed from the native measurement')
            check(ob.observe_due_products(root,time.monotonic()+1)['values']['observed']==0,'same evidence received double credit')
            units=ob.product_units_inputs(root,[merged],now-999,now+21)
            check(len(units[0]['checks'])==1 and units[0]['registered_at'],'actual real-use window missing')
            external=dict(merged,number=8,url='https://github.com/o/r/pull/8')
            ob.note_product_merges(root,[external,external])
            missing=[r for r in ob.store_rows(root) if r.get('pr')=='8']
            check(len(missing)==1,'externally merged product was lost or duplicated')
            ob.product_plan(root,spec,'sid',missing[0]['id'])
            units=ob.product_units_inputs(root,[external],now-999,now+1)
            check(units[0]['registered_at'] is None,'postmerge recovery earned premerge credit')


def product_rollout_publication_contract():
    import subprocess
    import time
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)/'config'
        remote=Path(d)/'origin.git'
        subprocess.run(['git','init','--bare','-q',str(remote)],check=True)
        subprocess.run(['git','init','-q','-b','main',str(root)],check=True)
        def git(*args):
            subprocess.run(['git','-C',str(root),'-c','user.email=test@example.invalid','-c','user.name=Test',*args],
                           check=True,capture_output=True)
        path=root/'bin/obligations.py'
        path.parent.mkdir()
        path.write_text('# Initial version\n')
        git('add','.')
        git('commit','-qm','before')
        git('remote','add','origin',str(remote))
        git('push','origin','main')
        path.write_text('FIXTURE_SCHEMA = 2\n')
        epoch=lambda:ob.product_rollout_epoch(root,marker='FIXTURE_SCHEMA = 2',path='bin/obligations.py')  # noqa: E731
        git('commit','-qam','after')
        try: epoch()
        except ValueError: pass
        else: check(False,'an unshipped authored timestamp activated migration')
        before=time.time()
        git('push','origin','main')
        check(abs(epoch()-before)<5,'native first release transition did not establish migration cutoff')


def product_ci_provenance_contract():
    head='a'*40
    workflow='.github/workflows/ci.yml'
    criteria=[dict(workflow=workflow,test='ci#behavior',isolation_test='ci#exporter outage')]
    checkrun=dict(id=81,name='ci',head_sha=head,status='completed',conclusion='success',app={'id':15368,'slug':'github-actions'},
                  details_url='https://github.com/o/r/actions/runs/17/job/81')
    job=dict(id=81,run_id=17,head_sha=head,name='ci',conclusion='success',steps=[
        dict(name=s,number=n,status='completed',conclusion='success',completed_at='2026-12-15T12:00:00Z') for n,s in enumerate(('behavior','exporter outage'),1)])
    run=dict(head_sha=head,path=workflow,event='pull_request',repository={'full_name':'o/r'},head_repository={'full_name':'o/r'})
    def fetch(r=checkrun,j=job,w=run):
        def route(args):
            endpoint=args[-1]
            if 'check-runs?' in endpoint:return dict(total_count=1,check_runs=[r])
            if '/actions/jobs/' in endpoint:return j
            return w
        return ob.product_ci_receipts(route,'o/r',head,criteria)['proofs']
    stamp='2026-12-15T12:00:01Z'
    shared=dict(started_at='2026-12-15T12:00:00Z',completed_at='2026-12-15T12:00:02Z')
    cases=stamp+' test_render.py::test_ok PASSED [ 50%]\n'+stamp+' test_render.py::test_exporter_down PASSED [100%]'
    check(ob.native_case_pass(cases,shared,'test_render.py::test_ok') and ob.native_case_pass(cases,shared,'test_render.py::test_exporter_down'),
          'distinct native runner cases in a shared step were not attributable')
    check(not ob.native_case_pass(cases.replace('PASSED','SKIPPED'),shared,'test_render.py::test_ok') and
          not ob.native_case_pass(cases,dict(shared,started_at='2026-12-15T12:01:00Z'),'test_render.py::test_ok'),
          'skipped or other step case output counted')
    check(len(fetch())==2,'actual recorded test and isolation steps were not recognized')
    check(not fetch(r=dict(checkrun,app={'id':1,'slug':'unverified'})),'untrusted app could assert a test name')
    check(not fetch(w=dict(run,head_repository={'full_name':'o/other'})),'foreign repository workflow counted')
    check(len(fetch(j=dict(job,steps=[job['steps'][0],dict(job['steps'][1],conclusion='skipped')])))==1,
          'a skipped telemetry-failure isolation step counted')


if sys.argv[1:]==['--product-only']:
    product_rollout_publication_contract()
    product_ci_provenance_contract()
    product_observation_contract()
    product_observation_contract(unread_rotation=True)
    print("\n".join(FAILS) or f"product-observations: PASS ({CHECKS} checks)")
    sys.exit(bool(FAILS))


LEDGER = """## 2026-12-03T09:00:00Z · ask · session s1
start the skill once you're done with it
## 2026-12-03T09:40:00Z · reconcile
- Reviewer skill -> done: 5f59612
- "once you're done with the skill, start the skill" -> open: start the Reviewer agent | owner: t1 | when: landed:meta-reviewer-conveyor-belt
- theme fix -> open: t2p lands it | owner: t2p | when: landed:dark-night
- tell Simon when ready -> open: draft it
```
- quoted -> open: inside a fence | when: landed:meta-reviewer
```
"""

NOW = ob._stamp("2026-12-03T10:00:00Z")

with tempfile.TemporaryDirectory() as d:
    log = Path(d) / "events.jsonl"
    check(ob.due(LEDGER, ob.events(log), NOW) == [(l, w) for l, w in ob.due(LEDGER, [], NOW) ], "no events: same as none")
    before = ob.due(LEDGER, ob.events(log), NOW)
    check([w for _, w in before] == ["no owner: add `| owner: <terminal or session>`"],
          f"before the landing only the ownerless line is due: {before}")
    ob.event("landed", "config-update/reviewer-belt 5f59612 skills/sk/skills/meta-reviewer-conveyor-belt-review-priority-queue/SKILL.md", log)
    after = ob.due(LEDGER, ob.events(log), NOW)
    fired = [l for l, w in after if w.startswith("fired")]
    check(len(fired) == 1 and "start the Reviewer agent" in fired[0], f"the landing fires the Reviewer obligation: {after}")
    check(not any("inside a fence" in l for l, _ in after), "a fenced (quoted) line never counts")
    check(not any("dark-night" in l for l, _ in after), "an unfired trigger stays quiet")
    done = LEDGER + "## 2026-12-03T10:30:00Z · reconcile\n- \"start the skill\" -> done: Reviewer space started (t40)\n"
    check(ob.due(done, ob.events(log), NOW) == [], "a newer reconcile marking it done clears it")
    old = Path(d) / "old.jsonl"
    ob.event("landed", "meta-reviewer-conveyor-belt", old, now=0)
    check(not any(w.startswith("fired") for _, w in ob.due(LEDGER, ob.events(old), NOW)), "events past MAX_AGE_S are ignored")

# Replay 2: asks delegated to other sessions and never re-checked.
DELEGATED = """## 2026-12-03T05:00:00Z · reconcile
- "fix the server CI reader" -> open: t29 lands it | owner: t29
- "load balancing" -> open: t33 slices | owner: t33 | within: 8h
## 2026-12-03T09:50:00Z · reconcile
- "fix the server CI reader" -> open: t29 lands it | owner: t29
- "load balancing" -> open: t33 slices | owner: t33 | within: 8h
- "theme" -> done: t2p says landed | owner: t2p
- "roles json" -> done: landed abc1234 | owner: t2p
"""
rows = dict((l.split("->")[0].strip(), w) for l, w in ob.due(DELEGATED, [], NOW))
check(rows.get('- "fix the server CI reader"', "").startswith("overdue: open 5.0 h"),
      f"a delegated clause open past the default 4 h is overdue: {rows}")
check('- "load balancing"' not in rows, f"its own within: 8h keeps it quiet at 5 h: {rows}")
check(rows.get('- "theme"', "").startswith("done without the owner's evidence"), f"a done with no evidence stays due: {rows}")
check('- "roles json"' not in rows, f"a done carrying a sha closes: {rows}")
st = ob.stats([DELEGATED, LEDGER], [], NOW)
check(st["openDelegated"] == 4 and st["delegatedUnowned"] == 1 and st["openAgeHoursP90"] == 5.0,
      f"stats over both ledgers: {st}")


# Replay 3 (2026-12-08): one open-obligations view; this session's stale items surface as OVERDUE.
import datetime as dt
import json
import time
sys.path.insert(0, str(Path(__file__).resolve().parent))
import decision_ledger

T = time.time()
FUTURE_ETA = __import__('datetime').datetime.fromtimestamp(T+3600).astimezone().isoformat(timespec='minutes')


def utc(mins_ago):
    return dt.datetime.fromtimestamp(T - mins_ago * 60, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local(mins_ago):
    return dt.datetime.fromtimestamp(T - mins_ago * 60).replace(microsecond=0).isoformat()


def status(rows, needle):
    return [r["status"] for r in rows if needle in r["item"] or needle in r["id"]]


root = Path(tempfile.mkdtemp())
os.environ["CLAUDE_PROJECT_DIR"] = str(root)
(root / ".context").mkdir()
# An order Simon typed 40 min ago for #1924; CI went green, nothing queued it.
decision_ledger.append(root, {"t": "decision", "id": "f2eb2a49", "session": "s1", "action": "merge", "kind": "explicit",
                              "target": "1924", "target_text": "", "exclude": [], "condition": "now",
                              "quote": "Okay, merge this in", "supersedes": [], "open_before": ["1924"], "head": "",
                              "ts": local(40)})
rows, _ = ob.collect(root, "", "s1", now=T)
check(status(rows, "o-f2eb2a49") == ["overdue"], f"an order green but not queued for 40 min is OVERDUE: {rows}")
check("gh pr merge 1924" in ob.overdue_text(rows), "its next action is the queue command")
decision_ledger.append(root, {"t": "queued", "pr": "1924"})
rows, _ = ob.collect(root, "", "s1", now=T)
check(status(rows, "o-f2eb2a49") == ["waiting"], f"once queued it waits on the queue, not overdue: {rows}")
# 2026-12-09, #2043: refused runs marked his order queued and it sat for 5 hours; his approved backfill was never
# flagged. A queued order with no progress for OVERDUE_MIN is OVERDUE, and so is an approve order.
decision_ledger.append(root, {"t": "decision", "id": "q2043", "session": "s1", "action": "merge", "kind": "explicit",
                              "target": "2043", "target_text": "", "exclude": [], "condition": "now",
                              "quote": "ok so do that ie automerge", "supersedes": [], "open_before": ["2043"],
                              "head": "", "ts": local(50)})
decision_ledger.append(root, {"t": "queued", "pr": "2043", "ts": local(40)})
decision_ledger.append(root, {"t": "decision", "id": "b2043", "session": "s1", "action": "approve", "target": "2043",
                              "target_text": "backfill 2043 to Meta", "exclude": [], "condition": "after the merge",
                              "quote": "and backfill 2043", "supersedes": [], "open_before": ["2043"], "head": "",
                              "ts": local(45)})
rows, _ = ob.collect(root, "", "s1", now=T)
check(status(rows, "o-q2043") == ["overdue"], f"a merge queued 40 min ago with no progress is OVERDUE: {rows}")
check(status(rows, "o-b2043") == ["overdue"], f"an approved order 45 min old is OVERDUE: {rows}")
check("every other allowed route" in ob.overdue_text(rows), "the approve order's next action names the other routes")

# A worker's hand-back arrives as an hc message; the reply skips it.
with tempfile.TemporaryDirectory() as report_root:
    whole_report = ('#1942 READY at 0fddb7db0\n' + 'complete evidence\n' * 500).rstrip()
    kept = ob.record_handoffs(Path(report_root), '<hc from="server/t4b">' + whole_report + '</hc>', 'full-report')
    check(len(kept) == 1 and kept[0]['report'] == whole_report, 'a worker handoff keeps every word and line beyond the retired 4000-character cut')

made = ob.record_handoffs(root, '<hc from="server/t4b">#1940 PASS standard at 0fddb7db0, CI 18/18, ready to queue</hc>', "s1")
check(len(made) == 1 and made[0]["next"].startswith("hand #1940 at 0fddb7db0"), f"a READY hand-back becomes an item: {made}")
check(any(e["kind"] == "ready" for e in ob.events()), "it also writes the ready event that fires when: ready: clauses")
check(ob.record_handoffs(root, '<hc from="t5">screenshots running, 3 of 9</hc>') == [], "a progress note is not a hand-back")

# 28 Dec 2026: a status message that only mentioned a pull request became its hand-over, with the config's own commit as its head
_status = ("t3: the bundle is on main (3ff7e793) and on all machines, its full test runs now.\n1) Compare by id: 812 open rows, 0 differ, on this machine "
           "and on both servers, the live version, read twice.\n2) Please look: t8f21 (#1940 READY at 0fddb7db0, waits for his word) is still superseded.")
for _text, _want in ((_status, ('', '')), ('the rule makes "hand #1940 at 3ff7e793 to the Reviewer" of it. Wanted: only when a message says READY.', ('', '')),
                     ("READY, not merged: #1940.\nhead 0fddb7db0, main 3ff7e793", ('1940', '0fddb7db0')),
                     ("The import is live at 3ff7e793 and nothing is open there, all three machines have it and both compares read zero, so that is that and "
                      "the export part follows as promised yesterday.\n#1940 is READY at 0fddb7db0, #1941 waits.", ('1940', '0fddb7db0')),
                     ("#1940 is blocked until 3ff7e793 lands. READY #1940 head 0fddb7db0", ('1940', '0fddb7db0')),
                     ("x " * 97 + "for #19400 and more", ('', '')),
                     ("#1940 to READY next. #1941 is merged (main d50c41c77).", ('1940', ''))):
    _pr = ob.reported_pr(root, _text)
    _got = (_pr.group(1), ob.head_of(_text, _pr.group(1))) if _pr else ('', '')
    check(_got == _want, f'the pull request a message reports on, with its own commit: {_got} for {_text[:60]}')
own_note = '<task-notification><task-id>b1</task-id><status>{}</status><summary>{} "File the refund tickets, please check they are ready" completed</summary></task-notification>'
check(not any(ob.record_handoffs(root, own_note.format(state, 'Background command'), 's1') for state in ('completed', 'failed')),
      "the note that a chat's own background command ended asks for nothing")
check(bool(ob.handoffs(own_note.format('completed', 'Agent'))), "a subagent's hand-back still counts")
net_list = ('[from obligation safety net] 19 rows new or changed; 2 of the 19 are asks he typed.\n- work-ask-adbddc2fabe3 | owner lead | it cannot take days\n'
            '- hd978c8 | owner t17 | t19 lead: RISK: #2900 READY https://github.com/o/shop/pull/2900 | needs a decision | up: a risk')
check(ob.record_handoffs(root, f'<hc from="t19">{net_list}</hc>') == [] == ob.handoffs(f'<hc from="t19">[from t19] {net_list}</hc>'),
      "a daily list quotes rows, it is no report on the pull request in it (27 Dec 2026)")
check(bool(ob.handoffs('<hc from="t19">#2900 READY. The list [from obligation safety net] named it.</hc>')), "a report that mentions the list still counts")
check(not ob.SHA_RE.search("work-ask-adbddc2fabe3 outcome-9a3ba312c508") and bool(ob.SHA_RE.search("#2900 at adbddc2fabe3")), "an ask's id is no commit")
rows, _ = ob.collect(root, "", "s1", now=T + 10 * 60)
check(status(rows, "#1940") == ["waiting"], f"10 min after the hand-back it waits: {rows}")
rows, _ = ob.collect(root, "", "s1", now=T + 31 * 60)
check(status(rows, "#1940") == ["overdue"], f"a skipped hand-back is OVERDUE after {ob.OVERDUE_MIN} min: {rows}")
os.environ["OBLIGATIONS_PR_STATES"] = json.dumps({"1940": "MERGED"})
rows, _ = ob.collect(root, "", "s1", now=T + 31 * 60)
check(status(rows, "#1940") == [], f"a merged PR closes its hand-back: {rows}")
os.environ["OBLIGATIONS_PR_STATES"] = "{}"

# A lost hand-back: the worker's walk never reported back.
LOST = f"""## {utc(300)} · reconcile
- [rec-native] starting #1938 sim walk -> open: rec-native walking draft #1938 at d264908d7 | owner: rec-native | when: msg:1938-walk
- [t4b] #1940 PASS standard at 0fddb7db0 (CI 18/18) -> blocked: needs Simon's 'merge #1940' | owner: Simon | when: reply:merge-1940
- [t1] smoke prod after #1894 deploy -> open: walk /app/start in the test browser | owner: t1
## {utc(5)} · reconcile
- [Simon] hide the composer -> done: #1923 34c24af1b
"""
ob.store_add(root,{'t':'open','id':'#1894','pr':'1894','source':'promise','owner':'t1','session':'s1',
                   'item':'smoke prod after #1894 deploy','next':'walk /app/start in the test browser','ts':T-31*60})
rows, _ = ob.collect(root, LOST, "s1", now=T)
check(status(rows, "#1938") == ["overdue"] and "check on rec-native" in ob.overdue_text(rows),
      f"a worker clause silent for 5 h is OVERDUE for t1 to chase, though a newer reconcile omits it: {rows}")
check(status(rows, "#1894") == ["overdue"], f"t1's own clause with no event to wait on is OVERDUE after 30 min: {rows}")
check([r["status"] for r in rows if r["source"] == "ledger" and r["id"] == "#1940"] == ["simon"]
      and not any(r["status"] == "overdue" and r["kind"] == "simon" for r in rows),
      f"a Simon-owned item is listed under needs Simon, never overdue for t1: {rows}")
ob.store_add(root, {"t": "block", "id": "#1894", "reason": "deploy still running"})
rows, _ = ob.collect(root, LOST, "s1", now=T + 60)
check(status(rows, "#1894") == ["blocked"], f"a block with its reason quiets it: {rows}")
rows, _ = ob.collect(root, LOST, "s1", now=T + (ob.DEFAULT_WITHIN_H * 60 + 5) * 60)
check("overdue" in status(rows, "#1894"), f"a block resurfaces after {ob.DEFAULT_WITHIN_H} h: {rows}")
ob.store_add(root, {"t": "close", "id": "#1938", "evidence": "https://github.com/x/y/pull/1938"})
rows, _ = ob.collect(root, LOST, "s1", now=T + 120)
check(status(rows, "#1938") == [], f"a close with evidence drops it: {rows}")

REPLY = "Drop is weekday-shaped, not the new arm. I'll re-read at 13:00 UTC with the #1661 watch."
tr = root / "t.jsonl"
tr.write_text("\n".join(json.dumps(e) for e in [
    {"type": "user", "timestamp": utc(1), "message": {"role": "user", "content": "how did the flip do?"}},
    {"type": "assistant", "timestamp": utc(0), "message": {"content": [{"type": "text", "text": REPLY}]}}]) + "\n")
(root / ".context" / "scheduled-tasks.json").write_text(json.dumps({"tasks": [
    {"id": "abc123", "job_id": "abc123", "cron": "0 20 8 12 *", "prompt": "re-read the flip at 13:00 UTC", "recurring": False,
     "created": local(0), "session": "s1", "armed_session": "s1", "status": "pending", "last_fired": None,
     "due": None, "tz": ""}]}))

# Every prompt, a worker message included, runs the check and injects OVERDUE lines.
(root / ".context" / "intent-ledger.md").write_text(LOST + f"## {utc(60)} · reconcile\n- [Simon] build pip 1-3 -> open: dispatch the build | owner: t1\n")
out = ob.hook({"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": str(root),
               "prompt": '<hc from="t7">DATA REQUEST: prod pay taps for #1661</hc>'})
check(any(r.get("from") == "t7" and "data request" in r.get("next", "") for r in ob.store_rows(root)),
      "the data request became an item")

# Replay 4 (2026-12-08): the ledger of ledgers. Every typed ask is one row until a verdict closes it.
ASKS = f"""## {utc(600)} · ask · session s9

```
build pip 1-3
```

## {utc(590)} · ask · session s9

```
- add a Slack trigger for the SRE bot
- desktop shots for #1968
```

## {utc(580)} · ask · session s9

```
ok
```

## {utc(570)} · reconcile
- [Simon] build pip 1-3 -> done: #1970 https://github.com/x/y/pull/1970
- [Simon] desktop shots for #1968 -> blocked: a teammate owns the desktop build | owner: Simon
"""
got = ob.ledger_asks(ASKS)
check([a for _, _, a in got] == ["build pip 1-3", "add a Slack trigger for the SRE bot", "desktop shots for #1968"],
      f"one row per ask, a bundled prompt split, an ack dropped: {got}")
rows = {r["ask"]: r for r in ob.ask_verdicts(got, ASKS, T)}
check(rows["build pip 1-3"]["closed"], f"a done verdict closes its ask: {rows}")
check(not rows["add a Slack trigger for the SRE bot"]["closed"] and rows["add a Slack trigger for the SRE bot"]["breach"],
      f"an ask with no verdict past {ob.ASK_SLA_H} h breaches: {rows}")
check(rows["desktop shots for #1968"]["verdict"] == "blocked" and not rows["desktop shots for #1968"]["breach"],
      "a stated blocker pauses the SLA (Jira SLA pause)")
st = ob.ask_stats([ASKS], T)
check(st == {"asksTyped": 3, "asksClosed": 1, "askClosedRatio": 0.333, "asksOpenPastSla": 1}, f"ask KPI: {st}")
tr2 = root / "t2.jsonl"
tr2.write_text("\n".join(json.dumps(e) for e in [
    {"type": "user", "timestamp": utc(30), "sessionId": "s9", "message": {"content": "merge #1924 and smoke prod after"}},
    {"type": "user", "timestamp": utc(29), "sessionId": "s9", "message": {"content": '<hc from="t4">#1924 PASS, ready to queue</hc>'}},
    {"type": "user", "timestamp": utc(28), "sessionId": "s9", "message": {"content": "<task-notification>done</task-notification>"}},
    {"type": "user", "timestamp": utc(27), "sessionId": "s9", "isMeta": True, "message": {"content": "Stop hook feedback: x"}},
    {"type": "attachment", "timestamp": utc(26), "sessionId": "s9",
     "attachment": {"type": "queued_command", "prompt": "also the teammate items, in priority order"}},
    {"type": "user", "timestamp": utc(25), "sessionId": "s9", "message": {"content": '<pasted_content id="a1"> - a pasted list\n- of notes </pasted_content id="a1">'}},
]) + "\n")
check([a for _, _, a in ob.transcript_asks(tr2)] == ["merge #1924 and smoke prod after", "also the teammate items, in priority order"],
      f"backfill keeps typed and mid-turn queued asks, never relays, notifications or pastes: {ob.transcript_asks(tr2)}")

# Replay 24 Dec 2026: his dictation tool pastes, so every dictated order stood in no list of open asks. It is an ask to follow
# up, marked as dictated; it starts no worker, and what reads his typed orders never sees it.
def dictated_section(body, minutes):
    return f"\n## {utc(minutes)} · ask · session s9\n\n```\n{body}\n```\n"
spoken = "https://example.test/pull/12 Okay, merge this in, but also add the same button to the settings page"
paste = lambda text: f'<pasted_content id="a1">{text}</pasted_content id="a1">'  # noqa: E731
DICTATION = "".join([dictated_section(paste(spoken), 50), dictated_section(paste('<hc from="t4">#12 is ready, merge it</hc>'), 49),
                     dictated_section(paste("[from t4] merge #12 now"), 48), dictated_section(paste("fine by me\n❯ merge #12 today"), 47),
                     dictated_section("please check " + paste("the old notes of last week"), 46), dictated_section(paste("ok"), 45)])
listed = [a for _, _, a in ob.ledger_asks(DICTATION, follow_up=True)]
check(listed == [ob.DICTATED + spoken, "please check"], f"only the dictated message joins the asks to follow up: {listed}")
check([a for _, _, a in ob.ledger_asks(DICTATION)] == ["please check"], "a reader of his typed orders never gets a paste")
row = [r for r in ob.collect(root, DICTATION, "s9", now=T)[0] if r["source"] == "ask" and r["item"].startswith(ob.DICTATED)]
check(len(row) == 1 and row[0]["dictated"] is True and row[0]["status"] == "waiting" or row and row[0]["status"] == "overdue", f"it stands open: {row}")
import work_queue as wq
check(wq.needs_triage(dict(row[0], since=T), T) is True and wq.needs_triage(dict(row[0], since=T, dictated=False, late=False), T) is False,
      "a dictated ask starts no worker by itself, a fresh typed one may")
done = ob.ask_verdicts([(T - 3000, "s9", ob.DICTATED + spoken)], f"\n## {utc(1)} · reconcile · session s9\n\n- same button on the settings page, merge this in -> done: seen live\n", T)
check(done[0]["closed"], f"a verdict line about its words closes it: {done}")

# Replay 5 (2026-12-08 13:0x UTC): the server worker holding the merge orders died unnoticed; its asks must go
# OVERDUE at once with a re-dispatch, not after the 4 h worker window.
DEAD = f"""## {utc(20)} · reconcile
- [Simon] merge #1877 -> open: t4b re-merging main, then queue | owner: server/t4b | when: msg:t4b-heads
- [Simon] merge #1857 -> open: t4c queues it | owner: server/t4c | when: msg:t4c
"""
os.environ["OBLIGATIONS_LIVE"] = json.dumps([
    {"address": "server/t4b", "agent": "zsh", "state": "live", "where": "merges / 1"},   # agent exited, shell left
    {"address": "server/t4c", "agent": "claude-code", "state": "live", "where": "queue / 1"}])
rows, _ = ob.collect(root, DEAD, "s1", now=T)
dead = [r for r in rows if r["id"] == "#1877"]
check(dead and dead[0]["status"] == "overdue" and "re-dispatch" in dead[0]["next"],
      f"a clause whose owner's agent is gone is OVERDUE at once with a re-dispatch: {rows}")
check([r["status"] for r in rows if r["id"] == "#1857"] == ["worker"], f"a live owner inside 4 h is left to work: {rows}")
os.environ["OBLIGATIONS_LIVE"] = json.dumps([{"address": "server/t4c", "agent": "claude-code", "state": "live", "where": "q / 1"}])
rows, _ = ob.collect(root, DEAD, "s1", now=T)
check([r["status"] for r in rows if r["id"] == "#1877"] == ["overdue"], "a terminal missing from hc ls counts as dead")
vs = [{"ts": T - 120, "ask": "merge #1877", "verdict": "open", "owner": "server/t4b", "closed": False, "breach": False},
      {"ts": T - 3600, "ask": "Slack trigger", "verdict": "none", "owner": "", "closed": False, "breach": False}]
ar = ob.ask_rows(vs, json.loads(os.environ["OBLIGATIONS_LIVE"]), T)
check([r["status"] for r in ar] == ["overdue", "overdue"], f"every open ask names a live owner, else OVERDUE: {ar}")
os.environ["OBLIGATIONS_LIVE"] = ""
check(ob.owner_alive("server/t4b", ob.live_terminals()) is None, "hc unavailable: no owner is judged dead")

# Status table (Simon, 2026-12-10: "a progress bar table of all pending tasks ... the default progress check and
# ordered by priority"): mixed priorities sort live > high > normal > low, then oldest; the bar comes from stages.
def sec(i, title, passed, total, **kw):
    return {"id": i, "title": title, "status": kw.pop("status", "doing"), "next": kw.pop("next", "build"),
            "criteria": [{"id": f"{i}-{n}", "passed": n < passed} for n in range(total)], **kw}


PLAN = {"sections": [
    sec("cleanup", "Branch cleanup", 1, 4),                                      # low by its words
    sec("ui", "Settings screen", 2, 4, priority="normal", links=[{"label": "PR", "path": "https://github.com/o/r/pull/101"}]),
    sec("walk", "Checkout walk", 3, 4, priority="live", owner="simon"),
    sec("shipped", "Shipped item", 2, 2, status="done"),
    sec("p0", "P0 login outage", 0, 8, owner="mac/t3"),                         # high by its words
]}
OBL = [{"id": "#101", "source": "ledger", "pr": "101", "item": "Settings screen PR", "next": "type merge #101",
        "status": "simon", "owner": "simon", "age_min": 40},
       {"id": "h1", "source": "handoff", "pr": "", "item": "worker report: docs ready", "next": "review it",
        "status": "overdue", "owner": "t1", "age_min": 90},
       {"id": "h2", "source": "handoff", "pr": "", "item": "worker report: copy ready", "next": "review it",
        "status": "waiting", "owner": "t1", "age_min": 5}]
rows = ob.status_rows(PLAN, OBL, None, "https://github.com/o/r")
check([r["priority"] for r in rows] == ["live", "high", "normal", "normal", "normal", "low"], f"priority order: {rows}")
check([r["id"] for r in rows] == ["walk", "p0", "h1", "ui", "h2", "cleanup"], f"oldest first within a priority, done dropped, #PR merged: {[r['id'] for r in rows]}")
ui = next(r for r in rows if r["id"] == "ui")
check(ui["simon"] and ui["state"] == "type merge #101", f"the #PR obligation folds into its plan row: {ui}")
check(ob.bar(2, 4) == "▓▓▓▓░░░░ 50%" and ob.bar(0, 8) == "░░░░░░░░ 0%" and ob.bar(3, 4) == "▓▓▓▓▓▓░░ 75%"
      and ob.bar(0, 0) == "-", "bar: 8 cells from stages done/total, '-' with no stages")
table = ob.render_status(rows, 4)
lines = table.splitlines()
check(lines[0] == "| Priority | Task | Progress | State / next step | Owner | Needs Simon? |", f"header: {lines[0]}")
check("| live | Checkout walk | ▓▓▓▓▓▓░░ 75% |" in lines[2] and lines[2].endswith("| yes |"), f"live row first: {lines[2]}")
check("[Settings screen](https://github.com/o/r/pull/101)" in table, "a task links its PR")
check(lines[-1].startswith("+2 more"), f"rows past --max collapse to +N more: {lines[-1]}")
check(ob.render_status([]) == "No pending tasks.", "empty state")

# One message of his is one line, its parts under it, in `open` and in `status`, the oldest first and counted as one.
said = dict(at=1798700000)
PARTS = [dict(id=f"work-ask-m1-{n}", source="request", item=f"part {n}", next="do it", owner="t9", status=status, age_min=50 - n,
              part=n, source_message=said) for n, status in ((1, "waiting"), (2, "overdue"))]
later = dict(id="work-ask-m2", source="request", item="a later message", next="do it", owner="t9", status="overdue", age_min=5,
             source_message=dict(at=1798800000))
alone = dict(id="h9", source="handoff", item="a report", next="read it", owner="t1", status="overdue", age_min=1)
text = ob.render([alone, later] + PARTS, 0).splitlines()
check(text[0].startswith("Messages of his with open work: 2, the oldest of ") and "2 open rows of it" in text[2]
      and [line.strip()[:14] for line in text[1:]] == ["OVERDUE (this ", "His message of", "[work-ask-m1-1", "[work-ask-m1-2", "[work-ask-m2] ", "[h9] a report "]
      and text[3].endswith("| waiting") and "| overdue" not in text[4], f"parts stand under their message, the oldest message first: {text}")
table = ob.render_status(ob.status_rows({}, PARTS + [alone]), 1).splitlines()
check(table[0].startswith("Messages of his with open work: 1,") and "His message of" in table[4] and ["↳ part" in line for line in table[5:7]] == [True, True]
      and table[-1] == "+1 more pending tasks.", f"the table cuts between messages, never inside one: {table}")

# Replay 2026-12-10: a #1923 walk link ready at 00:10 reached Simon ~40 min later, a #2032 timing verdict ~2 h later.
# A READY or BLOCKED worker report is relayed in the very next reply; the Stop hook blocks once when it is not.
rr = Path(tempfile.mkdtemp())
(rr / ".context").mkdir()
os.environ["CLAUDE_PROJECT_DIR"] = str(rr)
ob.hook({"hook_event_name": "UserPromptSubmit", "session_id": "r1", "cwd": str(rr),
         "prompt": '<hc from="box/t9">REPORT TO ORCHESTRATOR: #1923 READY: walk link https://walk.test/1923 for Simon</hc>'
                   '<hc from="box/t4">done, preserved: 0fddb7db0</hc>'})
check([r.get("relay") for r in ob.store_rows(rr)] == [True],
      f"a READY report is marked for relay, a plain done is not: {ob.store_rows(rr)}")
trr = rr / "t.jsonl"
trr.write_text("\n".join(json.dumps(e) for e in [
    {"type": "user", "timestamp": utc(1), "message": {"role": "user", "content": "<hc from=\"box/t9\">...</hc>"}},
    {"type": "assistant", "timestamp": utc(0), "message": {"content": [{"type": "text", "text": "Queued the SRE recheck."}]}}]) + "\n")


# Heartbeat, one case per cause of 2026-12-11 (Simon: "you really need to fix config because things keep going quiet").
hb_root = Path(tempfile.mkdtemp())
(hb_root / ".context").mkdir()
ob.store_add(hb_root, {"t": "open", "id": "phb1", "session": "hb", "source": "promise", "owner": "t1", "item": "land the config train",
                       "next": "run the land check", "pr": ""})
TOP = [{"address": "t1", "agent": "claude-code", "parent": None, "status": "working"}]


def arm_session_wake(root, sid):
    import scheduled_tasks as st
    st.on_create(root, {'session_id': sid, 'tool_input': {'cron': st.WAKE_CRON,
                 'prompt': st.wake_prompt(sid), 'recurring': True}, 'tool_response': {'id': 'wake-' + sid}})


def beat(live, subs="[]", tasks="0", land="", screens=None):
    arm_session_wake(hb_root, 'hb')
    os.environ.update(OBLIGATIONS_LIVE=json.dumps(live), OBLIGATIONS_SUBAGENTS=subs, OBLIGATIONS_TASKS=tasks,
                      OBLIGATIONS_LAND=land)
    snapshot = ob.ObligationSnapshot(hb_root, "hb", "t1").observe()
    snapshot.screens.update({t['address']: ('Working (esc to interrupt)' if t.get('status') == 'working' else '›') for t in live})
    snapshot.screens.update(screens or {})
    return ob.heartbeat(hb_root, "hb", "t1", snapshot=snapshot)


# a branch queued after hours with no landing is not stuck on arrival; one waiting past 2x p95 is
QA = ob._queue_age
OLD = [{"at": "2026-12-12T12:36:52+07:00"}]
LAST = ob._local("2026-12-12T12:36:52+07:00")
check(QA([{"enqueued_at": LAST + 9300}], OLD, LAST + 9350) == 50, "queued 50 s ago after a quiet stretch: age 50 s")
check(QA([{"enqueued_at": LAST + 60}], OLD, LAST + 9000) == 9000 - 60, "queued long ago with no landing since: stuck")
check(QA([{"enqueued_at": LAST - 600}], OLD, LAST + 100) == 100, "a landing after the enqueue resets the clock")
check(QA([{}], [], 1000.0) == float("inf"), "no landing and no enqueue time: never")


def kinds(hb):
    return [re.match(r"[A-Z][A-Z ]*[A-Z]", x).group(0) for x in hb["findings"]]


# 5. the orchestrator handed over and stopped driving: open asks, nothing moving
h = beat(TOP)
check(kinds(h) == ["NOTHING MOVING"], f"open ask with nothing moving is a finding: {h['findings']}")
check(kinds(beat(TOP, tasks="1")) == [], "a background task writing output counts as moving")
# 1. workers finished, sat at done, nobody reassigned them
h = beat(TOP + [{"address": "t2", "agent": "codex", "parent": "t1", "status": "done", "name": "pr-1-ship"},
                {"address": "t3", "agent": "claude-code", "parent": "t2", "status": "working", "name": "sub"}])
check(kinds(h) == ["IDLE WORKER"] and "t2 (pr-1-ship)" in h["findings"][0],
      f"a done child (grandchildren count as movers) beside open asks is IDLE WORKER: {h['findings']}")
for footer in ("Working (1h 55m)", "Compacting (4m 2s)"):
    h = beat(TOP + [{"address": "t12g", "agent": "codex", "parent": "t1", "status": "idle"}],
             screens={"t12g": f"• {footer}\n›\nMessages to be submitted after next tool call"})
    check(any("t12g" in line for line in h["moving"]) and "IDLE WORKER" not in kinds(h),
          f"live {footer} overrides idle inventory in heartbeat: {h}")
# 2026-12-21: a remote worker sat on an approval dialog at native "done"; another ended turn 1 with no work.
APPROVAL = ("● Bash(ssh -o UserKnownHostsFile=/tmp/kh mac cat brief.md)\n\n Do you want to proceed?\n"
            " ❯ 1. Yes\n   2. No, and tell Claude what to do differently (esc)\n")
h = beat(TOP + [{"address": "vps/t12q", "agent": "claude-code", "parent": "t1", "status": "done", "turn": 1,
                 "name": "reverse-scroll"}], tasks="1", screens={"vps/t12q": APPROVAL})
check(kinds(h) == ["BLOCKED WORKER"] and "reverse-scroll" in h["findings"][0]
      and not any("vps/t12q" in m for m in h["moving"]), f"an approval dialog under a done status is BLOCKED: {h}")
h = beat(TOP + [{"address": "vps/t12s", "agent": "claude-code", "parent": "t1", "status": "done", "turn": 1,
                 "name": "dm-reply"}], tasks="1",
         screens={"vps/t12s": "● The brief file /Users/x/.local/state/agents/briefs/n.md is not on this machine.\n\n❯ \n"})
check(kinds(h) == ["NO WORK WORKER"] and "dm-reply" in h["findings"][0],
      f"a first turn that ended with no tool call is NO-WORK at the first wake: {h['findings']}")
h = beat(TOP + [{"address": "vps/t12s", "agent": "claude-code", "parent": "t1", "status": "done", "turn": 1,
                 "name": "dm-reply"}], tasks="1", screens={"vps/t12s": "  Ran 6 shell commands\n● Done; reported to t1.\n❯ \n"})
check("NO WORK WORKER" not in kinds(h) and "BLOCKED WORKER" not in kinds(h),
      f"a worker that ran tools and finished is not NO-WORK: {h['findings']}")
# 4. a subagent stalled waiting on a background job
h = beat(TOP, subs=json.dumps([{"agent": "abc12345", "verdict": "STALLED", "description": "suite wait", "age_min": 21}]),
         tasks="1")
check(kinds(h) == ["STALLED SUBAGENT"], f"a silent subagent is a finding even while other work moves: {h['findings']}")
# 3. the config land queue stalled behind a hung suite lock
check(kinds(beat(TOP, tasks="1", land=json.dumps([["config-update/a", "config-update/b"], 3 * ob.SUITE_P95_S])))
      == ["LAND QUEUE STUCK"], "no landing for over 2x the suite p95 with branches queued is a finding")
check(kinds(beat(TOP, tasks="1", land=json.dumps([["config-update/a"], ob.SUITE_P95_S]))) == [],
      "a queue inside 2x p95 is fine")
# 2. draft mode held every check with the exit word asked only in chat
(hb_root / ".context" / "x-plan.md").write_text("# Plan\n## Draft queue\n- move the X\n- pad the card\n## Done\n- a\n")
h = beat(TOP, tasks="1")
check(kinds(h) == ["DRAFT HOLD"] and "2 change(s)" in h["findings"][0], f"draft rows are a hold: {h['findings']}")
# 2b. a logged merge order releases its PR's draft rows (2026-12-11: orders for #2116, #2121, #2128 and #2129 sat
# behind DRAFT HOLD for hours while every reply asked Simon to type implement)
import decision_ledger as _dl  # noqa: E402
import human_record as _hr  # noqa: E402
(hb_root / ".context" / "x-plan.md").write_text("# Plan\n## Draft queue\n- #2128 run the gate\n- #2116 pad the card\n")
_dl.append(hb_root, {"t": "decision", "id": "dm2128", "action": "merge", "target": "2128", "quote": "merge #2128",
                     "session": "hb"})
h = beat(TOP, tasks="1")
check(kinds(h) == ["MERGE ORDERED", "DRAFT HOLD"] and "#2128" in h["findings"][0] and "1 change(s)" in h["findings"][1],
      f"a merge-ordered PR leaves the draft hold and is driven to merged: {h['findings']}")
check("onditional" not in h["findings"][0] and ob._merge_conditions(hb_root, ["2128"]) == "", "a plain order was told as conditional")
_kept = {"t": "decision", "id": "dm2129", "action": "merge", "target": "2129", "quote": "if it doesn't regress then merge #2129",
         "condition": "when_ready", "condition_text": "if it doesn't regress", "session": "hb"}
_dl.append(hb_root, _kept)
check(ob._merge_conditions(hb_root, ["2128", "2129"]).endswith("no leave to merge before: #2129 (if it doesn't regress)"), "the condition is not named")
_dl.append(hb_root, {"t": "cancel", "id": "dm2129", "reason": "fixture"})
# 2c. an exit Simon typed in another session (any host) releases the rest
_tr = hb_root / "simon-a.jsonl"
_tr.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "implement"},
                           "origin": {"kind": "human"}, "timestamp": "2026-12-11T10:00:00Z"}) + "\n")
_hr.log("simonA", "exit", "implement", str(_tr), "claude")
h = beat(TOP, tasks="1")
check(kinds(h) == ["MERGE ORDERED", "DRAFT RELEASED"] and "1 queued change(s)" in h["findings"][1],
      f"an exit typed in another session releases the draft hold: {h['findings']}")
(hb_root / ".context" / "x-plan.md").write_text("# Plan\n## Draft queue\n- move the X\n- pad the card\n## Done\n- a\n")
# An unchanged set gives up after three interventions and records the miss.
(hb_root / ".context" / "x-plan.md").unlink()
os.environ["OBLIGATIONS_TASKS"] = "0"
ob.store_add(hb_root, {"t": "open", "id": "cap-task", "session": "cap", "source": "promise", "owner": "t1",
                       "item": "finish cap task", "next": "finish it", "pr": ""})
# a worker (a Herdr terminal with a parent) is driven, not a driver: no heartbeat for it
os.environ["OBLIGATIONS_LIVE"] = json.dumps(TOP + [{"address": "t9", "agent": "claude-code", "parent": "t1"}])
check(ob.heartbeat(hb_root, "w", "t9")["findings"] == [], "a worker session gets no heartbeat findings")
for k in ("OBLIGATIONS_SUBAGENTS", "OBLIGATIONS_TASKS", "OBLIGATIONS_LAND"):
    os.environ.pop(k, None)
os.environ["OBLIGATIONS_LIVE"] = ""

# 15 Dec: a repeated ask named its options by letter only and Simon had to ask "what answer?".
BARE_ASK = "#2387 (Pip replay harness) is ready, waiting on your 'a/b/c' and spend answer."
RESTATED_ASK = "Your part: two answers on #2387.\n" + BARE_ASK + """
- Which replay set should the harness run?
  a) last 7 days of real chats: widest coverage (recommended)
  b) the 40 saved regression threads: fastest, no new cases
  c) both: slowest, most cases
- Spend: run 20 paid model calls, about $1? Reply `a`, `b` or `c`, plus `spend yes` or `spend no`."""
from unittest.mock import patch
_stop = dict(hook_event_name="Stop", session_id="bare-ask", cwd=_T, stop_hook_active=False)
with patch("outcome_verification.completion_problem", return_value=""):
    blocked = ob.hook(dict(_stop, last_assistant_message=BARE_ASK))
    check(blocked == "", "an already delivered ask never holds Stop")
    check(ob.hook(dict(_stop, last_assistant_message=RESTATED_ASK)) == "", "a restated ask with every option passes")
    check(ob.hook(dict(_stop, stop_hook_active=True, last_assistant_message=BARE_ASK)) == "",
          "the follow-up turn after the block is never blocked again")
    check(ob.hook(dict(_stop, last_assistant_message="Still waiting on the two decisions.")) == "",
          "a bare 'the two decisions' with no question blocks")
    check(ob.hook(dict(_stop, last_assistant_message="The A/B test finished; your decision is recorded.")) == "",
          "A/B test wording and a recorded decision pass")

# 12 Dec: every obligation has its own evidence, on every Stop, and facts reconcile without manual closes.
from unittest.mock import patch
import scheduled_tasks as sched
import worker_liveness as wl


def fixture(item='review #2261', owner='t9', **extra):
    r = Path(tempfile.mkdtemp())
    (r / '.context').mkdir()
    os.environ['CLAUDE_PROJECT_DIR'] = str(r)
    ob.store_add(r, {'t': 'open', 'id': 'work', 'owner': owner, 'session': 'strict',
                     'source': 'promise', 'item': item, 'next': 'finish the review', 'pr': '2261', **extra})
    return r


def snap(r, terms=(), prs=None):
    arm_session_wake(r, "strict")
    with patch.dict(os.environ, OBLIGATIONS_LIVE=json.dumps(list(terms)), OBLIGATIONS_PR_STATES=json.dumps(prs or {})):
        return ob.ObligationSnapshot(r, 'strict', 't1', now=T).observe()


IDLE = {'address': 't9', 'agent': 'codex', 'state': 'live', 'status': 'done', 'parent': 't1'}
BUSY = {**IDLE, 'status': 'working'}
with patch.object(ob, 'refused_config', return_value=[]):
    # An armed cron must match the item, the session and a live CronList mirror.
    r = fixture(task_id='cron1', pr='')
    task = {'id': 'cron1', 'job_id': 'cron1', 'session': 'strict', 'armed_session': 'strict',
            'listed_session': 'strict', 'status': 'pending', 'cron': '* * * * *', 'recurring': True,
            'created': dt.datetime.now().isoformat(), 'prompt': 'readout', 'last_fired': None}
    clock_before = os.environ.get('SCHEDULED_TASKS_NOW')
    os.environ['SCHEDULED_TASKS_NOW'] = task['created']  # This case observes before its next minute, regardless of wall time.
    sched.save(r, [task])
    s = snap(r)
    linked_note = {"id":"work","reason":"scheduled: task cron1 runs tomorrow"}
    check(ob.armed_wake(linked_note,s), "a recorded scheduling note links an armed task")
    check(not ob.armed_wake({**linked_note, "reason":"scheduled: task cron12 runs tomorrow"},s),
          "a similar identifier cannot borrow coverage")
    sched.save(r, [{**task, 'listed_session': None}])
    sched.on_list(r, {'session_id': 'strict', 'tool_response': {'jobs': [{'id': 'cron1'}]}})
    sched.on_list(r, {'session_id': 'strict', 'tool_response': {'jobs': []}})
    if clock_before is None:
        os.environ.pop('SCHEDULED_TASKS_NOW', None)
    else:
        os.environ['SCHEDULED_TASKS_NOW'] = clock_before

    # PR reconciliation writes evidence, repoints the exact head and is idempotent.
    for state in ('MERGED', 'CLOSED'):
        r = fixture()
        s = snap(r, prs={'2261': {'state': state, 'headRefOid': 'a' * 40, 'url': 'https://example.test/pr/2261'}})
        ob.reconcile_obligations(s)
        check(not s.rows and state in ob.store_rows(r)[-1]['evidence'], f'{state} PR closes with evidence')
        before = len(ob.store_rows(r)); ob.reconcile_obligations(s)
        check(len(ob.store_rows(r)) == before, 'reconciliation adds no repeated closure')
    r = fixture(head='a' * 40, next='review ' + 'a' * 40)
    s = snap(r, prs={'2261': {'state': 'OPEN', 'headRefOid': 'b' * 40}})
    ob.reconcile_obligations(s)
    check(s.rows[0]['head'] == 'b' * 40 and 'b' * 40 in s.rows[0]['next'], 'moved PR head repoints next action')
    before = len(ob.store_rows(r)); ob.reconcile_obligations(s)
    check(len(ob.store_rows(r)) == before, 'unchanged head does not fake progress')
    r = fixture('smoke after deploy #2261')
    s = snap(r, prs={'2261': {'state': 'MERGED'}}); ob.reconcile_obligations(s)
    check(len(s.rows) == 1, 'merge triggers a post-deploy smoke but does not prove its runtime result')

    # A firing without a posted result remains open; a posted result closes both linked rows.
    r = fixture('readout', task_id='cron1', pr='')
    fired = dt.datetime.fromtimestamp(T - 1).isoformat()
    sched.save(r, [{**task, 'status': 'done', 'last_fired': fired, 'result': None}])
    s = snap(r); ob.reconcile_obligations(s)
    check(len(s.rows) == 2, 'fired cron without a result cannot silently vanish')
    sched.save(r, [{**task, 'status': 'done', 'last_fired': fired, 'result': 'PASS https://example.test/result',
                    'result_at': dt.datetime.fromtimestamp(T).isoformat()}])
    s = snap(r); ob.reconcile_obligations(s)
    check(not s.rows and 'task cron1 fired' in ob.store_rows(r)[-1]['evidence'], 'fired task with result closes readout')

    for terms in ([], [{**IDLE, 'state': 'ended'}], [{**IDLE, 'agent': 'zsh'}]):
        r = fixture(); s = snap(r, terms); ob.reconcile_obligations(s)
        check(s.rows[0]['owner'] == 't1' and 're-dispatch' in s.rows[0]['next'], 'ended or retired owner re-owned to orchestrator')
    r = fixture(); s = snap(r); s.terms = None; ob.reconcile_obligations(s)
    check(s.rows[0]['owner'] == 't9', 'unknown terminal inventory does not declare an owner dead')
    report = '<hc from="t9">REPORT TO ORCHESTRATOR: item: work | #2261 READY at ccccccc</hc>'
    ob.reconcile_obligations(s, report)
    check(len(s.rows) == 1 and 'ccccccc' in s.rows[0]['next'] and s.rows[0]['owner'] == 't1', 'worker report updates its named item')
    ob.record_handoffs(r, report, 'strict')
    check(len(ob.collect(r, '', 'strict', facts={})[0]) == 1, 'named worker report creates no duplicate obligation')

check(wl.inspect_terminal(BUSY, 'Old output: Working (1s • esc to interrupt)\n\n› Ask Codex to do anything')['verdict'] == 'STALLED',
      'quoted old busy text cannot hide the current idle prompt')
# Event listeners require exact executable, same native agent ancestry and repo target.
r = fixture(); s = snap(r)
origin = 'https://github.com/example/project.git\n'
processes = f'{os.getpid()} 500 python\n123 500 gh\n500 1 codex\n'

def process_read(command, *args, **kw):
    if command[:3] == ['ps', '-p', '123']:
        return '/usr/bin/gh Sat Dec 12 20:00:00 2026 gh event listen --repo example/project'
    if command[:2] == ['ps', '-A']:
        return processes
    return origin
with patch.object(s, 'read', side_effect=process_read):
    check(bool(ob._listener_identity(123, s)), 'same session gh event listener for exact repo has proof')
with patch.object(s, 'read', return_value='python Sat Dec 12 20:00:00 2026 python helper.py gh event listen --repo example/project'):
    check(ob._listener_identity(123, s) is None, 'argument text in a non-gh process is not a listener')
with patch.object(s, 'read', side_effect=lambda c, *a, **k: process_read(c, *a, **k).replace('--repo example/project', '--repo unrelated/project')):
    check(ob._listener_identity(123, s) is None, 'unrelated repository cannot arm this obligation')
with patch.object(s, 'read', side_effect=lambda c, *a, **k: process_read(c, *a, **k).replace('123 500 gh', '123 600 gh\n600 1 codex')):
    check(ob._listener_identity(123, s) is None, 'another native session listener cannot arm this obligation')
with patch.object(s, 'read', side_effect=lambda c, *a, **k: process_read(c, *a, **k).replace('123 500 gh', '123 600 gh\n600 500 codex')):
    check(ob._listener_identity(123, s) is None, 'nested sibling worker cannot borrow orchestrator listener proof')
s.rows[0]['wake'] = {'kind': 'gh-event', 'pid': 123, 'identity': 'same', 'expires': T + 5}
with patch.object(ob, '_listener_identity', return_value='different'):
    check(not ob.armed_wake(s.rows[0], s), 'reused PID with different birth cannot supply a wake')
# Untagged legacy notes remain visible; tagged notes from another session never join this gate.
text = '## 2026-12-12T12:00:00Z · reconcile\n<!-- session: another -->\n- foreign -> open: preserve | owner: t8\n'
check(ob.ledger_items(text, T, True, 'strict')[0] == [], 'tagged foreign ledger notes are excluded')

r = fixture(); (r / ob.STORE).unlink()
(r / '.context' / 'intent-ledger.md').write_text('## ' + utc(1) + ' · reconcile\n- incomplete claim -> done: done | owner: t9\n')
s = snap(r, [IDLE])
check(any('evidence' in x['next'] for x in s.rows), 'delegated done without evidence stays open in the new gate')

# Exercise both installed hook entry points in isolated homes. No previous receipt can mask an error.
with tempfile.TemporaryDirectory() as case:
    import json
    import subprocess
    sid = 'answered-native'
    question = "ok what's waiting on me to merge"
    stamp = '2026-12-14T13:42:33Z'
    for complete in (False, True):
        repo = Path(case) / ('answered' if complete else 'unanswered')
        home = repo / 'home'
        home.mkdir(parents=True)
        subprocess.run(['git','init','-q',str(repo)],check=True)
        (repo/'.git/info/exclude').write_text('.context/\n')
        conf = Path(__file__).resolve().parent.parent
        env = dict(os.environ, HOME=str(home), AGENT_HOME=str(conf), AGENT_INTENT_LEDGER='on',
                   CLAUDE_PROJECT_DIR=str(repo), AGENT_MACHINE_HEALTH='off', OBLIGATIONS_LIVE='[]',
                   AGENT_OBLIGATION_EVENTS=str(home/'events.jsonl'), OBLIGATIONS_PR_STATES='{}')
        env.pop('AGENT_DELEGATED_WORKER',None)
        env.pop('AGENT_SESSION_RESUMED',None)
        env.pop('HC_TERMINAL_ID',None)
        ledger = repo / '.context' / 'intent-ledger.md'
        ledger.parent.mkdir()
        ledger.write_text(f'## {stamp} · ask · session {sid}\n\n```\n{question}\n```\n')
        trace = repo / 'transcript.jsonl'
        native = [dict(type='user',uuid='typed',origin={'kind':'human'},promptSource='typed',
                       turnOrigin='human',message={'content':question}),
                  dict(type='assistant',uuid='thinking',message={'stop_reason':'end_turn',
                       'content':[{'type':'thinking','thinking':'check'}]})]
        reply = 'These items are ready for your merge word.'
        if complete:
            native.append(dict(type='assistant',uuid='final',message={'stop_reason':'end_turn',
                               'content':[{'type':'text','text':reply}]}))
        trace.write_text(''.join(json.dumps(dict(row, sessionId=sid,timestamp=stamp))+'\n' for row in native))
        payload = json.dumps(dict(cwd=str(repo), session_id=sid, hook_event_name='Stop', stop_hook_active=False,
                                  transcript_path=str(trace),last_assistant_message=reply if complete else ""))
        cmds = (['bash',str(conf/'hooks/intent-ledger.sh'),'stop'],[sys.executable,str(conf/'bin/obligations.py'),'hook'])
        def native_stops():
            return [subprocess.run(cmd,input=payload,cwd=repo,env=env,text=True,capture_output=True,
                                   check=True).stdout.strip() for cmd in cmds]
        if complete:
            # A running Claude session can keep all ten previous command registrations until restart.
            old_commands = (("hooks/intent-ledger.sh","stop"), 
                            ("bin/decision_ledger.py","hook"),
                            ("bin/obligations.py","hook"), ("bin/worker_liveness.py","hook"),
                            ("bin/work_queue.py","hook"), ("bin/supervisor.py","hook"))
            for program, *args in old_commands:
                result = subprocess.run([str(conf/program), *args], input=payload, cwd=repo, env=env,
                                        capture_output=True, text=True, timeout=HANG_S)
                check((result.returncode, result.stdout, result.stderr)==(0, "", ""),
                      f"cached Stop registration {program} on a completed native turn: {result}")
        if complete:
            with ob.store_lock(repo):
                check(native_stops()==['',''] and not ob.store_rows(repo),
                      'real receipt-store contention defers both native Stop hooks without visible blocks or writes')
        outputs = native_stops()
        if complete:
            check(outputs == ["", ""], "complete final permits stopping with open bookkeeping")
        else:
            check(outputs == ["", ""], "nothing holds the end of a turn, an empty final included")

# Input coverage remains separate from work completion and uses the exact native turn.
with tempfile.TemporaryDirectory() as tmp:
    import hashlib
    import json
    root = Path(tmp)
    sid = 'answers'
    trace = root / 'conversation.jsonl'
    first = "ok what's waiting on me to merge"
    second = 'Which one has a review?'
    def text_ask(sec, body):
        return f'## 2026-12-14T13:42:{sec:02}Z · ask · session {sid}\n\n```\n{body}\n```\n'
    def emit(sec, kind, ident, **data):
        with trace.open('a') as stream:
            stream.write(json.dumps(dict(type=kind, uuid=ident, sessionId=sid,
                         timestamp=f'2026-12-14T13:42:{sec:02}Z', **data))+'\n')
    def answer(sec, ident, body):
        emit(sec, 'assistant', ident, message={'stop_reason':'end_turn','content':[{'type':'text','text':body}]})
    payload = dict(session_id=sid,transcript_path=str(trace))
    ob.store_add(root, dict(t='open',id='merge-work',source='handoff',session=sid,
                            owner='t9',item='Review pending PR',pr='123',next='verify the PR'))
    ob.store_add(root, dict(t='block',id='merge-work',reason='waiting for reviewer',session=sid))
    ledger = text_ask(1, first) + text_ask(2, second)
    emit(1,'user','one',message={'content':first})
    emit(2,'attachment','two',attachment={'type':'queued_command','prompt':second})
    emit(3,'assistant','tool',message={'stop_reason':'tool_use','content':[{'type':'text','text':'Checking.'}]})
    check(not ob.reconcile_replies(root,ledger,payload), 'tool progress is not a final')
    answer(4,'final','Items A and B are ready. A has a review.')
    check(ob.reconcile_replies(root,ledger,payload), 'one completed reply covers both queued questions')
    check(ob.store_state(root)[0]['merge-work']['state']=='blocked',
          'an answer listing pending merges cannot complete blocked PR or worker obligations')
    receipts = [r for r in ob.store_rows(root) if r['t']=='answer']
    check(len(receipts)==2 and {r['evidence']['input'] for r in receipts}=={'one','two'}
          and all(r['evidence']['sha256']==hashlib.sha256(b'Items A and B are ready. A has a review.').hexdigest()
                  for r in receipts), 'exact input and nonempty final text have distinct durable references')
    ledger += text_ask(5, first)
    emit(5,'user','again',message={'content':first})
    check(not ob.reconcile_replies(root,ledger,payload), 'a repeated question needs a later answer')
    emit(6,'user','relay',origin={'kind':'agent'},message={'content':first})
    answer(7,'peer-reply','Worker finished.')
    check(not ob.reconcile_replies(root,ledger,payload), 'a reply to a peer is not an answer to Simon')
    # Two reports can have identical text and the same captured second. Their UUIDs still differ.
    duplicate = 'Which build is available?'
    same = text_ask(10, duplicate)
    emit(10,'user','same-first',message={'content':duplicate})
    answer(10,'same-final','Build A.')
    check(ob.reconcile_replies(root,same,payload), 'first same-second question is addressed')
    check(not ob.reconcile_replies(root,same+same,payload), 'second ledger occurrence cannot reuse a receipt')
    emit(10,'user','same-second',message={'content':duplicate})
    check(not ob.reconcile_replies(root,same+same,payload), 'repeated UUID needs its own final')
    answer(10,'same-final-2','Build B.')
    check(ob.reconcile_replies(root,same+same,payload), 'second UUID receives its own final')
    task = 'Merge the pending change'
    ledger += text_ask(8,task)
    emit(8,'user','work',message={'content':task})
    answer(9,'ack','I will merge it.')
    check(not ob.reconcile_replies(root,ledger,payload), 'the preceding unanswered question still needs its own reply')
    rows, _ = ob.collect(root, ledger, sid, facts={})
    check(any(r['source']=='request' and r['item']==task for r in rows) and
          not any(r['source']=='ask' and r['item']==task for r in rows),
          'the reply covers the input while a promised action remains ordinary open work')
    check(all(r.get('due') and r.get('proof') and r['owner'] for r in ob.store_state(root)[0].values() if r['source'] == 'request'), 'and it has every part of a record')
    check(not ob.question_only('What failed? Then deploy the fix.'), 'multi-clause actionable work keeps its verdict')

# Reported symptoms use fresh records from the original surface. A test/replay receipt cannot close one.
with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, CLAUDE_PROJECT_DIR=directory):
    import contextlib
    import io
    import json
    root = Path(directory)
    live = root / 'chat.jsonl'
    live.write_text('error on submit\n')
    report = "I still see an error on submit"
    args = ['--root', directory]
    def command(*parts):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            ob.main([*parts, *args])
        return json.loads(output.getvalue())
    def rejected(*parts):
        try:
            command(*parts)
        except SystemExit:
            return True
        return False
    proof_snapshot = ob.ObligationSnapshot(root, 'proof', terminal='t1')
    with patch.object(ob.ObligationSnapshot, 'observe', side_effect=AssertionError('remote probe on intake')):
        for envelope in ('<pasted_content>'+report+'</pasted_content>',
                         '<hc from="peer">'+report+'</hc>', '<status-update>'+report+'</status-update>',
                         'Message Type: MESSAGE\nPayload: '+report, '> '+report):
            ob.capture_prompt(dict(hook_event_name='UserPromptSubmit', cwd=directory, session_id='proof', prompt=envelope))
            transcript = root / 'relay.jsonl'
            transcript.write_text(json.dumps(dict(type='user', message=dict(content=envelope)))+'\n')
            check(not ob.current_report(ob.ObligationSnapshot(root, 'proof', transcript=str(transcript))),
                  'transport envelope cannot corroborate a human report')
        check(not any(r.get('source') == 'symptom' for r in ob.store_rows(root)),
              'normal prompt intake ignores peer, paste, status and quoted text')
        ob.capture_prompt(dict(hook_event_name='UserPromptSubmit', cwd=directory, session_id='proof', prompt=report))
    ident = ob.symptom_id('proof', report)
    def item():
        return ob.store_state(root)[0][ident]
    check(item()['item'] == report, 'prompt captures exact symptom')
    command('symptom', report, '--session', 'proof', '--surface', 'this chat', '--live-log', str(live),
            '--owner', 'checker', '--required', '2')
    check(rejected('close', ident, '--evidence', 'all unit tests passed'), 'test-only close refused')
    with tempfile.TemporaryDirectory() as product_root, patch.dict(os.environ, CLAUDE_PROJECT_DIR=product_root):
        ob.store_add(Path(product_root), dict(t='open', id='product-missing-7-a', source='product', item='Verify PR #7'))
        try:
            ob.main(['close', 'product-missing-7-a', '--evidence', 'smoke passed', '--root', product_root])
            refusal = ''
        except SystemExit as stop:
            refusal = str(stop)
        check('product-smoke' in refusal, 'a typed close of a PR check is refused, not silently ignored')
    ob.store_add(root, dict(t='close', id=ident, evidence='replay passed'))
    check(item()['state'] == 'open' and item()['owner'] == 'checker', 'generic receipt leaves symptom and owner intact')
    command('diagnose', ident, '--cause', 'timeout -> failed submit -> visible error',
            '--evidence-file', str(live), '--line', '1')
    check(rejected('observe', ident, 'gone', '--offset', '0', '--quote', 'error'), 'replay of old log refused')
    def observation(result, message):
        offset = live.stat().st_size
        with live.open('a') as stream:
            stream.write(message+'\n')
        command('observe', ident, result, '--offset', str(offset), '--quote', message)
        return str(offset)
    offset = live.stat().st_size
    with live.open('a') as stream:
        stream.write('unit tests passed\n')
    check(rejected('observe', ident, 'gone', '--offset', str(offset), '--quote', 'passed'),
          'a test receipt copied into the surface log still cannot prove recovery')
    first = observation('gone', 'submit OK')
    check(item()['state'] == 'open' and rejected('observe', ident, 'gone', '--offset', first, '--quote', 'OK'),
          'one successful opportunity cannot count twice')
    observation('recurred', 'submit failed')
    check(item()['successes'] == 0, 'failure resets streak')
    observation('gone', 'submit OK')
    observation('gone', 'submit OK again')
    check(item()['state'] == 'closed', 'N consecutive live successes close the symptom')
    observation('recurred', 'submit failed again')
    check(item()['state'] == 'open' and item()['successes'] == 0 and item()['owner'] == 'checker',
          'postclosure live recurrence automatically reopens with original owner')
    ordinary = command('add', 'archive the note', '--next', 'archive')
    command('close', ordinary['id'], '--evidence', 'archived in ~/notes/old.md')
    check(ob.store_state(root)[0][ordinary['id']]['state'] == 'closed', 'ordinary closure unaffected')
    proof_snapshot.refresh()
    trace = root / 'native.jsonl'
    frames = [dict(type='user', uuid='reported', timestamp='2026-12-14T14:00:00Z', message={'content':report}),
              dict(type='assistant', uuid='reply', timestamp='2026-12-14T14:01:00Z',
                   message={'stop_reason':'end_turn','content':[{'type':'text','text':'Fixed.'}]}),
              dict(type='user', uuid='next', timestamp='2026-12-14T14:02:00Z', message={'content':'status?'})]
    def write_native(rows):
        trace.write_text(''.join(json.dumps(dict(frame,sessionId='proof'))+'\n' for frame in rows))
    payload = dict(cwd=directory, session_id='proof', transcript_path=str(trace))
    write_native(frames[:2])
    check(ob.hook(dict(payload,hook_event_name='Stop')) == '', 'the symptom stays recorded without holding hand-back')
    write_native(frames)
    prompt = dict(payload,hook_event_name='UserPromptSubmit',prompt='status?')
    guidance = ob.prompt_context(prompt)
    check('landed, unverified' in guidance and 'checker checks this chat (0/2)' in guidance and
          'decision' not in json.loads(guidance), 'unverified claim yields quiet owner and progress on next intake')
    check('landed, unverified' not in ob.prompt_context(prompt), 'unchanged proof notice is silent')

    # A reported recurrence also moves the byte boundary when the current clean count is already zero.
    for _ in range(2):
        offset = live.stat().st_size
        with live.open('a') as f:
            f.write('historical clean submit\n')
        ob.capture_prompt(dict(cwd=directory, session_id='proof', hook_event_name='UserPromptSubmit', prompt=report))
        check(rejected('observe', ident,'gone','--offset',str(offset),'--quote','clean submit'),
              'a pre-recurrence but previously uncounted record cannot prove current recovery')
    # A hand-off changes responsibility without restarting proof already collected.
    observation('gone', 'successful after handoff')
    prior = item()
    command('symptom', report, '--session', 'proof', '--surface', 'this chat', '--live-log', str(live),
            '--owner', 'next-checker')
    current = item()
    check(current['owner']=='next-checker' and all(current.get(k)==prior.get(k) for k in ('diagnosis','offset','successes')),
          'owner hand-off preserves baseline, diagnosis and one clean observation')
    cancel = 'Cancel verification for '+ident
    frame = dict(type='user', uuid='cancel-proof', timestamp=dt.datetime.now(dt.timezone.utc).isoformat(),
                 promptSource='typed', turnOrigin='human', origin={'kind':'human'}, message={'content':cancel})
    write_native([dict(frame, origin={'kind':'peer'})])
    ob.capture_prompt(dict(payload,hook_event_name='UserPromptSubmit',prompt=cancel))
    check(item()['state']=='open', 'a peer or an agent-supplied claim of cancellation cannot cancel verification')
    write_native([frame])
    with patch.dict(os.environ, {'CLAUDE_CODE_ENTRYPOINT': 'sdk-cli'}):
        ob.capture_prompt(dict(payload,hook_event_name='UserPromptSubmit',prompt=cancel))
    check(item()['state']=='open', 'a headless chat cancelled a verification')
    ob.capture_prompt(dict(payload,hook_event_name='UserPromptSubmit',prompt=cancel))
    check(item()['state']=='cancelled' and item().get('cancellation',{}).get('input')=='cancel-proof',
          'native explicit cancellation is distinct from verified recovery')

    check(item()['state']=='cancelled' and not any(r['id']==ident for r in ob.collect(root,session='proof',facts={})[0])
          and rejected('diagnose', ident, '--cause','restate cause','--evidence-file',str(live),'--line','1'),
          'cancellation retires reminders and prevents verification work from silently resuming')
    ob.capture_prompt(dict(cwd=directory, session_id='proof', hook_event_name='UserPromptSubmit', prompt=report))
    ob.capture_prompt(dict(payload,hook_event_name='UserPromptSubmit',prompt=cancel))
    check(item()['state']=='open', 'an old native cancellation receipt cannot cancel a subsequent recurrence')

# Ordinary prompt intake never folds historical data or probes live surfaces.
r = fixture(pr='')
with patch("prompt_hook.deferred_context", return_value="cached context") as defer, \
        patch.object(ob, "store_state", wraps=ob.store_state) as folds, patch.object(ob.ObligationSnapshot,"observe") as observe:
    payload = {"hook_event_name":"UserPromptSubmit","session_id":"strict","cwd":str(r),"prompt":"continue"}
    check(ob.hook(payload) == "cached context" and defer.called and not folds.called and not observe.called,
          "ordinary intake reads cached guidance without a live probe or historical fold")
    ob.prompt_context(payload)
    check(folds.call_count == 1 and not observe.called, "deferred ordinary reconciliation costs one local fold")

for body, expected in (("PASS standard checks", False), ("done, preserved: abcdef1", False),
                       ("REPORT TO ORCHESTRATOR: please review output", True),
                       ("DATA REQUEST: sample data", True), ("READY: walk link https://example.test/walk", True)):
    rows = ob.record_handoffs(r, '<hc from="box/t3">'+body+'</hc>', "strict")
    check(bool(rows) == expected, "classify worker report "+body)
s = snap(r)
ob.settle_report_deliveries(s, "> box/t3 is ready")
check(sum(row.get("source")=="handoff" for row in s.rows)==3,"quoted report never settles delivery")
ob.settle_report_deliveries(s, "box/t3 delivered its walk link https://example.test/walk")
check(sum(row.get("source")=="handoff" for row in s.rows)==2 and any(row["id"]=="work" for row in s.rows),
      "delivering a report preserves underlying work, explicit requests and data requests")

# A fresh native queue entry is platform-owned waiting. Keep the order until actual merge.
with tempfile.TemporaryDirectory() as case:
    root = Path(case)
    sha = 'a' * 40
    order = dict(id='decision', action='merge', session='queue', status='pending', pr='2336', head=sha,
                 quote='merge after regression checks', ts='2026-12-14T13:48:00Z')
    with patch.object(ob,'_decisions',return_value=[order]), \
            patch.object(ob,'refused_config',return_value=[]):
        snapshot = ob.ObligationSnapshot(root,'queue')
        for entry, auto, head, covered in ((dict(id='native'),None,sha,True),
                (None,dict(enabledAt='2026-12-14T13:48:01Z'),sha,True),
                (None,None,sha,False),(dict(id='stale'),None,'b'*40,False)):
            snapshot.prs={'2336':dict(state='OPEN',headRefOid=head,mergeQueueEntry=entry,autoMergeRequest=auto)}
            ob.reconcile_obligations(snapshot)
            row = next(r for r in snapshot.rows if r['id']=='o-decision')
            check(bool(row.get('platform_wait'))==covered, 'only fresh same-head platform work covers a merge order')
            if covered:
                check(row['next'].startswith('Follow #2336'),
                      'queued order remains open and cannot demand queueing again')
            else:
                check(row['next'].startswith('carry out #2336: gh pr merge 2336 --auto'), f"ejection or a changed head restores actionable order: {row['next']}")

        armed = dict(state='OPEN', headRefOid=sha, mergeQueueEntry=dict(id='native',headCommit=dict(oid=sha)))
        check(ob.queued_merge(dict(merge_order=True),armed), 'legacy empty authority head can observe an existing platform wait')
        check(not ob.queued_merge(dict(merge_order=True,order_head='b'*40), armed) and
              ob.queued_merge(dict(merge_order=True,order_head='b'*40,queue_head=sha), armed),
              'execution head tracks the platform wait independently of original authorization')
        check(ob.queued_merge(dict(merge_order=True,order_head=sha), dict(armed,mergeQueueEntry=dict(id='native',headCommit=dict(oid='c'*40)))),
              'a synthetic merge-group SHA does not invalidate a native queue entry on the matching PR')

        # A reply to the merge URL covers the typed request without duplicating its signed order.
        ask = 'merge https://github.com/example/project/pull/2336'
        ledger = '## 2026-12-14T13:48:00Z · ask · session queue\n\n```\n'+ask+'\n```\n'
        trace = root/'trace.jsonl'
        trace.write_text(''.join(json.dumps(dict(type=kind,uuid=kind,sessionId='queue',
                timestamp='2026-12-14T13:48:00Z',message=msg))+'\n' for kind,msg in (
                ('user',dict(content=ask)),('assistant',dict(stop_reason='end_turn',content='Queued.')))))
        with patch.object(ob,'_repo_url',return_value='https://github.com/example/project'):
            check(ob.reconcile_replies(root,ledger,dict(session_id='queue',transcript_path=str(trace))),
                  'native reply addresses a merge URL')
        check(not any(r.get('source')=='request' for r in ob.store_rows(root)),
              'existing merge order owns the work without a second self-owned task')

# Old quoted worker envelopes are evidence, while genuine transport remains actionable.
with tempfile.TemporaryDirectory() as case:
    root = Path(case)
    wire = '<hc from="worker">DATA REQUEST: provide the missing sample</hc>'
    prompt = '<pasted_content id="sample">'+wire+'</pasted_content id="sample">'
    real = ob.record_handoffs(root,prompt,'original')
    check(len(real)==1,'whole pasted worker transport retains a real data request')
    ob.store_add(root,dict(t='close',id=real[0]['id'],evidence='sample delivered'))
    check(not ob.record_handoffs(root,wire,'original'), 'duplicate closed report cannot acquire a new id')
    check(bool(ob.record_handoffs(root,wire.replace('missing sample','updated new sample'),'other')),
          'a different actionable report is retained')
    past_reply = 'The check still fires twice for the same answered question.'
    chat = '<pasted_content id="copied">more examples of it still happening '+past_reply+'\n❯ '+wire+'\n❯ merge #2336</pasted_content id="copied">'
    trace = root/'chat.jsonl'
    trace.write_text(json.dumps(dict(type='assistant',message={'content':past_reply,'stop_reason':'end_turn'}))+'\n')
    check(not ob.handoffs(chat) and not ob.handoffs('> '+wire) and not ob.handoffs('```\n'+wire+'\n```'),
          'terminal chat, Markdown quotations and fenced reports never mint worker work')
    check(ob.chat_comment(chat,str(trace))=='more examples of it still happening' and
          ob.chat_comment('Explain this.\n'+chat,str(trace))=='Explain this.',
          'only genuine commentary survives a fused or separate chat paste')
    subprocess.run(['git','init','-q',str(root)],check=True)
    (root/'.git/info/exclude').write_text('.context/\n')
    conf = Path(__file__).resolve().parent.parent
    env = dict(os.environ, HOME=str(root/'home'), AGENT_HOME=str(conf), AGENT_INTENT_LEDGER='on', CLAUDE_PROJECT_DIR=str(root))
    payload = dict(cwd=str(root),session_id='paste',transcript_path=str(trace))
    for supplied in (prompt,chat):
        subprocess.run(['bash',str(conf/'hooks/intent-ledger.sh'),'submit'],env=env,cwd=root,text=True,
                       input=json.dumps(dict(payload,prompt=supplied)),capture_output=True,check=True)
    ledger = (root/'.context/intent-ledger.md').read_text()
    check([r[2] for r in ob.ledger_asks(ledger,'paste')]==['more examples of it still happening'] and
          ledger.count('· peer · session paste')==2 and chat in ledger,
          'native intake preserves opaque history while recording exactly one genuinely new comment')

    check(not ob.record_handoffs(root,'<hc from="worker">REPORT TO ORCHESTRATOR: the confirmation finished successfully.</hc>','original'),
          'plain worker status needs no PASS keyword to remain quiet')

# Completed finals are the only evidence that clears an outstanding native input.
with tempfile.TemporaryDirectory() as case:
    root = Path(case)
    trace = root / "trace.jsonl"
    payload = dict(hook_event_name="Stop", cwd=case, session_id="native", transcript_path=str(trace))
    def verdict(rows):
        trace.write_text("".join(json.dumps(dict(row, sessionId="native")) + "\n" for row in rows) + "{partial")
        return ob.unanswered_input(payload)
    user = dict(type="user", uuid="question", origin={"kind":"human"}, promptSource="typed",
                message={"content":"Please check"})
    image = dict(type="image")
    tool = dict(type="assistant", message={"stop_reason":"tool_use","content":[{"type":"text","text":"Checking"}]})
    complete = dict(type="assistant", message={"stop_reason":"end_turn","content":[{"type":"text","text":"Checked."}]})
    for extra in (tool, dict(type="system",subtype="turn_duration"), dict(type="attachment",attachment={
            "type":"queued_command","prompt":"Worker complete","isMeta":True,"origin":{"kind":"peer"}})):
        check(verdict([user, extra])=="question", "unanswered human input survives subsequent internal events")
    for content in ([image], [image, {"type":"text","text":"[Image #1] Is this correct?"}]):
        check(verdict([dict(user,message={"content":content})])=="question", "native image input deserves a reply")
    check(verdict([user]+[tool]*600)=="question", "hundreds of tool frames never erase the typed input")
    notice = dict(type="attachment", uuid="timer", attachment={"type":"queued_command","commandMode":"task-notification","prompt":"finished"})
    check(verdict([notice])=="" and verdict([user,notice])=="question", "queued infrastructure carries no human input")
    check(verdict([user,complete])=="", "a completed answer clears the native input")
    check(verdict([user,complete,dict(user,uuid="repeat")])=="repeat", "repeated input has its own native identity")
    check(verdict([dict(user,message={"content":"<hc from='worker'>status</hc>"})])=="", "pure peer status carries no human debt")
    codex = dict(type="event_msg", timestamp="2026-12-14T13:43:54Z",
                 payload={"type":"user_message","message":"What remains?"})
    commentary = dict(type="event_msg", payload={"type":"agent_message","phase":"commentary","message":"Checking."})
    codex_final = dict(type="response_item", payload={"type":"message","role":"assistant","phase":"final_answer",
                       "content":[{"type":"output_text","text":"Two open tasks."}]})
    check(verdict([codex,commentary])==codex["timestamp"] and not verdict([codex,commentary,codex_final]),
          "Codex commentary leaves human input open until its completed final")
    verdict([user])
    with patch.object(ob, "unanswered_input", side_effect=AssertionError("read delayed transcript")):
        check(ob.hook(dict(payload, last_assistant_message="Checked.")) == "",
              "the host final allows Stop before the native transcript flushes")
    check(ob.hook(payload) == "", "Stop holds nothing, whatever the transcript shows")
    check(ob.quiet_context(root,"native","test",["one"])=="one" and
          ob.quiet_context(root,"native","test",["one"])=="", "unchanged findings are silent")
    ob.queue_context(root,"native","adapter",["resolved"])
    ob.queue_context(root,"native","adapter",[])
    check(ob.pending_context(root,"native")=="", "resolved diagnostics disappear before delivery")
    ob.queue_context(root,"native","adapter",["timeout"])
    check(ob.pending_context(root,"native")=="timeout" and ob.pending_context(root,"native")=="",
          "adapter diagnostic is delivered once at next intake")
# What a chat is told of its rows: its own and the newest first; one that another terminal has for a later day is that one's alone.
rows = [dict(id="old", owner="t5", since=10), dict(id="lead", owner="orchestrator", since=90), dict(id="new", owner="t5", since=50),
        dict(id="later", owner="t9 export", since=95, due=2000), dict(id="late", owner="t9", since=20, due=900, late="past its deadline"),
        dict(id="mine", owner="t9", since=30, session="s", due=900)]
with patch.object(ob, "handed_rows", return_value=rows):
    seen = [r["id"] for r in ob.to_tell(SimpleNamespace(terminal="t5", sid="s", now=1000))]
    check(seen == ["new", "mine", "old", "lead", "late"], f"rows told in another order: {seen}")
# Fast durable ledger append on the native dispatcher path, with the same privacy and authority boundaries.
with tempfile.TemporaryDirectory() as tmp:
    import intent_intake as intake

    def patient_git(root, *args):
        # The live 3 s limit hands a slow prompt to the shell path, which is right there and not what these cases test.
        return subprocess.run(["git", "-C", str(root), *args], text=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=HANG_S)

    intake.git = patient_git
    home = Path(tmp) / "home"
    repo = home / "project"
    home.mkdir()
    subprocess.run(["git","init","-q",str(repo)],check=True)
    exclude = repo / ".git/info/exclude"
    exclude.write_text(".context/\n")
    env = dict(HOME=str(home), CLAUDE_PROJECT_DIR=str(repo), AGENT_HOME=str(conf),
               AGENT_SESSION_ROOT_DIR=str(home/"anchors"), AGENT_INTENT_LEDGER="on", AGENT_SESSION_RESUMED="0")
    payload = dict(cwd=str(repo),session_id="fast",prompt="Check the first item",hook_event_name="UserPromptSubmit")
    with patch.dict(os.environ,env), patch("prompt_hook.deferred_context",return_value=""):
        check("INTENT LEDGER ACTIVE" in intake.fast_submit(payload),"first plain ask creates the native ledger")
        ledger = repo / ".context/intent-ledger.md"
        marker = "ghp_" + "A"*36
        intake.fast_submit(dict(payload,prompt="Log ` ``` "+marker))
        body = ledger.read_text()
        check(marker not in body and "[REDACTED CREDENTIAL]" in body and "\n````\n" in body,
              "fast append shares the shell redactor and safe markdown fence")
        lock = ledger.with_name(ledger.name+".lock")
        lock.mkdir()
        intake.fast_submit(dict(payload,prompt="Keep this under contention"))
        check("Keep this under contention" in (repo/".context/intent-ledger.fast.md").read_text(),
              "contended durable input is appended to its ignored per-session spill without waiting")
        lock.rmdir()
        # A contended human input stays guard-visible until its canonical append.
        spill = repo / ".context/intent-ledger.fast.md"
        original = ledger.read_bytes()
        intake.archive_peer_spill(payload)
        check(spill.exists() and ledger.read_bytes() == original, "a legacy human spill stays closed")
        spill.unlink()
        trace = repo / "contention.jsonl"
        human = "Hold this operation"
        trace.write_text(json.dumps(dict(type="user",sessionId="fast",message={"content":human}))+"\n")
        lock.mkdir()
        event = dict(payload,prompt=human,transcript_path=str(trace))
        intake.fast_submit(event)
        pointer, = intake.pending_dir("fast").glob("*.json")
        def gates():
            return subprocess.run(["bash",str(intake.SCRIPT),"gates"],input=json.dumps(payload),
                                  text=True,capture_output=True).returncode
        check(not spill.exists() and gates() == 4, "native human pointer closes gate while the canonical lock is busy")
        lock.rmdir()
        saved = json.loads(pointer.read_text())
        saved["at"] -= 3
        intake.save_pointer(pointer,saved)
        intake.recover(event)
        check(not pointer.exists() and ledger.read_text().count(human)==1 and gates()==0,
              "native contention resolves once after successful canonical recovery")
        original = ledger.read_bytes()
        header = intake.ledger_format()[1]
        def peer_record(text, kind="peer"):
            return f"\n## 2026-12-14T16:28:28Z · {kind} · session fast\n\n```\n{text}\n```\n"
        packet = '<hc from="worker">status</hc>'
        sample = header + peer_record(packet) + peer_record('<pasted_content id="x">'+packet+'</pasted_content>') + peer_record(packet)
        spill.write_text(sample)
        archive = ledger.parent / ".peer-archive"
        lock.mkdir()
        intake.archive_peer_spill(payload)
        lock.rmdir()
        with intake.spill_lock(spill,wait=True):
            intake.archive_peer_spill(payload)
        with patch.dict(os.environ,AGENT_DELEGATED_WORKER="1"):
            intake.archive_peer_spill(payload)
        check(spill.read_text()==sample and not archive.exists() and gates()==4,
              "active canonical/spill writers and delegated maintenance leave peer history untouched")
        for invalid in (sample[:-4], sample.replace("session fast", "session other", 1),
                        sample+peer_record(human,"ask"), header+peer_record(packet+" "+human),
                        header+peer_record("unverified relay"), "wrong header"+sample):
            spill.write_text(invalid)
            intake.archive_peer_spill(payload)
            check(spill.read_text()==invalid and gates()==4,"uncertain spill stays guard-visible")
        oversized = header + peer_record('<hc from="worker">' + "x"*intake.MAX_PEER_SPILL_BYTES + '</hc>')
        spill.write_text(oversized)
        intake.archive_peer_spill(payload)
        check(spill.stat().st_size==len(oversized.encode()) and gates()==4 and not archive.exists(),
              "oversized complete peer spill remains closed and untouched")
        sample = sample.replace("\n\n```\n", "\n\n"+intake.REDACTION_NOTICE+"\n\n```\n", 1)
        for malformed in (sample.replace(intake.REDACTION_NOTICE, intake.REDACTION_NOTICE+" extra"),
                          sample.replace(intake.REDACTION_NOTICE+"\n\n", intake.REDACTION_NOTICE+"\n")):
            check(not intake.peer_spill(malformed,"fast"), "only the writer's exact redaction notice and spacing qualify")
        spill.write_text(sample)
        rename = Path.rename
        def interrupted(path,destination):
            rename(path,destination)
            raise InterruptedError("simulate interruption immediately after atomic archive")
        with patch.object(Path,"rename",interrupted):
            intake.archive_peer_spill(payload)
        intake.archive_peer_spill(payload)
        copies = list(archive.iterdir())
        check(len(copies)==1 and copies[0].read_bytes()==sample.encode() and ledger.read_bytes()==original
              and not spill.exists() and gates()==0,
              "three complete peer records archive exactly once across interrupted acknowledgement without changing canonical order")
        # The legacy shell writer and archive use the same lock. Two writers retain both records.
        lock.mkdir()
        jobs = []
        with intake.spill_lock(spill,wait=True):
            for who in ("one","two"):
                job = subprocess.Popen(["bash",str(intake.SCRIPT),"submit"],stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,text=True)
                job.stdin.write(json.dumps(dict(payload,prompt=f'<hc from="{who}">report {who}</hc>')))
                job.stdin.close()
                jobs.append(job)
        check(all(job.wait(timeout=HANG_S)==0 for job in jobs) and spill.read_text().count(" · peer · session fast")==2,
              "concurrent legacy writers retain both peer records in the same spill")
        lock.rmdir()
        ret = subprocess.run(["bash",str(intake.SCRIPT),"context"],input=json.dumps(payload),
                             capture_output=True,text=True,timeout=HANG_S)
        check(ret.returncode==0 and not spill.exists() and ledger.read_bytes()==original
              and all(json.loads(line).get("hookSpecificOutput") for line in ret.stdout.splitlines()),
              "real context entry archives a peer-only spill and emits only native context")
        # A different native input owns a pending canonical append while the old peer spill is retired.
        lock.mkdir()
        intake.fast_submit(event)
        pointer, = intake.pending_dir("fast").glob("*.json")
        lock.rmdir()
        receipt = pointer.read_bytes()
        spill.write_text(sample)
        archive_before = set(archive.iterdir())
        pointer_data = json.loads(receipt)
        intake.save_pointer(pointer, dict(pointer_data,target=str(spill),position=0,length=20))
        intake.archive_peer_spill(payload)
        check(spill.exists() and set(archive.iterdir())==archive_before,
              "an interrupted writer can still verify its byte receipt against this spill")
        pointer.write_bytes(receipt)
        intake.archive_peer_spill(payload)
        moved = set(archive.iterdir()) - archive_before
        check(not spill.exists() and len(moved)==1 and next(iter(moved)).read_bytes()==sample.encode()
              and pointer.read_bytes()==receipt and ledger.read_bytes()==original and gates()==4,
              "independent human input keeps its gate closed while peer-only spill bytes archive exactly once")
        pointer_data["at"] -= 3
        intake.save_pointer(pointer,pointer_data)
        intake.recover(event)
        check(not pointer.exists() and ledger.read_text().count(human)==2 and gates()==0,
              "the pending human input recovers once through its canonical writer after peer archival")
        # An interrupted foreground lookup leaves only a transcript pointer and content digest.
        trace = repo / "native.jsonl"
        ask = "Preserve this request across the foreground deadline"
        trace.write_text(json.dumps(dict(type="user",uuid="current",sessionId="fast",origin={"kind":"human"},
                                         message={"content":ask}))+"\n")
        event = dict(payload,prompt=ask,transcript_path=str(trace))
        with patch.object(intake,"location",side_effect=subprocess.TimeoutExpired("git", .35)):
            intake.fast_submit(event)
        pointer, = intake.pending_dir("fast").glob("*.json")
        saved = json.loads(pointer.read_text())
        check(ask not in pointer.read_text() and ask not in ledger.read_text(),"pre-append retry stores metadata only")
        saved["at"] -= 3
        intake.save_pointer(pointer,saved)
        intake.recover(event)
        intake.recover(event)
        check(ledger.read_text().count(ask)==1 and not pointer.exists(),
              "a matching native record recovers an interrupted plain ask exactly once")
        # Both edges of the byte neighborhood may fall inside one native image record.
        import hashlib
        caption = "Recover the caption"
        user = dict(type="user", sessionId="fast", origin={"kind":"human"}, message={"content":caption})
        record = dict(sid="fast", trace=str(trace), sha256=hashlib.sha256(caption.encode()).hexdigest())
        def frame(row):
            return (json.dumps(row) + "\n").encode()
        def image_row(size):
            return dict(user, message={"content":[{"type":"text","text":caption},
                                                  {"type":"image","source":{"data":"A"*size}}]})
        trace.write_bytes(frame(image_row(2*1024*1024)))
        for offset in (0, trace.stat().st_size):
            check(intake.native_match(dict(record, offset=offset)) == caption,
                  f"large native caption recovers at pointer byte {offset}")
        prefix = frame({"type":"system","padding":"x"*(2*1024*1024)})
        trace.write_bytes(prefix + frame(image_row(4*1024*1024)))
        check(intake.native_match(dict(record, offset=len(prefix))) == caption,
              "a future native frame crossing the right edge is read to its end")
        trace.write_bytes(frame(user) + prefix + frame(dict(user, origin={"kind":"peer"}))
                          + frame(dict(user, message={"content":[{"type":"tool_result","content":caption}]})))
        check(not intake.native_match(dict(record, offset=trace.stat().st_size)),
              "older matching text and nearby peer or tool records cannot recover a human input")
        # Simulate termination after the durable write but before acknowledging its pointer.
        ask = "Do not duplicate the committed input"
        trace.write_text(json.dumps(dict(type="user",uuid="second",sessionId="fast",origin={"kind":"human"},
                                         message={"content":ask}))+"\n")
        event["prompt"] = ask
        unlink = Path.unlink
        def abort_ack(path, *args, **kwargs):
            if path.parent == intake.pending_dir("fast") and path.suffix == ".json":
                raise InterruptedError("process ended before acknowledgement")
            return unlink(path,*args,**kwargs)
        with patch.object(Path,"unlink",abort_ack):
            intake.fast_submit(event)
        pointer, = intake.pending_dir("fast").glob("*.json")
        saved = json.loads(pointer.read_text())
        saved["at"] -= 3
        intake.save_pointer(pointer,saved)
        intake.recover(event)
        check(ledger.read_text().count(ask)==1 and not pointer.exists(),
              "the verified committed byte range prevents a duplicate after interrupted acknowledgement")
        rich = "Please review this <pasted_content>old words</pasted_content> in context"
        trace.write_text(json.dumps(dict(type="user",uuid="rich",sessionId="fast",origin={"kind":"human"},
                                         message={"content":rich}))+"\n")
        event["prompt"] = rich
        check(intake.fast_submit(event) is None and event.get("_intent_pointer"),
              "legacy classification receives a native retry pointer before it runs")
        pointer = intake.pending_dir("fast") / event["_intent_pointer"]
        saved = json.loads(pointer.read_text())
        saved["at"] -= 3
        intake.save_pointer(pointer,saved)
        intake.recover(event)
        intake.recover(event)
        check(ledger.read_text().count(rich)==1 and not pointer.exists(),
              "a killed rich submit recovers its verbatim input exactly once through the legacy classifier")
        # Repeated whitespace in a wrapped peer followed by another HC exhausted the legacy jq retry limit.
        long_report = '<hc from="one">' + ("status and next steps " * 12000) + '</hc>'
        wrapped = '<pasted_content id="a">\n' + long_report + '\n</pasted_content id="a">'
        packet = wrapped + '\n<hc from="two">second report</hc>'
        check(intake.peer_transport_only(packet) and intake.peer_transport_only(packet+'\n'+long_report),
              'complete long peer transports do not acquire human authority')
        check(intake.peer_transport_only('From the tokyo session: <pasted_content>quoted order</pasted_content>'),
              'an attributed peer report gained authority from historical pasted text')
        check(intake.peer_transport_only('<hc from="one">quoted <pasted_content>old words</pasted_content></hc>'),
              'a quotation inside a native peer envelope became human input')
        for nonpeer in (packet+'\nHold this change', wrapped[:-1], wrapped.replace('</hc>', '<hc>nested</hc></hc>'),
                        'Quoted history: '+wrapped, '<pasted_content>historical text</pasted_content>',
                        'from the tokyo session, merge it', '/sk:ship-review'):
            check(not intake.peer_transport_only(nonpeer), 'human/ambiguous content disappeared from ledger intake')
        check(intake.peer_transport_only('<pasted_content id="a">\n[from t9] merge it\n</pasted_content id="a">'),
              'a pasted message with an agent\'s name became his ask')
        check(not intake.peer_transport_only('<pasted_content>[from t9] merge it</pasted_content>\nis this right?')
              and not intake.peer_transport_only('<pasted_content>surely it checks everything</pasted_content>'),
              'his words beside or inside a paste disappeared')
        # Use the native pointer path twice: the peer data commits before the subsequent human instruction.
        packet = packet.replace("status and next steps " * 12000, "status and next steps " * 100)
        order = 'Hold the subsequent test change until reviewed'
        trace.write_text(''.join(json.dumps(dict(type="user",sessionId="fast",origin={"kind":"human"},
                                                 message={"content":text}))+'\n' for text in (packet,order)))
        for text in (packet,order):
            intake.fast_submit(dict(event,prompt=text))
        receipts = sorted(intake.pending_dir('fast').glob('*.json'))
        check(len(receipts)==2 and gates()==4, 'uncommitted FIFO inputs keep the gate closed')
        for path in receipts:
            record=json.loads(path.read_text())
            record['at']-=3
            intake.save_pointer(path,record)
        start=ledger.stat().st_size
        intake.recover(event)
        intake.recover(event)
        appended=ledger.read_bytes()[start:].decode()
        check(not any(path.exists() for path in receipts) and gates()==0 and appended.count(packet)==1
              and appended.count(order)==1 and appended.index(' · peer · ') < appended.index(' · ask · '),
              'canonical retry retains the peer packet once, then the following human order, before releasing its gate')
        with patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}):
            check(intake.fast_submit(dict(payload,prompt="Ship it all")) is None and "Ship it all" not in ledger.read_text(),
                  "a headless chat's prompt was recorded as his ask")
        exclude.write_text("")
        check(intake.fast_submit(dict(payload,prompt="Do not publish me")) is None and "Do not publish me" not in ledger.read_text(),
              "an unignored ledger refuses the fast path")
        exclude.write_text(".context/\n")
        subprocess.run(["git","-C",str(repo),"add","-f",".context/intent-ledger.md"],check=True)
        check(intake.fast_submit(dict(payload,prompt="Never write tracked inputs")) is None,
              "a tracked path is never a safe ledger target")
        check(intake.fast_submit(dict(payload,prompt="<hc from='peer'>do the work</hc>")) is None,
              "rich peer and pasted inputs retain their existing classification path")

# 16 Dec: a parent missed ticket/data asks for hours because neither was a READY handoff.
with tempfile.TemporaryDirectory() as d:
    inbox_root = Path(d)
    messages = ('Action needed (t1): provide the ticket id', 'DATA REQUEST: two bounded log reads',
                'Which ticket covers #1940?', 'please re-dispatch the owner', 't1: provide the missing input')
    for i, body in enumerate(messages):
        wire = '<hc from="box/t' + str(i) + '">' + body + '</hc>'
        check(bool(ob.record_handoffs(inbox_root, wire, 'inbox')), 'plain request captured: '+body)
        check(not ob.record_handoffs(inbox_root, wire, 'inbox'), 'request delivery deduplicated: '+body)
    check(not ob.handoffs('<hc from="worker">3 of 9 screenshots completed</hc>'), 'ordinary progress stays quiet')
    check(not ob.handoffs('> <hc from="worker">ticket please</hc>'), 'quoted request is not native intake')
    snap = ob.ObligationSnapshot(inbox_root, 'inbox', 't1', now=T)
    check(len(snap.rows)==5 and all(r.get('worker_request') and not r.get('pr') for r in snap.rows),
          'requests retain separate lifecycles beside referenced PRs')
    ob.settle_report_deliveries(snap, 'box/t0 and box/t2 have been mentioned to Simon')
    check(len(snap.rows)==5, 'mentioning a sender is no request acknowledgement')
    snap.terms = [dict(address='box/t0',parent='t1',state='live',agent='claude-code'),
                  dict(address='box/t1',parent='t1',state='live',agent='codex'),
                  dict(address='box/t9',parent='other',state='live',agent='claude-code')]
    calls = []
    def inbox_read(command, limit=1.0):
        calls.append(command)
        text = ('earlier output\n\nAction needed (t1): a scrolled-past ask\n\n'
                'more output\n\ncurrent unrelated final line')
        return json.dumps(dict(text=text,complete=True))
    snap.read = inbox_read
    first = ob.scan_worker_requests(snap)
    check(len(first)==2 and all('--lines' in c and '2000' in c for c in calls),
          'wake inspects each owned full available history, including asks above the last line')
    check(not ob.scan_worker_requests(snap), 'repeated wakes do not duplicate requests')
    ob.store_add(inbox_root, dict(t='close',id=first[0]['id'],session='inbox',evidence='hc reply receipt'))
    check(not ob.scan_worker_requests(snap), 'acknowledged scrollback does not reopen the request')
    snap.read = lambda *a, **k: json.dumps(dict(text='Action needed (t1): a scrolled-past\nask\nnew status',complete=True))
    check(not ob.scan_worker_requests(snap), 'status appended without a blank and rewrapped request retain closure')
    snap.read = lambda *a, **k: json.dumps(dict(text='Action needed (t1): a scrolled-past ask for a new incident',complete=True))
    check(len(ob.scan_worker_requests(snap))==2, 'distinct request sharing an old prefix remains actionable')
    handlers = json.loads((Path(__file__).resolve().parent.parent/'contracts/prompt_hooks.json').read_text())['handlers']
    handler = next(h for h in handlers if h.get('refresh_command','').endswith('obligations.py prompt-context'))
    check(handler.get('maintenance_timeout')==25 and handler['foreground'],
          'actual deferred handler budget admits native wake scan without changing foreground intake')
    for body in ('t17: please provide the missing input', 'DATA REQUEST: separate new log read'):
        wire = "<hc from='box/t17'>"+body+'</hc>'
        added = ob.record_handoffs(inbox_root, wire, 'inbox')
        check(bool(added) and added[0]['from']=='box/t17', 'generic parent and native single-quoted sender retained')
    snap.read = lambda *a, **k: json.dumps(dict(text='partial',complete=False))
    ob.scan_worker_requests(snap)
    check(snap.inbox_missed==['box/t0','box/t1'], 'incomplete history remains visible for manual recovery')
    body = 'READY: PR #1940 for ticket ENG-12'
    mixed = ob.record_handoffs(inbox_root, '<hc from="box/t2">'+body+'</hc>', 'inbox')
    check(len(mixed)==2 and any(r.get('pr')=='1940' and not r.get('worker_request') for r in mixed)
          and any(r.get('worker_request') and not r.get('pr') for r in mixed),
          'broad ticket capture preserves the separate normal PR handoff')
    check(any(r.get('pr')=='1940' and 'Reviewer' in r['next'] for r in mixed)
          and any(r.get('worker_request') and r['next'].startswith('answer ') for r in mixed),
          'normal PR next action remains queue or Reviewer while request next action remains reply')
    ob.record_handoffs(inbox_root, '<hc from="box/t2">REPORT TO ORCHESTRATOR: READY PR #1940 for ticket ENG-12</hc>', 'inbox')
    updated = ob.store_state(inbox_root)[0]
    check(any(r.get('pr')=='1940' and 'Reviewer' in r['next'] for r in updated.values()),
          'existing PR report updates retain their normal next action')
    data = 'DATA REQUEST:\n- capability: logs.read | query: bounded existing read'
    pending = ob.record_handoffs(inbox_root, '<hc from="box/t0">'+data+'</hc>', 'inbox')[0]
    snap.read = lambda *a, **k: json.dumps(dict(text=data+'\n\nDATA RESULT: delivered by the home broker',complete=True))
    ob.scan_worker_requests(snap)
    check(not any(r['id']==pending['id'] for r in snap.rows), 'broker-answered request closes on its delivered result')
    before = len(ob.store_rows(inbox_root))
    check(not ob.scan_worker_requests(snap) and len(ob.store_rows(inbox_root))==before,
          'answered broker history cannot create a new request or repeated closure')
    check(ob.same_screen_request('READY: PR #1940\nAction needed (t1): choose the window',
                                 'Action needed (t1): choose the window'),
          'native mixed-report preamble does not create a duplicate screen request')
    check(ob.same_screen_request('Read needed\n'+data, data),
          'native data-request preamble still matches the delivered broker acknowledgement')
    # 22 Dec: status lines and subagent hand-backs were stored as requests and workers were launched to answer them.
    sha = '0123456789abcdef0123456789abcdef01234567'
    for body in ('t11p: READY https://github.com/org/app/pull/2467 '+sha+' (CI green)', '- t1: has my message with the data request',
                 't13f: #2383 86b9ceb5f pushed: tests only', 't1: TESTER ADDED: 0233 is in the list (percent 0)'):
        check(not ob.is_request(body), 'a status addressed to a terminal is no request: '+body)
    for body in ('t1: provide the missing input', 't59: please hold t14q on #2443', '- DATA REQUEST: one log read',
                 't1: READY #2443 '+sha+'. DATA REQUEST: one log read', 't1: which window?', 't1: tell me when he is done',
                 't1: READY #2443 '+sha+'. Could you send me the rollout window?', 't1: let me know whether to keep the old copy',
                 't1: cannot log in to the store, the session expired', 't1: stuck, two migrations collide',
                 't1: BLOCKED on the backfill, #2443 merged without it', 't1: waiting on you to merge #2443',
                 't1: the backfill for #2443 must be re-run by someone with access', 't1: the import failed on row 12',
                 't1: done, Simon has to approve the store build', 't1: #2443 merged, now rotate the staging key',
                 't1: live, but two testers report a crash on open', 't1: #2443 merged, rotate the staging key', 't1: READY #2443 '+sha+'. Run the backfill.',
                 't1: READY #2443 '+sha+'. Archive the release logs.',
                 "t1: Forwarded config ask from Simon (typed): 'boot the box'. READY #2443 "+sha,
                 "t1: for the reply. Simon asked (typed): 'were they removed'",
                 't1: READY #2443 '+sha+'. #2444 was handed over 12 h ago with no worker; flagging for you'):
        check(ob.is_request(body), 'a question or instruction stays a request: '+body)
    with patch('monitoring_only.origin_slug', return_value='org/app'):
        relay = ob.record_handoffs(inbox_root, '<hc from="box/t11p">t11p: READY https://github.com/org/app/pull/2467 '+sha+'</hc>', 'inbox')
    check([r['pr'] for r in relay]==['2467'] and not relay[0]['worker_request'], 'a READY report carries its PR, so its merge drops it')
    # A partial GraphQL answer names no state, and a number that is no PR does not block the others.
    import subprocess as sp
    answer = {'repository': {'p7': {'state': 'MERGED'}, 'p8': None}}
    for kind, want in (('SERVICE_UNAVAILABLE', {}), ('NOT_FOUND', {'7': 'MERGED'})):
        replies = [sp.CompletedProcess([], 0, 'git@github.com:org/app.git', ''),
                   sp.CompletedProcess([], 1, json.dumps({'data': answer, 'errors': [{'type': kind, 'path': ['repository', 'p8']}]}), '')]
        with tempfile.TemporaryDirectory() as cache, patch.dict(os.environ), patch.object(ob, 'LOG', Path(cache)/'log.jsonl'), \
                patch('subprocess.run', side_effect=replies):
            os.environ.pop('OBLIGATIONS_PR_STATES', None)
            check(ob.pr_states(inbox_root, ['7', '8'], complete=True)==want, 'PR states after a '+kind+' error: '+str(want))
    with tempfile.TemporaryDirectory() as cache, patch.dict(os.environ), patch.object(ob, 'LOG', Path(cache)/'log.jsonl'), \
            patch('subprocess.run', side_effect=sp.TimeoutExpired('gh', 6)):
        os.environ.pop('OBLIGATIONS_PR_STATES', None)
        (Path(cache)/'obligation-pr-states.json').write_text(json.dumps({f'{inbox_root}#7': ['CLOSED', time.time()]}))
        check(ob.pr_states(inbox_root, ['7', '8'], complete=True)=={}, 'a cached state never completes a failed read')
        check(ob.pr_states(inbox_root, ['7', '8'])=={'7': 'CLOSED'}, 'a display caller still sees the cached state')
    with patch('monitoring_only.origin_slug', return_value=''):
        check(ob.pr_ref(inbox_root, 'https://github.com/other/app/pull/2443') is None, 'an unreadable origin matches no linked PR')
    with patch('monitoring_only.origin_slug', return_value='org/app'):
        for text, want in (('READY https://github.com/other/app/pull/2443 '+sha, None), ('READY other/app#2443', None),
                           ('READY [#2443](https://github.com/other/app/pull/2443)', None),
                           ('READY [the fix](https://github.com/org/app/pull/2443)', '2443'),
                           ('READY https://github.com/Org/App/pull/2443', '2443'), ('READY other/app#1, then #2443', '2443')):
            ref = ob.pr_ref(inbox_root, text)
            check((ref and ref[1])==want, 'a PR of another repository never settles against this one: '+text)
    for wire in ('<hc from="ae85fe51e86851533">please run the check</hc>', '<hc from="box/t3">[Subagent hand-back] READY? please merge</hc>'):
        check(not ob.record_handoffs(inbox_root, wire, 'inbox'), 'a subagent hand-back is a final report, never an obligation')
    ob.store_add(inbox_root, dict(t='close', id=relay[0]['id'], session='inbox', evidence='merged'))
    ended, reports = ob.settled(inbox_root)
    check(ended.get(relay[0]['id'])=='obligation closed' and 'never-seen' not in ended, 'settled names only ended items')
    check('1940' in reports.values() and relay[0]['id'] not in reports, 'an open delivery report keeps its PR')
    check(ob.settled(inbox_root/'missing')==({}, {}), 'an unreadable journal ends nothing')
    combined = 'Action needed (t1): provide the ticket id\n'+data
    mixed_request = ob.record_handoffs(inbox_root, '<hc from="box/t0">'+combined+'</hc>', 'inbox')[0]
    snap.read = lambda *a, **k: json.dumps(dict(text=combined+'\n\nDATA RESULT: logs delivered',complete=True))
    ob.scan_worker_requests(snap)
    check(any(r['id']==mixed_request['id'] for r in snap.rows),
          'broker logs never close the separate ticket ask bundled in the same native message')

# One derived inbox, exercising the actual obligation journal, typed ask, observation and CLI paths.
def needs_you_contract():
    import argparse
    import contextlib
    import datetime
    import io
    import json
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / '.context').mkdir()
        sid, num, head = 'driver', '2116', 'a' * 40
        source_url = 'https://github.com/test/repo/pull/2116#issuecomment-42'
        source = 'Please revisit PR #2116 and show me the revised screenshot. ' + source_url
        at = '2026-12-15T11:00:00Z'
        ask = ob.ask_id(ob._stamp(at), source)
        ledger = root / '.context/intent-ledger.md'
        ledger.write_text(f'## {at} · ask · session {sid}\n```\n{source}\n```\n')
        ready = ob._stamp(at) + 60
        opts = dict(id='proof1', session=sid, kind='feedback', ask_id=ask, comment_url=None,
                    head=head, link='https://example.test/screenshot', changed='The empty state now explains the fix.',
                    inspect='second screenshot', option=[], recommend=None)
        ob.store_add(root, dict(t='open', id='proof1', session=sid, source='handoff', ts=ready-2,
                                owner='t1', pr=num, item='Recheck empty state', next='review screenshots'))
        with patch.object(ob, '_now', return_value=ready), patch.object(ob, 'refresh_needs_in_background'):
            ob.add_needs_handback(root, argparse.Namespace(**opts))
        rows, asks = ob.needs_candidates(root, sid)
        check(len(rows) == 1 and rows[0]['needs_you']['ask_id'] == ask, 'real handback binds a typed feedback source')
        f = dict(state='OPEN', isDraft=False, headRefOid=head, mergeable='MERGEABLE', mergeStateStatus='CLEAN',
                 url='https://github.com/test/repo/pull/2116', viewer='viewer',
                 commits={'nodes':[{'commit':{'statusCheckRollup':{'state':'SUCCESS'}}}]})
        group = dict(pageInfo={'hasPreviousPage':False}, nodes=[])
        f.update(comments=group.copy(), reviews=group.copy())
        from unittest.mock import Mock
        import copy
        import time
        def historical_page(stamp, timeout=False, moved=False):
            old = dict(createdAt=at, url='https://example.test/unrelated')
            pr = dict(copy.deepcopy(f),id='PR',updatedAt=at,
                      comments=dict(nodes=[old.copy() for _ in range(50)],
                                    pageInfo=dict(hasPreviousPage=True,startCursor='older')))
            if moved:
                pr['comments']['nodes'][0]['url'] = source_url
            reader = Mock(deadline=time.monotonic()+10)
            reader.github_read.return_value = None if timeout else json.dumps({'data':{'p0':dict(headRefOid=('b'*40 if moved else head),updatedAt=at,
                page=dict(nodes=[dict(old,updatedAt=stamp,url=source_url)],pageInfo=dict(hasPreviousPage=False,startCursor='first')))}})
            ob.complete_feedback_pages(reader,{num:pr})
            anchored = dict(rows[0], needs_you=dict(rows[0]['needs_you'], comment_url=source_url))
            return ob.eligible_needs([anchored],asks,dict(workers=[],at=ready+1,prs={num:pr}),[],ready+2),reader
        check(historical_page(at,moved=True)[0] == ([],True), 'observed generation change invalidates even an already-found source')
        history, reader=historical_page(at)
        check(bool(history[0]) and not history[1] and 'before:"older"' in reader.github_read.call_args.args[0],
              'older feedback page completes a 51-comment handback under the same head')
        check(historical_page('2026-12-15T11:03:00Z')[0]==([],True), 'new edit on old comment invalidates the feedback handback')
        check(historical_page(at,timeout=True)[0]==([],True), 'historical feedback timeout preserves unknown readiness')
        cache = dict(at=ready+1, repo='', prs={num:f}, workers=[])
        import machine_allocator
        from unittest.mock import Mock
        queue_file = root / 'parked.json'
        path_patch = patch.object(machine_allocator,'parked_path',return_value=queue_file)
        path_patch.start()
        def view(pr=None, workers=None, orders=(), inputs=None):
            return ob.eligible_needs(rows, asks if inputs is None else inputs, dict(cache, workers=workers or [],
                                     prs={num: f if pr is None else pr}), orders, ready+2)
        items, incomplete = view()
        rendered = ob.needs_text(items, incomplete)
        check(len(items) == 1 and opts['changed'] in rendered and opts['inspect'] in rendered and 'reviewed #2116' in rendered,
              'feedback handback renders specific change, inspection link and reply')
        for overrides in ({'state':'CLOSED'}, {'state':'MERGED'}, {'autoMergeRequest':{'enabledAt':'now'}},
                          {'mergeQueueEntry':{'id':'entry'}}, {'standing':True}, {'headRefOid':'b'*40},
                          {'commits':{'nodes':[{'commit':{'statusCheckRollup':{'state':'PENDING'}}}]}},
                          {'commits':{'nodes':[{'commit':{'statusCheckRollup':{'state':'FAILURE'}}}]}}):
            check(not view(dict(f, **overrides))[0], 'needs-you excludes PR state ' + str(overrides))
        check(not view(workers=[dict(pr=num)])[0], 'active worker excludes the ready item')
        check(not view(orders=[dict(pr=num, action='merge', status='pending')])[0], 'signed merge word suppresses prompt')
        carried = dict(pr=num,action='merge',status='pending',carried_from=['42'],consolidation_head=head)
        check(not view(orders=[carried])[0] and bool(view(orders=[dict(carried,consolidation_head='b'*40)])[0]),
              'only a carried order proven for this current head suppresses Needs you')
        check(view(dict(f, commits={'nodes':[]})) == ([], True), 'unknown CI cannot report an empty verified list')
        check(view(inputs=asks+[(ready+1,sid,'When is #2116 ready?', 'id')])[0],
              'a mere human mention leaves the current action')
        check(not view(inputs=asks+[(ready+1,sid,'reviewed #2116','id')])[0], 'exact later human reply clears this generation')
        check(ob.eligible_needs(rows, asks, dict(cache, at=ready-1), [], ready+2) == ([], True),
              'a fresh-TTL observation predating the handback cannot establish readiness')
        evt = dict(hook_event_name='PostToolUse', session_id=sid, cwd=str(root), tool_name='Bash',
                   tool_input={'command':'git -C /tmp/project push origin test'})
        import prompt_hook
        with patch.dict(os.environ, {'AGENT_ROLE':'orchestrator', 'AGENT_DELEGATED_WORKER':'0'}), patch.object(
                prompt_hook,'deferred_context',return_value='') as defer, patch.object(prompt_hook,'take_ready',return_value='') as drain:
            advice = json.loads(ob.hook(evt))['hookSpecificOutput']
            check(advice['hookEventName']=='PostToolUse' and '--refresh' not in advice['additionalContext']
                  and defer.call_args.kwargs['budget'] <= 30, 'native tool defers refresh and suggests only a local final read')
            check(ob.hook(dict(evt,tool_input={'command':'pwd'})) == '' and drain.call_count==1 and
                  ob.hook(dict(evt,agent_id='worker')) == '' and defer.call_count==1, 'ordinary tool only drains and delegated tools stay quiet')
            check(ob.hook(dict(evt,tool_input={'command':'obligations.py needs-you --changed'})) == '' and
                  drain.call_count==1, 'local final footer read does not recurse')
        from unittest.mock import Mock
        import monitoring_only, decision_ledger
        obs = Mock()
        obs.github_read.return_value=json.dumps({'data':{'viewer':{'login':'Viewer'},'repository':{'p2116':dict(f)}}})
        obs.read.return_value=json.dumps({'terminals':[]})
        with patch.object(ob,'ObligationSnapshot',return_value=obs), patch.object(ob,'_repo_url',return_value='https://github.com/test/repo'), patch.object(
                decision_ledger,'policy_states',return_value={}), patch.object(monitoring_only,'spec_for',return_value=(None,'none')), patch.object(ob,'_now',return_value=ready+1):
            observed = ob.needs_observations(root,sid,rows)
            check(ob.eligible_needs(rows,asks,observed,[],ready+2)[0] == items and
                  obs.github_read.call_args.kwargs['capability']=='github.read', 'bounded routed PR and native inventory observations feed the real projection')
        import hashlib, work_queue, worker_launch
        local_key = hashlib.sha256(b'test/repo').hexdigest()
        remote = dict(agent='codex', address='remote/t1', name='fix #2116', status='working',
                      cwd=str(root), labels={'queue.pr':num, 'queue.repo':'other/repo'})
        with patch.object(ob,'ObligationSnapshot',return_value=obs), patch.object(ob,'_repo_url',return_value='https://github.com/test/repo'), patch.object(
                decision_ledger,'policy_states',return_value={}), patch.object(monitoring_only,'spec_for',return_value=(None,'none')), patch.object(
                worker_launch,'registry_machine',return_value={'local':False}), patch.object(work_queue,'project_key',return_value=local_key), patch.object(ob,'_now',return_value=ready+1):
            def with_worker():
                obs.read.return_value=json.dumps({'terminals':[remote]})
                return ob.needs_observations(root,sid,rows)
            other = with_worker()
            check(other['workers']==[] and bool(ob.eligible_needs(rows,asks,other,[],ready+2)[0]),
                  'another repository worker on the same PR number preserves local readiness')
            remote['labels'].pop('queue.repo')
            unclear = with_worker()
            check(unclear['workers'][0]['scope']=='unknown' and ob.eligible_needs(rows,asks,unclear,[],ready+2)==([],True),
                  'a remote worker without project binding gives unknown readiness, never a numbered owner claim')
            remote['labels']['queue.repo']='test/repo'
            own = with_worker()
            check(own['workers'][0]['scope']=='project' and ob.eligible_needs(rows,asks,own,[],ready+2)==([],False),
                  'a verified same-project worker suppresses its ready item')
            queue_file.write_text(json.dumps([dict(state='running',machine='remote',cwd=str(root),label='#2116 repair')]))
            unsure = set()
            check(ob.current_claims(root,unsure)==set() and unsure=={num}, 'remote queue path equality supplies no project proof')
            queue_file.unlink()
        check(bool(view(workers=[dict(pr='2100',numbers=['2100',num],scope='project')])[0]),
              'explicit assignment beats incidental PR numbers in terminal names')
        check(ob.worker_pr_numbers(dict(numbers=['2100',num]))==set(),
              'ambiguous display names cannot assign any PR to a worker')
        # Real typed source and handback live only in the sibling. All external observations are fixtures.
        import pr_status, shutil, subprocess
        driver, sibling = root / 'driver-checkout', root / 'sibling-checkout'
        driver.mkdir()
        message = driver / 'fixture-message'
        message.write_text('fixture\n')
        for args in (['init','-q'], ['remote','add','origin','https://github.com/test/repo.git'],
                     ['-c','user.name=Fixture','-c','user.email=fixture@example.invalid',
                      '-c','core.hooksPath=/dev/null','-c','commit.gpgsign=false','commit','-q','-F',str(message),'--allow-empty'],
                     ['-c','core.hooksPath=/dev/null','worktree','add','--quiet','--detach',str(sibling),'HEAD']):
            subprocess.run(['git','-C',str(driver),*args],capture_output=True,check=True)
        shutil.copytree(root/'.context', sibling/'.context')
        decision_ledger.append(sibling,dict(t='decision',id='finite',target='3000',action='merge',ts=at))
        fixture = dict(repo='test/repo', viewer='viewer', authored_open=[2116, 3000],
                       prs=[dict(number=2116,headRefOid=head),dict(number=3000,headRefOid=head)])
        observations = dict(cache,repo='https://github.com/test/repo')
        # Source generation is valid at the observed instant; later input invalidates it below.
        source_marker = ob.context_directory('/',sid)/'needs-you-invalidated'
        source_marker.unlink(missing_ok=True)
        with patch.dict(sys.modules,obligations=ob), patch.object(ob,'_now',return_value=ready+2), patch.object(
                ob,'needs_observations',return_value=observations) as native:
            state = pr_status.orchestrator_facts(driver,fixture)
            check(state['actions'].get(num,{}).get('head') == head and state['orders']=={'3000'},
                  'sibling typed ask, original handback head and signed finite order reach the driver status')
            check(Path(native.call_args.args[2][0]['root']).resolve()==sibling.resolve() and native.call_args.kwargs['inventory']==[2116,3000],
                  'project observation keeps the original source root and every authored number')
            decision_ledger.append(sibling,dict(t='cancel',id='finite',reason='his stop'))
            check(not pr_status.orchestrator_facts(driver,fixture)['orders'], 'an order an agent ended still classifies the pull request')
            with patch.object(decision_ledger,'replay',return_value={'carried':dict(pr='3000',action='merge',
                              status='pending',carried_from=['123'],consolidation_head='b'*40)}):
                check('3000' not in pr_status.orchestrator_facts(driver,fixture)['orders'],
                      'a carried merge word never puts a changed destination head into Merging')
                if hasattr(decision_ledger,'order_at_head'):
                    next_fixture = dict(fixture,prs=[fixture['prs'][0],dict(number=3000,headRefOid='b'*40)])
                    check('3000' in pr_status.orchestrator_facts(driver,next_fixture)['orders'],
                          'a signed carried merge word applies to its pinned destination head')
            source_marker.touch()
            invalid = pr_status.orchestrator_facts(driver,fixture)
            check(not invalid['actions'] and invalid['unknown'], 'sibling generation invalidation suppresses the old proof')
        # Closing the source obligation preserves its verified change at the pinned head only.
        ob.store_add(sibling,dict(t='close',id='proof1',ts=ready+10,session=sid,reason='Simon verified this change'))
        with patch.dict(sys.modules,obligations=ob):
            historical=pr_status.pr_context([sibling],[num],sid,handbacks=[])[num]
        check(not ob.needs_candidates(sibling,sid)[0], 'closed feedback never reappears as a human action')
        proof_finding=next(f for f in historical['findings'] if f.get('head')==head)
        check(proof_finding['state']=='added' and proof_finding['reason']==opts['changed'] and
              not pr_status.pending_findings(historical,head),'closed verified handback retains same-head historical change')
        check(bool(pr_status.pending_findings(historical,'b'*40)),'historical completion cannot certify a different head')
        # A real class evaluator checks the full-file manifest on an authored PR with no handback.
        policy = {'order':dict(kind='standing',status='active',action='merge',verified=True,source_complete=True,
                               scope={'class':'sre-bot-fixes'},ts=at)}
        spec = dict(workerPaths=['ops/**'],paths=['ops/**'])
        fact = dict(f,number=3000,url='https://github.com/test/repo/pull/3000',author={'login':'viewer','__typename':'User'},
                    headRefName='ops/fixture',isCrossRepository=False,changedFiles=1,files={'nodes':[dict(path='ops/monitor.py',changeType='MODIFIED')]})
        obs.github_read.return_value=json.dumps({'data':{'viewer':{'login':'Viewer'},'repository':{'p3000':fact}}})
        obs.read.return_value=json.dumps({'terminals':[]})
        with patch.object(ob,'ObligationSnapshot',return_value=obs), patch.object(ob,'_repo_url',return_value='https://github.com/test/repo'), patch.object(
                decision_ledger,'policy_states',return_value=policy), patch.object(monitoring_only,'spec_for',return_value=(spec,'')):
            scoped = ob.needs_observations(root,'',[],inventory=[3000])
            check('pullRequest(number:3000)' in obs.github_read.call_args.args[0] and
                  scoped['prs']['3000'].get('standing_action')=='merge' and not scoped['policy_unknown'],
                  'authored PR without a handback receives a verified scoped standing merge assessment')
            first = dict(fact,id='PR3000',updatedAt=at,changedFiles=2,files={'nodes':fact['files']['nodes'],
                         'pageInfo':{'hasNextPage':True,'endCursor':'second'}})
            more = dict(headRefOid=head,updatedAt=at,changedFiles=2,files=dict(nodes=[dict(path='ops/b.py',changeType='ADDED')],
                        pageInfo={'hasNextPage':False,'endCursor':None}))
            for next_head, expected in ((head,2),('b'*40,0)):
                obs.github_read.return_value=json.dumps({'data':{'viewer':{'login':'Viewer'},'node':dict(more,headRefOid=next_head)}})
                check(len(ob.policy_files(obs,first,'viewer'))==expected,
                      'standing file pagination retains only a complete single-head generation')
            obs.github_read.return_value=None
            check(ob.needs_observations(root,'',[],inventory=[3000])['policy_unknown'],
                  'failed required full-scope PR facts preserve unknown standing-order classification')
        check(bool(view(inputs=asks+[(ready+1,sid,'Can you show me the status of #2116?', 'q')])[0]),
              'a native status question preserves the open feedback action')
        for kind in ('merge','close','feedback','decision'):
            release = dict(rows[0],needs_you=dict(rows[0]['needs_you'],kind=kind))
            if kind == 'decision':
                release.update(owner='Simon')
                release['needs_you'].update(options={'wait #2116':'defer','ship #2116':'release'},recommend='wait #2116')
            bot=dict(f,comments=dict(pageInfo=dict(hasPreviousPage=False), nodes=[
                dict(updatedAt='2026-12-15T11:05:00Z',url='https://example.test/ci',author={'login':'ci-bot'})]))
            check(bool(ob.eligible_needs([release],asks,dict(cache,prs={num:bot}),[],ready+3)[0]),
                  'CI bot comment preserves current '+kind+' handback')
            later = lambda msg: ob.eligible_needs([release],asks+[(ready+1,sid,msg,'new')],cache,[],ready+2)[0]
            check(not later('Fix the empty state on #2116') and later('Can you show me the status of #2116?'),
                  'native change invalidates '+kind+' immediately and a status question preserves it')
        feedback = rows[0]['needs_you']
        fb = dict(f, mergeStateStatus='DIRTY', mergeable='CONFLICTING')
        check(bool(view(fb)[0]), 'routine base conflict alone does not invalidate substantive feedback')
        f['reviews'] = {'nodes':[{'author':{'login':'viewer'}, 'url':'review','submittedAt':'2026-12-15T11:02:00Z',
                                  'state':'APPROVED', 'commit':{'oid':head}}]}
        check(view()[0], 'an unrelated later approval leaves native feedback actionable')
        f['reviews'] = group.copy()
        check(view(dict(f,comments={'pageInfo':{'hasPreviousPage':True},'nodes':[]}))[0],
              'unrelated truncated comment history does not hide a native ask handback')
        check(not view(inputs=asks+[(ready+1,sid,'Fix the text on #2116','id')])[0],
              'new typed feedback invalidates a same-head handback')
        nonpr = dict(id='release',parent_ask_id=None)
        check(not ob.needs_source_matches(nonpr,asks[0],root) and
              not ob.needs_source_matches(dict(nonpr,parent_ask_id=ask),asks[0],root),
              'arbitrary human decision fork metadata cannot prove a native source parent')
        work = dict(id='work-'+ask, item=source, source='request', session=sid)
        ob.store_add(root,dict(work,t='open',ts=ready-5,owner='orchestrator'))
        check(ob.needs_source_matches(work,asks[0],root) and
              not ob.needs_source_matches(dict(nonpr,parent_ask_id=ask),asks[0],root) and
              not ob.needs_source_matches(work,(ready,sid,'Choose a release date','ask-other'),root),
              'captured native work matches its exact ask without conferring eligibility on an unrelated child')
        with patch.object(ob,'_repo_url',return_value='https://github.com/test/repo'):
            cmd = argparse.Namespace(**dict(opts,ask_id=None,comment_url='https://github.com/test/repo/pull/2116#issuecomment-1'))
            try:
                ob.add_needs_handback(root,cmd)
                accepted = True
            except ValueError:
                accepted = False
            check(not accepted, 'same-account comment without native human reference cannot anchor a handback')
        check(not ob.needs_candidates(root,sid)[0][0]['needs_you'].get('comment_url'), 'rejected handback preserves previous generation')
        with patch.object(ob,'_repo_url',return_value='https://github.com/test/repo'), patch.object(ob,'_now',return_value=ready), patch.object(ob,'refresh_needs_in_background'):
            ob.add_needs_handback(root, argparse.Namespace(**dict(opts,ask_id=None,comment_url=source_url)))
            bound, bound_asks = ob.needs_candidates(root,sid)
            reviewed = dict(f,comments=dict(group,nodes=[dict(url=source_url,updatedAt=at),
                dict(url='ci-report',updatedAt='2026-12-15T11:03:00Z')]), reviews=dict(group,nodes=[
                dict(url='teammate-approval',submittedAt='2026-12-15T11:04:00Z',state='APPROVED')]))
            check(ob.eligible_needs(bound,bound_asks,dict(cache,prs={num:reviewed}),[],ready+2)[0],
                  'actual native-linked feedback survives subsequent CI comment and teammate approval')
            new_ref = 'https://github.com/test/repo/pull/2116#discussion_r73'
            check(not ob.eligible_needs(bound,bound_asks+[(ready+1,sid,new_ref,'new')],dict(cache,prs={num:reviewed}),[],ready+2)[0],
                  'a new native feedback reference withdraws the old handback')
            choice=dict(opts,kind='decision',changed=None,inspect=None,question='Ship the empty state now or with the filter?',option=['ship #2116=now','wait #2116=with the filter'])
            for kind,named,live,shown in (('feedback',None,head,''),('feedback',head[:9],head,''),('feedback',None,'','head unknown'),('feedback',head[:9],'b'*40,'head unknown'),
                                          ('merge',None,'','Not ready for your merge word yet'),('decision',None,'','head unknown'),('decision',None,head,'')):
                ob.store_add(root,dict(t='update',id='proof1',session=sid,ts=ready-1,changes=dict(owner='simon' if kind=='decision' else 't1')))
                with patch.object(ob,'live_head',return_value=live),contextlib.redirect_stderr(io.StringIO()) as note:
                    ob.add_needs_handback(root,argparse.Namespace(**dict(choice if kind=='decision' else opts,kind=kind,head=named)))
                late,late_asks=ob.needs_candidates(root,sid)
                on_list,_=ob.eligible_needs(late,late_asks,cache,[],ready+2)
                check(len(on_list)==1 and late[0]['needs_you']['head']==('' if shown else head) and (shown in on_list[0]['detail'] if shown else 'head unknown' not in on_list[0]['detail'])
                      and ('head of #2116 is unknown' in note.getvalue())==bool(shown),f'a {kind} hand-back without its head is on the list and says so: {named} {live[:3]} {on_list} {note.getvalue()}')
            ob.store_add(root,dict(t='update',id='proof1',session=sid,ts=ready-1,changes=dict(owner='t1')))
            ob.add_needs_handback(root,argparse.Namespace(**opts))

        marker=ob.context_directory('/',sid)/'needs-you-invalidated'
        check(marker.is_file(), 'relevant native event invalidates cached observations synchronously')
        marker.unlink()
        cache_path = ob.context_directory(root,sid)/'needs-you-observations.json'
        cache_path.parent.mkdir(parents=True,exist_ok=True)
        cache_path.write_text(json.dumps(cache))
        with patch.object(ob,'_now',return_value=ready+2), patch.object(ob,'_root',return_value=root):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ob.main(['needs-you','--root',str(root),'--session',sid,'--changed'])
            check(out.getvalue().strip() == rendered, 'real changed CLI reads the existing obligation and cached observations')
        with patch.object(ob,'_now',return_value=ready+2):
            queue_file.write_text(json.dumps([dict(state='running',cwd=str(root),label='#2116 repair')]))
            check(ob.needs_view(root,sid)==([],False),'new local running PR claim immediately suppresses cached readiness')
            queue_file.unlink()
            ob.invalidate_needs(sid)
            check(ob.needs_view(root,sid)==([],True),'last-tool mutation bars a stale local pre-final read')
            marker.unlink()
            with patch.object(ob,'_repo_url',return_value='https://github.com/test/other'):
                check(ob.needs_view(root,sid)==([],True), 'changed origin cannot reuse previous PR facts')
        check(ob.needs_footer(root,sid,rendered) == rendered, 'queued presentation never consumes actual delivery')
        import outcome_verification
        stop=dict(hook_event_name='Stop',session_id=sid,cwd=str(root),last_assistant_message=rendered)
        with patch.object(ob, '_root', return_value=root):
            check(not ob.hook(stop) and bool(ob.needs_footer(root,sid,rendered)), 'Stop captures delivery without a presentation gate')
        native=root/'receipt.jsonl'
        final=dict(type='assistant',sessionId=sid,timestamp=at,message=dict(stop_reason='end_turn',content=rendered))
        user=dict(type='user',sessionId=sid,timestamp='2026-12-15T11:04:00Z',uuid='uuid-human',origin={'kind':'human'},
                  turnOrigin='human',promptSource='typed',message={'role':'user','content':'What next?'})
        evt=dict(hook_event_name='UserPromptSubmit',session_id=sid,prompt='What next?',transcript_path=str(native))
        correction=dict(user,origin={'kind':'hook'},message={'role':'user','content':'Stop hook feedback: revise reply'})
        native.write_text('\n'.join(map(json.dumps,(final,correction,user)))+'\n')
        ob.receipt_after_input(root,sid,evt,ob.latest_final(native,sid))
        check(bool(ob.needs_footer(root,sid,rendered)), 'a rejected final preceding native hook correction cannot acknowledge delivery')
        held=dict(type='attachment',sessionId=sid,attachment=dict(type='hook_additional_context',hookEvent='Stop',content=['x']))
        native.write_text('\n'.join(map(json.dumps,(final,held,user)))+'\n')
        ob.receipt_after_input(root,sid,evt,ob.latest_final(native,sid))
        check(bool(ob.needs_footer(root,sid,rendered)), 'nor can a final whose turn a Stop check held without the error label')
        native.write_text('\n'.join(map(json.dumps,(final,user)))+'\n')
        ob.receipt_after_input(root,sid,dict(evt,prompt='SESSION WAKE [timer]'),ob.latest_final(native,sid))
        check(bool(ob.needs_footer(root,sid,rendered)), 'wake or unmatched synthetic prompt cannot receipt a footer')
        check(not ob.needs_footer(root,sid,rendered,human=False), 'a footer shown in a wake final stays quiet on the next wake')
        check(ob.needs_footer(root,sid,rendered+'\n- changed',human=False), 'a changed list is shown again on a wake')
        ob.needs_footer(root,sid,rendered)  # re-offer the unchanged list for the delivery receipt below
        ob.receipt_after_input(root,sid,evt,ob.latest_final(native,sid))
        check(not ob.needs_footer(root,sid,rendered), 'native delivered footer silences identical list')
        empty = ob.needs_text([])
        check(ob.needs_footer(root,sid,empty) == empty, 'removal is surfaced once as a changed empty list')
        codex = [dict(type='session_meta',payload={'id':sid}),
                 dict(type='event_msg',payload=dict(type='task_complete',last_agent_message=empty)),
                 dict(type='event_msg',timestamp=at,payload=dict(type='user_message',message='What next?'))]
        candidate = dict(type='response_item',payload=dict(type='message',role='assistant',phase='final_answer',
                         content=[dict(type='output_text',text=empty)]))
        correction = dict(type='response_item',payload=dict(type='message', role='developer',
                          content=[dict(type='input_text',text='Stop hook correction: revise final')]))
        for intervening in ([candidate], [codex[1],candidate], [codex[1],correction]):
            native.write_text('\n'.join(map(json.dumps,[codex[0],*intervening,codex[-1]]))+'\n')
            ob.receipt_after_input(root,sid,evt,None)
            check(ob.needs_footer(root,sid,empty) == empty, 'undelivered or corrected native final cannot receipt a footer')
        native.write_text('\n'.join(map(json.dumps,codex))+'\n')
        ob.receipt_after_input(root,sid,evt,None)
        check(not ob.needs_footer(root,sid,empty), 'verified empty sentinel remains quiet')
        decision = dict(rows[0], id='release', pr='', owner='Simon', item='Choose release date',
                        needs_you=dict(kind='decision', ready_at=ready+1, link='https://example.test/plan',
                                       options={'Monday release':'normal QA','Friday release':'early launch'},recommend='Monday release'))
        sorted_rows,_ = ob.eligible_needs([rows[0],decision],asks,cache,[],ready+2)
        check([r['id'] for r in sorted_rows] == ['release','proof1'] and 'Recommend Monday release' in ob.needs_text(sorted_rows),
              'true decision shows options, recommendation and exact words, newest ready first')
        ob.store_add(root,dict(t='open',id='genericready',session=sid,ts=ready,source='handoff',pr=num,
                               owner='t1',item='READY '+head+' preview feedback',report='READY '+head+' preview feedback'))
        check('genericready' not in [r['id'] for r in ob.needs_candidates(root,sid)[0]], 'generic preview READY never invents a merge-word request')
        with patch.object(ob,'status',return_value=[]),patch.object(ob,'needs_view',side_effect=AssertionError('unexpected PR call')),patch.object(ob,'_supervisor_line',return_value=''), contextlib.redirect_stdout(io.StringIO()):
            check(ob.main(['status','--root',str(root),'--session',sid])==0, 'full status retains its existing interface and no readiness probe')
        with patch.object(ob,'_sibling',side_effect=ValueError('a private path')):
            check(ob._supervisor_line()=='Supervisor (24 h): not readable (ValueError).','a day line that fails says so and prints no detail')
        path_patch.stop()



def conditional_promise_contract():
    """Replays 17 Dec: Simon typed "let ana know once these upgrade prs are live #2425" while a reviewer subagent
    ran; Claude Code delivered it to that subagent only; the orchestrator called the relay unverified; #2408 merged
    21:02Z and #2425 21:41Z and nothing fired. Ends with an OVERDUE "tell Ana" line after the 21:41Z merge."""
    import typed_messages as tm
    base = Path(tempfile.mkdtemp())
    project, root = base / "projects" / "-x-app", base / "repo"
    (root / ".context").mkdir(parents=True)
    sid = "e9268729-6e0d-4194-8a70-9601f81114f2"
    main = project / f"{sid}.jsonl"
    sub = project / sid / "subagents"
    sub.mkdir(parents=True)
    main.write_text(json.dumps({"type": "user", "sessionId": sid, "timestamp": "2026-12-17T20:20:00Z",
                                "origin": {"kind": "human"}, "message": {"role": "user", "content": "merge #2509"}}) + "\n")
    words = ("let ana know once these upgrade prs are live https://github.com/example-org/app/pull/2425 "
             "https://github.com/example-org/app/pull/2408")
    lines = [  # the native record shape: isSidechain, isMeta, origin human (copied from the real transcript)
        {"isSidechain": True, "agentId": "a9b5ffd28adf3234f", "type": "attachment", "timestamp": "2026-12-17T20:33:30.779Z",
         "attachment": {"type": "queued_command", "prompt": words, "origin": {"kind": "human"}, "isMeta": True}},
        {"isSidechain": True, "agentId": "a9b5ffd28adf3234f", "type": "attachment", "timestamp": "2026-12-17T20:30:00Z",
         "attachment": {"type": "queued_command", "prompt": "review #2425 for money paths", "origin": {"kind": "coordinator"}, "isMeta": True}},
        {"isSidechain": True, "agentId": "a9b5ffd28adf3234f", "type": "attachment", "timestamp": "2026-12-17T20:31:00Z",
         "attachment": {"type": "queued_command", "prompt": "peer note", "origin": {"kind": "peer"}, "isMeta": True}}]
    (sub / "agent-a9b5ffd28adf3234f.jsonl").write_text("\n".join(map(json.dumps, lines)) + "\n")
    t = ob._stamp

    got = tm.subagent_typed(str(main))
    check([g[2] for g in got] == [words], f"only Simon's own subagent-routed message counts as typed: {got}")
    check(tm.typed_queued({"type": "queued_command", "origin": {"kind": "human"}, "isMeta": False}) and
          not tm.typed_queued({"type": "queued_command", "origin": {"kind": "coordinator"}, "isMeta": True}),
          "typed_queued keeps main-chain prompts and refuses a coordinator delivery")

    check(ob.parse_after("", "tell Ana once #2425 and #2408 are live") == {"kind": "deployed", "prs": ["2425", "2408"]},
          "conditional wording names a deployed trigger on both PRs")
    check(ob.parse_after("", "merge #2425 now") is None, "an unconditional PR mention is no trigger")
    check(ob.parse_after("merged:#2509", "") == {"kind": "merged", "prs": ["2509"]}, "--after merged:#N parses")
    check(ob.parse_after("", "After #2425 and #2408: remove the stub of #2300") == {"kind": "merged", "prs": ["2425", "2408"]}, "after #N waits for that merge, not for the others it names")
    check(ob.parse_after("", "the number filled after #2703 was never tested") is None, "a past merge in a sentence is no trigger")

    if True:  # events go to the suite's temp AGENT_OBLIGATION_EVENTS log
        # 20:34Z: the next prompt's deferred hook captures it as this session's obligation, with its trigger.
        made = ob.capture_subagent_asks(root, sid, str(main), now=t("2026-12-17T20:34:19Z"))
        check(len(made) == 1 and made[0]["after"]["prs"] == ["2425", "2408"] and made[0]["owner"] == "t1",
              f"the subagent-routed ask becomes a t1 obligation with its trigger: {made}")
        check(ob.capture_subagent_asks(root, sid, str(main), now=t("2026-12-17T20:35:47Z")) == [],
              "a repeated scan records nothing new")
        rows = lambda prs, at: ob.collect(root, "", sid, now=t(at), facts={k: {"state": v} for k, v in prs.items()})[0]
        tell = lambda rs: [r for r in rs if "ana" in r["item"].lower()]
        before = tell(rows({"2425": "OPEN", "2408": "OPEN"}, "2026-12-17T20:40:00Z"))
        check(len(before) == 1 and before[0]["status"] == "waiting", f"waits while both PRs are open: {before}")
        half = tell(rows({"2425": "OPEN", "2408": "MERGED"}, "2026-12-17T21:05:00Z"))
        check(len(half) == 1 and half[0]["status"] == "waiting", f"one merge of two keeps it waiting: {half}")
        fired = tell(rows({"2425": "MERGED", "2408": "MERGED"}, "2026-12-17T21:42:00Z"))
        check(len(fired) == 1 and fired[0]["status"] == "overdue" and "FIRED" in fired[0]["next"]
              and "confirm each is live" in fired[0]["next"], f"the 21:41Z merge makes it OVERDUE: {fired}")
        check("OVERDUE" in ob.render(fired, 0) and "ana" in ob.render(fired, 0).lower(),
              "the hook view prints an OVERDUE tell-Ana line")
        # Closed with evidence, it is gone; the PRs merging alone never removed it.
        ob.store_add(root, {"t": "close", "id": fired[0]["id"], "evidence": "https://slack.example/p1", "session": sid})
        check(not tell(rows({"2425": "MERGED", "2408": "MERGED"}, "2026-12-17T22:00:00Z")), "closing with evidence clears it")

        # A plain `add` of the same promise no longer vanishes on merge (its #PR used to drop it).
        with patch.object(ob, "_root", lambda _=None, **_kwargs: root), contextlib.redirect_stdout(io.StringIO()):
            ob.main(["add", "tell Ana once #2511 is live", "--next", "DM Ana", "--session", sid])
            check(ob.main(["event", "merged", "--root", ".", "--pr", "2511", "--sha", "abc1234"]) == 0,
                  "event accepts --pr/--sha/--root (the shape that exited 2)")
        due = tell(rows({}, "2026-12-17T23:00:00Z"))
        check(any("2511" in r["item"] and r["status"] == "overdue" for r in due),
              f"a merged event fires an add-ed conditional promise: {due}")

        # A relayed ask: found in his typed words -> confirmed; not found -> marked to confirm, still an obligation.
        ok = ob.register_relayed(root, sid, "Simon asked to let Ana know once #2425 and #2408 are live", str(main))
        check(ok["confirmed"].startswith("Simon typed it") and ok["after"]["kind"] == "deployed",
              f"a relay matching his subagent-routed words is confirmed: {ok}")
        miss = ob.register_relayed(root, sid, "Simon asked to email the auditor once #2600 merges", str(main))
        check(not miss["confirmed"] and "confirm with Simon" in miss["next"] and miss["after"]["prs"] == ["2600"],
              f"an unmatched relay is still an obligation, marked to confirm: {miss}")


import contextlib  # noqa: E402
import io  # noqa: E402
conditional_promise_contract()


def conditional_promise_isolation():
    """The subagent scan is side work on the prompt path: a broken folder reads as nothing, and a contended store
    neither records a partial capture nor advances the scan cursor, so the next prompt captures it."""
    import typed_messages as tm
    base = Path(tempfile.mkdtemp())
    main = base / "s1.jsonl"
    main.write_text("")
    (base / "s1").mkdir()
    (base / "s1" / "subagents").write_text("not a folder")
    check(tm.subagent_typed(str(main)) == [], "an unreadable subagent folder reads as no messages")
    (base / "s1" / "subagents").unlink()
    (base / "s1" / "subagents").mkdir()
    (base / "s1" / "subagents" / "agent-x.jsonl").write_text(json.dumps(
        {"type": "attachment", "agentId": "x", "timestamp": "2026-12-17T20:33:30Z", "isSidechain": True,
         "attachment": {"type": "queued_command", "prompt": "tell Ana once #77 is live", "origin": {"kind": "human"},
                        "isMeta": True}}) + "\n")
    root = base / "repo"
    (root / ".context").mkdir(parents=True)
    with patch.object(ob, "store_add", side_effect=ob.StoreContention("busy")):
        try:
            ob.capture_subagent_asks(root, "s1", str(main))
            check(False, "contention surfaces to the caller, which defers")
        except ob.StoreContention:
            pass
    check(not ob.store_rows(root), "a contended capture writes nothing partial")
    made = ob.capture_subagent_asks(root, "s1", str(main))
    check(len(made) == 1 and made[0]["after"] == {"kind": "deployed", "prs": ["77"]},
          f"the next prompt captures what contention deferred: {made}")






def product_gate_without_ci_contract():
    """A repo with no Actions workflow could never pass the acceptance row (the fix for an app repo PR that
    passed every body row, then failed 'cite the frozen product plan ID' with no CI to prove a criterion).
    The row reads N/A there, and only there: CI on main or the head, a cited plan, or a foreign checkout keep it."""
    import subprocess
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        def git(*args):
            return subprocess.check_output(['git', '-C', temp, '-c', 'user.name=Test', '-c', 'user.email=t@example.test',
                                            *args], text=True).strip()
        git('init', '-q', '-b', 'feature')
        git('remote', 'add', 'origin', 'https://github.com/o/r.git')
        (root / 'app.txt').write_text('v1\n')
        git('add', 'app.txt')
        git('commit', '-qm', 'base')
        git('update-ref', 'refs/remotes/origin/main', git('rev-parse', 'HEAD'))
        (root / 'app.txt').write_text('v2\n')
        git('commit', '-qam', 'change')
        head = git('rev-parse', 'HEAD')
        na = ob.product_gate_not_applicable
        reason = na(root, 'o/r', head, 'TLDR body')
        check(bool(reason) and 'no GitHub Actions workflow' in reason, f'no-CI repo still demands a CI proof: {reason}')
        check(na(root, 'O/R', head, 'TLDR body'), 'repo slug compared case-sensitively')
        check(na(root, 'x/other', head, 'TLDR body') is None, 'a foreign checkout read as the PR repo')
        check(na(root, 'o/r', head, 'Acceptance plan: product-' + '0' * 32) is None, 'a cited plan skipped its proof')
        check(na(root, 'o/r', 'not-a-sha', 'TLDR body') is None, 'an unreadable head passed')
        (root / '.github/workflows').mkdir(parents=True)
        (root / '.github/workflows/ci.yml').write_text('name: ci\n')
        git('add', '.github')
        git('commit', '-qm', 'add ci')
        check(na(root, 'o/r', git('rev-parse', 'HEAD'), 'TLDR body') is None, 'a PR adding CI skipped the row')
        git('update-ref', 'refs/remotes/origin/main', git('rev-parse', 'HEAD'))
        check(na(root, 'o/r', head, 'TLDR body') is None, 'a head that drops CI on a CI repo skipped the row')
        (root / 'docs/evidence').mkdir(parents=True)
        check(na(root / 'docs/evidence', 'o/r', git('rev-parse', 'HEAD'), 'TLDR body') is None,
              'a run from a subfolder saw no CI and skipped the row')


product_gate_without_ci_contract()


def product_plan_waiver_contract():
    """His logged merge order accepts a PR as built; a cited plan keeps its proof."""
    w = ob.product_plan_waiver
    check(w('TLDR', False) is None, 'an unordered PR with a plan skipped the plan row')
    check('merge order' in (w('TLDR', True) or ''), 'a merge-ordered PR still needs a plan')
    check(w('Acceptance plan: product-' + '0' * 32, True) is None, 'a cited plan skipped its proof')


product_plan_waiver_contract()


def product_unplanned_contract():
    """No plan was made for the PR: N/A. A plan for its number or its branch, or accepted criteria on the branch, keeps the full row, and so
    does whatever cannot be read (24 Dec 2026: 0 of 270 rows in the store held a plan)."""
    import feature_criteria as fc
    import monitoring_only
    from unittest.mock import patch
    plan=dict(t='open',id='product-1',source='product',repo='o/r',pr='',branch='planned',criteria=[{'id':'a'}])
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp); (root/ob.STORE).parent.mkdir(parents=True)
        def ask(rows,branch='mine',pr='7',repo='o/r',captured=()):
            (root/ob.STORE).write_text(rows if isinstance(rows,str) else ''.join(json.dumps(r)+'\n' for r in rows))
            with patch.object(monitoring_only,'origin_slug',return_value='O/r'),patch.object(ob,'product_root',return_value=root), \
                    patch.object(fc,'state',return_value=dict(branches={b:'f' for b in captured})):
                try:
                    return ob.product_unplanned(root,repo,pr,branch)
                except (OSError,ValueError):
                    return 'unreadable'
        smoke=dict(t='open',id='product-missing-7-x',source='product',repo='o/r',pr='7',branch='',criteria=[])
        check('no plan was ever made' in (ask([smoke,plan]) or ''),'a PR nobody made a plan for still owes its ID')
        check(ask([plan],branch='planned') is None,'a plan frozen on the branch was treated as never made')
        check(ask([{**plan,'pr':'7'},dict(t='close',id='product-1')]) is None,'a finished plan of this PR was treated as never made')
        check(ask([],captured=['mine']) is None,'accepted criteria on the branch were treated as no plan')
        check('no plan was ever made' in (ask([{**plan,'repo':'o/other','pr':'7'}]) or ''),'the plan of another repository counted')
        for rows,kw in (('{broken\n',{}),([],dict(branch='')),([],dict(repo='o/other'))):
            check(ask(rows,**kw)=='unreadable',f'an unreadable fact passed as no plan: {rows!r} {kw}')


product_unplanned_contract()


def local_install_contract():
    """24 Dec 2026: the smoke of a repo that this computer installs by itself could never pass, "no successful deploy on record"."""
    import guarded_rollback
    from unittest.mock import patch
    day=ob.DELIVERY_FROM+17*3600
    with tempfile.TemporaryDirectory() as raw:
        root=Path(raw).resolve()/'look'
        root.mkdir()
        git=lambda *a: subprocess.run(['git','-C',str(root),'-c','user.name=t','-c','user.email=t@example.invalid',*a],  # noqa: E731
                                      check=True,capture_output=True,text=True).stdout.strip()
        git('init','-q');git('remote','add','origin','https://github.com/o/look.git')
        shas=[]
        for n in range(3):
            git('commit','-q','--allow-empty','-m',str(n));shas.append(git('rev-parse','HEAD'))
        (root/'.context').mkdir()
        iso=dt.datetime.fromtimestamp(day,dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        with patch.object(ob,'register'):
            ob.note_product_merges(root,[dict(number=n,headRefOid=f'{n:040x}',mergeCommit={'oid':shas[n]},mergedAt=iso,
                                              url=f'https://github.com/o/look/pull/{n}') for n in (1,2)])
        def route(args):
            return (dict(body='## Deploy TLDR\n\n1. Merge.\n2. Smoke: open the window.\n',base=dict(ref='main')) if '/pulls/' in args[1] else
                    dict(workflows=[dict(name='tests',path='tests.yml')]) if '/actions/workflows' in args[1] else dict(workflow_runs=[]))
        def deploys(at):
            with patch.object(guarded_rollback,'github',return_value=route),patch.object(ob.time,'time',return_value=at):
                ob.observe_due_products(root,time.monotonic()+30)
            return {r['pr']:r['delivery']['deploy'] for r in ob.store_state(root)[0].values() if r.get('delivery')}
        with patch.dict(os.environ,XDG_STATE_HOME=raw+'/state'):
            log=Path(raw)/'state/agents/repo-freshness/after-update.jsonl'
            log.parent.mkdir(parents=True)
            row=lambda n,code: json.dumps(dict(at=day+600,repo=str(root),sha=shas[n],code=code,said=''))+'\n'  # noqa: E731
            log.write_text(row(2,1))
            check([d['state'] for d in deploys(day+900).values()]==['no-workflow']*2,'a failed install counted as a deploy')
            log.write_text(row(2,1)+row(1,0))
            found=deploys(day+1800)
            check(found['1']==dict(state='success',run='local install',sha=shas[1],at=day+600),f'a passed install is no deploy: {found}')
            check(found['2']['state']=='no-workflow','an install before the merge proved it live')
            ob.product_smoke(root,1,'pass','the window opened and showed the list',day+2000)
            check({r['pr']:r['state'] for r in ob.store_state(root)[0].values()}=={'1':'closed','2':'open'},'its smoke did not close the row')


local_install_contract()


def smoke_looks_its_deploy_up_contract():
    """A row made again after its merge had no deploy on record, so its smoke could not pass although the deploy was green."""
    import guarded_rollback
    from unittest.mock import patch
    day=ob.DELIVERY_FROM+17*3600
    iso=dt.datetime.fromtimestamp(day,dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    with tempfile.TemporaryDirectory() as raw:
        root=Path(raw).resolve()/'again'
        (root/'.context').mkdir(parents=True)
        for args in (('init','-q'),('remote','add','origin','https://github.com/o/again.git')):
            subprocess.run(['git','-C',str(root),*args],check=True,capture_output=True)
        with patch.object(ob,'register'):
            ob.note_product_merges(root,[dict(number=1,headRefOid='1'*40,mergedAt=iso,url='https://github.com/o/again/pull/1')])
        readable=[]
        def gh(args):
            if not readable:
                raise RuntimeError('gh: not found')
            if '/pulls/' in args[1]:
                return dict(body='## Deploy TLDR\n\n1. Smoke: open the window.\n',base=dict(ref='main'),merge_commit_sha='a'*40)
            return dict(workflow_runs=[dict(id=7,name='deploy',path='deploy.yml',head_sha='a'*40,status='completed',conclusion='success',
                                            created_at=iso,updated_at=iso)] if 'head_sha='+'a'*40 in args[1] else [])
        def smoke():
            try:
                return ob.product_smoke(root,1,'pass','the window opened and showed the list',day+2000)
            except ValueError as error:
                return str(error)
        with patch.object(guarded_rollback,'github',return_value=gh),patch.dict(os.environ,XDG_STATE_HOME=raw+'/state'):
            said=smoke()
            check('no successful deploy on record' in said and 'RuntimeError' in said,f'an unreadable repository did not refuse: {said}')
            readable.append(True)
            said=smoke()
            check(said=='#1 smoke pass recorded',f'a green deploy was not looked up at the smoke: {said}')


smoke_looks_its_deploy_up_contract()


def delivery_contract():
    """A merged PR without a frozen plan is verified from its own Deploy TLDR: the deploy that carried its merge
    succeeded and its Smoke was recorded. Replays the PR of 22 Dec 2026 whose smoke reads the next scheduled run."""
    import guarded_rollback
    from unittest.mock import patch
    day=ob.DELIVERY_FROM
    sha=lambda n: f'{n:040x}'  # noqa: E731
    iso=lambda v: dt.datetime.fromtimestamp(v,dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')  # noqa: E731
    body=('## Deploy TLDR\n\n1. Merge. The deploy applies the migration.\n   - Check: the job table lists five jobs.\n'
          '2. Smoke, the next day from 17:08 UTC: the logs show each step twice.\n3. Rollback: revert.\n\n## Summary\n\nSmoke text outside the steps.\n')
    check(ob.tldr_smokes(body)==['Smoke, the next day from 17:08 UTC: the logs show each step twice.'],'the Smoke step was not read from the Deploy TLDR alone')
    check(ob.tldr_smokes('## Deploy TLDR\n\n- **Smoke:** open the screen\n')==['Smoke: open the screen'],'a bold Smoke line was missed')
    check(ob.tldr_smokes('## Deploy TLDR\n\n- [ ] Smoke: open it\n- [x] `Smoke:` tap it\n')==['Smoke: open it','Smoke: tap it'],'a checkbox or code Smoke line was missed')
    check(ob.tldr_smokes('Smoke: no deploy section')==[] and ob.tldr_smokes(None)==[],'a body without a Deploy TLDR produced a smoke')
    run=lambda n,at,result='success',status='completed': dict(id=n*10,name='deploy',path='.github/workflows/deploy.yml',  # noqa: E731
        head_sha=sha(n),status=status,conclusion=result,created_at=iso(at),updated_at=iso(at+300))
    merged=day+17*3600
    runs={1:[run(1,merged)],2:[run(2,merged,'failure')],3:[],4:[run(4,merged,None,'in_progress')],5:[run(5,merged)],6:[]}
    bodies={5:'no deploy section'}
    flows=[dict(name='deploy',path='.github/workflows/deploy.yml')]
    reads,contains,later=[],{(3,14)},[run(14,merged+60)]
    runs[14]=[run(14,merged+60)]
    def route(args):
        path=args[1]
        if '/files?' in path:
            return [dict(filename='server/run.py')]
        if '/pulls/' in path:
            return dict(body=bodies.get(int(path.rsplit('/',1)[1]),body),base=dict(ref='main'))
        if '/actions/workflows' in path:
            return dict(workflows=flows)
        check('&branch=main&' in path or '/compare/' in path,f'deploys of another branch were read: {path}')
        if 'head_sha=' in path:
            reads.append(int(path.split('head_sha=')[1][:40],16))
            return dict(workflow_runs=runs.get(reads[-1],[]))
        if '/compare/' in path:
            base,head=path.split('/compare/')[1].split('?')[0].split('...')
            return dict(status='ahead' if (int(base,16),int(head,16)) in contains else 'diverged')
        return dict(workflow_runs=[dict(run(9,merged+60),name='tests',path='tests.yml')]+later)
    with tempfile.TemporaryDirectory() as raw:
        root=Path(raw).resolve()
        for cmd in (['init','-q'],['remote','add','origin','https://github.com/o/r.git']):
            subprocess.run(['git','-C',str(root),*cmd],check=True,capture_output=True)
        (root/'.context').mkdir()
        pr=lambda n,at: dict(number=n,headRefOid=sha(n+100),mergeCommit={'oid':sha(n)},url=f'https://github.com/o/r/pull/{n}',mergedAt=iso(at))  # noqa: E731
        with patch.object(ob,'register'):
            ob.note_product_merges(root,[pr(n,merged) for n in range(1,7)]+[pr(8,day-60)])
        def tick(at):
            with patch.object(guarded_rollback,'github',return_value=route),patch.object(ob.time,'time',return_value=at):
                return ob.observe_due_products(root,time.monotonic()+30)
        states=lambda: {r['pr']:r['state'] for r in ob.store_state(root)[0].values()}  # noqa: E731
        saved_deploy=lambda n: next(r for r in ob.store_state(root)[0].values() if r['pr']==n)['delivery']['deploy']['state']  # noqa: E731
        ids=lambda reading: sorted(i['why'] for i in reading['incidents'])  # noqa: E731
        first=tick(merged+1800)
        check(ids(first)==['#2 deploy failed'] and first['result']=='fail','a failed deploy was not reported at once')
        check(first['values']['not_observed']==1 and states()['8']=='not-observed','an older merge was backfilled or still counts as work')
        ended=ob.settled(root)[0]
        check([ended.get('product-missing-%d-%s'%(n,sha(n+100))) for n in (8,1)]==['obligation not-observed',None],
              'the queue keeps a merge no one will observe, or drops one still waiting for its smoke')
        check(first['values']['observed']==0,'a merge with no recorded smoke was counted as observed')
        saved={r['pr']:r.get('delivery') for r in ob.store_state(root)[0].values()}
        check(saved['3']['deploy']==dict(state='success',run=140,sha=sha(14),at=merged+360),'a merge batched into a later push lost its deploy')
        check(saved['4']['deploy']['state']=='pending','a running deploy was not pending')
        runs[4]=[run(4,merged)]
        # A batch whose own commit has one failed deploy run carries nothing, whatever its other run says.
        contains.add((6,15))
        later.append(run(15,merged+120))
        runs[15]=[run(15,merged+120),dict(run(15,merged+120,'failure'),id=151)]
        late=tick(merged+3*3600)
        check(ids(late)==['#2 deploy failed','#6 deploy failed'],f'a half-failed batch: {ids(late)}')
        later.pop()
        contains.discard((6,15))
        late=tick(merged+3*3600+300)
        check(ids(late)==['#2 deploy failed','#6 has no deploy result'],f'missing deploy result: {ids(late)}')
        try:
            ob.product_smoke(root,6,'pass','the logs show each step twice',merged+4*3600)
            check(False,'a smoke passed before any successful deploy')
        except ValueError:
            pass
        try:
            ob.product_smoke(root,1,'fail','edge logs 17:08 UTC show no deal step',merged+4*3600)
            check(False,'a failed smoke was recorded without saying whether our own logging is at fault')
        except ValueError as e: check('logging fault' in str(e),f'the refusal does not name the three words: {e}')
        def refused(number,evidence,at,**read):  # what a pass is told when the text is read at that moment
            with patch.object(guarded_rollback,'github',**(read or dict(return_value=route))):
                try: ob.product_smoke(root,number,'pass',evidence,at); return ''
                except ValueError as e: return str(e) or 'refused'
        check('its text was read now' in refused(5,'the screen opened and showed the list',merged+4*3600),'#5 passed without a Smoke line')
        unreadable=refused(5,'the screen opened and showed the list',merged+4*3600,side_effect=subprocess.TimeoutExpired('gh',1))
        check('could not be read now (TimeoutExpired)' in unreadable,f'an unreadable text was called empty: {unreadable}')
        check(refused(1,'ok',merged+4*3600),'#1 passed without evidence')
        ob.product_smoke(root,1,'pass','edge logs 17:08 UTC show each of the five steps twice',merged+8*3600)
        check(states()['1']=='closed','a recorded passing smoke left the merge open')
        ob.product_smoke(root,3,'fail','real: edge logs 17:08 UTC show no deal step',merged+8*3600)
        # A merge that joins an open one, a re-run that repairs a deploy, and a Smoke line added later are all read.
        with patch.object(ob,'register'):
            ob.note_product_merges(root,[pr(7,merged+36*3600)])
        runs[7]=[run(7,merged+36*3600)]
        check(tick(merged+36*3600+600)['result']=='fail' and saved_deploy('7')=='success','a merge joining an open one was not read')
        end=tick(merged+37*3600)
        check(ids(end)==['#2 deploy failed','#3 smoke failed','#4 smoke not recorded','#5 has no Smoke line','#6 has no deploy result'],f'overdue merges: {ids(end)}')
        check(end['values']['observed']==1 and end['values']['missing']==5,f"open merges were not counted: {end['values']}")
        ob.product_smoke(root,1,'fail','not known yet: edge logs 18:08 UTC show one step missing',merged+38*3600)
        check(states()['1']=='open','a later failing smoke did not reopen the merge')
        shown={r['pr']:r for r in ob.collect(root,now=merged+39*3600)[0] if r.get('source')=='product'}
        check(shown['1'].get('smoke_failed') and not shown['4'].get('smoke_failed'),'a recorded fail is not told from a missing result')
        for given in ([],['--owner','t9']):
            done=subprocess.run([sys.executable,str(Path(ob.__file__)),'block','#4','waits for a real event',*given,'--root',str(root)],
                                capture_output=True,text=True)
            check((done.returncode==0)==bool(given),f'block #4 {given}: {done.stdout}{done.stderr}')
        held=next(r for r in ob.store_state(root)[0].values() if r.get('pr')=='4')
        check((held['owner'],held['state'])==('t9','open'),f"a PR check given to a worker: {held['owner']}, {held['state']}")
        quiet=[r for r in ob.store_rows(root) if r['t']=='product-delivery']
        tick(merged+39*3600)
        check([r for r in ob.store_rows(root) if r['t']=='product-delivery']==quiet,'an unchanged reading was written again')
        runs[2]=[run(2,merged)]
        tick(merged+40*3600)
        bodies[5]=body  # written after the last reading: the pass itself reads it, no round comes between
        for number in (2,5):
            check(refused(number,'edge logs 17:08 UTC show each step twice',merged+40*3600)=='' and states()[str(number)]=='closed',
                  f'#{number}: a repaired deploy or an added Smoke line could not close')
        flows[:]=[dict(name='tests',path='.github/workflows/tests.yml')]
        named=ids(tick(merged+40*3600+600))
        check('#6 no deploy workflow in its repository' in named and '#6 has no deploy result' not in named,f'a repository without a deploy workflow: {named}')
        flows[:]=[dict(name='deploy',path='.github/workflows/deploy.yml')]
        check('#6 has no deploy result' in ids(tick(merged+40*3600+900)),'a repository that gained a deploy workflow was not read again')
        with patch.object(ob,'register'):
            ob.note_product_merges(root,[pr(n,merged+41*3600+n) for n in range(20,30)])
        reads.clear()
        for step in range(8):
            tick(merged+42*3600+300*step)
        check(set(range(20,30))<=set(reads),f'merges without a result kept others from being read: {sorted(set(reads))}')


delivery_contract()


def smoke_line_contract():
    """Several Smoke lines: each has its own result, and the check passes only when every line has a pass (23 Dec 2026)."""
    with tempfile.TemporaryDirectory() as raw:
        root,now=Path(raw).resolve(),1900000000
        for cmd in (['init','-q'],['remote','add','origin','https://github.com/o/r.git']):
            subprocess.run(['git','-C',str(root),*cmd],check=True,capture_output=True)
        (root/'.context').mkdir()
        two=['Smoke: the list opens','Smoke: the mail of the next sale arrives']
        with ob.store_lock(root):
            ob.append_locked(root,dict(t='open',id='m1',source='product',session='',repo='o/r',pr='1',head='a'*40,owner='x',criteria=[],
                                       checks=[],landed_at=now,merge_sha='b'*40,item='Watch 1',next='read it'))
            ob.append_locked(root,dict(t='product-delivery',id='m1',deploy=dict(state='success',at=now+60),smokes=two,steps=[]))
        row=lambda: ob.store_state(root)[0]['m1']  # noqa: E731
        def refused(*args,**kw):
            try:
                ob.product_smoke(root,1,*args,**kw)
            except ValueError as e:
                return str(e)
            return ''
        said='the list opened and showed five rows'
        check('--line' in refused('pass',said,now+90) and '2: '+two[1] in refused('pass',said,now+90),'one pass covered two lines, or the lines were not shown')
        check('take' in refused('pass',said,now+90,lines=[3]),'a line that does not exist took a result')
        told=ob.product_smoke(root,1,'pass',said,now+100,lines=[1])
        check('still to read: line 2' in told and not ob.delivered(row()),f'one line of two closed the check: {told}')
        late=ob.product_smoke(root,1,'fail','real: no mail came after the sale of 10:00',now+200,lines=[2])
        check('still' not in late and row()['delivery']['smoke']['result']=='fail','a failed line did not fail the check')
        ob.product_smoke(root,1,'pass','the mail came one minute after the sale of 12:00',now+300,lines=[2])
        check(row()['delivery']['smoke']['result']=='pass' and ob.delivered(row()),'every line passed and the check is not closed')


smoke_line_contract()


def merge_line_rows_contract():
    """A merge he ordered gets its ledger row, and a text line his order let pass becomes a row (24 Dec 2026)."""
    with tempfile.TemporaryDirectory() as raw:
        root=Path(raw).resolve()
        for cmd in (['init','-q'],['remote','add','origin','https://github.com/o/r.git']):
            subprocess.run(['git','-C',str(root),*cmd],check=True,capture_output=True)
        (root/'.context').mkdir()
        first=ob.open_missing_line(root,'o/r',42,'Money',now=1900000000)
        check(ob.open_missing_line(root,'o/r',42,'Money',now=1900000600)==first,'the same missing line made a second row')
        rows=[r for r in ob.store_state(root)[0].values() if r.get('source')==ob.AFTER_MERGE]
        check(len(rows)==1 and rows[0]['owner']==ob.AFTER_MERGE_OWNER and rows[0]['pr']=='42' and rows[0]['state']=='open'
              and '"Money"' in rows[0]['item'] and first in rows[0]['next'],f'the missing line has no owned row: {rows}')
        check(ob.open_missing_line(root,'o/r',42,'After-deploy check',now=1900000000)!=first,'two lines share a row')
        ob.store_add(root,dict(t='close',id=first,evidence='the line is in the PR body now'))
        ob.open_missing_line(root,'o/r',42,'Money',now=1900001200)
        check(ob.store_state(root)[0][first]['state']!='open','a second gate run opened a closed line again')
        try:
            ob.open_missing_line(root,'o/other',42,'Money')
            check(False,'a row was written for another repository')
        except ValueError:
            pass
        asked=[]
        at=lambda days:dt.datetime.fromtimestamp(time.time()-days*86400,dt.timezone.utc).isoformat()
        ordered={'7':[dict(quote='merge #7',ts=at(1))],'8':[dict(quote='merge #8',ts=at(1))],'9':[dict(quote='merge #9',ts=at(15))]}
        with patch.object(ob,'register'):
            ob.note_product_merges(root,[dict(number=8,headRefOid='a'*40,mergeCommit={'oid':'b'*40},
                                              url='https://github.com/o/r/pull/8',mergedAt='2026-12-23T10:00:00Z')])
        import pr_status
        import monitoring_only
        with patch.object(ob,'registered_product_roots',return_value=[root]),patch.object(ob,'registered',return_value=[]), \
             patch.object(ob,'product_inventories',return_value=[]),patch.object(ob,'merge_orders',return_value=ordered), \
             patch.object(pr_status,'refresh_merged',side_effect=lambda r,start,end,deadline,tracked: asked.append(tracked) or []):
            ob.refresh_product_inventories(time.monotonic()+30)
        check(asked==[[7]],f'an ordered merge with no row was not asked for, or one with a row or 15 days old was: {asked}')
        try:
            ob.product_smoke(root,99,'pass','the logs show the step twice today')
            check(False,'a smoke was recorded on an unknown PR')
        except ValueError as exc:
            check('for merges he ordered' in str(exc),f'the refusal does not say whose PRs get a row: {exc}')


merge_line_rows_contract()

def deploy_watch_contract():
    """15 Dec 2026: "the post deploy smoke and watch should be able to revert automatically ... so when im sleeping".
    A merged PR starts its own watch: five checks from the deploy, each due once, reported when nobody read it."""
    import guarded_rollback
    import work_queue
    from unittest.mock import patch
    merged=ob.DELIVERY_FROM+3*86400+9*3600
    live=merged+300
    sha=lambda n: f'{n:040x}'  # noqa: E731
    iso=lambda v: dt.datetime.fromtimestamp(v,dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')  # noqa: E731
    changed={1:['app/pay.ts','docs/pay.md'],2:['docs/pay.md','README.md','tests/pay.test.ts'],3:['app/pay.ts'],4:['app/list.ts'],
             5:['.github/workflows/ci.yml','.claude/settings.json'],6:[dict(filename='docs/old.md',previous_filename='app/old.ts')]}
    authors={3:'teammate'}
    red=set()
    signed=[]
    def route(args):
        path=args[1]
        if '/files?' in path:
            return [f if isinstance(f,dict) else dict(filename=f) for f in changed.get(int(path.split('/pulls/')[1].split('/')[0]),['app/x.ts'])]
        if '/pulls/' in path:
            number=int(path.rsplit('/',1)[1])
            return dict(body='## Deploy TLDR\n\n1. Smoke: open the list.\n',base=dict(ref='main'),user=dict(login=authors.get(number,'Owner')))
        if 'head_sha=' in path:
            number=int(path.split('head_sha=')[1][:40],16)
            return dict(workflow_runs=[dict(id=number*10,name='deploy',path='.github/workflows/deploy.yml',head_sha=sha(number),
                        status='completed',conclusion='failure' if number in red else 'success',created_at=iso(merged),updated_at=iso(live))])
        return dict(workflow_runs=[],workflows=[dict(name='deploy',path='.github/workflows/deploy.yml')])
    route.login='owner'
    with tempfile.TemporaryDirectory() as raw,patch.object(ob,'register'),patch.object(guarded_rollback,'signed_rows',side_effect=lambda path:
            signed if path==guarded_rollback.EVIDENCE else [
            dict(repo='o/r',pr='1',head=sha(101),session_id='session-a'),dict(repo='o/r',pr='15',head=sha(1),session_id='session-b'),
            dict(repo='o/r',pr='16',head=sha(116),session_id='session-c')]):
        root=Path(raw).resolve()
        for cmd in (['init','-q'],['remote','add','origin','https://github.com/o/r.git']):
            subprocess.run(['git','-C',str(root),*cmd],check=True,capture_output=True)
        (root/'.context').mkdir()
        pr=lambda n: dict(number=n,headRefOid=sha(n+100),mergeCommit={'oid':sha(n)},url=f'https://github.com/o/r/pull/{n}',mergedAt=iso(merged))  # noqa: E731
        red.add(4)
        ob.note_product_merges(root,[pr(n) for n in range(1,7)])
        ob.note_product_merges(root,[pr(1)])
        def tick(at):
            with patch.object(guarded_rollback,'github',return_value=route),patch.object(ob.time,'time',return_value=at):
                return ob.observe_due_products(root,time.monotonic()+30)
        items=lambda: {r['pr']:r for r in ob.store_state(root)[0].values()}  # noqa: E731
        whys=lambda at: sorted(i['why'] for i in tick(at)['incidents'])  # noqa: E731
        def view(number,at):
            return next((r for r in ob.collect(root,'',now=at,facts={})[0] if r['pr']==str(number)),{})
        check(whys(live+60)==['#4 deploy failed'],'a fresh merge was reported before anything was due')
        named=view(4,live+60)
        check(named['item']=='Verify merged PR #4 on production (merge commit '+sha(4)[:12]+')' and named['id']=='product-missing-4-'+sha(104),
              f"the row names the branch's last commit only: {named['item']}")
        check(items()['4']['item']=='Verify merged PR #4 on production','the stored row was rewritten')
        for number in (1,2,3,5,6):
            ob.product_smoke(root,number,'pass','the list opened and showed five rows',live+120)
        check({n for n,r in items().items() if r['state']=='open'}=={'1','4','6'},
              f"after the smoke only our own product PRs stay open for the watch: {[(n,r['state']) for n,r in items().items()]}")
        plan=(items()['1'].get('delivery') or {}).get('watch') or {}
        check(plan.get('checks')==[live+60*m for m in (15,60,120,240,480)] and plan.get('deadline',0)>=live+480*60
              and items()['1'].get('owner')==ob.AFTER_MERGE_OWNER and plan.get('session')=='session-a',f'the row lacks its owner, checks or deadline: {plan}')
        check(sum(r['t']=='open' and r['pr']=='1' for r in ob.store_rows(root))==1,'a repeated merge event opened a second row')
        check([view(n,live+20*60).get('status') for n in (2,3,5)]==[None]*3,"docs-only, CI-only or another person's PR got a watch")
        check(view(1,live+600).get('status')=='waiting','the watch is missing, or due before its first check')
        due=view(1,live+20*60)
        check(due.get('status')=='overdue' and 'Watch check +15 min (1 of 5)' in due.get('next','') and 'product-watch 1 ' in due.get('next','')
              and sha(1) in due['next'] and 'guarded_rollback.py' in due['next'] and not ob.waits_on_simon(due),f"no due check to pick up: {due.get('next')}")
        # The queue picks the due check up by itself, beside the idle terminal of the worker that merged the PR.
        def offered(at,terms=(),completed=()):
            rows=[]
            with patch.object(work_queue,'project_checkout',return_value=str(root)):
                work_queue.discover_event_work(rows,root,'key','work',[],ob.collect(root,'',now=at,facts={})[0],list(terms),at,completed)
            return {r['label'].rsplit('-',2)[1]:r for r in rows if r['label'].startswith('ob product-missing-')}
        idle=dict(address='m/t2',name='merge-1',status='idle',labels={'queue.pr':'1'})
        first=offered(live+20*60,[idle]).get('1',{})
        check('Watch check +15 min' in first.get('brief',''),'an idle merge worker kept the due check from the queue')
        check('(merge commit '+sha(1)[:12]+')' in first['brief'],'the worker is not told which commit runs on production')
        with patch.object(ob,'merge_commit',return_value='',create=True):
            before=offered(live+20*60,[idle])['1']
        check((first['label'],first['source_generation'])==(before['label'],before['source_generation']),
              'naming the commit made every known row look like new work')
        check('1' not in offered(live+20*60,[dict(idle,status='working')]),'a check was given out beside a worker still on that PR')
        check(whys(live+20*60)==['#4 deploy failed'],'a check due five minutes ago was already called late')
        check(whys(live+50*60)==['#1 watch check +15 min overdue','#4 deploy failed','#6 watch check +15 min overdue'],
              f'an unread check was not reported: {whys(live+50*60)}')
        record=getattr(ob,'product_watch',None)
        if not record:
            return check(False,'no command records a watch check')
        held={}
        def hold(payload,where,slug,number,pull,data):
            check(data['scope']['original_merge_sha']==sha(int(number)) and pull['files']==[dict(path=f) for f in changed.get(int(number),['app/x.ts'])],
                  f'the hold check read another PR: {data}')
            if isinstance(held.get(number),Exception):
                raise held[number]
            return held.get(number,'')
        owns=lambda data,where,gh: data['scope']['session_id'] in ('session-a','session-b')  # noqa: E731
        invented,elsewhere=set(),{}
        def read(number,result,evidence,at,who='m/t5 s5',source='edge log, status by route',kind='',window=None):
            address,sid=who.split() if who else ('','')
            with patch.dict(os.environ,HC_TERMINAL_ID=address,CLAUDE_CODE_SESSION_ID=sid,CODEX_THREAD_ID=''), \
                 patch.object(guarded_rollback,'github',return_value=route),patch.object(guarded_rollback,'rollback_hold',side_effect=hold), \
                 patch.object(ob,'read_in_transcript',side_effect=lambda r,n: r['reader'] not in invented),patch.object(ob.time,'sleep'), \
                 patch.object(guarded_rollback,'owner_elsewhere',side_effect=lambda where,q: elsewhere.get(q['pr'],{})), \
                 patch.object(guarded_rollback,'owned_merge',side_effect=owns):
                return record(root,number,result,evidence,source,f'{at-900}/{at}' if window is None else window,kind,now=at)
        def refused(*args,**kw):
            try: read(*args,**kw)
            except ValueError: return True
            return False
        said='no new 5xx against the baseline'
        check(refused(1,'pass',said,live+60) and refused(1,'pass','ok',live+3600) and refused(2,'pass',said,live+3600) and refused(4,'pass',said,live+3600),
              'a check was recorded before it was due, without evidence, without a watch or without a deploy')
        check(refused(1,'pass',said,live+3600,source=' ') and refused(1,'pass',said,live+3600,window=' ') and refused(1,'fail',said,live+3600) and refused(1,'pass',said,live+3600,kind='hard'),
              'a read without a source, a fail without a class or a pass with one was recorded')
        check(refused(1,'pass',said,live+3600,who=''),'a read without a known reader was recorded')
        read(1,'pass','0 of 340 requests failed, same hour yesterday 0 of 310',live+55*60)
        check([(r['reader'],r['source']) for r in items()['1']['delivery']['watched']]==[('m/t5 s5','edge log, status by route')],'the row does not say who read what')
        check(view(1,live+58*60).get('status')=='waiting','a read check stayed due')
        second=offered(live+61*60,completed={(first.get('source_id'),first.get('source_generation'))}).get('1',{})
        check('Watch check +60 min (2 of 5)' in second.get('brief',''),'the next check was not offered after the first one was done')
        # One late read covers every check before it; the row outlives the session because it is read from disk.
        read(1,'not-enough-data','3 requests since the deploy, floor is 100',live+130*60)
        check('+240 min (4 of 5)' in view(1,live+241*60).get('next',''),'a late read did not cover the checks before it')
        # A fail wakes a second reader. Two hard reads, two readers, two sources and no hold: only then a revert.
        hard='40 of 200 requests answered 500, control 0 of 200'
        read(1,'fail',hard,live+245*60,kind='hard')
        check('#1 watch failed, second reading due' in whys(live+246*60) and view(1,live+246*60).get('status')=='overdue','a failed check was not reported at once')
        woken=offered(live+246*60,[idle]).get('1',{}).get('brief','')
        check('second reading is still due' in woken and 'Change nothing on production' in woken and 'm/t5 s5' in woken and 'revert PR' not in woken,
              f'one read asked for more than a second reader: {woken[:300]}')
        told=read(1,'fail','gateway log 41 of 205 answered 500, control 0 of 198',live+250*60,who='m/t6 s6',source='gateway log, 5xx by arm',kind='hard')
        check('nothing holds it' in told and '#1 watch failed twice, revert it' in whys(live+251*60),f'two readers and two sources did not confirm: {told}')
        act=offered(live+251*60,[idle]).get('1',{}).get('brief','')
        check(all(t in act for t in ('CONFIRMED by two readers','Queue worker: prepare the revert PR','no switch and no merge','Session session-a, which merged the PR',
              'or the Orchestrator sets the named switch to 0','product-hold 1','standing rollback order')),f'the revert brief lacks who does what: {act[:900]}')
        read(1,'not-enough-data','6 requests since the read before',live+481*60)
        check(items()['1']['state']=='open' and '#1 watch failed twice, revert it' in whys(live+482*60),'a thin sample cleared a failed watch')
        check('product-watch 1 ' in view(1,live+482*60).get('next',''),'a failed watch names no way to finish')
        read(1,'pass','0 of 500 requests failed after the fix deployed',live+500*60)
        check(items()['1']['state']=='closed','the watch did not finish after its last check')
        # Everything that must never become a revert.
        ob.note_product_merges(root,[pr(n) for n in range(11,17)])
        for at in (51,56):  # one of the six places is for a second look, so the sixth merge is read in the next round
            tick(live+at*60)
        for number in range(11,17):
            ob.product_smoke(root,number,'pass','the list opened and showed five rows',live+57*60)
        def twice(number,one,two,kinds=('hard','hard')):
            read(number,'fail',hard,live+61*60,*one,kind=kinds[0])
            read(number,'fail','a second look: '+hard,live+70*60,*two,kind=kinds[1])
            mine=[w for w in whys(live+71*60) if w.startswith(f'#{number} ')]
            return mine,view(number,live+71*60).get('next','')
        a,b=('m/t5 s5','edge log'),('m/t6 s6','gateway log')
        quiet=lambda told: not any('revert it' in w for w in told[0]) and 'revert PR' not in told[1]  # noqa: E731
        outage=twice(11,a,b,('shared','shared'))
        check(quiet(outage) and outage[0]==['#11 watch read a shared problem, no action'] and view(11,live+71*60).get('status')=='waiting',
              f'a provider outage read twice led to more than one report: {outage}')
        check(not [w for w in whys(live+71*60+86400) if w.startswith('#11 watch read')],'a shared problem is reported forever')
        soft=twice(12,a,b,('hard','soft'))
        check(quiet(soft) and soft[0]==['#12 watch read a soft problem, no action'],f'a soft second reading confirmed a hard one: {soft}')
        same=twice(13,a,('m/t5 s5','gateway log'))
        check(quiet(same) and same[0]==['#13 watch failed, second reading due'] and len(items()['13']['delivery']['watched'])==2,f'one reader confirmed itself: {same}')
        rotated=read(13,'fail',hard,live+75*60,'m/t5 s9','third log','srm')
        check('another reader AND from another source' in rotated,'the same terminal with a new session counted as another reader')
        # A retry of a read is no reading: one stays, it is not refused, and it covers no later check.
        kept=len(items()['13']['delivery']['watched'])
        again=read(13,'fail','the same read, sent again',live+121*60,*a,kind='hard',window=f'{live+61*60-900}/{live+61*60}')
        check('kept once' in again and 'still due' in again and len(items()['13']['delivery']['watched'])==kept,f'a retry was stored as a second reading: {again}')
        ob.append_locked(root,[r for r in ob.store_rows(root) if r['t']=='product-watch' and r['id']==items()['13']['id']][0])
        check(len(items()['13']['delivery']['watched'])==kept,'a row written twice was read as two readings')
        copy=twice(14,a,('m/t6 s6','Edge  LOG'))
        check(quiet(copy) and copy[0]==['#14 watch failed, second reading due'],f'two reads of one source confirmed each other: {copy}')
        held['15']='the PR carries a hold label'
        stopped=twice(15,a,b)
        check(quiet(stopped) and stopped[0]==['#15 watch failed twice, on hold: the PR carries a hold label'] and 'on hold: the PR carries a hold label' in stopped[1]
              and 'revert' not in stopped[1].split('Record each new reading')[0].lower().replace('standing rollback',''),f'a hold did not stop the revert: {stopped}')
        held['16']=ValueError('no journal')
        blind=twice(16,a,b)
        check(quiet(blind) and 'the hold state could not be read (ValueError)' in blind[1],f'an unreadable hold state let a revert through: {blind}')
        # The hold is asked again right before acting, and an older answer does not cover a newer fail.
        held.clear()
        def ask(number,at):
            with patch.object(guarded_rollback,'github',return_value=route),patch.object(guarded_rollback,'rollback_hold',side_effect=hold), \
                 patch.object(ob,'read_in_transcript',side_effect=lambda r,n: r['reader'] not in invented), \
                 patch.object(guarded_rollback,'owner_elsewhere',side_effect=lambda where,q: elsewhere.get(q['pr'],{})), \
                 patch.object(guarded_rollback,'owned_merge',side_effect=owns):
                return ob.product_hold(root,number,at)
        check(ask(15,live+80*60)=='' and 'CONFIRMED' in view(15,live+81*60)['next'],'a lifted hold still held')
        check('No merge record names a session' in view(15,live+81*60)['next'] and '.merged_by.login' in view(15,live+81*60)['next'],
              'a merge record of another head named an actor')
        check(ask(16,live+80*60)=='' and 'its native proof is missing, so only the Orchestrator' in view(16,live+81*60)['next'],
              'a merge without native proof was given to its session')
        # A worker on another machine merged it: that machine answers, with the holds typed there.
        elsewhere['16']=dict(session='session-far',machine='box-b',hold='')
        check(ask(16,live+81.1*60)=='' and 'Session session-far on box-b, which merged the PR by its native record, or the Orchestrator' in view(16,live+81.2*60)['next'],
              'a merge made on another machine was not credited to its session')
        elsewhere['16']['hold']='a native hold supersedes guarded rollback'
        check('native hold' in ask(16,live+81.3*60) and 'revert PR' not in view(16,live+81.4*60)['next'],'a hold typed on the other machine did not stop the revert')
        elsewhere.clear()
        # One worker can set another terminal and session in its shell. A read its own transcript does not show confirms nothing.
        invented.add('m/t6 s6')
        faked=ask(16,live+81.5*60)
        check(faked.endswith(' by m/t6 s6') and 'no native transcript' in faked and 'revert PR' not in view(16,live+81.6*60)['next'],f'an invented reader led to a revert: {faked}')
        invented.clear()
        with tempfile.TemporaryDirectory() as home, patch.object(ob.Path,'home',return_value=Path(home)), patch.dict(os.environ,CODEX_HOME=home+'/.codex'):
            sid,other='11111111-aaaa','22222222-bbbb'
            cmd='obligations.py product-watch 16 --result fail --class hard --source "gateway  log" --window "10:00/11:00" --evidence "x"'
            said=lambda text: json.dumps(dict(message=dict(content=[dict(type='tool_use',id='x',name='Bash',input=dict(command=text))])))+'\n'  # noqa: E731
            folder=Path(home)/'.claude/projects/p'; folder.mkdir(parents=True)
            (folder/f'{sid}.jsonl').write_text(said('python3 ~/.agents/bin/'+cmd))
            # An older pass, a soft fail, an older window, another PR, and talk about the command: none is this read.
            (folder/f'{other}.jsonl').write_text(json.dumps(dict(message=dict(content=cmd)))+'\n'+''.join(said(cmd.replace(a,b)) for a,b in (
                ('fail --class hard','pass'),('hard','soft'),('10:00/11:00','08:00/09:00'),('watch 16','watch 161'),('gateway','edge')))
                +''.join(map(said,("printf '%s' '"+cmd+"'",'echo '+cmd,"printf '%s ' ';' "+cmd,'cat <<E\npython3 '+cmd+'\nE',cmd.replace('watch 16','watch 161').replace('"x"','16'),"echo '"+cmd))))
            check(all(ob.ran_read(text,dict(source='gateway log',window='10:00/11:00',result='fail',kind='hard'),16) for text in (
                cmd,'cd ~/x && python3 ~/.agents/bin/'+cmd+' 2>&1 | tail -3','A=1 python3 /a/'+cmd.replace('--source "','--source="'),'ls\npython3 bin/'+cmd+'\necho "a (b); c"')),
                'an ordinary way to run the command was not seen')
            rollout=Path(home)/'.codex/sessions/2026/12/24'; rollout.mkdir(parents=True)
            (rollout/'rollout-1-33333333-cccc.jsonl').write_text(json.dumps(dict(payload=dict(type='function_call',arguments=json.dumps(dict(cmd=cmd)))))+'\n')
            shown=lambda who: ob.read_in_transcript(dict(reader=who,source='gateway log',window='10:00/11:00',result='fail',kind='hard'),16)  # noqa: E731
            check(shown('m/t1 '+sid) and shown('m/t3 33333333-cccc'),'a read its own session made was not found')
            check(not any(map(shown,('m/t2 '+other,'m/t9 99999999-dddd','m/t1'))),
                  'an older or other read, talk about one, an unknown session or a bare terminal counted as the read')
        # A signed manual observation holds the agent as well, whoever set it: the scope does not say why. Another merge's does not.
        signed.append(dict(scope=dict(repo='o/r',original_pr=99,original_merge_sha=sha(99),mitigation_mode='manual')))
        check(ask(16,live+82*60)=='','the manual mode of another PR held this one')
        signed.append(dict(scope=dict(repo='o/r',original_pr=16,original_merge_sha=sha(16),exposed_at='2026-12-20T00:00:00Z',mitigation_mode='manual')))
        signed.append(dict(scope=dict(repo='o/r',original_pr=16,original_merge_sha=sha(16),exposed_at='2026-12-21T00:00:00Z',mitigation_mode='auto')))
        latched=ask(16,live+83*60)
        check('manual mode' in latched and quiet(([w for w in whys(live+84*60) if w.startswith('#16 ')],view(16,live+84*60)['next'])) and 'Orchestrator' in view(16,live+84*60)['next'],
              f'a latched manual mode, or a later auto marker, let a revert through: {latched}')
        signed.clear()
        ob.append_locked(root,dict(t='product-watch',id=items()['15']['id'],result='fail',kind='hard',reader='m/t7 s7',source='db',window='w7',evidence=hard,at=live+90*60))
        check('before the hold check has answered' in view(15,live+91*60)['next'] and quiet((whys(live+91*60),'')) ,'an old hold answer covered a newer fail')
        # A failed deploy starts no clock; the re-run that repairs it does.
        check(not (items()['4']['delivery'].get('watch') or {}).get('checks'),'a failed deploy started the checks')
        red.clear()
        tick(live+510*60)
        check(len(items()['4']['delivery']['watch'].get('checks') or [])==5,'the repaired deploy did not start the watch')
        before=len(ob.store_rows(root))
        tick(live+511*60)
        check(len(ob.store_rows(root))==before,'an unchanged reading was written again')
    # A PR with a frozen acceptance plan keeps that row untouched and gets the watch on a row beside it.
    with tempfile.TemporaryDirectory() as raw,patch.object(ob,'register'),patch.object(guarded_rollback,'signed_rows',return_value=[]):
        root=Path(raw).resolve()
        for cmd in (['init','-q'],['remote','add','origin','https://github.com/o/r.git']):
            subprocess.run(['git','-C',str(root),*cmd],check=True,capture_output=True)
        (root/'.context').mkdir()
        ob.append_locked(root,dict(t='open',id='product-plan',source='product',session='sid',owner='t1',item='Verify shipped product criteria',next='smoke',
            repo='o/r',pr='8',head=sha(108),criteria=[dict(id='c',signal='s',cadence_seconds=300,deadline_seconds=900,offset=0)]))
        for _ in range(2):
            ob.note_product_merges(root,[pr(8)])
        tick(live+60)
        rows=ob.store_state(root)[0]
        beside=rows.get('product-watch-8-'+sha(108),{})
        check(len(rows)==2 and len((beside.get('delivery') or {}).get('watch',{}).get('checks') or [])==5 and not rows['product-plan'].get('watch')
              and rows['product-plan']['landed_at']==merged,f'a PR with a frozen plan got no watch, or its plan row changed: {rows}')
        check([r['number'] for r in ob.product_known_merges(root)]==[8],'the watch row counted as a second merge')
        due=next(r for r in ob.collect(root,'',now=live+16*60,facts={})[0] if r['id']==beside['id'])
        check('Watch check +15 min' in due['next'] and 'smoke is open' not in due['next'],'the watch beside a plan is not handed out, or asks for the smoke of the plan')
        ob.append_locked(root,dict(t='product-watch',id=beside['id'],result='pass',kind='',reader='m/t5 s5',source='edge log',evidence='0 of 90 requests failed',at=live+481*60))
        after=ob.store_state(root)[0]
        check(after[beside['id']]['state']=='closed' and after['product-plan']['state']=='open','ending the watch closed the plan, or did not end')


deploy_watch_contract()

conditional_promise_isolation()



def cut_message_contract():
    """An agent's message delivered in two pieces: the second piece has words, a closing tag and no opening one."""
    import typed_messages as tm
    tail = "to reload and restart voice. Not checked by me: a real spoken check needs paid calls. Starting now.</hc>"
    for name, text, want in (
            ("the tail of a cut message", tail, ""),
            ("a lone closing tag", "</hc>", ""),
            ("the tail of a cut paste", "and restart the server.\n</pasted_content id=\"bf3d\">", ""),
            ("his words after a tail", tail + "\nmake the arrow bigger please", "make the arrow bigger please"),
            ("his words before a whole message", "make the arrow bigger please <hc from=\"t9\">done, sha abc</hc>",
             "make the arrow bigger please"),
            ("a worker's name and terminal", "simcheck-2661 (t18z): prep done on dc3747b28, nothing booted.", ""),
            ("a worker's name", "simcheck-2661: stopped. Repeat and older build cancelled.", ""),
            ("a worker's name and state", "dropped-tests-learnings done: no dropped test has a winner missing.", ""),
            ("a report from a machine that keeps no note here", "REPORT: status #12 page is built, NOT pushed. Red first, then green.", ""),
            ("a report from another machine's worker", "REPORT: done. From t1d5: AB-12 checks = 07df82abb. Unrun. It needs a run.", ""),
            ("a report on a push", "REPORT: done. #12 pushed: 4f9e25817 (one test: red before, 3 green). Next: point 3.", ""),
            ("a report that goes on", "REPORT: progress. Both pushed, start CI on both. Not run in a browser here.", ""),
            ("a report's other heads", "BLOCKED: the build waits for a key.", ""),
            ("his order that starts like one", "report the numbers again please", "report the numbers again please"),
            ("his shorthand for a PR", "pr-2706: merge", "pr-2706: merge"),
            ("his remark on a part", "sign-in: make the button bigger", "sign-in: make the button bigger"),
            ("his words with no tag at all", "make the arrow bigger please", "make the arrow bigger please")):
        check(ob.own_words(text) == want, f"cut message, asks: {name}: {ob.own_words(text)!r}")
        check(tm.own_text(text) == want, f"cut message, typed words: {name}: {tm.own_text(text)!r}")


def agent_records_archive_contract():
    """One rule files a record as an agent's and archives it (two live files were refused by a second rule, 25 Dec 2026)."""
    import intent_intake as rule
    def kept(text):
        return rule.peer_spill(rule.ledger_format()[1] + f"\n## 2026-12-14T16:28:28Z · peer · session fast\n\n```\n{text}\n```\n", "fast")
    packet = '<hc from="worker">status</hc>'
    forms = {'a report pasted under its agent': '<pasted_content id="d12f">\n[from t9] #7 stands, no result\n</pasted_content id="d12f">',
             "Herdr's own note": '<hc>t9 build-it is blocked (permission). See: hc read t9</hc>',
             'two packets in one message': packet + "\n" + '<hc>t9 build-it exited (exit 129). Read: hc read t9</hc>',
             'a subagent hand-back': '<agent-message from="a1">\n[Subagent hand-back] done\n</agent-message>'}
    for name, text in forms.items():
        check(rule.peer_transport_only(text) and kept(text), "what the writer files as an agent's the archive takes: " + name)
        check(not kept(text + "\nHold this operation"), "words beside it keep the gate closed: " + name)


def recorder_line_contract():
    """23 Dec 2026: one entry with no match held 3,210 messages of one session for eight days."""
    import hashlib
    import intent_intake as intake
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve() / "home"
        repo, trace = home / "project", home / "trace.jsonl"
        home.mkdir()
        subprocess.run(["git","init","-q",str(repo)],check=True)
        (repo / ".git/info/exclude").write_text(".context/\n")
        ledger = repo / ".context/intent-ledger.md"
        event = dict(cwd=str(repo),session_id="fast",transcript_path=str(trace),hook_event_name="UserPromptSubmit")
        env = dict(HOME=str(home), CLAUDE_PROJECT_DIR=str(repo), AGENT_HOME=str(Path(__file__).resolve().parent.parent), AGENT_DELEGATED_WORKER="",
                   AGENT_SESSION_ROOT_DIR=str(home/"anchors"), AGENT_INTENT_LEDGER="on", AGENT_SESSION_RESUMED="0")
        with patch.dict(os.environ,env):
            with patch("prompt_hook.deferred_context", return_value=""):
                intake.fast_submit(dict(event, prompt="Start here", transcript_path=""))
            intake.pending_dir("fast").mkdir(parents=True)
            def waits(text, age, **row):
                """A prompt the foreground left in the line `age` seconds ago, and its transcript row."""
                if row:
                    with trace.open("a") as native:
                        native.write(json.dumps(dict(row, sessionId="fast"))+"\n")
                name = intake.pending_dir("fast") / f"{time.time_ns():020d}-{os.urandom(16).hex()}.json"
                intake.save_pointer(name, dict(sid="fast",trace=str(trace),offset=0,cwd=event["cwd"],at=time.time()-age,
                                               legacy=True,sha256=hashlib.sha256(text.encode()).hexdigest()))
                return name
            person = dict(type="user",origin={"kind":"human"})
            trace.write_text("")
            lost = waits("never written down", 700)
            herdr = waits("/typed through Herdr", 600, **person, promptSource="sdk", message={"content":"/typed through Herdr"})
            midturn = waits("/typed while it worked", 500, type="queue-operation", operation="enqueue", content="/typed while it worked")
            timer = waits("/a timer's prompt", 400, type="user", isMeta=True, promptSource="system", message={"content":"/a timer's prompt"})
            peer = waits("[from t9] <b>ordered</b>", 300, **person, promptSource="sdk", message={"content":"[from t9] <b>ordered</b>"})
            young = waits("not in the transcript yet", 30)
            behind = waits("/after the young one", 20, **person, message={"content":"/after the young one"})
            with open(intake.pending_dir("fast") / ".recover.lock", "w") as other:
                fcntl.flock(other, fcntl.LOCK_EX)
                intake.recover(event)
                check(lost.exists() and herdr.exists(), "a second pass on the same line leaves it to the first")
            with patch.object(intake, "PASS_S", 120):  # a loaded machine needs more than one live pass for these
                held = ledger.with_name(ledger.name + ".lock")
                held.mkdir()
                intake.recover(event)
                check(herdr.exists() and herdr.name in {p.name for p in intake.pending_dir("fast").glob("*.json")},
                      "words that are known wait for a locked ledger, however old they are")
                held.rmdir()
                intake.recover(event)
            kept = ledger.read_text()
            check(kept.count("/typed through Herdr")==1 and kept.count("/typed while it worked")==1,
                  "a prompt typed through Herdr and one typed mid-turn reach the ledger")
            aside = Path.home() / ".agents/.intent-ledger/unread/fast" / lost.name
            check(aside.exists() and (aside.parents[2] / "fast.unrecorded").exists() and not lost.exists(),
                  "an entry with no match leaves the line after its time, is kept, and marks the record incomplete")
            check("a timer's prompt" not in kept and not timer.exists(), "a timer's prompt is no ask and leaves the line")
            check(re.search(r"· peer · session fast\n+`+\n\[from t9\]", kept), "an agent's named message is no ask of his")
            check(young.exists() and behind.exists() and "/after the young one" not in kept, "a young entry still holds its place")
            typed_at = time.strftime("%Y-%m-%dT%H:%M", time.gmtime(json.loads(young.read_text())["at"] - 470))
            check(re.search(re.escape(typed_at) + r":\d\dZ · ask · session fast\n+`+\n/typed while it worked", kept),
                  "a recovered prompt keeps the time it was typed")
            # 31 Dec 2026: each waiting entry started some fifty programs, a pass took four to ten of them, and 386 waited in one line.
            dies = """if 1:
                import json, os, sys, intent_intake as i
                real, count = i.append_once, []
                def append(*a, **k):
                    count.append(1)
                    if len(count) == 5 and sys.argv[1] == "before":
                        os.write = lambda *_: os.kill(os.getpid(), 9)
                    real(*a, **k)
                    if len(count) == 5:
                        os.kill(os.getpid(), 9)
                i.append_once = append
                i.recover(json.loads(sys.argv[2]))"""
            run, line = subprocess.run, lambda: sorted(intake.pending_dir("fast").glob("*.json"))
            for spot in ("before", "after"):
                for path in line():
                    path.unlink()
                said = [("[from t9] <b>part %d</b>", "Look at <b>part %d</b>", "Do part %d")[n % 3] % n + " " + spot for n in range(10)]
                for n, text in enumerate(said):
                    waits(text, 100 - n, **person, message={"content": text})
                ended = run([sys.executable, "-c", dies, spot, json.dumps(event)], cwd=Path(intake.__file__).parent, capture_output=True, text=True)
                check(ended.returncode == -9 and held.is_dir() and len(line()) == 6 and "target" in json.loads(line()[0].read_text()),
                      f"the pass was not killed {spot} the fifth line is written: {ended.stderr[-300:]}")
                intake.recover(event)
                check(len(line()) == 6, "a young lock may still have an owner")
                os.utime(held, (0, 0))
                starts = []
                with patch.object(intake, "PASS_S", 120), patch.object(subprocess, "run", lambda argv, **k: (starts.append(argv[0]), run(argv, **k))[1]):
                    intake.recover(event)
                written = re.findall(r"(?m)· (\w+) · session fast\n+`+\n(.* " + spot + ")$", ledger.read_text())
                check(written == [("peer" if "t9" in text else "ask", text) for text in said] and not line() and not held.exists(),
                      f"ten waiting entries, killed {spot} the fifth line: each once and in order: {written}")
                check(starts == ["git", "git"], f"the whole line is one start and one look at the folder: {starts}")
    late_ask_contract()


def late_ask_contract():
    """23 Dec 2026: 1,200 asks of eight days came back at once. Each waits for a verdict; none starts a worker."""
    import work_queue
    now = time.time()
    head = lambda age, kind="ask", sid="s1": time.strftime("## %Y-%m-%dT%H:%M:%SZ", time.gmtime(now - age)) + f" · {kind} · session {sid}\n\n```\n"
    text = (head(7200) + "please build the export page for the team\n```\n\n" + head(3000) + "please rename the export button to Download\n```\n\n"
            + head(5400) + "please recovered ask of this morning, fix the login\n```\n\n"
            + head(60) + "[from session-rotate] Simon ordered every session restarted onto the current model\n```\n\n"
            + head(50) + "post-merge suite on ba258d24d7e3 failed one criterion, no landing reverted\n```\n\n"
            + head(45) + "[Image: source: /tmp/shot.png]\n```\n\n"
            + head(42) + "[Image #88] move these options up to match the other screens\n```\n\n"
            + head(40) + "please check from my phone that the login works\n```\n")
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, AGENT_SENDS_STORE=str(Path(tmp) / "sends")):
        rows, _ = ob.collect(tmp, text, now=now)
        asks = {r["item"]: r for r in rows if r.get("source") == "ask"}
        check(sorted(r[:21] for r in asks) == ["[Image #88] move thes", "please build the expo", "please check from my ", "please recovered ask ", "please rename the exp"],
              "an ask that opens with a picture is his; a named agent message and a suite notice are not")
        held = {item for item, r in asks.items() if work_queue.needs_triage(r, now)}
        check(held == {"please recovered ask of this morning, fix the login"}, "only the ask written down late waits for a verdict")
        ready = [dict(r, status="overdue") for r in asks.values()]
        check(not work_queue.open_work(tmp, prs=[], obligation_rows=ready), "his words without a next step start no worker (24 Dec 2026, 10:10)")
        planned = [dict(r, next="rename it in header.tsx too") for r in ready if "export" in r["item"] or "recovered ask" in r["item"]]
        started = " ".join(brief for _, brief in work_queue.open_work(tmp, prs=[], obligation_rows=planned))
        check("recovered ask" not in started and "rename the export" in started, "one written down late starts none either; today's with a step still does")


recorder_line_contract()
agent_records_archive_contract()
cut_message_contract()
needs_you_contract()
product_observation_contract()
product_observation_contract(unread_rotation=True)

def result_publication_fetch_contract():
    import contextlib, datetime, io, subprocess
    from unittest.mock import patch
    import config_home
    with tempfile.TemporaryDirectory(prefix='result-publication-') as tmp:
        root=Path(tmp)
        def git(*args, env=None):
            return subprocess.check_output(['git','-C',str(root),'-c','user.name=Fixture',
                '-c','user.email=fixture@example.invalid',*args],text=True,env=env).strip()
        subprocess.run(['git','init','-q',str(root)],check=True,capture_output=True)
        stamp=1700000000
        def commit(value,at):
            (root/'engine.py').write_text('RESULT_SCHEMA='+str(value)+'\n')
            git('add','engine.py')
            when=datetime.datetime.fromtimestamp(at,datetime.timezone.utc).isoformat()
            git('commit','-qm','fixture',env={**os.environ,'GIT_AUTHOR_DATE':when,'GIT_COMMITTER_DATE':when})
            return git('rev-parse','HEAD')
        old=commit(0,stamp)
        new=commit(1,stamp+100)
        git('update-ref','refs/remotes/origin/main',new)
        log=root/'.git/logs/refs/remotes/origin/main';log.parent.mkdir(parents=True,exist_ok=True)
        def entry(before,at,action='fetch origin: fast-forward'):
            log.write_text(f'{before} {new} Fixture <fixture@example.invalid> {at} +0000\t{action}\n')
        original=ob.product_rollout_epoch
        def epoch():
            return original(root,marker='RESULT_SCHEMA=1',path='engine.py',allow_fetch=True)
        with patch.object(config_home,'is_home',return_value=(False,'fixture server')):
            observed=stamp+160
            entry(old,observed)
            check(epoch()==observed,'bounded server fetch did not establish the local result cutoff')
            gate_spec=importlib.util.spec_from_file_location('publication_gate',Path(__file__).with_name('pr-landing-gate.py'))
            gate=importlib.util.module_from_spec(gate_spec);gate_spec.loader.exec_module(gate)
            def scoped_epoch(*args,**kwargs):
                check(kwargs.get('allow_fetch') is True,'format gate failed to request the bounded server proof')
                return epoch()
            def policy(created):
                record={'head':{'sha':'a'*40},'created_at':created}
                with patch.dict(sys.modules,obligations=ob), patch.object(ob,'product_rollout_epoch',side_effect=scoped_epoch), \
                     patch.object(gate,'gh',return_value=record),patch.object(sys,'argv',['gate','--repo','acme/app','--pr','7','--security-policy','--head','a'*40]),contextlib.redirect_stdout(io.StringIO()) as out:
                    result=gate.main()
                return result,out.getvalue()
            date=lambda at:datetime.datetime.fromtimestamp(at,datetime.timezone.utc).isoformat()
            result,text=policy(date(observed-1))
            check(result==0 and 'LEGACY_SECURITY:' in text,'PR opened before the server fetch was not eligible for the migration note')
            result,text=policy(date(observed+1))
            check(result==1 and 'LEGACY_SECURITY:' not in text,'PR opened after the server fetch skipped the new stage')
            try:
                original(root,marker='RESULT_SCHEMA=1',path='engine.py')
                check(False,'default product-plan publication policy started accepting fetches')
            except ValueError:
                check(True,'product-plan default stays unchanged')
            for before,at,why in (('0'*40,observed,'fresh clone'),(old,stamp+100+2*86400,'late fetch')):
                entry(before,at)
                try: epoch(); check(False,why+' supplied a result cutoff')
                except ValueError: check(True,why+' stays strict')
                check(policy(date(stamp))[0]==1,why+' grandfathered an existing PR')
            orphan=git('commit-tree',git('rev-parse',old+'^{tree}'),'-m','unrelated fixture')
            entry(orphan,observed)
            try: epoch(); check(False,'rewritten history supplied a result cutoff')
            except ValueError: check(True,'rewritten history stays strict')
            check(policy(date(stamp))[0]==1,'rewritten history grandfathered an existing PR')
        entry(old,observed)
        with patch.object(config_home,'is_home',return_value=(True,'fixture home')):
            try: epoch(); check(False,'home used fetch evidence instead of its push')
            except ValueError: check(True,'home fetch stays strict')
            entry(old,stamp+100+2*86400,'update by push')
            check(epoch()==stamp+100+2*86400,'home lost its verified push transition')
            # A stale branch landing can repeat an old->marker transition; order is not a new epoch.
            first=log.read_text().replace(str(stamp+100+2*86400),str(observed))
            later=log.read_text()
            log.write_text(later+first)
            check(epoch()==observed,'later stale-branch push moved the first publication cutoff')
            check(original(root,marker='RESULT_SCHEMA=1',path='engine.py')==observed,
                  'product plans did not use the earliest qualifying publication')



result_publication_fetch_contract()



def publication_two_push_contract():
    import subprocess, config_home
    from unittest.mock import patch
    with tempfile.TemporaryDirectory(prefix='two-real-pushes-') as tmp:
        root=Path(tmp)/'config';remote=Path(tmp)/'origin.git'
        subprocess.run(['git','init','--bare','-q',str(remote)],check=True)
        subprocess.run(['git','init','-q','-b','main',str(root)],check=True)
        def git(*args):return subprocess.check_output(['git','-C',str(root),'-c','user.name=Fixture','-c','user.email=fixture@example.invalid',*args],text=True,stderr=subprocess.DEVNULL).strip()
        (root/'engine.py').write_text('RESULT_SCHEMA=0\n');git('add','.');git('commit','-qm','before');git('branch','late')
        git('remote','add','origin',str(remote));git('push','origin','main')
        (root/'engine.py').write_text('RESULT_SCHEMA=1\n');git('commit','-qam','publish');published=git('rev-parse','HEAD');git('push','origin','main')
        log=root/'.git/logs/refs/remotes/origin/main';lines=log.read_text().splitlines();before=lines[-1].split()[0]
        git('checkout','late');(root/'other.txt').write_text('late branch\n');git('add','.');git('commit','-qm','late work');git('merge','--no-ff','main','-m','merge published main')
        merged=git('rev-parse','HEAD');git('checkout','main');git('merge','--ff-only','late');git('push','origin','main')
        stamp=1700000000
        log.write_text(f'{before} {published} Fixture <fixture@example.invalid> {stamp} +0000\tupdate by push\n{published} {merged} Fixture <fixture@example.invalid> {stamp+60} +0000\tupdate by push\n')
        with patch.object(config_home,'is_home',return_value=(True,'fixture home')):
            got=ob.product_rollout_epoch(root,marker='RESULT_SCHEMA=1',path='engine.py')
        check(got==stamp,'fixed: actual publish then pre-cut branch merging main moved the publication date')
        ghost='f'*40
        got=ob.marked_commits(root,[before,published,merged,ghost],'engine.py','RESULT_SCHEMA=1')
        check(got=={before:False,published:True,merged:True,ghost:None},'fixed: the batch read mixed up its commits: '+repr(got))
        check(ob.marked_commits(root,[published],'absent.py','RESULT_SCHEMA=1')=={published:False},'fixed: a missing file read as unreadable')
        log.write_text(f'{ghost} {published} Fixture <fixture@example.invalid> {stamp} +0000\tupdate by push\n')
        try: ob.product_rollout_epoch(root,marker='RESULT_SCHEMA=1',path='engine.py');check(False,'fixed: an unreadable commit granted a date')
        except ValueError: pass


publication_two_push_contract()


def after_merge_contract():
    """24 Dec 2026: five orders were called done at the merge while a step was left (a store text, an app version, a reply in a
    thread, a value in a vault). The merge closes the order; each further step stays, with an owner, a time and a proof."""
    import guarded_rollback
    import work_queue
    from unittest.mock import patch
    merged=ob.STEP_FROM+2*86400+9*3600
    live=merged+300
    due=merged+ob.STEP_DUE_S
    sha=lambda n: f'{n:040x}'  # noqa: E731
    iso=lambda v: dt.datetime.fromtimestamp(v,dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')  # noqa: E731
    for quote,parts in (('merge #7 and tell Dana',['tell Dana']),('merge #7, 25%',['25%']),('merge and deploy for 25% and tell dana',['deploy for 25%','tell dana']),
                        ('merge https://x.test/o/r/pull/7 and reply',['reply']),('merge #7 and #8',[]),('merge and deploy it',[]),('merge when ready',[]),
                        ('merge #7 but ensure no page gets slower, then merge when ready',[]),('merge if that is the right call',[]),
                        ('merge #7 and tell Dana once it is merged',['tell Dana']),('merge #7 and check that it can merge',[])):
        check(ob.further_steps(quote)==parts,f'the further steps of {quote!r}: {ob.further_steps(quote)}')
    body=('## Deploy TLDR\n\nNo app build needed.\n\n1. Merge this PR. The site deploys on its own.\n   - Check: the run ends green.\n'
          '   - Smoke: open the page.\n2. Paste the new list text into the shop listing.\n   - Check: the listing shows the new text.\n'
          '3. [x] Set the colour.\n4. Ship the next app versions\n   with the next release.\n5. Smoke: look once more.\n6. **Rollback** on two errors:\n   ```sql\n   update shop set share = 0;\n   ```\n\nSafe to merge alone.\n\n## Summary\n\n1. Not a step.\n')
    read=[(x['text'],x['proof']) for x in ob.tldr_steps(body)]
    check(read==[('Paste the new list text into the shop listing.','Check: the listing shows the new text.'),('Ship the next app versions with the next release.','')],
          f'the Deploy TLDR steps: {read}')
    keyed=ob.tldr_steps('## Deploy TLDR\n\n1. Merge this PR.\n\nMissing key: SHOP_TOKEN | Dana | the vault | the new price source\n**Missing key:** half a line\n')
    check([(x['text'],x['proof']) for x in keyed]==[('Remind Dana to add the key SHOP_TOKEN (the vault), once a day until it is there','the key works: the new price source')],
          f'a missing key left no reminder: {keyed}')
    check(ob.tldr_smokes(body)==['Smoke: open the page.','Smoke: look once more.'],'the Smoke lines moved')
    check([ob.tldr_steps('1. Set it.'),ob.tldr_steps(None)]==[[],[]],'a body without a Deploy TLDR produced a step')
    bodies={1:'## Deploy TLDR\n\n1. Merge.\n   - Smoke: open the list.\n',2:body,3:'## Deploy TLDR\n\n1. Merge.\n2. Fill the board.\n',
            4:'## Deploy TLDR\n\n1. Merge.\n2. Fill the board.\n'}
    def route(args):
        path=args[1]
        if '/files?' in path:
            return [dict(filename='app/x.ts')]
        if '/pulls/' in path:
            number=int(path.rsplit('/',1)[1])
            return dict(body=bodies.get(number,''),base=dict(ref='main'),user=dict(login='teammate' if number==4 else 'Owner'))
        if 'head_sha=' in path:
            number=int(path.split('head_sha=')[1][:40],16)
            return dict(workflow_runs=[dict(id=number*10,name='deploy',path='.github/workflows/deploy.yml',head_sha=sha(number),
                        status='completed',conclusion='success',created_at=iso(merged),updated_at=iso(live))])
        return dict(workflow_runs=[],workflows=[dict(name='deploy',path='.github/workflows/deploy.yml')])
    route.login='owner'
    with tempfile.TemporaryDirectory() as raw,patch.object(ob,'register'),patch.object(guarded_rollback,'signed_rows',return_value=[]):
        root=Path(raw).resolve()
        for cmd in (['init','-q'],['remote','add','origin','https://github.com/o/r.git']):
            subprocess.run(['git','-C',str(root),*cmd],check=True,capture_output=True)
        (root/'.context').mkdir()
        decision_ledger.append(root,{'t':'decision','id':'abcd0001','session':'s1','action':'merge','target':'1','quote':'merge #1 and tell Dana','condition':'now'})
        decision_ledger.append(root,{'t':'decision','id':'abcd0002','session':'s1','action':'merge','target':'5','quote':'merge #5','condition':'now'})
        pr=lambda n,at=merged: dict(number=n,headRefOid=sha(n+100),mergeCommit={'oid':sha(n)},url=f'https://github.com/o/r/pull/{n}',mergedAt=iso(at))  # noqa: E731
        ob.note_product_merges(root,[pr(n) for n in range(1,6)])
        def tick(at):
            with patch.object(guarded_rollback,'github',return_value=route),patch.object(ob.time,'time',return_value=at):
                return ob.observe_due_products(root,time.monotonic()+30)
        steps=lambda: {r['item']:r for r in ob.store_state(root)[0].values() if r['source']==ob.AFTER_MERGE}  # noqa: E731
        whys=lambda at: sorted(i['why'] for i in tick(at)['incidents'] if 'step' in i['why'])  # noqa: E731
        check(whys(merged+1800)==[],'a step was called late or missed before it was due')
        check(sorted(steps())==['Step after the merge of #1: tell Dana','Step after the merge of #2: Paste the new list text into the shop listing.',
                                'Step after the merge of #2: Ship the next app versions with the next release.','Step after the merge of #3: Fill the board.'],
              f"plain merges, another author's steps and ticked ones must make no row: {sorted(steps())}")
        told=steps()['Step after the merge of #1: tell Dana']
        check((told['owner'],told['due'],told['pr'])==(ob.AFTER_MERGE_OWNER,due,'1') and 'link of the sent message' in told['proof'] and told['id'] in told['next'],
              f'a step lacks its owner, time or proof: {told}')
        tick(merged+2100)
        check(sum(r['t']=='open' and r.get('source')==ob.AFTER_MERGE for r in ob.store_rows(root))==4,'a second read opened a step twice')
        view=lambda at,facts={}: {r['id']:r for r in ob.collect(root,'',now=at,facts=facts)[0] if r['source']==ob.AFTER_MERGE}  # noqa: E731
        done={'1':dict(state='MERGED',mergedAt=iso(merged))}
        check(view(merged+600,done)[told['id']]['status']=='waiting' and view(due+60,done)[told['id']]['status']=='overdue',
              'the merge closed the step, or it is not due at its own time')
        ob.store_add(root,dict(t='close',id='#1',ts=merged+700,evidence='merged'))
        check(told['id'] in view(merged+800,done),'a close of the whole PR closed its step')
        from types import SimpleNamespace
        report=f'<agent-message from="t9">REPORT TO ORCHESTRATOR: READY, merged | item: {told["id"]}</agent-message>'
        ob.reconcile_obligations(SimpleNamespace(root=root,sid='s1',now=merged+900,rows=list(view(merged+900,done).values()),tasks=[],
                                                 terms=[],terminal='',refresh=lambda: None,
                                                 prs={'1':dict(state='MERGED',url='https://github.com/o/r/pull/1')}),report)
        check(ob.store_state(root)[0][told['id']]['state']=='open','a report that the PR merged closed its step')
        check(work_queue.starts_nobody(view(due+60)[told['id']])==work_queue.AFTER_MERGE_HOLD,'the queue would start a worker to send a message')
        check(work_queue.given_to(dict(source='product',owner=ob.AFTER_MERGE_OWNER),None) is None,'the role on a PR check holds the queue with nobody there')
        # One message to the owner role when steps fall due; each once; typed by nobody else.
        sent=[]
        def send(where,text,target=None,answer=True):
            sent.append((text,target))
            return answer
        check(ob.after_merge_tell(root,send,merged+600)==0 and not sent,'something not due was told')
        check(ob.after_merge_tell(root,lambda *a: False,due+60)==0 and not [r for r in ob.store_rows(root) if r['t']=='after-merge-told'],
              'a message nobody typed counted as told')
        ob.product_smoke(root,1,'pass','the list opened and showed five rows',live+600)
        first=ob.after_merge_tell(root,send,due+60)
        check(first==len(sent[0][0].split('\n'))-2 and first>=4 and sent[0][1]==ob.AFTER_MERGE_OWNER and told['id'] in sent[0][0]
              and '#1 | watch check +15 min' in sent[0][0] and "not to the Orchestrator's own work" in sent[0][0],f'the one message: {first} {sent}')
        check(ob.after_merge_tell(root,send,due+60+ob.AFTER_MERGE_GAP_S)==0 and len(sent)==1,'a row was told twice')
        watched=next(r for r in ob.store_state(root)[0].values() if r['source']=='product' and r['pr']=='1')
        ob.store_add(root,dict(t='product-watch',id=watched['id'],result='pass',kind='',reader='m/t5 s5',source='log',window='a/b',evidence='no new errors',at=live+250*60))
        out=ob.alert_overdue(root,send,live+480*60+60)
        check(len(sent)==2 and sent[1][1]==ob.AFTER_MERGE_OWNER and '#1 | watch check +480 min' in sent[1][0] and out['messages']==1,f'a later check reached nobody: {sent[1:]} {out}')
        # The health list: late 30 minutes after due, and a step closed with no more than the merge is one without a proof.
        check(whys(due+ob.WATCH_LATE_S-60)==[],'a step was called late within its 30 minutes')
        check(whys(due+ob.WATCH_LATE_S+60)==[f'#{n} step after its merge is past due' for n in (1,2,3)],f'late steps: {whys(due+ob.WATCH_LATE_S+60)}')
        ob.store_add(root,dict(t='close',id=told['id'],ts=due,evidence=f'#1 merged {sha(1)[:12]}'))
        check('#1 has a further step without a row or a proof' in whys(due+60),'a step closed with the merge as its proof was not caught')
        ob.store_add(root,dict(t='close',id=told['id'],ts=due,evidence='sent to Dana, message link https://chat.example/p1'))
        check(whys(due+60)==[] and told['id'] not in view(due+60),'the proof of the step did not close it')
        for row in steps().values():
            if row['state']=='open':
                ob.store_add(root,dict(t='close',id=row['id'],ts=due,evidence='the listing read shows the new text'))
        check(whys(merged+2*86400)==[],'closed steps are still listed')
        # The catch: a row that was never made shows, whatever failed to make it.
        decision_ledger.append(root,{'t':'decision','id':'abcd0003','session':'s1','action':'merge','target':'5','quote':'merge #5 and post the note','condition':'now'})
        with patch.object(ob,'open_after_merge'):
            check('#5 has a further step without a row or a proof' in whys(merged+3600),'a step without a row was not caught')
            check('#5 has a further step without a row or a proof' not in whys(merged+ob.CALLED_DONE_S+3600),'the check reaches further back than three days')
        check(whys(merged+3600)==[] and 'Step after the merge of #5: post the note' in steps(),'an order logged after the merge got no row')
        # Watched in real use: no sample ever counted one, since that count needs a frozen plan and no merge had one (25 Dec 2026).
        seen=lambda: {k:tick(live+482*60)['values'][k] for k in ('watched','planned','real_use_verified')}  # noqa: E731
        check(seen()['watched']==0,'a merge whose watch still runs counted as watched')
        read=dict(t='product-watch',id=watched['id'],kind='',reader='m/t5 s5',source='log',window='c/d',evidence='no new errors at the end')
        ob.store_add(root,dict(read,result='pass',at=live+481*60))
        check(seen()==dict(watched=1,planned=0,real_use_verified=0),f'one merge was read on production to the end of its watch: {seen()}')
        blind=[dict(r,result='not-enough-data') for r in ob.store_state(root)[0][watched['id']]['delivery']['watched']]
        real=ob.product_state
        def unread(where):
            items=real(where)
            items[watched['id']]['delivery']['watched']=blind
            return items
        with patch.object(ob,'product_state',unread):
            check(seen()['watched']==0,'a watch that never had enough data counted as watched')


after_merge_contract()


def test_a_merge_row_waits_for_the_day_its_smoke_line_can_be_read():
    """31 Dec 2026: no merge's row could carry that day, so each was named as unknown again and again."""
    import datetime as dt
    import subprocess
    import time
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as raw:
        root=Path(raw).resolve()
        for cmd in (['init','-q'],['remote','add','origin','https://github.com/o/r.git']):
            subprocess.run(['git','-C',str(root),*cmd],check=True,capture_output=True)
        (root/'.context').mkdir()
        now=time.time()
        green,red=dict(state='success'),dict(state='failure',at=now)
        def merge(n,deploy=green,**more):
            ident=f'product-missing-{n}-'+str(n)*40
            ob.store_add(root,dict(t='open',id=ident,source='product',session='',owner='t1',repo='o/r',pr=str(n),head=str(n)*40,item='x',next='read it',
                                   criteria=[],checks=[],landed_at=now-2*86400,merge_sha='a'*40,**more))
            with ob.store_lock(root):
                ob.append_locked(root,dict(t='product-delivery',id=ident,deploy=deploy,smokes=['read the log'],steps=[],no_smoke=''))
            return ident
        waits,broke,fails,bare=merge(1),merge(2,red),merge(3),merge(4)
        ob.product_smoke(root,3,'fail','real: no mail came after the sale of 10:00')
        planned=merge(5)
        with ob.store_lock(root):
            ob.append_locked(root,dict(t='product-recovery',id=planned,criteria=[dict(id='c',deadline_seconds=10**7,cadence_seconds=10**7,signal='s')],owner='t1'))
        ob.store_add(root,dict(t='open',id='w1',source='promise',session='s',owner='t1',item='y',pr=''))
        day=lambda days: dt.datetime.fromtimestamp(now+days*86400,dt.timezone.utc).isoformat()  # noqa: E731
        def block(ident,why,until,*more):
            try:
                ob.main(['block',ident,why,*(['--until',until] if until else []),'--owner','t1','--root',str(root),*more])
                return ''
            except SystemExit as refused:
                return str(refused)
        check('at most 14 days' in block(waits,'the report runs on the first',day(15)),'a date 15 days out was taken')
        check('needs' in block(waits,'',day(3)),'a date with no reason was taken')
        check('frozen plan' in block(planned,'the report runs on the first',day(3)),'a planned check took a date')
        for ident in (waits,broke,fails):
            check(block(ident,'the report runs on the first',day(3))=='',f'a date was refused for {ident[:20]}')
        check(block(bare,'no day is known yet','')=='','a note without a date was refused')
        check(block('w1','waits for the report',day(3))=='','another kind of row lost its date')
        row=lambda ident: ob.store_state(root)[0][ident]  # noqa: E731
        check(row(waits)['quiet_until']==ob._local(day(3)) and row(waits)['next'].endswith('because the report runs on the first') and row(waits)['evidence']=='',
              f'the row does not carry its date and reason: {row(waits)}')
        check(all(not row(i).get('quiet_until') for i in (broke,fails,bare,planned)),'a failed or undated row is quiet')
        check(row(waits)['state']=='open','the date closed the row')
        status=lambda at: {r['id']:r['status'] for r in ob.collect(root,'',now=at,facts={})[0]}  # noqa: E731
        then=status(now+60)
        check((then[waits],then[broke],then[fails],then[bare])==('waiting','overdue','overdue','overdue'),f'before its day: {then}')
        check(status(now+3*86400+60)[waits]=='overdue','after its day the row is not due')
        late=[i['why'] for i in ob.observe_due_products(root,time.monotonic()-1)['incidents']]
        check(sorted(w.split()[0] for w in late)==['#2','#3','#4'],f'the reading names a dated line or keeps quiet about a failure: {late}')
        seats=dict(subs={'t1':dict(area=ob.AFTER_MERGE_AREA,scope='personal')},reviewers=set(),orchestrator='t9')
        sent=[]
        def alert(at):
            del sent[:]
            import agent_roles
            with patch.object(agent_roles,'area_seats',return_value=seats),patch.object(agent_roles,'home',return_value=('t1','')), \
                 patch.object(agent_roles,'pr_areas',return_value={}),patch.object(ob,'rehome',return_value=False),patch.object(ob,'_own_steps',return_value=0),patch.object(agent_roles,'on_it',return_value=True):
                ob.alert_overdue(root,lambda _root,text,target=None: sent.append(text) or True,at)
            return ' '.join(sent)
        named=lambda text: sorted(set(re.findall(r'product-missing-(\d)-',text)))  # noqa: E731
        first=alert(now+3600)
        check(named(first)==['2','3','4','5'],f'the list before the day: {first}')
        after=alert(now+3*86400+3600)
        check('1' in named(after) and re.search(r'product-missing-1-\S+ \| owner t1 \| x \| no proof yet; check overdue',after),f'the day is over: {after}')
        check('1' not in named(alert(now+3*86400+3*3600)),'it is named twice')


test_a_merge_row_waits_for_the_day_its_smoke_line_can_be_read()


def test_a_merge_with_nothing_in_production_takes_its_reading_as_proof():
    """31 Dec 2026: a merge of tests only was closed by the very read that asked for a Smoke line to be added, so it was dated as open."""
    import contextlib
    import io
    import subprocess
    import time
    import guarded_rollback
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as raw, patch.dict(os.environ,AGENT_CONFIG_DB='off'):
        root=Path(raw).resolve()
        for cmd in (['init','-q'],['remote','add','origin','https://github.com/o/r.git']):
            subprocess.run(['git','-C',str(root),*cmd],check=True,capture_output=True)
        (root/'.context').mkdir()
        files={'1':'web/e2e/list.spec.ts','2':'web/src/list.ts','3':'web/e2e/menu.spec.ts'}
        deploy=dict(state='success')
        def route(args):
            number=args[1].split('/pulls/')[1].split('/')[0]
            if '/files?' in args[1]:
                return [dict(filename=files[number])]
            return dict(body='## Deploy TLDR\n\n1. Merge.\n',base=dict(ref='main'),changed_files=1,user=dict(login='me'))
        route.login='me'
        for n in files:
            ob.store_add(root,dict(t='open',id=f'product-missing-{n}-'+n*40,source='product',session='',owner='t1',repo='o/r',pr=n,head=n*40,
                                   item='x',next='read it',criteria=[],checks=[],landed_at=time.time()-3600,merge_sha='a'*40,watch=True))
        row=lambda n: ob.store_state(root)[0][f'product-missing-{n}-'+n*40]  # noqa: E731
        def smoke(n):
            try:
                return ob.product_smoke(root,int(n),'pass','the browser job on main ended green')
            except ValueError as refused:
                return str(refused)
        with patch.object(guarded_rollback,'github',return_value=route),patch.object(guarded_rollback,'signed_rows',return_value=[]), \
             patch.object(ob,'merge_deploy',side_effect=lambda *a: dict(deploy)),patch.object(ob,'merge_orders',return_value={}):
            said=smoke('1')
            check('smoke pass recorded' in said and 'nothing had to be read' in said,f'a merge of tests only was refused its proof: {said}')
            check(row('1')['state']=='closed' and row('1')['delivery']['smoke']['result']=='pass',f'it did not close with that proof: {row("1")}')
            check('add one' in smoke('2') and row('2')['state']=='open','a merge with a shipped file was taken without a Smoke line')
            deploy['state']='pending'
            check('no successful deploy' in smoke('3') and row('3')['state']=='open','a proof was taken before the deploy succeeded')
        heard=io.StringIO()
        with contextlib.redirect_stderr(heard):
            ob.main(['block',row('1')['id'],'read it on the second','--owner','t1','--root',str(root)])
        check('closed already' in heard.getvalue(),f'a note on a closed merge row looked like a wait: {heard.getvalue()!r}')


test_a_merge_with_nothing_in_production_takes_its_reading_as_proof()


def test_a_note_on_how_to_undo_a_release_is_no_step():
    """31 Dec 2026: "To roll back, revert this change" stood as a row that somebody owed."""
    steps=ob.tldr_steps('## Deploy TLDR\n\n1. Merge this PR.\n2. To roll back, revert this change. The browser jobs stay.\n'
                        '3. If the sweep starts duplicate fixes, revert this commit.\n4. **To undo** it, set the switch to 0.\n'
                        '5. If the key is missing, add it. Rollback: revert.\n6. Turn the switch on and tell Dana how to revert it.\n')
    check([x['text'] for x in steps]==['If the key is missing, add it. Rollback: revert.','Turn the switch on and tell Dana how to revert it.'],
          f'a note on how to undo became a step, or a step was lost: {steps}')


test_a_note_on_how_to_undo_a_release_is_no_step()


def test_a_deploy_reading_that_fails_says_why_and_becomes_a_row():
    """27 Dec 2026: each read timed out, its error went nowhere, and the same slow merges came first for four days."""
    import guarded_rollback
    from unittest.mock import patch
    now=dt.datetime.fromisoformat('2026-12-29T15:05:00+07:00').timestamp()
    with tempfile.TemporaryDirectory() as raw, patch.dict(os.environ,AGENT_CONFIG_DB='off'):
        root=Path(raw).resolve(); subprocess.run(['git','-C',str(root),'init','-q'],check=True); (root/'.context').mkdir()
        subprocess.run(['git','-C',str(root),'remote','add','origin','https://github.com/o/r.git'],check=True)
        iso=lambda t: dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat()  # noqa: E731
        with patch.object(ob,'register'), patch.object(ob,'product_rollout_epoch',return_value=0):
            ob.note_product_merges(root,[dict(number=n,headRefOid='%040x'%(n+100),mergeCommit={'oid':'%040x'%n},url=f'https://github.com/o/r/pull/{n}',mergedAt=iso(now-3600)) for n in (1,2,3)])
        asked=[]
        def slow(argv):
            asked.append(argv[1].rpartition('/')[2]); raise subprocess.TimeoutExpired('gh api',7)
        rows=lambda: {i:r['state'] for i,r in ob.store_state(root)[0].items() if r.get('source')==ob.DEPLOY_SOURCE}  # noqa: E731
        def tick(n,read):
            with patch.object(guarded_rollback,'github',return_value=read),patch.object(ob.time,'time',return_value=now+n*600):
                reading=ob.observe_due_products(root,time.monotonic()+30)
                ob.deploy_rows(root,dict(reading,red=[]),now+n*600)
            return reading
        with patch.object(ob.time,'time',return_value=now):
            with patch.object(guarded_rollback,'github',return_value=slow):
                late=ob.observe_due_products(root,time.monotonic())
        check((late['tried'],late['read'],late['heartbeat'])==(3,0,'unknown') and late['errors'][0].startswith('nothing read') and not asked,f'a round that read nothing did not say so: {late}')
        ob.deploy_rows(root,dict(late,red=[]),now)
        check(json.loads((root/'.context'/'deploy-reading.json').read_text())['fails']==1,'a round that read nothing counted as a good one')
        (root/'.context'/'deploy-reading.json').unlink()
        firsts=[]
        for n in range(5):
            asked.clear(); got=tick(n,slow); firsts.append(list(asked))
            check((got['tried'],got['read'],len(got['errors']),got['values']['unread'])==(3,0,3,3) and 'TimeoutExpired' in got['errors'][0],f'the error is kept: {got}')
            check(rows()=={},'one slow round, or 40 minutes of them, is no row')
        check(firsts==[['3','2','1']]*5,f'the newest merge comes first and both older merges are attempted: {firsts}')
        tick(5,slow); tick(6,slow)
        check(rows()=={ob.DEPLOY_SOURCE:'open'} and 'TimeoutExpired' in ob.store_state(root)[0][ob.DEPLOY_SOURCE]['item'],f'the silent reading is one row with its error: {rows()}')
        with patch.object(ob,'merge_deploy',return_value=dict(state='success',at=now)), patch.object(ob,'_sibling'):
            got=tick(7,lambda argv: dict(base=dict(ref='main'),body='',user={}))
        check((got['read'],got['values']['unread'],rows())==(3,0,{ob.DEPLOY_SOURCE:'closed'}),f'a good reading ends the row: {got} {rows()}')
        ob.deploy_rows(root,dict(red=None,errors=['main TimeoutExpired: x']),now)
        note=lambda: json.loads((root/'.context'/'deploy-reading.json').read_text())  # noqa: E731
        check(rows()[ob.DEPLOY_SOURCE]=='closed' and note()['fails']==1,'one failure after a good reading starts the count again')
        ob.deploy_rows(root,dict(red=None,read=3,errors=['main HTTPError: x']),now)
        check(note()['fails']==2,'single merges that are read do not hide that production itself is not')
        ob.deploy_rows(root,dict(red=[],errors=[]),now)
        check(note()=={},'nothing left to read is no silence')


def test_each_waiting_merge_gets_its_reading_in_turn():
    """30 Dec 2026: a merge was not read for 22 hours. Each round here has time for one reading only, or for a share of it."""
    import guarded_rollback
    from unittest.mock import patch
    now=dt.datetime.fromisoformat('2026-12-30T12:00:00+07:00').timestamp()
    with tempfile.TemporaryDirectory() as raw, patch.dict(os.environ,AGENT_CONFIG_DB='off'):
        root=Path(raw).resolve(); subprocess.run(['git','-C',str(root),'init','-q'],check=True); (root/'.context').mkdir()
        subprocess.run(['git','-C',str(root),'remote','add','origin','https://github.com/o/r.git'],check=True)
        iso=lambda t: dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat()  # noqa: E731
        with patch.object(ob,'register'), patch.object(ob,'product_rollout_epoch',return_value=0):
            ob.note_product_merges(root,[dict(number=n,headRefOid='%040x'%(n+100),mergeCommit={'oid':'%040x'%n},url=f'https://github.com/o/r/pull/{n}',mergedAt=iso(now-3600+n)) for n in range(1,10)])
        asked=[]
        def route(argv):
            asked.append(argv[1].rpartition('/')[2]); raise subprocess.TimeoutExpired('gh api',7)
        def round_(n):
            asked.clear()
            with patch.object(guarded_rollback,'github',return_value=route),patch.object(ob.time,'time',return_value=now+n*300):
                got=ob.observe_due_products(root,time.monotonic()+30,time.monotonic())  # its share is over: one reading
            return got,list(asked)
        seen=[]
        for n in range(9):
            got,one=round_(n); seen+=one
            check(len(one)==1 and len(got['skipped'])==8 and '#'+one[0] not in got['skipped'],f'round {n}: one reading, the rest named as skipped: {one} {got["skipped"]}')
        check(sorted(seen,key=int)==[str(n) for n in range(1,10)] and seen[0]=='9',f'nine merges, nine rounds: each had its reading once, the newest first: {seen}')
        check(round_(9)[1]==[seen[0]],'the one that waited longest comes next')
        kept=json.loads((root/ob.DELIVERY_TURNS).read_text())
        check(len(kept['read'])==9 and len(kept['skipped'])==8,f'the turns and the last skipped ones are kept: {kept}')
        with patch.object(guarded_rollback,'github',return_value=route),patch.object(ob.time,'time',return_value=now+3000):
            asked.clear(); got=ob.observe_due_products(root,time.monotonic()+30)
        check(len(asked)==ob.DELIVERY_READS and len(got['skipped'])==9-ob.DELIVERY_READS,f'with time, a round reads its full number: {asked}')


def test_a_merge_that_never_reads_does_not_take_every_turn():
    """With one reading a round, one unread merge that never gets a result was first every time, ahead of all read ones."""
    import guarded_rollback
    from unittest.mock import patch
    now=dt.datetime.fromisoformat('2026-12-30T12:00:00+07:00').timestamp()
    with tempfile.TemporaryDirectory() as raw, patch.dict(os.environ,AGENT_CONFIG_DB='off'):
        root=Path(raw).resolve(); subprocess.run(['git','-C',str(root),'init','-q'],check=True); (root/'.context').mkdir()
        subprocess.run(['git','-C',str(root),'remote','add','origin','https://github.com/o/r.git'],check=True)
        iso=lambda t: dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat()  # noqa: E731
        with patch.object(ob,'register'), patch.object(ob,'product_rollout_epoch',return_value=0):
            ob.note_product_merges(root,[dict(number=n,headRefOid='%040x'%(n+100),mergeCommit={'oid':'%040x'%n},url=f'https://github.com/o/r/pull/{n}',mergedAt=iso(now-3600+n)) for n in range(1,5)])
        for item in ob.store_state(root)[0].values():
            if item.get('pr') in ('2','3','4'):
                ob.store_add(root,dict(t='product-delivery',id=item['id'],deploy=dict(state='pending'),smokes=[],no_smoke=''))
        asked=[]
        def route(argv):
            asked.append(argv[1]); raise subprocess.TimeoutExpired('gh api',7)
        first=[]
        for n in range(4):
            asked.clear()
            with patch.object(guarded_rollback,'github',return_value=route),patch.object(ob.time,'time',return_value=now+n*300):
                ob.observe_due_products(root,time.monotonic()+30,time.monotonic())
            first.append(asked[0])
        check(len(set(first))==4,f'four merges, four rounds of one reading: each had a turn: {first}')


def test_the_deploy_failure_fixture_is_clock_independent_for_an_hour():
    import monitoring_only
    from unittest.mock import patch
    hour=dt.datetime.fromisoformat('2026-12-29T15:00:00+07:00').timestamp()
    # Reuse the fixture's known temporary repository identity; exercise its clock and real journal, not 60 Git probes.
    with patch.object(ob,'product_root',side_effect=lambda root:Path(root)), \
         patch.object(monitoring_only,'origin_slug',return_value='o/r'):
        for minute in range(60):
            with patch.object(ob.time,'time',return_value=hour+minute*60):
                test_a_deploy_reading_that_fails_says_why_and_becomes_a_row()


def test_a_red_production_deploy_of_anybody_is_one_row():
    """25 Dec 2026, f52d4379c: a teammate's deploy failed, was repaired by the next merge, and no reading of ours saw either."""
    import guarded_rollback
    from unittest.mock import patch
    now=time.time()
    with tempfile.TemporaryDirectory() as raw, patch.dict(os.environ,AGENT_CONFIG_DB='off'):
        root=Path(raw).resolve(); subprocess.run(['git','-C',str(root),'init','-q'],check=True); (root/'.context').mkdir()
        subprocess.run(['git','-C',str(root),'remote','add','origin','https://github.com/o/r.git'],check=True)
        run=lambda sha,at,flow=1,**k: dict(dict(head_sha=sha*40,created_at=at,workflow_id=flow,name='Deploy',path='.github/workflows/deploy.yml',event='push',display_title='Fix it (#2895)'),**k)  # noqa: E731
        flows=[dict(id=1,name='Deploy',path='.github/workflows/deploy.yml',state='active'),dict(id=2,name='Nightly',path='.github/workflows/nightly.yml',state='active')]
        runs=[run('e','2026-12-25T10:00:00Z',conclusion='success')]
        def route(argv):
            url=argv[1]
            if url.endswith('/actions/workflows?per_page=100'):
                return dict(workflows=flows)
            check('/workflows/1/runs?branch=main&' in url,f'only the deploy workflow on main is read: {url}')
            return dict(workflow_runs=sorted(runs,key=lambda r:r['created_at'],reverse=True))
        rows=lambda: {i:r['state'] for i,r in ob.store_state(root)[0].items() if r.get('source')==ob.DEPLOY_SOURCE}  # noqa: E731
        def look():
            with patch.object(guarded_rollback,'github',return_value=route), patch.object(ob,'product_main',return_value='refs/remotes/origin/main'):
                ob.deploy_rows(root,dict(red=ob.red_deploys(root,time.monotonic()+30,now)),now)
            return rows()
        check(look()=={},'a green production has no row')
        import monitoring_only
        with patch.object(monitoring_only,'origin_slug',return_value=''):
            try:
                look(); check(False,'an address that could not be read counted as a green production')
            except ValueError:
                pass
            subprocess.run(['git','-C',str(root),'remote','rename','origin','x'],check=True); subprocess.run(['git','-C',str(root),'remote','set-url','x','/srv/local.git'],check=True)
            check(look()=={},'a project that is not on GitHub has nothing to read')
        subprocess.run(['git','-C',str(root),'remote','remove','x'],check=True); subprocess.run(['git','-C',str(root),'remote','add','origin','https://github.com/o/r.git'],check=True)
        runs+=[run('c','2026-12-25T09:00:00Z',conclusion='failure'),run('f','2026-12-25T11:05:00Z',conclusion='failure'),run('9','2026-12-25T11:10:00Z',conclusion='failure'),
               run('b','2026-12-25T11:20:00Z',conclusion='success',event='pull_request'),run('a','2026-12-25T11:25:00Z',conclusion='cancelled'),run('7','2026-12-25T11:30:00Z',conclusion=None)]
        check(look()=={'deploy-failed-fffffffff':'open'},f'only the first failure since the last good run: {rows()}')
        row=ob.store_state(root)[0]['deploy-failed-fffffffff']
        check('#2895' in row['item'] and row['owner']==ob.AFTER_MERGE_OWNER and row['next_check_at']<=now,f'it is told at once and names its change: {row}')
        before=len((root/ob.STORE).read_text()); look()
        check(len((root/ob.STORE).read_text())==before,'a second look writes nothing')
        ob.deploy_rows(root,dict(red=None,errors=['main TimeoutExpired: x']),now)
        check(rows()=={'deploy-failed-fffffffff':'open'},'a look that failed closes nothing')
        with ob.store_lock(root):
            ob.append_locked(root,dict(t='block',id='deploy-failed-fffffffff',ts=now,reason='waits for the repair',until=now+9e4))
        with patch.object(ob,'time',wraps=time) as later:
            later.time.return_value=now+40*86400
            check(look()['deploy-failed-fffffffff']=='blocked','a red production stays a row however old it is')
        runs.append(run('8','2026-12-25T11:40:00Z',conclusion='success'))
        check(look()=={'deploy-failed-fffffffff':'closed'},f'the next good deploy closes it, a waiting row too: {rows()}')
        runs.append(run('d','2026-12-25T13:00:00Z',conclusion='startup_failure',event='workflow_dispatch'))
        check(look()['deploy-failed-ddddddddd']=='open','a run that never started, or was started by hand, counts too')
        runs+=[run('1','2026-12-25T14:00:00Z',conclusion='success'),run('2','2026-12-25T14:10:00Z',conclusion='cancelled')]
        check([i for i,state in look().items() if state=='open']==['deploy-failed-222222222'],f'27 Dec 2026: a deploy stopped half way with nothing after it told nobody: {rows()}')
        row=ob.store_state(root)[0]['deploy-failed-222222222']
        check('cancelled before its end' in row['item'] and row['owner']==ob.AFTER_MERGE_OWNER and row['next_check_at']<=now,f'its owner is woken at once: {row}')
        runs.append(run('3','2026-12-25T14:20:00Z',conclusion=None))
        check(look()['deploy-failed-222222222']=='closed','one that a newer run has replaced is no stopped deploy')


def test_a_summary_counts_as_undelivered_only_after_a_whole_gap():
    """31 tries of one hour read as 31 lost deliveries, and the next try arrived (24 Dec 2026)."""
    import orchestrator_log
    at, gap = 1_798_000_000.0, ob.ALERT_GAP_S
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        verdicts, item = [], (dict(id='r1',item='read the count',owner='t9',ts=at,since=at),'v1',True)
        def tell(answer, now, target=''):
            def send(*_):
                if isinstance(answer,Exception): raise answer
                return answer
            verdicts.clear()
            with patch.object(orchestrator_log,'_append',lambda rows,_path: verdicts.extend(r['delivered'] for r in rows)):
                ob._alert(root,send,now,target,[item],dict(due=0,unknown=0,sent=0,messages=0,attempts=0,waiting=0))
            return list(verdicts)
        check([tell(False,at+60*n) for n in range(5)] == [[None]]*5,'a try that typed nothing read as a lost delivery')
        check(tell(False,at+gap-1) == [None] and tell(False,at+gap) == [False],'a whole gap without a delivery was not counted')
        check(tell(False,at+gap+60) == [None],'the same gap was counted twice')
        check(tell(False,at+2*gap+60,'other') == [None],'another receiver inherited the gap')
        check(tell(True,at+gap+120) == [True] and tell(False,at+3*gap) == [None],'a delivery did not end the gap')
        check(tell('pending',at+3*gap+60) == [None],'a typed summary got a verdict before its receiver took it')
        check(tell(True,at+5*gap,'other') == [True],'another receiver got this one\'s miss')
        check(tell(True,at+5*gap) == [False,True],'a summary that was typed and never taken stayed unseen')
        check(tell(OSError('gone'),at+7*gap) == [False],'an error that costs the whole gap read as open')

test_a_red_production_deploy_of_anybody_is_one_row()
test_a_deploy_reading_that_fails_says_why_and_becomes_a_row()
test_each_waiting_merge_gets_its_reading_in_turn()
test_a_merge_that_never_reads_does_not_take_every_turn()
test_the_deploy_failure_fixture_is_clock_independent_for_an_hour()
test_a_summary_counts_as_undelivered_only_after_a_whole_gap()


def test_explicit_root_add_stays_in_its_own_journal():
    import io
    from contextlib import redirect_stdout
    with tempfile.TemporaryDirectory() as folder:
        a,b=Path(folder)/'explicit',Path(folder)/'chat'
        a.mkdir();b.mkdir()
        with patch.dict(os.environ,CLAUDE_PROJECT_DIR=str(b)),redirect_stdout(io.StringIO()):
            result=ob.main(['add','portable root test','--next','finish the local test','--owner','self','--session','root-test','--root',str(a)])
        check(result==0,'explicit-root obligation add failed')
        check((a/'.context/obligations.jsonl').exists(),'explicit obligation journal is missing')
        check(not (b/'.context/obligations.jsonl').exists(),'obligation write escaped into the chat project')

test_explicit_root_add_stays_in_its_own_journal()


def test_same_project_worktree_keeps_the_existing_needs_and_status_journal():
    import io
    from contextlib import redirect_stdout
    with tempfile.TemporaryDirectory() as folder:
        project=Path(folder)/'project';worktree=Path(folder)/'worktree';project.mkdir()
        subprocess.run(['git','init','-q',str(project)],check=True,capture_output=True)
        (project/'seed').write_text('seed')
        message=Path(folder)/'message';message.write_text('test: seed project')
        subprocess.run(['git','-C',str(project),'add','seed'],check=True,capture_output=True)
        subprocess.run(['git','-C',str(project),'-c','user.name=Test','-c','user.email=test@example.invalid','-c','commit.gpgsign=false','commit','-q','-F',str(message)],check=True,capture_output=True)
        subprocess.run(['git','-C',str(project),'worktree','add','-q','--detach',str(worktree)],check=True,capture_output=True)
        ob.store_add(project,dict(t='open',id='existing-project-item',source='promise',session='root-test',owner='self',item='Keep the existing project journal',next='Finish the local check'))
        def rows(root,*a,**kw):return list(ob.store_state(root)[0].values())
        with patch.dict(os.environ,CLAUDE_PROJECT_DIR=str(project)),patch.object(ob,'needs_view',side_effect=lambda root,*a,**kw:(rows(root),[])),patch.object(ob,'needs_text',return_value='fixture'),patch.object(ob,'needs_footer',return_value='fixture'):
            output=io.StringIO()
            with redirect_stdout(output):
                ob.main(['needs-you','--json','--root',str(worktree),'--session','root-test'])
            check(any(row['id']=='existing-project-item' for row in json.loads(output.getvalue())['rows']),'needs-you --root worktree lost its project journal')
        old_cwd=os.getcwd()
        try:
            os.chdir(worktree)
            output=io.StringIO()
            with patch.dict(os.environ,CLAUDE_PROJECT_DIR=str(project)),patch.object(ob,'status',side_effect=rows),redirect_stdout(output):
                ob.main(['status','--json','--root','.'])
            check(any(row['id']=='existing-project-item' for row in json.loads(output.getvalue())),'status --root . lost the same-project journal')
        finally:
            os.chdir(old_cwd)

test_same_project_worktree_keeps_the_existing_needs_and_status_journal()


def test_a_session_is_handed_its_areas_rows_only():
    """Simon, 2026-12-24: an area's rows go to its Sub-orchestrator, not to the Orchestrator's every message."""
    import json
    from types import SimpleNamespace
    from unittest.mock import patch
    def term(address, parent, **labels):
        return dict(address=address, parent=parent, name='', state='live', agent='codex', labels=labels)
    fleet = [term('t1', None, role='orchestrator', profile='fixture'),
             term('t10', 't1', role='sub-orchestrator', scope='project', profile='fixture', area='pr-checks'), term('t11', 't10')]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        ob.store_add(root, dict(t='open', id='worker-report', source='handoff', owner='t11', session='other-session', ts=10000,
                                item='read the export report', next='read it'))
        rows = [dict(id='area-row', source='handoff', owner='t11', item='read the export report', next='read it', status='open', session='top'),
                dict(id='his-row', source='ask', owner='orchestrator', item='the demo widget', next='answer', status='open', session='top')]
        def given(terminal, sid, mine):
            snapshot = SimpleNamespace(terminal=terminal, sid=sid, rows=mine, root=root, now=11000, prs={})
            return [r['id'] for r in ob.handed_rows(snapshot)]
        with patch.dict(os.environ, AGENT_SEATS=json.dumps(fleet)):
            top, lead = given('t1', 'top', rows), given('t10', 'lead', [])
        check(top == ['his-row'], f"the Orchestrator is not handed an area's row: {top}")
        check(lead == ['worker-report'], f"the area's lead is handed its row, whichever session recorded it: {lead}")
        with patch.dict(os.environ, AGENT_SEATS='[]'):
            check(given('t1', 'top', rows) == ['area-row', 'his-row'], 'without a Sub-orchestrator every row stays')
        import agent_roles
        back = agent_roles.load()
        back['sub-orchestrator']['takes_rows'] = False
        with patch.dict(os.environ, AGENT_SEATS=json.dumps(fleet)), patch.object(agent_roles, 'load', return_value=back):
            check((given('t1', 'top', rows), given('t10', 'lead', [])) == (['area-row', 'his-row'], []),
                  'the way back hands each session what it held before there were areas')


test_a_session_is_handed_its_areas_rows_only()

def promise_records_contract():
    """His order of 24 Dec 2026, "the config will not drop tasks and will carry on": every open record has an owner, a next check,
    a deadline and a proof, a promise in a reply becomes one by itself, and none closes on "done"."""
    import contextlib
    import io
    import json
    from unittest.mock import patch
    import agent_roles
    H = 3600
    at = ob._stamp('2026-12-24T10:00:00Z')
    def fresh():
        root = Path(tempfile.mkdtemp(dir=_T))
        (root / '.context').mkdir()
        return root
    def cli(root, *args):
        out = io.StringIO()
        with patch.object(ob, '_root', lambda _=None, **_k: root), contextlib.redirect_stdout(out):
            try:
                ob.main(list(args))
            except SystemExit as why:
                return str(why)
        return out.getvalue()
    def stored(root):
        return ob.store_state(root)[0]

    # 1. one shape, whoever writes the row
    root = fresh()
    with patch.dict(os.environ, HC_TERMINAL_ID='t7'):
        for kind, extra, hours in (('handoff', {}, 4), ('promise', {}, 24), ('his-question', {}, 72), ('a free label', {}, 24),
                                   ('promise', dict(after=dict(kind='merged', prs=['7'])), 168)):
            row = ob.append_locked(root, dict(t='open', id=f'k{hours}{len(kind)}', source=kind, item='x', next='tell the vendor', ts=at, **extra))
            check((row['owner'], row['next_check_at'], row['due'], row['evidence']) == ('t7', at + 1800, at + 1800 + hours * H, ''),
                  f'a bare {kind} row gets its owner, check and deadline: {row}')
            check(row['proof'] == 'the link of the sent message, read back', f'its proof follows its step: {row}')
        kept = ob.store_add(root, dict(t='open', id='own', source='handoff', item='x', next='y', ts=at, owner='t3', due=at + 9, proof='the sha'))
        check((kept['owner'], kept['due'], kept['proof']) == ('t3', at + 9, 'the sha'), f'what the writer gave stays: {kept}')
        check(ob.shaped(dict(t='open', id='c', item='x', scope='config', ts=at))['owner'] == ob.CONFIG_CONTACT, 'config work is its lead\'s')
        check('next_check_at' not in ob.shaped(dict(t='open', id='s', source='symptom', item='x', ts=at)), 'a symptom keeps its own watch')
        with patch.object(ob, '_now', lambda: at):
            added = json.loads(cli(root, 'add', 'read the export', '--next', 'read it', '--due', '2026-12-26T10:00:00Z', '--proof', 'the count'))
            over = json.loads(cli(root, 'add', 'read the old export', '--next', 'read it', '--due', '2026-12-23T10:00:00Z'))
            soon = json.loads(cli(root, 'add', 'read the other export', '--next', 'read it'))
            far = json.loads(cli(root, 'add', 'read the last export', '--next', 'read it', '--due', '2028-01-28T10:00:00Z'))
    check((added['owner'], added['due'], added['proof']) == ('t7', at + 48 * H, 'the count'), f'add takes the parts: {added}')
    check([r['next_check_at'] - at for r in (added, over, soon, far)] == [48 * H, 1800, 1800, ob._stamp('2028-01-28T10:00:00Z') - at],
          f'a day that was named is the first check; one that is over, or none, keeps the half hour: {added} {over} {soon} {far}')
    check('--due is an ISO time' in cli(root, 'add', 'x', '--next', 'y', '--due', 'soon'), 'a deadline that is no time is refused')
    check(ob.shaped(dict(t='open', id='n', item='x', ts=at))['owner'] == 'orchestrator', 'with no terminal the Orchestrator has it')

    # 2. what a reply promises
    def read(text, far=0):  # far=0: every promise is worth a record, so that each part of the reading shows
        with patch.object(ob, 'FAR_S', far):
            return ob.read_promises(text, at, root)
    ts = lambda text: ob._stamp(text)  # noqa: E731
    for text, when in (("I'll re-read the export numbers at 13:00 UTC.", '2026-12-24T13:00:00Z'), ("I'll check the export page in 20 min.", '2026-12-24T10:20:00Z'),
                       ("We’ll compare the export counts on 26 Dec at 05:41 UTC.", '2026-12-26T05:41:00Z'), ("I'll check the export at 09:00 UTC.", '2026-12-25T09:00:00Z'),
                       ("I'll walk the export 23:00-23:30 UTC on 24 Dec.", None), ("I'll read the logs at 3pm (UTC).", '2026-12-24T15:00:00Z'),
                       ("I'll read the logs at 3:07pm (UTC).", '2026-12-24T15:07:00Z'), ("I'll read the logs at 18:30 +07:00.", '2026-12-24T11:30:00Z')):
        got = read(text)
        check(len(got) == 1 and got[0][1] and (not when or got[0][1]['next_check_at'] == ts(when)), f'{text} -> {when}: {got}')
    for text, after in (("I'll tell the vendor once #4100 is live.", ('deployed', ['4100'])), ("When #4100 and #4101 merge, I'll rebuild the index.", ('merged', ['4100', '4101'])),
                        ("After you merge #4100 I'll check the deploy log.", ('merged', ['4100'])), ("Once it lands I'll sync the servers.", ('landed', []))):
        got = read(text)
        check(len(got) == 1 and got[0][1] and (got[0][1]['after']['kind'], got[0][1]['after']['prs']) == after, f'{text} waits for {after}: {got}')
    got = read("I'll merge #4100 once its checks pass.")[0][1]
    check('after' not in got and got['pr'] == '4100', f'its own merge is no trigger, and its merge closes it: {got}')
    check('after' not in read("I'll merge #4100 once the export fix is live.")[0][1], 'its own merge never waits for itself')
    check('after' not in read("I'll tell the lead when #4100 can merge.")[0][1], 'ready to merge is not merged')
    for text in ("I read the 13:00 UTC numbers.", "Shall I'll check it at 13:00 UTC?", "> I'll check the export at 13:00 UTC.", "## I'll check the export at 13:00",
                 'The page says "I\'ll call at 13:00 UTC".', "Say the word before 13:00 and I'll merge it.", "I'll merge #4100 when you approve it.", "I'll merge it after your yes.",
                 "I'll be told when the build finishes.", "I won't touch the export at 13:00 UTC.", "I'll check the export page."):
        check(read(text) == [], f'no promise: {text} {read(text)}')
    check(read("I'll do it when it's done.") == [("I'll do it when it's done.", None)], 'an act nobody can read is asked about')
    check(read("The refund page is slow. I'll check it once it's live.")[0][1]['item'].startswith('The refund page is slow.'), 'the sentence before says what "it" is')

    # which of them a chat can lose
    for text in ("I'll re-read the export numbers at 17:00 UTC.", "I'll check the export on 28 Dec.", "I'll merge #4100 once its checks pass.", "Once #4100 is live I'll check the export page.",
                 "I'll tell Dana once the build passes.", "Slack alert: I'll reply once the walk passes."):
        check(bool(read(text, 6 * H)[0][1]), f'far off, about a pull request or to somebody else is a record: {text}')
    for text in ("I'll re-read the export numbers at 13:00 UTC.", "I'll check the export page once the build ends.", "I'll recheck the export at 13:00 UTC.", "I'll tell you when #4100 is ready.",
                 "I'll send you the pictures of #4100 once its checks pass.", "I'll send t7 the totals when the run ends.", "Once it lands I'll sync the servers.",
                 "I'll tell the Orchestrator when the walk passes.", "I'll send you the result as soon as the run ends."):
        got = read(text, 6 * H)
        check(got[0][1] == {}, f'news of the next hour is no record: {text} {got}')

    root = fresh()
    said = "The export is live. I'll re-read the export numbers at 17:00 UTC."
    with patch.dict(os.environ, AGENT_DELEGATED_WORKER='1'):
        check(ob.promise_note(root, 's1', said, at) == '' and not stored(root), "a delegated worker's report writes no record")
    note = ob.promise_note(root, 's1', said, at)
    rows = list(stored(root).values())
    check(len(rows) == 1 and note.startswith('Promises of this chat: written down as open: ' + rows[0]['id']) and '\n' not in note, f'one record, said in one line: {note} {rows}')
    check((rows[0]['source'], rows[0]['session'], rows[0]['next_check_at'], rows[0]['due']) == ('promise', 's1', at + 7 * H, at + 31 * H), f'its time and deadline: {rows}')
    check(ob.promise_note(root, 's1', said, at + 60) == '' and ob.promise_note(root, 's1', "I'll read the export numbers again at 17:00 UTC.", at + 60) == ''
          and len(stored(root)) == 1, 'the same promise, or other words for it, writes nothing')
    ob.promise_note(root, 's2', said, at)
    check(len(stored(root)) == 2, 'another chat has its own')
    with patch.object(ob, 'store_state', side_effect=AssertionError('the whole list was read')):
        check(ob.promise_note(root, 's3', 'The button is larger now.', at) == '', 'no promise in the reply or in its chat: the list is not read')
    with patch.object(ob.record_sync, '_both', side_effect=OSError('not read yet')):
        check(ob.record_sync.holds(root, 'obligations', 's3', 'promise'), 'a list that cannot be searched is read whole')
    ob.store_add(root, dict(t='close', id=rows[0]['id'], ts=at + 70, evidence='412 exports'))
    check(ob.promise_note(root, 's1', said, at + 80) == '', 'a kept promise is not opened again by the same reply')
    root = fresh()
    ob.store_add(root, dict(t='open', id='hand', source='promise', session='s1', ts=at, item='re-read the export numbers', next='read them'))
    check(ob.promise_note(root, 's1', said, at + 60) == '', 'one added by hand this hour is the record')
    root = fresh()
    armed = [(dict(session='s1'), 'pending', ob.__dict__.get('_dt', __import__('datetime')).datetime.fromtimestamp(at + 7 * H))]
    with patch.object(ob, '_scheduled', return_value=armed):
        check(ob.promise_note(root, 's1', said, at) == '' and not stored(root), 'a scheduled task at that time has it')
    with ob.store_lock(root):
        check(ob.promise_note(root, 's1', said, at) == '', 'a busy store stops nothing')
    check(ob.promise_note(root, 's1', said, at) != '', 'and the next read writes it')
    root = fresh()
    with patch.object(ob, 'FAR_S', 0):
        ob.promise_note(root, 's1', "Once it lands I'll sync the servers.", at)
    row = next(iter(stored(root).values()))
    check(not ob.after_fired(row['after'], {}, [dict(kind='landed', t=at - 5)])[0] and ob.after_fired(row['after'], {}, [dict(kind='landed', t=at + 5)])[0],
          f'only a landing after the promise fires it: {row}')
    check(ob.parse_after('landed')['prs'] == [], '--after landed parses')

    root = fresh()
    import prompt_hook
    heard = []
    # The hook reads the real clock: the hour named is always nine hours ahead, else this is red whenever it is under six (11:00 to 17:00 UTC).
    ahead = __import__('datetime').datetime.fromtimestamp(ob.time.time() + 9 * H, __import__('datetime').timezone.utc).strftime('%H:%M UTC')
    stop = dict(hook_event_name='Stop', session_id='s1', cwd=str(root), stop_hook_active=False, last_assistant_message=said.replace('17:00 UTC', ahead))
    with patch.object(ob, '_root', lambda _=None, **_k: root):
        check(ob.hook(stop) == '', 'Stop captures promises without a second reply')
        check(len(stored(root)) == 1, 'the same promise record is still written')
        with patch.object(ob, '_scheduled', side_effect=ValueError('broken file')):
            check(ob.promise_note(root, 's3', said, at) == '', 'an unreadable schedule stops no reply')

    # a later reply of the same chat keeps, moves or repeats it
    def after(first, *later):
        """The records of a chat that said `first`, then each of `later` (text, hours on)."""
        root = fresh()
        ob.promise_note(root, 's1', first, at)
        for text, hours in later:
            ob.promise_note(root, 's1', text, at + hours * H)
        return sorted(stored(root).values(), key=lambda r: r['ts'])
    merge, look, page = "I'll merge #4100 once its checks pass.", "I'll check #4100 once it's live.", "Once #4100 is live I'll check the export page and its totals."
    for first, text, hours in ((merge, 'The export fix (#4100): merged at 12:20 UTC.', 3), (merge, '#4100 is live.', 3), (merge, '#4100 and #4101 are merged.', 3),
                               (look, '#4100 is live: the pages open, no payment errors.', 3), (look, '#4100 (export page) works on the live site.', 3),
                               (look, '#4100 is merged and passed its production check.', 3), (page, 'The export page of #4100 shows its totals and works on the live site.', 3),
                               ("I'll check the deploy of #4100 at 17:00 UTC.", '#4100 is live: its deploy passed.', 8), ("I'll merge #4100 at 17:00 UTC.", '#4100 is merged.', 3)):
        row, = after(first, (text, hours))
        check(row['state'] == 'closed' and row['evidence'].startswith(f'"{text}"') and '(reply of ' in row['evidence'], f'"{text}" keeps "{first}", quoted with its turn: {row}')
    for first, text, hours, why in (
            (merge, "I'll merge #4100 once its checks pass.", 3, 'said again'), (merge, 'Done, #4100 as promised.', 3, 'a claim'), (merge, "#4100 isn't merged yet.", 3, 'not yet'),
            (merge, '#4100 is merged once the checks pass.', 3, 'still to come'), (merge, '#4101 is merged.', 3, 'another pull request'), (merge, '#4100 passed 14 checks.', 3, 'a check is no merge'),
            (merge, 'So #4100 is merged?', 3, 'a question'), (merge, 'What is left now that #4100 is merged:', 3, 'a heading'), (merge, '> #4100 is merged.', 3, 'a quote'), (merge, '"take both" (recommended): #4101 is held and merged first, then #4100.', 3, 'a plan'),
            (merge, 'You can pick "#4100 is merged" here.', 3, 'words in quotes'), (merge, '#4100 is ready and the latest main is merged in.', 3, 'main merged into it'),
            (merge, '#4101 drops the switch after #4100 is live.', 3, 'an order of work'), ("I'll merge #4100 once green, then rebuild the index.", '#4100 is merged.', 3, 'a second act is left:'),
            (look, '#4100 is live.', 3, 'live is not checked'), ("I'll merge #4100 once green and tell Dana.", '#4100 is merged.', 3, 'Dana not told:'), (look, '#4100 merged at 12:20 UTC as 9f3c2ab1.', 3, 'nor is merged'), (look, '#4100 is live: its deploy passed.', 3, 'nor is its deploy'),
            (look, '#4100 passed its checks.', 3, 'a check before it was live'), (look, '#4100 is live at 50% for 412 people.', 3, 'a number is no result'),
            (look, '#4100 is live and the agent works out its cause.', 3, 'no result'), (look, "GitHub's checks passed and #4100 is live.", 3, 'a check of the build'),
            (page, '#4100 is live and the sign-up works.', 3, 'another part'), (page.replace(' and its', ', then its'), '#4100: the export page works on the live site.', 3, 'half of it'),
            ("I'll check #4100 at 17:00 UTC.", '#4100 works on the live site.', 3, 'before its time'), ("I'll check #4100 on 28 Dec.", '#4100 works on the live site.', 30, 'three days early'),
            ("I'll compare the export totals with the ledger at 17:00 UTC.", 'The export totals with the ledger: no errors in production.', 8, 'the same words without a pull request'),
            ("I'll tell Dana the export totals once #4100 is live.", '#4100 is live: the export totals show no errors.', 3, 'no message')):
        row = after(first, (text, hours))[0]
        check(row['state'] == 'open', f'{why} closes nothing: "{text}" for "{first}": {row}')
    rows = after("I'll check #4100 once it's live. I'll read the refund numbers of #4100 once it is live.", ('#4100 is live: the refund numbers show no errors.', 3))
    check([r['state'] for r in rows] == ['open', 'open'], f'a proof that fits two closes neither: {rows}')
    row, = after("I'll merge #4100 at 17:00 UTC.", ("#4100 is slow. I'll merge #4100 at 19:45 UTC now.", 3))
    check((row['state'], row['next_check_at'], row['due']) == ('open', at + 9 * H + 45 * 60, at + 33 * H + 45 * 60) and '17:00' not in row['moved'].split(': "')[1] and '19:45' in row['moved'],
          f'another time moves the check and the deadline, and the record says so: {row}')
    row, = after("I'll merge #4100 at 17:00 UTC.", ("#4100 is merged. I'll merge #4100 at 19:45 UTC.", 3))
    check(row['state'] == 'open' and row['moved'], f'a reply that says both leaves it open: {row}')
    row, = after("#4100 works on the live site. I'll check #4100 again once it's live.", ("#4100 works on the live site. I'll check #4100 again once it's live.", 0))
    check(row['state'] == 'open', f'no reply proves its own promise, also when it is read twice: {row}')
    rows = after("I'll merge #4100 at 17:00 UTC.", ("I'll merge #4101 at 19:45 UTC.", 1), ("I'll merge it at 20:45 UTC.", 2))
    check([(r['pr'], r['next_check_at']) for r in rows[:2]] == [('4100', at + 7 * H), ('4101', at + 9 * H + 45 * 60)], f'the time of another pull request moves nothing: {rows}')
    check(len(after(look, ("I'll verify #4100 as soon as it's live.", 1))) == 1, 'a bare look at one pull request, said in other words, is one record')
    rows = after("I'll re-read the export numbers at 17:00 UTC.", ("I'll check the refund page at 17:10 UTC.", 1))
    check([r['next_check_at'] for r in rows] == [at + 7 * H, at + 7 * H + 600] and not any('moved' in r for r in rows), f'nor does a time for another thing: {rows}')

    # 3. a close that shows nothing is saved, and says so
    root = fresh()
    ob.store_add(root, dict(t='open', id='a1', source='handoff', item='check the export page', next='read it', ts=at))
    for weak in ('done', 'Done, all fixed now', 'merged and deployed', 'checked the export page', 'done on 24 Dec at 13:05', 'withdrawn', 'withdrawn: no'):
        check(ob.unproven(weak, stored(root)['a1']), f'"{weak}" shows nothing')
    for proof in ('9f3c2ab1', 'https://example.test/a', '~/reports/export.md', '412 exports, 0 failed', 'the vendor confirmed by phone', 'merged #4100'):
        check(not ob.unproven(proof, stored(root)['a1']), f'"{proof}" is a proof: {ob.unproven(proof, stored(root)["a1"])}')
    tell = dict(source='promise', said=True, item="I'll tell the vendor once #4100 is live.", next='tell the vendor')
    check(ob.unproven('merged #4100', tell) and ob.unproven('https://github.com/o/r/pull/4100', tell), 'a merge is no proof that the vendor was told')
    check(not ob.unproven('https://github.com/o/r/pull/4100#issuecomment-5', tell), 'a comment that was sent is')
    check(ob.unproven('told them, all done with #4100', tell), 'nor is a claim beside the merge')
    check(ob.unproven('merged #4100', dict(source='promise', item='rebuild the index', next='rebuild it', after=dict(kind='merged', prs=['4100']))), 'what waits for a merge is not that merge')
    check(not ob.unproven('412 exports', dict(item='count the exports')) and not ob.unproven('reports/export.md', dict(item='write reports/export.md')),
          'a number or a file counts, also in the words of the ask')
    cli(root, 'close', 'a1', '--evidence', 'withdrawn: the page is gone')
    check(stored(root)['a1']['state'] == 'withdrawn' and 'a1' in ob.settled(root)[0] and not [r for r in ob.collect(root, '', '', at)[0] if r['id'] == 'a1'],
          'withdrawn is its own state, and it leaves the lists')
    ob.store_add(root, dict(t='open', id='m1', source='handoff', item='merge #4100', next='merge it', pr='4100', ts=at))
    ob.store_add(root, dict(tell, t='open', id='m2', pr='4100', ts=at))
    check([r['id'] for r in ob.collect(root, '', '', at, facts={'4100': {'state': 'MERGED'}})[0]] == ['m2'], 'a merged PR leaves what comes after it on the list')
    ob.store_add(root, dict(t='open', id='m3', source='promise', said=True, item="I'll check that #4100 is as strict.", next='check that it is as strict', pr='4100', ts=at))
    check(ob.outlives_merge(stored(root)['m3']) and not ob.outlives_merge(dict(source='promise', said=True, item="I'll merge #4100", next='merge it')), 'a promised check outlives the merge, a promised merge does not')
    check(ob.outlives_merge(dict(source='promise', said=True, item='x', next='merge #4100, then rebuild the index')), 'nor does the merge end the act after it')
    # a follow-up that names a merged pull request stays: three of 55 vanished as they were added, and seven of a dead day later (28 Dec 2026)
    over = lambda at_, state='MERGED': {'4100': {'state': state, 'mergedAt': ob.time.strftime('%Y-%m-%dT%H:%M:%SZ', ob.time.gmtime(at_))}}
    listed = lambda ended: {r['id'] for r in ob.collect(root, '', '', at + H, facts=over(ended))[0]}
    ob.store_add(root, dict(t='open', id='f1', source='promise', item='Remove the stub functions of #4100', next='with the next clean-up', pr='4100', ts=at))
    ob.store_add(root, dict(t='open', id='f2', source='promise', item='#4100 for the reader', next='merge it when ready', pr='4100', ts=at))
    ob.store_add(root, dict(t='open', id='f3', source='handoff', item='READY #4100', next='hand it on', pr='4100', ts=at))
    check(listed(at + 60) & {'f1', 'f2', 'f3'} == {'f1'}, f'the merge ends its own row and its report, never the work it leaves: {listed(at + 60)}')
    check({'f1', 'f2'} <= listed(at - 60) and 'f3' not in listed(at - 60), 'a row opened after the merge is not ended by it, a late report is')
    ob.store_add(root, dict(t='block', id='f3', reason='one call on production', ts=at + 120))
    check('f3' in listed(at + 60) and 'f3' not in listed(at + 180), f'a next step noted after the merge is work of its own: {listed(at + 60)} {listed(at + 180)}')
    for i in ('f1', 'f2', 'f3'):
        ob.store_add(root, dict(t='close', id=i, evidence='9f3c2ab1', ts=at + 200))
    cli(root, 'close', '#4100', '--evidence', 'merged 9f3c2ab1')
    check((stored(root)['m1']['state'], stored(root)['m2']['state']) == ('closed', 'open'), f'a merge closes only the merge: {stored(root)}')
    cli(root, 'close', '#4100', '--evidence', 'https://chat.example.test/p1')
    check(stored(root)['m2']['state'] == 'closed', 'a real proof of the thread closes the rest')

    ob.store_add(root, dict(t='open', id='b1', source='handoff', item='read it', next='read it', ts=at))
    cli(root, 'block', 'b1', 'waits for the vendor', '--due', '2026-12-30T10:00:00Z')
    check((stored(root)['b1']['state'], stored(root)['b1']['due']) == ('blocked', ts('2026-12-30T10:00:00Z')), 'a block can move the deadline')
    ob.store_add(root, dict(t='open', id='r1', source='handoff', item='the export is merged', report='READY. After the merge I will check the export.', next='read it', pr='7', ts=at))
    ob.store_add(root, dict(t='open', id='r2', source='handoff', item='the export is merged', next='read it', pr='8', ts=at))
    check([i for i in ob.settled(root)[1] if i in ('r1', 'r2')] == ['r2'], f'only a report with nothing left ends with its PR: {ob.settled(root)[1]}')

    # 4. checked again: a gone owner, a deadline, an event
    def term(address, parent, **labels):
        return dict(address=address, parent=parent, name='', state='live', agent='codex', labels=labels)
    lead = dict(role='sub-orchestrator', scope='project', profile='fixture', area='pr-checks')
    fleet = [term('t1', None, role='orchestrator', profile='fixture'), term('t10', 't1', **lead), term('t11', 't10')]
    def live(terms):
        return patch.dict(os.environ, AGENT_SEATS=json.dumps(terms), OBLIGATIONS_LIVE=json.dumps(terms))
    def alerts(root, now, terms):
        sent = []
        with live(terms), patch.object(agent_roles, 'profile_here', return_value=('fixture', False)):
            ob.alert_overdue(root, lambda _root, text, target=None: sent.append((target, text)) or True, now)
        return sent
    root = fresh()
    ob.store_add(root, dict(t='open', id='w1', source='handoff', owner='t11', item='read the export report', next='read it', ts=at))
    alerts(root, at + 60, fleet)
    check(stored(root)['w1'].get('area') == 'pr-checks' and stored(root)['w1']['since'] == at, f"the living owner's area is kept, its age too: {stored(root)}")
    sent = alerts(root, at + 120, fleet[:2])
    check(stored(root)['w1']['owner'] == 'sub-orchestrator:pr-checks', f'the record of a gone owner moves to the lead of its area: {stored(root)}')
    check(len(sent) == 1 and 'pr-checks' in str(sent[0][0]), f'its lead hears it once: {sent}')
    check(alerts(root, at + 180, fleet[:2]) == [], 'and not again')
    ob.store_add(root, dict(t='open', id='w2', source='handoff', owner='t99', item='read the other report', next='read it', ts=at))
    with live(fleet), patch.object(agent_roles, 'profile_here', return_value=('fixture', False)), patch.object(ob, 'live_terminals', return_value=None):
        check(not ob.rehome(root, list(stored(root).values()), agent_roles.area_seats(me=''), at), 'an inventory that cannot be read moves nothing')
    alerts(root, at + 180, fleet)
    check(stored(root)['w2']['owner'] == 'orchestrator', f'with no area the Orchestrator has it: {stored(root)["w2"]}')

    root = fresh()
    ob.store_add(root, dict(t='open', id='d1', source='promise', owner='t11', item='read the export report', next='read it', ts=at, due=at + H, next_check_at=at + 90 * H))
    ob.store_add(root, dict(t='open', id='e1', source='promise', owner='t11', item='sync the servers', next='sync', ts=at, due=at + 99 * H, after=dict(kind='landed', prs=[], since=at)))
    mine = lambda now: {r['id']: r for r in ob.collect(root, '', '', now)[0]}  # noqa: E731
    check(mine(at + 40 * 60)['d1']['status'] == 'worker' and 'late' not in mine(at + 40 * 60)['d1'], 'one that waits for its time is not late')
    ob.store_add(root, dict(t='open', id='his', source='real-use', owner='simon', item='pick a colour', next='pick', ts=at, due=at + 60))
    check('late' not in mine(at + H)['his'] and mine(at + H)['his']['status'] == 'simon', 'what waits for him is never late')
    check(mine(at + H + 5)['d1']['status'] == 'overdue' and 'past its deadline' in mine(at + H + 5)['d1']['late'], 'its owner sees the deadline first')
    check(alerts(root, at + H + 60, fleet) == [], 'the lead is not told at once')
    sent = alerts(root, at + 2 * H, fleet)
    check(len(sent) == 1 and 'past its deadline' in sent[0][1] and 'sync the servers' not in sent[0][1], f'half an hour later the lead hears it: {sent}')
    check([to for to, _ in alerts(root, at + 5 * H, fleet)] == [None] and alerts(root, at + 9 * H, fleet) == [], 'once; a lead that stays silent is reported to the Orchestrator, once too')
    events = Path(os.environ['AGENT_OBLIGATION_EVENTS'])
    before = events.read_text() if events.exists() else None
    with patch.object(ob, 'events', return_value=[dict(kind='landed', t=at + 9 * H)]):
        sent = alerts(root, at + 12 * H, fleet)
        check(len(sent) == 1 and 'what it waited for has happened' in sent[0][1], f'a landing wakes what waited for it: {sent}')
        check([to for to, _ in alerts(root, at + 15 * H, fleet)] == [None] and alerts(root, at + 19 * H, fleet) == [], 'also once')
    check((events.read_text() if events.exists() else None) == before, 'the test wrote no event')

    root = fresh()
    ob.store_add(root, dict(t='open', id='typed', source='request', owner='orchestrator', item='the export page is slow', next=ob.TYPED_NEXT, ts=at - 48 * H))
    ob.store_add(root, dict(t='open', id='plain', source='handoff', owner='orchestrator', item='read the import report', next='read it', ts=at - H))
    first, second = alerts(root, at, fleet), alerts(root, at + 60, fleet)
    check(len(first) == 1 and 'Daily list' in first[0][1] and len(second) == 1 and 'import report' in second[0][1], f'one message to one reader per pass: {first} {second}')
    # 31 Dec 2026: the Mac restarted, every chat was gone, and 834 asks he typed days before were told as new, again every two hours.
    root, typed = fresh(), []
    ob.store_add(root, dict(t='open', id='typed', source='request', owner='t99', item='the export page is slow', next=ob.TYPED_NEXT, ts=at - 48 * H))
    ob.store_add(root, dict(t='open', id='told', source='handoff', owner='t99', item='read the import report', next='read it', ts=at - 9 * H, due=at + 99 * H))
    ob.store_add(root, dict(t='typed-list', ts=at - H, count=1))
    check(len(alerts(root, at - 3 * H, [*fleet, term('t99', 't1')])) == 1, 'its lead hears of the overdue one')
    ob.store_add(root, dict(t='open', id='new', source='handoff', owner='t99', item='read the sales report', next='read it', ts=at - 2 * H, due=at + 99 * H))
    sent = alerts(root, at, fleet)
    rows = stored(root)
    check([(rows[i]['owner'], rows[i]['since']) for i in ('typed', 'told', 'new')] == [('orchestrator', at - n * H) for n in (48, 9, 2)], f'a new owner, and as old as before: {rows}')
    check(len(sent) == 1 and 'sales' in sent[0][1] and 'import' not in sent[0][1] and 'export' not in sent[0][1], f'after a restart only what is new is told: {sent}')
    check(alerts(root, at + 3 * H, fleet) == [], 'and once')
    check({r['id']: r['age_min'] for r in ob.collect(root, '', '', at + H)[0]}['typed'] == 49 * 60, 'the list shows its real age')
    ob.typed_daily(root, lambda r, text: typed.append(text) or True, at + 23.5 * H)
    check(len(typed) == 1 and 'the export page is slow' in whole_list(typed[0]), f'the daily list has it all the same: {typed}')
    ob.store_add(root, dict(t='update', id='told', evidence='read again', changes=dict(next='read the last page'), ts=at + 24 * H))
    check('import' in str(alerts(root, at + 27 * H, fleet)), 'a new step on it is told again')
    root = fresh()
    ob.store_add(root, dict(t='open', id='timer', source='request', owner='orchestrator', item='a reminder of a timer', next='do it', ts=at))
    ob.store_add(root, dict(t='close', id='timer', evidence='withdrawn: a program sent it, not Simon', ts=at + 1))
    ob.store_add(root, dict(t='block', id='timer', evidence='done already', reason='done already', owner='t1', ts=at + 2))
    check(stored(root)['timer']['state'] == 'withdrawn', 'a note never makes an ask of his out of the prompt of a program')
    root, typed = fresh(), []
    ob.store_add(root, dict(t='open', id='typed', source='request', owner='orchestrator', item='the export page is slow', next=ob.TYPED_NEXT, ts=at - 48 * H))
    answers = iter(['pending', 'pending', False])
    for minute in range(5):
        ob.typed_daily(root, lambda r, text: typed.append(text) or next(answers, True), at + 300 * minute)
    check(len(typed) == 3 and len(set(typed)) == 1 and ob.store_rows(root)[-1].get('unproven'), f'a list that was typed and shows no receipt is not typed again that day: {len(typed)}')
    ob.typed_daily(root, lambda r, text: typed.append(text) or True, at + 25 * H)
    note = dict(t='typed-list', ts=at, count=1)
    for kind, more in (('typed-list', {}), ('outcome-list', dict(to='work')), ('overdue-alert', dict(to='work'))):
        done, open_ = dict(note, t=kind, **more), dict(note, t=kind, unconfirmed='the text', **more)
        for rows in ([open_, done], [done, open_], [open_, done, open_]):
            check('unconfirmed' not in ob.last_sent(rows, kind)[more.get('to', '')], f'{kind}: a settled note counts, whichever of the two is read last')
        check(ob.last_sent([done, dict(open_, ts=at + 1)], kind)[more.get('to', '')].get('unconfirmed'), f'{kind}: a later one of its own counts again')
    keys, looked = [], {}

    def door(_, text):  # agent_roles.send over worker_liveness.dispatch: types a text, looks for its receipt, and ends with SystemExit without one
        if text not in looked:
            looked[text] = 1
            keys.append(text)
            return 'pending'
        del looked[text]
        raise SystemExit('agent_roles: unconfirmed dispatch')
    for n in range(8):
        ob.typed_daily(root, door, at + 50 * H + n * 5 * minute)
    check(len(keys) == 1, f'a list without a receipt is typed once that day, whoever sends it: {len(keys)}')
    check(len(typed) == 4, 'the next day has its own')

    # 5 and 6. the counts, and old rows filled once without a flood
    root = fresh()
    with (root / ob.STORE).open('w') as store:
        for i in range(21):
            store.write(json.dumps(dict(t='open', id=f'o{i}', source='handoff', owner='' if i < 3 else 't11', item=f'report {i}', next='read it', ts=at - i * H)) + '\n')
        store.write(json.dumps(dict(t='open', id='x1', source='a label of its own', owner='t11', item='x', next='y', ts=at)) + '\n')
        store.write(json.dumps(dict(t='open', id='q1', source='real-use', owner='simon', item='x', next='y', ts=at, due=at + 1, proof='p')) + '\n')
        store.write(json.dumps(dict(t='close', id='o20', evidence='done', ts=at)) + '\n')
    counts = ob.record_counts(root, 1, at + 60)
    check(counts == {'no owner': 3, 'no deadline': 21, 'past deadline': 0, 'dropped': 0, 'dated': 0, 'closed without proof': 1, 'records': 23}, f'the counts, with dated beside dropped: {counts}')
    text = (root / ob.STORE).read_text()
    plan = ob.fill_records(root, at, dry=True)
    check((root / ob.STORE).read_text() == text and plan == {'open': 22, 'owner': 3, 'deadline': 20, 'proof': 20, 'left': 1}, f'a dry run only counts: {plan}')
    ages = {i: r['since'] for i, r in stored(root).items()}
    check(ob.fill_records(root, at) == plan and {i: r['since'] for i, r in stored(root).items()} == ages, 'the run does what the dry run said, and is no progress')
    dues = [r['due'] for i, r in stored(root).items() if i.startswith('o') and r['state'] == 'open']
    check(min(dues) >= at + 4 * H and max(sum(d == x for d in dues) for x in dues) <= 3, f'deadlines start at the landing and spread over a week: {dues}')
    again = ob.fill_records(root, at)
    check((again['owner'], again['deadline'], again['left']) == (0, 0, 1), f'a second run finds nothing: {again}')
    check(ob.record_counts(root, 1, at + 60)['no deadline'] == 1, 'only the label nobody defined is left')
    told = [to for to, _ in alerts(root, at + 60, fleet)]
    check(len(told) == len(set(told)) and alerts(root, at + 120, fleet) == [], f'one message to a lead after the landing: {told}')
    with patch.object(ob, 'REGISTRY', root / 'none'), patch.dict(os.environ, AGENT_HOME=str(root)):
        check(ob.store_roots() == [root], 'the config is a store too')


promise_records_contract()


def forward_list_contract():
    """25 Dec 2026: his message is written down part by part when he types it, whoever can say what shows it closes a part, and "dropped" counts the rest."""
    import contextlib
    import io
    import json
    import subprocess
    import time
    from unittest.mock import patch
    import ask_audit
    at, day = ob._stamp('2026-12-24T10:00:00Z'), 86400
    part = lambda quote, kind='do', prs=(), tells=False: dict(quote=quote, type=kind, prs=list(prs), tells=tells)  # noqa: E731
    def fresh():
        root = Path(tempfile.mkdtemp(dir=_T))
        (root / '.context').mkdir()
        return root
    def stored(root):
        return ob.store_state(root)[0]
    def cli(root, *args):
        with patch.object(ob, '_root', lambda _=None, **_k: root), contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                ob.main(list(args))
            except SystemExit as why:
                return str(why)
        return out.getvalue()
    def says(path, *replies):
        path.write_text(''.join(json.dumps(dict(type='assistant', uuid=f'u{n}', timestamp=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t)),
                                                message=dict(stop_reason=stop, content=[dict(type='text', text=text)]))) + '\n' for n, (t, stop, text) in enumerate(replies)))

    # 1. the prompt starts the listing and does not wait for it; a test or a worktree starts none
    root = fresh()
    chat = root / 'chat.jsonl'
    chat.write_text('')
    typed = dict(session_id='s1', transcript_path='/none/of/a/new/chat.jsonl', cwd=str(root), prompt='add the export button')
    with patch.object(ob.subprocess, 'Popen') as start:
        with patch.object(ob, 'config_repo', return_value=False):  # this file may stand in the clone itself
            check(not ob.list_in_background(typed) and not start.called, 'a worktree starts no listing')
        with patch.object(ob, 'config_repo', return_value=True):
            given = []
            start.side_effect = lambda cmd, **k: given.append((cmd, json.loads(k['stdin'].read()), k))
            check(ob.list_in_background(typed) and [g[0][-1] for g in given] == ['typed', 'said'] and given[1][1] == given[0][1] and given[0][1]['prompt'] == typed['prompt'] and given[0][2]['start_new_session'],
                  f'the installed config hands his message to a process of its own: {given}')
            check(not start.return_value.mock_calls, 'nobody waits for it')
            check(given[0][1]['transcript_path'] == typed['transcript_path'], 'the file of a new chat need not be there yet')
            check(ob.list_in_background(dict(typed, prompt='go')) and not ob.list_in_background(dict(typed, prompt='REPORT: done. the button is there')) and len(given) == 4,
                  'a bare "go" is his ask too, a report is not')
            check(not ob.list_in_background(dict(typed, transcript_path=str(chat))) and len(given) == 4, 'a chat of a test gets none')
            start.side_effect = OSError('no process')
            check(ob.list_in_background(typed) is False, 'a failed start never reaches his prompt')
            # a hook that was ended before it could start the listing leaves his message in a file: the next prompt takes it, once
            start.side_effect = lambda cmd, **k: given.append((cmd, json.loads(k['stdin'].read()), k))
            left = root / 'prompts'
            left.mkdir()
            old, new = (f'{int(time.time() - age)}-7.json' for age in (90, 2))
            for name, ask in ((old, 'old'), (new, 'new')):
                (left / name).write_text('/work/shop\nt4\n/login/shop\n' + json.dumps(dict(typed, prompt=f'add the {ask} button')))
                os.utime(left / name, (float(name.split('-')[0]),) * 2)
            before = len(given)
            with patch.dict(os.environ, {'CLAUDE_PROJECT_DIR': '/other', 'HC_TERMINAL_ID': 't9', 'CLAUDE_CONFIG_DIR': '/login/other'}):
                check(ob.left_prompts(left) == 1 and ob.left_prompts(left) == 0 and [g[0][-1] for g in given[before:]] == ['typed', 'said', 'left']
                      and {g[1]['prompt'] for g in given[before:]} == {'add the old button'}, 'a left message goes once to the ask list, the overview and the order ledger')
            listed = given[before]
            check(listed[1]['at'] == float(old.split('-')[0]) and listed[1]['kept'] == str(left / old), 'with the time he typed it, and its file stays until the row stands')
            check([listed[2]['env'].get(k) for k in ('CLAUDE_PROJECT_DIR', 'HC_TERMINAL_ID', 'CLAUDE_CONFIG_DIR')] == ['/work/shop', 't4', '/login/shop'],
                  'it goes to the folder, terminal and login it was typed in, not to those of the chat that found it')
            start.side_effect = OSError('no process')
            ob.left_prompts(left, time.time() + 120)
            check(sorted(p.name for p in left.iterdir()) == sorted([old, new]), 'a listing that does not start loses nothing')
            ob.left_prompts(left, time.time() + 3 * 86400)
            check(sorted(p.name for p in left.iterdir()) == sorted([old, new]), 'no age deletes a message that a reader still lacks')
            ob.took(left / old, 'ask')
            ob.took(left / old, 'ledger')
            check((left / old).exists(), 'two readers are not all')
            os.utime(left / old, (time.time(),) * 2)
            with patch.object(ob, '_apart') as apart:
                check(ob.left_prompts(left, time.time() + 240) == 1 and [c[0][0][-1] for c in apart.call_args_list if 'old' in c[0][1]['prompt']] == ['said'],
                      'only the reader that lacks it gets it')
                ob.took(left / old, 'fact')
                check(sorted(p.name for p in left.iterdir()) == sorted([new]), 'all have it: the file and their marks are gone')
                apart.reset_mock()
                turn = dict(hook_event_name='Stop', session_id='s1', cwd=str(root), transcript_path=typed['transcript_path'], last_assistant_message='Done.')
                for worker in ('', '1'):
                    with patch.dict(os.environ, AGENT_DELEGATED_WORKER=worker, AGENT_HOME=str(root)), patch('config_events.STATE', root / 'events'):
                        ob.hook(turn)
                check([(c[0][0][-1], c[0][1]['reply']) for c in apart.call_args_list] == [('replied', 'Done.')], "the end of a turn hands its reply over, a worker's does not")
    with patch.object(ob, 'list_in_background') as began:
        ob.capture_prompt(dict(typed, hook_event_name='UserPromptSubmit'))
        check(began.call_count == 1, 'the prompt hook starts it')
        with patch.dict(os.environ, {'CLAUDE_CODE_ENTRYPOINT': 'sdk-cli'}), patch.object(ob, 'capture_symptom') as symptom:
            ob.capture_prompt(dict(typed, hook_event_name='UserPromptSubmit', prompt='I got an error on my screen, the page is blank'))
        check(began.call_count == 1 and not symptom.called, "a program's prompt is no ask and no symptom of his")

    # 2. one row first, then its parts in its place
    root = fresh()
    whole = ob.write_message(root, 's1', at, 'add the export button, merge #4100 and is the page live?', 't7', str(chat))
    row = stored(root)[whole]
    check((row['state'], row['owner'], row['part'], row['since']) == ('open', 't7', 0, at), f'the whole message is a row at once: {row}')
    check(ob.write_parts(root, whole, [dict(part('add the export button', prs=[4100]), does=['work']), dict(part('merge #4100', prs=[4100]), does=['merges']), part('is the page live?', 'question')]) == 3, 'three parts')
    rows = stored(root)
    check(rows[whole]['state'] == 'superseded' and [rows[f'{whole}-{n}']['item'] for n in (1, 2, 3)] == ['add the export button', 'merge #4100', 'is the page live?'],
          'the parts replace the one row')
    check([rows[f'{whole}-{n}']['pr'] for n in (1, 2, 3)] == ['', '4100', ''] and all(rows[f'{whole}-{n}']['owner'] == 't7' for n in (1, 2, 3)), 'only the bare order hangs on the merge')
    check([(rows[f'{whole}-{n}'].get('task'), rows[f'{whole}-{n}'].get('unsure')) for n in (1, 2, 3)] == [('add the export button', None), (None, None), (None, None)], 'only the thing to do is a task')
    with patch.object(ob, 'store_roots', return_value=[root]):
        check([ob.typed_words(i) for i in (f'{whole}-1', f'{whole}-2', f'{whole}-3', whole, 'nothing')] == ['add the export button', None, None, None, None], 'only his words of the plain work, no merge order beside it')
        check([ob.typed_words(f'{whole}-{n}', judged=True) for n in (1, 2, 3)] == ['add the export button', None, 'is the page live?'], 'read since by somebody: all but what needs his word')
    check(ob.write_parts(root, whole, [part('again')]) == 0 and len(stored(root)) == 4, 'a second listing adds nothing')
    check(ob.listed_when_typed(rows, 's1', at + 60, 'add the export button,') and not ob.listed_when_typed(rows, 's1', at + ob.LATE_S + 1, 'add the export button,')
          and not ob.listed_when_typed(rows, 's2', at, 'add the export button,'), 'a reply writes no second row for it')
    second = ob.write_message(root, 's1', at + 90, 'maybe a blue menu, then send it to the team and merge #4100 #4101, send the pictures of #4100 to the client, fix #4100 then merge it', 't7', str(chat))
    ob.write_parts(root, second, [part('maybe a blue menu'), dict(part('send it to the team'), does=['writes']), dict(part('merge #4100 #4101', prs=[4100, 4101]), does=['merges', 'work']), dict(part('send the pictures of #4100 to the client', prs=[4100]), does=['writes']),
                                   dict(part('fix #4100 then merge it', prs=[4100]), does=['merges', 'work'])])
    check([(stored(root)[f'{second}-{n}'].get('task'), stored(root)[f'{second}-{n}'].get('judge'), stored(root)[f'{second}-{n}'].get('brings')) for n in range(1, 6)] == [
        (None, 'maybe a blue menu', []), (None, 'send it to the team', ['writes']), (None, None, None), (None, 'send the pictures of #4100 to the client', ['writes']), (None, 'fix #4100 then merge it', ['merges'])],
        'its lead judges all but the merge, which has its own list')
    check(ob.only_typed(stored(root)[f'{second}-1']) and ob.main(['block', f'{second}-1', 'builds the menu', '--owner', 'box/t9', '--root', str(root)]) in (0, None)
          and not ob.only_typed(stored(root)[f'{second}-1']), 'a next step hands it out')

    # 3. whoever can say what shows it closes one
    with patch.object(ob, 'pr_ends', return_value={}):
        whole = ob.write_message(root, '0a1b2c3d-1', at, 'add the export button', 't7')
        ob.write_parts(root, whole, [part('add the export button')])
        one = f'{whole}-1'
        ob.store_add(root, dict(t='close', id=one, evidence='#4200 merged', ts=at + 700))
        check(stored(root)[one]['state'] == 'open', 'a program that knows nothing of the parts closed one')
        with contextlib.redirect_stderr(io.StringIO()) as note:
            cli(root, 'close', one, '--evidence', 'done')
        check(stored(root)[one]['state'] == 'closed' and 'it only says that it is done' in note.getvalue(), f'it is saved, and the note says what is missing: {note.getvalue()}')
        in_list = lambda now=None: [x for x in ob.dropped_text(root, now) if one in x and 'closed without proof: "done"' in x and 'add the export button' in x]  # noqa: E731
        check(stored(root)[one]['no_proof'] and in_list() and in_list(time.time() + 9 * 86400), 'closed with a bare "done", an ask of his stays on the daily list')
        sent = []
        with patch.object(ob, 'take_in'), patch.object(ob, 'settle_parts'):
            ob.typed_daily(root, lambda _, text: sent.append(text) or True, time.time() + 9 * 86400)
        check(len(sent) == 1 and one in sent[0] and 'closed, doubtful: ' not in sent[0] and 'its proof only says that it is done' in sent[0]
              and 'closed without proof' in whole_list(sent[0]), f'and it alone is reason enough for the list: {sent}')
        cli(root, 'block', one, 'put it back')
        check(stored(root)[one]['state'] == 'blocked' and not ob.closed_parts(root), 'a wrong close opens again')
        cli(root, 'close', one, '--evidence', '#4200', '--shows', 'it stands on the calendar page')
        listed = ob.dropped_text(root)
        check(not in_list() and not stored(root)[one]['no_proof'], 'what shows it takes the mark away')
        check(any(one in x and 'add the export button' in x and 'it stands on the calendar page' in x for x in listed), f'the close stands beside his words: {listed}')
        ident = ob.write_message(root, 's5', at, 'add the menu. what a week.')
        ob.write_parts(root, ident, [part('add the menu'), dict(part('what a week.'), unlisted=True)])
        check('closes only what the model did not list' in cli(root, 'close', f'{ident}-1', f'{ident}-2', '--evidence', 'no ask') and stored(root)[f'{ident}-2']['state'] == 'open',
              'an ask the model listed is no "no ask"')
        cli(root, 'close', f'{ident}-2', '--evidence', 'no ask')
        check(stored(root)[f'{ident}-2']['state'] == 'closed' and f'- {ident}-2 | what a week. | no ask' in ob.dropped_text(root, None, 1), 'his sentence is shown that day')
        check(ob.closed_parts(root, None, time.time() + 5) == [] and len(ob.closed_parts(root, time.time() + 90000, time.time() - 60)) == 2, 'once: the next list begins where the last one ended')

    # 3a. a part of several sentences: "no ask" shows them all, and one sentence comes out as an ask of its own
    root = fresh()
    ident = ob.write_message(root, 's1', at, 'a long message')
    ob.write_parts(root, ident, [part('add the menu'), dict(part('what a week.\nthe page in blue would be nice.\n' + 'we had tea. ' * 40 + '\nit rains.'), unlisted=True)])
    for name, words in ((f'{ident}-1', 'add the menu'), (f'{ident}-2', 'the page'), (f'{ident}-9', 'it rains.')):
        check('one whole sentence' in cli(root, 'split', name, words) and len(stored(root)) == 3, f'only a whole sentence of what was not listed comes out: {name}')
    cli(root, 'split', f'{ident}-2', 'the page in blue would be nice')
    rows = stored(root)
    check((rows[f'{ident}-3']['item'], rows[f'{ident}-3']['since'], rows[f'{ident}-3'].get('unlisted'), rows[f'{ident}-3']['owner']) == ('the page in blue would be nice.', at, None, rows[f'{ident}-2']['owner'])
          and 'blue' not in rows[f'{ident}-2']['item'] and rows[f'{ident}-2']['item'].endswith('it rains.'), f'it is a part of its own and the rest stays: {rows}')
    cli(root, 'close', f'{ident}-2', '--evidence', 'no ask')
    check(any(x.startswith(f'- {ident}-2 | what a week. / we had tea.') and x.endswith('/ it rains. | no ask') for x in ob.dropped_text(root, None, 1)), 'every sentence of it is shown')

    # 3b. an empty answer replaces nothing, a store that is busy loses nothing, and two chats at once lose and double nothing
    root = fresh()
    ident = ob.write_message(root, 's1', at, 'change the label to Voice')
    ob.write_parts(root, ident, [])
    check((stored(root)[ident]['state'], ob.unread(stored(root)[ident])) == ('open', ob.NO_ANSWER), 'the first row stays, unread')
    ident = ob.write_message(root, 's1', at + 1, 'a long paste')
    ob.write_parts(root, ident, [part('add the menu')], stays=True)
    check([stored(root)[i]['state'] for i in (ident, ident + '-1')] == ['open', 'open'] and not stored(root)[ident]['unlisted'], 'the first row stays beside the parts')

    # 3b2. what a timer of the agent or the note after a limit says is no ask of his; what he typed or queued stays one
    chat = Path(fresh()) / 'timer.jsonl'
    marks = {'add the menu': dict(promptSource='typed', origin={'kind': 'human'}), 'add the footer': dict(isMeta=True, origin={'kind': 'human'}), 'add the logo': {},
             'go on with the list': dict(isMeta=True, promptSource='system', turnOrigin='scheduled'),
             'your limit has reset, go on': dict(isMeta=True, promptSource='system', origin={'kind': 'auto-continuation'})}
    stamp = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()
    chat.write_text(''.join(json.dumps(dict(type='user', timestamp=stamp(at + 1), message={'role': 'user', 'content': words}, **mark)) + '\n' for words, mark in marks.items()))
    root = fresh()
    for words in marks:
        ident = ob.write_message(root, 's1', at, words, 't1', str(chat))
        ob.write_parts(root, ident, [part(words)])
        his = words.startswith('add')
        check((stored(root)[ident]['state'], f'{ident}-1' in stored(root)) == (('superseded', True) if his else ('withdrawn', False)), f'who sent it: {words}')
    ident = ob.write_message(root, 's1', at + ob.LATE_S * 3, 'go on with the list', 't1', str(chat))
    ob.write_parts(root, ident, [part('go on with the list')])
    check(stored(root)[ident]['state'] == 'superseded', 'the same words typed by him later are his')

    note, typed = dict(isMeta=True, promptSource='system', turnOrigin='scheduled'), dict(promptSource='typed', origin={'kind': 'human'})
    said = lambda t, content, **mark: dict(type='user', timestamp=stamp(t), message={'role': 'user', 'content': content}, **mark)
    queued = lambda t, **mark: dict(type='attachment', timestamp=stamp(t), attachment=dict(type='queued_command', prompt='go on', **mark))
    for name, lines, his in (('he types it, a timer says it later', [said(at, 'go on', **typed), said(at + 300, 'go on', **note)], True),
                             ('a timer says it, then he queues it', [said(at - 60, 'go on', **note), queued(at, origin={'kind': 'human'})], True),
                             ('a timer says it, then he pastes it', [said(at - 60, 'go on', **note), said(at, [{'type': 'text', 'text': 'go on'}], **typed)], True),
                             ('a queued note', [queued(at, isMeta=True)], False), ('an origin that is a word', [said(at, 'go on', origin='timer', isMeta=True)], False)):
        chat.write_text(''.join(json.dumps(x) + '\n' for x in lines))
        check(ob.by_a_program(dict(session='s1', at=at, key=ob.message_key('s1', 'go on'), transcript=str(chat))) is not his, name)

    # 3c. a message the model never answered for is unread, and it is put to the model again once a day, three times at most
    import ask_audit
    import quota_resume
    base, root = root, fresh()
    old, day = time.time() - 9 * 86400, 86400
    silent = ob.write_message(root, 's1', old, 'fix the refund page on the phone')
    ob.write_parts(root, silent, [], now=old)
    huge = ob.write_message(root, 's1', old, 'fix the menu. ' * (ask_audit.BATCH_CHARS // 10))
    ob.write_parts(root, huge, [], now=old)
    never = ob.write_message(root, 's1', old + 1, 'thank you for the tea')
    given = []
    say = lambda answer: lambda system, text, tier: (given.append(text) or answer, {})  # noqa: E731
    with patch.object(quota_resume, 'soft_stop', return_value=False), patch.object(ob, 'SORTED_BY_HAND', 0):
        spare = ob.write_message(root, 's1', old + 2, 'what a week')
        check('never read for its asks' in cli(root, 'close', spare, '--evidence', 'no ask') and stored(root)[spare]['state'] == 'open', 'an unread message closed as no ask')
        ob.store_add(root, dict(t='close', id=spare, evidence='#4100', shows='read by hand: it asks for nothing'))
        tries = [(ob.read_again(root, old + h * 3600, say(None)), len(given)) for h in (1, 23, 25, 26, 48, 50, 75, 200)]
        check(tries == [(0, n) for n in (1, 1, 3, 3, 3, 5, 6, 6)], f'once a day, three times, two messages; the one nobody asked for at once: {tries}')
        shown = ob.dropped_text(root, old + 9 * day)
        check(any(x.startswith('Not read for his asks: 3 of them') for x in shown) and not any('the model did not list' in x for x in shown), f'unread stands apart from not listed: {shown}')
        check([sum(ident in x for x in shown) for ident in (silent, huge, never)] == [1, 1, 1] and any(silent in x and x.endswith(f'{ob.NO_ANSWER}, asked again 3 of 3 times') for x in shown)
              and any(huge in x and 'longer than the model reads at once' in x for x in shown), f'one line each, with why: {shown}')
        check('never read for its asks' in cli(root, 'close', silent, '--evidence', 'no ask'), 'after the third time neither')
        late = ob.write_message(root, 's1', old + 2, 'add the menu')
        thanks = ob.write_message(root, 's1', old + 3, 'what a lovely week')
        answer = lambda system, text, tier: ({'asks': [{'from': 'm1', 'quote': 'add the menu', 'type': 'do'}] if 'menu' in text else []}, {})  # noqa: E731
        check(ob.read_again(root, old + 2 * day, answer) == 2, 'both were answered for')
        check(stored(root)[late]['state'] == 'superseded' and stored(root)[late + '-1']['item'] == 'add the menu', 'its parts take its place')
        cli(root, 'close', thanks, '--evidence', 'no ask')
        check(stored(root)[thanks]['state'] == 'closed', 'the model read it and it asks for nothing')
        ob.write_message(root, 's1', old + 4, 'paint the page')
        with patch.object(quota_resume, 'soft_stop', return_value=True):
            check(ob.read_again(root, old + 3 * day, say(None)) == 0 and len(given) == 6, 'nothing is asked at the limit of the plan')
        check(ob.to_read_again(root) and not ob.read_again_in_background(root), 'a test starts no model')
    root = base
    waiting = lambda: sorted(p.name for p in (root / '.context').glob('obligations.waiting-*'))  # noqa: E731
    code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import obligations as ob\n"
            "for n in range(12): ob.write_message(sys.argv[2], sys.argv[3], float(sys.argv[4]) + n, f'add button {n}')")
    with patch.object(ob, 'STORE_LOCK_BACKOFF_S', 0), ob.store_lock(root):
        busy = ob.write_message(root, 's1', at + 2, 'fix the import')
        check(busy not in stored(root) and len(waiting()) == 1, 'a busy store: the message waits beside it')
    with patch.object(ob, '_root', lambda _=None, **_k: root), patch.object(ob, 'pr_states', return_value={}):
        ob.prompt_context(dict(hook_event_name='UserPromptSubmit', session_id='s9', cwd=str(root), prompt='go on', transcript_path=''))
    check(stored(root).get(busy, {}).get('item') == 'fix the import' and not waiting() and ob.take_in(root) == 0, 'the next prompt takes it in, once')
    (root / f'.context/obligations.waiting-{busy}.json').write_text(json.dumps(next(r for r in ob.store_rows(root) if r['id'] == busy)))
    check(ob.take_in(root) == 0 and not waiting() and sum(r['id'] == busy for r in ob.store_rows(root)) == 1, 'a process that died after the write doubles nothing')
    chats = [subprocess.Popen([sys.executable, '-c', code, str(Path(ob.__file__).parent), str(root), sid, str(at)]) for sid in ('two', 'three')]
    check([c.wait(60) for c in chats] == [0, 0], 'two chats at once')
    ob.take_in(root)
    ids = [r['id'] for r in ob.store_rows(root) if r['t'] == 'open' and r.get('session') in ('two', 'three')]
    check((len(ids), len(set(ids)), waiting()) == (24, 24, []), f'no message is lost and none is there twice: {len(ids)}, {len(set(ids))}')

    # 4. a reply with the words of his question closes nothing: it is marked and shown to its chat; an order closes with its merge
    root = fresh()
    says(chat, (at - 60, 'end_turn', 'The export page is live since noon.'), (at + 60, 'tool_use', 'The export page is live, I look.'),
         (at + 300, 'end_turn', 'Nothing needed from you.\n\n- The invoice is sent.'), (at + 600, 'end_turn', 'Hello.\n\n- The export page is live since noon.'))
    whole = ob.write_message(root, 's1', at, 'is the export page live? add the export page button. merge #4100', 't7', str(chat))
    ob.write_parts(root, whole, [part('is the export page live?', 'question'), part('add the export page button'), part('merge #4100', prs=[4100])])
    with patch.object(ob, 'pr_ends', lambda _, prs: {p: ('MERGED', at - 5) for p in map(str, prs)}):
        check(ob.settle_parts(root, now=at + 650) == 0, 'a merge from before his order closes nothing')
    with patch.object(ob, 'pr_ends', lambda _, prs: {p: ('MERGED', at + 5) for p in map(str, prs)}):
        check(ob.settle_parts(root, 's1') == 0 and ob.settle_parts(root, 's2') == 0, 'the same words close nothing')
        check(ob.settle_parts(root, now=at + 700) == 1, 'the merge closes the order')
    rows = stored(root)
    check([rows[f'{whole}-{n}']['state'] for n in (1, 2, 3)] == ['open', 'open', 'closed'], f'a question and work stay open: {rows}')
    check('(u3)' in rows[f'{whole}-1'].get('perhaps', '') and not rows[f'{whole}-2'].get('perhaps') and rows[f'{whole}-3']['evidence'] == '#4100 merged',
          'the question carries the link of that reply, work never does')
    check(ob.perhaps_note(root, 's2') == [], 'another chat is not asked')
    with patch.object(ob, '_root', lambda _=None, **_k: root), patch.object(ob, 'pr_states', return_value={}):
        told = ob.prompt_context(dict(hook_event_name='UserPromptSubmit', session_id='s1', cwd=str(root), prompt='go on', transcript_path=str(chat)))
    check(f'[{whole}-1] perhaps answered, still open' in str(told) and '(u3)' in str(told), f'its owner is shown the reply: {told}')
    ob.write_parts(root, ob.write_message(root, 's1', at + 1, 'and is the footer live?', 't7', str(chat)), [part('and is the footer live?', 'question')])
    second = next(i for i, r in stored(root).items() if r['item'] == 'and is the footer live?' and r['part'])
    cli(root, 'close', f'{whole}-1', second, '--evidence', 'reply s1 10:10', '--shows', 'the export page is live since noon')
    check([(stored(root)[i]['state'], stored(root)[i]['shows']) for i in (f'{whole}-1', second)] == [('closed', 'the export page is live since noon'), ('closed', 'reply s1 10:10')],
          'one reply closes several, each with what shows it')

    # 4b. a block moves a part only with a named owner that lives and a new next step, and never twice in a row
    root = fresh()
    ident, later = ob.write_message(root, 's1', at, 'add the menu', 't1'), at + day + 60
    clock = [later]
    with patch.object(ob, 'live_terminals', return_value=[]), patch.object(ob, 'owner_alive', lambda owner, _: dict(t1=True, t9=False).get(owner)), \
            patch.object(ob, '_now', lambda now=None: now or clock[0]), patch.object(ob.time, 'time', lambda: clock[0]):
        dropped = lambda: [r['id'] for r in ob.dropped_parts(root, later)] == [ident]  # noqa: E731
        store = root / ob.STORE
        clean = store.read_text()
        for why, args in (('no owner', ('later',)), ('an owner that is gone', ('build it', '--owner', 't9')), ('an owner nobody knows', ('build it', '--owner', 't5')),
                          ('the same next step', (ob.TYPED_NEXT, '--owner', 't1'))):
            cli(root, 'block', ident, *args)
            check(dropped(), f'it stays in the dropped number: {why}')
            store.write_text(clean)
        cli(root, 'block', ident, 'build it on the new page', '--owner', 't1')
        check(not dropped(), 'a living owner and a new next step move it')
        moved = stored(root)[ident]['moved']
        clock[0] = later + 7200
        cli(root, 'block', ident, 'build it on the old page', '--owner', 't1')
        check(stored(root)[ident]['moved'] == moved, 'the next block moves nothing')
        ob.store_add(root, dict(t='update', id=ident, evidence='handed on', handed=True, changes={}))
        cli(root, 'block', ident, 'build it on the third page', '--owner', 't1')
        check(stored(root)[ident]['moved'] == moved and stored(root)[ident]['next'] == 'build it on the third page', 'a second one in a row is written down and moves nothing')

    # 5. the number: a day old, and nobody alive or nothing moved
    root = fresh()
    ident = {name: ob.write_message(root, name, at, 'add the button of ' + name, owner) for name, owner in
             (('lives', 't1'), ('moved', 't1'), ('gone', 't9'), ('handed', 't1'), ('his', 't1'), ('waits', 't1'), ('asked', 't1'), ('young', 't1'))}
    later = at + day + 60
    for name, when, change, more in (('moved', 7200, {}, {}), ('gone', 7200, {}, {}), ('handed', 7200, dict(owner='orchestrator'), dict(handed=True)),
                                     ('his', 1, dict(owner='simon'), {}), ('waits', 1, dict(after=dict(kind='merged', prs=['7'])), {})):
        ob.store_add(root, dict(t='update', id=ident[name], ts=at + when, evidence='x', changes=change, **more))
    ob.store_add(root, dict(t='open', ts=later - 60, id='young-1', source='request', session='y', owner='t1', item='young', next=ob.TYPED_NEXT, pr='', part=1,
                            source_message=dict(session='y', at=later - 60, key='k', transcript='')))
    for name, when in (('q-old', at - 60), ('q-new', at + 60)):
        ob.store_add(root, dict(t='open', ts=when, id=name, source='his-question', session='s', owner='simon', item='1 or 2: which of the two?', next='answer', pr='', prs=[], reply_words=['1', '2']))
    cli(root, 'block', ident['asked'], 'he picks', '--question', 'q-new')
    cli(root, 'block', ident['his'], 'later', '--owner', 'simon')
    with patch.object(ob, 'live_terminals', return_value=[]), patch.object(ob, 'owner_alive', lambda owner, _: owner != 't9'):
        names = lambda now: {next(k for k, i in ident.items() if i == r['id']) for r in ob.dropped_parts(root, now)}  # noqa: E731
        check(names(at + day - 1) == set(), 'nothing is dropped before a day')
        check(names(later) == {'lives', 'gone', 'handed', 'young', 'his'}, f'no movement or no living owner; handing on is no movement: {names(later)}')
        counts = ob.record_counts(root, 1, later)
        check((counts['dropped'], counts['past deadline']) == (5, 2), f'the number stands beside the other goals of 0, and none counts twice: {counts}')
        with patch.object(ob, 'dropped_parts', wraps=lambda r, now=None, kind='dropped': real(r, later, kind)):
            out = cli(root, 'dropped')
            check('Waits for him: 1,' in out and f"- {ident['asked']} " in out and 'q-new: 1 or 2: which of the two?' in out, f'what waits for him has its own number and names the question: {out}')
            check(out.startswith('Dropped: 5 parts') and all(ident[n] in out for n in ('lives', 'gone', 'handed')), f'each is named: {out}')
        ob.store_add(root, dict(t='perhaps', id=ident['lives'], ts=later, reply='reply 0a1b2c3d 10:00 (u9)'))
        ob.store_add(root, dict(t='close', id='q-new', ts=later, evidence='he answered: 2'))
        check('asked' in names(later) and not ob.dropped_parts(root, later, 'waits'), 'once the question is closed it is dropped again')
        for name in ('asked', 'his'):
            ob.store_add(root, dict(t='close', id=ident[name], ts=at + 60, evidence='#4200', shows='the button of that name is there'))
        check(names(later) == {'gone', 'handed', 'young'} and [r['id'] for r in ob.dropped_parts(root, later, 'perhaps')] == [ident['lives']],
              'perhaps answered is counted apart and stays open')
        for n, when in enumerate((at - day, at + 60)):
            ob.store_add(root, dict(t='open', ts=when, id=f'before-{n}', source='request', session='o', owner='t1', item='an ask', next=ob.TYPED_NEXT, pr=''))
        check(ob.older_asks(root) == 1 and len(ob.dropped_parts(root, later)) == 3, 'only what he typed before the first listed message is older, and it is in no other number')
        sent = []
        with patch.object(ob, 'TYPED_DAILY', True):
            ob.typed_daily(root, lambda _, text: sent.append(text) or True, later)
        full = whole_list(sent[0])
        check(len(sent) == 1 and 'Dropped: 3 parts' in full and all(ident[n] in full for n in ('lives', 'gone', 'handed')) and ident['moved'] not in full
              and 'Perhaps answered, still open: 1.' in full and '(u9)' in full and 'Older, being read by hand: 1' in full,
              f'the daily list has the number and the names: {sent}')


def put_off_contract():
    """25 Dec 2026: two rows blocked with a cause and "read again tomorrow 09:00" came back as overdue after four hours, to their owner and to a second lead."""
    import contextlib
    import io
    from unittest.mock import patch
    at, hour, day = ob._stamp('2026-12-24T10:00:00Z'), 3600, 86400
    iso = lambda t: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))  # noqa: E731
    said = io.StringIO()
    def cli(now, *args):
        with patch.dict(os.environ, OBLIGATIONS_NOW=iso(now)), patch.object(ob, '_root', lambda _=None, **_k: root), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(said):
            said.seek(0); said.truncate()
            try:
                return ob.main(list(args)) or ''
            except SystemExit as why:
                return str(why)
    def fresh(**more):
        made = Path(tempfile.mkdtemp(dir=_T))
        (made / '.context').mkdir()
        ob.store_add(made, dict(dict(t='open', id='w1', source='promise', session='s1', owner='t11', item='read the export numbers', next='read them', pr='', ts=at), **more))
        return made
    row = lambda: ob.store_state(root)[0]['w1']  # noqa: E731
    status = lambda now, name='w1', text='': next(r['status'] for r in ob.collect(root, text, '', now, facts={})[0] if r['id'] == name)  # noqa: E731
    def alerted(now):
        sent = []
        with patch.object(ob, 'live_terminals', return_value=None), patch.object(ob, 'TYPED_DAILY', False):
            ob.alert_overdue(root, lambda _root, text, target=None: sent.append(text) or True, now)
        return any('w1' in text for text in sent)

    # 1. quiet until the date for its owner and for whoever leads it, past its own deadline too, and overdue one minute later
    for more in ({}, dict(due=at + 6 * hour), dict(evidence=None), dict(after=dict(kind='merged', prs=['7']))):
        root, until = fresh(**more), at + 3 * day
        cli(at + hour, 'block', 'w1', 'the numbers of Saturday are not in yet, read them then', '--until', iso(until))
        check([status(t) for t in (at + 6 * hour, until - 60, until + 60)] == ['blocked', 'blocked', 'overdue'], f'its owner hears of it at the date: {more}')
        check(not alerted(at + 6 * hour) and not alerted(until - 60) and not alerted(until + 60) and alerted(until + 31 * 60), f'its lead half an hour later: {more}')
        check(ob.record_counts(root, 1, until - 60)['past deadline'] == 0, f'nor is it counted as late before: {more}')

    # 2. without --until nothing changes, also on a row that had one
    for first in ((), ('--until', iso(at + 3 * day))):
        root = fresh()
        cli(at + hour, 'block', 'w1', 'waits for the vendor', *first)
        cli(at + 2 * hour, 'block', 'w1', 'waits for the vendor' if first else 'waits for the second vendor')
        check([status(t) for t in (at + 6 * hour, at + 6 * hour + 60)] == ['blocked', 'overdue'] and not alerted(at + 6 * hour - 60) and alerted(at + 6 * hour),
              f'four hours, as before: {first}')

    # 2b. a new next step on an ask whose first deadline is over: the time it names, else a day; the same step again and --due as before
    late = at + 30 * hour
    for step, end in (('ask the vendor', late + day), ('read the export in 3 h', late + 3 * hour), ('read it on 28 Dec at 09:00 UTC', ob._stamp('2026-12-28T09:00:00Z')),
                      ('it stood still on 20 Dec', late + day)):
        for source in ('request', 'relayed', 'promise'):
            root = fresh(source=source, due=at + day)
            check(status(late) == 'overdue', 'its first deadline is over')
            cli(late, 'block', 'w1', step)
            check([status(t) for t in (late + 60, end - 60, end + 60)] == ['blocked', 'blocked', 'overdue'] and not alerted(late + 60) and alerted(end + 31 * 60), f'{source}, {step}: {row()}')
    root = fresh(source='request', due=at + day)
    for n in (0, 1):
        cli(late + n * hour, 'block', 'w1', 'ask the vendor')
    check(row()['quiet_until'] == late + day, f'the same step again is no new time: {row()}')
    for n in (1, 2):
        cli(late + n * day, 'block', 'w1', f'ask vendor {n}')
    check(status(late + 2 * day + 60) == 'blocked', f'a third new step holds like the first: {row()}')
    root = fresh(source='request', due=at + day)
    cli(late, 'block', 'w1', 'ask the vendor', '--due', iso(late + 2 * day))
    check('quiet_until' not in row() and row()['due'] == late + 2 * day, f'a deadline that was named stands: {row()}')
    root = fresh(source='request', due=at + day)
    cli(at + hour, 'block', 'w1', 'ask the vendor')
    check('quiet_until' not in row(), 'a deadline still far off is not moved')

    # 3. what is refused leaves the row as it was
    root = fresh()
    for given in (iso(at), 'tomorrow'):
        answer = cli(at + hour, 'block', 'w1', 'later', '--until', given)
        check('lies ahead' in answer and row()['state'] == 'open', f'{given} is no day ahead: {answer}')
    answer = cli(at + hour, 'block', 'w1', 'later', '--until', '2026-12-26T09:00+07:00')
    check(answer == '' and row()['quiet_until'] == ob._stamp('2026-12-26T02:00:00Z'), 'the zone counts')
    ob.store_add(root, dict(t='open', id='product-1', source='product', owner='t11', item='PR #9', next='check it', pr='9', ts=at, criteria=[dict(id='c')]))
    check('frozen plan' in cli(at + hour, 'block', 'product-1', 'later', '--owner', 't11', '--until', iso(at + day)), 'a planned PR check has its own clock')

    # 4. how often and how far is for whoever leads it: the newest date counts, for a line of the intent ledger too
    root = fresh()
    for n, days in enumerate((1, 3, 3, 2, 30)):
        for name in ('w1', '#4'):
            cli(at + (n + 1) * hour, 'block', name, f'note {n}', '--until', iso(at + days * day), '--owner', f't{n + 20}')
        check(status(at + (n + 1) * hour + 60) == 'blocked' and row()['quiet_until'] == ob.store_state(root)[1]['#4']['quiet_until'] == at + days * day, f'date {n + 1}: {row()}')
    check([status(at + n * day) for n in (29, 31)] == ['blocked', 'overdue'], f'after it the row is overdue: {row()}')

    # 6. the owner that ended hands it on, quiet as it was
    root = fresh()
    cli(at + hour, 'block', 'w1', 'the numbers are not in yet', '--until', iso(at + 3 * day))
    with patch.object(ob, 'live_terminals', return_value=[]), patch.object(ob, 'owner_alive', return_value=False):
        ob.rehome(root, [row()], dict(subs={}, terms={}, tops={}), at + 2 * hour)
    check(row()['owner'] == 'orchestrator' and status(at + 7 * hour) == 'blocked' and not alerted(at + 7 * hour) and alerted(at + 3 * day + 60), f'its next owner hears of it at the date: {row()}')

    ob.store_add(root, dict(t='update', id='w1', ts=at + 8 * hour, evidence='said again', changes=dict(next_check_at=at + 9 * hour, due=at + 10 * hour)))
    check(status(at + 10 * hour + 60) == 'overdue' and alerted(at + 9 * hour + 60), 'an earlier time that was named since counts instead')

    # 7. an ask he typed stays on his daily list while it waits, a note of an agent does not
    for source, listed in (('request', True), ('relayed', True), ('promise', False)):
        root, sent = fresh(source=source), []
        cli(at + hour, 'block', 'w1', 'the vendor answers on Saturday', '--owner', 't11', '--until', iso(at + 5 * day))
        for n in (2, 3):
            ob.typed_daily(root, lambda _, text: sent.append(text) or True, at + n * day)
        check(len(sent) == (2 if listed else 0) and all('Put off to a date: 1, ' in whole_list(text) and '0 of them wait for him' in whole_list(text) and 'the vendor answers on Saturday' in whole_list(text) for text in sent), f'{source}: {sent}')

    # 8. a message the model never read comes back to it when its date is over, four hours after a block without one, and stays listed until then
    import agent_roles
    import quota_resume
    answer = lambda _system, _text, _tier: ({'asks': [{'from': 'm1', 'quote': 'add the menu', 'type': 'do'}]}, {})  # noqa: E731
    for given, over in ((('--until', iso(at + 3 * day)), at + 3 * day), ((), at + 6 * hour)):
        root = fresh()
        ident = ob.write_message(root, 's2', at, 'add the menu', 't11')
        cli(at + 2 * hour, 'block', ident, 'the phone is away until Saturday', *given)
        with patch.object(quota_resume, 'soft_stop', return_value=False), patch.object(ob, 'DROPPED_S', hour), patch.object(ob, 'SORTED_BY_HAND', 0), patch.object(ob, 'live_terminals', return_value=None):
            check(ob.read_again(root, over - 60, answer) == 0 and any(ident in x for x in ob.dropped_text(root, over - 60)), f'before the date it waits, on the list: {given}')
            if given:
                sent = []
                with patch.object(ob, 'dropped_parts', side_effect=lambda root, now=None, kind='dropped':
                                  {k: [] for k in ('dropped', 'dated', 'perhaps', 'waits')} if kind == 'groups' else []):
                    ob.typed_daily(root, lambda _, text: sent.append(text) or True, over - 60)
                check(sent and ident in whole_list(sent[0]), 'also when nobody counts it as dropped')
            check(ob.read_again(root, over + 60, lambda *_: (None, {})) == 0 and ob.store_state(root)[0][ident]['again'] == 1, f'after it the model is asked: {given}')
            check(ob.read_again(root, over + 2 * hour, answer) == 1, f'and asked again as any other: {given}')
        after = ob.store_state(root)[0]
        check(after[ident]['state'] == 'superseded' and (after[ident + '-1']['item'], after[ident + '-1']['next'], after[ident + '-1']['owner']) == ('add the menu', ob.TYPED_NEXT, 't11'),
              f'its parts take its place, without what the whole waited for: {after}')

    # 9. what waits for him until a date stays on his lists; after the date it is overdue for the lead of the area that had it
    def term(address, parent, **labels):
        return dict(address=address, parent=parent, name='', state='live', agent='codex', labels=labels)
    seats = json.dumps([term('t1', None, role='orchestrator', profile='fixture'), term('t10', 't1', role='sub-orchestrator', scope='project', profile='fixture', area='pr-checks'), term('t11', 't10')])
    def told(now):
        sent = []
        with patch.dict(os.environ, AGENT_SEATS=seats, OBLIGATIONS_LIVE=seats), patch.object(ob, 'TYPED_DAILY', False), patch.object(agent_roles, 'profile_here', return_value=('fixture', False)):
            ob.alert_overdue(root, lambda _root, text, target='': sent.append((target, 'w1' in text)) or True, now)
        return sent
    for source in ('request', 'handoff'):
        root, until, sent = fresh(source=source), at + 3 * day, []
        for n in (1, 2):  # moved once by the same hand: who had it before him is not forgotten
            cli(at + n * hour, 'block', 'w1', f'he picks the colour, look {n}', '--owner', 'simon', '--until', iso(until))
        check([status(t) for t in (at + 2 * day, until - 60, until + 60)] == ['simon', 'simon', 'overdue'], f'it waits for him until the date: {source}')
        check(not told(until - 60) and not told(until + 60) and told(until + 31 * 60) == [('area:fixture:pr-checks', True)], f'then the lead of its area hears of it: {source}')
        check(next(r for r in ob.collect(root, '', '', until + 60, facts={})[0])['owner'] == 't11' and ob.record_counts(root, 1, until + 60)['past deadline'] == 1, f'it is its last holder\'s again: {source}')
        ob.typed_daily(root, lambda _, text: sent.append(text) or True, at + 2 * day)
        check(len(sent) == 1 and '1 of them wait for him' in whole_list(sent[0]) and 'he picks the colour, look 2 | waits for him' in whole_list(sent[0]), f'the daily list names it: {sent}')
    root = fresh()
    cli(at + hour, 'block', 'w1', 'he picks the colour', '--owner', 'simon')
    check(status(at + 9 * day) == 'simon' and not told(at + 9 * day), 'without a date it is his until he answers, as before')


def dated_rows_and_holds_contract():
    """A dated row is its owner's until half an hour after its date, and a hold of his is never overdue."""
    from unittest.mock import patch
    import agent_roles
    now, hour = ob._stamp('2026-12-25T05:00:00Z'), 3600
    root = Path(tempfile.mkdtemp(dir=_T))
    (root / '.context').mkdir()
    def add(ident, **more):
        ob.store_add(root, dict(dict(t='open', id=ident, ts=now, source='promise', owner='orchestrator', item=f'row {ident}', next='read it',
                                     evidence='', next_check_at=now + hour), **more))
    def told(at):
        sent = []
        with patch.object(ob, 'TYPED_DAILY', False), patch.object(ob, 'live_terminals', return_value=None), patch.object(agent_roles, 'area_seats', return_value={}):
            ob.alert_overdue(root, lambda _root, text, target=None: sent.append(text) or True, at)
        return sorted(i for text in sent for i in re.findall(r'(?m)^- (\S+) \|', text))
    add('dated', due=now + 25 * hour)
    add('put-off', quiet_until=now + 25 * hour, due=now + 25 * hour, next_check_at=now + 25 * hour)
    add('hold', source='request', part=1, kind_of='hold', source_message={'at': now}, next="no merge without a later word", due=now + 2 * hour)
    add('hold-part', source='request', part=1, kind_of='hold', source_message={'at': now}, due=now + 2 * hour)
    add('plain', source='handoff')
    check(told(now + 3 * hour) == ['plain'], 'a row was named before its date, or a hold was named')
    check(not {'dated', 'put-off', 'hold', 'hold-part'} & set(told(now + 25 * hour + 60)), 'a due row went past its owner in its first half hour')
    check(told(now + 25 * hour + 31 * 60 + ob.ALERT_GAP_S) == ['dated', 'put-off'], 'a due row left for half an hour was not named, or a hold was')
    status = {r['id']: r['status'] for r in ob.collect(root, '', '', now + 30 * hour, facts={})[0]}
    check(status.get('hold') not in ('overdue', None) and status.get('hold-part') not in ('overdue', None) and status.get('dated') == 'overdue',
          f'a hold is shown as overdue, or is not shown: {status}')
    add('moved', owner='orchestrator', due=now + 90 * hour, handed_at=now + 40 * hour, next_check_at=now + 40 * hour)
    check(told(now + 41 * hour) == ['moved'], 'a row handed over because its owner is gone waited for its date')
    # A hold runs out like any row once it has a date or a wait, and one whose text or step was written again is no hold any more.
    hold = dict(source='request', part=1, kind_of='hold', source_message={'at': now}, due=now + 41 * hour)
    add('dated-hold', quiet_until=now + 50 * hour, next_check_at=now + 50 * hour, **hold)
    add('waited-hold', after={'prs': ['101'], 'kind': 'merged'}, **hold)
    add('reworded-hold', **hold)
    add('stepped-hold', **hold)
    add('phone', next='Standing holder for the phone: order it')
    ob.store_add(root, dict(t='update', id='reworded-hold', ts=now + 41 * hour, evidence='', changes={'next': 'merge 101 now'}))
    ob.store_add(root, dict(t='block', id='stepped-hold', ts=now + 41 * hour, reason='merge it'))
    with patch.object(ob, 'pr_states', return_value={'101': 'MERGED'}):
        named = told(now + 75 * hour)
        status = {r['id']: r['status'] for r in ob.collect(root, '', '', now + 75 * hour, facts={})[0]}
    check({'dated-hold', 'waited-hold', 'reworded-hold', 'stepped-hold', 'phone'} <= set(named), f'a hold that ran out, or a row no hold, was not named: {named}')
    check(status.get('dated-hold') == 'overdue', f'a hold past its date is not shown as overdue: {status.get("dated-hold")}')


def program_rows_contract():
    """A row a program made stays with the config's lead: one line of counts there, never an Orchestrator's list."""
    from unittest.mock import patch
    import agent_roles
    now = ob._stamp('2026-12-25T05:00:00Z')
    root = Path(tempfile.mkdtemp(dir=_T)).resolve()
    (root / '.context').mkdir()
    def add(ident, **more):
        ob.store_add(root, dict(dict(t='open', id=ident, ts=now - 3600, source='real-use', owner=ob.CONFIG_CONTACT, scope='config', item=f'row {ident}', next='read it',
                                     evidence='', next_check_at=now - 1), **more))
    def told(at):
        sent = []
        with patch.dict(os.environ, AGENT_HOME=str(root)), patch.object(ob, 'TYPED_DAILY', False), patch.object(ob, 'live_terminals', return_value=None), \
                patch.object(agent_roles, 'area_seats', return_value={}):
            ob.alert_overdue(root, lambda _root, text, target=None: sent.append((target or '', text)) or True, at)
        return dict(sent)
    add('outcome-1'); add('outcome-2'); add('refused-3', source='config-check', owner='config'); add('check-4', source='config-check')
    add('promise-5', source='promise', due=now - 3600); add('asked-6', source='request', part=1, source_message={'at': now - 3600}, owner='orchestrator', scope='')
    add('check-keys-box', source='config-check')
    first = told(now)
    lead, top = first.get(ob.CONFIG_LEAD, ''), first.get('', '')
    check('- check-keys-box |' in lead, f'a key others may read became a count: {lead}')
    check(re.search(r'- 4 rows a program made: outcome 2, \w+ 1, \w+ 1\n', lead) and 'outcome-1' not in lead and '- promise-5 |' in lead, f'the lead got no one line of counts: {lead}')
    check('- asked-6 |' in top and not re.search(r'promise-5|outcome|refused-|check-4', top), f'the Orchestrator heard more than what he typed: {top}')
    later = told(now + ob.ALERT_GAP_S + 60)
    check('- promise-5 |' in later.get('', '') and not re.search(r'outcome|refused-|check-4', str(later)), f'a promise its lead left did not go up, or a program row did: {later}')


def no_lead_contract():
    """With no config lead for five hours, what a program did not make goes to the Orchestrator."""
    from unittest.mock import patch
    import agent_roles
    now, hour = ob._stamp('2026-12-25T05:00:00Z'), 3600
    root = Path(tempfile.mkdtemp(dir=_T)).resolve()
    (root / '.context').mkdir()
    def add(ident, **more):
        ob.store_add(root, dict(dict(t='open', id=ident, ts=now - hour, source='promise', owner=ob.CONFIG_CONTACT, scope='config', item=f'row {ident}', next='read it',
                                     evidence='', next_check_at=now - 1, due=now - hour), **more))
    def told(at, lead=False):
        sent = []
        def send(_root, text, target=None):
            if target == ob.CONFIG_LEAD and not lead:
                return False
            sent.append((target or '', sorted(re.findall(r'(?m)^- (\S+) \|', text))))
            return True
        with patch.dict(os.environ, AGENT_HOME=str(root)), patch.object(ob, 'TYPED_DAILY', False), patch.object(ob, 'live_terminals', return_value=None), \
                patch.object(agent_roles, 'area_seats', return_value={}):
            ob.alert_overdue(root, send, at)
        return sent
    add('promise-1'); add('check-with-the-bank', source='handoff'); add('check-disk', source='config-check'); add('check-logins-box', source='config-check')
    check(told(now) == [] and told(now + 4 * hour) == [], 'it went up before five hours without a lead')
    check(told(now + 5 * hour + 60) == [('', ['check-logins-box', 'check-with-the-bank', 'promise-1'])], 'it did not go up after five hours, a login that ends included')
    check(told(now + 6 * hour) == [], 'told twice')
    check(told(now + 7 * hour, lead=True) == [(ob.CONFIG_LEAD, [])], 'the program row stays with the lead')
    add('promise-2')
    check(told(now + 8 * hour) == [] and told(now + 9 * hour) == [], 'a lead that was there restarts the five hours')


def quiet_lists_contract():
    """A list to an Orchestrator goes at any hour (until 30 Dec 2026 it waited for three windows a day); only what waits for his answer stays off
    while he sleeps."""
    import datetime as dt
    import json
    from unittest.mock import patch
    import agent_roles
    made = Path(tempfile.mkdtemp(dir=_T))
    order = made / 'sleep-order.json'
    def clock(time_, day=25):
        return dt.datetime.fromisoformat(f'2026-12-{day}T{time_}+00:00').timestamp()
    def fresh():
        root = Path(tempfile.mkdtemp(dir=_T))
        (root / '.context').mkdir()
        return root
    def add(root, ident, item='read the export report', next_='read it', **more):
        ob.store_add(root, dict(dict(t='open', id=ident, source='handoff', owner='orchestrator', item=item, next=next_, ts=clock('05:00:00'), due=clock('05:00:00', 31)), **more))
    def told(root, now, to=None):
        sent = []
        with patch.object(ob, 'TYPED_DAILY', False), patch.object(ob, 'live_terminals', return_value=None), \
                patch.object(agent_roles, 'area_seats', return_value={}), patch.dict(os.environ, AGENT_MACHINE_REGISTRY=str(made / 'machines.json')):
            ob.alert_overdue(root, lambda _root, text, target=None: sent.append((target, text)) or True, now)
        return [sorted(re.findall(r'(?m)^- (\S+) \|', text)) for target, text in sent if target == to]

    root = fresh()
    add(root, 'plain')
    add(root, 'his', next_="wait for Simon's word on #12")
    add(root, 'dropped', source='request', part=1, source_message={'at': clock('05:00:00', 23)}, ts=clock('05:00:00', 23))
    add(root, 'lead', owner=ob.CONFIG_CONTACT, scope='config')
    order.write_text(json.dumps({'quiet': True, 'until': None}))
    check(told(root, clock('09:00:00')) == [['dropped', 'plain']], 'a list waits for no window; what waits for his answer stays off while he sleeps')
    check(told(root, clock('11:40:00')) == [], 'nothing new, nothing sent')
    order.write_text(json.dumps({'quiet': False}))
    check(told(root, clock('18:30:00')) == [['his']], 'and is told once he is awake, at any hour')
    root = fresh()
    add(root, 'lead', next_="wait for Simon's word on #12", owner=ob.CONFIG_CONTACT, scope='config')
    order.write_text(json.dumps({'quiet': True, 'until': None}))
    check(told(root, clock('09:00:00'), ob.CONFIG_CONTACT) == [['lead']], 'a lead keeps its whole list')
    root = fresh()
    add(root, 'his', next_="wait for Simon's word on #12")
    order.write_text(json.dumps({'quiet': True, 'until': clock('08:00:00')}))
    check(told(root, clock('09:00:00')) == [['his']], 'a sleep order whose end is over holds nothing')
    root = fresh()
    add(root, 'his', next_="wait for Simon's word on #12")
    order.write_text(json.dumps({'quiet': True, 'until': None}))
    with patch.object(ob, 'dropped_parts', side_effect=ValueError('unreadable')):
        check(told(root, clock('09:00:00')) == [['his']], 'what cannot be read holds nothing')
    for text, waits in (("wait for Simon's word", True), ('wait for his answer', True), ('merge after Simon says yes', True), ('blocked by Simon', True), ("wait for Simon's word, do not merge before his yes", True), ('needs his decision on the price', True), ('Simon: yes or no to #12', True),
                        ('no need for Simon', False), ('do not wait for Simon', False), ('Simon: said yes, run the refund', False), ('Simon has approved it, merge now', False), ('read the report', False), ('fix the refund; if he answers no, roll back', False), ('roll back now, tell him when he confirms receipt', False),
                        ('repair it until he approves', False), ('repair the refund, then wait for his word', False)):
        check(ob.waits_for_his_answer(dict(owner='orchestrator', next=text)) == waits, f'{text!r}: waits is not {waits}')


def findings_contract():
    """30 Dec 2026: a message with no READY, no BLOCKED and no request made no row, and its text was gone after a compaction."""
    import contextlib
    import io
    from unittest.mock import patch
    root = Path(tempfile.mkdtemp(dir=_T))
    (root / '.context').mkdir()
    def ran(*argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ob.main(list(argv))
        return out.getvalue()
    def heard(text, sender='box/t5 export-page', sid='s1', prompt='<hc from="{}">{}</hc>'):
        with patch.object(ob, '_root', return_value=root), patch.object(ob, 'list_in_background'), patch.dict(os.environ, HC_TERMINAL_ID='t1'):
            ob.capture_prompt(dict(hook_event_name='UserPromptSubmit', cwd=str(root), session_id=sid, prompt=prompt.format(sender, text)))
    wrong = 'What I read on the live page contradicts the brief:\nthe price is per month.\n' + 'and more of it\n' * 40
    heard(wrong.strip())
    rows = [json.loads(line) for line in (root / ob.FINDINGS).read_text().splitlines()]
    check([(r['from'], r['text'], r['owner']) for r in rows] == [('box/t5 export-page', wrong.strip(), 't1')], 'a message with no label is kept whole')
    check(not ob.store_state(root)[0], 'no phrase makes a row of it: whoever reads it judges that')
    heard('19 rows new or changed', prompt='<hc from="{}">[from obligation safety net] {}</hc>')
    heard('the export ended', prompt='<task-notification from="{}">{}</task-notification>')
    check(len((root / ob.FINDINGS).read_text().splitlines()) == 1, 'a list or a note of an own command is no message')
    heard('#1940 READY at 0fddb7db0, ready to queue')
    heard('screenshots 3 of 9', sid='other', sender='t7')
    note = ob.findings_note(root, 's1')
    check(': 2, newest first' in note and wrong.strip() in note and note.index('#1940 READY') < note.index('contradicts the brief') and 'settled' not in note and 'close' not in note,
          f'a chat that starts again reads each whole, a hand-back with a row too, and owes no answer: {note}')
    check('screenshots 3 of 9' in ob.findings_note(root, 'fresh', 't1'), 'so does the next chat in the same terminal')
    long = 'line of a long report\n' * 900
    heard(long.strip())
    note = ob.findings_note(root, 's1')
    newest = json.loads((root / ob.FINDINGS).read_text().splitlines()[-1])
    check(len(note) < 10000 and '3 do not fit here' in note and newest['id'] in note, f'one too long for the start is named with the command that prints it: {note[:300]}')
    check(long.strip() in ran('findings', newest['id'], '--root', str(root)) and 'contradicts' in ran('findings', '--root', str(root)), 'and it prints them whole')
    full = ob.findings_note(root, 's1', '', ob.FINDINGS_SHOWN - 9500)
    check(len(full) < 500 and '3 do not fit here' in full, f'beside a full start context only the command is given: {full}')
    with patch.object(ob, '_now', return_value=time.time() + ob.WINDOW_H * 3600 + 60):
        check(ob.findings_note(root, 'other') == '' and (root / ob.FINDINGS).read_text() == '', 'after 48 hours it drops off by itself')
    with patch.object(ob, 'note_findings', side_effect=OSError('disk full')):
        heard('nothing breaks when it cannot be kept')

    sent = []
    items = [(dict(id=f'r{n}', item='word ' * 40 + f'end{n}', owner='t1', source='handoff', ts=time.time()), 'v', True) for n in range(26)]
    ob._alert(root, lambda _root, text, *to: sent.append(text) or True, time.time(), '', items, dict(due=0, unknown=0, attempts=0, sent=0, messages=0, waiting=0))
    check(sent[0].count('\n- r') == 20 and '6 more are not named here. List every open row:' in sent[0] and 'end19' in sent[0],
          f'a summary names its rows whole and says how many are left: {sent[0][-300:]}')


def carried_by_contract():
    """31 Dec 2026: 334 open asks named the pull request that carries them, each quiet until January, so its end would have told nobody."""
    import json
    from unittest.mock import patch
    import agent_roles
    root, at, day = Path(tempfile.mkdtemp(dir=_T)), ob._stamp('2026-12-24T10:00:00Z'), 86400
    (root / '.context').mkdir()
    def ask(ident, next_, typed=at, **more):
        ob.store_add(root, dict(dict(t='open', id=ident, source='request', session='s1', owner='t11', item='and it shows the price ' + ident, next='do it', pr='', part=int(ident[-1]),
                                     source_message=dict(at=typed), ts=typed), **more))
        if next_:
            ob.store_add(root, dict(t='block', id=ident, ts=at + 60, evidence=next_, reason=next_, until=at + 9 * day))
    ask('work-ask-a-1', 'Not live yet. Carried by PR #7 #8, row p1. Waits for Simon: reply "merge 7 8" (question q1). Step before: none')
    ask('work-ask-a-2', 'Not live yet. Carried by PR #7 #8, row p1.')
    ask('work-ask-b-1', 'Not live yet. Carried by PR #7.', at + 1, session='s2')  # the same message in a second chat
    ask('work-ask-c-1', 'Not live yet. Carried by PR #7, row p1.', at + 500)
    ask('work-ask-d-1', 'Unsure: not found. Carried by PR #9.', at + 900)
    ask('work-ask-e-1', 'he compared it with #7 and wants the other way')
    ask('work-ask-f-1', '', at + 8 * day, pr='8')
    rows = lambda: ob.store_state(root)[0]  # noqa: E731
    counts = lambda: {n: len(ob.typed_times(some)) for n, some in ob.still_open(rows().values()).items()}  # noqa: E731
    check(counts() == {'7': 2, '8': 2, '9': 1}, f'messages of his by pull request, one typed into two chats once: {counts()}')
    ob.store_add(root, dict(t='open', id='product-missing-7-x', source='product', session='', repo='o/r', pr='7', head='x', owner=ob.AFTER_MERGE_OWNER, criteria=[], checks=[], watch=True,
                            landed_at=ob.DELIVERY_FROM + 60, merge_sha='a' * 40, item='Verify merged PR #7 on production', next='read it'))
    states = {'7': ['MERGED', '2026-12-25T10:00:00Z'], '8': ['OPEN', ''], '9': ['CLOSED', '2026-12-23T10:00:00Z']}
    def told(now):
        sent = []
        with patch.object(ob, 'TYPED_DAILY', False), patch.object(ob, 'live_terminals', return_value=None), patch.object(agent_roles, 'area_seats', return_value={}), \
                patch.object(ob, 'pr_ends', side_effect=lambda _root, numbers, facts=None: {n: (states[n][0], ob._stamp(states[n][1])) for n in numbers if states.get(n, [''])[0] in ('MERGED', 'CLOSED')}):
            ob.alert_overdue(root, lambda _root, text, target=None: sent.append(text) or True, now)
        return '\n'.join(sent)
    told(at + 2 * day)
    quiet = {i for i, r in rows().items() if r.get('quiet_until')}
    check(quiet == {'work-ask-a-1', 'work-ask-a-2', 'work-ask-e-1'}, f'an ask sleeps on only while one of its pull requests is open: {quiet}')
    text = told(at + 2 * day + 31 * 60)
    check('work-ask-d-1' in text and 'Was carried by PR #9 (closed without a merge)' in text and 'work-ask-c-1' not in text, f'the lead hears of a closed one half an hour later: {text}')
    check('Was carried by PR #7 (merged)' in told(at + 2 * day + 5 * 3600), 'what the check on production left open is told some hours later')
    row = next(r for r in ob.collect(root, '', now=at + 2 * day, facts={}, complete=True)[0] if r['source'] == 'product')
    check(row['item'].endswith('| 2 of his messages still hang on it: work-ask-a, work-ask-b, work-ask-c'), f'the row for the check on production names them: {row["item"]}')
    states['8'] = ['MERGED', '2026-12-26T10:00:00Z']
    told(at + 3 * day)
    check(rows()['work-ask-a-1']['next'].startswith('Not live yet. Was carried by PR #7 #8 (merged), row p1.') and 'Waits for Simon' not in rows()['work-ask-a-1']['next'],
          f"a merge he gave is asked for no more: {rows()['work-ask-a-1']['next']}")
    before = len(list(ob.store_rows(root)))
    ob.store_add(root, dict(t='block', id='work-ask-d-1', ts=at + 3 * day, evidence='a new one is being built', reason='a new one is being built', until=at + 9 * day))
    told(at + 3 * day + 60)
    check(rows()['work-ask-d-1'].get('quiet_until') == at + 9 * day and not [r for r in list(ob.store_rows(root))[before + 1:] if r['t'] == 'block'], 'each is woken once, and a new date of its lead stands')


real = ob.dropped_parts
forward_list_contract()
put_off_contract()
quiet_lists_contract()
dated_rows_and_holds_contract()
program_rows_contract()
no_lead_contract()
def sign_in_code_contract():
    """A one-time sign-in code is no ask and shows nowhere (31 Dec 2026: one stood as an open row that every chat read)."""
    long, mask = "Ab3_" * 12 + "#" + "Cd4-" * 11, ob.SIGN_IN
    for message in (long, "123456", "code: 4421-90"):
        check(ob.split_asks(message) == [], "a code alone is no ask")
        check(ob.dictated(f"<pasted_content id=\"1\">{message}</pasted_content id=\"1\">") == "", "a pasted code is no ask")
        ledger = f"## 2026-12-31T00:00:00Z · ask · session s\n\n```\n{message}\n```\n"
        check(ob.ledger_asks(ledger, follow_up=True) == [], "the ledger's asks hold no code")
    check(ob.split_asks("- fix the menu\n- ship 1234567 rows") == ["fix the menu", "ship 1234567 rows"], "a number in a sentence stays")
    check(ob.split_asks(f"sign me in with {long} now") == [f"sign me in with {mask} now"], "a code inside an ask is masked")
    row = ob.state_of([{"t": "open", "id": "work-ask-0", "ts": 1, "source": "request", "item": long, "part": 0}])[0]["work-ask-0"]
    check(row["item"] == mask, "a row written before the rule shows no code")


sign_in_code_contract()
findings_contract()
carried_by_contract()

print("\n".join("FAIL " + f for f in FAILS) or f"obligations: PASS ({CHECKS} checks)")
sys.exit(1 if FAILS else 0)
