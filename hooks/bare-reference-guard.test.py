#!/usr/bin/env python3
"""Optional link advice stays silent by default and never blocks a Stop."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import shlex

HOOK = Path(__file__).with_name("bare-reference-guard.py")
spec = importlib.util.spec_from_file_location("bare_reference_guard", HOOK)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


class AdvisoryTests(unittest.TestCase):
    def invoke(self, message="See #1745.", *, enabled=False, payload=..., delegated=False, cli=False):
        env = {k: v for k, v in os.environ.items()
               if k not in {"BARE_REFERENCE_ADVISORY", "AGENT_DELEGATED_WORKER"}}
        if enabled:
            env["BARE_REFERENCE_ADVISORY"] = "1"
        if delegated:
            env["AGENT_DELEGATED_WORKER"] = "1"
        data = message if cli else json.dumps(payload if payload is not ... else
                                             {"last_assistant_message": message})
        result = subprocess.run([sys.executable, str(HOOK)] + (["--check", "-"] if cli else []),
                                input=data, text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr if cli else result.stdout, "")
        output = result.stdout if cli else result.stderr
        self.assertLessEqual(len(output.splitlines()), 1)
        self.assertNotIn('"decision"', output)
        self.assertNotIn("additionalContext", output)
        return output

    def test_silent_by_default(self):
        self.assertEqual(self.invoke(), "")

    def test_opt_in_advisory_never_blocks_or_demands_rewrite(self):
        for active in (False, True):
            output = self.invoke(enabled=True, payload={"last_assistant_message": "#1745 and ABC-123",
                                                       "stop_hook_active": active})
            self.assertTrue(output.startswith("Link advisory:"))
            self.assertIn("#1745", output)
            self.assertNotIn("Rewrite", output)

    def test_each_mention_needs_its_own_link(self):
        for text in (
            "[#1745](https://github.com/org/repo/pull/1745)\nDone with #1745.",
            "See #1745 first.\n[Details](https://github.com/org/repo/pull/1745)",
            "org/repo#1745 and [#1745](https://github.com/org/repo/issues/1745)",
            "ABC-123 and [ABC-123](https://tracker.example/ABC-123)",
        ):
            with self.subTest(text=text):
                self.assertEqual(len(guard.bare_references(text)), 1)
                self.assertIn("Link advisory:", self.invoke(text, enabled=True))

    def test_orchestrator_native_stop_stages_advice_without_continuation(self):
        sys.path.insert(0, str(HOOK.parent.parent / 'bin'))
        import obligations, prompt_hook, reply_shape
        ids = list(range(2300, 2340))
        bare = ', '.join(f'#{n}' for n in ids)
        linked = ', '.join(f'[#{n}](https://github.com/example/repo/pull/{n})' for n in ids)
        self.assertEqual(len(guard.bare_references(bare)), 40)
        self.assertEqual(guard.bare_references(linked), [])
        self.assertEqual(guard.bare_references('#2393,#2400'), ['#2393','#2400'])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root, mock.patch('outcome_verification.stop_problem',return_value=None):
            def stop(text, role, **extra):
                payload=dict(hook_event_name='Stop',session_id='fixture',cwd=root,last_assistant_message=text,**extra)
                with mock.patch.dict(os.environ,AGENT_ROLE=role,AGENT_DELEGATED_WORKER='0',AGENT_QUIET_CONTEXT_STATE=root,AGENT_PROMPT_STATE=root,AGENT_ORCHESTRATOR_LOG=str(Path(root)/'observations.jsonl')), \
                        mock.patch.object(obligations,'_root',return_value=root):
                    self.assertEqual(obligations.hook(payload),'')
                    self.assertEqual(obligations.hook(dict(payload,last_assistant_message='All updates linked.')),'')
                    with mock.patch.object(prompt_hook,'catalog',return_value=[]), mock.patch.object(prompt_hook,'deferred_context',return_value=''):
                        said=prompt_hook.dispatch(dict(payload,hook_event_name='UserPromptSubmit'))
                # Every prompt ends with the one reply-shape line; anything besides it is what this test judges.
                parts=json.loads(said)['hookSpecificOutput']['additionalContext'].split('\n\n')
                self.assertEqual(parts.pop(),reply_shape.CONTEXT)
                return '\n\n'.join(parts)
            self.assertEqual(stop(bare,'worker'),'')
            self.assertEqual(stop(bare,'orchestrator',agent_id='subagent'),'')
            self.assertIn('#2300',stop(bare,'orchestrator'))
            self.assertEqual(stop(linked,'orchestrator'),'')
            self.assertIn('#2320',stop(linked+' and #2320','orchestrator'))
            self.assertEqual(stop('color: #123456; Step #12; #release-ready','orchestrator'),'')

    def test_native_observation_records_counts_without_text(self):
        sys.path.insert(0,str(HOOK.parent.parent/'bin'))
        import orchestrator_log
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ,AGENT_DELEGATED_WORKER='0',AGENT_ORCHESTRATOR_LOG=str(Path(temp)/'observations.jsonl')), \
                mock.patch.object(orchestrator_log,'_append') as append:
            guard.record_observation(dict(hook_event_name='Stop',last_assistant_message='A private sentence [#7](https://github.com/example/repo/pull/7).'))
            row=append.call_args.args[0][0]
            self.assertEqual((row['t'],row['unlinked']),('status-links-observed',0))
            self.assertNotIn('private',json.dumps(row))
            self.assertTrue(row['fully_linked'])
            guard.record_observation(dict(hook_event_name='Stop',last_assistant_message='See #99 (link unavailable).'))
            self.assertFalse(append.call_args.args[0][0]['fully_linked'])
            append.reset_mock()
            guard.record_observation(dict(hook_event_name='Stop',last_assistant_message='No reference in this reply.'))
            append.assert_not_called()
            with mock.patch.dict(os.environ, AGENT_DELEGATED_WORKER='1'):
                guard.record_observation(dict(hook_event_name='Stop', last_assistant_message='See #99.'))
            append.assert_not_called()

    def test_a_link_shown_on_screen_counts_and_the_row_names_the_chat_not_the_words(self):
        """The screen adds links the saved text never holds (hooks/link-display.py): counting the text alone called fine replies wrong."""
        sys.path.insert(0,str(HOOK.parent.parent/'bin'))
        chat, said = 'abcdef12-3456-4890-8bcd-ef1234567890', 'A private sentence: #41, #42 and again #41.'
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp)/'observations.jsonl'
            def observed(*shown, session=chat):
                (Path(temp)/'links-shown.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in shown))
                with mock.patch.dict(os.environ,AGENT_DELEGATED_WORKER='0',AGENT_ORCHESTRATOR_LOG=str(log)):
                    guard.record_observation(dict(hook_event_name='Stop',session_id=session,last_assistant_message=said))
                row = json.loads(log.read_text().splitlines()[-1])
                return row['unlinked'], row['fully_linked'], row['chat']
            link = dict(at=time.time()-5, chat=chat, linked=['#41','#42'])
            self.assertEqual(observed(link), (0, True, 'abcdef12'))
            self.assertEqual(observed(dict(link, linked=['#41'])), (1, False, 'abcdef12'), 'the one that stayed bare on screen')
            self.assertEqual(observed(dict(link, linked=['#42'])), (2, False, 'abcdef12'), 'each mention counts')
            for other in (dict(link, chat='another'), dict(link, at=time.time()-700)):
                self.assertEqual(observed(other), (3, False, 'abcdef12'), f'another chat or time proves nothing: {other}')
            self.assertNotIn('private', log.read_text())
            self.assertNotIn(chat, log.read_text(), 'eight characters of the id, no more')

    def test_observation_failure_keeps_stop_and_next_prompt_working(self):
        sys.path.insert(0,str(HOOK.parent.parent/'bin'))
        import obligations,prompt_hook
        # The dispatch forks a background writer into this folder; it may still write while the folder goes.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root, mock.patch.dict(os.environ,AGENT_ROLE='orchestrator',AGENT_DELEGATED_WORKER='0',AGENT_PROMPT_STATE=root,
                                                                  AGENT_ORCHESTRATOR_LOG=str(Path(root)/'observations.jsonl')), \
             mock.patch('outcome_verification.stop_problem',return_value=None), mock.patch.object(obligations,'_root',return_value=root):
            payload=dict(hook_event_name='Stop',session_id='observation-failure',cwd=root,last_assistant_message='See #7.')
            with mock.patch.object(prompt_hook,'deferred_context',side_effect=RuntimeError('telemetry unavailable')):
                self.assertEqual(obligations.hook(payload),'')
            with mock.patch.object(prompt_hook,'catalog',return_value=[]), mock.patch.object(prompt_hook,'deferred_context',return_value=''):
                self.assertIn('#7',prompt_hook.dispatch(dict(payload,hook_event_name='UserPromptSubmit')))

    def test_single_digit_and_bundled_wrong_target(self):
        self.assertEqual(guard.bare_references('PR #7'),['#7'])
        self.assertEqual(guard.bare_references('[PRs #2393 and #2400](https://github.com/org/repo/pull/2393)'),['#2400'])
        self.assertEqual(guard.bare_references('[#7](https://github.com/org/repo/pull/7),[#8](https://github.com/org/repo/pull/8)'),[])

    def test_target_identity_and_exact_unavailability(self):
        for text, expected in [
            ('[example/repo#7 and other/repo#7](https://github.com/example/repo/pull/7)',['other/repo#7']),
            ('[ABC-123 and ABC-124](https://tracker.example/issue/ABC-123/fix)',['ABC-124']),
            ('#99 (link unavailable) and #98, #99',['#98','#99']),
            ('step #7, line #3, rank #8, color: #123456',[]),
        ]:
            self.assertEqual(guard.bare_references(text),expected)

    def test_outer_markdown_link_and_outer_code_span(self):
        url = 'https://github.com/org/repo/pull/7'
        for text in (f'Did [#7 fix `npm test`]({url}) land?',
                     f'Type ``[#8 fix `npm test`]({url})``.'):
            with self.subTest(text=text):
                self.assertEqual(guard.bare_references(text), [])
                self.assertEqual(guard.transform_references(text, {'7': url}), (text, []))

    def test_ci_and_workflow_run_numbers_do_not_use_pr_destinations(self):
        pr = 'https://github.com/org/repo/pull/7'
        run = 'https://github.com/org/repo/actions/runs/7'
        for label in ('CI run', 'workflow run'):
            with self.subTest(label=label):
                text = f'{label} #7 and PR #7'
                expected = f'{label} #7 (link unavailable) and PR [#7]({pr})'
                self.assertEqual(guard.transform_references(text, {'7': pr}), (expected, ['#7']))
                self.assertEqual(guard.bare_references(expected), [])
                for linked in (f'{label} [#7]({run})', f'[{label} #7]({run})'):
                    self.assertEqual(guard.transform_references(linked, {'7': pr}), (linked, []))
                    self.assertEqual(guard.bare_references(linked.replace(run, pr)), ['#7'])

    def test_reply_words_need_their_link_and_their_subject(self):
        url = "https://github.com/org/repo/pull/"
        # The closing line he quoted back on 2026-12-23: four numbers, no link, and an answer to nobody knows what.
        closing = "Still open with you: `merge 2760 2720 in time for midnight`, `merge 2727`, `merge 2745` and `picks yes`."
        found = guard.bare_reply_words(closing)
        self.assertEqual(4, len(found), found)
        for number in ("2760", "2720", "2727", "2745"):
            self.assertIn("#" + number, " ".join(found))
        self.assertIn("`picks yes` does not say what it is about", found)
        for bad in ("Your part: reply `merge 2727` if you're happy with it.", "1. Say `close #1667`.",
                    f"`merge 2760 2720` turns on both Pip tips, see [#2760]({url}2760).", f"- [#1966]({url}1966): `merge #1966`",
                    "Still waiting on your word: `pause Pip`."):
            self.assertTrue(guard.bare_reply_words(bad), bad)
        for good in (f"`merge 2727`: the paywall shows seat alerts first ([#2727]({url}2727)).",
                     f"Still open with you: `picks yes` keeps the three hotel picks on [the board](https://example.com/board).",
                     f"[`merge 2727`]({url}2727) puts seat alerts first on the paywall.",
                     "Run `kill 48213`, then `sleep 3000` and open port `8080`.", "It uses `git merge main` and `review --depth 100`.",
                     "The suite printed `merged 1204 rows`.", "```\nmerge 2727\n```", "> `merge 2727`", "Reply `list ok` or say what to change."):
            self.assertEqual([], guard.bare_reply_words(good), good)

    def test_exempt_regions(self):
        for text in (
            "Type `merge #1745`.", "Use ``merge #1745``.",
            "```text\n#1745 and ABC-123\n```\nDone.",
            "~~~\n#1745\n~~~", "```\n#1745",
            "> hook says rewrite #1745\n> tool output ABC-123\nDone.",
            "<tool_result>#1745 and ABC-123</tool_result>",
            "<system-reminder>hook says #1745</system-reminder>",
            "[details](https://example.com/details)",
            "https://github.com/org/repo/pull/1745 and <https://tracker.example/ABC-123>",
            "UTF-8 SHA-256 ISO-8601 GPT-5 a9a8619 Step #1.",
        ):
            with self.subTest(text=text):
                self.assertEqual(guard.bare_references(text), [])
                self.assertEqual(self.invoke(text, enabled=True), "")

    def test_unlinked_ids_still_detected(self):
        text = "[#1745](https://github.com/org/repo/pull/1745) but #1746 and ABC-124"
        self.assertEqual(guard.bare_references(text), ["#1746", "ABC-124"])
        self.assertEqual(guard.bare_references("`[#1745](https://github.com/org/repo/pull/1745)` #1745"), ["#1745"])
        self.assertIn("#1746", self.invoke(text, enabled=True))

    def test_final_payload_only_no_transcript_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            transcript = Path(temp) / "transcript.jsonl"
            transcript.write_text(json.dumps({"type": "assistant", "message": {"content": "Earlier #1745"}}))
            for payload in (
                {"last_assistant_message": "Done.", "transcript_path": str(transcript)},
                {"last_assistant_message": "", "transcript_path": str(transcript)},
                {"transcript_path": str(transcript)},
                {"last_assistant_message": None, "transcript_path": str(transcript)},
                {"last_assistant_message": ["#1745"]},
            ):
                self.assertEqual(self.invoke(enabled=True, payload=payload), "")

    def test_shared_transcript_reader_remains_compatible(self):
        with tempfile.TemporaryDirectory() as temp:
            transcript = Path(temp) / "transcript.jsonl"
            rows = [
                {"type": "assistant", "message": {"content": "Earlier #1745"}},
                {"type": "assistant", "message": {"content": [
                    {"type": "text", "text": "Final message"},
                    {"type": "text", "text": "second block"}]}},
                {"type": "assistant", "isSidechain": True, "message": {"content": "Worker text"}},
                {"type": "user", "message": {"content": "Tool output #1746"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use"}]}},
            ]
            transcript.write_text("\n".join(json.dumps(row) for row in rows))
            payload = {"transcript_path": str(transcript)}
            self.assertEqual(guard.last_message(payload), "Final message\nsecond block")
            self.assertEqual(guard.final_message(payload), "")
            self.assertEqual(self.invoke(enabled=True, payload=payload), "")
            for message in ("Payload wins", ""):
                self.assertEqual(guard.last_message({**payload, "last_assistant_message": message}), message)
            self.assertEqual(guard.last_message({"transcript_path": str(transcript.with_name("missing"))}), "")

    def test_delegated_and_bad_payloads(self):
        self.assertEqual(self.invoke(enabled=True, delegated=True), "")
        for payload in ([], None, 1, "#1745"):
            self.assertEqual(self.invoke(enabled=True, payload=payload), "")
        env = {**os.environ, "BARE_REFERENCE_ADVISORY": "1"}
        result = subprocess.run([sys.executable, str(HOOK)], input="not JSON", text=True,
                                capture_output=True, env=env)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_codex_adapter_does_not_continue_for_opt_in_advice(self):
        runtime_spec = importlib.util.spec_from_file_location(
            "link_advice_runtime", HOOK.parent.parent / "bin" / "agent_runtime.py")
        runtime = importlib.util.module_from_spec(runtime_spec)
        with mock.patch.object(sys, "path", [str(HOOK.parent.parent / "bin"), *sys.path]):
            runtime_spec.loader.exec_module(runtime)
        payload = {"cwd": str(HOOK.parent.parent), "last_assistant_message": "#1745"}
        settings = {"hooks": {"Stop": [{"hooks": [{"type": "command",
                    "command": shlex.join([sys.executable, str(HOOK)])}]}]}}
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.dict(os.environ, {"BARE_REFERENCE_ADVISORY": "1", "CODEX_HOME": temp,
                                            "AGENT_CODEX_BOUNDARY": "personal"}), \
                mock.patch.object(runtime, "project", return_value=(None, None, "personal")), \
                mock.patch.object(runtime, "subscription_home", return_value=Path(temp)), \
                mock.patch.object(runtime, "read_json", return_value=settings), \
                mock.patch.object(runtime, "adapted_payloads", return_value=[payload]):
            os.environ.pop("AGENT_CODEX_MANIFEST", None)
            os.environ.pop("AGENT_DELEGATED_WORKER", None)
            result, code = runtime.hook("Stop", payload)
            self.assertEqual((result, code), ({}, 0))

    def test_check_cli_is_advisory_too(self):
        self.assertIn("#1745", self.invoke("#1745", cli=True))
        self.assertEqual(self.invoke("`merge #1745`", cli=True), "ok\n")


if __name__ == "__main__":
    unittest.main()
