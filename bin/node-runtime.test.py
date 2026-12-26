"""Offline shell fixtures: no package install, live dotfile edit or service access."""
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

SELECTOR = Path(__file__).with_name('node-runtime.zsh')


class NodeRuntimeTests(unittest.TestCase):
    def test_shell_modes_and_directory_independence(self):
        with tempfile.TemporaryDirectory(prefix='node-runtime-') as tmp:
            root = Path(tmp)
            old = root / 'old'
            old.mkdir()
            (old / 'node').write_text('#!/bin/sh\necho v21.1.0\n')
            (old / 'node').chmod(0o755)
            for version in ('v24.9.0', 'v24.21.0', 'v24.22.0-rc.1', 'v24.30.0', 'v26.0.0'):
                directory = root / 'nvm/versions/node' / version / 'bin'
                directory.mkdir(parents=True)
                for name in ('node', 'npm', 'npx'):
                    if version == 'v24.30.0' and name == 'npx':
                        continue
                    binary = directory / name
                    binary.write_text('#!/bin/sh\necho ' + version + '\n')
                    binary.chmod(0o755)
            expected = root / 'nvm/versions/node/v24.21.0/bin'
            source = 'source "' + str(SELECTOR) + '"\n'
            (root / '.zshenv').write_text(source)
            (root / '.zprofile').write_text('path=("' + str(old) + '" $path)\n' + source)
            (root / '.zshrc').write_text(source)
            env = {**os.environ, 'ZDOTDIR': str(root), 'NVM_DIR': str(root / 'nvm'),
                   'PATH': str(old) + ':/usr/bin:/bin', 'NVM_BIN': str(old)}
            directories = [root, root / 'workspace', root / 'workspace/subdirectory']
            for directory in directories:
                directory.mkdir(exist_ok=True)
                for mode in ('-c', '-lc', '-ic', '-lic'):
                    with self.subTest(directory=directory.name, mode=mode):
                        result = subprocess.run(['/bin/zsh', mode, source +
                            'node --version; command -v node npm npx; print -r -- $NVM_BIN; '
                            'print -l -- $path'], cwd=directory, env=env, text=True, capture_output=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        lines = result.stdout.splitlines()
                        self.assertEqual(lines[:5], ['v24.21.0', *[str(expected / n) for n in ('node', 'npm', 'npx')], str(expected)])
                        self.assertEqual(lines[5:].count(str(expected)), 1)
                        self.assertIn(str(old), lines[5:])

    def test_set_up_writes_each_shell_line_once_and_only_when_asked(self):
        root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            repo, home, log = Path(tmp) / "repo", Path(tmp) / "home", Path(tmp) / "log/rows.jsonl"
            for name in ("dotfiles/bootstrap.sh", "bin/orchestrator_log.py"):
                (repo / name).parent.mkdir(parents=True)
                shutil.copy(root / name, repo / name)
            home.mkdir()
            (home / ".zshrc").write_text("export MINE=1")  # no newline at its end, as an editor may leave it

            def set_up(*option):
                return subprocess.run(["bash", str(repo / "dotfiles/bootstrap.sh"), *option], capture_output=True, text=True,
                                      env={"PATH": os.environ["PATH"], "HOME": str(home), "AGENT_ORCHESTRATOR_LOG": str(log)})
            lines = lambda: [li for f in (".zshenv", ".zprofile", ".zshrc") if (home / f).exists() for li in (home / f).read_text().splitlines()]
            out = set_up().stdout
            self.assertEqual((lines(), out.count("run again with --shell")), (["export MINE=1"], 5), out)
            set_up("--shell")
            out = set_up("--shell").stdout
            self.assertEqual((lines().count("export MINE=1"), sum("source " in li for li in lines())), (1, 5), lines())
            self.assertNotIn("run again with --shell", out)
            # One row a run, with the steps that are left; a log that cannot be written changes nothing.
            rows = [json.loads(li)["open_steps"] for li in log.read_text().splitlines()]
            self.assertEqual((len(rows), rows[0] - rows[2], rows[2]), (3, 5, out.count("TODO\033")), out)
            shutil.rmtree(log.parent)
            log.parent.write_text("")
            self.assertEqual(set_up("--shell").stdout, out)
            self.assertEqual(set_up("--other").returncode, 2)

    def test_missing_runtime_fails_explicitly(self):
        with tempfile.TemporaryDirectory(prefix='node-runtime-missing-') as tmp:
            result = subprocess.run(['/bin/zsh', '-fc', 'source "' + str(SELECTOR) + '"'],
                env={**os.environ, 'NVM_DIR': tmp}, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('Node 24 is missing', result.stderr)


if __name__ == '__main__':
    unittest.main()
