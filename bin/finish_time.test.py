#!/usr/bin/env python3
"""Tests for bin/finish_time.py: what it learns from the heavy steps of a machine and what it makes of it."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import finish_time as ft

NOW = 1_800_000_000


class Learned(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / 'telemetry.jsonl'

    def write(self, *rows):
        self.log.write_text(''.join(json.dumps(r) + '\n' for r in rows))

    def row(self, ago, wait=0, hold=100, **over):
        return dict(dict(time=NOW - ago, event='result', result=0, owner='a', wait_seconds=wait, hold_seconds=hold), **over)

    def test_the_wait_is_the_one_of_the_last_two_hours(self):
        self.write(*[self.row(80000, 500)] * 9, *[self.row(60 * i, 10) for i in range(1, 4)])
        self.assertEqual(ft.summary(self.log, NOW)['wait_s'], 10)
        self.write(*[self.row(80000, 500)] * 9, self.row(60, 10))
        self.assertEqual(ft.summary(self.log, NOW)['wait_s'], 500, 'two rows say too little, so the day counts')
        self.write(*[self.row(60, 5)] * 2, *[self.row(60, 900, event='deferred', result=75, hold_seconds=None)] * 3)
        self.assertEqual(ft.summary(self.log, NOW)['wait_s'], 900, 'a refused step waited too')

    def test_run_times_per_kind_come_from_steps_that_passed(self):
        self.write(*[self.row(60, hold=h, kind='unit-test') for h in (100, 110, 120, 130, 140)], self.row(60, hold=3, result=1, kind='unit-test'),
                   self.row(60, hold=900, kind='build', owner='b'), self.row(60 * 86400, hold=9999))
        got = ft.summary(self.log, NOW)
        self.assertEqual((got['kinds'], got['runs'], got['steps']), ({'unit-test': [5, 120], 'build': [1, 900]}, 6, 3))
        self.assertEqual(ft.expected_run(['npx', 'vitest', 'run'], self.log, NOW), 120)
        self.assertIsNone(ft.expected_run(['next', 'build'], self.log, NOW), 'one run is no past')

    def test_a_run_over_twice_its_expected_time_is_counted(self):
        self.write(self.row(60, hold=201, expected_seconds=100), self.row(60, hold=199, expected_seconds=100),
                   self.row(60, hold=50, expected_seconds=10), self.row(60, hold=500), self.row(90000, hold=900, expected_seconds=1))
        self.assertEqual(ft.summary(self.log, NOW)['slow'], [1, 3])

    def test_a_missing_or_broken_file_says_nothing(self):
        self.assertEqual(ft.summary(self.log, NOW), {})
        self.log.write_text('{"time": 1, "eve\nnull\n[]\n')
        self.assertEqual(ft.summary(self.log, NOW), {})

    def test_only_the_kind_of_a_command_is_named(self):
        for command, kind in ((['xcodebuild', '-scheme', 'App'], 'simulator'), (['bash', '-c', 'npx playwright test a.spec.ts'], 'browser-test'),
                              (['python3', 'bin/finish_time.test.py'], 'unit-test'), (['npm', 'run', 'build'], 'build'),
                              (['./deploy', '--token', 'abc'], 'other')):
            self.assertEqual(ft.kind_of(command), kind)


class Estimate(unittest.TestCase):
    def test_wait_speed_crowding_and_steal_all_count(self):
        heavy = dict(wait_s=10.0, run_s=100.0, runs=10, steps=2, kinds={})
        base = dict(heavy=heavy, single=2.0, cores=4, used_cores=0, steal=0)
        machines = dict(plain=base, slow=dict(base, single=1.0), queued=dict(base, heavy=dict(heavy, wait_s=500.0)),
                        crowded=dict(base, used_cores=7), stolen=dict(base, steal=.5))
        got = {k: v['finish_s'] for k, v in ft.estimate(machines).items()}
        self.assertEqual(got, dict(plain=220, slow=420, queued=1200, crowded=420, stolen=420))
        self.assertEqual(ft.estimate(machines, size='big')['plain']['finish_s'], 440)

    def test_nothing_measured_gives_equal_machines(self):
        got = ft.estimate({'a': dict(cores=4), 'b': dict(cores=8)})
        self.assertEqual(got['a'], got['b'])


class Timetable(unittest.TestCase):
    TIMES = {'ci': (9, 480), 'deploy': (5, 300)}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, AGENT_STEP_TIMES=str(Path(self.tmp.name) / 'steps.jsonl'), AGENT_LOCAL_CAPACITY_STATE=self.tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def test_steps_in_a_row_add_up_and_steps_side_by_side_count_once(self):
        self.assertEqual(ft.timetable(['ci', 'deploy'], times=self.TIMES)[1:], (780, []))
        self.assertEqual(ft.timetable(['ci+review=20', 'deploy'], times=self.TIMES)[1], 1500)
        lines, _, unknown = ft.timetable(['ci+film', 'review=20'], times=self.TIMES)
        self.assertEqual((unknown, lines), (['film'], ['ci: 8 min (measured, 9 runs)', 'review: 20 min (guess)']))

    def test_a_step_is_learned_once_and_only_from_enough_runs(self):
        for i in range(2):
            self.assertTrue(ft.note_step('ci', 'sha%d' % i, 400 + i, NOW))
        self.assertEqual(ft.step_times(NOW), {})
        self.assertFalse(ft.note_step('ci', 'sha1', 9999, NOW), 'the same head was counted twice')
        self.assertFalse(ft.note_step('ci', 'odd', -5, NOW))
        ft.note_step('ci', 'sha2', 900, NOW)
        self.assertEqual(ft.step_times(NOW), {'ci': (3, 401)})
        self.assertEqual(ft.step_times(NOW + 15 * 86400), {}, 'times of last month still counted')
        with mock.patch.dict(os.environ, AGENT_STEP_TIMES='/dev/null/none'):
            self.assertFalse(ft.note_step('ci', 'x', 5), 'a log that cannot be written stopped the caller')

    def run_at(self, minutes, *more):
        for i in range(3):
            ft.note_step('ci', 's%d' % i, 480)
        out = io.StringIO()
        at = time.strftime('%H:%M', time.localtime(time.time() + minutes * 60))
        with contextlib.redirect_stdout(out):
            code = ft.main(['timetable', 'ci', 'review=12', '--at', at, *more])
        return code, out.getvalue()

    def test_a_promise_past_twice_the_sum_names_what_holds_it(self):
        self.assertEqual(self.run_at(30)[0], 0)
        code, text = self.run_at(300)
        self.assertEqual(code, 1, text)
        self.assertIn('times the sum', text)
        code, text = self.run_at(300, '--held-by', 'store review: Apple decides')
        self.assertEqual(code, 0, text)
        self.assertIn('held by store review', text)

    def test_a_promise_is_kept_and_a_second_slip_is_called_out(self):
        self.assertFalse(ft.promised('501', NOW + 3600, NOW))
        for i, minutes in enumerate((60, 120, 180)):
            self.assertEqual(ft.note_promise('501', NOW + minutes * 60, 780, now=NOW + i), i == 2, minutes)
        self.assertTrue(ft.promised('501', NOW + 181 * 60, NOW + 5))
        self.assertFalse(ft.promised('501', NOW + 300 * 60, NOW + 5))
        self.assertFalse(ft.promised('502', NOW + 180 * 60, NOW + 5))
        self.assertFalse(ft.promised('501', NOW + 180 * 60, NOW + 7 * 3600), 'a promise of this morning still counted')
        self.assertFalse(ft.note_promise('501', NOW + 100 * 60, 780, now=NOW + 9), 'an earlier time is no slip')
        self.assertEqual(ft.far_promises(NOW - 60, NOW + 60), (4, 4))
        self.assertNotIn('promise', ft.step_times(NOW + 60))
        code, text = self.run_at(25, '--pr', '#601')
        self.assertEqual((code, ft.far_promises(time.time() - 60)), (0, (0, 1)), text)

    def test_tests_github_can_run_go_there(self):
        top = Path(self.tmp.name) / 'app'
        flow = top / '.github/workflows/deploy.yml'
        flow.parent.mkdir(parents=True)
        for argv in (['init', '-q', '-b', 'fix/a'], ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '--allow-empty', '-m', 'x']):
            subprocess.run(['git', '-C', str(top), *argv], check=True)
        route = lambda *words: ft.on_github(words, str(top))
        flow.write_text('on:\n  workflow_dispatch:\njobs:\n  a:\n    run: npm test\n')
        self.assertEqual(route('npm', 'test'), '', 'an extra run nobody gets anyway was asked for')
        flow.write_text('on:\n  pull_request:\njobs:\n  a:\n    run: node check-title.mjs\n')
        self.assertEqual(route('npm', 'test'), '', 'its checks for a pull request hold no test')
        flow.write_text('on:\n  pull_request:\njobs:\n  a:\n    run: npm test && npx tsc\n')
        for words in (('npm', 'test'), ('--', 'npx', 'tsc', '--noEmit'), ('deno', 'test', '-A')):
            self.assertIn('deploy.yml runs them for this pull request anyway', route(*words), words)
            self.assertNotIn('workflow run', route(*words))
        (top / 'all.sh').write_text('npx vitest run\n')
        (top / 'walk.sh').write_text('npx vitest run\nnpx playwright test walk\n')
        self.assertIn('deploy.yml', route('bash', 'all.sh'))
        for words in (('bash', 'walk.sh'), ('npx', 'vitest', 'run', 'src/a.test.ts'), ('deno', 'test', '-A', 'jobs/paid.sqlcheck.ts'), ('npm', 'ci'), ('supabase', 'db', 'test'), ('bash', 'gone.sh')):
            self.assertEqual(route(*words), '', words)
        for words in (('npx', 'tsc', '-p', 'tsconfig.typecheck.json'), ('npx', 'tsc', '--noEmit', 'tsconfig.typecheck.json'), ('npx', 'vitest', '--config', 'vitest.typecheck.config.ts'),
                      ('npx', 'vitest', 'run', 'vitest.typecheck.config.ts'), ('npx', 'vitest', '-c', 'all.check.ts'), ('npx', 'vitest', '--config=all.check.ts'),
                      ('npx', 'vitest', '--project', 'all.check.ts'), ('npx', 'tsc', '-p', 'all.check.ts')):
            self.assertIn('deploy.yml', route(*words), 'a whole run with its settings file: %s' % (words,))
        for name in ('a.check.ts', 'a.sqlcheck.tsx', 'a.check.mjs', 'a.check.js', 'a.check.py'):
            self.assertEqual(route('npx', 'vitest', '-c', 'vitest.config.ts', name), '', name)
        self.assertEqual(ft.on_github(('npm', 'test'), self.tmp.name), '', 'a folder without a repository')

    def test_a_web_build_there_never_stands_for_an_android_build(self):
        top = Path(self.tmp.name) / 'app'
        flow = top / '.github/workflows/deploy.yml'
        flow.parent.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(top)], check=True)
        gradle = (('android/gradlew', '-p', 'android', ':app:assembleDebug'), ('./gradlew', 'testDebugUnitTest'), ('gradle', 'build'), ('pytest', '-q'))
        web = 'on:\n  pull_request:\njobs:\n  a:\n    run: npm run build && npm test\n'
        for said in (web, web + '    # gradle and pytest run elsewhere\n'):
            flow.write_text(said)
            for words in gradle:
                self.assertEqual(ft.on_github(words, str(top)), '', words)
            self.assertIn('deploy.yml', ft.on_github(('npm', 'run', 'build'), str(top)))
        flow.write_text(web + '  b:\n    run: ./gradlew build && pytest\n')
        for words in gradle:
            self.assertIn('deploy.yml', ft.on_github(words, str(top)), words)

    def test_the_first_items_are_counted_apart(self):
        rows = [dict(time=NOW - 60, event='result', result=0, wait_seconds=w, hold_seconds=h, **p)
                for w, h, p in ((90, 300, {'place': 0}), (500, 200, {'place': 2}), (700, 500, {}))]
        log = Path(self.tmp.name) / 't.jsonl'
        log.write_text(''.join(json.dumps(r) + '\n' for r in rows))
        self.assertEqual(ft.summary(log, NOW)['first'], [90, 500, 1000])
        log.write_text(json.dumps(rows[2]) + '\n')
        self.assertNotIn('first', ft.summary(log, NOW))

    def test_what_stood_in_the_line_and_when(self):
        log = Path(self.tmp.name) / 't.jsonl'
        rows = [dict(kind='build', wait_seconds=100, hold_seconds=50, wait_breakdown=dict(slot_seconds=60, own_step_seconds=40)),
                dict(kind='other', wait_seconds=9, hold_seconds=5, wait_breakdown=dict(own_step_seconds=9)),
                dict(event='deferred', wait_seconds=30, wait_breakdown=dict(host_seconds=30))]
        log.write_text(''.join(json.dumps({**dict(time=NOW - 60, event='result', result=0), **r}) + '\n' for r in rows))
        self.assertEqual(ft.waited(log, NOW - 600), [['build', NOW - 170, NOW - 110], ['other', NOW - 90, NOW - 60]], 'a wait for its own step is none for room')
        self.assertEqual(ft.waited(log, NOW - 100), [['other', NOW - 90, NOW - 60]])

    def test_the_gate_goes_in_front_of_each_heavy_step_and_nothing_else_changes(self):
        """31 Dec 2026: 1395 of 1973 heavy steps on the strongest machine never asked the gate; nearly all stood inside a longer line."""
        gate = ft.GATE % 'me'
        for text in ('cd x && @npx vitest run 2>&1 | tail -5', 'A=1 @timeout 300 npm run typecheck; echo $?', '@npx tsc --noEmit & @npx eslint . &>out',
                     'for d in a b; do (cd $d && @npm test -- --run); done', "ssh box 'cd y && @deno task check' > l 2>&1 &", 'bash -lc "cd y && @npx tsc -p ."',
                     'time @npx playwright test e2e/a.spec.ts', 'if ! @npx tsc; then echo bad; fi', '@env A=b nohup npx jest > x &', 'npm ci && @npm run build',
                     '@deno test -A --group=functions', '@pnpm --filter web test', 'x \\\n && @yarn lint', "echo 'a  b' # it's\n@npx fallow audit",
                     "cat > f <<'EOF' && cat <<-X\nnpx tsc 'open\nEOF\nnpx tsc\n\tX\n@npx tsc", 'cat <<< x; @npx tsc', '@./gradlew assembleDebug',
                     'out=$(@npx vitest run); echo $out', 'echo "types: $(cd x && @npx tsc | wc -l) of $((1 + 2))"', 'bash -c "n=$(@npx tsc)"',
                     'a="$(echo "$(@npx tsc)")" @npm test', 'if [ "$(@npx tsc 2>/dev/null)" ]; then ls; fi'):
            self.assertEqual(ft.through_the_gate(text.replace('@', ''), 'me', ['box']), (text.replace('@', gate), []), text)
        for text in ('ls', 'git commit -m "npx vitest run"', 'grep -rn playwright . | head', 'npx vitest --version; npx playwright test --list', 'npx vitest --watch',
                     'python3 ~/.agents/bin/local-capacity.py run --owner a -- npx vitest run', '~/.agents/bin/native-slot.sh run --for x -- npm test',
                     '# npx vitest run\nls', 'npm view vitest version', 'yarn why jest', 'npm install vitest', 'npx supabase start', 'xcodebuild test',
                     'CHROME=$(ls -d ~/.cache/ms-playwright/chromium-*/chrome | head -1)', 'f=$(git diff --name-only -- "*.test.ts")', "echo '$(npx tsc)' \\$(npx",
                     "git commit -m \"$(cat <<'X'\nnpx vitest run\nX\n)\"", 'echo "say $(echo \'npx tsc\')"', 'echo $((1 + $(date +%s))) vitest'):
            self.assertEqual(ft.through_the_gate(text, 'me'), (text, []), text)

    def test_a_heavy_step_that_stays_as_typed_is_counted_with_its_reason(self):
        for text, kind, why in (("npx vitest run a.test.ts 'b c.test.ts'", 'unit-test', 'few files'), ('python3 bin/a.test.py', 'unit-test', 'few files'),
                                ('npx eslint src/a.ts', 'lint', 'few files'), ("cat <<'X' > f\nnpx vitest run", 'unit-test', 'for sure'),
                                ("npx tsc && echo 'open", 'build', 'for sure'), ("ssh elsewhere 'deno test'", 'unit-test', 'its machine'),
                                ('bash -c "echo \\"a\\" && npx tsc"', 'types', 'its quotes'), ('out=$(npx vitest run 2>&1 | tail -3); echo $out', 'unit-test', "the gate's words"),
                                ('out=`npx vitest run`; echo $out', 'unit-test', 'inside `'), ('echo "$(npx vitest run a.test.ts)"', 'unit-test', 'few files'),
                                ("hc exec --on box --timeout 50 -- bash -lc 'npx vitest run'", 'unit-test', 'hc')):
            same, left = ft.through_the_gate(text, 'me', ['box'])
            self.assertEqual((same, [k for k, _ in left]), (text, [kind]), text)
            self.assertIn(why, left[0][1], text)
        self.assertEqual(len(ft.through_the_gate('npx vitest run a.test.ts b.test.ts c.test.ts d.test.ts', 'me')[1]), 0, 'four files are a run of their own')

    def test_a_chat_that_has_a_slot_here_never_waits_for_itself(self):
        why = 'its chat has a step running'
        self.assertEqual(ft.through_the_gate('npx tsc && npx eslint a.ts', 'me', held=True), ('npx tsc && npx eslint a.ts', [('types', why), ('lint', 'few files')]))
        self.assertEqual(ft.through_the_gate("npx tsc; ssh box 'npx tsc'", 'me', ['box'], held=True),
                         ("npx tsc; ssh box '%snpx tsc'" % (ft.GATE % 'me'), [('types', why)]), "another machine's gate knows nothing of this slot")

    def test_a_taken_simulator_counts_once_and_only_for_phone_work(self):
        folder = Path(self.tmp.name)
        log = folder / 'telemetry.jsonl'
        log.write_text(''.join(json.dumps(dict(time=NOW - 60, event='result', result=0, hold_seconds=150, kind='simulator')) + '\n' for _ in range(3)))
        for held, rest in ((None, 0), (30, 120), (140, 60), (600, 600)):  # one that is over its usual time goes on about as long as it ran
            (folder / 'lease.json').write_text(json.dumps(dict(simulator='S', created=NOW - held) if held else None))
            self.assertEqual(ft.summary(log, NOW)['sim_s'], rest, held)
        busy, free = (dict(heavy={'sim_s': s}, single=20, cores=8, used_cores=0) for s in (600, 0))
        for work, more in (('ios', 600), ('general', 0)):
            got = ft.estimate({'busy': busy, 'free': free}, work)
            self.assertEqual(got['busy']['finish_s'] - got['free']['finish_s'], more, work)

    def test_a_priority_order_gets_the_measured_times_and_other_prompts_nothing(self):
        for words in ('prio the gift test please', 'this is no 1 priority above all else', 'put the banner first', 'it shouldn\u2019t take that long', 'fix it ASAP'):
            self.assertIn('ci 8 min, deploy 5 min', ft.priority_line(words, self.TIMES), words)
        for words in ('what is the first step?', 'show me all open pull requests', 'the first screen comes up slowly', '', None):
            self.assertEqual(ft.priority_line(words, self.TIMES), '', words)


if __name__ == '__main__':
    unittest.main()
