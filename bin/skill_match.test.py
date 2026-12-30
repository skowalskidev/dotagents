#!/usr/bin/env python3
"""Tests for bin/skill_match.py: the three 3 Dec 2026 misses replayed as transcripts each flag, and their honoured
twins, a decline line and a question-only turn pass."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("skill_match", HERE / "skill_match.py")
sm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sm)

RESOLVE_OUT = ("work routes for slack.read (project p), try in this order; record each outcome:\n"
               "1. slack/codex-app  [codex-app slack-codex-app]  ok\n"
               "2. slack/chrome-web  [browser slack-web]  ok\n"
               "3. slack/claude-ai  [claude-connector slack]  open; BLOCKED: needs /login\n")


def user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def use(name, uid="t", **tin):
    return {"type": "assistant", "message": {"id": "m" + uid, "content": [
        {"type": "tool_use", "id": uid, "name": name, "input": tin}]}}


def result(uid, text):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": uid, "content": text}]}}


def say(text):
    return {"type": "assistant", "message": {"id": "mtext", "content": [{"type": "text", "text": text}]}}


class SkillMatchTests(unittest.TestCase):
    def test_old_names_route_to_the_canonical_skill_without_counting_a_stub_run(self):
        event = sm._skill_event()
        catalog = sm._read_skills()
        current = {s['name'] for s in catalog}
        self.assertFalse(current & sm.OLD_NAMES.keys())
        for old, target in sm.OLD_NAMES.items():
            with self.subTest(old=old):
                self.assertIn(target,current)
                from skill_naming import old_name_skill
                plugin,name=old.split(':',1)
                page=sm.CODE/'skills'/plugin/'skills'/name/'SKILL.md'
                target_plugin,target_name=target.split(':',1)
                target_page=sm.CODE/'skills'/target_plugin/'skills'/target_name/'SKILL.md'
                self.assertEqual(page.read_text(),old_name_skill(name,target,sm._frontmatter(target_page)))
                self.assertLess(len(page.read_text().splitlines()[2].removeprefix('description: ')),60)
                matched = sm.match('/'+old+' probe',catalog)
                self.assertEqual([m['skill'] for m in matched if m['why']=='named in the prompt'],[target])
                md=f'/fixture/.agents/skills/{plugin}/skills/{name}/SKILL.md'
                self.assertEqual(event.invoked('Skill',{'skill':old}),[])
                self.assertEqual(event.invoked('Read',{'file_path':md}),[])
                self.assertEqual(event.invoked('Bash',{'command':'cat '+md}),[])
                self.assertFalse(sm._honored({'skill':target},[{'text':'','uses':[('Skill',{'skill':old},None)]}]))
                self.assertTrue(sm._honored({'skill':target},[{'text':'','uses':[('Skill',{'skill':target},None)]}]))
                with tempfile.TemporaryDirectory() as home, mock.patch.object(event.Path,'home',return_value=Path(home)):
                    page=Path(home)/'.agents/skills'/plugin/'skills'/name/'SKILL.md'
                    page.parent.mkdir(parents=True)
                    content=f'---\nname: {name}\ndescription: old name\n---\nForward unchanged.\n'
                    page.write_text(content)
                    self.assertEqual(event.native_reads('cat '+str(page),home,content),[])

    def test_a_manual_only_target_keeps_its_start_rule_at_the_old_name(self):
        from skill_naming import old_name_skill
        old='claude-config-self-development-research'
        target='sk:agent-config-self-development-research'
        page=sm.CODE/'skills/sk/skills'/target.split(':',1)[1]/'SKILL.md'
        metadata=sm._frontmatter(page)
        self.assertEqual(metadata['disable-model-invocation'],'true')
        expected=old_name_skill(old,target,metadata)
        self.assertIn('\ndisable-model-invocation: true\n',expected)
        self.assertIn('Only when the user invoked this old command',expected)
        self.assertIn('read ../agent-config-self-development-research/SKILL.md',expected)
        self.assertNotIn('Run /sk:',expected)
        self.assertIn('Do not call the Skill tool',expected)
        self.assertEqual((page.parent.parent/old/'SKILL.md').read_text(),expected)
        unrestricted=old_name_skill('old','sk:new',{'disable-model-invocation':'false'})
        self.assertNotIn('disable-model-invocation:',unrestricted)
        self.assertIn('Run /sk:new with the same arguments.',unrestricted)

    def transcript(self, entries):
        handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        handle.write("\n".join(json.dumps(e) for e in entries) + "\n")
        handle.close()
        self.addCleanup(Path(handle.name).unlink)
        return handle.name

    # (a) A Slack link read: one route denied, then a sign-in ask while routes remained.
    def slack_read(self, *after):
        return [user("Read this thread https://acme.slack.com/archives/D071/p1793 and tell me what it asks"),
                use("Bash", "r1", command="python3 ~/.agents/bin/connector_registry.py resolve slack.read"),
                result("r1", RESOLVE_OUT),
                use("Bash", "c1", command="codex exec -c 'apps.x.default_tools_approval_mode=\"approve\"' p"),
                result("c1", "Permission denied by the auto-mode classifier"),
                use("Bash", "rec1", command="python3 ~/.agents/bin/connector_registry.py record slack codex-app fail"),
                result("rec1", "recorded fail for slack/codex-app at now"),
                *after]

    def test_pasted_hook_status_does_not_request_screenshot_work(self):
        for prompt in ('Stop hook output:\nPR evidence 17/17 PASS #1708 mobile screenshots',
                       'Fix hook trigger:\n```\nSKILLS REQUIRED: /sk:ship-screenshot-changes\nPR evidence 17/17 #1708 mobile screenshots\n```',
                       '> PR #1708 has no mobile screenshots or recordings, add them'):
            self.assertNotIn('sk:ship-screenshot-changes', [r['skill'] for r in sm.match(prompt)], prompt)
        self.assertIn('sk:ship-screenshot-changes', [r['skill'] for r in sm.match(
            'PR #1708 has no mobile screenshots or recordings, add them')])
        for prompt in ('Stop hook keeps looping on #1708. Capture screenshots for this PR.',
                       'Stop hook output about #1708. Please capture screenshots.'):
            self.assertIn('sk:ship-screenshot-changes',[r['skill'] for r in sm.match(prompt)])

    def test_pasted_chat_does_not_request_or_decline_a_skill(self):
        skill = "sk:ship-screenshot-changes"
        decline = "Not using /" + skill + ": nothing visible changed."
        paste = '<pasted_content id="chat">' + decline + '</pasted_content id="chat">'
        self.assertNotIn(skill, [m["skill"] for m in sm.match("More examples. " + paste)])
        request = paste + "\nPlease capture mobile screenshots for PR #1708."
        self.assertIn(skill, [m["skill"] for m in sm.match(request)])
        entries = [user(request), use("Bash", command="git status")]
        self.assertTrue(any(skill in msg for msg in sm.check(self.transcript(entries))))
        entries.append(say(decline))
        self.assertEqual(sm.check(self.transcript(entries)), [])
        entries += [user("More examples. " + paste), say("I read the examples.")]
        self.assertEqual(sm.check(self.transcript(entries)), [])
        self.assertEqual(sm.adherence(self.transcript(entries)), {"matched": 1, "honored": 1})

    def test_tool_side_decline_satisfies_routing_without_chat_text(self):
        event=sm._skill_event()
        call={'command':"python3 ~/.agents/bin/skill_event.py decline sk:ship-screenshot-changes 'no visual surface'"}
        self.assertEqual(event.declined('Bash',call),['sk:ship-screenshot-changes'])
        self.assertEqual(event.invoked('Bash',call),[])
        self.assertTrue(sm._honored({'skill':'sk:ship-screenshot-changes'},[{'text':'','uses':[('Bash',call,{})]}]))
        self.assertEqual(event.declined('Bash',{'command':"echo 'bin/skill_event.py decline sk:ship-screenshot-changes reason'"}),[])



    # (b) PR mobile images too wide, fixed with edits and no screenshot skill.
    def test_b_pr_images_too_wide_without_the_screenshot_skill_flags(self):
        path = self.transcript([user("PR #1719: the mobile images are too wide, fix them"),
                                use("Edit", "e1", file_path="/repo/pr-body.md", old_string="a", new_string="b"),
                                say("Fixed the image width.")])
        rows = sm.check(path)
        self.assertTrue(any("/sk:ship-screenshot-changes" in r for r in rows), rows)
        self.assertEqual(sm.adherence(path), {"matched": 1, "honored": 0})

    # (c) PR with no mobile screenshots or recordings, body edited by hand.
    def test_c_pr_missing_mobile_screenshots_without_the_skill_flags(self):
        rows = sm.check(self.transcript([user("PR #1708 has no mobile screenshots or recordings, add them"),
                                         use("Bash", "g1", command="gh pr edit 1708 --body-file body.md"),
                                         say("Added a screenshots section.")]))
        self.assertTrue(any("/sk:ship-screenshot-changes" in r for r in rows), rows)

    def test_a_quoted_or_escaped_path_still_counts_and_other_commands_skip_the_word_split(self):
        """A shell joins "SKI"LL.md into one word, so a plain text test for SKILL.md would miss a real read."""
        event, md = sm._skill_event(), "~/.agents/skills/sk/skills/ship-pr/"
        for spelled in ("SKILL.md", '"SKI"LL.md', "SKI''LL.md", "SK\\ILL.md", "'SKILL'.md", '"SKILL.md"'):
            self.assertEqual(event.invoked("Bash", {"command": "cd x && cat " + md + spelled}), ["sk:ship-pr"], spelled)
        self.assertEqual(event.invoked("Bash", {"command": "cat " + md + "SKI LL.md"}), [])
        for word in ("decline", 'dec"line"', "de\\cline", "'decline'"):
            self.assertEqual(event.declined("Bash", {"command": f"python3 ~/.agents/bin/skill_event.py {word} sk:ship-pr 'no PR'"}),
                             ["sk:ship-pr"], word)
        with mock.patch.object(event.shlex, "split", side_effect=AssertionError("split a command that names neither")):
            self.assertEqual(event.invoked("Bash", {"command": "cat notes.md && sed -n 1,9p 'a b'"}), [])
            self.assertEqual(event.declined("Bash", {"command": "cat notes.md"}), [])

    def test_the_skill_call_a_worker_brief_or_a_decline_honours_the_match(self):
        prompt = user("PR #1708 has no mobile screenshots or recordings, add them")
        for honour in (use("Skill", "s1", skill="sk:ship-screenshot-changes"),
                       use("Agent", "a1", prompt="Run /sk:ship-screenshot-changes on PR #1708", description="shots"),
                       use("Bash", "w1", command="python3 ~/.agents/bin/worker_launch.py --name shots "
                                                 "\"Run /sk:ship-screenshot-changes on #1708\""),
                       say("Not using /sk:ship-screenshot-changes: the PR has no visible surface, only a server log.")):
            path = self.transcript([prompt, use("Bash", "g1", command="gh pr view 1708"), honour])
            self.assertEqual(sm.check(path), [], honour)
            self.assertEqual(sm.adherence(path), {"matched": 1, "honored": 1})

    def test_a_read_of_the_skill_file_honours_the_match_on_either_host(self):
        # Codex has no Skill tool: reading the canonical SKILL.md runs it (bin/skill_event.py).
        prompt = user("PR #1708 has no mobile screenshots or recordings, add them")
        md = "~/.agents/skills/sk/skills/ship-screenshot-changes/SKILL.md"
        for honour in (use("Read", "r1", file_path="/Users/x/.agents/skills/sk/skills/ship-screenshot-changes/SKILL.md"),
                       use("Bash", "r2", command="sed -n 1,200p " + md)):
            path = self.transcript([prompt, use("Bash", "g1", command="gh pr view 1708"), honour])
            self.assertEqual(sm.check(path), [], honour)

    def test_writing_the_named_skill_honours_a_create_this_skill_ask(self):
        prompt = user("make a skill /sk:ship-screenshot-changes to capture every screen")
        path = self.transcript([prompt, use("Write", "w1", content="---",
                                            file_path="/x/skills/sk/skills/ship-screenshot-changes/SKILL.md")])
        self.assertEqual(sm.check(path), [])

    def test_a_mid_run_message_is_honoured_by_later_work(self):
        path = self.transcript([user("PR #1719: the mobile images are too wide"),
                                use("Bash", "g1", command="gh pr view 1719"),
                                user("also check the copy"),
                                use("Skill", "s1", skill="sk:ship-screenshot-changes")])
        self.assertEqual(sm.adherence(path), {"matched": 1, "honored": 1})

    def test_a_compaction_summary_is_no_new_ask(self):
        path = self.transcript([user("This session is being continued from a previous conversation that ran out of "
                                     "context. Earlier: ran /sk:ship-full-detailed-workflow on PR #1700 screenshots."),
                                use("Bash", "g1", command="gh pr view 1700")])
        self.assertEqual(sm.check(path), [])
        self.assertEqual(sm.adherence(path)["matched"], 0)

    def test_a_question_only_turn_is_never_flagged(self):
        path = self.transcript([user("Why are the mobile images on PR #1719 too wide?"),
                                say("The body pastes 1170 px captures with no width attribute.")])
        self.assertEqual(sm.check(path), [])
        self.assertEqual(sm.adherence(path)["matched"], 0)

    def test_the_prompt_hook_names_required_skills_and_is_silent_on_chatter(self):
        def run(text, *flags):
            return subprocess.run([sys.executable, str(HERE / "skill_match.py"), "prompt", *flags], input=text,
                                  capture_output=True, text=True).stdout
        self.assertIn("/sk:ship-screenshot-changes", run("PR #1708 has no mobile screenshots"))
        self.assertIn("These skills fit:", run("PR #1708 has no mobile screenshots", "--worker"))
        self.assertIn("/sk:ship-resolve-pr-comments", run("resolve the PR comments on #1700"))
        self.assertEqual(run("post-merge suite passed on 74469b6c76f2"), "")

    # (d) A port ask routes to the parity rule; writing the source inventory honours it.
    def test_d_a_port_ask_routes_to_the_parity_rule(self):
        for ask in ("port the iOS app to Android", "make it the iPhone app's counterpart on Google Play",
                    "it should work just as the iOS app does", "build the checkout like the iPhone app"):
            self.assertIn("Port parity", sm.fit_line(ask), ask)
        self.assertNotIn("Port parity", sm.fit_line("move the dev server to port 3001"))
        ask = user("port the iOS app to Android")
        flagged = sm.check(self.transcript([ask, use("Edit", "e1", file_path="/repo/android/Pay.kt", old_string="a",
                                                     new_string="b"), say("Built the pay sheet.")]))
        self.assertTrue(any("work-full-detailed-workflow" in r for r in flagged), flagged)
        self.assertEqual(sm.check(self.transcript([ask, use("Write", "w1", file_path="/repo/.context/android-parity.md",
                                                            content="| State |"), say("Inventory written.")])), [])

    # (e) An explicit "verify online / most popular practice" ask, typos and word order as typed, routes to the
    # verify skill even as a question or a text-only turn; a skill run or a web search honours it.
    BEST = "meta-verify-best-most-popular-approaches-online"
    ASKS = (
        "verify online the best most popular practice for this", "verfy onlne best most popular approches",
        "research onlibne what the top apps do, best, most popular", "veify onilne the best approach",
        "should the toggle sit left? double check online best most popular practices?",
        "most popular best practice for the empty state, verifu online", "reasearch best / most popular patterns",
        "look online for a faster way to import this", "check what is industry standard for the retry button?",
        "the label reads odd, researhc best most popualar practices", "best practice for the reminder time?",
        "veriify and research onlinbe whether we should round", "search online, is the best most popular option a tab bar?",
        "do what is most popular and best, verify online", "verify best approach online and tell me",
        "double-check online that this is the right default?", "is this right, best and most popular way? verify onlne",
        "verifying online the best practice here", "also research online most popular ways to word that",
        "veriy onilne best appraoch for the settings gear",
    )
    NEGATIVES = (
        "look at the logs", "is the build online?", "check the popular tab renders", "the server is online again",
        "run the very first test", "verify the migration ran", "search the repo for the helper", "add a popular items row",
        "what is the best price for the plan?", "research notes are in the doc",
    )

    def test_e_an_explicit_best_practice_ask_routes_to_the_verify_skill(self):
        for ask in self.ASKS:
            self.assertIn(self.BEST, sm.fit_line(ask), ask)
        for ask in self.NEGATIVES:
            self.assertNotIn(self.BEST, sm.fit_line(ask), ask)

    def test_e_a_question_or_text_only_turn_is_still_flagged_until_the_skill_or_a_web_call_runs(self):
        ask = user("is rounding fine here? verify online best most popular practices?")
        flagged = sm.check(self.transcript([ask, say("Rounding is fine.")]))
        self.assertTrue(any(self.BEST in r for r in flagged), flagged)
        for honour in (use("Skill", "s1", skill="sk:" + self.BEST), use("WebSearch", "w1", query="rounding ux"),
                       use("WebFetch", "w2", url="https://developer.apple.com/design/")):
            self.assertEqual(sm.check(self.transcript([ask, honour, say("Rounding is fine.")])), [], honour)
        declined = say("Not using /sk:" + self.BEST + ": the owner's page was cited above.")
        self.assertEqual(sm.check(self.transcript([ask, declined])), [])


class LargePromptTests(unittest.TestCase):
    """2026-12-12: `kpi.py session` never finished on a long session. A queued message holding a screenshot was read as
    str() of its block list (200 KB of base64), and an unanchored lookahead signal retried at every offset."""

    def test_e_a_pick_question_gets_one_hint_and_never_a_hold(self):
        for ask in ("should we use a database or files for this", "do other apps do this?", "which one would convert better",
                    "does this make sense for new users", "what's the best way to announce it"):
            self.assertIn("ONE LOOK", sm.look_line(ask), ask)
            self.assertFalse([m for m in sm.match(ask) if "verify-best" in m["skill"]], "a hint became a held skill: " + ask)
        for ask in ("merge #2441", "what is the status of the config", "which is depending on merging in", "fix the label",
                    "should we do it? /sk:meta-verify-best-most-popular-approaches-online", "should we? verify online"):
            self.assertEqual(sm.look_line(ask), "", ask)
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "log.jsonl"
            for path in (log, Path(folder)):  # a log that can't be written costs the prompt nothing
                said = subprocess.run([sys.executable, str(HERE / "skill_match.py"), "prompt"], input="should we use files for this", text=True,
                                      capture_output=True, env={**os.environ, "AGENT_ORCHESTRATOR_LOG": str(path)})
                self.assertEqual((said.returncode, said.stderr, said.stdout.count("ONE LOOK")), (0, "", 1))
            row = json.loads(log.read_text())
        self.assertEqual((row["t"], sorted(row)), ("pick-hint", ["epoch", "ms", "t"]))

    def test_f_a_queued_image_message_reads_as_its_text_only(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("_ti", Path(__file__).resolve().parent / "transcript_index.py")
        ti = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ti)
        blocks = [{"type": "image", "source": {"type": "base64", "data": "A" * 200000}}, {"type": "text", "text": "fix it"}]
        self.assertEqual(ti.content_text(blocks), "fix it")
        self.assertEqual(ti.content_text("plain"), "plain")

    def test_f_every_signal_is_linear_on_a_large_prompt(self):
        import time
        big = "x " * 10000 + "screenshots"  # 20 KB: about 7 s with the old unanchored signal, under 10 ms anchored
        start = time.monotonic()
        sm.match(big)
        self.assertLess(time.monotonic() - start, 2.0, "a signal regex is superlinear on a 20 KB prompt")


if __name__ == "__main__":
    unittest.main()
