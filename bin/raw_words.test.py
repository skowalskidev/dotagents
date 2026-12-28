#!/usr/bin/env python3
"""28 Dec 2026: a wish of his was handed to another agent with an agent's summary and none of his own words."""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
TEMP = tempfile.mkdtemp()
os.environ.update(AGENT_OUTCOME_STATE=TEMP + "/outcomes.json", AGENT_SENDS_STORE=TEMP + "/sends.jsonl", AGENT_ORCHESTRATOR_LOG=TEMP + "/log.jsonl", AGENT_PROMPT_STATE=TEMP + "/prompts", AGENT_IDENTITY_FILE=TEMP + "/identity.json", AGENT_STATE_ARCHIVE=TEMP + "/archive",
                  AGENT_OBLIGATION_EVENTS=TEMP + "/state/events.jsonl", DECISION_LEDGER_HOME=TEMP + "/state", OBLIGATIONS_PR_STATES="{}", OBLIGATIONS_LIVE="", HC_TERMINAL_ID="t7")
import obligations as ob  # noqa: E402
import raw_words  # noqa: E402
import record_sync  # noqa: E402

record_sync.me = lambda: "here"

Path(TEMP, "identity.json").write_text(json.dumps(dict(profiles=dict(own=dict(owner=True), acme=dict({"class": "work"}, match=[TEMP + "/acme"])))))

AT = 1798380000
FIRST = "build me a page where I see each export.\n\nand it has to open fast, like the old one did"
LATER = "for #4100: the colours are wrong, use the ones of the menu"
OTHER = "what about the invoices, are they sent?"


class Words(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=TEMP))
        (self.root / ".context").mkdir()
        self.first, self.later, self.other = (ob.write_message(self.root, "s1", AT + n, text, "t7") for n, text in enumerate((FIRST, LATER, OTHER)))
        ob.write_parts(self.root, self.first, [dict(quote="build me a page where I see each export", type="do", prs=[]), dict(quote="it has to open fast", type="do", prs=[])], now=AT + 9)

    def run_it(self, *args, ok=True):
        with patch.object(ob, "_root", lambda _=None, **_k: self.root), patch.object(ob, "live_terminals", return_value=None), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as said:
            try:
                ob.main(list(args))
            except SystemExit as why:
                self.assertFalse(ok, why)
                return str(why)
        self.assertTrue(ok, "it was not refused")
        self.said = said.getvalue()
        return out.getvalue()

    def rows(self):
        return ob.store_state(self.root)[0]

    def whole(self, ident, *texts):
        """The one private file has exactly these messages whole, and the row names them."""
        path = raw_words.folder(self.root) / f"{ident}.md"
        text = path.read_text()
        self.assertEqual([one in text for one in (FIRST, LATER, OTHER)], [one in texts for one in (FIRST, LATER, OTHER)])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(str(self.root), str(path), "outside the checkout")
        self.assertEqual(len(self.rows()[ident]["words"]), len(texts))
        self.assertIn(str(path), self.said, "whoever hands it over sees where his words are")

    def until(self):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 86400))

    def test_a_part_of_his_that_is_put_off_keeps_the_whole_message(self):
        self.run_it("block", f"{self.first}-2", "measure it tomorrow", "--until", self.until())
        self.whole(f"{self.first}-2", FIRST)

    def test_a_part_that_is_handed_over_takes_the_messages_of_its_pull_request_along(self):
        ob.store_add(self.root, dict(t="shape", id=f"{self.first}-1", parts=dict(pr="4100")))
        self.run_it("block", f"{self.first}-1", "build the page", "--owner", "t9")
        self.whole(f"{self.first}-1", FIRST, LATER)

    def test_an_agents_row_for_an_ask_of_his_is_refused_without_his_words(self):
        said = self.run_it("add", "the export page Simon asked for", "--next", "build it on Friday", "--due", self.until(), ok=False)
        self.assertIn(self.first, said, "the nearest message is named")
        self.assertEqual([r for r in self.rows().values() if r["source"] == "promise"], [], "nothing half done")
        self.run_it("add", "the export page Simon asked for", "--next", "build it on Friday", "--due", self.until(), "--words", f"{self.first},{self.later}")
        [ident] = [i for i, r in self.rows().items() if r["source"] == "promise"]
        self.whole(ident, FIRST, LATER)
        said = self.run_it("block", ident, "next week", "--owner", "t9", "--words", "work-ask-nothing", ok=False)
        self.assertIn("is no message he typed", said)
        self.assertIn("--root <project>", said)  # 29 Dec 2026: he had typed it in another project's chat, and nothing said where the row belongs
        self.run_it("block", ident, "next week", "--owner", "t9")
        self.whole(ident, FIRST, LATER)

    def test_work_that_is_not_put_off_or_not_his_is_never_stopped(self):
        self.run_it("add", "the export page Simon asked for", "--next", "building it now")
        self.run_it("add", "read the disk numbers", "--next", "read them", "--due", self.until())
        self.run_it("add", "his words are quoted wrong in a test", "--next", "repair it", "--owner", "t9", "--words", "none: a test of mine")
        for row in [r for r in self.rows().values() if r["source"] == "promise"]:
            self.run_it("block", row["id"], "waits for the build")
            self.run_it("close", row["id"], "--evidence", "https://github.com/o/r/pull/1")
        self.assertIn("is his own message", self.run_it("block", self.other, "later", "--until", self.until(), "--words", "none: mine", ok=False))

    def test_a_number_that_is_no_pull_request_brings_no_message(self):
        ob.store_add(self.root, dict(t="open", id="p1", source="promise", owner="t7", item="the 4100 rows of the export", next="count them", pr=""))
        self.run_it("block", "p1", "count them", "--owner", "t9")
        self.assertFalse(self.rows()["p1"].get("words"))

    def test_each_machine_can_write_the_file_again(self):
        self.run_it("block", self.other, "answer him", "--owner", "t9")
        path = raw_words.folder(self.root) / f"{self.other}.md"
        path.unlink()
        self.run_it("words", self.other)
        self.whole(self.other, OTHER)

    def test_a_row_whose_owner_is_gone_takes_his_words_along(self):
        import agent_roles
        row = {**self.rows()[self.other], "owner": "t99"}
        live = dict(subs={}, terms={})
        with patch.object(ob, "live_terminals", return_value={}), patch.object(ob, "owner_alive", return_value=False), \
                patch.object(agent_roles, "terminal_of", return_value="t99"), patch.object(agent_roles, "area_of", return_value=""), \
                patch.object(agent_roles, "profile_here", return_value=("work", "")), patch.object(agent_roles, "home", return_value=("", "")), \
                contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertTrue(ob.rehome(self.root, [row], live, time.time()))
        self.said = said.getvalue()
        self.whole(self.other, OTHER)

    def promise(self):
        return [r for r in self.rows().values() if r["source"] == "promise"][-1]

    def test_a_machine_that_lacks_a_message_keeps_its_id_and_names_it(self):
        self.run_it("block", self.other, "later", "--until", self.until(), "--words", f"{self.first},{self.later}")
        path, real = raw_words.folder(self.root) / f"{self.other}.md", ob.store_state
        path.unlink()

        def less(root):
            items, notes = real(root)
            return {i: r for i, r in items.items() if i != self.later}, notes
        with patch.object(ob, "store_state", less):
            self.run_it("words", self.other)
        self.assertEqual(set(self.rows()[self.other]["words"]), {self.first, self.later, self.other}, "no id is dropped")
        self.assertIn(f"## {self.later}: NOT ON THIS MACHINE", path.read_text())
        self.assertIn(f"not on this machine: 1 of his 3 messages ({self.later})", self.said)
        self.run_it("words", self.other)
        self.whole(self.other, FIRST, LATER, OTHER)
        with patch.object(ob, "store_state", less):
            self.run_it("words", self.other)
        self.assertIn(LATER, path.read_text(), "a poorer record takes no words out of a fuller file")

    def test_the_check_does_not_hang_on_the_agents_wording(self):
        put_off = ("add", "the page with each export, opening fast", "--next", "build it on Friday", "--due", self.until())
        said = self.run_it(*put_off, ok=False)
        self.assertIn(f"--words {self.first}", said, "the exact words to run it again with")
        self.assertIn('--words "none: <why>"', said)
        self.assertIn("needs a reason", self.run_it(*put_off, "--words", "none", ok=False))
        self.run_it(*put_off, "--words", "none: a fixture, of mine")
        row = self.promise()
        self.assertEqual((row.get("words"), row["no_words"]), (None, "a fixture, of mine"))
        self.run_it("block", row["id"], "next week", "--owner", "t9")
        self.assertFalse(self.promise().get("words"), "refused once, not at every step")
        self.run_it("add", "a new export page", "--next", "build it", "--due", self.until())
        self.assertFalse(self.promise().get("words"), "two words are no match, and no words link by themselves")
        self.assertIn(f"  {self.first} | ", self.said.partition("near and not linked")[2])
        self.run_it("add", "narrower navigation", "--next", "build it", "--due", self.until())
        self.assertIn("no message of his is linked. Is it an ask of his?", self.said, "in other words than his nothing is near: it says so")

    def test_a_long_message_fits_no_row_by_its_length(self):
        long = "the lamp flickers slowly. " + " ".join(a + b + "word" for a in "bcdfghjklm" for b in "aeiou")
        ident = ob.write_message(self.root, "s1", AT + 30, long, "t7")
        self.run_it("add", "measure how slowly the lamp flickers", "--next", "look", "--due", self.until())
        self.assertFalse(self.promise().get("words"))
        short = ob.write_message(self.root, "s1", AT + 31, "measure how slowly the lamp flickers", "t7")
        items = self.rows()
        self.assertEqual([raw_words.matches(dict(item="how slowly the lamp flickers"), raw_words.whole_messages(items))[n][:1] for n in (0, 1)], [[short]] * 2)
        self.assertIn(ident, items)

    def test_a_row_that_a_program_wrote_is_never_refused(self):
        for n, source in enumerate(("real-use", "config-check", "machine-health", "ask-audit")):
            ob.store_add(self.root, dict(t="open", id=f"w{n}", source=source, owner="t7", item="Simon asked: the page with each export, opening fast", next="look", pr="4100" if n else ""))
            self.run_it("block", f"w{n}", "look tomorrow", "--owner", "t9")
            self.assertEqual(self.rows()[f"w{n}"].get("words"), [self.later] if n else None, "only a pull request ties it to him")
        ob.store_add(self.root, dict(t="open", id="w9", source="plan", owner="t7", item="Simon asked: the page with each export, opening fast", next="look"))
        self.assertIn("not saved", self.run_it("block", "w9", "look tomorrow", "--owner", "t9", ok=False))

    def test_a_wrong_link_can_be_taken_off(self):
        import agent_roles
        self.run_it("add", "finish #4100", "--next", "look", "--owner", "t9")
        ident = self.promise()["id"]
        self.assertIn("raw-words", raw_words.along(f"take {ident}", self.root))
        self.run_it("words", ident, "--words", "none: that was another matter")
        self.assertFalse(self.promise()["words"])
        with patch.object(agent_roles, "send", return_value=(0, "t9")) as send, contextlib.redirect_stdout(io.StringIO()):
            agent_roles.main(["send", "orchestrator", "--cwd", str(self.root), f"take {ident}"])
        self.assertEqual(send.call_args.args[3], f"take {ident}", "nothing goes along")
        self.run_it("block", ident, "next week", "--owner", "t8")
        self.assertFalse(self.promise()["words"], "its number does not bring the link back")
        self.run_it("words", ident, "--words", self.first)
        self.assertEqual((self.promise()["words"], self.promise()["no_words"]), ([self.first, self.later], ""), "the agent can link it again")

    def test_the_same_tab_on_another_machine_is_another_agent(self):
        self.run_it("add", "finish #4100", "--next", "look", "--owner", "here/t7")
        self.assertFalse(self.promise().get("words"))
        for owner in ("there/t7", "t7@there"):
            self.run_it("add", "finish #4100", "--next", "look", "--owner", owner)
            self.assertEqual(self.promise()["words"], [self.later], owner)

    def test_a_broken_archive_file_stops_nothing(self):
        import state_retention as sr
        self.run_it("block", self.later, "later", "--owner", "t9")
        self.run_it("block", self.other, "later", "--owner", "t9")
        for ident in (self.later, self.other):
            ob.store_add(self.root, dict(t="close", id=ident, evidence="done", shows="it is done"))
        kept, goes = [raw_words.folder(self.root) / f"{i}.md" for i in (self.later, self.other)]
        store = self.root / ob.STORE
        lines = store.read_text().splitlines(True)
        whole = sr.archive_append(self.root, "obligations", "".join(x for x in lines if self.other in x))
        broken = whole.with_name("obligations-2026-01.gz")
        broken.write_bytes(b"no archive")
        store.write_text("".join(x for x in lines if self.later not in x and self.other not in x))
        for f in (kept, goes):
            os.utime(f, (time.time() - 31 * 86400,) * 2)
        with patch.object(ob, "store_roots", return_value=[self.root]), patch.object(sr, "_load", return_value=ob), contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(sr.prune_raw_words(), [goes.name])
        self.assertTrue(kept.exists(), "its words can't be checked")
        self.assertIn(broken.name, said.getvalue())

    def test_an_old_message_without_parts_links_itself(self):
        old = "work-ask-0123456789ab"
        ob.store_add(self.root, dict(t="open", id=old, source="request", owner="t7", item="Simon wants the lamp on", next="look", ts=AT))
        self.run_it("block", old, "tomorrow", "--until", self.until())
        self.assertEqual(self.rows()[old]["words"], [old])
        text = (raw_words.folder(self.root) / f"{old}.md").read_text()
        self.assertIn("Simon wants the lamp on", text)
        self.assertIn("may hold only its start", text)

    def test_a_year_or_a_price_in_a_message_is_no_pull_request(self):
        for n, text in enumerate(("since 28 Dec 2026 it is slow", "it costs $1500 now", "all 2,500 of them", "from 2026-12-28 on")):
            ob.write_message(self.root, "s1", AT + 40 + n, text, "t7")
        self.assertEqual([raw_words.behind(dict(id="p1", item=f"finish #{n}"), self.rows()) for n in (2026, 1500, 2500, 500)], [[]] * 4)

    def test_every_message_about_the_pull_request_is_linked(self):
        short = ob.write_message(self.root, "s1", AT + 20, "for #12: make it blue", "t7")
        self.run_it("add", "watch the deploy", "--next", "look", "--after", "deployed:#4100")
        self.assertEqual(self.promise()["words"], [self.later])
        self.run_it("add", "finish #12", "--next", "look", "--due", self.until())
        self.assertEqual(self.promise()["words"], [short])
        more = ob.write_message(self.root, "s1", AT + 21, "https://github.com/o/r/pull/4100 needs a bigger save button", "t7")
        self.run_it("add", "finish #4100 with the bigger save button", "--next", "look", "--owner", "t9")
        self.assertEqual(self.promise()["words"], [self.later, more], "each message with the number, not the first one only")
        self.run_it("add", "finish #4100 and show an export", "--next", "look", "--owner", "t9")
        self.assertEqual(self.promise()["words"], [self.later, more])
        self.assertIn(f"  {self.first} | ", self.said.partition("near and not linked")[2])

    def test_ordinary_rows_pass(self):
        self.run_it("add", "Simon picks the colour", "--next", "ask him", "--owner", "simon")
        self.run_it("add", "restart Simon's Mac", "--next", "restart it", "--due", self.until())
        self.run_it("add", "the export page Simon asked for", "--next", "building it", "--owner", "here/t7")
        self.assertFalse([r for r in self.rows().values() if r["source"] == "promise" and r.get("words")])
        with patch.object(ob, "store_state", side_effect=PermissionError):
            self.run_it("add", "the export page Simon asked for", "--next", "build it", "--due", self.until())
        self.assertIn("can't be read here", self.said)

    def test_a_folder_that_cannot_be_written_leaves_one_row_and_no_crash(self):
        with patch.object(raw_words, "base", lambda: Path("/dev/null/x")):
            self.run_it("add", "finish #4100", "--next", "look", "--due", self.until())
            self.assertIn("Don't add it again", self.said)
            self.run_it("block", self.other, "later", "--owner", "t9")
        self.assertEqual([r["words"] for r in self.rows().values() if r["source"] == "promise"], [[self.later]])
        self.run_it("words", self.promise()["id"])
        self.whole(self.promise()["id"], LATER)

    def test_each_profile_has_its_own_folder(self):
        work = Path(TEMP, "acme", "shop")
        self.assertEqual([raw_words.folder(r).name for r in (self.root, work)], ["own", "acme"])
        old = raw_words.base() / "p000001.md"
        raw_words.base().mkdir(parents=True, exist_ok=True)
        old.write_text("an old link")
        self.run_it("block", self.other, "later", "--owner", "t9")
        self.assertEqual(old.read_text(), "an old link")
        self.assertEqual([f.stat().st_mode & 0o777 for f in (raw_words.folder(self.root),)], [0o700])

    def test_an_old_copy_goes_only_when_its_row_is_closed_and_the_record_has_the_words(self):
        import state_retention as sr
        part = f"{self.first}-1"
        for ident in (part, self.later, self.other):
            self.run_it("block", ident, "later", "--owner", "t9")
        files = [raw_words.folder(self.root) / f"{i}.md" for i in (part, self.later, self.other)]
        files[1].write_text(files[1].read_text().replace(LATER, "words that the record lacks"))
        for ident in (part, self.later):
            ob.store_add(self.root, dict(t="close", id=ident, evidence="done", shows="it is done"))
        left = lambda: [f.exists() for f in files]  # noqa: E731
        with patch.object(ob, "store_roots", return_value=[self.root]), patch.object(sr, "_load", return_value=ob):
            self.assertEqual(sr.prune_raw_words(), [], "not old yet")
            for f in files:
                os.utime(f, (time.time() - 31 * 86400,) * 2)
            self.assertEqual((sr.prune_raw_words(dry=True), left()), ([files[0].name], [True] * 3))
            store = self.root / ob.STORE
            sr.archive_append(self.root, "obligations", store.read_text())  # what the clean-up does after 14 days
            whole = store.read_text()
            store.write_text("")
            self.assertEqual((sr.prune_raw_words(), left()), ([files[0].name], [False, True, True]), "an open row and words that are nowhere else stay")
        self.run_it("words", part)
        self.assertIn(FIRST, files[0].read_text(), "written again out of the archive")
        store.write_text(whole)

    def test_a_message_to_another_agent_takes_the_link_along(self):
        import agent_roles
        self.run_it("block", self.other, "later", "--owner", "t9")
        path = raw_words.folder(self.root) / f"{self.other}.md"
        with patch.object(agent_roles, "send", return_value=(0, "t9")) as send, contextlib.redirect_stdout(io.StringIO()):
            agent_roles.main(["send", "orchestrator", "--cwd", str(self.root), f"please take {self.other}"])
            agent_roles.main(["send", "orchestrator", "--cwd", str(self.root), "the build is green"])
        first, second = [c.args[3] for c in send.call_args_list]
        self.assertIn(str(path), first)
        self.assertEqual(second, "the build is green")
        ob.store_add(self.root, dict(t="block", id=f"{self.first}-1", owner="t9", reason="x"))
        with contextlib.redirect_stderr(io.StringIO()), patch.object(agent_roles, "seats", return_value={}):
            agent_roles.ask_up(f"{self.first}-1", "which one?", self.root)
        self.assertEqual(self.rows()[f"{self.first}-1"]["words"], [self.first])


if __name__ == "__main__":
    unittest.main()
