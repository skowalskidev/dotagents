#!/usr/bin/env python3
"""bin/machine_onboard.py: the owner gets everything in one list, a done step is never asked again, a key is never shown."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("machine_onboard", ROOT / "bin/machine_onboard.py")
on = importlib.util.module_from_spec(spec)
spec.loader.exec_module(on)

MAC = {"os": "macos", "me": "agents", "system": "macOS 27.1", "xcode": "27.3", "phone": "yes", "free": "300", "sleep": "0", "power": "1", "auto": "agents",
       "entry": "yes", "github": "yes", "claude": "yes", "codex": "yes", "first": "yes", "rights": "yes", "npm": "yes", "old": ""}
NOW = ("27.3", "26.6", 3.1)
KEY = "github_pat_" + "a" * 30


class OwnersList(unittest.TestCase):
    def test_a_mac_owner_gets_every_step_of_the_night_of_31_december_in_one_message(self):
        with mock.patch.object(on, "store", return_value=NOW):
            text = on.owner("macos", key="ssh-ed25519 AAAA us", xcode=True)
        for part in ("macOS to 26.6", "Xcode 27.3", "Standard user", "Remote Login", "AllowUsers", "ssh-ed25519 AAAA us", "sleep 0 autorestart 1",
                     "Tailscale", "Automatically log in", "whoever stands at it", "works again by itself after a restart", "On: the disk is", "what else runs",
                     "NOPASSWD", "a rule our agents follow", "sudo rm /etc/sudoers.d/90-agent-all"):
            self.assertIn(part, text)
        self.assertLess(text.index("Update macOS"), text.index("Standard user"), "the longest step goes first")
        self.assertLess(text.index("nothing in the machine enforces it"), text.index("sudo bash -c"), "what it allows is read before it is pasted")
        self.assertNotIn("\u2014", text)

    def test_the_paste_blocks_are_valid_shell_and_let_our_user_past_an_existing_allowusers_line(self):
        for system in on.BLOCK:
            script = on.BLOCK[system] % {"user": "agents", "key": "ssh-ed25519 AAAA us"}
            self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True).stderr, "", system)
        inner = on.BLOCK["linux"].split("'")[1] % {"user": "agents", "key": "ssh-ed25519 AAAA us"}
        with tempfile.TemporaryDirectory() as tmp:
            home, conf, rules = Path(tmp, "home"), Path(tmp, "conf"), Path(tmp, "rules")
            home.mkdir(), conf.mkdir(), rules.mkdir()
            fake = (f"id() {{ :; }}; getent() {{ echo agents:x:1:1::{home}:/bin/bash; }}; chown() {{ :; }}; loginctl() {{ :; }}; systemctl() {{ :; }}\n"
                    'sshd() { echo "allowusers $ALLOWED"; }; visudo() { [ "$1" != -cf ] || [ "${RULE:-}" != bad ]; }\n')
            inner = inner.replace("/etc/ssh/sshd_config.d", str(conf)).replace("/etc/sudoers.d", str(rules))
            env = {**os.environ, "ALLOWED": "agents"}
            wrong = subprocess.run(["bash", "-c", fake + inner], capture_output=True, text=True, env={**env, "RULE": "bad"})
            self.assertEqual((wrong.returncode, list(rules.iterdir())), (1, []), "a rule that visudo refuses is never put in")
            for allowed, added in (("ann", True), ("ann agents", False)):
                (conf / "050-agents.conf").unlink(missing_ok=True)
                for _ in range(2):  # a second paste changes nothing
                    subprocess.run(["bash", "-c", fake + inner], check=True, capture_output=True, env={**env, "ALLOWED": allowed})
                self.assertEqual((conf / "050-agents.conf").exists(), added, allowed)
            rule = rules / "90-agent-all"
            self.assertEqual((rule.read_text(), rule.stat().st_mode & 0o777, len(list(rules.iterdir()))), ("agents ALL=(ALL) NOPASSWD: ALL\n", 0o440, 1))
            second = fake + inner.replace("u=agents;", "u=ann.b;")  # it took the first one's rights away until 31 Dec 2026
            said = [subprocess.run(["bash", "-c", second], check=True, capture_output=True, text=True, env=env).stdout for _ in range(2)]
            self.assertEqual({r.name: r.read_text().split()[0] for r in rules.iterdir()}, {"90-agent-all": "agents", "90-agent-all-ann_b": "ann.b"})
            self.assertIn("sudo rm " + str(rules / "90-agent-all-ann_b"), said[1])
            keys = home / ".ssh/authorized_keys"
            self.assertEqual((keys.read_text(), keys.stat().st_mode & 0o777), ("ssh-ed25519 AAAA us\n", 0o600))


class Check(unittest.TestCase):
    def left(self, **change):
        facts = {k: v for k, v in {**MAC, **change}.items() if v is not None}
        return {what: (who, detail) for who, what, detail in on.judge(facts, True, NOW) if who != "done"}

    def test_a_finished_mac_asks_nobody_for_anything(self):
        self.assertEqual(self.left(), {})

    def test_what_is_missing_names_whose_part_it_is(self):
        left = self.left(system="macOS 26.3.1", xcode="", auto=None, entry=None, claude=None, power="0", free="20")
        self.assertEqual({k: v[0] for k, v in left.items()}, {
            "Xcode": "OWNER", "free disk": "OWNER", "starts after a power cut": "OWNER", "comes back after a restart": "OWNER",
            "Herdr starts by itself": "AGENTS", "signed in": "AGENTS"})
        self.assertIn("macOS to 26.6", self.left(system="macOS 26.3.1")["Xcode"][1], "an Xcode that this macOS can't run is not done")
        self.assertNotIn("Update", self.left(xcode="")["Xcode"][1], "a macOS that fits is not asked for again")
        self.assertEqual({k: v[0] for k, v in self.left(first=None).items()}, {"Claude's first start": "AGENTS"}, "the first job would stop at its first page")
        self.assertEqual(self.left(rights=None)["we install what we need ourselves"][0], "OWNER")
        self.assertEqual([self.left(beside="com.acme.phone", limits=l)["runs beside us, leave it alone"][0] for l in (None, "yes")], ["AGENTS", "NOTE"], "others' programs are named where every chat reads them")
        self.assertEqual(self.left(entry="waits"), {}, "the entry is in place; it runs at the next login")
        self.assertEqual(self.left(auto=None, early="yes"), {}, "tailscaled starts before a login, so nobody is asked for an automatic one")

    def test_our_key_is_missing_only_when_the_keychain_was_read(self):
        """31 Dec 2026: he was asked for a passphrase that his keychain held since 10 Dec, because it could not be read behind a locked screen."""
        self.assertEqual(self.left(key="opens"), {})
        self.assertEqual({k: v[0] for k, v in self.left(key="shut").items()}, {on.OUR_KEY: "AGENTS"})
        who, said = self.left(key="unseen")[on.OUR_KEY]
        self.assertEqual(who, "NOTE", "nobody has a part in it")
        self.assertIn("Nothing is missing by that", said)

    def test_the_key_is_tried_in_an_agent_of_its_own_and_only_on_his_mac(self):
        import tab_resume
        row, files = {"name": "box", "ssh": "u@box"}, [Path("/k")]
        with mock.patch.object(on.machine_allocator, "ssh_keys", return_value=files) as read, mock.patch.object(tab_resume, "his_mac", return_value=True) as his, \
                mock.patch.object(tab_resume, "opens", side_effect=AssertionError), mock.patch.object(tab_resume, "opens_after_a_restart", return_value=tab_resume.SHUT):
            self.assertEqual(on.our_key(row), ("shut", Path("/k")))
            read.return_value = []
            self.assertEqual((on.our_key(row), on.our_key({})), (("", None), ("", None)))
            his.return_value, read.side_effect = False, AssertionError
            self.assertEqual(on.our_key(row), ("", None))

    def test_a_mac_with_xcode_is_asked_only_for_the_room_that_work_needs_and_we_make_it_ourselves(self):
        self.assertEqual(self.left(free="53"), {}, "the shared Mac of 31 Dec 2026: 53 GB free, Xcode and simulator installed")
        who, detail = self.left(free="20")["free disk"]
        self.assertEqual((who, "needs 30" in detail and "meta-cleanup-worktrees" in detail), ("AGENTS", True), detail)
        self.assertIn("needs 40", self.left(free="35", phone=None)["free disk"][1], "the simulator's system is still to come")
        self.assertEqual(self.left(free="53", xcode="", phone=None)["free disk"], ("OWNER", "53 GB, Xcode and its simulator need 60"))
        self.assertEqual([who for who, what, _ in on.judge({**MAC, "free": "5", "xcode": "", "phone": ""}) if what == "free disk"], ["done"], "no iPhone work, no such line")

    def test_a_program_outside_the_folder_that_updates_reach_is_named(self):
        """The shared Mac of 31 Dec 2026: Codex and Claude came from an earlier npm folder, and the nightly pass would never have brought a new one."""
        for system, script in (("macos", "mac-worker-userspace.sh"), ("linux", "remote-box-userspace.sh")):
            who, detail = self.left(os=system, old="claude codex ")["programs stay up to date"]
            self.assertEqual((who, detail.startswith("claude, codex: "), script in detail), ("AGENTS", True, True), detail)
        self.assertEqual(self.left(npm=None)["programs stay up to date"][0], "AGENTS", "before the setup script ran")
        with tempfile.TemporaryDirectory() as home:
            bins, new, first = Path(home) / ".local/bin", Path(home) / "node/lib/node_modules", Path(home) / ".local/lib/node_modules"
            for folder in (bins, new / "@openai/codex", new / "pnpm", first / "claude"):
                folder.mkdir(parents=True)
            for file in (new / "@openai/codex/codex.js", new / "pnpm/pnpm", first / "claude/claude.exe", bins / "deno"):
                file.write_text("")
            for name, file in (("codex", new / "@openai/codex/codex.js"), ("pnpm", new / "pnpm/pnpm"), ("claude", first / "claude/claude.exe")):
                (bins / name).symlink_to(file)
            npm = Path(home) / ".local/launchers/npm"  # first on the path of BOTH, before this machine's own
            npm.parent.mkdir()
            npm.write_text(f"#!/bin/sh\necho {new}\n")
            npm.chmod(0o755)
            old = lambda: dict(line.split("=", 1) for line in subprocess.run(["bash", "-s"], input=on.BOTH, capture_output=True, text=True, timeout=60, env={
                "HOME": home, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}).stdout.splitlines() if "=" in line)["old"].split()
            self.assertEqual(old(), ["claude"])
            (bins / "claude").unlink()
            self.assertEqual(old(), [], "a program that npm did not bring is not npm's to update")
            (new / "@openai/codex/codex.js").unlink()
            (new / "@openai/codex").rmdir()
            self.assertEqual(old(), ["codex"], "the nightly pass finds no Codex to update")

    def test_an_encrypted_disk_is_never_switched_off_for_us(self):
        who, detail = self.left(locked="yes", auto=None)["comes back after a restart"]
        self.assertEqual(who, "NOTE")
        self.assertTrue(detail.startswith("FileVault is on") and "never switch it off" in detail, detail)
        for auto in ("agents", None):
            row = [detail for _, what, detail in on.judge({**MAC, "auto": auto, "early": "yes", "locked": "no"}) if what == "comes back after a restart"]
            self.assertIn("FileVault is off", row[0], "the reading says which of the two choices stands")

    def test_the_reading_runs_on_this_machine_and_changes_nothing(self):
        done = subprocess.run(["bash", "-s"], input=on.BOTH, capture_output=True, text=True, timeout=60)
        facts = dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
        self.assertIn(facts.get("os"), ("macos", "linux"), done.stderr)
        self.assertTrue(int(facts["free"]) >= 0 and facts["system"])


class Sitting(unittest.TestCase):
    def test_the_page_opens_once_and_whole_and_only_for_a_sign_in_of_ours(self):
        opened = []
        say = ("print('see https://evil.example/login '); print('Visit: \\x1b[36mhttps://claude.ai/oauth/authorize?code=true&state=' + 'x' * 600 + '\\x1b[39m');"
               "print('again https://claude.ai/oauth/authorize?second')")
        with mock.patch.object(on, "open_page", side_effect=lambda url, email: opened.append((url, email))), mock.patch.object(on.subprocess, "run"), \
                mock.patch.object(on.os, "write", side_effect=lambda fd, data: len(data)):
            on.drive([sys.executable, "-c", say], "you@work.example")
        self.assertEqual(opened, [("https://claude.ai/oauth/authorize?code=true&state=" + "x" * 600, "you@work.example")])

    def test_a_sign_in_that_ended_ends_here_too(self):
        """The pty.spawn of Python 3.9, macOS' own, reads the other end empty and then waits for the keyboard for ever; an error ends it on each version."""
        closed, other = os.pipe()
        os.close(other)
        self.addCleanup(os.close, closed)
        with mock.patch.object(on.pty, "spawn", side_effect=lambda argv, read: read(closed)), self.assertRaises(OSError):
            on.drive(["ssh", "box"], "you@work.example")

    def key(self, answers, typed=(KEY,), saved=0):
        said, sent = io.StringIO(), []

        def run(argv, **more):
            sent.append((argv, more.get("input")))
            return subprocess.CompletedProcess(argv, saved, "", "")
        with mock.patch.object(on, "ask", side_effect=answers), mock.patch.object(on, "open_page") as page, \
                mock.patch.object(on.getpass, "getpass", side_effect=typed), mock.patch.object(on.subprocess, "run", side_effect=run), contextlib.redirect_stdout(said):
            why = on.github_key(["ssh", "box"], "box", "Acme/app", "you@work.example")
        self.assertNotIn(KEY, said.getvalue() + why + str([argv for argv, _ in sent]), "the key travels on standard input only")
        return why, page, sent

    def test_the_github_page_is_filled_in_and_the_key_is_tried_before_it_counts(self):
        why, page, sent = self.key([(200, b'{"login": "ann"}'), (200, b"")])
        self.assertEqual((why, sent[0][1]), ("", f"ann\n{KEY}\n"))
        for part in ("target_name=Acme", "contents=write", "pull_requests=write", "name=agents+box"):
            self.assertIn(part, page.call_args[0][0])
        self.assertIn("can't push", self.key([(200, b'{"login": "ann"}'), (403, b"")])[0])
        self.assertEqual(self.key([], typed=("",))[0], "skipped")
        self.assertEqual(self.key([(401, b""), (200, b'{"login": "ann"}'), (200, b"")], typed=("nonsense", KEY, KEY))[0], "", "a wrong paste is asked again")

    def test_the_key_lands_in_a_private_file_and_never_over_a_login_that_is_there(self):
        with tempfile.TemporaryDirectory() as home:
            save = lambda: subprocess.run(["bash", "-c", on.SAVE], input=f"ann\n{KEY}\n", text=True, env={**os.environ, "HOME": home}).returncode
            self.assertEqual((save(), save()), (0, 8))
            file = Path(home, ".config/gh/hosts.yml")
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(file.read_text().count(KEY), 2)

    def test_a_finished_machine_is_asked_for_nothing(self):
        said = io.StringIO()
        with mock.patch.object(on, "facts_of", return_value=MAC), mock.patch.object(on.machine_allocator, "ssh_argv", return_value=["ssh", "box"]), \
                mock.patch.object(on, "drive", side_effect=AssertionError), mock.patch.object(on, "github_key", side_effect=AssertionError), \
                mock.patch.object(on.boundaries, "profiles", return_value={"acme": {"label": "Acme", "class": "work", "emails": ["you@work.example"]}}), contextlib.redirect_stdout(said):
            self.assertEqual(on.signin("box", "acme", "Acme/app"), 0)
        self.assertEqual(said.getvalue().count("Already done."), 4)

    def sit(self, facts, typed=None, person=True, reads="PASS", fails=None):
        """One sitting at a work machine whose side has a shared database here. Every other side is a stand-in: no database, no machine, no page."""
        made, said, order = [], io.StringIO(), []

        def own_logins(*given):
            made.append(given)
            if fails:
                raise fails
            facts["database_acme"] = "yes"

        def first(terminal):
            order.append("first start, after " + str(len(made)))
            facts["first"] = "yes"
        asked = mock.Mock(side_effect=AssertionError("asked") if typed is None else [typed])
        answer = subprocess.CompletedProcess([], 0, f"{reads}  acme: each login connects\n", "")
        with mock.patch.object(on, "facts_of", side_effect=lambda m: dict(facts)), mock.patch.object(on.machine_allocator, "ssh_argv", return_value=["ssh", "box"]), \
                mock.patch.object(on, "drive", side_effect=AssertionError), mock.patch.object(on, "github_key", side_effect=AssertionError), \
                mock.patch.object(on, "first_start", side_effect=first), mock.patch.object(on, "there", return_value=answer), mock.patch("builtins.input", asked), \
                mock.patch.object(on.database, "services", return_value={"acme": {}}), mock.patch.object(on.database, "own_logins", side_effect=own_logins), \
                mock.patch.object(on.boundaries, "profiles", return_value={"acme": {"label": "Acme", "class": "work", "emails": ["you@work.example"]}}), \
                (mock.patch.object(on.nightly_landing, "person_here", return_value=True) if person is True else person), contextlib.redirect_stdout(said):
            code = on.signin("new-Box 1", "acme", "Acme/app")
        return code, made, said.getvalue(), order

    def test_the_machines_database_login_is_one_step_of_the_sitting_and_only_by_a_typed_yes(self):
        """31 Dec 2026: the shared Mac's login stood outside the sitting, so its human had to come back for one more line."""
        left = lambda facts: [(who, what) for who, what, _ in on.judge(facts) if who in ("OWNER", "AGENTS")]
        facts = {**MAC, "shares": "acme"}
        self.assertEqual(left(facts), [("AGENTS", "the shared work database of acme")], "check names it as the one thing left")
        for typed in ("", "no", "y"):
            code, made, said, _ = self.sit(facts, typed)
            self.assertEqual((code, made, said.count("Already done.")), (1, [], 4), said)
            self.assertIn("Not done: skipped. Run this again", said)
        fresh = {**facts, "first": None}
        code, made, said, order = self.sit(fresh, "yes")
        self.assertEqual((code, made, order), (0, [("acme", "newbox1", "new-Box 1", ["worker"])], ["first start, after 1"]), said)
        self.assertIn("one login of its own, worker_newbox1", said)
        self.assertEqual(left(fresh), [])
        code, made, said, _ = self.sit(fresh)
        self.assertEqual((code, made, said.count("Already done.")), (0, [], 5), "a machine that has one is never asked")
        code, made, said, _ = self.sit(fresh, reads="FAIL")
        self.assertEqual((code, made), (1, []), "a login that does not connect right now is not replaced")
        self.assertIn("your agents repair this", said)

    def test_the_passphrase_is_typed_into_ssh_add_itself_and_proven_right_after(self):
        import tab_resume
        for state, after, asked, code in (("shut", "opens", 1, 0), ("shut", "shut", 1, 1), ("opens", "opens", 0, 0), ("unseen", "unseen", 0, 0)):
            now = [state]
            facts = lambda: {**MAC, "key": now[0], "key_opens": "yes" if now[0] == "opens" else ""}
            typed = []

            def ran(argv, **how):
                typed.append((argv, how))
                now[0] = after
            said = io.StringIO()
            with mock.patch.object(on, "facts_of", side_effect=lambda m: facts()), mock.patch.object(on.machine_allocator, "ssh_argv", return_value=["ssh", "box"]), \
                    mock.patch.object(on, "our_key", side_effect=lambda row: (now[0], Path("/k"))), mock.patch.object(on.subprocess, "run", side_effect=ran), \
                    mock.patch.object(on.database, "services", return_value={}), \
                    mock.patch.object(on.boundaries, "profiles", return_value={"acme": {"label": "Acme", "class": "work", "emails": ["you@work.example"]}}), contextlib.redirect_stdout(said):
                self.assertEqual(on.signin("box", "acme", "Acme/app"), code, said.getvalue())
            self.assertEqual(typed, [([*tab_resume.ADD, "/k"], {})] * asked, "its own question on this terminal, and nothing of ours reads the answer")
            self.assertEqual("The key of this Mac" in said.getvalue(), state != "unseen", "never asked because nobody could look")

    def test_a_database_that_refuses_never_ends_the_sitting(self):
        facts = {**MAC, "shares": "acme", "first": None}
        code, made, said, order = self.sit(facts, "yes", fails=on.database.Stop("box did not take its logins: no psql"))
        self.assertEqual((code, len(made), order), (1, 1, ["first start, after 1"]), said)
        self.assertIn("Not done: box did not take its logins: no psql", said)

    def test_without_a_person_in_a_terminal_no_login_is_made(self):
        """The guard of dotfiles/set-up-once.py itself, not a copy: no terminal, or an agent above this process, and nothing is asked or made."""
        for tty, agent in ((False, False), (True, True), (False, True)):
            guard = mock.patch.multiple(on.nightly_landing, agent_here=lambda agent=agent: agent)
            with mock.patch.object(on.sys, "stdin", mock.Mock(isatty=lambda tty=tty: tty)):
                code, made, said, _ = self.sit({**MAC, "shares": "acme"}, person=guard)
            self.assertEqual((code, made), (1, []), said)
            self.assertIn("only the human says yes to this", said)
        self.assertIn("nightly_landing.person_here()", (ROOT / "dotfiles/set-up-once.py").read_text())

    def test_a_machine_shares_the_databases_of_the_work_it_takes(self):
        with mock.patch.object(on.database, "services", return_value={"acme": {}, "own": {}}), \
                mock.patch.object(on.boundaries, "profiles", return_value={"acme": {"class": "work"}, "bare": {"class": "work"}, "own": {"class": "personal"}}):
            self.assertEqual(on.databases({"subscriptions": [{"agent": "claude", "boundary": "work"}]}), ["acme"])
            self.assertEqual(on.databases({}), [], "a machine that is not registered yet")
        with tempfile.TemporaryDirectory() as home:
            Path(home, ".config/agents/config-db").mkdir(parents=True)
            Path(home, ".config/agents/config-db/pg_service.conf").write_text("[acme]\nhost=db.example\nuser=worker_box\n")
            said = subprocess.run(["bash", "-s"], input=on.BOTH, capture_output=True, text=True, env={**os.environ, "HOME": home}, timeout=90).stdout
        self.assertIn("database_acme=yes\n", said)
        self.assertNotIn("db.example", said)

    def test_test_payments_are_optional_and_no_key_is_read_back(self):
        """31 Dec 2026: a wish of one line in the human's one sitting, never a second round and never a reason for an open step."""
        keys, said, ran = [], io.StringIO(), []

        def run(argv, **more):
            ran.append(argv)
            return subprocess.CompletedProcess(argv, 0, f"{len(keys)}\n", "")
        for typed, word in ((0, "Left out."), (2, "Done."), (0, "Done.")):
            with mock.patch.object(on, "facts_of", return_value=MAC), mock.patch.object(on.machine_allocator, "ssh_argv", return_value=["ssh", "box"]), \
                    mock.patch.object(on.subprocess, "run", side_effect=lambda argv, **more: (keys.extend("k" * typed) if "--on" in argv else None, run(argv, **more))[1]), \
                    mock.patch.object(on, "open_page") as page, contextlib.redirect_stdout(said), \
                    mock.patch.object(on.boundaries, "profiles", return_value={"acme": {"label": "Acme", "class": "work", "emails": ["you@work.example"]}}):
                self.assertEqual(on.signin("box", "acme", "Acme/app", "~/work/shop/.env"), 0)
            self.assertTrue(said.getvalue().split("Test payments\n")[-1].count(word), said.getvalue())
        self.assertFalse(page.called, "both keys are there: nothing is asked again")
        looks = [a[-1] for a in ran if "grep" in a[-1]]
        self.assertTrue(looks and all(x.startswith("grep -cE ") and x.endswith('"$HOME"/work/shop/.env') for x in looks), looks)
        self.assertEqual([a[-7:] for a in ran if "--on" in a][0], ["--on", "box", "~/work/shop/.env", *on.PAY][-7:])

    def test_the_whole_sitting_in_a_real_terminal(self):
        """31 Dec 2026: every part passed alone, and the program did not start without --repo."""
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "bin").mkdir()
            (t / "bin/ssh").write_text(f"""#!/bin/bash
case "${{@: -1}}" in
 "bash -s") echo os=linux; echo me=ann; for f in github claude codex first; do [ -e {t}/$f ] && echo $f=yes; done; cat > /dev/null ;;
 *"gh auth login"*) echo "First copy your one-time code: AB12-CD34"; echo "Open https://github.com/login/device in your browser"; read -r x; touch {t}/github ;;
 *"claude auth login"*) echo "visit: https://claude.ai/oauth/authorize?code=true "; printf "Paste code here: "; read -r x; [ "$x" = good ] && touch {t}/claude ;;
 *"; claude; "*"git checkout -q -- settings.json") printf "Text style? "; read -r x; touch {t}/first ;;
 *"codex login"*) echo "Open https://auth.openai.com/codex/device "; echo " Code: WXYZ-12345"; read -r x; touch {t}/codex ;;
esac
""")
            (t / "bin/open").write_text(f'#!/bin/bash\necho "${{@: -1}}" >> {t}/opened\n')
            (t / "bin/pbcopy").write_text(f"#!/bin/bash\ncat >> {t}/clip; echo >> {t}/clip\n")
            for file in (t / "bin").iterdir():
                file.chmod(0o755)
            (t / "id.json").write_text('{"workEmail": "you@work.example", "profiles": {"acme": {"label": "Acme", "class": "work", "emails": ["you@work.example"]}}}')
            env = {**os.environ, "PATH": f"{t}/bin:{os.environ['PATH']}", "AGENT_IDENTITY_FILE": str(t / "id.json"), "BROWSER": f"{t}/bin/open"}
            master, slave = pty.openpty()
            child = subprocess.Popen([sys.executable, str(ROOT / "bin/machine_onboard.py"), "signin", "ann@box.example", "--profile", "acme"],
                                     stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True)
            os.close(slave)
            said, feeds, end = b"", [(b"login/device in", b"\n"), (b"Paste code here", b"good\n"), (b"WXYZ", b"\n"), (b"Text style?", b"\n")], time.time() + 60
            while time.time() < end:
                if select.select([master], [], [], 0.2)[0]:
                    try:
                        got = os.read(master, 4096)
                    except OSError:  # Linux says it so when the other end closed, macOS with an empty read
                        break
                    if not got:
                        break
                    said += got
                elif child.poll() is not None:
                    break
                if feeds and feeds[0][0] in said:
                    time.sleep(0.3)
                    os.write(master, feeds.pop(0)[1])
            os.close(master)
            self.assertEqual(child.wait(10), 0, said.decode())
            self.assertIn(b"Everything is signed in", said)
            self.assertEqual((t / "opened").read_text().split(), ["https://github.com/login/device", "https://claude.ai/oauth/authorize?code=true", "https://auth.openai.com/codex/device"])
            if sys.platform == "darwin":
                self.assertEqual((t / "clip").read_text().split(), ["AB12-CD34", "WXYZ-12345"])


class OneRun(unittest.TestCase):
    """31 Dec 2026: the shared Mac's setup was some fourteen steps by an agent's hand, the page's order needed the project before the sign-in that opens it, and a fresh
    Mac kept no instructions for Codex. `setup` runs for real here; only ssh, the programs' downloads and the machine's home folder are stand-ins."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = t = Path(tmp.name).resolve()
        self.box, self.work = t / "box", t / "home/dev/acme/app"
        for folder in ("bin", "box/.local/bin", "home/.config/agents", "config/bin", "config/dotfiles"):
            (t / folder).mkdir(parents=True)
        self.work.mkdir(parents=True)
        note = 'echo "$(basename "$0") $*" >> "$HOME/ran"'
        stubs = {"bin/config_home.py": "", "bin/agent_runtime.py": "import os, sys; open(os.path.expanduser('~/ran'), 'a').write('codex ' + ' '.join(sys.argv[1:]) + '\\n')\n",
                 "bin/local-capacity.py": "import subprocess, sys; sys.exit(subprocess.run(sys.argv[sys.argv.index('--') + 1:]).returncode)\n",
                 "bin/agents-link.sh": note, "bin/install-third-party-skills.sh": note + '; [ ! -e "$HOME/no-packs" ] || { echo "no network"; exit 1; }',
                 "dotfiles/remote-box-userspace.sh": 'echo "programs node $(cat "$1/.nvmrc") from $(basename "$1")" >> "$HOME/ran"', "identity.example.json": '{"_comment": "x", "workEmail": "you@work.example"}',
                 ".gitignore": "identity.local.json\n__pycache__\n"}
        for name, text in stubs.items():
            (t / "config" / name).write_text(text)
        self.commit(t / "config", "main")
        # In the launchers' folder, which comes first: /usr/local/bin is before ~/.local/bin, so there the claude or npm of the machine that runs this test answered (31 Dec 2026).
        (self.box / ".local/launchers").mkdir()
        (self.box / ".local/launchers/npm").write_text('#!/bin/sh\n[ "$1" = ci ] || exit 0\necho "npm $1 in $(basename "$PWD")" >> "$HOME/ran"; mkdir node_modules\n')
        (self.box / ".local/launchers/claude").write_text("""#!/bin/sh\n[ -e "$HOME/signed-in" ] && echo '{"loggedIn": true, "email": "Bots@work.example"}'\n""")
        (self.box / ".local/launchers/codex").write_text('#!/bin/sh\n[ -e "$HOME/codex-in" ] && echo "Logged in using ChatGPT"\n')
        (t / "bin/ssh").write_text(f'#!/bin/bash\ncd {self.box} && HOME={self.box} exec bash -c "${{@: -1}}"\n')
        for file in (*(t / "bin").iterdir(), *(self.box / ".local").rglob("*/*")):
            file.chmod(0o755)
        (t / "id.json").write_text(on.json.dumps({"workOrgMatch": "Acme", "personalEmail": "ann@home.example", "connectorRoots": {"work": "~/dev/acme/connectors"}, "profiles": {
            "own": {"label": "Own", "class": "personal", "owner": True, "emails": ["ann@home.example"], "cloudProjects": ["anns-blog"]},
            "acme": {"label": "Acme", "class": "work", "match": ["Acme"], "emails": ["bots@work.example"], "logins": {"claude": "~/.claude-acme"}}}}))
        (t / "home/.config/agents/subscriptions.local.json").write_text(on.json.dumps({"subscriptions": [
            {"provider": "anthropic", "account": "bots@work.example", "plan": "Bots", "resets_at": 1}, {"provider": "anthropic", "account": "ann@home.example", "plan": "Ann"}, {"provider": "openai", "plan": "Codex"}]}))
        (t / "herdr.json").write_text('[{"name": "box"}]')
        (self.work / ".nvmrc").write_text("v24.1.0\n")
        (self.work / "web").mkdir()
        for folder in (self.work, self.work / "web"):
            (folder / "package-lock.json").write_text("{}")
        self.commit(self.work, "main")
        subprocess.run(["git", "-C", self.work, "remote", "add", "origin", str(t / "app.git")], check=True)

    def commit(self, folder, branch):
        git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "core.hooksPath=/dev/null"]
        for step in (["init", "-q", "-b", branch], ["add", "-A"], ["commit", "-q", "-m", "x"]):
            subprocess.run([*git, *step], check=True, capture_output=True)

    def run_setup(self, *more):
        env = {**os.environ, "HOME": str(self.t / "home"), "PATH": f"{self.t}/bin:{os.environ['PATH']}", "AGENT_IDENTITY_FILE": str(self.t / "id.json"), "AGENT_REPO_URL": str(self.t / "config"),
               "AGENT_SKIP_APT": "1", "AGENT_SKIP_TIMER": "1", "AGENT_ALLOCATOR_HERDR_FIXTURE": str(self.t / "herdr.json")}
        done = subprocess.run([sys.executable, str(ROOT / "bin/machine_onboard.py"), "setup", "box", "--profile", "acme", "--repo", str(self.work), *more], env=env, capture_output=True, text=True)
        ran = (self.box / "ran").read_text().splitlines()
        (self.box / "ran").write_text("")
        return done, ran

    def test_one_run_before_the_sign_in_and_one_after_it_do_all_of_our_part(self):
        done, ran = self.run_setup("--off-limits", "the phone service")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stderr, "")
        self.assertIn("waits   project", done.stdout, "its remote does not open there yet")
        self.assertEqual(on.json.loads((self.box / "dev/acme/connectors/index.json").read_text()), {"boundary": "work", "match": ["Acme"]})
        self.assertIn("programs node v24.1.0 from pins", ran, "the project's own version, although the project is not there")
        self.assertLess(ran.index("programs node v24.1.0 from pins"), len(ran) - 1 - ran[::-1].index("codex install"), "Codex's instructions need the Python that the programs bring")
        self.assertIn("install-third-party-skills.sh --setup-gstack", ran)
        file = self.box / ".agents/identity.local.json"
        knows = on.json.loads(file.read_text())
        self.assertEqual((file.stat().st_mode & 0o777, knows["offLimits"], knows["profiles"]["own"]), (0o600, "the phone service", {"label": "Own", "class": "personal", "owner": True}))
        self.assertNotRegex(file.read_text(), "home.example|anns-blog|claude-acme|you@work", "nothing of another side, and nothing of the example")
        listed = self.box / ".config/agents/subscriptions.local.json"
        self.assertFalse(listed.exists(), "nobody is signed in there yet")

        subprocess.run(["git", "clone", "-q", "--bare", str(self.work), str(self.t / "app.git")], check=True)
        (self.box / "signed-in").touch()
        file.write_text(on.json.dumps({**knows, "workOrgMatch": "written there"}))
        done, ran = self.run_setup()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual([r for r in ran if r.startswith(("programs", "npm"))], ["programs node v24.1.0 from app", "npm ci in app", "npm ci in web"])
        self.assertTrue((self.box / "dev/acme/app/.git").exists(), "at the same place as here")
        self.assertEqual((on.json.loads(file.read_text())["workOrgMatch"], on.json.loads(file.read_text())["offLimits"]), ("written there", "the phone service"))
        plans = lambda: on.json.loads(listed.read_text())["subscriptions"]
        self.assertEqual([p["plan"] for p in plans()], ["Bots"])
        self.assertNotIn("resets_at", plans()[0])
        (self.box / "codex-in").touch()
        done, ran = self.run_setup()
        self.assertFalse([r for r in ran if r.startswith("npm")], "what is done stays")
        self.assertEqual([p["plan"] for p in plans()], ["Bots", "Codex"], "a second login comes into our own list")
        listed.write_text('{"note": "by hand", "subscriptions": []}')
        self.run_setup()
        self.assertEqual(plans(), [], "a list somebody wrote stays")

    def test_an_iphone_app_is_found_in_a_big_repository(self):
        """`git ls-files | grep -q` said no under pipefail: 10,000 files filled the pipe after grep had its find, so a new Mac got no xcodegen."""
        script = (ROOT / "dotfiles/mac-worker-userspace.sh").read_text()
        asked = next(line for line in script.splitlines() if line.startswith("if ") and "project" in line).split("; then")[0] + "; then echo found; else echo none; fi"
        big = self.t / "big"
        subprocess.run(["git", "init", "-q", str(big)], check=True)
        for names, answer in (([f"site/web/components/a-long-folder-name/file-{n}.tsx" for n in range(20000)], "none"), (["ios/app/project.yml"], "found")):
            subprocess.run(["git", "-C", str(big), "update-index", "--add", "--index-info"], input="".join(f"100644 {'1' * 40}\t{n}\n" for n in names), text=True, check=True)
            said = subprocess.run(["bash", "-c", f"set -euo pipefail; repo={big}\n{asked}"], capture_output=True, text=True).stdout.strip()
            self.assertEqual(said, answer)

    def test_a_part_that_fails_is_named_and_the_others_still_run(self):
        (self.box / "no-packs").touch()
        done, ran = self.run_setup()
        self.assertEqual(done.returncode, 1)
        self.assertIn("done    what it knows of us", done.stdout)
        self.assertRegex(done.stdout, r"FAILED  packs: no network \(whole: .*/packs\.log\)")
        self.assertIn("Run it again", done.stdout)
        (self.box / "no-packs").unlink()
        (self.box / ".config").mkdir(exist_ok=True)
        (self.box / ".config/agents").write_text("a file in the way")
        (self.box / "signed-in").touch()
        done, ran = self.run_setup()
        self.assertEqual((done.returncode, "FAILED  what it knows of us" in done.stdout), (1, True), "a file that could not be written is no 'done'")


if __name__ == "__main__":
    unittest.main()
