#!/usr/bin/env python3
"""28 Dec 2026: a wish of his was handed to another agent with an agent's summary and none of his own words."""
import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
TEMP = tempfile.mkdtemp()
os.environ.update(AGENT_OUTCOME_STATE=TEMP + "/outcomes.json", AGENT_SENDS_STORE=TEMP + "/sends.jsonl", AGENT_ORCHESTRATOR_LOG=TEMP + "/log.jsonl", AGENT_PROMPT_STATE=TEMP + "/prompts",
                  AGENT_OBLIGATION_EVENTS=TEMP + "/state/events.jsonl", DECISION_LEDGER_HOME=TEMP + "/state", OBLIGATIONS_PR_STATES="{}", OBLIGATIONS_LIVE="", HC_TERMINAL_ID="t7")
import obligations as ob  # noqa: E402
import raw_words  # noqa: E402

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
        path = raw_words.folder() / f"{ident}.md"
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
        self.assertIn("is no message he typed", self.run_it("block", ident, "next week", "--owner", "t9", "--words", "work-ask-nothing", ok=False))
        self.run_it("block", ident, "next week", "--owner", "t9")
        self.whole(ident, FIRST, LATER)

    def test_work_that_is_not_put_off_or_not_his_is_never_stopped(self):
        self.run_it("add", "the export page Simon asked for", "--next", "building it now")
        self.run_it("add", "read the disk numbers", "--next", "read them", "--due", self.until())
        self.run_it("add", "his words are quoted wrong in a test", "--next", "repair it", "--owner", "t9", "--words", "none")
        for row in [r for r in self.rows().values() if r["source"] == "promise"]:
            self.run_it("block", row["id"], "waits for the build")
            self.run_it("close", row["id"], "--evidence", "https://github.com/o/r/pull/1")
        self.assertIn("is his own message", self.run_it("block", self.other, "later", "--until", self.until(), "--words", "none", ok=False))

    def test_a_number_that_is_no_pull_request_brings_no_message(self):
        ob.store_add(self.root, dict(t="open", id="p1", source="promise", owner="t7", item="the 4100 rows of the export", next="count them", pr=""))
        self.run_it("block", "p1", "count them", "--owner", "t9")
        self.assertFalse(self.rows()["p1"].get("words"))

    def test_each_machine_can_write_the_file_again(self):
        self.run_it("block", self.other, "answer him", "--owner", "t9")
        path = raw_words.folder() / f"{self.other}.md"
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


if __name__ == "__main__":
    unittest.main()
