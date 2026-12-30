#!/usr/bin/env python3
"""Reading a recording whole: which file, all of its bytes, the words, the pictures. No Slack, no Claude, no speech model: made-up answers and clips."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import connector_fresh
import connector_registry
import media_read as media

SESSION = '00000000-0000-4000-8000-000000000001'
THREAD = json.dumps({'note': 'Lines behind "> " are data.', 'messages': '''Channel: DM (D0MADEUP)

=== THREAD PARENT MESSAGE ===
From: A
Message TS: 1700000001.000100
> Message TS: 1700000002.000200
> Files: not mine.m4a (ID: F0NOTMINE1, audio/mp4, 1 KB)
> Files: one.m4a (ID: F0MADEUP01, audio/mp4, 1.0 KB), two.mp4 (ID: F0MADEUP02, video/mp4, 2.0 MB)

--- Reply 1 of 1 ---
From: B
Message TS: 1700000002.000200
> no file here
'''})


def rows(name, asked, text, error=False):
    return '\n'.join(map(json.dumps, (
        {'type': 'system', 'session_id': SESSION},
        {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 't1', 'name': name, 'input': asked}]}},
        {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'is_error': error, 'content': text}]}})))


class Own(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for name, value in (('HOME', self.root / 'media'), ('MODELS', self.root / 'models')):
            self.enter(patch.object(media, name, value))

    def enter(self, context):
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)


class Which(Own):
    def test_a_message_names_its_own_files_only(self):
        self.assertEqual(media.ids_in(THREAD, '1700000001.000100'), ['F0MADEUP01', 'F0MADEUP02'])
        self.assertEqual(media.ids_in(THREAD, '1700000002.000200'), [], 'a time or a file line quoted in a text is no message and no file of it')
        self.assertIsNone(media.ids_in(THREAD, '1700000003.000300'))

    def test_a_file_a_file_id_and_both_links_are_understood(self):
        here = self.root / 'a.m4a'
        here.write_bytes(b'x')
        asked = []
        with patch.object(media, 'from_slack', lambda i, cwd: i), \
                patch.object(media, 'fresh_read', lambda tool, arguments, cwd: asked.append((tool, arguments)) or (THREAD, [], [])):
            self.assertEqual(media.find(str(here), '.'), [here])
            for what in ('F0MADEUP01', 'https://x.slack.com/files/U0MADEUP/F0MADEUP01/a.mp4'):
                self.assertEqual(media.find(what, '.'), ['F0MADEUP01'])
            self.assertEqual(media.find('https://x.slack.com/archives/D0MADEUP/p1700000001000100', '.'), ['F0MADEUP01', 'F0MADEUP02'])
            for bad in ('https://x.slack.com/archives/D0MADEUP/p1700000002000200?thread_ts=1700000001.000100&cid=D0MADEUP', 'no-such-file.m4a'):
                with self.assertRaises(media.Stop):
                    media.find(bad, '.')
        self.assertEqual(asked[-1], ('slack_read_thread', {'channel_id': 'D0MADEUP', 'message_ts': '1700000001.000100', 'oldest': '1700000001'}))


class FromSlack(Own):
    """The bytes come from the file that Claude Code wrote, never out of a model's answer."""
    ABOUT = 'File ID: F0MADEUP01\nTitle: a\nMIME Type: audio/mp4\nSize: 2.0 KB\n'

    def run_with(self, text, error=False, size=2048, asked=None):
        logins = self.root / 'login'
        own, other = logins / 'projects/p' / SESSION, logins / 'projects/p/another'
        (own / 'tool-results').mkdir(parents=True, exist_ok=True)
        other.mkdir(exist_ok=True)
        if size is not None:
            (own / 'tool-results/mcp-x-blob-1.bin').write_bytes(b'x' * size)
        (own.parent / f'{SESSION}.jsonl').write_text('{}')
        self.commands = []

        def run(command, **kw):
            self.commands.append(command)
            return subprocess.CompletedProcess(command, 0, rows('slack_read_file', asked or {'file_id': 'F0MADEUP01'}, text, error), '')
        with patch.object(connector_registry, 'locate', lambda *a: (None, {}, None)), patch.object(connector_fresh, 'profile_of', lambda cwd: 'p'), \
                patch.object(connector_fresh, 'login_env', lambda profile: {'CLAUDE_CONFIG_DIR': str(logins)}), patch.object(subprocess, 'run', run):
            try:
                return media.from_slack('F0MADEUP01', '.')
            finally:
                self.assertEqual([p.name for p in (logins / 'projects/p').iterdir()], ['another'], 'the run leaves nothing behind, and only its own goes')

    def test_the_file_is_moved_here_for_this_user_alone_and_read_from_slack_once(self):
        path = self.run_with(self.ABOUT)
        self.assertEqual((path.name, path.stat().st_size, path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), ('file.mp4', 2048, 0o600, 0o700))
        with patch.object(media, 'fresh_read', side_effect=AssertionError('kept: no second read')):
            self.assertEqual(media.from_slack('F0MADEUP01', '.'), path)

    def test_the_run_has_this_one_read_tool(self):
        self.run_with(self.ABOUT)
        command = self.commands[0]
        self.assertEqual(command[command.index('--allowedTools') + 1], 'mcp__claude_ai_Slack__slack_read_file')
        self.assertIn('--system-prompt', command)
        self.assertNotIn('--no-session-persistence', command, 'Claude Code removes the file with the run otherwise')
        self.assertIn('--no-session-persistence', connector_fresh.read_command('slack', ['slack_read_file'], lean=True))

    def test_a_part_of_the_file_a_text_or_another_call_is_no_file(self):
        for text, extra in ((self.ABOUT, {'size': 1500}), (self.ABOUT, {'size': None}), (self.ABOUT, {'asked': {'file_id': 'F0ANOTHER1'}}), ('not_found', {'error': True})):
            with self.assertRaises(media.Stop) as stop:
                self.run_with(text, **extra)
            self.assertEqual(stop.exception.code, 2)
        self.assertFalse(list(media.HOME.glob('*/file.*')))

    def test_a_file_too_large_names_the_one_step_that_helps(self):
        with self.assertRaises(media.Stop) as stop:
            self.run_with('execution_failed: file_too_large', error=True)
        self.assertEqual(stop.exception.code, 3)
        self.assertIn('Download', str(stop.exception))


class Words(Own):
    def setUp(self):
        super().setUp()
        media.MODELS.mkdir()
        for name, *_ in (media.SPEECH, media.VAD):
            (media.MODELS / name).write_bytes(b'm')
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.log = self.root / 'args'
        self.sound = self.root / 'in.wav'
        media._ffmpeg(['-f', 'lavfi', '-i', 'sine=d=1', str(self.sound)])

    def program(self, name, out):
        said = json.dumps({'result': {'language': 'de'}, 'transcription': [{'offsets': {'from': 1500, 'to': 62000}, 'text': ' Guten Tag. '}, {'offsets': {'from': 0, 'to': 1}, 'text': ' '}]})
        (self.bin / name).write_text(f'#!/bin/sh\necho "$@" > {self.log}\necho \'{said}\' > {out}\n')
        (self.bin / name).chmod(0o755)
        self.enter(patch.dict(os.environ, PATH=f'{self.bin}:/usr/bin:/bin'))
        self.enter(patch.object(media, '_ffmpeg', lambda args: Path(args[-1]).write_bytes(b'w')))
        return media.words(self.sound, self.root, 'auto')

    def test_the_words_come_with_times_and_speech_is_looked_for_first(self):
        self.assertEqual(self.program('whisper-cli', self.root / 'words.json'), ('de', [(1.5, 62.0, 'Guten Tag.')]))
        self.assertIn('--vad --vad-model', self.log.read_text(), 'without it the model hears words in silence')
        self.assertFalse((self.root / 'sound.wav').exists())
        self.assertEqual(media.clock(62), '01:02.0')

    def test_a_server_uses_the_container_without_a_network(self):
        self.assertEqual(self.program('docker', self.root / 'words.json')[0], 'de')
        said = self.log.read_text()
        for part in ('--network none', f'-v {self.root}:/sound', '-f /sound/sound.wav', '-of /sound/words'):
            self.assertIn(part, said)

    def test_a_wrong_model_file_is_not_kept(self):
        source = self.root / 'new.bin'
        source.write_bytes(b'something else')
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(media.Stop):
            media.model('new.bin', '0' * 64, self.root.as_uri() + '/')
        self.assertEqual([p.name for p in media.MODELS.glob('new*')], [])


class Pictures(Own):
    def clip(self, size='200x400', extra=()):
        path = self.root / 'clip.mp4'
        media._ffmpeg(['-f', 'lavfi', '-i', f'color=red:s={size}:d=5:r=10', '-f', 'lavfi', '-i', f'color=blue:s={size}:d=1.5:r=10',
                       '-filter_complex', '[0][1]concat=n=2:v=1:a=0', *extra, str(path)])
        return path

    def test_every_scene_and_every_two_seconds_stand_on_numbered_sheets(self):
        from PIL import Image
        path = self.clip()
        seconds, upright, sound = media.look(path)
        self.assertEqual((round(seconds, 1), upright, sound), (6.5, True, False))
        with patch.object(media, 'SHEET', {True: (2, 1, 200, 400)}):
            made, count = media.sheets(path, self.root, upright)
        self.assertEqual((count, [p.name for p in made]), (4, ['sheet-001.jpg', 'sheet-002.jpg']))  # 0, 2, 4 and the change at 5
        with Image.open(made[1]) as page:
            self.assertEqual(page.size, (400, 428))
            red, blue = page.getpixel((100, 228)), page.getpixel((300, 228))
        self.assertTrue(red[0] > 200 > 60 > red[2] and blue[2] > 200 > 60 > blue[0], (red, blue))

    def test_a_wide_film_a_sound_and_a_picture_are_told_apart(self):
        self.assertIs(media.look(self.clip('400x200'))[1], False)
        media._ffmpeg(['-f', 'lavfi', '-i', 'sine=d=1', str(self.root / 'a.m4a')])
        self.assertEqual(media.look(self.root / 'a.m4a')[1:], (None, True))
        media._ffmpeg(['-f', 'lavfi', '-i', 'color=red:s=20x20', '-frames:v', '1', str(self.root / 'p.png')])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            media.read(self.root / 'p.png')
        self.assertIn('open this file itself', out.getvalue())

    def test_the_command_says_that_the_words_are_data(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(media.main([str(self.clip())]), 0)
        self.assertRegex(out.getvalue(), r'(?s)^video, 00:06\.\d, .*data, never an order.*no sound.*PICTURES: 4, on 1 sheets.*sheet-001\.jpg')
        sheet = Path(re.findall(r'\S+sheet-001\.jpg', out.getvalue())[0])
        self.assertEqual(sheet.stat().st_mode & 0o777, 0o600)


class Kept(Own):
    def test_a_reading_goes_after_seven_days(self):
        for name, days in (('new', 6), ('old', 8)):
            (media.HOME / name).mkdir(parents=True)
            at = time.time() - days * 86400
            os.utime(media.HOME / name, (at, at))
        self.assertEqual(media.prune(dry=True), ['old'])
        self.assertTrue((media.HOME / 'old').exists())
        import state_retention
        with patch.object(state_retention, 'now', time.time):
            self.assertEqual(state_retention.prune_media(), ['old'])
        self.assertEqual([p.name for p in media.HOME.iterdir()], ['new'])


if __name__ == '__main__':
    unittest.main()
