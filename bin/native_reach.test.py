#!/usr/bin/env python3
"""Tests for native_reach.py: which change needs the iPhone simulator, on a throwaway repository and invented files."""
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('native_reach', HERE / 'native_reach.py')
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


class Reach(unittest.TestCase):
    def parts(self, changes, **kw):
        return sorted({part for part, _ in native.reach(changes, **kw)})

    def test_a_web_page_the_app_shows_needs_no_simulator(self):
        self.assertEqual(self.parts({'web/app/plans/page.tsx': ['<Button onClick={buy}>Buy</Button>'], 'server/plans.ts': ['return plans'],
                                     'db/20260101_plans.sql': ['alter table plans add x int']}), [])

    def test_each_part_only_the_phone_shows_is_named(self):
        for part, name, line in (
                ("the app's own code or settings", 'ios/App/Main.swift', ''), ("the app's own code or settings", 'App/App.entitlements', ''),
                ('the bridge between page and app', 'web/bridge.ts', 'window.webkit.messageHandlers.pay.postMessage(x)'),
                ('keyboard and safe area', 'web/chat.css', 'padding-bottom: env(safe-area-inset-bottom);'),
                ('scroll and back gesture', 'web/sheet.css', 'overscroll-behavior: contain;'),
                ("Apple's purchase and pay sheet", 'web/pay.tsx', 'const s = new ApplePaySession(3, r)'),
                ('push, widget, deep link, camera and share', 'web/share.tsx', 'await navigator.share({ url })'),
                ('video and sound', 'web/intro.tsx', '<video src={clip} playsInline />')):
            self.assertEqual(self.parts({name: [line]}), [part], name)

    def test_tests_and_notes_reach_nothing(self):
        self.assertEqual(self.parts({'web/pay.test.tsx': ['ApplePaySession'], 'web/e2e/intro.ts': ['<video>'], 'server/pay_test.ts': ['applePay'],
                                     'ios/README.md': ['x'], 'docs/video.mdx': ['<video>'], 'android/.gitignore': ['build']}), [])

    def test_a_project_without_an_app_never_reaches(self):
        self.assertEqual(self.parts({'web/intro.tsx': ['<video>']}, has_app=False), [])


class Answer(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.root = Path(box.name)
        self.git('init', '-q', '-b', 'main')
        self.write('ios/App.swift', 'app\n')
        self.write('web/page.tsx', '<video/>\n<p>old</p>\n')
        self.commit()
        self.git('checkout', '-q', '-b', 'work')

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.root), '-c', 'user.name=t', '-c', 'user.email=t@example.com', *args], check=True, capture_output=True)

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'x')

    def test_only_the_changed_lines_count_not_what_the_file_already_had(self):
        self.write('web/page.tsx', '<video/>\n<p>new</p>\n')
        self.commit()
        self.assertTrue(native.answer(self.root, 'main').startswith('native: not reached, '))
        self.write('web/page.tsx', '<p>new</p>\n')  # the video is taken out, uncommitted
        self.assertEqual(native.answer(self.root, 'main'), 'native: reached, video and sound: web/page.tsx')

    def test_a_new_file_that_git_does_not_track_yet_counts(self):
        self.write('web/new.tsx', 'visualViewport.height')
        self.assertIn('keyboard and safe area: web/new.tsx', native.answer(self.root, 'main'))

    def test_an_unreadable_change_is_no_answer(self):
        run = subprocess.run([sys.executable, str(HERE / 'native_reach.py'), '--root', str(self.root), '--base', 'nothing-here'], capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stdout), (2, ''))
        self.assertIn('native: unknown', run.stderr)


if __name__ == '__main__':
    unittest.main()
