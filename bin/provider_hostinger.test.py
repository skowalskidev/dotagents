#!/usr/bin/env python3
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import machine_allocator  # noqa: E402
import provider_hostinger as host  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def after(*spells, rest=6):
    """Ten-minute rows: `rest` quiet hours, then these (hours, busy, steal)."""
    rows = []
    for hours, busy, steal in ((rest, 0, 2), *spells):
        for _ in range(round(hours * 6)):
            at = rows[-1]['at'] if rows else 0
            rows.append({'start_at': at, 'at': at + 600, 'cpu_busy_percent': busy, 'steal_percent': steal})
    return rows


def answer(*spells):
    rows = after(*spells)
    return host.answer(rows, rows[-1]['at'])


class Answer(unittest.TestCase):
    def test_full_speed_until_little_is_saved(self):
        for spells, share, no in ((((1, 100, 2),), 1, False), (((9, 60, 2),), 1, False), (((1.5, 100, 2),), .5, True), (((9, 70, 10),), .3, True),
                                  (((1.5, 100, 2), (.5, 20, 2)), 1, False)):
            with self.subTest(spells=spells):
                got = answer(*spells)
                self.assertEqual((got['share'], bool(got['no'])), (share, no), got)
        self.assertRegex(answer((1.5, 100, 2))['no'], r'^full, try again about \d\d:\d\d: 25% of its saved CPU time is left')

    def test_it_speeds_up_again_only_with_half_saved(self):
        self.assertEqual(answer((1.5, 100, 2), (.17, 20, 2))['share'], .5)
        self.assertEqual(answer((1.5, 100, 2), (.67, 20, 2))['share'], 1)

    def test_the_lowest_share_is_only_for_when_little_is_saved(self):
        slow = ((1.5, 100, 2), (.5, 40, 2))  # half speed, and it saves
        self.assertEqual(answer(*slow)['share'], .5)
        self.assertEqual(answer((1.5, 100, 2), (.5, 58, 2))['share'], .3, 'busy at half speed, and little is saved')
        kept = answer(*slow, (.67, 58, 2))
        self.assertEqual((kept['share'], kept['no']), (.5, None), 'as busy, but enough is saved: %s' % kept)
        self.assertEqual(answer((1.5, 100, 2), (.5, 58, 2), (.34, 40, 2))['share'], .5, 'and it ends when enough is saved again')

    def test_it_names_a_time_that_lies_ahead(self):
        rows = after((1.5, 100, 2))
        got = host.answer(rows, rows[-1]['at'])
        self.assertTrue(600 <= got['until'] - rows[-1]['at'] <= 7200, got)

    def test_a_limit_is_seen_and_empties_the_store(self):
        got = answer((.5, 27, 58))
        self.assertEqual(got['share'], host.LIMITED_SHARE)
        self.assertIn('has limited this machine for 0.5 h', got['no'])
        for spells in (((.3, 27, 58),), ((4, 55, 41),), ((4, 27, 39),)):  # a short spell, a busy machine on a full host, a mild one
            self.assertNotIn('LIMITED', answer(*spells)['text'])
        self.assertIn('saved CPU time', answer((3, 27, 58), (.34, 10, 2))['no'], 'after a limit it starts from nothing')

    def run_of(self, hours, outside=0.0, limit=None, before=((1.5, 100, 2),)):
        """[(hour, share, no)] while there is always more to do: our slice takes its share, `outside` runs beside it, and a limit leaves `limit`."""
        rows, out = after(*before), []
        share = host.answer(rows, rows[-1]['at'])['share']
        for step in range(round(hours * 6)):
            wish = min(1.0, share + outside)
            used = min(wish, limit or 1.0)
            at = rows[-1]['at']
            rows.append({'start_at': at, 'at': at + 600, 'cpu_busy_percent': 100 * used, 'steal_percent': 100 * (wish - used) + 2})
            got = host.answer(rows, at + 600)
            share = got['share']
            out.append((step / 6, share, got['no']))
        return out

    def test_it_gets_back_to_full_speed_beside_work_our_slice_does_not_hold(self):
        for outside in (0, .05, .1, .2):
            with self.subTest(outside=outside):
                got = self.run_of(8, outside)
                self.assertLess(next(hour for hour, _, no in got if hour and not no), 3.5, 'heavy jobs start again')
                if outside <= .05:  # what the system takes beside our slice: 2% of the machine over 26 h, measured 31 Dec 2026
                    self.assertLess(next(hour for hour, share, _ in got if hour and share == 1), 8, got)
                else:  # more than that keeps it near the baseline: as much gets done as with turns of full and of 30%
                    self.assertGreater(sum(min(1, share + outside) for _, share, _ in got) / len(got), .55, got)

    def test_during_a_limit_it_never_goes_back_to_full_speed(self):
        for before in (((1.5, 100, 2),), ((1, 0, 2),), ((1, 80, 2),)):  # slowed already, from a full store, from a busy hour
            with self.subTest(before=before):
                got = [(share, no) for hour, share, no in self.run_of(24, limit=.27, before=before) if hour >= .5]
                self.assertEqual([one for one in got if one[0] == 1 or not one[1]], [], 'and no heavy job starts')

    def test_the_share_comes_from_the_readings_alone(self):
        """What the slice allows now, a second reading of the same history or a failed one in between changes nothing."""
        rows, said = after((1.5, 100, 2), (.34, 40, 2)), []
        for quota, seen in (('4s', rows), ('2s', rows), ('1200ms', rows), ('2s', []), ('infinity', rows)):
            with mock.patch.object(host.os, 'cpu_count', return_value=4), mock.patch.object(machine_allocator, 'log_rows'):
                said.append(host.room(seen, rows[-1]['at'], lambda argv, **_: subprocess.CompletedProcess(argv, 0, 'CPUQuotaPerSecUSec=' + quota, '')).get('share'))
        self.assertEqual(said, [.5, .5, .5, None, .5])

    def test_a_gap_in_the_readings_starts_from_nothing(self):
        rows = after((1, 10, 2))
        later = [dict(r, start_at=r['start_at'] + 86400, at=r['at'] + 86400) for r in after((1, 10, 2), rest=0)]
        self.assertGreater(host.answer(rows, rows[-1]['at'])['saved'], .9)
        self.assertLess(host.answer(rows + later, later[-1]['at'])['saved'], .7)

    def test_an_unread_machine_gives_no_answer(self):
        rows = after((3, 100, 2))
        for seen, at in (([], 3600), (rows, rows[-1]['at'] + 901), (rows[:5], 3000), (rows[-6:-3] + rows[-2:], rows[-1]['at']), ([{'at': 'x'}], 3600)):
            self.assertEqual(host.answer(seen, at), {})

    def test_duplicate_rows_save_nothing_twice(self):
        rows = after((1, 100, 2))
        self.assertEqual(host.answer(rows * 2, rows[-1]['at']), host.answer(rows, rows[-1]['at']))

    def test_from_a_full_store_none_of_the_real_limits_comes(self):
        """The hourly means before the limits of 22, 23 and 24 Dec 2026, from a full store: without the slower share it runs out, with it not."""
        for before in ((55, 60, 72, 65, 71, 80, 77, 62, 79), (68, 55, 37, 60, 66, 66, 68, 69, 71, 86), (57, 84, 85, 81, 72, 90)):
            for follow in (False, True):
                rows, share, queue, low = after(), 1.0, 0.0, 1
                for busy in before:
                    for _ in range(6):
                        used = min(share if follow else 1.0, busy / 100 + queue)
                        queue += busy / 100 - used
                        at = rows[-1]['at']
                        rows.append({'start_at': at, 'at': at + 600, 'cpu_busy_percent': 100 * used, 'steal_percent': 5})
                        got = host.answer(rows, at + 600)
                        share, low = got['share'], min(low, got['saved'])
                with self.subTest(before=before, follow=follow):
                    self.assertTrue(low > .2 if follow else low <= .2, low)
                    self.assertLess(queue, 6, 'at most an hour of the machine waits')


class Room(unittest.TestCase):
    def test_the_slice_follows_and_is_set_only_when_it_changes(self):
        tired, fresh = after((1.5, 100, 2)), after((1, 0, 2))
        for quota, rows, want in (('4s', tired, 200), ('2s', tired, None), ('infinity', tired, 200), ('2s', fresh, 400), ('2000ms', fresh, 400), ('4s', fresh, None),
                                  ('2s', [], 400), ('4s', [], None), ('infinity', [], None)):
            calls = []

            def run(argv, **more):
                calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, 'CPUQuotaPerSecUSec=' + quota, '')
            with self.subTest(quota=quota, want=want), mock.patch.object(host.os, 'cpu_count', return_value=4), \
                    mock.patch.object(machine_allocator, 'log_rows') as logged:
                host.room(rows, rows[-1]['at'] if rows else 0, run)
                self.assertEqual([c[-1] for c in calls[1:]], [] if want is None else ['CPUQuota=%d%%' % want])
                self.assertEqual(logged.call_count, 0 if want is None else 1)
                self.assertTrue(all('--runtime' in c for c in calls[1:]), 'a restart gives the full slice back')

    def test_the_answer_stands_when_the_slice_cannot_be_read_or_set(self):
        rows = after((1.5, 100, 2))
        for broken in ('show', 'set-property'):
            def run(argv, **more):
                if broken in argv:
                    raise FileNotFoundError if broken == 'show' else subprocess.CalledProcessError(1, argv)
                return subprocess.CompletedProcess(argv, 0, 'CPUQuotaPerSecUSec=infinity', '')
            with self.subTest(broken), mock.patch.object(machine_allocator, 'log_rows') as logged:
                got = host.room(rows, rows[-1]['at'], run)
                self.assertTrue(got['no'] and got['unset'], got)
                logged.assert_not_called()

    def test_nobody_else_knows_this_provider(self):
        """One owner: no other program, hook or rule names the provider's rules. (Its bare name in a list of vendors is no rule.)"""
        told = [str(p.relative_to(ROOT)) for folder in ('bin', 'hooks', 'rules', 'skills') for p in (ROOT / folder).rglob('*')
                if p.suffix in ('.py', '.sh', '.md') and '.test.' not in p.name and p.name != 'provider_hostinger.py'
                and re.search(r'hostinger|cpu_credit', re.sub(r'''["']hostinger["']''', '', p.read_text(errors='replace')), re.I)]
        self.assertEqual(told, [])


if __name__ == '__main__':
    unittest.main()
