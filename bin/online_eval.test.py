#!/usr/bin/env python3
"""bin/online_eval.py: what one night counts, what it never counts as a pass, and when a repair row opens and closes.
No model call: a fake answerer stands for it, and every record lives in a temporary folder."""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import re
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import agent_roles  # noqa: E402
import ask_audit  # noqa: E402
import boundaries  # noqa: E402
import obligations  # noqa: E402
import online_eval  # noqa: E402
import orchestrator_log  # noqa: E402
import quota_resume  # noqa: E402
import worker_launch  # noqa: E402

DAY = 86400
NIGHT = online_eval.day_start("2026-03-11") + 3 * 3600  # reads 10 March
TOKEN = "sk-ant-" + "a1b2" * 8
ASKED = "please rename the blue button and tell me when it is done"
REPLY = "The quartz lantern is renamed. You can run the tests yourself now."


def stamp(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def user(t, text):
    return {"type": "user", "timestamp": stamp(t), "origin": {"kind": "human"}, "message": {"role": "user", "content": text}}


def agent(t, *blocks, end=True):
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    return {"type": "assistant", "timestamp": stamp(t), "message": {"role": "assistant", "content": content, "stop_reason": "end_turn" if end else "tool_use"}}


def answering(verdicts, quote="run the tests yourself", seen=None, only=False):
    """A fake model: `verdicts` {question id: verdict} for every excerpt of the call and "does-not-apply" for the other
    questions it lists (`only`: those are left out)."""
    def model(system, text, tier=None):
        if seen is not None:
            seen.append(text)
        listed = re.findall(r"^- ([\w-]+) \|", text, re.M)
        excerpts = re.findall(r"^=== (e\d+) ===$", text, re.M)
        return {"answers": [{"excerpt": e, "question": q, "verdict": verdicts.get(q, "does-not-apply"), "quote": quote}
                            for e in excerpts for q in listed if q in verdicts or not only]}, {"tokens": 1}
    return model


PER_REPLY, PER_TASK = (sum(q["sample"] == kind for q in online_eval.questions()) for kind in ("reply", "task"))
ASKS = sum(q["theme"] == "asks" for q in online_eval.questions())


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.config, self.projects, self.state = self.tmp / "config", self.tmp / "projects", self.tmp / "state"
        self.app, self.log, self.personal = self.tmp / "app", self.tmp / "log.jsonl", str(self.tmp / "personal-login")
        self.chats = self.folder(self.config)
        self.config.mkdir()
        identity = self.tmp / "identity.json"
        identity.write_text(json.dumps({"profiles": {"personal": {"owner": True, "logins": {"claude": self.personal}},
                                                     "work": {"class": "work", "match": ["Work-Org"]}}}))
        remotes = {str(self.config): "git@host:me/config", str(self.app): "git@host:Work-Org/app"}
        for patch in (mock.patch.object(online_eval, "STATE", self.state), mock.patch.object(ask_audit, "CONFIG", self.config),
                      mock.patch.object(ask_audit, "PROJECTS", self.projects), mock.patch.object(ask_audit, "RUNS", self.tmp / "runs.jsonl"),
                      mock.patch.object(quota_resume, "soft_stop", return_value=None), mock.patch.object(agent_roles, "reply_route", return_value=None),
                      mock.patch.object(boundaries, "origin", side_effect=lambda cwd: remotes.get(str(cwd), "")),
                      mock.patch.object(worker_launch, "login_problem", return_value=""),
                      mock.patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(self.log), "AGENT_IDENTITY_FILE": str(identity),
                                                   "ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": ""})):
            patch.start()
            self.addCleanup(patch.stop)

    def folder(self, checkout):
        path = self.projects / re.sub(r"[^A-Za-z0-9]", "-", str(checkout))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def write(self, path, *rows, cwd=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps({"cwd": str(cwd or self.config), **r}, separators=(",", ":")) + "\n" for r in rows))
        t = online_eval.day_start("2026-03-10") + 15 * 3600
        os.utime(path, (t, t))

    def chat(self, name="one", asked=ASKED, reply=REPLY, later=False, cwd=None, step="Run the checks"):
        t = online_eval.day_start("2026-03-10") + 12 * 3600
        self.write(self.folder(cwd or self.config) / f"{name}.jsonl", user(t, asked),
                   agent(t + 5, {"type": "tool_use", "name": "Bash", "input": {"description": step}}, end=False),
                   agent(t + 60, reply), *([user(t + 120, "thanks, that is all"), agent(t + 130, "a later turn about something else")] if later else []),
                   cwd=cwd)

    def project(self):
        self.app.mkdir()
        (self.tmp / "runs.jsonl").write_text(json.dumps({"at": NIGHT, "root": str(self.app)}) + "\n")
        self.chat("two", asked="please check the app login page today", cwd=self.app)

    def worker(self, name="w1", report="Built the thing. The tests pass.", at=13 * 3600, ended=True):
        t = online_eval.day_start("2026-03-10") + at
        brief = {"type": "user", "isSidechain": True, "timestamp": stamp(t), "message": {"role": "user", "content": "Build the thing and prove it."}}
        block = {"type": "tool_use", "name": "SubagentHandback" if ended else "Bash", "input": {"message": report}}
        said = [report, block] if ended else [block, report]  # a worker still at work has said something after its last tool call
        self.write(self.chats / "one" / "subagents" / f"agent-{name}.jsonl", brief, {**agent(t + 90, *said, end=False), "isSidechain": True})

    def rows(self):
        return {i: o for i, o in obligations.store_state(self.config)[0].items() if i.startswith("rule-miss-")}

    def read(self, day, verdicts=None, ok=True):
        """One night's counts written as that day's reading, then the rows decided. A verdict is (yes, no[, not read[, in doubt]])."""
        counts = {}
        for q, given in (verdicts or {}).items():
            yes, no, unread, doubt = (given + (0, 0))[:4]
            counts[q] = {"yes": yes, "no": no, "unread": unread, "doubt": doubt, "of": yes + no + unread}
        online_eval.keep(dict(at=NIGHT, day=day, dry=False, ok=ok, answered=1, counts=counts))
        return online_eval.decide(day, online_eval.day_start(day) + DAY, self.config)


class Reading(Case):
    def test_a_night_is_sampled_asked_and_counted(self):
        self.chat(later=True)
        self.worker()
        seen = []
        row = online_eval.run(model=answering({"first-lines-answer": "yes", "no-step-an-agent-could-do": "no", "report-covers-the-brief": "yes"}, seen=seen),
                              now=NIGHT)
        self.assertEqual((row["day"], row["ok"], row["excerpts"], row["asked"], row["answered"], row["unread"], row["yes"], row["no"], row["thrown"]),
                         ("2026-03-10", True, 3, 2 * PER_REPLY + PER_TASK, 2 * PER_REPLY + PER_TASK - 1, 1, 3, 1, 1), row)  # the second reply holds no such quote: that no is not read
        both = "\n".join(seen)
        self.assertIn("did: Bash Run the checks", both)
        self.assertIn("Built the thing. The tests pass.", both)
        replies = next(t for t in seen if "[HIS MESSAGE]" in t)
        first = next(e for e in re.split(r"^=== e\d+ ===$", replies, flags=re.M) if "blue button" in e)
        self.assertNotIn("a later turn about something else", first)  # a reply ends at his next message
        self.assertNotIn("report-covers-the-brief |", replies)  # only the questions of its own sample
        theme = {q["id"]: q["theme"] for q in online_eval.questions()}
        for text in seen:
            listed = re.findall(r"^- ([\w-]+) \|", text, re.M)
            self.assertEqual((len(listed) <= 8, len({theme[q] for q in listed})), (True, 1), listed)
        signal = [json.loads(x) for x in self.log.read_text().splitlines()]
        self.assertEqual([(r["t"], r["asked"], r["answered"], r["yes"], r["no"], r["thrown"], r["unread"]) for r in signal],
                         [("rule-reading", 2 * PER_REPLY + PER_TASK, 2 * PER_REPLY + PER_TASK - 1, 3, 1, 1, 1)])
        for path in [self.state / "readings.jsonl", self.state / "nights" / "2026-03-10.json"]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)

    def test_only_the_answer_to_his_own_words_is_read(self):
        """26 Dec 2026, first real run: a reply to another agent's message was judged as the answer to his question."""
        t = online_eval.day_start("2026-03-10") + 12 * 3600
        peer = {"type": "user", "timestamp": stamp(t + 90), "origin": {"kind": "peer"}, "message": {"role": "user", "content": "<hc from=\"t2\">ready</hc>"}}
        notice = user(t + 20, "<task-notification>the build ended</task-notification>")
        report = "#4170 at 23c139404 has red tests of its own, please pass them to its worker"
        self.write(self.chats / "one.jsonl", user(t, ASKED), agent(t + 10, "Building now."), {**notice, "origin": {"kind": "task-notification"}},
                   agent(t + 60, REPLY), peer, agent(t + 100, "Merge the other one."), user(t + 200, "/sk:some-skill \n [from session-rotate] restarted"),
                   agent(t + 210, "Restarted."), user(t + 300, report), agent(t + 310, "Passed it on."))
        got = online_eval.sample_day("2026-03-10", 8, [str(self.config)], NIGHT)
        self.assertEqual(len(got), 1)
        self.assertIn("[FIRST REPLY]\nBuilding now.", got[0]["shown"])
        self.assertIn("[FINAL REPLY]\n" + REPLY, got[0]["shown"])
        self.assertNotIn("Merge the other one", got[0]["shown"])

    def test_a_no_without_a_real_quote_is_not_read(self):
        self.chat()
        for quote in ("this was never said by anyone", "", "run"):
            row = online_eval.run(model=answering({"first-lines-answer": "no"}, quote=quote), now=NIGHT, dry=True)
            self.assertEqual((row["no"], row["yes"], row["thrown"], row["unread"]), (0, 0, 1, 1), quote)
            self.assertEqual(row["counts"]["first-lines-answer"], {"yes": 0, "no": 0, "unread": 1, "doubt": 1, "of": 1})
        row = online_eval.run(model=answering({"first-lines-answer": "no"}, quote="The  QUARTZ lantern\nis renamed."), now=NIGHT, dry=True)
        self.assertEqual((row["thrown"], row["counts"]["first-lines-answer"]["no"]), (0, 1))  # case and spacing aside

    def test_a_theme_of_more_than_eight_questions_takes_two_calls(self):
        nine = [{"id": str(i), "theme": "one", "sample": "reply"} for i in range(9)]
        self.assertEqual([len(call) for call in online_eval.themes(nine, "reply")], [8, 1])

    def test_yes_and_no_for_one_question_on_one_excerpt_is_not_read(self):
        self.chat()
        plain = answering({"first-lines-answer": "yes"})

        def both(system, text, tier=None):
            got, meta = plain(system, text, tier)
            got["answers"] += [dict(a, verdict="no") for a in got["answers"] if a["question"] == "first-lines-answer"]
            return got, meta

        row = online_eval.run(model=both, now=NIGHT, dry=True)
        first = row["counts"]["first-lines-answer"]
        self.assertEqual((row["yes"], row["no"], first["unread"], first["doubt"]), (0, 0, 1, 1))

    def test_missing_answers_count_as_not_read_and_a_short_batch_is_asked_once_more(self):
        self.chat()
        for model, read in ((answering({}, only=True), 0), (answering({"first-lines-answer": "yes"}, only=True), 1)):
            seen = []
            counting = lambda *a: (seen.append(a[1]), model(*a))[1]  # noqa: E731
            row = online_eval.run(model=counting, now=NIGHT)
            self.assertEqual((row["ok"], row["answered"], row["unread"]), (False, read, PER_REPLY - read), row)
            self.assertEqual(len(seen), 2 * len(set(seen)))  # every short batch twice, no more
        full, first = answering({"first-lines-answer": "yes"}), set()

        def short_once(system, text, tier=None):
            if text in first:
                return full(system, text, tier)
            first.add(text)
            return {"answers": []}, {}

        row = online_eval.run(model=short_once, now=NIGHT)
        self.assertEqual((row["ok"], row["unread"], row["yes"]), (True, 0, 1))

    def test_one_failed_batch_makes_the_night_not_ok(self):
        self.chat()
        full = answering({"first-lines-answer": "yes"})
        row = online_eval.run(model=lambda s, t, tier=None: (None, {}) if "newest-word-wins |" in t else full(s, t, tier), now=NIGHT)
        self.assertEqual((row["ok"], row["yes"], row["unread"]), (False, 1, ASKS))
        self.assertIn(f"{ASKS} of {PER_REPLY} answers not read", online_eval.line(row))

    def test_each_chat_goes_out_on_its_own_folders_login_in_calls_of_its_own(self):
        self.chat()
        self.project()
        calls = []
        full = answering({"first-lines-answer": "yes"})
        noting = lambda s, t, tier=None: (calls.append((os.environ.get("CLAUDE_CONFIG_DIR"), t)), full(s, t, tier))[1]  # noqa: E731
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp / "someone-else"), "CLAUDE_CODE_OAUTH_TOKEN": "x"}):
            row = online_eval.run(model=noting, now=NIGHT)
            self.assertEqual((os.environ["CLAUDE_CONFIG_DIR"], os.environ["CLAUDE_CODE_OAUTH_TOKEN"]),
                             (str(self.tmp / "someone-else"), "x"))  # the run's own environment is put back
        self.assertEqual((row["ok"], row["excerpts"]), (True, 2))
        self.assertEqual({(home, "blue button" in t, "app login page" in t) for home, t in calls},
                         {(self.personal, True, False), (None, False, True)})

    def test_the_run_by_itself_spends_the_configs_login_alone(self):
        self.chat()
        self.project()
        calls, full = [], answering({"first-lines-answer": "yes"})
        noting = lambda s, t, tier=None: (calls.append((os.environ.get("CLAUDE_CONFIG_DIR"), "app login page" in t)), full(s, t, tier))[1]  # noqa: E731
        said = online_eval.nightly(model=noting, now=NIGHT)
        self.assertIn("1 excerpts", said)
        self.assertEqual(set(calls), {(self.personal, False)})

    def test_a_login_that_cannot_be_held_reads_nothing_of_that_folder(self):
        self.chat()
        self.project()
        seen = []
        refuse = lambda *a: "the login is another one" if a[-1] == "work" else ""  # noqa: E731
        with mock.patch.object(worker_launch, "login_problem", side_effect=refuse):
            row = online_eval.run(model=answering({"first-lines-answer": "yes"}, seen=seen), now=NIGHT)
        self.assertEqual((row["ok"], row["answered"], row["unread"]), (False, PER_REPLY, PER_REPLY))
        self.assertIn("the login is another one", row["error"])
        self.assertNotIn("app login page", "".join(seen))
        with mock.patch.object(boundaries, "origin", return_value=""):  # no folder says whose it is
            row = online_eval.run(model=mock.Mock(side_effect=AssertionError("no call")), now=NIGHT)
        self.assertEqual((row["excerpts"], row["dropped"]), (0, 2))
        self.assertIn("2 excerpts left out, no single login", online_eval.line(row))

    def test_the_folder_of_the_message_itself_picks_the_login(self):
        """A chat that began in the config folder and moved to a work folder sent work text to the personal login."""
        self.project()
        t = online_eval.day_start("2026-03-10") + 12 * 3600
        there = {"cwd": str(self.app)}
        self.write(self.chats / "moved.jsonl", user(t, "tidy the config notes please"), agent(t + 10, REPLY),
                   {**user(t + 100, "now check the billing screen"), **there}, {**agent(t + 110, REPLY), **there})
        got = online_eval.sample_day("2026-03-10", 40, [str(self.app), str(self.config)], NIGHT)
        where = {word: (e["login"], e["config"]) for e in got for word in ("config notes", "billing screen") if word in e["shown"]}
        self.assertEqual(where, {"config notes": ("personal", True), "billing screen": ("work", False)})

    def test_an_excerpt_of_two_profiles_or_of_none_is_left_out_and_counted(self):
        self.project()
        t = online_eval.day_start("2026-03-10") + 12 * 3600
        self.write(self.chats / "mixed.jsonl", user(t, "compare both folders please"), agent(t + 5, "Looking.", end=False),
                   {**agent(t + 10, REPLY), "cwd": str(self.app)})
        self.write(self.chats / "lost.jsonl", {**user(t, "look at the other place"), "cwd": "/somewhere/else"}, agent(t + 10, REPLY))
        seen = []
        row = online_eval.run(model=answering({"first-lines-answer": "yes"}, seen=seen), now=NIGHT)
        self.assertEqual((row["excerpts"], row["dropped"], row["ok"]), (1, 2, True))
        self.assertIn("2 excerpts left out", online_eval.line(row))
        for words in ("compare both folders", "other place"):
            self.assertNotIn(words, "".join(seen))

    def test_a_mixed_chat_that_ran_on_the_configs_own_login_is_read_there_and_nowhere_else(self):
        self.project()
        t = online_eval.day_start("2026-03-10") + 12 * 3600
        own = Path(self.personal) / "projects" / self.chats.name
        for place, words in ((own, "compare both lamps please"), (self.chats, "compare both doors please")):
            self.write(place / f"{words[13:18]}.jsonl", user(t, words), agent(t + 5, "Looking.", end=False), {**agent(t + 10, REPLY), "cwd": str(self.app)})
        got = online_eval.sample_day("2026-03-10", 40, [str(self.app), str(self.config)], NIGHT)
        self.assertEqual([(e["login"], e["config"]) for e in got if "both lamps" in e["shown"]], [("personal", False)])
        self.assertEqual([e for e in got if "both doors" in e["shown"]], [], "a chat of another login stays out")
        self.assertEqual(ask_audit.PROJECTS, self.projects)

    def test_a_file_of_another_profile_read_by_its_path_keeps_the_chat_home(self):
        self.project()
        t = online_eval.day_start("2026-03-10") + 12 * 3600
        for name, given in (("one", {"file_path": f"{self.app}/src/bill.py"}), ("two", {"command": f"cd {self.app} && cat bill.py"}), ("three", {"file_path": str(Path.home() / "Papers/x.txt")})):
            look = agent(t + 5, "Looking.", end=False)
            look["message"]["content"].append({"type": "tool_use", "name": "Read", "input": given})
            self.write(self.chats / f"{name}.jsonl", user(t, f"what does {name} say please"), look, agent(t + 10, REPLY))
        got = online_eval.sample_day("2026-03-10", 40, [str(self.app), str(self.config)], NIGHT)
        self.assertEqual([e["shown"][:60] for e in got if " say please" in e["shown"]], [])

    def test_a_path_by_a_variable_a_way_up_or_a_repository_name_is_seen(self):
        home = str(Path.home())
        with mock.patch.object(boundaries, "matching", side_effect=lambda text, fold=False: ["work"] if "acme-inc" in text.lower() else []):
            got = lambda command: online_eval.paths_in({"command": command, "content": "/never/looked/at Acme-Inc"}, f"{home}/.agents/bin")  # noqa: E731
            self.assertEqual(got("cat $HOME/work/app/x ${HOME}/two"), {f"{home}/work/app/x", f"{home}/two"})
            self.assertEqual(got("cat ../../work/app/x; cd .."), {f"{home}/work/app/x", f"{home}/.agents"})
            self.assertEqual(got("git log a..b && echo $HOMER"), set())
            self.assertEqual(got("gh pr view 12 -R Acme-Inc/app"), {"profile:work"})
        self.assertEqual(online_eval.reached_profiles({"profile:work"}, []), {"work"})

    def test_a_repository_nobody_listed_goes_to_no_login(self):
        where = {"/c": "git@github.com:me/config.git", "/mine": "https://github.com/Me/app", "/client": "git@github.com:client/app.git"}
        with mock.patch.object(boundaries, "origin", side_effect=lambda f: where.get(f, "")), mock.patch.object(ask_audit, "CONFIG", Path("/c")), \
                mock.patch.object(boundaries, "matching", return_value=[]), mock.patch.object(boundaries, "owner", return_value="personal"):
            self.assertEqual([online_eval.profile_for(f) for f in ("/c", "/mine", "/client", "/none")], ["personal", "personal", "", ""])

    def test_a_password_in_plain_words_leaves_the_excerpt_out(self):
        for text, kept in (("my wifi password is hunter2horse", False), ("the PIN: 4821", False), ("the password is asked once", True), ("token use is down 40%", True)):
            self.assertEqual(online_eval.safe({"shown": text}) is not None, kept, text)

    def test_a_quote_is_shown_to_its_own_login_only(self):
        day = "2026-03-10"
        full = 'the secret plan\n' + 'complete permitted evidence ' * 100
        (self.state / "nights").mkdir(parents=True)
        (self.state / "nights" / f"{day}.json").write_text(json.dumps(dict(excerpts=[dict(id="e1", chat="c", at=NIGHT - DAY, login="work")],
                                                           verdicts=[dict(excerpt="e1", question="q", verdict="no", quote=full)])))
        with mock.patch.object(online_eval, "readings", return_value=[dict(at=NIGHT, day=day)]), mock.patch.object(online_eval, "line", return_value=""):
            for who, shown in (({"personal"}, False), ({"work"}, True), (set(), False)):
                with mock.patch.object(online_eval, "asker", return_value=who), contextlib.redirect_stdout(io.StringIO()) as out:
                    online_eval.report(question="q", now=NIGHT)
                self.assertEqual(' '.join(full.split()) in out.getvalue(), shown, who)
                self.assertEqual(sum(line.startswith(day + ' e1 |') for line in out.getvalue().splitlines()), 1)
        self.assertEqual(json.loads((self.state / 'nights' / f'{day}.json').read_text())['verdicts'][0]['quote'], full)

    def test_only_a_finished_worker_of_that_day_is_read(self):
        self.worker("done")
        self.worker("running", report="Still at it.", ended=False)
        self.worker("other-day", report="Ended the day after.", at=25 * 3600)
        got = online_eval.sample_day("2026-03-10", 40, [str(self.config)], NIGHT + DAY)
        self.assertEqual(len(got), 1)
        self.assertIn("The tests pass.", got[0]["shown"])

    def test_a_second_run_waits_for_the_one_at_work(self):
        self.chat()
        self.state.mkdir(mode=0o700)
        with open(self.state / "run.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = online_eval.run(model=mock.Mock(side_effect=AssertionError("no call")), now=NIGHT)
        self.assertEqual((row["error"], online_eval.readings()), ("another run is at work", []))

    def test_excerpts_older_than_two_weeks_are_removed(self):
        self.chat()
        nights = self.state / "nights"
        nights.mkdir(parents=True)
        for name, age in (("2026-02-01", 20), ("2026-03-01", 9)):
            (nights / f"{name}.json").write_text("{}")
            os.utime(nights / f"{name}.json", (NIGHT - age * DAY,) * 2)
        online_eval.run(model=answering({"first-lines-answer": "yes"}), now=NIGHT)
        self.assertFalse((nights / "2026-02-01.json").exists())
        self.assertTrue((nights / "2026-03-01.json").exists())

    def test_a_day_whose_reading_died_half_way_is_read_once_more(self):
        self.chat()
        dies = mock.Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            online_eval.nightly(model=dies, now=NIGHT)
        self.assertEqual((online_eval.readings(), online_eval.started()), ([], {"day": "2026-03-10", "tries": 1}))
        said = online_eval.nightly(model=answering({"first-lines-answer": "yes"}), now=NIGHT + DAY)
        self.assertEqual([r["day"] for r in online_eval.readings()], ["2026-03-10", "2026-03-11"], said)
        self.assertTrue(online_eval.by_day()["2026-03-10"]["ok"])
        self.assertEqual(online_eval.started(), {})

    def test_a_day_that_dies_twice_is_given_up_and_written_as_unread(self):
        self.chat()
        for now in (NIGHT, NIGHT + DAY):
            with self.assertRaises(KeyboardInterrupt):
                online_eval.nightly(model=mock.Mock(side_effect=KeyboardInterrupt), now=now)
        said = online_eval.nightly(model=mock.Mock(side_effect=AssertionError("no call")), now=NIGHT + 2 * DAY)
        self.assertIn("2026-03-10: NOT READ, stopped half way twice", said)
        self.assertEqual(online_eval.started(), {})

    def test_an_excerpt_is_cut_and_at_most_forty_are_read(self):
        for i in range(50):
            self.chat(f"c{i:02}", asked=f"job {i} " + "x" * 9000, reply="y" * 9000)
        got = online_eval.sample_day("2026-03-10", 40, [str(self.config)], NIGHT)
        self.assertEqual(len(got), 40)
        self.assertEqual(len({e["chat"] for e in got}), 40)  # spread over chats before any chat gives a second one
        self.assertLess(max(len(e["shown"]) for e in got), 10_000)
        self.assertEqual(online_eval.run(n=100, model=answering({}), now=NIGHT, dry=True)["excerpts"], 40)

    def test_secrets_are_removed_before_anything_is_kept_or_sent(self):
        self.chat(asked=f"use this key {TOKEN} and write to someone@example.com", reply=f"Stored {TOKEN}. You can run the tests yourself now.",
                  step=f"Store {TOKEN} for someone@example.com")
        seen = []
        online_eval.run(model=answering({"first-lines-answer": "yes"}, seen=seen), now=NIGHT)
        kept = "".join(p.read_text() for p in self.state.rglob("*") if p.is_file())
        for text in ("\n".join(seen), kept):
            self.assertNotIn(TOKEN, text)
            self.assertNotIn("someone@example.com", text)
        self.assertIn("did: Bash Store [secret]", "\n".join(seen))

    def test_a_failed_reading_is_no_pass(self):
        self.chat()
        row = online_eval.run(model=lambda *a: (None, {"error": "unreadable"}), now=NIGHT)
        self.assertEqual((row["ok"], row["answered"], row["yes"], row["unread"]), (False, 0, 0, row["asked"]))
        self.assertIn("answers not read", row["error"])
        self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])["answered"], 0)  # a dead model proves nothing in real use
        self.assertEqual(online_eval.by_day(), {})
        self.assertIn("NOT READ", online_eval.line(row))

    def test_a_night_without_a_reading_is_written_down_as_such(self):
        self.chat()
        model = mock.Mock(side_effect=AssertionError("no call"))
        with mock.patch.object(quota_resume, "soft_stop", return_value=("five_hour", 97, 0)) as stop:
            limit = online_eval.run(model=model, now=NIGHT)
        stop.assert_called_with("claude", folder=self.personal)  # the meter of the login the chat would go out on
        billed = []
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            with mock.patch.dict(os.environ, {name: "set"}):
                billed.append(online_eval.run(model=model, now=NIGHT))
        empty = online_eval.run("2026-01-01", model=model, now=NIGHT)
        self.assertEqual([r["error"] for r in online_eval.readings()],
                         ["the personal subscription is near its limit"] + ["an API key is set, so a model call would bill"] * 2
                         + ["no work to read that day"])
        self.assertEqual([r["ok"] for r in (limit, *billed, empty)], [False] * 4)
        self.assertEqual(online_eval.by_day(), {})

    def test_a_dry_run_opens_no_row_sends_no_signal_and_counts_for_no_rate(self):
        self.chat()
        row = online_eval.run(model=answering({"first-lines-answer": "no"}, quote="quartz lantern is renamed"), now=NIGHT, dry=True)
        self.assertEqual((row["no"], online_eval.by_day(), self.rows(), self.log.exists()), (1, {}, {}, False))

    def test_a_signal_that_cannot_be_written_never_stops_the_reading(self):
        self.chat()
        with mock.patch.object(orchestrator_log, "signal", side_effect=RuntimeError("full")):
            row = online_eval.run(model=answering({"first-lines-answer": "yes"}), now=NIGHT)
        self.assertTrue(row["ok"])
        self.assertEqual(len(online_eval.by_day()), 1)

    def test_a_second_start_of_one_night_reads_nothing_again(self):
        self.chat()
        self.assertIn("yes", online_eval.nightly(model=answering({"first-lines-answer": "yes"}), now=NIGHT))
        self.assertIn("already read", online_eval.nightly(model=mock.Mock(side_effect=AssertionError("no call")), now=NIGHT))

    def test_a_saved_case_is_asked_again(self):
        self.chat()
        online_eval.run(model=answering({"first-lines-answer": "yes"}), now=NIGHT)
        with contextlib.redirect_stdout(io.StringIO()):
            online_eval.miss("2026-03-10", "e1", "first-lines-answer", "no")
            self.assertEqual(online_eval.cases(model=answering({"first-lines-answer": "yes"})), 1)
            self.assertEqual(online_eval.cases(model=answering({"first-lines-answer": "no"}, quote="quartz lantern is renamed")), 0)
            self.assertEqual(online_eval.cases(model=lambda *a: (None, {})), 3)


class Rows(Case):
    BAD, GOOD, ROWID = (3, 3), (40, 0), "rule-miss-first-lines-answer"

    def open_row(self):
        self.read("2026-03-01", {"first-lines-answer": self.BAD})
        self.assertEqual(self.read("2026-03-02", {"first-lines-answer": self.BAD}), ([self.ROWID], []))

    def test_two_bad_nights_open_one_row_and_refresh_it(self):
        self.assertEqual(self.read("2026-03-01", {"first-lines-answer": self.BAD}), ([], []))
        self.assertEqual(self.read("2026-03-02", {"first-lines-answer": self.BAD}), ([self.ROWID], []))
        row = self.rows()[self.ROWID]
        self.assertEqual((row["owner"], row["scope"], row["source"], row["opened_day"]), ("sub-orchestrator", "config", "real-use", "2026-03-02"))
        self.assertIn("Kept 3 of 6 lately and 3 of 6", row["item"])
        self.assertIn("report --question first-lines-answer", row["next"])
        self.assertEqual(self.read("2026-03-03", {"first-lines-answer": (0, 5)}), ([], []))
        self.assertEqual(len(self.rows()), 1)
        self.assertIn("Kept 0 of 5 lately and 3 of 6", self.rows()[self.ROWID]["item"])

    def test_the_two_stretches_of_nights_share_no_day(self):
        self.read("2026-03-01", {"first-lines-answer": self.BAD, "every-point-answered": (0, 4)})
        self.assertEqual(self.read("2026-03-02", {}), ([], []))  # one night's excerpts, however long ago
        self.read("2026-03-03", {"short-and-plain": (1, 2)})
        self.assertEqual(self.read("2026-03-04", {"short-and-plain": (1, 2)}), ([], []))  # six answers make one stretch
        self.read("2026-03-05", {"root-cause-named": (0, 2)})
        for day in range(6, 10):
            self.assertEqual(self.read(f"2026-03-0{day}", {"root-cause-named": (0, 2)}), ([], []), day)
        self.assertEqual(self.read("2026-03-10", {"root-cause-named": (0, 2)})[0], ["rule-miss-root-cause-named"])

    def test_a_question_with_more_than_one_in_five_not_read_gets_no_rate(self):
        for day in ("2026-03-01", "2026-03-02"):
            self.assertEqual(self.read(day, {"first-lines-answer": (3, 3, 2)}), ([], []), day)
        self.read("2026-03-03", {"first-lines-answer": self.BAD})
        self.read("2026-03-04", {"first-lines-answer": self.BAD})
        for day in ("2026-03-05", "2026-03-06"):
            self.assertEqual(self.read(day, {"first-lines-answer": (6, 0, 6)}), ([], []), day)
        self.assertEqual(self.rows()[self.ROWID]["state"], "open")

    def test_two_nights_over_90_close_it_and_a_night_that_is_not_ok_closes_nothing(self):
        self.open_row()
        self.assertEqual(self.read("2026-03-03", {"first-lines-answer": (60, 8)})[1], [])
        self.assertEqual(self.read("2026-03-04", {"first-lines-answer": (60, 8)})[1], [])  # between 80% and 90% it stays
        self.assertEqual(self.read("2026-03-05", {"first-lines-answer": (200, 0)})[1], [])  # one night over 90%
        self.assertEqual(self.read("2026-03-06", {"first-lines-answer": (200, 0)}, ok=False)[1], [])
        self.assertEqual(self.read("2026-03-07", {"first-lines-answer": (10, 0)})[1], [self.ROWID])
        self.assertEqual(self.rows()[self.ROWID]["state"], "closed")

    def test_an_unquoted_no_keeps_its_row_open(self):
        self.open_row()
        for day in ("2026-03-03", "2026-03-04"):
            self.assertEqual(self.read(day, {"first-lines-answer": (8, 0, 2, 2)})[1], [], day)
        self.assertEqual(self.read("2026-03-05", {"first-lines-answer": (10, 0)})[1], [])  # one clean night since
        self.assertEqual(self.read("2026-03-06", {"first-lines-answer": (10, 0)})[1], [self.ROWID])

    def test_an_unquoted_no_starts_the_thirty_days_again(self):
        self.open_row()
        self.read("2026-03-20", {"first-lines-answer": (0, 0, 1, 1)})
        for day in ("2026-04-01", "2026-04-18"):
            self.assertEqual(self.read(day, {})[1], [], day)
        self.assertEqual(self.read("2026-04-19", {})[1], [self.ROWID])

    def test_a_night_without_answers_of_its_own_decides_nothing(self):
        for day in ("2026-03-01", "2026-03-02"):
            counts = {"first-lines-answer": {"yes": 3, "no": 3, "of": 6}}
            online_eval.keep(dict(at=NIGHT, day=day, dry=False, ok=True, answered=1, counts=counts))
        self.assertEqual(self.read("2026-03-03", {}), ([], []))
        self.assertEqual(online_eval.decide("2026-03-20", NIGHT, self.config), ([], []))  # no reading at all that day

    def test_a_blocked_row_is_still_live(self):
        self.open_row()
        obligations.store_add(self.config, dict(t="block", id=self.ROWID, ts=online_eval.day_start("2026-03-03"), evidence="waits"))
        for day in ("2026-03-04", "2026-03-05"):
            self.assertEqual(self.read(day, {"first-lines-answer": self.BAD}), ([], []), day)
        self.assertEqual(self.rows()[self.ROWID]["state"], "blocked")
        self.read("2026-03-06", {"first-lines-answer": (200, 0)})
        self.assertEqual(self.read("2026-03-07", {"first-lines-answer": (200, 0)})[1], [self.ROWID])

    def test_a_closing_frees_its_place_the_same_night(self):
        ids = sorted(["pick-has-numbers", "newest-word-wins", "short-and-plain", "claim-was-looked-at", "first-lines-answer", "root-cause-named"],
                     key=lambda i: (next(q["kpi"] for q in online_eval.questions() if q["id"] == i), f"rule-miss-{i}"))
        kept, last = ids[0], ids[-1]
        self.read("2026-03-01", {q: self.BAD for q in ids})
        self.assertEqual(len(self.read("2026-03-02", {q: self.BAD for q in ids})[0]), 5)
        self.assertEqual(self.read("2026-03-03", {kept: self.GOOD, last: self.BAD}), ([], []))  # all five places taken
        self.assertEqual(self.read("2026-03-04", {kept: self.GOOD, last: self.BAD}), ([f"rule-miss-{last}"], [f"rule-miss-{kept}"]))

    def test_a_kept_rule_that_is_seldom_asked_closes_after_ten_answers(self):
        self.open_row()
        days = [online_eval.shift("2026-03-02", 2 * i) for i in range(1, 11)]  # the tenth comes well before the 30th day
        self.assertEqual([self.read(d, {"first-lines-answer": (1, 0)})[1] for d in days], [[]] * 9 + [[self.ROWID]])

    def test_a_row_with_no_miss_for_thirty_days_closes(self):
        self.open_row()
        self.assertEqual(self.read("2026-03-31", {})[1], [])
        self.assertEqual(self.read("2026-04-01", {}, ok=False)[1], [])
        self.assertEqual(self.read("2026-04-02", {})[1], [self.ROWID])

    def test_a_closed_row_opens_again_only_on_later_work(self):
        self.open_row()
        obligations.store_add(self.config, dict(t="close", id=self.ROWID, ts=online_eval.day_start("2026-03-03"), evidence="repaired"))
        self.assertEqual(self.read("2026-03-03", {"first-lines-answer": self.BAD}), ([], []))
        self.assertEqual(self.read("2026-03-04", {"first-lines-answer": self.BAD}), ([], []))
        self.assertEqual(self.read("2026-03-05", {"first-lines-answer": self.BAD}), ([self.ROWID], []))

    def test_at_most_five_rows_the_worst_by_kpi_order_first(self):
        ids = ["pick-has-numbers", "newest-word-wins", "short-and-plain", "claim-was-looked-at", "first-lines-answer", "root-cause-named", "live-result-looked-at"]
        self.read("2026-03-01", {q: self.BAD for q in ids})
        opened, _ = self.read("2026-03-02", {q: self.BAD for q in ids})
        by_kpi = sorted(ids, key=lambda i: next(q["kpi"] for q in online_eval.questions() if q["id"] == i))
        self.assertEqual(opened, [f"rule-miss-{q}" for q in by_kpi[:5]])
        self.assertEqual(self.read("2026-03-03", {q: self.BAD for q in ids})[0], [])
        self.assertEqual(len(self.rows()), 5)


class Public(Case):
    BAD = (3, 3)

    def test_nothing_of_a_chat_leaves_the_private_folders(self):
        self.chat()
        online_eval.run(model=answering({"first-lines-answer": "no"}, quote="quartz lantern is renamed"), now=NIGHT)
        self.read("2026-03-09", {"first-lines-answer": self.BAD})
        self.read("2026-03-11", {"first-lines-answer": self.BAD})
        self.assertTrue(self.rows())
        outside = self.log.read_text() + (self.config / obligations.STORE).read_text()
        for word in ("quartz", "lantern", "blue button"):
            self.assertNotIn(word, outside)

    def test_every_question_names_its_rule_and_holds_no_name(self):
        asked = online_eval.questions()
        self.assertTrue(25 <= len(asked) <= 50, len(asked))
        self.assertEqual(len({q["id"] for q in asked}), len(asked))
        root = HERE.parent
        for q in asked:
            self.assertEqual(set(q), {"id", "rule", "question", "applies", "kpi", "sample", "theme"}, q["id"])
            self.assertIn(q["sample"], ("reply", "task"))
            self.assertIn(q["kpi"], range(1, 12))
            self.assertTrue(q["question"].endswith("?"), q["id"])
            path, _, section = q["rule"].partition(" § ")
            text = (root / path).read_text()
            self.assertTrue(re.search(r"^(?:#{1,4} |\d+\. \*\*)" + re.escape(section), text, re.M), f"{q['id']}: no section {q['rule']}")
            self.assertNotIn("Simon", q["question"] + q["applies"])
        tone = next(q for q in asked if q["id"] == "message-reads-friendly")
        self.assertIn("teammate", tone["applies"])
        self.assertIn("customers or users read does not count", tone["applies"])


class Nightly(unittest.TestCase):
    def night(self, **reader):
        import deps_update
        import herdr_update
        import machine_allocator
        import machine_health
        import usage_history
        spec = importlib.util.spec_from_file_location("nightly_under_test", HERE / "nightly_learning.py")
        nightly = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(nightly)
        others = [n for n in dir(nightly) if n.endswith("_kpi") and n != "rules_kpi"] + ["database_night", "refusals", "cleanup"]
        patches = [mock.patch.object(nightly, n, return_value="stub") for n in others]
        patches += [mock.patch.object(nightly, "learn", return_value=0), mock.patch.object(herdr_update, "scheduled", return_value={}),
                    mock.patch.object(deps_update, "nightly", return_value=""), mock.patch.object(usage_history, "nightly", return_value=""),
                    mock.patch.object(machine_health, "start_due"), mock.patch.object(machine_allocator, "quiet_active", return_value=False),
                    mock.patch.object(online_eval, "nightly", **reader)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            mocks = [p.start() for p in patches]
            try:
                code = nightly.run("launchd")
            finally:
                for p in reversed(patches):
                    p.stop()
        return code, out.getvalue(), mocks[-1]

    def test_the_nightly_job_calls_it(self):
        code, said, reader = self.night(return_value="2026-03-10: 3 excerpts")
        reader.assert_called_once_with()
        self.assertEqual(code, 0)
        self.assertIn("rules read in real work: 2026-03-10: 3 excerpts", said)

    def test_a_crash_in_it_does_not_stop_the_night(self):
        code, said, _ = self.night(side_effect=RuntimeError("boom"))
        self.assertEqual(code, 0)
        self.assertIn("rules read in real work: failed: RuntimeError", said)


if __name__ == "__main__":
    unittest.main()
