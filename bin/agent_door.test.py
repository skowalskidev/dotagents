#!/usr/bin/env python3
"""bin/agent_door.py on stand-in terminals: who may write to whom, the count, and a refusal that loses nothing."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_door as door  # noqa: E402
import worker_liveness as wl  # noqa: E402


def terminal(address, parent=None, **labels):
    return address, {"address": address, "parent": parent, "labels": dict({"profile": "work"}, **labels), "status": {"app": "claude"}}


FLEET = dict([
    terminal("orc", role="orchestrator"), terminal("rev", role="reviewer"),
    terminal("other", role="orchestrator", profile="client"),
    terminal("cfg", "orc", role="sub-orchestrator", scope="config", profile="own"),
    terminal("w1", "orc", launch_id="1"), terminal("box/w2", "orc", launch_id="2"), terminal("helper", "w1", launch_id="3"),
    terminal("fix", "rev", launch_id="4"), terminal("c1", "cfg", launch_id="5", profile="own"),
    terminal("c2", "cfg", launch_id="6", scope="config", profile="own"), terminal("client-w", "other", launch_id="7", profile="client"),
    terminal("orphan", launch_id="8"), terminal("chat"),
    ("shell", {"address": "shell", "parent": None, "labels": {}, "agent": "zsh"}),
])


def get(address):
    return FLEET.get(address, {})


class Door(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"AGENT_DOOR_STATE": tmp.name + "/door"})
        env.start()
        self.addCleanup(env.stop)

    def say(self, pairs):
        return {f"{a}>{b}": door.verdict(door.who(a, get), door.who(b, get))[0] for a, b in (p.split(">") for p in pairs.split())}

    def test_the_table_lets_work_flow_and_keeps_one_boss(self):
        """The two weeks of messages replayed on 23 Dec 2026, by kind."""
        ok = self.say("orc>w1 orc>rev rev>orc rev>fix w1>orc fix>rev box/w2>w1 w1>box/w2 w1>helper helper>w1 w1>rev rev>w1 orc>cfg "
                      "rev>cfg cfg>orc cfg>rev cfg>other cfg>c1 c1>cfg c1>c2 chat>rev chat>cfg")
        self.assertEqual({k for k, v in ok.items() if v != "ok"}, set())
        no = self.say("orc>fix orc>c1 orc>client-w orc>other w1>fix w1>cfg w1>c1 c1>w1 c1>orc c1>rev rev>c1 rev>client-w "
                      "client-w>rev client-w>w1 cfg>w1")
        self.assertEqual({k for k, v in no.items() if v != "refuse"}, set())

    def test_what_it_cannot_judge_goes_through(self):
        self.assertEqual(set(self.say("gone>orc orc>gone orphan>orc orc>shell").values()), {"unknown"})

    def test_a_refusal_names_the_owner(self):
        for pair, owner in (("w1>fix", "your parent, orc"), ("orc>fix", "the one it works for, rev"),
                            ("orc>c1", "agent_roles.py send sub-orchestrator --scope config"), ("c1>orc", "your parent, cfg")):
            a, b = pair.split(">")
            self.assertIn(owner, door.verdict(door.who(a, get), door.who(b, get))[1], pair)

    def test_counting_turns_nothing_away_and_refusing_loses_no_text(self):
        rules = door.table()
        with patch.object(door, "table", return_value=dict(rules, mode="count")):
            self.assertEqual(door.check("fix", "do it my way", "orc", get), "")
            self.assertEqual(door.check("w1", "go on", "orc", get), "")
        self.assertEqual([(r["verdict"], r.get("text")) for r in door.rows(1)], [("refuse", "do it my way"), ("ok", None)])
        self.assertIn("orc -> fix, belongs to the one it works for, rev: do it my way", door.report(1))
        with patch.object(door, "table", return_value=dict(rules, mode="refuse")):
            self.assertEqual(door.check("w1", "go on", "orc", get), "")
            said = door.check("fix", "do it my way", "orc", get)
        kept = Path(said.split("kept in ")[1].split(";")[0])
        self.assertIn("NOT SENT", said)
        self.assertIn("rev", said)
        self.assertEqual((kept.read_text(), kept.stat().st_mode & 0o777), ("do it my way", 0o600))

    def test_the_hook_turns_a_raw_send_away_only_in_refuse_mode(self):
        payload = {"hook_event_name": "PreToolUse", "session_id": "s", "tool_input": {"command": "hc send fix '[from orc] do it my way'"}}
        rules = door.table()
        for mode, denied in (("count", False), ("refuse", True)):
            with patch.dict(os.environ, {"HC_TERMINAL_ID": "orc", "WORKER_LIVENESS_STATE": os.environ["AGENT_DOOR_STATE"]}), \
                    patch.object(door, "table", return_value=dict(rules, mode=mode)), patch("agent_sends.note"), \
                    patch.object(wl, "hc_json", side_effect=lambda args, **_: get(args[1])), patch("builtins.print") as out, \
                    patch.object(sys, "stdin", new=__import__("io").StringIO(json.dumps(payload))):
                wl.main(["delivery-hook"])
            self.assertEqual("deny" in str(out.call_args_list), denied, mode)

    def test_the_fleet_report_names_a_machine_that_did_not_answer(self):
        with patch("agent_sends._remotes", return_value=["box", "gone"]), \
                patch.object(door.subprocess, "run", side_effect=[type("R", (), {"stdout": json.dumps([{"at": 1, "from": "a", "to": "b", "sender": "worker",
                                                                  "recipient": "worker", "verdict": "ok"}])})(), OSError("down")]):
            said = door.report(1, fleet=True)
        self.assertIn("1 ok", said)
        self.assertIn("NO ANSWER from gone", said)


if __name__ == "__main__":
    unittest.main()
