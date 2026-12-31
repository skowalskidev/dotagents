#!/usr/bin/env python3
"""A landed config change reaches a running session once, as its changed lines (bin/rules_reread.py)."""
import json
import os
import re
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
       'CLAUDE_CONFIG_DIR', 'HC_TERMINAL_ID', 'CODEX_THREAD_ID', 'AGENT_WORKER_LAUNCH_ID',
       'AGENT_WORKER_START_TEXT')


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
    def test_headless_runs_and_judges_get_nothing_and_leave_no_record(self):
        self.start()
        self.write('rules/a.md', 'keep\nnew line\n')
        with mock.patch.dict(os.environ, CLAUDE_CODE_ENTRYPOINT='sdk-cli'):
            self.assertEqual(self.tool('headless'), '')
        with mock.patch.dict(os.environ, AGENT_ROLE='judge'):
            self.assertEqual(self.tool('judge'), '')
        self.assertEqual(len(list((self.tmp / 'state/rules').glob('*.json'))), 1)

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


class Helpers(Case):
    """Measured 25 Dec 2026: a subagent gets the text its parent's process loaded, also when it starts later."""
    def test_a_running_and_a_later_helper_each_hear_the_change_once_and_their_parent_still_does(self):
        self.start()
        self.assertEqual(self.tool(agent_id='sub1', agent_type='general-purpose'), '')
        self.write('rules/a.md', 'keep\nnew line\n')
        self.assertIn('- old line\n+ new line', self.tool(agent_id='sub1', agent_type='general-purpose'))
        self.assertEqual(self.tool(agent_id='sub1', agent_type='general-purpose'), '')
        self.assertIn('+ new line', self.tool())
        self.assertIn('- old line\n+ new line', self.tool(agent_id='later', agent_type='general-purpose'),
                      'a helper started after its parent heard it still gets the text of the parent process')
        self.assertEqual(len(rr.behind()['agents']), 1, 'a helper is no session of its own')

    def test_after_a_compaction_a_new_helper_starts_on_the_new_text(self):
        self.start()
        self.write('rules/a.md', 'keep\nnew line\n')
        self.start(source='compact')
        self.assertEqual(self.tool(agent_id='sub1', agent_type='general-purpose'), '')

    def test_a_built_in_reader_that_loads_no_rules_and_a_role_page_change_say_nothing(self):
        self.start()
        self.write(rr.PAGE % 'work-page', 'work v2\n')
        self.assertEqual(self.tool(agent_id='sub1', agent_type='general-purpose'), '')
        self.write('rules/a.md', 'keep\nnew line\n')
        self.assertEqual(self.tool(agent_id='look', agent_type='Explore'), '')


class WhatNeedsARestart(Case):
    SETTINGS = {'model': 'opus', 'outputStyle': 'tldr', 'hooks': {'Stop': [{'hooks': [{'command': 'a'}]}]}}

    def setUp(self):
        super().setUp()
        self.home, self.versions = self.tmp / 'login', self.tmp / 'home/.local/share/claude/versions'
        (self.home / 'sessions').mkdir(parents=True)
        (self.tmp / 'home/.local/bin').mkdir(parents=True)
        os.environ.update(HOME=str(self.tmp / 'home'), CLAUDE_CONFIG_DIR=str(self.home))
        self.settings()
        self.mcp({'one': {'command': 'a'}})
        self.install('2.1.358')
        self.runs('2.1.358')

    def settings(self, **change):
        self.write('settings.json', json.dumps(dict(self.SETTINGS, **change)))

    def mcp(self, servers):
        (self.home / '.claude.json').write_text(json.dumps({'mcpServers': servers, 'numStartups': os.urandom(4).hex()}))

    def install(self, version):
        self.versions.mkdir(parents=True, exist_ok=True)
        (self.versions / version).write_text('')
        link = self.tmp / 'home/.local/bin/claude'
        link.unlink(missing_ok=True)
        link.symlink_to(self.versions / version)

    def runs(self, version):
        (self.home / 'sessions' / ('%d.json' % os.getpid())).write_text(json.dumps({'version': version}))

    def needed(self):
        rows = rr.behind()['agents']
        self.assertEqual(len(rows), 1)
        return rows[0]['needs'], rows[0]['unknown']

    def test_nothing_changed_and_a_rules_change_need_none(self):
        self.start()
        self.assertEqual(self.needed(), ([], []))
        self.write('rules/a.md', 'keep\nnew line\n')
        self.mcp({'one': {'command': 'a'}})  # Claude Code rewrites this file all day; its servers are the same
        self.settings(permissions={'allow': ['x']}, hooks={'Stop': []})
        self.assertEqual(self.needed(), ([], []))

    def test_each_part_read_only_at_the_start_needs_one_until_the_next_start(self):
        for change, part in ((lambda: self.settings(model='fable'), 'model and effort'),
                             (lambda: self.settings(outputStyle='other'), 'output style choice'),
                             (lambda: self.mcp({'one': {'command': 'b'}}), 'MCP servers'),
                             (lambda: self.write('skills/x/.claude-plugin/plugin.json', '{"version": "2"}'), 'plugins'),
                             (lambda: self.install('2.1.359'), 'Claude Code version')):
            with self.subTest(part):
                self.settings()
                self.start()
                self.assertEqual(self.needed()[0], [])
                want = rr.behind()['agents'][0]['want']
                change()
                self.assertEqual(self.needed(), ([part], []))
                self.assertNotEqual(rr.behind()['agents'][0]['want'], want)
                self.start(source='compact')
                self.assertEqual(self.needed()[0], [part], 'a compaction keeps the process')
                self.runs('2.1.359' if 'version' in part else '2.1.358')
                self.start(source='resume')
                self.assertEqual(self.needed(), ([], []))

    def test_two_changes_and_a_revert_are_compared_by_content(self):
        self.start()
        self.settings(model='fable')
        self.settings(model='sonnet')
        self.assertEqual(self.needed()[0], ['model and effort'])
        self.settings()
        self.assertEqual(self.needed()[0], [])

    def test_a_worker_keeps_its_tier_and_a_rolled_back_version_restarts_nobody(self):
        with mock.patch.dict(os.environ, AGENT_DELEGATED_WORKER='1'):
            self.start()
        self.settings(model='fable', effortLevel='max')
        self.install('2.1.357')
        self.assertEqual(self.needed()[0], [])

    def test_a_new_session_in_the_same_process_keeps_what_the_process_started_with(self):
        self.start('one')
        self.settings(model='fable')
        self.start('two', source='clear')
        self.assertEqual([a['needs'] for a in rr.behind()['agents']], [['model and effort']])

    def test_a_compaction_with_no_record_of_the_start_claims_nothing(self):
        self.start(source='compact')  # the process is older than the record: today's parts are not what it holds
        self.assertIn('MCP servers', self.needed()[1])

    def test_a_session_older_than_this_record_is_worked_out_from_history_else_unknown(self):
        git = RunningBeforeTheCode.git
        git(self, 'init', '-q')
        git(self, 'add', '-A')
        git(self, 'commit', '-qm', 'before')
        self.start()
        path = rr.record_path('one')
        record = rr.load(path)
        for key in ('start', 'loaded', 'cwd', 'home', 'worker'):
            record.pop(key)
        rr.save(path, record)
        self.assertEqual(self.needed()[0], [], 'no record of its start: nothing is claimed')
        self.assertIn('MCP servers', self.needed()[1])
        with mock.patch.object(rr, 'process_started', return_value=1770000000):  # between the commit and the change
            self.settings(model='fable')
            git(self, 'commit', '-qam', 'after', date='2026-03-01T00:00:00+00:00')
            self.tool()
            self.tool()
        needs, unknown = self.needed()
        self.assertEqual(needs, ['model and effort'])
        self.assertEqual(unknown, ['MCP servers', 'plugins'], 'what history cannot tell is unknown, not a restart')

    def test_codex_needs_one_for_its_hook_events_servers_base_config_and_build(self):
        import agent_runtime
        self.write('dotfiles/codex/config.toml', 'model = "a"\n')
        servers, build = ['mcp_servers.a={}'], ['/x/codex', '1.0']
        with mock.patch.object(agent_runtime, 'overrides', side_effect=lambda cwd: (['-c', *servers], None)), \
                mock.patch.object(rr, 'codex_build', side_effect=lambda: list(build)):
            for change, part in ((lambda: self.settings(hooks={'Stop': [], 'PreCompact': []}), 'hook events'),
                                 (lambda: servers.append('mcp_servers.b={}'), 'MCP servers'),
                                 (lambda: self.write('dotfiles/codex/config.toml', 'model = "b"\n'), "Codex's base config"),
                                 (lambda: build.append('2.0'), 'Codex version')):
                with self.subTest(part):
                    self.start(agent_host='codex')
                    self.settings(**dict(json.loads((self.root / 'settings.json').read_text()), statusLine={'a': os.urandom(2).hex()}))
                    self.assertEqual(self.needed(), ([], []))
                    change()
                    self.assertEqual(self.needed(), ([part], []))

    def test_what_a_landing_means(self):
        def means(files, before=None, after=None):
            found = rr.effect(files, before, after)
            return found['claude'], found['codex'], found['unknown']
        old = self.SETTINGS
        self.assertEqual(means(['rules/a.md', 'CLAUDE.md']), ('lines', 'lines', []))
        self.assertEqual(means(['bin/x.py', 'hooks/y.sh', 'references/z.md', 'README.md', 'dotfiles/Brewfile']), ('nothing', 'nothing', []))
        self.assertEqual(means([rr.PAGE % 'work-page']), ('lines', 'lines', []))
        self.assertEqual(means([rr.PAGE % 'any-other']), ('nothing', 'nothing', []))
        self.assertEqual(means(['dotfiles/codex/config.toml', 'rules/a.md']), ('lines', 'restart', []))
        self.assertEqual(means(['settings.json'], old, dict(old, hooks={'Stop': []})), ('nothing', 'nothing', []),
                         'both hosts read a matcher and a command at the next event')
        self.assertEqual(means(['settings.json'], old, dict(old, hooks={'Stop': [], 'PreCompact': []})), ('nothing', 'restart', []))
        self.assertEqual(means(['settings.json'], old, dict(old, enabledMcpjsonServers=['a'])), ('restart', 'restart', []))
        self.assertEqual(means(['settings.json'], old, dict(old, model='fable')), ('restart', 'nothing', []))
        self.assertEqual(means(['settings.json', 'new-kind/a.bin'], old, dict(old, brandNew=1)),
                         ('nothing', 'nothing', ['settings.json brandNew', 'new-kind/a.bin']))

    def test_the_table_knows_every_file_and_setting_this_repository_has(self):
        repo = HERE.parent
        listed = subprocess.run(['git', '-C', str(repo), 'ls-files'], capture_output=True, text=True)
        files = listed.stdout.split('\n')[:-1]
        self.assertGreater(len(files), 100)
        os.environ['AGENT_RULES_ROOT'] = str(repo)
        self.assertEqual(rr.effect(files, {}, json.loads((repo / 'settings.json').read_text()))['unknown'], [])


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
        self.assertEqual(found['home'], {'running': 1, 'idle': 1, 'oldest': 'first', 'checkout_differs': False, 'restart': []})
        self.assertEqual(found['box'], {'running': 1, 'idle': 0, 'oldest': 'far', 'checkout_differs': True, 'restart': []})
        self.assertIsNone(found['mute'])
        self.assertEqual(alloc.old_rules_text(found['home']), 'old-rules=1 (oldest first) +1 idle needs-restart=0')
        self.assertEqual(alloc.old_rules_text(None), 'old-rules=unknown needs-restart=unknown')

    def test_the_status_names_who_needs_a_restart_and_why_it_waits(self):
        import machine_allocator as alloc
        import session_rotate
        data = {'machines': [{'name': 'home', 'local': True}, {'name': 'box', 'herdr': 'box-h'}]}
        far = {'terminal': 't9', 'role': '', 'behind': False, 'since': 5, 'seen': 0, 'needs': ['MCP servers']}
        gone = dict(far, terminal='t8')
        with mock.patch.dict(os.environ, HC_TERMINAL_ID='t1'):
            self.start('one')
        census = self.tmp / 'terminals.json'
        census.write_text(json.dumps({'terminals': [
            {'address': 't1', 'name': 'first', 'state': 'live', 'status': 'working'},
            {'address': 'box-h/t8', 'name': 'closed', 'state': 'exited', 'status': 'done'},
            {'address': 'box-h/t9', 'name': 'far', 'state': 'live', 'status': 'done'}]}))
        remote = {'version': rr.version(), 'agents': [far, gone]}
        with mock.patch.dict(os.environ, AGENT_ALLOCATOR_WORKERS_FIXTURE=str(census)), \
                mock.patch.object(session_rotate, 'waiting', return_value={'box-h/t9': 'text in its prompt box'}):
            found = alloc.old_rules(data, {'box': {'rules': remote}})
        self.assertEqual(found['box']['restart'], ['far: text in its prompt box'])
        self.assertEqual(alloc.old_rules_text(found['box']), 'old-rules=0 needs-restart=1 (far: text in its prompt box)')
        self.assertTrue(alloc.old_rules_text(found['home']).endswith('needs-restart=0'))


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
        return json.loads(out.stdout.strip('\0\n'))['hookSpecificOutput']['additionalContext'] if out.stdout.strip('\0\n') else ''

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
        reading = self.tmp / 'home/state/quota/codex-reading.json'   # a Codex chat looks at its meter at each call
        reading.parent.mkdir(parents=True)
        reading.write_text(json.dumps({'read_at': time.time(), 'windows': {'primary': {'pct': 10, 'resets_at': time.time() + 3600}}}))
        payload = {'hook_event_name': 'PostToolUse', 'session_id': 'one', 'tool_name': 'exec_command',
                   'tool_input': {'cmd': 'true'}, 'cwd': str(self.tmp), 'transcript_path': rollout}
        with mock.patch.object(agent_runtime, 'project', return_value=(None, {}, 'personal')), \
                mock.patch.object(agent_runtime, 'subscription_home', return_value=self.tmp / 'codex-home'), \
                mock.patch.object(agent_runtime, 'read_json', return_value={}), \
                mock.patch.dict(os.environ, CODEX_HOME=str(self.tmp / 'codex-home'), AGENT_HOME=str(self.tmp / 'home')):
            os.environ.pop('AGENT_CODEX_BOUNDARY', None)
            os.environ.pop('AGENT_CODEX_MANIFEST', None)
            output, code = agent_runtime.hook('PostToolUse', payload)
        self.assertEqual(code, 0)
        self.assertIn('+ new line', output['hookSpecificOutput']['additionalContext'])


class ShortStart(Case):
    """A worker that started with worker-pages/start hears about its own pages, and gets a step's page at that step."""
    def setUp(self):
        super().setUp()
        os.environ.update(AGENT_DELEGATED_WORKER='1', AGENT_WORKER_START_TEXT='short')
        self.write(rr.START_PAGE, 'start v1\n')
        for step in ('plan', 'build', 'code', 'ui', 'copy', 'service', 'test', 'review', 'merge', 'after-merge', 'end'):
            self.write(rr.STEP_PAGE % step, step + ' rule v1\n')
        self.start()

    def call(self, tool, sid='one', **given):
        return self.send('PostToolUse', sid, tool_name=tool, tool_input=given)

    def test_a_full_rule_page_it_never_loaded_is_not_news_and_its_start_page_is(self):
        self.write('rules/a.md', 'keep\nnew line\n')
        self.assertEqual(self.prompt(), '')
        self.write(rr.START_PAGE, 'start v2\n')
        self.assertIn('- start v1\n+ start v2', self.prompt())
        self.assertEqual([a['behind'] for a in rr.behind()['agents']], [False])
        self.write(rr.PAGE % 'work-page', 'work v2\n')
        self.assertEqual([a['behind'] for a in rr.behind()['agents']], [True])

    def test_each_step_brings_its_page_once(self):
        for tool, given, step in (
                ('Edit', {'file_path': '/x/a.py'}, 'build'), ('Bash', {'command': 'cd x && npx jest a'}, 'test'),
                ('Bash', {'command': 'gh pr create --draft'}, 'review'), ('Skill', {'skill': 'sk:ship-check-merge-readiness'}, 'merge'),
                ('Bash', {'command': 'gh pr merge 5'}, 'after-merge'), ('Skill', {'skill': 'sk:plan-research'}, 'plan'),
                ('Write', {'file_path': '/h/worker-reports/a.md'}, 'end')):
            text = self.call(tool, **given)
            self.assertIn(step + ' rule v1', text, (tool, given))
            self.assertIn('worker-pages/%s.md' % step, text)
            self.assertEqual(self.call(tool, **given), '')
        self.assertEqual(self.call('Bash', command='ls'), '')

    def pages(self, tool, given, sid):
        self.start(sid)
        return re.findall(r'worker-pages/([a-z-]+)\.md\)', self.call(tool, sid, **given))

    def test_each_kind_of_work_brings_its_own_page(self):
        for n, (tool, given, want) in enumerate((
                ('Edit', {'file_path': '/x/a.py', 'new_string': 'x = 1'}, ['build', 'code']),
                ('Edit', {'file_path': '/x/a.py', 'new_string': 'raise Bad("Your card was not charged")'}, ['build', 'code', 'copy']),
                ('Write', {'file_path': '/x/Page.tsx', 'content': '<b/>'}, ['build', 'code', 'ui', 'copy']),
                ('Edit', {'file_path': '/x/home.dart', 'new_string': 'x'}, ['build', 'code', 'ui', 'copy']),
                ('Write', {'file_path': '/x/README.md', 'content': 'x'}, ['build', 'copy']),
                ('Edit', {'file_path': '/x/locales/en.json', 'new_string': 'x'}, ['build', 'copy']),
                ('NotebookEdit', {'notebook_path': '/x/a.ipynb', 'new_source': 'x'}, ['build', 'code']),
                ('Bash', {'command': 'cat > a.css <<E\nE'}, ['build', 'code', 'ui', 'copy']),
                ('Bash', {'command': "sed -i '' s/a/b/ notes.md"}, ['build', 'code', 'copy']),
                ('Bash', {'command': 'git commit -F m'}, ['build', 'code', 'copy']),
                ('Bash', {'command': 'gh pr comment 5 -F m'}, ['copy', 'service']),
                ('Bash', {'command': 'firebase login:list'}, ['service']),
                ('Bash', {'command': 'curl -s https://api.example.test/v1'}, ['service']),
                ('Bash', {'command': 'curl -s http://localhost:3000/'}, []),
                ('mcp__db__query', {'sql': 'select 1'}, ['service']),
                ('mcp__chat__send_message', {'text': 'x'}, ['copy', 'service']),
                ('Write', {'file_path': '/h/worker-reports/a.md', 'content': 'x'}, ['end']),
                ('Read', {'file_path': '/x/Page.tsx'}, []))):
            self.assertEqual(self.pages(tool, given, 'k%d' % n), want, (tool, given))

    def test_pages_that_do_not_fit_are_named_at_once_and_come_whole_with_the_next_calls(self):
        for step in ('build', 'code', 'ui', 'copy'):
            self.write(rr.STEP_PAGE % step, (step + ' rule\n') * 500)
        first = self.call('Write', file_path='/x/Page.tsx', content='x')
        self.assertEqual([first.count(step + ' rule') for step in ('build', 'code', 'ui', 'copy')], [500, 0, 0, 0])
        for step in ('code', 'ui', 'copy'):
            self.assertIn(str(self.root / ('worker-pages/%s.md' % step)), first.split('MORE STEP PAGES')[1])
        self.start(source='resume')
        later = [self.call('Read', file_path='/x/a')]
        later.append(self.call('Read', file_path=str(self.root / 'worker-pages/copy.md')))  # the worker opens one itself
        later += [self.call('Bash', command='ls') for _ in range(2)]
        whole = ''.join(later)
        self.assertEqual([whole.count(step + ' rule') for step in ('build', 'code', 'ui', 'copy')], [0, 500, 500, 0])
        self.assertNotIn('MORE STEP PAGES', whole)
        self.assertTrue(all(len(text.encode()) < 9500 for text in [first, *later]))

    def test_a_command_that_begins_two_steps_brings_both_pages_within_the_room(self):
        self.write(rr.STEP_PAGE % 'build', 'build rule\n' * 500)
        self.write(rr.STEP_PAGE % 'test', 'test rule\n' * 500)
        text = self.call('Bash', command='cat > a.py <<E\nE\npytest a')
        self.assertEqual((text.count('build rule'), text.count('test rule')), (500, 0))
        self.assertIn('worker-pages/test.md', text)
        self.assertLess(len(text.encode()), rr.STEP_LIMIT + 1000)
        self.assertEqual(self.call('Bash', command='ls').count('test rule'), 500)

    def test_an_edit_made_in_the_shell_is_an_edit(self):
        for n, command in enumerate(("cat > a.py <<'E'\nx\nE", 'echo x >> "$D/a.txt"', "sed -i '' s/a/b/ a.py", 'git commit -qF m', 'x | tee a.py')):
            self.start(str(n))
            self.assertIn('build rule', self.call('Bash', str(n), command=command), command)
        for command in ('ls 2>/dev/null', 'python3 a.py 2>&1 | head', 'grep "a -> b" x', 'cat a > /dev/null', 'git log --format=%h..HEAD', 'x > /tmp/out'):
            self.assertEqual(self.call('Bash', command=command), '', command)

    def test_a_page_the_agent_opened_itself_is_not_sent_and_its_change_is(self):
        self.assertEqual(self.call('Bash', command='cat ~/.agents/worker-pages/build.md ~/.agents/worker-pages/code.md'), '')
        self.assertEqual(self.call('Edit', file_path='/x/a.py'), '')
        self.assertEqual(self.call('Read', file_path=str(self.root / 'worker-pages/service.md')), '')
        self.assertEqual(self.call('Read', file_path=str(self.root / 'worker-pages/copy.md')), '')
        self.assertEqual(self.call('Bash', command='ls x && cat ~/.agents/worker-pages/test.md worker-pages/review.md'), '')
        self.assertEqual(self.call('Bash', command='gh pr create'), '')
        self.call('Bash', command='cat worker-pages/merge.md | wc -c')
        self.assertIn('merge rule', self.call('Bash', command='gh pr ready 5'))
        self.assertEqual(self.call('Bash', command='pytest a'), '')
        self.write(rr.STEP_PAGE % 'build', 'build rule v2\n')
        self.assertIn('- build rule v1\n+ build rule v2', self.call('Bash', command='ls'))

    def test_a_long_page_is_named_and_a_compaction_brings_the_pages_again(self):
        self.write(rr.STEP_PAGE % 'build', 'long rule\n' * 2000)
        text = self.call('Edit', file_path='/x/a.py')
        self.assertIn(str(self.root / 'worker-pages/build.md'), text)
        self.assertIn('Read that whole file now', text)
        self.assertLess(len(text), 400)
        self.assertIn('test rule', self.call('Bash', command='pytest a'))
        self.start(source='resume')
        self.assertEqual(self.call('Bash', command='pytest a'), '')
        self.start(source='compact')
        self.assertIn('test rule', self.call('Bash', command='pytest a'))

    def test_a_worker_with_every_rule_gets_no_step_page(self):
        os.environ['AGENT_WORKER_START_TEXT'] = 'full'
        self.start('two')
        self.assertEqual(self.call('Edit', 'two', file_path='/x/a.py'), '')
        self.write('rules/a.md', 'keep\nnew line\n')
        self.assertIn('+ new line', self.prompt('two'))


if __name__ == '__main__':
    unittest.main()
