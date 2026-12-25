#!/usr/bin/env python3
"""A landed config change reaches a running session once, as its changed lines (bin/rules_reread.py)."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import rules_reread as rr  # noqa: E402

ROLES = {'roles': [{'role': 'orchestrator', 'skill': 'lead-page'}, {'role': 'worker', 'skill': 'work-page'}]}
# Names of this run's own session that must not leak into a fixture session.
OWN = ('AGENT_DELEGATED_WORKER', 'AGENT_ROLE', 'AGENT_HOOK_HOST', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_PID',
       'CLAUDE_CONFIG_DIR', 'HC_TERMINAL_ID', 'CODEX_THREAD_ID', 'AGENT_WORKER_LAUNCH_ID')


def remove(folder):
    """The prompt hook leaves a detached monitor behind on purpose. It may still write here, so removing the folder takes a few tries."""
    for _ in range(100):
        shutil.rmtree(folder, ignore_errors=True)
        if not os.path.exists(folder):
            return
        time.sleep(.1)
    raise AssertionError(f'{folder} is still written to after 10 s')


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(remove, self.tmp)
        self.root = self.tmp / 'config'
        for rel, text in (('CLAUDE.md', 'index\n'), ('rules/a.md', 'keep\nold line\n'), ('rules/b.md', 'other\n'),
                          ('dotfiles/global-AGENTS.md', 'entry\n'), ('contracts/agent_roles.json', json.dumps(ROLES)),
                          (rr.PAGE % 'lead-page', 'lead v1\n'), (rr.PAGE % 'work-page', 'work v1\n')):
            self.write(rel, text)
        env = {k: v for k, v in os.environ.items() if k not in OWN}
        env.update(AGENT_RULES_ROOT=str(self.root), AGENT_PROMPT_STATE=str(self.tmp / 'state'),
                   AGENT_ROLE_STATE_DIR=str(self.tmp / 'marks'), CLAUDE_PID=str(os.getpid()))
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.really_look, quiet = rr.catch_up, mock.patch.object(rr, 'catch_up')  # its own cases below: no other starts a child
        quiet.start()
        self.addCleanup(quiet.stop)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def send(self, name, sid='one', **more):
        return rr.event(dict(hook_event_name=name, session_id=sid, cwd=str(self.tmp), **more))

    def start(self, sid='one', source='startup', **more):
        return self.send('SessionStart', sid, source=source, **more)

    def prompt(self, sid='one', text='hello', **more):
        return self.send('UserPromptSubmit', sid, prompt=text, **more)

    def tool(self, sid='one', **more):
        return self.send('PostToolUse', sid, tool_name='Bash', **more)


class Delivery(Case):
    def test_a_change_is_delivered_once_as_only_its_lines(self):
        self.start()
        self.assertEqual(self.prompt(), '')
        self.write('rules/a.md', 'keep\nnew line\n')
        text = self.prompt()
        self.assertIn('== rules/a.md\n- old line\n+ new line', text)
        self.assertNotIn('keep', text.split('==', 1)[1])
        self.assertNotIn('b.md', text)
        self.assertEqual(self.prompt(), '')
        self.assertEqual(self.tool(), '')

    def test_two_landings_between_two_prompts_arrive_as_one(self):
        self.start()
        self.write('rules/a.md', 'keep\nfirst try\n')
        self.write('rules/a.md', 'keep\nsecond try\n')
        self.write('rules/c.md', 'a new page\n')
        text = self.prompt()
        self.assertIn('- old line\n+ second try', text)
        self.assertIn('== rules/c.md\n+ a new page', text)
        self.assertNotIn('first try', text)
        self.assertEqual(self.prompt(), '')

    def test_a_revert_shows_as_its_own_change_and_a_removed_page_as_removed(self):
        self.start()
        self.write('rules/a.md', 'keep\nnew line\n')
        self.prompt()
        self.write('rules/a.md', 'keep\nold line\n')
        (self.root / 'rules/b.md').unlink()
        text = self.prompt()
        self.assertIn('- new line\n+ old line', text)
        self.assertIn('== rules/b.md\n- other', text)
        self.assertEqual(self.prompt(), '')

    def test_a_worker_in_long_work_gets_it_after_its_next_tool_call(self):
        os.environ['AGENT_DELEGATED_WORKER'] = '1'
        self.start()
        self.assertEqual(self.tool(), '')
        self.write(rr.PAGE % 'work-page', 'work v2\n')
        self.assertIn('- work v1\n+ work v2', self.tool())
        self.assertEqual(self.tool(), '')

    def test_a_session_with_nothing_changed_gets_nothing(self):
        self.start()
        os.utime(self.root / 'rules/a.md', (1, 1))  # a checkout that rewrote the same bytes
        self.assertEqual(self.prompt(), '')
        self.assertEqual(self.tool(), '')

    def test_another_profile_gets_it_too_and_each_session_once(self):
        self.start('one')
        other = self.tmp / 'other-profile/projects/x/two.jsonl'
        self.start('two', transcript_path=str(other))
        self.write('rules/a.md', 'keep\nnew line\n')
        self.assertIn('+ new line', self.prompt('one'))
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.tmp / 'other-profile')):
            self.assertIn('+ new line', self.prompt('two', transcript_path=str(other)))
            self.assertEqual(self.prompt('two', transcript_path=str(other)), '')


class CatchUp(Case):
    """26 Dec 2026: a landing is pushed to every machine within seconds, but one that was away got it at its next session start only."""
    def setUp(self):
        super().setUp()
        self.git, self.started = self.root / '.git', []
        self.git.mkdir()

    def look(self, now):
        return self.really_look(spawn=lambda command, **how: self.started.append((command, how)), now=now)

    def test_it_looks_when_nobody_did_and_then_waits(self):
        stamp = self.git / '.last-config-fetch'
        self.assertTrue(self.look(1000.0), 'never looked')
        stamp.touch()
        os.utime(stamp, (10000, 10000))
        for later, looks in ((60, False), (rr.CATCH_UP_S - 1, False), (rr.CATCH_UP_S + 600, True)):
            self.assertEqual(self.look(10000.0 + later), looks, later)
        command, how = self.started[-1]
        self.assertEqual(command[1:3], [str(self.root / 'bin/settings_split.py'), 'catch-up'])
        self.assertTrue(how['start_new_session'], 'the agent never waits for it')

    def test_only_an_agent_at_work_in_the_live_copy_looks(self):
        with mock.patch.object(rr, 'catch_up') as look:
            self.start()
            self.assertFalse(look.called, 'a start looks by itself')
            self.send('PostToolUse')
            self.assertEqual(look.call_count, 1)
            self.send('PostToolUse', agent_id='helper')
            self.assertEqual(look.call_count, 1, 'its helper adds none')
        self.git.rmdir()
        self.git.write_text('gitdir: elsewhere')
        self.assertFalse(self.look(1000.0), 'a worktree is nobody\'s live copy')

    def test_a_look_that_fails_costs_no_notice(self):
        self.start()
        self.write('rules/a.md', 'keep\nnew line\n')
        with mock.patch.object(rr, 'catch_up', side_effect=OSError('no processes left')):
            self.assertIn('+new line', self.send('PostToolUse').replace('+ ', '+'))


class Compaction(Case):
    def test_a_compaction_reads_the_rules_again(self):
        self.start()
        self.write('rules/a.md', 'keep\nnew line\n')
        self.start(source='compact')
        self.assertEqual(self.prompt(), '')

    def test_an_invoked_role_page_stays_old_through_a_compaction(self):
        self.start()
        self.assertEqual(self.prompt(text='/sk:lead-page go'), '')
        self.write(rr.PAGE % 'lead-page', 'lead v2\n')
        self.write('rules/a.md', 'keep\nnew line\n')
        self.start(source='compact')
        text = self.tool()
        self.assertIn('- lead v1\n+ lead v2', text)
        self.assertNotIn('new line', text)

    def test_the_worker_page_is_added_again_at_a_compaction(self):
        os.environ['AGENT_DELEGATED_WORKER'] = '1'
        self.start()
        self.write(rr.PAGE % 'work-page', 'work v2\n')
        self.start(source='compact')
        self.assertEqual(self.tool(), '')

    def test_loading_the_page_again_is_reading_it(self):
        self.start()
        self.prompt(text='/sk:lead-page go')
        self.write(rr.PAGE % 'lead-page', 'lead v2\n')
        self.assertEqual(self.prompt(text='/sk:lead-page again'), '')
        self.write(rr.PAGE % 'lead-page', 'lead v3\n')
        self.assertEqual(self.send('PostToolUse', tool_name='Skill', tool_input={'skill': 'sk:lead-page'}), '')

    def test_a_marked_orchestrator_hears_its_page(self):
        (self.tmp / 'marks').mkdir()
        (self.tmp / 'marks/one').write_text('orchestrator\n')
        self.start()
        self.write(rr.PAGE % 'lead-page', 'lead v2\n')
        self.assertIn('+ lead v2', self.prompt())


class OutputStyle(Case):
    def test_a_changed_output_style_is_delivered_and_a_compaction_keeps_the_old_one_pending(self):
        self.write('output-styles/short.md', 'style v1\n')
        self.start()
        self.write('output-styles/short.md', 'style v2\n')
        self.start(source='compact')
        self.assertIn('- style v1\n+ style v2', self.prompt())
        self.start(source='resume')
        self.assertEqual(self.prompt(), '')


class Size(Case):
    def test_past_six_kilobytes_the_files_and_one_command_that_prints_every_line(self):
        self.start()
        lines = ['line number %d of a long change' % i for i in range(400)]
        self.write('rules/a.md', 'keep\n' + '\n'.join(lines) + '\n')
        text = self.prompt()
        self.assertLessEqual(len(text.encode()), rr.LIMIT)
        self.assertIn('== rules/a.md (+400 -1)', text)
        self.assertNotIn('line number 399', text)
        command = text.split('other work, with:  ', 1)[1].splitlines()[0]
        printed = subprocess.run(shlex.split(command), capture_output=True, text=True, check=True).stdout
        self.assertEqual([line[2:] for line in printed.splitlines() if line.startswith('+ ')], lines)
        self.assertEqual(self.prompt(), '')

    def test_the_room_the_host_has_left_is_respected(self):
        self.start()
        self.write('rules/a.md', 'keep\n' + 'x' * 900 + '\n')
        text = rr.event(dict(hook_event_name='UserPromptSubmit', session_id='one', prompt='hi'), room=500)
        self.assertIn('cat ', text)
        self.assertNotIn('xxxx', text)


class WhoNeedsNothing(Case):
    def test_helpers_and_judges_get_nothing_and_leave_no_record(self):
        self.start()
        self.write('rules/a.md', 'keep\nnew line\n')
        self.assertEqual(self.tool(agent_id='sub1'), '')
        with mock.patch.dict(os.environ, CLAUDE_CODE_ENTRYPOINT='sdk-cli'):
            self.assertEqual(self.tool('headless'), '')
        with mock.patch.dict(os.environ, AGENT_ROLE='judge'):
            self.assertEqual(self.tool('judge'), '')
        self.assertEqual(len(list((self.tmp / 'state/rules').glob('*.json'))), 1)
        self.assertIn('+ new line', self.tool())  # the subagent did not use up its parent's notice

    def test_it_never_fails_an_event_and_says_so_in_its_log(self):
        self.start()
        shutil.rmtree(self.root / 'rules')
        (self.root / 'rules').write_text('not a folder')
        self.assertEqual(self.prompt(), '')
        self.assertIn('NotADirectoryError', (self.tmp / 'state/rules/errors.log').read_text())

    def test_a_parallel_hook_of_the_same_session_does_not_send_it_twice(self):
        import fcntl
        self.start()
        self.write('rules/a.md', 'keep\nnew line\n')
        with rr.record_path('one').with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.tool(), '')
        self.assertIn('+ new line', self.tool())


class RunningBeforeTheCode(Case):
    def git(self, *argv, date=None):
        env = dict(os.environ, GIT_COMMITTER_DATE=date or '2026-01-01T00:00:00+00:00')
        subprocess.run(['git', '-C', str(self.root), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                        *argv], check=True, capture_output=True, env=env)

    def test_a_session_with_no_record_hears_what_landed_since_it_started(self):
        self.git('init', '-q')
        self.git('add', '-A')
        self.git('commit', '-qm', 'before')
        self.write('rules/a.md', 'keep\nnew line\n')
        self.git('commit', '-qam', 'after', date='2026-03-01T00:00:00+00:00')
        transcript = self.tmp / 'old.jsonl'
        transcript.write_text('{"type":"mode"}\n{"type":"user","timestamp":"2026-02-01T00:00:00.000Z"}\n')
        text = self.prompt(transcript_path=str(transcript))
        self.assertIn('- old line\n+ new line', text)
        self.assertEqual(self.prompt(transcript_path=str(transcript)), '')

    def test_without_history_it_takes_today_and_hears_the_next_change(self):
        self.git('init', '-q')
        self.git('add', '-A')
        self.git('commit', '-qm', 'before', date='2026-03-01T00:00:00+00:00')
        self.write('rules/a.md', 'keep\nsince then\n')
        transcript = self.tmp / 'older.jsonl'  # started before the checkout's history begins
        transcript.write_text('{"type":"user","timestamp":"2025-02-01T00:00:00.000Z"}\n')
        self.assertEqual(self.prompt(transcript_path=str(transcript)), '')
        self.write('rules/a.md', 'keep\nnew line\n')
        self.assertIn('- since then\n+ new line', self.prompt(transcript_path=str(transcript)))


class Codex(Case):
    def test_codex_also_holds_its_entry_file_and_a_compaction_does_not_reload_it(self):
        rollout = str(self.tmp / 'sessions/rollout-2026-one.jsonl')
        self.start(transcript_path=rollout)
        self.write('dotfiles/global-AGENTS.md', 'entry v2\n')
        self.write('rules/a.md', 'keep\nnew line\n')
        self.start(source='compact', transcript_path=rollout)
        text = self.prompt(transcript_path=rollout)
        self.assertIn('- entry\n+ entry v2', text)
        self.assertNotIn('new line', text)

    def test_a_codex_session_stays_codex_on_an_event_that_names_no_transcript(self):
        self.start(agent_host='codex')
        self.write('dotfiles/global-AGENTS.md', 'entry v2\n')
        self.assertIn('- entry\n+ entry v2', self.prompt())
        self.assertEqual(self.tool(agent_host='codex'), '')

    def test_claude_does_not_load_the_codex_entry_file(self):
        self.start()
        self.write('dotfiles/global-AGENTS.md', 'entry v2\n')
        self.assertEqual(self.prompt(), '')


class WhoIsBehind(Case):
    def test_live_agents_on_older_text_are_counted_and_dead_ones_are_not(self):
        with mock.patch.dict(os.environ, HC_TERMINAL_ID='t1'):
            self.start('one')
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()
        with mock.patch.dict(os.environ, CLAUDE_PID=str(dead.pid)):
            self.start('closed')
        self.assertEqual([(a['terminal'], a['behind']) for a in rr.behind()['agents']], [('t1', False)])
        self.write('rules/a.md', 'keep\nnew line\n')
        self.assertEqual([(a['terminal'], a['behind']) for a in rr.behind()['agents']], [('t1', True)])
        self.prompt()
        self.assertEqual([a['behind'] for a in rr.behind()['agents']], [False])

    def test_the_status_counts_idle_agents_apart_and_names_the_oldest(self):
        import machine_allocator as alloc
        data = {'machines': [{'name': 'home', 'local': True}, {'name': 'box', 'herdr': 'box-h'}, {'name': 'mute'}]}
        remote = {'version': 'other', 'agents': [{'terminal': 't9', 'role': '', 'behind': False, 'since': 5, 'seen': 0}]}
        with mock.patch.dict(os.environ, HC_TERMINAL_ID='t1'):
            self.start('one')
        with mock.patch.dict(os.environ, HC_TERMINAL_ID='t2', CLAUDE_PID=str(os.getppid())):
            self.start('two')
        self.write('rules/a.md', 'keep\nnew line\n')
        census = self.tmp / 'terminals.json'
        census.write_text(json.dumps({'terminals': [
            {'address': 't1', 'name': 'first', 'state': 'live', 'status': 'working'},
            {'address': 't2', 'name': 'second', 'state': 'live', 'status': 'done'},
            {'address': 'box-h/t9', 'name': 'far', 'state': 'live', 'status': 'working'}]}))
        with mock.patch.dict(os.environ, AGENT_ALLOCATOR_WORKERS_FIXTURE=str(census)):
            found = alloc.old_rules(data, {'box': {'rules': remote}})
        self.assertEqual(found['home'], {'running': 1, 'idle': 1, 'oldest': 'first', 'checkout_differs': False})
        self.assertEqual(found['box'], {'running': 1, 'idle': 0, 'oldest': 'far', 'checkout_differs': True})
        self.assertIsNone(found['mute'])
        self.assertEqual(alloc.old_rules_text(found['home']), 'old-rules=1 (oldest first) +1 idle')
        self.assertEqual(alloc.old_rules_text(None), 'old-rules=unknown')


class Hooks(Case):
    """The wiring: the real hook programs, on this fixture config."""
    def hook(self, program, payload, *argv):
        env = dict(os.environ, AGENT_HOME=str(self.tmp / 'home'), AGENT_QUOTA_NO_SCHEDULER='1',
                   QUOTA_CODEX_SESSIONS=str(self.tmp / 'codex'), QUOTA_CLAUDE_PROJECTS=str(self.tmp / 'projects'),
                   AGENT_SUBSCRIPTIONS_FILE=str(self.tmp / 'subscriptions.json'), HOME=str(self.tmp / 'home'))
        payload = dict({'session_id': 'one', 'cwd': str(self.tmp)}, **payload)
        out = subprocess.run([sys.executable, str(HERE / program), *argv], input=json.dumps(payload), env=env,
                             capture_output=True, text=True, timeout=60, cwd=str(self.tmp))
        self.assertEqual(out.returncode, 0, out.stderr[-300:])
        return json.loads(out.stdout)['hookSpecificOutput']['additionalContext'] if out.stdout.strip() else ''

    def test_the_session_start_and_tool_hook_registers_then_delivers_once(self):
        self.hook('quota_resume.py', {'hook_event_name': 'SessionStart', 'source': 'startup'}, 'hook')
        self.write('rules/a.md', 'keep\nnew line\n')
        post = {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash'}
        self.assertIn('+ new line', self.hook('quota_resume.py', post, 'hook'))
        self.assertNotIn('+ new line', self.hook('quota_resume.py', post, 'hook'))

    def test_the_prompt_hook_puts_it_first_and_once(self):
        self.start()
        self.write('rules/a.md', 'keep\nnew line\n')
        said = {'hook_event_name': 'UserPromptSubmit', 'prompt': 'hello'}
        text = self.hook('prompt_hook.py', said, 'dispatch')
        self.assertTrue(text.startswith('CONFIG CHANGED'), text[:200])
        self.assertIn('+ new line', text)
        self.assertNotIn('CONFIG CHANGED', self.hook('prompt_hook.py', said, 'dispatch'))

    def test_the_codex_tool_adapter_delivers_it(self):
        import agent_runtime
        rollout = str(self.tmp / 'sessions/rollout-2026-one.jsonl')
        self.start(transcript_path=rollout)
        self.write('rules/a.md', 'keep\nnew line\n')
        payload = {'hook_event_name': 'PostToolUse', 'session_id': 'one', 'tool_name': 'exec_command',
                   'tool_input': {'cmd': 'true'}, 'cwd': str(self.tmp), 'transcript_path': rollout}
        with mock.patch.object(agent_runtime, 'project', return_value=(None, {}, 'personal')), \
                mock.patch.object(agent_runtime, 'subscription_home', return_value=self.tmp / 'codex-home'), \
                mock.patch.object(agent_runtime, 'read_json', return_value={}), \
                mock.patch.dict(os.environ, CODEX_HOME=str(self.tmp / 'codex-home')):
            os.environ.pop('AGENT_CODEX_BOUNDARY', None)
            os.environ.pop('AGENT_CODEX_MANIFEST', None)
            output, code = agent_runtime.hook('PostToolUse', payload)
        self.assertEqual(code, 0)
        self.assertIn('+ new line', output['hookSpecificOutput']['additionalContext'])


if __name__ == '__main__':
    unittest.main()
