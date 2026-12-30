#!/usr/bin/env python3
"""A live conversation is read as it goes (bin/reply_watch.py), with a FAKE reader and a fake clock: no Slack, no model,
no terminal. 30 Dec 2026: a teammate answered 38 seconds after our message and Simon had to say so."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import herdr_fake  # noqa: E402

FAKE = herdr_fake.cut_off()  # before anything below is imported: no line of this file can reach a live terminal
T = Path(tempfile.mkdtemp())
os.environ.update(AGENT_MACHINE_HEALTH="off", AGENT_DELEGATED_WORKER="0", AGENT_ROLE="orchestrator",
                  REPLY_WATCH_SPAWN="off", OBLIGATIONS_PR_STATES="{}",
                  OBLIGATIONS_LIVE="", AGENT_PROMPT_STATE=str(T / "prompt"), AGENT_OUTCOME_STATE=str(T / "outcomes.json"))
os.environ.pop("CLAUDE_PROJECT_DIR", None)
import obligations as ob  # noqa: E402
import reply_watch as rw  # noqa: E402

DM, DM2, ROOM = "D0000TEST01", "D0000TEST02", "C0000TEST01"
ME, MATE = "U000SELF01", "U000MATE01"
SENT = 1797700000.000100

READER = '''import json, os, pathlib, re, sys
base = pathlib.Path(%r)
prompt = pathlib.Path(sys.argv[1]).read_text()
with (base / "asked").open("a") as f:
    f.write(json.dumps([os.environ["REPLY_WATCH_NOW"], sys.argv[2:], prompt]) + "\\n")
world = json.loads((base / "world.json").read_text())
seen = {key: [m for m in rows if float(m["ts"]) <= float(os.environ["REPLY_WATCH_NOW"])] for key, rows in world.items()}
print("REPLY_WATCH_BEGIN\\n" + json.dumps(seen) + "\\nREPLY_WATCH_END")
'''


def message(at, text, uid=MATE, name="Ana Test"):
    return {"ts": "%.6f" % at, "user": uid, "name": name, "text": text}


class Live(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(dir=T))
        self.cwd = self.base / "repo"
        self.cwd.mkdir()
        (self.base / "reader.py").write_text(READER % str(self.base))
        patcher = patch.dict(os.environ, {"REPLY_WATCH_STATE": str(self.base / "state"), "DECISION_LEDGER_HOME": str(self.base / "state"),
                                          "AGENT_OBLIGATION_EVENTS": str(self.base / "state" / "events.jsonl"),
                                          "REPLY_WATCH_READER": sys.executable + " " + str(self.base / "reader.py"),
                                          "REPLY_WATCH_NOW": str(SENT), "HC_TERMINAL_ID": "t5"})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("REPLY_WATCH_READER_2", None)
        self.delivered, self.alive = [], True
        self.world({})

    # the fakes
    def sender(self, to, line, *, profile, cwd):
        if to and not self.alive:
            return False
        self.delivered.append((float(os.environ["REPLY_WATCH_NOW"]), to or "orchestrator", line))
        return True

    def world(self, rows):
        (self.base / "world.json").write_text(json.dumps(rows))

    def asked(self):
        path = self.base / "asked"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def sleep(self, seconds):
        os.environ["REPLY_WATCH_NOW"] = str(float(os.environ["REPLY_WATCH_NOW"]) + max(seconds, 1))

    def send(self, channel=DM, at=SENT, text="The build is up.", thread=""):
        args = {"channel_id": channel, "message": text, **({"thread_ts": thread} if thread else {})}
        rw.hook({"hook_event_name": "PostToolUse", "tool_name": "mcp__claude_ai_Slack__slack_send_message", "tool_input": args,
                 "tool_response": {"message_ts": "%.6f" % at}, "cwd": str(self.cwd), "session_id": "talking"})

    def run_reader(self):
        rw.live(rw.profile_of(str(self.cwd)), self.sender, sleep=self.sleep)

    def mine(self, at=SENT):
        return message(at, "The build is up.", uid=ME, name="Me")

    # the runs
    def test_a_reply_after_38_seconds_reaches_the_talking_session(self):
        self.send()
        self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 38, "which branch is it on")]})
        self.run_reader()
        at, terminal, line = self.delivered[0]
        self.assertEqual((terminal, len(self.delivered)), ("t5", 1))
        self.assertLessEqual(at - (SENT + 38), 180)
        self.assertTrue(line.startswith("[from reply-watch] Ana Test wrote"), line)
        self.assertNotIn("which branch", line)
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            rw.main(["show", line.split("reply_watch.py show ")[1].split()[0].rstrip("."), "--cwd", str(self.cwd)])
        self.assertIn("which branch is it on", shown.getvalue())
        self.assertIn("never", shown.getvalue())

    def test_a_message_that_asks_nothing_is_live_and_opens_no_row(self):
        self.send(text="Done, it is merged.")
        self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 100, "thanks")]})
        self.run_reader()
        self.assertEqual(len(self.delivered), 1)
        root = rw._obligations()._root(str(self.cwd))
        self.assertEqual([o for o in ob.store_state(root)[0].values() if o.get("source") == "reply-watch"], [])

    def test_a_send_by_the_fresh_start_is_live_for_the_session_that_started_it(self):
        draft = self.base / "draft.txt"
        draft.write_text("It is up.")
        link = f"https://example.slack.com/archives/{DM}/p{str(int(SENT))}000100"
        with contextlib.redirect_stdout(io.StringIO()):
            rw.main(["sent", link, "--text-file", str(draft), "--cwd", str(self.cwd)])
        with patch.dict(os.environ, AGENT_DELEGATED_WORKER="1"):  # the hook inside the new process
            self.send()
        self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 38, "ok")]})
        self.run_reader()
        self.assertEqual([terminal for _, terminal, _ in self.delivered], ["t5"])

    def test_a_dead_first_route_hands_the_read_to_the_next_one(self):
        dead = self.base / "dead.py"
        dead.write_text("print('REFUSED: 404 Server not found')\n")
        with patch.dict(os.environ, REPLY_WATCH_READER_2=sys.executable + " " + str(dead)):
            self.send()
            self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 38, "ok")]})
            self.run_reader()
        self.assertEqual(len(self.delivered), 1)
        self.assertIn("Ana Test wrote", self.delivered[0][2])

    def test_45_quiet_minutes_end_the_reader_and_each_message_starts_them_again(self):
        self.send()
        self.world({f"{DM} {SENT:.6f}": [self.mine()]})
        self.run_reader()
        times = [float(row[0]) - SENT for row in self.asked()]
        self.assertLessEqual(max(times), 45 * 60)
        self.assertGreater(max(times), 40 * 60)
        self.assertLessEqual(len(times), 19, "reads in a quiet 45 minutes")
        self.assertEqual((self.delivered, rw.live_entries(rw.profile_of(str(self.cwd)))), ([], {}))
        (self.base / "asked").unlink()
        os.environ["REPLY_WATCH_NOW"] = str(SENT)
        self.send()
        self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 2400, "still there?"), message(SENT + 4800, "hello")]})
        self.run_reader()
        self.assertEqual(len(self.delivered), 2)
        self.assertGreater(max(float(row[0]) for row in self.asked()), SENT + 4800 + 40 * 60)

    def test_two_conversations_share_one_reader(self):
        self.send()
        self.send(DM2, SENT + 1)
        self.send(ROOM, SENT + 2)
        self.world({f"{DM} {SENT:.6f}": [self.mine()], f"{DM2} {SENT + 1:.6f}": [self.mine(SENT + 1), message(SENT + 60, "yo", name="Bo Test")],
                    f"{ROOM} {SENT + 2:.6f}": [self.mine(SENT + 2)]})
        inner = []
        real = self.sleep

        def nested(seconds):
            if not inner:
                inner.append(None)
                before = len(self.asked())
                rw.live(rw.profile_of(str(self.cwd)), self.sender, sleep=real)  # a second reader while the first one runs
                inner[0] = len(self.asked()) - before
            real(seconds)

        rw.live(rw.profile_of(str(self.cwd)), self.sender, sleep=nested)
        self.assertEqual(inner, [0])
        times = [row[0] for row in self.asked()]
        self.assertEqual(len(times), len(set(times)), "one run reads all of them")
        first = self.asked()[0][2]
        for channel in (DM, DM2, ROOM):
            self.assertIn(channel, first)
        self.assertEqual(len(self.delivered), 1)

    def test_a_teammate_writing_in_a_watched_one_makes_it_live_again(self):
        root = rw._obligations()._root(str(self.cwd))
        rw.add_watch(root, "talking", {"channel": DM, "ts": "%.6f" % SENT, "text": "can you check it?"})
        os.environ["REPLY_WATCH_NOW"] = str(SENT + 3600)  # long quiet: the 20-minute pace holds
        self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 3590, "checked")]})
        rw._remember_self(ME)
        rw.poll(root, "talking", str(self.cwd), force=True)
        self.run_reader()
        self.assertEqual([to for _, to, _ in self.delivered], ["t5"])

    def test_only_a_read_that_shows_the_whole_conversation_marks_it_seen(self):
        self.send()
        self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 38, "ok")]})
        newer = [message(SENT + 50, "in the thread")]
        rw.mark_seen(DM, "%.6f" % SENT, newer, str(self.cwd))
        self.run_reader()
        self.assertEqual(len(self.delivered), 1, "a thread read may have missed a direct message")
        self.delivered.clear()
        os.environ["REPLY_WATCH_NOW"] = str(SENT)
        self.send()
        rw.mark_seen(DM, "", newer, str(self.cwd))
        self.run_reader()
        self.assertEqual(self.delivered, [], "what the session read itself is not handed to it again")

    def test_in_a_channel_only_the_thread_is_ours(self):
        self.send(ROOM)
        self.world({f"{ROOM} {SENT:.6f}": [self.mine()]})
        self.run_reader()
        prompt = self.asked()[0][2]
        self.assertNotIn("top-level messages", prompt)
        self.send(ROOM)
        self.assertEqual(rw.before_send(ROOM, "", str(self.cwd))[0], 4)

    def test_the_talking_session_gone_sends_it_to_the_orchestrator(self):
        self.send()
        self.alive = False
        self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 38, "ok")]})
        self.run_reader()
        self.assertEqual([to for _, to, _ in self.delivered], ["orchestrator"])

    def test_three_failed_reads_say_so_once(self):
        self.send()
        (self.base / "reader.py").write_text("print('REFUSED: no Slack here')\n")
        self.run_reader()
        self.assertEqual(len(self.delivered), 1)
        at, _, line = self.delivered[0]
        self.assertIn("3 reads in a row failed", line)
        self.assertLessEqual(at - SENT, 8 * 60)

    def test_the_real_sender_only_ever_meets_the_stand_in_here(self):
        self.assertEqual(shutil.which("hc"), os.environ["AGENTS_HERDR_BIN"])
        self.assertFalse(rw.send_line("t999", "[from test] x", profile="personal", cwd=str(self.cwd)))
        self.assertFalse(rw.send_line("", "[from test] x", profile="personal", cwd=str(self.cwd)))
        self.assertEqual(FAKE.sent, [])
        with self.assertRaises(TypeError):
            rw.live("personal")  # no sender, no run
        self.send()
        self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 38, "ok")]})
        rw.live(rw.profile_of(str(self.cwd)), rw.send_line, sleep=self.sleep)
        self.assertEqual(FAKE.sent, [])
        root = rw._obligations()._root(str(self.cwd))
        rows = [o for o in ob.store_state(root)[0].values() if o.get("source") == "reply-watch"]
        self.assertEqual([o["reply"]["text"] for o in rows], ["ok"], "nobody to hand it to: a row keeps it")

    def test_the_read_right_before_a_send_shows_what_is_new_and_only_stops(self):
        self.send()
        os.environ["REPLY_WATCH_NOW"] = str(SENT + 90)
        self.world({f"{DM} {SENT:.6f}": [self.mine(), message(SENT + 80, "wait, use the other branch")]})
        payload = {"hook_event_name": "PreToolUse", "tool_name": "mcp__claude_ai_Slack__slack_send_message",
                   "tool_input": {"channel_id": DM, "message": "Merging it."}, "cwd": str(self.cwd), "session_id": "talking"}
        first = json.loads(rw.hook(payload))["hookSpecificOutput"]
        self.assertEqual(first["permissionDecision"], "deny")
        self.assertIn("wait, use the other branch", first["permissionDecisionReason"])
        self.assertEqual(rw.hook(payload), "", "shown once, then it says nothing: never an allow")
        (self.base / "reader.py").write_text("print('REFUSED: down')\n")
        self.assertEqual(rw.hook(payload), "", "a failed read adds no stop")
        code, lines = rw.before_send(DM, "", str(self.cwd))
        self.assertEqual(code, 4)
        self.assertIn("not checked", lines[0])


if __name__ == "__main__":
    unittest.main()
