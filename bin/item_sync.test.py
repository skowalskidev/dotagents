#!/usr/bin/env python3
"""bin/item_sync.py on a real empty Postgres: changes go both ways, none is lost, and an item with the work of another profile stays here."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("setup_test", HERE / "config_db_setup.test.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
import auditor  # noqa: E402
import boundaries  # noqa: E402
import item_sync as items  # noqa: E402
import record_sync as records  # noqa: E402

IDENTITY = {"profiles": {
    "personal": {"label": "Personal", "class": "personal", "owner": True, "emails": ["me@example.com"]},
    "acme": {"label": "Acme", "class": "work", "match": ["Acme-Inc"], "emails": ["me@acme.example"]}},
    "privateNames": ["Quintessa"], "ticketUrls": {"ACM": "https://example.com/ACM"}}


def forget():
    for part in (boundaries.foreign_names, boundaries.folder_profile, boundaries._other_homes, boundaries._as_config, boundaries._work_signs, items._side, items._why, items._chats, items.chat_folder):
        part.cache_clear()


class Merge(unittest.TestCase):
    def test_both_sides_keep_their_changes_and_mine_wins_one_field(self):
        was = {"state": "queued", "note": "a", "old": 1}
        self.assertEqual(items.merge(was, {"state": "running", "note": "a", "new": 2}, {"state": "paused", "note": "b", "old": 1}),
                         {"state": "running", "note": "b", "new": 2})


class Names(unittest.TestCase):
    def test_a_sign_for_a_new_line_hides_no_name_and_no_key(self):
        """27 Dec 2026: in JSON text the sign for a new line runs into the next word, so a name at the start of a line was not seen."""
        with tempfile.TemporaryDirectory() as tmp:
            place = Path(tmp) / "identity.json"
            place.write_text(json.dumps(IDENTITY))
            with mock.patch.dict(os.environ, AGENT_IDENTITY_FILE=str(place)):
                forget()
                try:
                    with mock.patch.object(boundaries, "folder_profile", return_value="personal"):
                        for sign in ("\n", "\t", "\r\n", " ", "\u2014"):
                            for name in ("Acme-Inc", "Quintessa", "ACM-12", "PR 1234", "#1234"):
                                for text in (f"fix{sign}{name}", json.dumps({"note": f"fix{sign}{name}"})):
                                    self.assertNotEqual(items.why_not("asklist", "clause/C1", {"ask": text}, "personal"), "", repr(text))
                            self.assertEqual(items.why_not("asklist", "clause/C1", {"ask": f"fix{sign}key " + "ghp_" + "Ab1" * 12}, "personal"), "key")
                            self.assertEqual(items.why_not("asklist", "clause/C1", {"ask": f"fix{sign}my own thing"}, "personal"), "")
                finally:
                    forget()


class Items(type("Ready", (base.Real,), {name: None for name in dir(base.Real) if name.startswith("test_")})):  # its database, not its tests
    def setUp(self):
        super().setUp()
        base.call(*base.SETUP)
        self.homes = {}
        for machine in ("one", "two"):
            home = self.tmp / f"{self.id()}-{machine}"
            for name, remote in (("mine", "me/mine"), ("theirs", "Acme-Inc/shop")):
                (home / name / ".context").mkdir(parents=True)
                subprocess.run(["git", "init", "-q", str(home / name)], check=True)
                subprocess.run(["git", "-C", str(home / name), "remote", "add", "origin", f"git@example.com:{remote}.git"], check=True)
            (home / "identity.json").write_text(json.dumps(IDENTITY))
            (home / "machines.json").write_text(json.dumps({"machines": [{"name": "acme-box"}]}))
            self.homes[machine] = home

    @contextlib.contextmanager
    def on(self, machine):
        home = self.homes[machine]
        with mock.patch.dict(os.environ, HOME=str(home), CONFIG_DB_MACHINE=f"{machine}-{self._testMethodName}", CONFIG_DB_STATE=str(home / "state"), AGENT_IDENTITY_FILE=str(home / "identity.json"),
                             AGENT_MACHINE_REGISTRY=str(home / "machines.json"), AGENT_OUTCOME_STATE=str(home / "outcomes.json")), \
                mock.patch.object(auditor, "STATE", home / "asks"), mock.patch.object(records, "shared", return_value=[str((home / "mine").resolve())]):
            forget()
            yield home
        forget()

    def row(self, home, label, folder="mine", **more):
        return dict(label=label, state="queued", cwd=str(home / folder), brief="build it", **more)

    def test_only_a_clear_item_goes_out_and_the_rest_is_counted(self):
        with self.on("one") as home:
            rows = [self.row(home, "a", project_key="0" * 64), self.row(home, "machine", note="runs on acme-box"),
                    self.row(home, "work", "theirs"), self.row(home, "names-work", note="like the Acme-Inc shop"), self.row(home, "person", note="ask Quintessa"),
                    self.row(home, "ticket", note="see ACM-12"), self.row(home, "pull", note="after #2345"),
                    self.row(home, "secret", note="password: hunter2x"), dict(label="no-folder", state="queued")]
            (home / "parked.json").write_text(json.dumps(rows))
            self.assertEqual(items.sort()["queue"], {"personal": 2, "acme": 1, "unclear": 5, "key": 1})
            self.assertEqual(items.run("personal")["queue"], (2, 0, 0))
            self.assertEqual(items.check("personal")["queue"], (2, 0, 0, 0, 7))
            self.assertEqual(json.loads((home / "parked.json").read_text()), rows)
            # The same planted names in a line of the record files: the sorter is asked before a line is sent.
            self.assertEqual([records.private(json.dumps({"id": "x", "note": n}), "personal") for n in ("Acme-Inc shop", "ask Quintessa", "on acme-box", "plain")],
                             [True, True, False, False])

    def test_a_row_that_runs_on_a_server_goes_out_and_only_our_own_digest_skips_the_key_test(self):
        """28 Dec 2026: rows with a folder under /home of a server stayed in the file, so no other machine saw what ran."""
        with self.on("one") as home:
            (home / "machines.json").write_text(json.dumps({"machines": [{"name": "box", "audit": {"home": "/home/ann"}}]}))
            far = dict(state="running", brief="build it")
            (home / "parked.json").write_text(json.dumps([
                dict(far, label="server", cwd="/home/ann/mine", boundary="personal", project_origin="git@example.com:me/mine.git"),
                dict(far, label="server-bare", cwd="/home/ann/mine", boundary="personal"),  # no origin: the folder here does not speak for it
                dict(far, label="server-work", cwd="/home/ann/worktrees/x", boundary="work", project_origin="git@example.com:Acme-Inc/shop.git"),
                self.row(home, "planted", project_key="password: hunter2x"), self.row(home, "id", source_id="0" * 64 + "/password: hunter2x"),
                self.row(home, "digests", project_key="a1" * 32, source_id="b2" * 32 + "/pr/501")]))
            self.assertEqual(items.sort()["queue"], {"personal": 2, "acme": 1, "unclear": 1, "key": 2})
            self.assertEqual(items.run("personal")["queue"], (2, 0, 0))
            login = items.db.login_for("personal", "hook")
            there = {r["key"]: r["id"] for r in items.after("personal", login, "queue", 0)}
        with self.on("two"):  # the digest of a row of another machine is no key either
            items.change("personal", there["digests"], {"priority": "high"})
            with self.assertRaises(items.Stop):
                items.change("personal", there["digests"], {"note": "password: hunter2x"})

    def test_an_ask_names_its_folder(self):
        folder = items.FILES["asklist"].folder
        self.assertEqual([folder("clause/C1", {"ask": "x"}), folder("verdicts/k", {"value": {"root": "/a"}}), folder("lists/k", {"value": {"asks": []}}), folder("told/k", {"value": 5})],
                         [str(items.ROOT), "/a", "", ""], "the wishes about the config are the config's own")

    def test_changes_go_both_ways_and_none_is_lost(self):
        with self.on("one") as home:
            (home / "parked.json").write_text(json.dumps([self.row(home, "a"), self.row(home, "b")]))
            (home / "outcomes.json").write_text(json.dumps({"p1": {"root": str(home / "mine"), "state": "pending"}}))
            (home / "asks").mkdir()
            (home / "asks/clauses.json").write_text(json.dumps({"c1": {"root": str(home / "mine"), "state": "live"}}))
            (home / "mine/.context/plan.md").write_text("step 1\n")
            self.assertEqual({k: v[0] for k, v in items.run("personal").items()}, {"queue": 2, "promise": 1, "asklist": 1, "note": 1})
            self.assertEqual({k: v[0] for k, v in items.run("personal").items()}, dict.fromkeys(items.STORES, 0))
            mine = records.me()
            login = items.db.login_for("personal", "hook")
            there = {(s, r["key"]): r for s in items.STORES for r in items.after("personal", login, s, 0) if r["home"] == mine}
        with self.on("two"):  # another machine changes a row it does not own
            self.assertEqual(items.change("personal", there["queue", "a"]["id"], {"priority": "high", "state": "paused"}), mine)
            items.change("personal", there["note", "me/mine/plan.md"]["id"], {"text": "step 2\n"})
        with self.on("one") as home:
            rows = json.loads((home / "parked.json").read_text())
            rows[0]["state"] = "running"  # the same field, meanwhile
            (home / "parked.json").write_text(json.dumps(rows[:1]))  # and b left the file
            self.assertEqual(items.run("personal")["queue"], (2, 1, 1))
            now = json.loads((home / "parked.json").read_text())
            self.assertEqual([(r["label"], r["state"], r["priority"]) for r in now], [("a", "running", "high")])
            self.assertEqual((home / "mine/.context/plan.md").read_text(), "step 2\n")
            self.assertEqual([sum(row[1:4]) for row in items.check("personal").values()], [0, 0, 0, 0])
            gone = {r["key"]: r["gone"] for r in items.after("personal", login, "queue", 0) if r["home"] == mine}
            self.assertEqual(gone, {"a": False, "b": True})

    def test_a_note_goes_to_the_profile_of_its_folder_only(self):
        with self.on("one") as home, mock.patch.object(records, "shared", return_value=[str((home / n).resolve()) for n in ("mine", "theirs")]):
            for name, text in (("mine", "step 1"), ("theirs", "step 2")):
                (home / name / ".context/plan.md").write_text(text)
            (home / "theirs/.context/secret.md").write_text("password: hunter2x")
            (home / "theirs/.context/both.md").write_text("like me/mine, for me@example.com")
            self.assertEqual(items.sort()["note"], {"personal": 1, "acme": 1, "key": 1, "unclear": 1})
            why = {k: (items.why_not("note", k, b, "acme"), items.why_not("note", k, b, "personal")) for k, b in items.FILES["note"].read().items()}
            self.assertEqual([k for k, (work, _) in why.items() if not work], ["acme-inc/shop/plan.md"], "a work note goes to the work database, its secret and a mixed one stay")
            self.assertEqual([k for k, (_, own) in why.items() if not own], ["me/mine/plan.md"], "and no work note to the personal one")

    def test_a_report_without_a_folder_goes_by_what_it_names(self):
        with self.on("one") as home:
            for part, name, text in (("worker-reports", "ticket.md", "ACM-12 is done"), ("resume-notes", "back.md", "go on in Acme-Inc/shop"),
                                     ("briefs", "nobody.md", "count the files"), ("worker-reports", "mixed.md", "ACM-12, for me@example.com"),
                                     ("worker-reports", "secret.md", "ACM-12 password: hunter2x")):
                (home / ".local/state/agents" / part).mkdir(parents=True, exist_ok=True)
                (home / ".local/state/agents" / part / name).write_text(text)
            pages = {k: b for k, b in items.FILES["note"].read().items() if "part" in b}
            self.assertEqual({k: items.why_not("note", k, b, "acme") for k, b in pages.items()},
                             {"worker-reports/ticket.md": "", "resume-notes/back.md": "", "briefs/nobody.md": "unclear", "worker-reports/mixed.md": "unclear",
                              "worker-reports/secret.md": "key"})
            self.assertTrue(all(items.why_not("note", k, b, "personal") for k, b in pages.items()), "and none to the personal one")
            with items.FILES["note"].change() as rows:
                rows["worker-reports/ticket.md"]["text"] = "ACM-12 is live"
            self.assertEqual((home / ".local/state/agents/worker-reports/ticket.md").read_text(), "ACM-12 is live")

    def lead_page(self, home, name, profile, folder, note=""):
        page = home / ".local/state/agents/resume-notes" / name
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(f"role: sub-orchestrator\nprofile: {profile}\nmachine: {records.me()}\naddress: t4\nchat: c1\nfolder: {folder}\n\n{note}")
        return page

    def test_the_page_of_a_lead_goes_to_the_database_of_its_login_and_to_no_other(self):
        with self.on("one") as home:
            self.lead_page(home, "acme-lead.md", "acme", home / "theirs", "go on with ACM-12")
            self.lead_page(home, "personal-lead.md", "personal", home / "mine", "water the plants")
            self.lead_page(home, "mixed.md", "personal", home / "mine", "go on with ACM-12")
            self.lead_page(home, "for-acme-from-my-folder.md", "acme", home / "mine", "go on with ACM-12")
            self.lead_page(home, "key.md", "personal", home / "mine", "password: hunter2x")
            pages = {k.partition("/")[2]: (k, b) for k, b in items.FILES["note"].read().items() if "part" in b}
            got = {name: [p for p in ("acme", "personal") if not items.why_not("note", *row, p)] for name, row in pages.items()}
            self.assertEqual(got, {"acme-lead.md": ["acme"], "personal-lead.md": ["personal"], "mixed.md": [], "for-acme-from-my-folder.md": ["acme"], "key.md": []})

    def test_a_lead_goes_on_elsewhere_from_its_page_and_its_machine_hears_it_later(self):
        import tab_resume
        name = "personal-sub-orchestrator-shop.md"
        with self.on("one") as home:
            page = self.lead_page(home, name, "personal", home / "mine", "the third shelf is next")
            items.run("personal", ["note"])
            with self.assertRaises(SystemExit):
                tab_resume.shared_page("sub-orchestrator", "project", "shop", "personal")  # its own page is no other machine's
        with self.on("two"):
            row, said = tab_resume.shared_page("sub-orchestrator", "project", "shop", "personal")
            self.assertIn("the third shelf is next", said)
            tab_resume.moved("personal", row, "t9")
        with self.on("one"):
            items.run("personal", ["note"])
            head = tab_resume.head_of(page.read_text())
            self.assertTrue(head["moved"].startswith("t9 on two-"))
            self.assertEqual(tab_resume.missing([page], [dict(address="t4", state="finished", reason="stopped_by_restart")], records.me()), [])

    def test_a_row_that_changes_between_the_two_readings_is_no_difference(self):
        with self.on("one") as home:
            path, real, late = home / "parked.json", items.after, []
            path.write_text(json.dumps([self.row(home, "a")]))
            items.run("personal", ("queue",))

            def then_changed(*args):
                yield from real(*args)
                if args[2] == "queue" and not late:
                    late.append(path.write_text(json.dumps([self.row(home, "a", priority="high")])))
                    items.run("personal", ("queue",))
            with mock.patch.object(items, "after", then_changed):
                self.assertEqual(items.check("personal")["queue"], (1, 0, 0, 0, 0))
            path.write_text(json.dumps([self.row(home, "a", priority="low")]))
            self.assertEqual(items.check("personal")["queue"], (0, 1, 0, 0, 0), "a real difference is still counted")

    def test_a_missing_broken_or_suddenly_empty_file_says_nothing(self):
        with self.on("one") as home:
            path = home / "parked.json"
            path.write_text(json.dumps([self.row(home, str(n)) for n in range(30)]))
            items.run("personal")
            for text, stops in (("{half", True), ("[]", True), (None, False)):
                path.unlink() if text is None else path.write_text(text)
                with self.assertRaises(ValueError) if stops else contextlib.nullcontext():
                    items.run("personal")
            there = [r for r in items.after("personal", items.db.login_for("personal", "hook"), "queue", 0) if r["home"] == records.me()]
            self.assertEqual((len(there), any(r["gone"] for r in there)), (30, False))
            path.write_text(json.dumps([self.row(home, "new")]))  # the first entry after the loss: every item comes back
            self.assertEqual(items.run("personal")["queue"], (1, 30, 0))
            self.assertEqual(len(json.loads(path.read_text())), 31)
            path.write_text("[]")
            self.assertRaises(ValueError, items.run, "personal")
            self.assertRaises(ValueError, items.run, "personal")  # it says so every time, until `on` takes the file as it is
            self.assertEqual(items.run("personal", as_it_is=True)["queue"], (31, 0, 0))

    def test_an_item_taken_out_after_a_lost_answer_stays_out(self):
        with self.on("one") as home:
            path, real = home / "parked.json", items.put
            path.write_text(json.dumps([self.row(home, "a"), self.row(home, "b")]))

            def lost(*args):
                real(*args)
                raise items.Stop("the answer was lost")
            with mock.patch.object(items, "put", lost):
                self.assertRaises(ValueError, items.run, "personal", ("queue",))
            path.write_text(json.dumps([self.row(home, "a")]))
            items.run("personal", ("queue",))
            self.assertEqual([r["label"] for r in json.loads(path.read_text())], ["a"])
            self.assertEqual({r["key"]: r["gone"] for r in items.after("personal", items.db.login_for("personal", "hook"), "queue", 0)
                              if r["home"] == records.me()}, {"a": False, "b": True})

    def test_a_row_put_back_before_the_next_pass_stays(self):
        """Taken out, sent as gone and put back unchanged: the next pass read its own "gone" back and took it out of the file again."""
        with self.on("one") as home:
            path, both = home / "parked.json", [self.row(home, "a"), self.row(home, "b")]
            for rows in (both, both[1:], both):
                path.write_text(json.dumps(rows))
                items.run("personal", ("queue",))
            self.assertEqual(sorted(r["label"] for r in json.loads(path.read_text())), ["a", "b"])
            there = items.after("personal", items.db.login_for("personal", "hook"), "queue", 0)
            self.assertEqual({r["key"]: r["gone"] for r in there if r["home"] == records.me()}, {"a": False, "b": False})

    def test_the_file_is_free_while_its_items_are_judged(self):
        import fcntl
        judged = []
        with self.on("one") as home:
            rows = {f"p{n}": {"root": str(home / "mine"), "state": "pending"} for n in range(3)}
            (home / "outcomes.json").write_text(json.dumps(rows))
            real = items._side

            def side(text, folder, *placed):
                with open(home / "outcomes.lock", "a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises while the pass itself holds the file
                judged.append(text)
                return real(text, folder, *placed)
            with mock.patch.object(items, "_side", side):
                self.assertEqual(items.run("personal", ("promise",))["promise"], (3, 0, 0))
                self.assertEqual(len(judged), 3)
                rows["p1"]["state"] = "observed"
                (home / "outcomes.json").write_text(json.dumps(rows))
                self.assertEqual(items.run("personal", ("promise",))["promise"], (1, 0, 0))
            self.assertEqual(len(judged), 4, "an item that is as it was sent is not judged again")

    def test_a_row_is_read_once_also_when_nothing_is_sent(self):
        """29 Dec 2026: a pass with nothing to send kept no place, so each one read the same 2,300 rows again, 440 MB an hour."""
        def passes(count):
            got, ask = [], records.ask
            def counted(profile, login, call, **kw):
                rows = ask(profile, login, call, **kw)
                got.extend([x for row in rows for x in (row["rows"] if "rows" in row else [row])] if "item_after" in call else [])
                return rows
            with mock.patch.object(records, "ask", counted):
                for _ in range(count):
                    items.run("personal", ("queue",))
            return len(got)
        with self.on("one") as home:
            (home / "parked.json").write_text(json.dumps([self.row(home, name) for name in "abc"]))
            self.assertGreaterEqual(passes(2), 3)  # sends them, then reads its own rows back
            self.assertEqual(passes(2), 0, "its own rows")
        with self.on("two") as home:
            (home / "parked.json").write_text("[]")
            self.assertGreaterEqual(passes(1), 3)
            self.assertEqual(passes(2), 0, "the rows of another machine")
            row, = (r for r in items.after("personal", items.db.login_for("personal", "hook"), "queue", 0) if r["key"] == "a" and r["home"].startswith("one-"))
            items.change("personal", row["id"], {"priority": "high"})
            self.assertEqual(passes(2), 1, "a change is read, once")
        with self.on("one") as home:
            items.run("personal", ("queue",))
            self.assertEqual([r.get("priority") for r in json.loads((home / "parked.json").read_text())], ["high", None, None])

    def read_since(self, mark):
        """The sizes of the answers this machine got since `mark` lines of its traffic."""
        return [size for size, _, _ in items.db.reads("personal", 0)][mark:]

    def mark(self):
        return len(self.read_since(0))

    def test_what_this_machine_holds_is_not_sent_to_it_again(self):
        """29 Dec 2026: each change of a promised result came back with the next pass, 436 MB a day for one machine."""
        with self.on("one") as home:
            rows = [self.row(home, name, note="x" * 100_000) for name in "ab"]
            (home / "parked.json").write_text(json.dumps(rows))
            items.run("personal", ("queue",))
            before = self.mark()
            items.run("personal", ("queue",))  # reads its own two rows back
            self.assertLess(sum(self.read_since(before)), 5_000)
            before = self.mark()
            self.assertEqual(items.check("personal")["queue"], (2, 0, 0, 0, 0))
            self.assertLess(sum(self.read_since(before)), 5_000, "the check compares with what it holds at the same revision")
            self.assertEqual(json.loads((home / "parked.json").read_text()), rows)
            login = items.db.login_for("personal", "hook")
            row, = (r for r in items.after("personal", login, "queue", 0) if r["key"] == "a")
        with self.on("two"):
            items.change("personal", row["id"], {"priority": "high"})  # a revision this machine does not hold comes whole
        with self.on("one") as home:
            before = self.mark()
            self.assertEqual(items.run("personal", ("queue",))["queue"], (0, 1, 0))
            self.assertGreater(sum(self.read_since(before)), 100_000)
            self.assertEqual([(r.get("priority"), len(r["note"])) for r in json.loads((home / "parked.json").read_text())], [("high", 100_000), (None, 100_000)])

    def test_the_check_sees_a_body_damaged_in_the_database(self):
        """A body that changed at the same revision was compared with this machine's own copy of it and read "the same"."""
        with self.on("one") as home:
            (home / "parked.json").write_text(json.dumps([self.row(home, "a"), self.row(home, "b")]))
            items.run("personal", ("queue",))
            items.run("personal", ("queue",))
            self.assertEqual(items.check("personal")["queue"], (2, 0, 0, 0, 0))
            done = self.owner("""update config.item set body = jsonb_set(body, '{brief}', '"damaged"') where key = 'a'""", "-At")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(items.check("personal")["queue"], (1, 1, 0, 0, 0))

    def test_after_the_look_for_all_a_pass_asks_only_to_send(self):
        """31 Dec 2026: 122 passes an hour looked for news in a connection each, and 75 had something to send."""
        with self.on("one") as home, mock.patch.object(items, "poke") as started:
            (home / "parked.json").write_text(json.dumps([self.row(home, "a")]))
            items.look_ahead("personal")
            started.reset_mock()  # the first look here knows of no list
            self.assertEqual(items.run("personal", ("queue",))["queue"], (1, 0, 0))
            before = self.mark()
            items.look_ahead("personal")
            self.assertEqual((len(self.read_since(before)), sum(self.read_since(before)) < 300, started.call_count), (1, True, 0), "its own change was read back when it went out")
            self.assertEqual(items.run("personal", ("queue",))["queue"], (0, 0, 0))
            self.assertEqual(len(self.read_since(before)), 1, "nothing to send, nothing asked")
            (home / "parked.json").write_text(json.dumps([self.row(home, "a"), self.row(home, "b")]))
            self.assertEqual(items.run("personal", ("queue",))["queue"], (1, 0, 0))
            self.assertEqual(len(self.read_since(before)), 3, "sent, and read back")
            row, = (r for r in items.after("personal", items.db.login_for("personal", "hook"), "queue", 0) if r["key"] == "a")
        with self.on("two"):
            items.change("personal", row["id"], {"priority": "high"})
        with self.on("one") as home, mock.patch.object(items, "poke") as started:
            for _ in range(3):
                items.look_ahead("personal")
            started.assert_called_once_with(hourly=True)  # for each change, not for each look
            self.assertEqual(items.run("personal", ("queue",))["queue"], (0, 1, 0), "a pass that did not follow asks")
            self.assertEqual([r.get("priority") for r in json.loads((home / "parked.json").read_text())], ["high", None])
            items.look_ahead("personal")
            before = self.mark()
            with mock.patch.object(items.time, "time", return_value=items.time.time() + items.LOOKED_S):
                items.run("personal", ("queue",))
            self.assertEqual(len(self.read_since(before)), 1, "an old look counts for nothing")

    def test_a_list_nobody_wrote_is_not_read_and_what_stays_is_judged_once(self):
        """31 Dec 2026: 262 passes an hour judged the same 12,000 rows anew, 7 s of processor time each, and most had nothing to do."""
        import work_queue
        with self.on("one") as home:
            def write(**notes):
                (home / "parked.json").write_text(json.dumps([self.row(home, "goes")] + [self.row(home, k, "theirs", note=v) for k, v in notes.items()]))

            def judged():
                with mock.patch.object(items, "why_not", wraps=items.why_not) as asked:
                    self.assertEqual(items.run("personal")["queue"], (0, 0, 0))
                return {call.args[1] for call in asked.call_args_list if call.args[0] == "queue"}
            write(work="1", other="1")
            self.assertEqual(items.run("personal")["queue"], (1, 0, 0))
            with mock.patch.object(items.Queue, "read", side_effect=AssertionError("read")):
                self.assertEqual(judged(), set())
            write(work="2", other="1")
            with mock.patch.object(work_queue, "queue_lock", side_effect=AssertionError("locked")):
                self.assertEqual(judged(), {"work"}, "only the row that changed, and nobody waits for the lock")
            with mock.patch.object(items, "RULES", [home / "identity.json"]):
                self.assertEqual(judged(), {"work", "other"}, "another rule judges anew")
            self.assertEqual(judged(), {"work", "other"})
            with mock.patch.object(items.time, "time", return_value=items.time.time() + items.WHOLE_S):
                self.assertEqual(judged(), {"work", "other"}, "and so does each hour")
            row, = (r for r in items.after("personal", items.db.login_for("personal", "hook"), "queue", 0) if r["key"] == "goes")
        with self.on("two"):
            items.change("personal", row["id"], {"priority": "high"})
        with self.on("one") as home:
            self.assertEqual(items.run("personal")["queue"], (0, 1, 0), "what another machine changed comes in, though no file here changed")
            write(work="2", other="1")  # by a program that had read the file before
            self.assertEqual(items.run("personal")["queue"], (1, 0, 0))

    def test_what_a_busy_reader_kept_back_goes_out_though_its_file_did_not_change(self):
        import fcntl
        with self.on("one") as home, mock.patch.object(items, "_side", return_value="personal"):
            (home / "asks").mkdir()
            (home / "asks/asks.json").write_text(json.dumps({"seen": {"k": {"said": "old"}}}))
            with open(items.FILES["asklist"].paths()[2].with_suffix(".lock"), "a") as busy:
                fcntl.flock(busy, fcntl.LOCK_EX)
                self.assertEqual(items.run("personal", ("asklist",))["asklist"], (0, 0, 0))
            self.assertEqual(items.run("personal", ("asklist",))["asklist"], (1, 0, 0))

    def test_one_pass_serves_every_profile_and_one_that_fails_stops_no_other(self):
        ran = []

        def run(profile, **_):
            ran.append(profile)
            if profile == "acme":
                raise items.db.Away("no line")
            return {"queue": (0, 0, 0)}
        with self.on("one"), mock.patch.object(items, "run", side_effect=run), mock.patch.object(items, "on_for", return_value=["acme", "personal"]), \
                mock.patch.object(items.records, "GATHER_S", .01), mock.patch.object(items.orchestrator_log, "signal"), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual((items.main(["run", "personal", "--poked"]), ran), (items.db.AWAY, ["acme", "personal"]))
        self.assertIn("no line", said.getvalue())

    def test_a_pass_with_nothing_new_asks_one_question(self):
        with self.on("one") as home:
            (home / "parked.json").write_text(json.dumps([self.row(home, "a")]))
            (home / "outcomes.json").write_text(json.dumps({"p1": {"root": str(home / "mine"), "state": "pending"}}))
            items.run("personal")
            items.run("personal")
            before = self.mark()
            items.run("personal")
            self.assertEqual(len(self.read_since(before)), 1, "one for all four stores, not two for each")

    def test_a_pass_looks_sends_and_reads_back_in_one_connection(self):
        """30 Dec 2026: the last numbers, the own rows read back and the new ones were three for each change of a promised result, 4,600 a day."""
        with self.on("one") as home:
            rows = {"p1": {"root": str(home / "mine"), "state": "pending", "note": "x" * 50_000}}
            def write(state):
                rows["p1"]["state"] = state
                (home / "outcomes.json").write_text(json.dumps(rows))
            write("pending")
            items.run("personal")
            for state in ("met", "closed"):
                write(state)
                before = self.mark()
                self.assertEqual(items.run("personal")["promise"], (1, 0, 0))
                sizes = self.read_since(before)
                opened = [who for _, _, who in items.db.reads("personal", 0)[before:] if not who.startswith("~")]
                self.assertEqual((len(sizes), sum(sizes) < 3_000, len(opened)), (3, True, 1), sizes)

    def test_a_pass_that_another_one_overtook_loses_no_row(self):
        """What the first question brought is from before the lock: another pass may have read further, and a stop may have come between."""
        login = lambda: items.db.login_for("personal", "hook")  # noqa: E731
        with self.on("one") as home:
            (home / "parked.json").write_text(json.dumps([self.row(home, name) for name in "abc"]))
            items.run("personal", ("queue",))
            items.run("personal", ("queue",))
            ids = {r["key"]: r["id"] for r in items.after("personal", login(), "queue", 0)}
            real, turns = items.look, []

            def look(*a):
                found = real(*a)
                if not turns:  # meanwhile: another machine changes a row, another pass reads it, and a second row changes
                    turns.append(1)
                    items.change("personal", ids["a"], {"priority": "high"})
                    items.run("personal", ("queue",))
                    items.change("personal", ids["b"], {"priority": "low"})
                return found
            items.change("personal", ids["c"], {"priority": "first"})  # else nothing is new and nobody looks
            with mock.patch.object(items, "look", look):
                items.run("personal", ("queue",))
            self.assertEqual(turns, [1])
            items.run("personal", ("queue",))
            with mock.patch.object(items, "_one", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                items.change("personal", ids["c"], {"priority": "last"})
                items.run("personal", ("queue",))  # it is stopped behind the question
            items.run("personal", ("queue",))
            self.assertEqual([r.get("priority") for r in json.loads((home / "parked.json").read_text())], ["high", "low", "last"])
            self.assertEqual(items.check("personal")["queue"], (3, 0, 0, 0, 0))

    def test_a_reader_at_work_does_not_make_each_pass_read_the_list_again(self):
        """29 Dec 2026: while the reader of asks was at work, a pass kept its old place and read every row behind it, for hours."""
        import fcntl
        with self.on("one") as home, mock.patch.object(items, "_side", return_value="personal"):  # these entries carry no folder of their own
            (home / "asks").mkdir()
            (home / "asks/asks.json").write_text(json.dumps({"seen": {f"k{n}": {"said": "y" * 2_000} for n in range(30)}}))
            self.assertEqual(items.run("personal", ("asklist",))["asklist"][0], 30)  # its own 30 rows are not read back yet
            with open(items.FILES["asklist"].paths()[2].with_suffix(".lock"), "a") as busy:
                fcntl.flock(busy, fcntl.LOCK_EX)
                items.run("personal", ("asklist",))
                before = self.mark()
                items.run("personal", ("asklist",))
                self.assertLess(sum(self.read_since(before)), 5_000, "the place moved past its own rows: 60 kB of them are not read again")

    def test_a_row_that_changes_between_two_pages_does_not_lose_the_others(self):
        """A waiting row that changed again stood early in the list with a late number, and the next pass began behind the rows between."""
        import fcntl
        with self.on("one") as home, mock.patch.object(items, "_side", return_value="personal"), mock.patch.object(items, "PAGE", 2):
            (home / "asks").mkdir()
            asks, keys = home / "asks/asks.json", ("k0", "k1", "k2")
            asks.write_text(json.dumps({"seen": {key: {"said": "old"} for key in keys}}))
            items.run("personal", ("asklist",))
            items.run("personal", ("asklist",))
            login, real, again = items.db.login_for("personal", "hook"), items.records.ask, []

            def say(word, *which):  # as another writer of these rows does
                rows = [r for r in items.after("personal", login, "asklist", 0) if r["home"] == records.me() and r["key"].rpartition("/")[2] in which]
                self.assertEqual(len(rows), len(which))
                items.put("personal", login, "asklist", [dict(r, body={"value": {**r["body"]["value"], "said": word}}) for r in rows])

            def between(profile, who, call):
                got = real(profile, who, call)
                if "item_after(" in call and not again:
                    again.append(say)
                    say("newer", "k0")
                return got
            say("new", *keys)
            with open(items.FILES["asklist"].paths()[2].with_suffix(".lock"), "a") as busy:
                fcntl.flock(busy, fcntl.LOCK_EX)
                with mock.patch.object(items.records, "ask", between):
                    items.run("personal", ("asklist",))
            items.run("personal", ("asklist",))
            self.assertEqual({k: v["said"] for k, v in json.loads(asks.read_text())["seen"].items()}, {"k0": "newer", "k1": "new", "k2": "new"})

    def test_a_file_that_is_in_use_waits_for_its_changes(self):
        import fcntl
        with self.on("one") as home, mock.patch.object(items, "_side", return_value="personal"):  # these entries carry no folder of their own
            (home / "asks").mkdir()
            asks = home / "asks/asks.json"
            asks.write_text(json.dumps({"seen": {"k": {"said": "old"}}}))
            items.run("personal", ("asklist",))
            login = items.db.login_for("personal", "hook")
            row, = (r for r in items.after("personal", login, "asklist", 0) if r["home"] == records.me())
            items.put("personal", login, "asklist", [dict(row, body={"value": {**row["body"]["value"], "said": "new"}})])
            with open(items.FILES["asklist"].paths()[2].with_suffix(".lock"), "a") as busy:
                fcntl.flock(busy, fcntl.LOCK_EX)
                items.run("personal", ("asklist",))
            self.assertEqual(json.loads(asks.read_text())["seen"]["k"]["said"], "old")
            items.run("personal", ("asklist",))
            self.assertEqual(json.loads(asks.read_text())["seen"]["k"]["said"], "new")

    def test_the_logins_of_two_projects_behind_one_pooler_stay_apart(self):
        st, home = base.st, self.tmp / self.id()
        home.mkdir()
        with mock.patch.dict(os.environ, CONFIG_DB_FILES=str(home)), mock.patch.object(st.db, "files", return_value=home):
            one, two = (dict(host="pool.example", port="6543", dbname="postgres", user=f"worker.{ref}") for ref in ("one", "two"))
            st.write_files("acme", one, {"worker.one": "a", "postgres.one": "o"})
            st.write_files("personal", two, {"worker.two": "b"})
            st.write_files("personal", {**two, "user": "worker_mac.two"}, {"worker_mac.two": "c"}, only=True)
            self.assertEqual(st.words_here("pool.example", "postgres"), {"worker.one": "a", "postgres.one": "o", "worker_mac.two": "c"})
            self.assertEqual(st.words_here("pool.example", "postgres", "x.two"), {"worker_mac.two": "c"})

    def test_on_and_off_are_one_command_and_a_profile_that_is_off_sends_nothing(self):
        with self.on("one") as home, contextlib.redirect_stdout(io.StringIO()) as said, contextlib.redirect_stderr(io.StringIO()):
            (home / "parked.json").write_text(json.dumps([self.row(home, "a")]))
            with mock.patch.object(items, "subprocess") as shell:  # the name in this module only: the database is asked through the real one
                start = shell.Popen
                self.assertFalse(items.poke())
                self.assertEqual((items.main(["on", "personal"]), items.on_for()), (0, ["personal"]))
                self.assertTrue(items.poke())
                self.assertEqual(start.call_count, 1)
                self.assertEqual((items.main(["off", "personal"]), items.on_for(), items.poke()), (0, [], False))
            self.assertIn("before: ", said.getvalue())
            self.assertEqual(items.main(["on", "acme"]), 75)  # no database set up for it: it stays off
            self.assertEqual(items.on_for(), [])

    def test_a_test_with_files_of_its_own_starts_no_real_pass(self):
        with mock.patch.object(items.subprocess, "Popen") as started, mock.patch.object(items, "on_for", return_value=["personal"]):
            with mock.patch.object(items.db, "of_a_test", return_value=True):
                self.assertFalse(items.poke())
            started.assert_not_called()
            with mock.patch.object(items.db, "of_a_test", return_value=False):
                self.assertTrue(items.poke())
                started.assert_called_once()
                with mock.patch.dict(os.environ, AGENT_DELEGATED_WORKER="1"):
                    self.assertFalse(items.poke())
                    self.assertTrue(items.poke(hourly=True), "the hourly check may have been started by a worker's chat")

    def test_behind_a_slow_pass_one_waits_and_no_more(self):
        """28 Dec 2026: each write started a pass, and 35 of them stood in a row behind one that took 13 minutes."""
        import threading
        import time
        runs, slow = [], threading.Event()

        def run(*_, **__):
            runs.append(1)
            slow.wait(10)
            return {}
        with tempfile.TemporaryDirectory() as home, mock.patch.object(items, "run", side_effect=run), mock.patch.object(items, "on_for", return_value=["personal"]), \
                mock.patch.object(items, "notes", side_effect=lambda _, store: Path(home) / f"{store}.json"), mock.patch.object(items.records, "GATHER_S", .02), \
                mock.patch.object(items.orchestrator_log, "signal") as said, contextlib.redirect_stdout(io.StringIO()):
            def poked():
                one = threading.Thread(target=items.main, args=(["run", "personal", "--poked"],))
                one.start()
                return one
            first = poked()
            while not runs:
                time.sleep(.01)
            later = []
            for _ in range(8):  # each comes after the one before has gathered its burst
                later.append(poked())
                time.sleep(.1)
            self.assertEqual((len(runs), sum(one.is_alive() for one in later)), (1, 1), "one runs, one waits, the others are gone")
            slow.set()
            for one in (first, *later):
                one.join(10)
            self.assertEqual(len(runs), 2, "what was written during the slow pass goes out with the one that waited")
            self.assertEqual([call.args for call in said.call_args_list], [("item-pass",)] * 2, "each pass says how long it took")

    def test_a_machine_gets_its_own_logins_and_the_shared_ones_stop(self):
        db, st = items.db, base.st
        with self.on("one"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(base.call("own-logins", "personal", "mac")[0], 0)
            self.assertEqual([db.login_for("personal", w) for w in (None, "hook", "lead")], ["worker_mac", "hook_mac", "lead_mac"])
            self.assertEqual(sorted(st.everyone("personal")[1]), [f"{n}_mac" for n in ("cleanup", "hook", "lead", "orchestrator", "worker")])
            self.assertEqual(base.call("retire-shared", "personal")[0], 0)
            for part in (st.part_logins, st.part_rights, st.part_clock, st.part_traffic):
                part("personal")
            self.assertEqual(self.owner("select count(*) from config.agent where retired_at is null", "-At").stdout.strip(), "5")
            self.assertGreater(db.traffic("personal"), 0)
            for name in ("hook", "hook_mac", "cleanup"):  # no agent takes the human's login by a variable
                with mock.patch.dict(os.environ, CONFIG_DB_LOGIN=name), self.assertRaises(db.Wrong):
                    db.login_for("personal")
            with mock.patch.dict(os.environ, CONFIG_DB_LOGIN="lead"):
                self.assertEqual(db.login_for("personal"), "lead_mac")
            self.assertEqual(base.call(*base.SETUP)[0], 0, "a second set-up keeps the machine's own logins")

    def test_a_machine_with_the_worker_login_alone_writes_as_worker_and_keeps_nothing_for_another(self):
        """31 Dec 2026: a Mac that somebody else administers. A row kept for a login it does not have would hold up every later one."""
        import config_feed as feed
        import merge_record
        import overview_live
        db, st = items.db, base.st
        with self.on("one") as home, contextlib.redirect_stdout(io.StringIO()) as said, mock.patch.object(db, "profile_here", return_value="personal"):
            self.assertEqual(base.call("own-logins", "personal", "macmini", "--only", "worker")[0], 0)
            self.assertEqual(list(st.everyone("personal")[1]), ["worker_macmini"])
            self.assertEqual(self.owner("select login from config.agent where login like '%macmini'", "-At").stdout.split(), ["worker_macmini"])
            for name in ("hook", "cleanup", "lead", "orchestrator"):
                self.assertFalse(db.holds("personal", name), name)
                with self.assertRaisesRegex(db.Away, "has no login"):
                    db.login_for("personal", name)
            self.assertFalse(feed.later("add", "kpi_reading", {}, "x", home, "orchestrator"))
            self.assertTrue(overview_live.run({"transcript_path": str(Path(home) / "chat.jsonl"), "cwd": str(home), "prompt": "x", "at": 1}))
            with mock.patch("boundaries.profile_of", return_value="personal"):
                self.assertIsNone(merge_record.database("me/repo"))
            st.nightly()
            self.assertEqual([db.kept(db.waiting_room("personal"), place) for place in db.LISTS], [[] for _ in db.LISTS])
            code, sent = db.run("do", "message_send", {"to": "lead", "body": "built"}, profile="personal")
            self.assertEqual((code, sent.get("queued")), (0, None), sent)
            code, task = db.run("do", "task_add", {"title": "a check"}, profile="personal")
            self.assertEqual((code, task.get("queued")), (0, None), task)
            for part in (st.part_private, st.part_logins, st.part_same, st.part_rights, st.part_public, st.part_waiting, st.part_clock, st.part_traffic):
                part("personal", *([False] if part is st.part_waiting else []))

    def test_the_command_ends_with_what_the_other_machine_really_did(self):
        """31 Dec 2026: the human pastes one line, so its last line says that the machine reads and writes, or what is wrong."""
        import machine_allocator
        far = self.homes["two"]
        (far / ".agents").symlink_to(HERE.parent)
        there = ["env", f"HOME={far}", f"CONFIG_DB_HOME={far / 'db'}", f"CONFIG_DB_STATE={far / 'state'}", f"AGENT_IDENTITY_FILE={far / 'identity.json'}"]
        line = ("own-logins", "personal", "macmini", "--on", "far", "--only", "worker")
        with self.on("one"), mock.patch.object(machine_allocator, "ssh_argv", return_value=[*there, "bash", "-c"]) as way:
            for _ in range(2):  # the same line can run again
                code, said = base.call(*line)
                self.assertRegex(said, r"^config-db: macmini reads and writes the personal database \(\d+\.\d s\)\n$")
                self.assertEqual(code, 0)
            self.assertEqual({p.name: p.stat().st_mode & 0o777 for p in (far / "db").glob("pg*")}, {"pg_service.conf": 0o600, "pgpass": 0o600})
            self.assertEqual(self.owner("select count(*), count(read_at), min(from_agent), min(to_agent) from config.message", "-At").stdout.strip(), "2|2|worker_macmini|worker_macmini")
            # An inbox hands out its 100 oldest: with more than that unread, the new message is there and not among them.
            self.owner("insert into config.message (from_agent, to_agent, body, created_at) select 'worker_macmini', 'worker_macmini', 'old', now() - interval '1 day' from generate_series(1, 101)")
            self.assertIn("macmini reads and writes", base.call(*line)[1])
            for shell, words in ((["bash", "-c", 'cat >/dev/null; echo "no way in" >&2; exit 1; '], "far did not take its logins: no way in. Its old ones still work"),
                                 (["bash", "-c", "cat >/dev/null; : "], "but did not try it: its config is older"),
                                 ([*there, "PATH=/usr/bin:/bin", "bash", "-c", f"cat >/dev/null; echo \"can't use the database: no answer in 5 s\"; : "], "but can't use the database: no answer in 5 s. The same line can run again")):
                way.return_value = shell
                code, said = base.call(*line)
                self.assertEqual((code, words in said, "reads and writes" in said), (1, True, False), said)

    def test_proofs_messages_and_readings_reach_their_tables_and_a_foreign_one_does_not(self):
        import config_feed as feed
        db = items.db
        with self.on("one") as home, mock.patch.object(db, "profile_here", return_value="personal"):
            sha = "a" * 40
            for _ in range(2):  # the same proof twice is one row
                self.assertTrue(feed.evidence(sha, "post-merge-suite", True))
            self.assertFalse(feed.message("worker", "orchestrator", "DONE: built", home), "the profile is off")
            items.switch("personal", True)
            self.assertTrue(feed.message("worker", "config sub-orchestrator", "DONE: built", home))
            self.assertFalse(feed.message("worker", "orchestrator", "DONE: the Acme-Inc shop", home))
            row = {"day": "2026-12-26", "orchestrator": True, "chat": "c", "requests": 4, "ten": {"2": {"value": 3, "miss": False}, "4": {"unread": True, "value": None}}}
            with mock.patch("kpi.day_rows", return_value=[row]):
                self.assertEqual(feed.days(1), 1)
            self.assertEqual([db.send_waiting("personal", place)[1] for place in db.LISTS], [[], []])
            see = lambda sql: self.owner(sql, "-At").stdout.strip()  # noqa: E731
            self.assertEqual(see("select check_name || ' ' || result from config.evidence"), "post-merge-suite pass")
            self.assertEqual(see("select to_agent || ' ' || body from config.message"), "lead DONE: built")
            self.assertEqual(see("select kpi || ' ' || value || ' ' || cases from config.kpi_reading"), "kpi2.quality 3 4")


class Week(unittest.TestCase):
    def test_a_kpi_that_got_worse_past_its_target_is_named(self):
        import config_feed as feed
        day = lambda n, quality, seen: {"day": f"2026-12-{n}", "orchestrator": True, "chat": "c", "ten": {"2": {"value": quality, "miss": quality > 5}, "4": {"value": seen, "miss": seen < 100}}}  # noqa: E731
        got = feed.week([day(24, 2, 100), day(25, 4, 100), day(26, 9, 100)])
        self.assertEqual((got[2], got[4]), ((9, 3.0, 2, True), (100, 100.0, 2, False)))


class Night(unittest.TestCase):
    def test_the_night_line_says_unread_when_nothing_could_be_counted(self):
        import agent_door
        import config_feed as feed
        with mock.patch.object(feed, "later", autospec=True) as kept:  # called as the real one takes it: 28 Dec 2026, a missing field
            for counted, said in (((None, 3), "unread"), ((3, None), "unread"), ((0, None), "unread"), ((3, 0), "no row was finished")):
                with mock.patch.object(agent_door, "per_finished", return_value=counted):
                    self.assertIn(said, feed.talk(), counted)
            kept.assert_not_called()
            with mock.patch.object(agent_door, "per_finished", return_value=(6, 3)):
                self.assertIn("2.0 each", feed.talk())
            self.assertEqual(kept.call_args.args[2]["value"], "2.00")

    def test_a_sample_of_decisions_holds_only_the_last_day(self):
        import config_feed as feed
        import decision_ledger
        import obligations
        rows = {"new": {"ts": 1000000.0, "quote": "do it"}, "old": {"ts": 1000000.0 - 90000, "quote": "long ago"}}
        with mock.patch.object(obligations, "store_roots", return_value=["here"]), mock.patch.object(decision_ledger, "replay", return_value=rows):
            self.assertEqual([x[1] for x in feed.decisions(10, now=1000000.0 + 60)], ["new"])


if __name__ == "__main__":
    unittest.main()
