#!/usr/bin/env python3
"""Offline: the script runs in real bash with stand-in programs in a throwaway home; no machine is contacted and nothing is installed."""
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest import mock
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("machine_needs", HERE / "machine_needs.py")
needs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(needs)
import machine_allocator  # noqa: E402
import orchestrator_log  # noqa: E402

FAKES = {
    "docker": '[ "$1" = version ] && exit 0\n[ "$1" = image ] && { [ -e "$T/image" ]; exit; }\n[ ! -e "$T/no-pull" ] && touch "$T/image"',
    "dpkg": '[ -e "$T/apt-$2" ]',
    "sudo": '[ -e "$T/password" ] && exit 1\nshift; [ "$1" = true ] && exit 0\nfor p in "$@"; do case "$p" in lib*) touch "$T/apt-$p";; esac; done',
    "npm": '[ "$1" = root ] && { echo "$T/root"; exit; }\necho "$@" >> "$T/npm"\nlast="${@: -1}"\ncase "$last" in playwright@*) mkdir -p "$T/root/playwright"; touch "$T/root/playwright/cli.js";;'
           ' *codex@*) echo "${last##*@}" > "$T/codex-v";; @stripe/cli@*) d="$HOME/.local/share/fnm/aliases/default/bin"; mkdir -p "$d"; echo "#!/bin/bash" > "$d/stripe"; chmod 755 "$d/stripe";; esac',
    "node": 'case "$*" in *--dry-run*) echo "  Install location:    $T/webkit-1"; echo "  Install location:    $T/chromium-1";; *) mkdir -p "$T/webkit-1" "$T/chromium-1";; esac',
    "codex": 'v=$(cat "$T/codex-v"); [ -e "$T/bad" ] && [ "$v" = "2.0.0" ] || echo "codex-cli $v"',
    "pgrep": '[ -e "$T/codex-runs" ] && echo 1; [ -e "$T/own-codex-runs" ] && echo 2',
    "readlink": 'case "$1" in /proc/1/exe) echo "$T/root/@openai/codex/bin/codex";; /proc/2/exe) echo "$T/daemon/codex";; esac',
    "systemctl": '[ "$2" = is-enabled ] && { [ -e "$T/boots" ] && echo enabled; exit; }\ncat "$T/timer" 2>/dev/null',
    "ps": 'case "${@: -1}" in 1) echo "$T/root/@openai/codex/bin/codex";; 2) echo "$T/daemon/codex";; esac',
    "uname": 'echo "$SYSTEM"',
    "loginctl": '[ -e "$T/no-linger" ] || echo yes',
}


@contextlib.contextmanager
def machine(*marks, codex="1.0.0", timer="ActiveState=active\nUnitFileState=enabled\n", ready=False):
    """A home with the stand-ins; MARKS are the files that steer them."""
    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        (t / "bin").mkdir(), (t / ".agents/dotfiles").mkdir(parents=True), (t / "root/@openai/codex").mkdir(parents=True)
        (t / ".agents/dotfiles/apt-packages.txt").write_text("# list\nliba # why\nlibb\n")
        for name, body in FAKES.items():
            (t / "bin" / name).write_text(f"#!/bin/bash\n{body}\n"), (t / "bin" / name).chmod(0o755)
        (t / "codex-v").write_text(codex + "\n"), (t / "timer").write_text(timer)
        for name in marks + (("image", "apt-liba", "apt-libb") if ready else ()):
            (t / name).touch()
        if ready:
            (t / "root/playwright").mkdir(), (t / "root/playwright/cli.js").touch(), (t / "webkit-1").mkdir(), (t / "chromium-1").mkdir()

        def run(fill, *programs, want="2.0.0", system="Linux"):
            out = subprocess.run(["/bin/bash", "-s", str(int(fill)), want, "img:1", "chromium webkit", "a.timer", *programs], input=needs.SCRIPT, text=True,
                                 capture_output=True, env={"HOME": td, "T": td, "SYSTEM": system, "PATH": f"{t}/bin:/usr/bin:/bin"}).stdout
            return {line.split("|")[0]: tuple(line.split("|")[1:]) for line in out.splitlines()}
        yield t, run


class Script(unittest.TestCase):
    def test_a_program_of_npm_is_installed_by_the_pass_itself(self):
        """31 Dec 2026: no machine but the human's own had Stripe's CLI, so a local stack there heard of no test payment."""
        with machine(ready=True, codex="2.0.0") as (t, run):
            self.assertIn("stripe", run(False, "stripe")["programs"][1])
            self.assertEqual(run(True, "stripe")["programs"][0], "installed")
            self.assertTrue((t / ".local/bin/stripe").is_symlink())
            run(True, "stripe")
            self.assertEqual((t / "npm").read_text().splitlines(), ["install -g --no-fund --no-audit @stripe/cli@latest"])

    def test_check_names_what_is_missing_and_changes_nothing(self):
        with machine() as (t, run):
            before = sorted(str(p) for p in t.rglob("*"))
            got = run(False, "docker", "nothing-of-this-name")
            self.assertEqual({k: v[0] for k, v in got.items()}, dict.fromkeys(("programs", "packages", "image", "browsers", "version"), "lacks") | {"timer": "ok", "start": "ok"})
            self.assertIn("nothing-of-this-name", got["programs"][1])
            self.assertIn("liba libb", got["packages"][1])
            self.assertEqual(before, sorted(str(p) for p in t.rglob("*")))

    def test_fill_installs_all_that_needs_no_password_and_a_second_pass_finds_nothing(self):
        with machine() as (t, run):
            own = t / ".local/share/fnm/aliases/default/bin"
            own.mkdir(parents=True)
            (own / "tool-x").write_text("#!/bin/bash\n"), (own / "tool-x").chmod(0o755)
            self.assertEqual({k: v[0] for k, v in run(True, "docker", "tool-x").items()},
                             dict.fromkeys(("programs", "packages", "image", "browsers", "version"), "installed") | {"timer": "ok", "start": "ok"})
            self.assertEqual(os.readlink(t / ".local/bin/tool-x"), str(own / "tool-x"))
            again = run(True, "docker")
            self.assertEqual({v[0] for v in again.values()}, {"ok"}, again)

    def test_a_password_a_failed_pull_and_a_stopped_timer_are_named_never_forced(self):
        with machine("password", "no-pull", timer="ActiveState=inactive\nUnitFileState=enabled\n") as (t, run):
            got = run(True, "docker")
            self.assertEqual((got["packages"][0], got["image"][0], got["timer"][0]), ("lacks", "failed", "lacks"))
            self.assertIn("2 packages, needs a password: sudo apt-get install -y liba libb", got["packages"][1])
            self.assertIn("next hourly pass", got["timer"][1])
        with machine(timer="", ready=True) as (_, run):
            self.assertEqual(run(True)["timer"][0], "ok", "a machine without the timer lacks nothing")

    def test_the_terminals_come_back_after_a_power_loss(self):
        with machine(ready=True) as (t, run):
            (t / "bin/hc").write_text("#!/bin/bash\n"), (t / "bin/hc").chmod(0o755)
            (t / ".agents/dotfiles/herdr-startup.sh").write_text('touch "$T/boots"\n')
            self.assertEqual((run(False)["start"][0], (t / "boots").exists()), ("lacks", False), "a check changes nothing")
            self.assertEqual([run(True)["start"][0] for _ in range(2)], ["installed", "ok"])
            (t / "no-linger").touch()
            self.assertIn("enable-linger", run(True)["start"][1])

    def test_codex_follows_waits_and_goes_back(self):
        for marks, npms, want, said in (((), True, "installed", "Codex 1.0.0 to 2.0.0"), (("codex-runs",), True, "waits", "one runs"),
                                        (("own-codex-runs",), True, "installed", "Codex 1.0.0 to 2.0.0"),
                                        (("bad",), True, "failed", "back on 1.0.0"), ((), False, "failed", "not npm's here")):
            with self.subTest(said), machine(*marks, ready=True) as (t, run):
                if not npms:
                    (t / "root/@openai/codex").rmdir()
                got = run(True)["version"]
                self.assertEqual(got[0], want)
                self.assertIn(said, got[1])
                self.assertNotIn("--prefix", (t / "npm").read_text() if (t / "npm").exists() else "")


    def test_a_mac_gets_the_same_browsers_and_codex_and_is_asked_for_no_linux_part(self):
        """31 Dec 2026: the shared Mac mini was left out of the nightly pass, so its programs only got older."""
        with machine() as (t, run):
            (t / ".agents/dotfiles/herdr-startup.sh").write_text('mkdir -p "$HOME/Library/LaunchAgents"; touch "$HOME/Library/LaunchAgents/dev.dotagents.herdr-core.plist"\n')
            self.assertEqual({k: v[0] for k, v in run(False, "bwrap", "codex", system="Darwin").items()},
                             {"programs": "ok", "browsers": "lacks", "version": "lacks", "start": "lacks"})
            self.assertEqual({k: v[0] for k, v in run(True, "nothing-of-this-name", system="Darwin").items()},
                             {"programs": "lacks", "browsers": "installed", "version": "installed", "start": "installed"})
            self.assertEqual({v[0] for v in run(True, "codex", system="Darwin").values()}, {"ok"})
            (t / "codex-v").write_text("1.0.0\n"), (t / "codex-runs").touch()
            self.assertEqual(run(True, system="Darwin")["version"][0], "waits", "a running Codex keeps its program")


class Pass(unittest.TestCase):
    MACHINES = [dict(name="one", ssh="u@one", audit={"os": "linux"}), dict(name="here", ssh="u@here", local=True),
                dict(name="apple", ssh="u@apple", audit={"os": "macos"}), dict(name="asleep", ssh="u@asleep", audit={"os": "linux"})]

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.calls = []
        for target, name, value in (
                (machine_allocator, "read_registry", lambda: {"machines": self.MACHINES}),
                (machine_allocator, "closed", lambda m: "quiet" if m["name"] == "asleep" else ""),
                (machine_allocator, "ssh_argv", lambda m, timeout=6: ["ssh", m["ssh"]])):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        env = mock.patch.dict(os.environ, {"AGENT_MACHINE_NEEDS_STATE": str(Path(self.tmp.name) / "state/needs.json")})
        env.start()
        self.addCleanup(env.stop)

    def answer(self, text):
        def run(args, **kwargs):
            if args[0] == "codex":
                return SimpleNamespace(stdout="codex-cli 2.0.0\n", returncode=0)
            self.calls.append(args)
            return SimpleNamespace(stdout=text, returncode=0)
        return run

    def test_every_other_machine_that_is_awake_is_asked(self):
        found = needs.ask(run=self.answer("image|ok|\n"))
        self.assertEqual((list(found), [c[1] for c in self.calls]), (["one", "apple"], ["u@one", "u@apple"]))
        self.assertIn(" 2.0.0 public.ecr.aws/", self.calls[0][2])

    def test_a_silent_machine_is_a_failure_not_a_complete_one(self):
        self.assertEqual(needs.lines(needs.ask(run=self.answer(""))), ["one: answer failed: exit 0", "apple: answer failed: exit 0"])

    def test_the_night_leaves_a_row_tells_each_gap_once_and_asks_the_server_again(self):
        import config_home
        rows, gone = [], []
        found = {"one": [("image", "installed", "img:1"), ("packages", "lacks", "2 packages, needs a password"), ("version", "waits", "one runs")]}
        with mock.patch.object(config_home, "is_home", return_value=(True, "")), mock.patch.object(needs, "ask", side_effect=lambda fill: found), \
             mock.patch.object(orchestrator_log, "signal", side_effect=lambda t, **k: rows.append((t, k))), \
             mock.patch.object(needs, "retry_gaps", side_effect=lambda: gone.append(1)):
            self.assertIn("image installed", needs.nightly())
            self.assertEqual(rows, [("machine-needs", dict(machine="one", missing=1, installed=1, waits=1))])
            self.assertEqual(gone, [1])
            self.assertIn("2 packages", needs.session_line())
            self.assertEqual(needs.session_line(), "", "told once")
            needs.nightly()
            self.assertEqual(needs.session_line(), "", "the next night does not tell it again")
            found["one"][1] = ("packages", "failed", "libz")
            needs.nightly()
            self.assertIn("libz", needs.session_line())
        with mock.patch.object(config_home, "is_home", side_effect=RuntimeError):
            self.assertEqual(needs.nightly(), "failed: RuntimeError")

    def test_the_gap_list_goes_so_the_server_is_asked_again(self):
        repo = Path(self.tmp.name) / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".git" / needs.GAPS).write_text(json.dumps({"criteria": ["x"]}))
        needs.retry_gaps(repo), needs.retry_gaps(repo)
        self.assertFalse((repo / ".git" / needs.GAPS).exists())
        self.assertIn(f'HOST_GAPS = "{needs.GAPS}"', (HERE / "config-land-check.py").read_text())


if __name__ == "__main__":
    unittest.main()
