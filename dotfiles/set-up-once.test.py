#!/usr/bin/env python3
"""dotfiles/set-up-once.py and bin/login_ends.py: only a person runs the sitting, a finished step is never asked again, no value is shown."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("set_up_once", ROOT / "dotfiles/set-up-once.py")
once = importlib.util.module_from_spec(spec)
spec.loader.exec_module(once)
import login_ends  # noqa: E402

BOX = {"name": "box", "ssh": "ann@box", "state": "ready", "subscriptions": [{"agent": "claude", "boundary": "work"}]}


class Sitting(unittest.TestCase):
    def setUp(self):
        self.bad = {"rights": "sudo asks for a password there", "key": "2027-05-29T20:21:05Z", "wide": "the key here opens 5 other projects"}
        self.did, self.devices, self.wall = [], {"100.9.9.9": "this computer", "100.1.1.1": "box"}, {}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.use(login_ends, key_file=lambda p: Path(tmp.name, f"a/{p}.ends"))
        self.use(once.nightly_landing, agent_here=lambda: False)
        once.HELD.clear()
        self.real_wide, self.real_stop = once.wide_key, once.stop_the_end
        self.guards, self.real_ssh, self.real_workers, self.real_devices, self.real_narrow = once.by_hand, once.ssh, once.workers, once.devices, once.narrow_key
        self.use(once, by_hand=lambda: ([], []), workers=lambda: [BOX], ssh=self.ssh, stop_the_end=lambda m: self.do("key", None), github=lambda: "", devices=lambda: self.devices, network=lambda: "mine.ts.net.", narrow_key=lambda p: self.do("wide", ""),
                 wide_key=lambda p: self.bad["wide"])
        self.use(once.boundaries, profiles=lambda: {"acme": {"class": "work"}, "none": {"class": "work"}, "mine": {"class": "personal"}})
        self.use(once.database, services=lambda: {"acme": {}})
        self.use(once.machine_onboard, there=lambda m, command, **how: self.ssh(m, command))
        clean = mock.patch.dict(os.environ)
        clean.start()
        self.addCleanup(clean.stop)
        for name in once.nightly_landing.AGENT_MARKS:
            os.environ.pop(name, None)

    def use(self, module, **parts):
        patch = mock.patch.multiple(module, **parts)
        patch.start()
        self.addCleanup(patch.stop)

    def do(self, name, value):
        self.did.append(name)
        self.bad[name] = value

    def ssh(self, machine, command, tty=False):
        if tty:
            self.assertEqual(command, once.RIGHTS)
            self.do("rights", "")
        if "tailscale" in command:
            return subprocess.CompletedProcess([], 0, json.dumps({"Self": {"KeyExpiry": self.bad["key"], "Tags": self.bad.get("tags", ["tag:agent"]), "TailscaleIPs": ["100.1.1.1"], "DNSName": self.bad.get("name", "box.mine.ts.net.")}}), "")
        if "/dev/tcp/" in command:
            found = "".join(f"{(self.wall or {}).get(a, 'SHUT')} {a}\n" for a in once.re.findall(r"100[.\d]+", command.split(";")[0]))
            return subprocess.CompletedProcess([], 0, "" if self.wall is None else found, "")
        if "config_db_setup.py check" in command:
            return subprocess.CompletedProcess([], 1, "PASS  psql is installed\n" + ("FAIL" if self.bad.get("login") else "PASS") + "  acme: each login connects\n", "")
        if "timer-state" in command:
            return subprocess.CompletedProcess([], 0, json.dumps({"state": self.bad.get("timer", "running"), "why": "stopped by hand"}), "")
        return subprocess.CompletedProcess([], 1 if self.bad["rights"] else 0, "", "")

    def run_it(self, *words, tty=True):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out), \
                mock.patch.object(once.sys, "stdin", mock.Mock(isatty=lambda: tty)):
            return once.main(list(words)), out.getvalue()

    def test_a_looser_guard_is_shown_in_plain_words_and_goes_live_on_his_yes_only(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo, folder, branch = Path(tmp.name, "repo"), Path(tmp.name, "one"), "config-update/by-hand-jobs"
        self.use(once.queue, unchecked=lambda root: self.bad.get("unchecked", ""))
        def git(*words):
            subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", *words], check=True, capture_output=True)
        git("init", "-q", str(repo))
        git("-C", str(repo), "commit", "-q", "--allow-empty", "-m", "start")
        git("-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD")
        git("-C", str(repo), "worktree", "add", "-q", "-b", branch, str(folder))
        git("-C", str(folder), "commit", "-q", "--allow-empty", "-m", "fix(guard): a listed job may start again\n\nBefore: refused\nLets through: a job stopped on purpose\nReuse: x")
        self.use(once, BIN=repo, by_hand=self.guards)
        real, sent = subprocess.run, []
        def run(argv, **how):
            if argv[0] == "git":
                return real(argv, **how)
            sent.append(argv)
            return subprocess.CompletedProcess(argv, self.bad.get("queue", 0) if "enqueue" in argv else 0, "diff-sha256: " + "a" * 64, "old check")
        git("-C", str(repo), "commit", "-q", "--allow-empty", "-m", "other work")
        git("-C", str(folder), "merge", "-q", "--no-ff", "--no-edit", "master" if real(["git", "-C", str(repo), "branch", "--show-current"], capture_output=True, text=True).stdout.strip() == "master" else "main")
        for typed, starts, left in (([""], 1, 1), (["maybe", "2", ""], 1, 1), (["1"], 1, 0), (["yes"], 2, 1)):  # queued for real by the queue itself, not here
            once.queue.cb.save(folder, branch, {})
            sent.clear()
            with mock.patch("builtins.input", side_effect=typed), mock.patch.object(once.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()) as out:
                once.ask_guards(once.by_hand()[0])
                self.assertEqual((len(sent), len(once.by_hand()[0])), (starts, left), typed)
            self.assertIn("1. a job stopped on purpose", out.getvalue())
            self.assertIn("--diff", sent[0])
            self.assertNotIn("Reuse", out.getvalue())
        self.assertEqual(sent[1][-3:], ["enqueue", "--reviewed", "a" * 64])
        # Several guards are one question: the numbers he leaves out stay as they are, the rest goes on.
        others = [(f"config-update/by-hand-{n}", str(folder)) for n in "abc"]
        sent.clear()
        with mock.patch("builtins.input", side_effect=["2"]) as asked, mock.patch.object(once.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(once.queue.cb, "save") as saved, mock.patch.object(once.queue.cb, "load", return_value={}):
            once.ask_guards(others)
        self.assertEqual((asked.call_count, sum("enqueue" in s for s in sent), [c[0][1] for c in saved.call_args_list]), (1, 2, [others[1][0]]))
        # A yes that the queue refuses is kept for its builder, never lost.
        self.bad["queue"] = 1
        with mock.patch("builtins.input", return_value="yes"), mock.patch.object(once.subprocess, "run", side_effect=run), contextlib.redirect_stdout(io.StringIO()) as out:
            once.ask_guards([(branch, folder)])
        self.assertIn("The reason is saved", out.getvalue())
        with mock.patch.object(once.queue.cb, "unlanded", return_value=[branch]):
            self.assertIn("said yes, the queue refused: old check", once.queue.cb.failed_lands(folder, once.queue.cb.load(folder, branch)["session"])[0][1])
        once.queue.cb.save(folder, branch, {})
        # One whose tests are not green yet, and one that waits in the queue already, are not asked about.
        self.bad["unchecked"] = "no recorded pass"
        self.assertEqual(once.by_hand(), ([], [f"{branch}: no recorded pass"]))
        self.bad["unchecked"] = ""
        with mock.patch.object(once.queue, "entry_path", return_value=repo):
            self.assertEqual(once.by_hand(), ([], []))
        # Another name with the same sentence reaches the human too.
        git("-C", str(folder), "branch", "-m", "config-update/other")
        self.assertEqual([b for b, _ in once.by_hand()[0]], ["config-update/other"])
        git("-C", str(folder), "branch", "-m", branch)
        # Without its sentence about what it lets through, nobody is asked; with nothing left to land, nothing waits.
        git("-C", str(folder), "commit", "-q", "--allow-empty", "--amend", "-m", "x")
        git("-C", str(folder), "reset", "-q", "--soft", "refs/remotes/origin/main")
        git("-C", str(folder), "commit", "-q", "--allow-empty", "-m", "fix(guard): a silent one\n\nBefore: refused")
        self.assertEqual(once.by_hand(), ([], [f"{branch}: no commit says what it lets through"]))
        git("-C", str(folder), "reset", "-q", "--hard", "refs/remotes/origin/main")
        self.assertEqual(once.by_hand(), ([], []))

    def test_an_agent_machine_is_done_only_with_its_mark_and_a_wall_that_holds(self):
        self.assertEqual(once.reaches_others(BOX), "")
        self.wall["100.9.9.9"] = "OPEN"  # one machine alone is tried against this computer
        self.assertIn("still reaches this computer", once.reaches_others(BOX))
        for odd in ("UNCLEAR", ""):
            self.wall["100.9.9.9"] = odd
            with self.assertRaises(ValueError):
                once.reaches_others(BOX)
        self.wall = None  # the try itself never ran: no proof
        with self.assertRaises(ValueError):
            once.reaches_others(BOX)
        self.bad["tags"], self.wall = None, {}
        self.assertIn("rights of your own devices", once.reaches_others(BOX))
        # 31 Dec 2026: a Mac shared from its owner's own tailnet can't take our mark; there the try alone decides.
        self.bad["name"] = "box.theirs.ts.net."
        self.assertEqual(once.reaches_others(BOX), "")
        self.wall["100.9.9.9"] = "OPEN"
        self.assertIn("still reaches this computer", once.reaches_others(BOX))
        rules = json.loads(once.RULES)
        self.assertEqual([(r["src"], r["dst"]) for r in rules["acls"]], [(["autogroup:member"], ["*:*"])])  # his own devices keep everything
        self.assertEqual(rules["tagOwners"], {once.TAG: ["autogroup:admin"]})

    def test_a_new_machine_gets_the_workers_login_by_the_humans_yes_alone(self):
        """31 Dec 2026: a machine was called ready without the shared database, and an agent that made the login was refused."""
        self.bad.update(rights="", key="", wide="", login="missing")
        self.use(once, workers=self.real_workers, reaches_others=lambda m: "")
        self.use(once.machine_allocator, read_registry=lambda: {"machines": [dict(BOX, name="new-Box 1", state="setup"), dict(BOX, name="home", local=True), dict(BOX, name="gone", state="off")]})
        made = []
        self.use(once.database, services=lambda: {"acme": {}, "mine": {}}, own_logins=lambda *given: (made.append(given), self.bad.update(login="")))
        self.assertIn("FAIL  new-Box 1: its agents share the database of acme: its agents can't reach", self.run_it("--check")[1])
        for typed, calls in (("", []), ("no", []), ("yes", [("acme", "newbox1", "new-Box 1", ["worker"])])):
            with mock.patch("builtins.input", return_value=typed) as asked:
                code, out = self.run_it()
            self.assertEqual((made, asked.call_count, code), (calls, 1, 0 if calls else 1), typed)
            self.assertIn("one login of its own, worker_newbox1", out)
        self.assertNotIn("database of mine", out)  # work that this machine does not take
        self.assertIn("PASS  new-Box 1: its agents share the database of acme", out)

    def test_the_try_tells_open_from_shut_on_a_real_port(self):
        def tried(port, slow=""):
            env = {**os.environ, "PORT": str(port)}
            return subprocess.run(["bash", "-c", (slow or once.TRY) % "127.0.0.1"], env=env, capture_output=True, text=True).stdout
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            self.assertEqual(tried(port), "OPEN 127.0.0.1\n")
        self.assertEqual(tried(port), "OPEN 127.0.0.1\n")  # refused: the packet arrived
        self.assertEqual(tried(port, once.TRY.replace("alarm 5", "alarm 1").replace('bash -c "', 'bash -c "sleep 3; ')), "SHUT 127.0.0.1\n")

    def test_one_pasted_key_does_every_step_of_the_tailnet(self):
        """27 Dec 2026: he stopped at a page of rules to copy into a file. One key is pasted, the rest is done here."""
        ours = json.loads(once.RULES)
        plain = {**{k: ours[k] for k in ("ssh", "nodeAttrs")}, "grants": [{"src": ["*"], "dst": ["*"], "ip": ["*"]}]}  # the text of a tailnet nobody changed
        old = {"acls": [{"action": "accept", "src": ["*"], "dst": ["*:*"]}], "ssh": [], "tagOwners": None}
        for keys, policy, sent, said in (
                (["good"], plain, ["/tailnet/-/acl", "/device/box-id/tags", "/device/box-id/key"], ""),
                (["good"], old, ["/tailnet/-/acl", "/device/box-id/tags", "/device/box-id/key"], ""),
                (["bad", "good"], plain, ["/tailnet/-/acl", "/device/box-id/tags", "/device/box-id/key"], "did not take it (401)"),
                (["good"], ours, ["/device/box-id/tags", "/device/box-id/key"], ""),  # in since an earlier sitting
                (["good"], {**ours, "acls": [{"action": "accept", "src": ["me"], "dst": ["*:22"]}]}, ["/device/box-id/key"], "rules of your own in Tailscale (tagOwners, acls)"),
                (["good"], {**plain, "groups": {"group:a": ["me"]}}, ["/device/box-id/key"], "rules of your own in Tailscale (groups)"),
                ([""], plain, [], "")):
            once.HELD.clear()
            calls = []
            def answer(ask, timeout, policy=policy, calls=calls, gone=(gone := [])):
                path = ask.full_url.removeprefix(once.TAILNET)
                if ask.headers["Authorization"] != "Bearer tskey-api-k1-good":
                    raise once.urllib.error.HTTPError(ask.full_url, 401, "", {}, None)
                if ask.get_method() == "GET":
                    return self.reply({"keys": [{"id": "k1"}, {"id": "k2"}]} if path.endswith("/keys") else policy)
                if ask.get_method() == "DELETE":
                    gone.append(path)
                    return self.reply({})
                calls.append((path, json.loads(ask.data)))
                if path.endswith("/acl"):
                    self.assertEqual(ask.headers["If-match"], "mark")
                return self.reply({})
            with mock.patch.object(once.getpass, "getpass", side_effect=[k and f"tskey-api-k1-{k}" for k in keys]) as asked, mock.patch.object(once.urllib.request, "urlopen", side_effect=answer), \
                    mock.patch.object(once, "device", return_value="box-id"), mock.patch.object(once, "settle"), \
                    mock.patch.object(once.webbrowser, "open") as page, contextlib.redirect_stdout(io.StringIO()) as out:
                once.limit(BOX)
                self.real_stop(BOX)
                once.forget_key()
            self.assertEqual((gone, once.HELD), (["/tailnet/-/keys/k1"] * (keys != [""]), {}))
            self.assertEqual(([p for p, _ in calls], asked.call_count, [c[0][0] for c in page.call_args_list]), (sent, len(keys), [once.KEYS_PAGE]), out.getvalue())
            self.assertIn(said, out.getvalue())
            self.assertNotIn("k1-", out.getvalue())
            self.assertEqual([b for p, b in calls if p.endswith("/tags")], [{"tags": [once.TAG]}] * ("/device/box-id/tags" in sent))
            self.assertEqual([b for p, b in calls if p.endswith("/key")], [{"keyExpiryDisabled": True}] * bool(sent))
        seen = iter(["not yet", "not yet", ""])
        with mock.patch.object(once.time, "sleep") as slept:
            once.settle(lambda: next(seen))
            self.assertEqual(slept.call_count, 2)
            once.settle(lambda: "never", tries=3)
        self.assertEqual(slept.call_count, 5)

    @staticmethod
    def reply(value):
        return contextlib.nullcontext(mock.Mock(status=200, headers={"ETag": "mark"}, read=lambda: json.dumps(value).encode()))

    def test_every_device_that_is_on_is_tried_by_its_address(self):
        phone = {"HostName": "localhost", "TailscaleIPs": ["100.2.2.2"], "Online": True, "DNSName": "phone.x.ts.net."}
        status = {"Self": {"HostName": "mine", "TailscaleIPs": ["100.9.9.9"], "Online": True},
                  "Peer": {"a": phone, "b": {**phone, "TailscaleIPs": ["100.3.3.3"], "DNSName": "tablet.x.ts.net."}, "c": {**phone, "TailscaleIPs": ["100.4.4.4"], "Online": False}}}
        with mock.patch.object(login_ends, "answer", return_value=status), mock.patch.object(login_ends, "tailscale", return_value="x"):
            self.assertEqual(self.real_devices(), {"100.9.9.9": "this computer", "100.2.2.2": "phone", "100.3.3.3": "tablet"})

    def test_a_new_key_goes_to_each_machine_that_held_the_old_one_and_a_silent_one_is_named(self):
        self.use(once, project_name=lambda p: "the config's own")
        for code, words in ((0, "box: it has the new token too"), (255, "box does not answer"), (1, "")):
            sent = []
            def ssh(m, c, send=None, code=code, sent=sent):
                sent.append(send) if send else None
                return subprocess.CompletedProcess([], 0 if send else code, "", "")
            self.use(once, ssh=ssh)
            self.use(once.database.account, key=lambda p: "sbp-made-up")
            self.bad["wide"] = ""
            with mock.patch("builtins.input", side_effect=AssertionError), mock.patch.object(once.webbrowser, "open"), mock.patch.object(once.subprocess, "run") as ran, contextlib.redirect_stdout(io.StringIO()) as out:
                self.real_narrow("acme")
            self.assertEqual((ran.call_args[0][0][-2:], login_ends.key_file("acme").read_text(), sent), (["key", "acme"], "", ["sbp-made-up"] * (code == 0)))
            self.assertIn(words, out.getvalue())
            self.assertNotIn("made-up", out.getvalue())
            self.assertEqual("box" in out.getvalue(), code != 1)
        # A key that was not taken leaves the date of the old one.
        self.bad["wide"] = "the key here opens 5 other projects"
        with mock.patch("builtins.input", side_effect=AssertionError), mock.patch.object(once.webbrowser, "open") as page, mock.patch.object(once.subprocess, "run"), contextlib.redirect_stdout(io.StringIO()):
            self.real_narrow("acme")
        self.assertEqual((login_ends.key_file("acme").read_text(), page.call_args[0][0]), ("", once.database.TOKENS))
        with mock.patch.object(login_ends.boundaries, "profiles", return_value=["acme", "none"]):
            self.assertEqual([r["ends"] for r in login_ends.database_keys()], [None])
            login_ends.key_file("acme").write_text("2027-12-26")
            self.assertEqual([r["ends"] for r in login_ends.database_keys()], ["2027-12-26T00:00:00Z"])

    def test_the_project_is_named_right_with_a_dead_key_too(self):
        """27 Dec 2026: with a dead key the sitting named a project that does not exist."""
        for answer, said in ((mock.Mock(return_value={"name": "mine"}), "mine"), (mock.Mock(side_effect=once.database.Stop("401")), "dotagents (its page: https://supabase.com/dashboard/project/abc)")):
            with mock.patch.object(once.database.account, "api", answer), mock.patch.object(once.database, "ref_of", return_value="abc"):
                self.assertEqual(once.project_name("acme"), said)

    def test_a_key_that_is_known_to_open_more_is_a_step_and_no_pass(self):
        """27 Dec 2026: the sitting said PASS for a key that opened other projects, as the look at it had been left out."""
        with mock.patch.object(once.database, "part_key", side_effect=once.database.Wide("NOT FINISHED: the key opens 3 other projects; the owner's one sitting ends it")):
            self.assertEqual(self.real_wide("personal"), "the key opens 3 other projects")
        with mock.patch.object(once.database, "part_key", side_effect=once.database.Skip("no Supabase key on this machine")):
            self.assertEqual(self.real_wide("personal"), "")

    def test_the_words_of_a_wide_key_and_the_page_of_a_key_that_ends(self):
        for failed, said in ((None, ""), (once.database.Skip("no key"), ""), (once.database.Stop("opens 5 others"), "opens 5 others")):
            with mock.patch.object(once.database, "part_key", side_effect=failed):
                self.assertEqual(self.real_wide("acme"), said)

    def test_a_step_that_breaks_never_ends_the_sitting(self):
        self.use(once, give_rights=mock.Mock(side_effect=OSError("gone")))
        code, said = self.run_it()
        self.assertEqual((code, self.did), (1, ["key", "wide"]), said)
        self.assertIn("This step broke (OSError: gone)", said)

    def test_a_password_can_be_typed_on_the_other_machine(self):
        with mock.patch.object(once.machine_allocator, "ssh_argv", return_value=["ssh", "-oBatchMode=yes", "ann@box"]), mock.patch.object(once.subprocess, "run") as ran:
            self.real_ssh(BOX, "true", tty=True)
        self.assertEqual(ran.call_args[0][0], ["ssh", "-oBatchMode=no", "-t", "ann@box", "true"])

    def test_only_other_ready_machines_get_the_rights(self):
        rows = [dict(BOX, name="mine", local=True), BOX, dict(BOX, name="off", state="planned"), {"name": "bare", "state": "ready"}]
        with mock.patch.object(once.machine_allocator, "read_registry", return_value={"machines": rows}):
            self.assertEqual([m["name"] for m in self.real_workers()], ["box"])

    def test_only_a_person_in_a_terminal_changes_anything(self):
        for tty, agent in ((False, False), (True, True)):
            with mock.patch.object(once.nightly_landing, "agent_here", return_value=agent):
                self.assertEqual(self.run_it(tty=tty)[0], 2)
        self.assertEqual(self.did, [])

    def test_the_check_changes_nothing_and_names_each_missing_step(self):
        code, said = self.run_it("--check", tty=False)
        self.assertEqual((code, said.count("FAIL"), self.did), (1, 3, []), said)
        self.use(once, by_hand=lambda: ([], ["config-update/by-hand-x: no recorded pass"]))
        said = self.run_it("--check", tty=False)[1]
        self.assertNotIn("guards", said)
        self.assertIn("for the agents: config-update/by-hand-x: no recorded pass", said)
        self.assertIn("ends on 2027-05-29", said)

    def test_each_step_once_then_never_again(self):
        code, said = self.run_it()
        self.assertEqual((code, self.did, said.count("PASS")), (0, ["rights", "key", "wide"], 7), said)
        self.did.clear()
        self.assertEqual((self.run_it()[0], self.did), (0, []))

    def test_a_step_that_failed_or_cannot_be_read_is_said_and_the_others_go_on(self):
        self.use(once, stop_the_end=lambda m: self.did.append("key"), rights_missing=mock.Mock(side_effect=OSError))
        self.use(once, give_rights=lambda m: None)
        code, said = self.run_it()
        self.assertEqual((code, self.did), (1, ["key", "wide"]), said)
        self.assertIn("Not done yet: its key ends on", said)
        self.assertIn("not read: OSError", said)

    def test_the_rule_counts_only_after_visudo_read_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            for tool, body in (("sudo", 'echo "sudo $*" >> "$LOG"; [ "$1" != -n ] || exit "${STILL:-0}"; [ "$1" != -k ] || exit 0; [ "$1" != -v ] || exit "${WRONG:-0}"; exec "$@"'),
                               ("visudo", 'echo x >> "$LOG.n"; [ "$(grep -c x "$LOG.n")" != "${BAD:-0}" ]')):
                Path(tmp, tool).write_text("#!/bin/sh\n" + body + "\n")
                Path(tmp, tool).chmod(0o755)
            script = once.RIGHTS.replace("/etc/sudoers.d", tmp)
            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "LOG": f"{tmp}/log"}
            wrong = subprocess.run(["sh", "-c", script], env={**env, "WRONG": "1"}, capture_output=True, text=True)
            self.assertEqual((wrong.returncode, "not the password" in wrong.stdout, Path(tmp, "90-agent-all").exists()), (1, True, False), wrong.stdout)
            for bad, words in (("1", "another file of sudo is broken"), ("2", "the rule was not valid"), ("3", "Taken back")):  # before, on the new file, after
                Path(tmp, "log.n").unlink(missing_ok=True)
                got = subprocess.run(["sh", "-c", script], env={**env, "BAD": bad}, capture_output=True, text=True)
                self.assertEqual((got.returncode, words in got.stdout, Path(tmp, "90-agent-all").exists(), Path(tmp, ".90-agent-all.new").exists()), (1, True, False, False), got.stdout + got.stderr)
            Path(tmp, "log.n").unlink()
            self.assertEqual(subprocess.run(["sh", "-c", script], env={**env, "STILL": "1"}, capture_output=True).returncode, 1)  # it says so when sudo still asks
            Path(tmp, "log.n").unlink()
            good = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)
            rule = Path(tmp, "90-agent-all")
            self.assertEqual((good.returncode, rule.read_text().split()[1:]), (0, ["ALL=(ALL)", "NOPASSWD:", "ALL"]), good.stderr)
            self.assertEqual(rule.stat().st_mode & 0o777, 0o440)


class Ends(unittest.TestCase):
    def test_each_login_with_its_end_and_a_failed_reading_is_no_silence(self):
        def answer(argv, env=None):
            if argv[0] == "claude":
                return {"loggedIn": True, "loginExpiresAt": "2027-01-14T15:01:55Z", "email": "ann@acme.example"}
            if argv[0] == "/x/tailscale":
                return {"BackendState": "NeedsLogin", "Self": {"KeyExpiry": "2027-02-05T00:00:00Z"}}
            raise OSError
        with mock.patch.object(login_ends, "answer", side_effect=answer), mock.patch.object(login_ends.boundaries, "claude_homes", return_value=["/none"]), \
                mock.patch.object(login_ends.shutil, "which", return_value="/x/tailscale"), mock.patch.object(login_ends, "MACS_APP", "/bin/ls"), mock.patch.object(login_ends.boundaries, "profiles", return_value=[]), contextlib.redirect_stdout(io.StringIO()) as out:
            code = login_ends.main(["list", "--json"])
        got = json.loads(out.getvalue())
        self.assertEqual((code, [r["ends"] for r in got["logins"]], got["lost"]), (1, ["2027-01-11T15:01:55Z", None], ["tailscale: OSError"]))  # the app's own answer failed
        self.assertEqual((got["logins"][1]["now"], "command line" in got["logins"][1]["what"]), ("not signed in", True))
        self.assertNotIn("ann@", out.getvalue())
        homes = {"/": {"loggedIn": False}, "/tmp": {"loggedIn": True}}
        with mock.patch.object(login_ends, "answer", side_effect=lambda argv, env=None: homes.get(env.get("CLAUDE_CONFIG_DIR"), {"loggedIn": True, "loginExpiresAt": "2027-01-14"})), \
                mock.patch.object(login_ends.boundaries, "claude_homes", return_value=["/", "/tmp"]), mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR="/"):
            self.assertEqual([(r["ends"], r.get("now")) for r in login_ends.claude_logins()], [("2027-01-11T00:00:00Z", None), (None, "not signed in"), (None, "no end date given")])


class Ended(unittest.TestCase):
    def test_a_login_that_is_gone_is_known_for_three_hours_and_a_missing_reading_says_nothing(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, AGENT_MACHINE_HEALTH_STATE=folder):
            self.assertEqual(login_ends.signed_out(1000), {})
            row = lambda *said: {"at": 1000, "auth": {"alerts": list(said)}}  # noqa: E731
            Path(folder, "latest.json").write_text(json.dumps({
                "box": row("Claude Code on box: logged out of the subscription. Fix: sign in."), "two": row(),
                "three": row("Codex on three: signed in with an API key, not the ChatGPT subscription."), "broken": 1}))
            self.assertEqual(login_ends.signed_out(1000), {"box": {"claude"}})
            self.assertEqual(login_ends.signed_out(1000 + 4 * 3600), {})


if __name__ == "__main__":
    unittest.main()
