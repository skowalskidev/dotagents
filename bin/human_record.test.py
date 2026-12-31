import json
import os
import re
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import human_record as hr


class NativeStandingTest(unittest.TestCase):
    def test_worker_envelopes_never_become_human_words(self):
        variants = ('<agent-worker-role>\nRole text.\n</agent-worker-role>\n\nimplement',
                    '<agent-worker-role>\nimplement', '<agent-worker-role changed>\nship',
                    '<AGENT-WORKER-ROLE>\nchanged body', '</agent-worker-role>\nimplement')
        with patch.object(hr,'_all_terminals',return_value=[]):
            for text in variants:
                self.assertTrue(hr.is_brief(text,native=False),text)
                self.assertTrue(hr.is_brief(text),text)
            self.assertFalse(hr.is_brief('Please show the complete result here.',native=False))

    def test_a_pasted_merge_is_no_message_he_typed(self):
        """His pasted messages are saved for reading (bin/overview_live.py); no yes is read from one."""
        with tempfile.TemporaryDirectory() as tmp:
            for n, (content, found) in enumerate((('merge #12', ['merge #12']), ('<pasted_content id="1">merge #12</pasted_content id="1">', []))):
                path = Path(tmp) / f'{n}.jsonl'
                path.write_text(json.dumps(dict(type='user', timestamp='2026-12-24T11:00:00.000Z', entrypoint='cli', promptSource='typed',
                                                origin={'kind': 'human'}, message=dict(role='user', content=content))) + '\n')
                self.assertEqual(hr._typed_texts(str(path)), found, content)

    def test_a_quote_counts_only_from_a_message_he_typed_in_the_window(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 24, 12, tzinfo=dt.timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'a.jsonl'
            def line(text, at='2026-12-24T11:00:00.000Z', **more):
                return json.dumps(dict(dict(type='user', timestamp=at, message=dict(role='user', content=text)), **more)) + '\n'
            path.write_text(line('Start the onboarding FIX now, do the older thing first'))
            said = [('please Start the  onboarding FIX now', '2026-12-24T11:00:00Z'), ('do the older thing first', '2026-12-22T11:00:00Z')]
            with patch.object(hr, '_now', return_value=now), patch.object(hr, 'recent_transcripts', return_value=[str(path)]), \
                    patch.object(hr, '_typed_stamped', return_value=said) as read, patch.object(hr, 'is_brief', return_value=False) as brief:
                self.assertEqual(hr.typed_message('start the onboarding fix'), said[0][0])
                read.reset_mock()
                for words in ('', 'fix now', 'start the payment fix', 'do the older thing first'):
                    self.assertEqual(hr.typed_message(words), '', words)
                path.write_text(line('older thing'))
                read.reset_mock()
                self.assertEqual(hr.typed_message('start the onboarding fix'), '')
                read.assert_not_called()
                path.write_text(line('Start the onboarding FIX now'))
                brief.return_value = True
                self.assertEqual(hr.typed_message('start the onboarding fix'), '', "an agent's brief that quotes him")
                # A short order counts for the one caller that asks for whole words, and only between word boundaries.
                brief.return_value, short = False, [('Codex only please', '2026-12-24T11:00:00Z')]
                path.write_text(line('Codex only please'))
                read.return_value = short
                self.assertEqual(hr.typed_message('codex only'), '')
                self.assertEqual(hr.typed_message('codex only', whole_words=True), short[0][0])
                self.assertEqual(hr.typed_message('dex only', whole_words=True), '', 'part of a word')
                self.assertEqual(hr.typed_message('codex only', whole_words=True, accept=lambda text: False), '', 'passed over')
                # What no prompt of the last day can hold is not read whole: a tool's text, an agent's own, an older day behind them.
                day = [dict(type='assistant'), dict(message=dict(role='user', content=[dict(type='tool_result', content='Codex only please')]))]
                path.write_text(line('Codex only please', '2026-12-20T11:00:00.000Z') + ''.join(line('Codex only please', **more) for more in day))
                with patch.object(hr, 'INDEX_BEHIND', 0):
                    read.reset_mock()
                    self.assertEqual(hr.typed_message('codex only', whole_words=True), '')
                    read.assert_not_called()
                # An index that is up to date answers alone: the transcript itself is not searched.
                index = hr.dl._typed()._transcript_index()
                saved = dict(v=hr.dl._typed()._typed_version(), ino=path.stat().st_ino, offset=path.stat().st_size)
                index.key_dir(str(path)).mkdir(parents=True)
                (index.key_dir(str(path)) / 'typed.json').write_text(json.dumps(saved))
                with patch.object(index, 'reverse_lines', side_effect=AssertionError('searched')):
                    self.assertEqual(hr.typed_message('codex only', whole_words=True), short[0][0])
                (index.key_dir(str(path)) / 'typed.json').write_text(json.dumps(dict(saved, v='older')))
                read.reset_mock()
                with patch.object(hr, 'INDEX_BEHIND', 0):
                    self.assertEqual(hr.typed_message('codex only', whole_words=True), '')
                read.assert_not_called()

    def test_exact_interactive_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            project = home / "repo"
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            subdir = project / "sub"
            subdir.mkdir()
            identity = home / ".agents/identity.local.json"
            identity.parent.mkdir()
            identity.write_text(json.dumps({"profiles": {"work": {"logins": {"claude": "~/.claude-work"}}}}))
            sid = str(uuid.uuid4())
            path = home / ".claude-work/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(subdir)) / (sid + ".jsonl")
            path.parent.mkdir(parents=True)
            def frame(text, **extra):
                return dict(type="user", uuid=str(uuid.uuid4()), sessionId=sid, cwd=str(subdir),
                            timestamp="2026-12-01T00:00:00Z", turnOrigin="human", promptSource="typed",
                            origin={"kind": "human"}, isSidechain=False, message=dict(role="user", content=text),
                            **extra)
            rows = [frame("hold all standing orders"), frame("always check changes"), frame("token=somecredential"),
                    frame("relay", via="relay")]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            with patch.object(hr.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))):
                events = hr.standing_events(path, sid, project)
                self.assertEqual([e["message"] for e in events], ["hold all standing orders", "always check changes"])
                cursor = {}
                paged = []
                while cursor.get("offset",0) < path.stat().st_size:
                    batch, advanced = hr.standing_page(path,sid,project,cursor=cursor,limit=89)
                    self.assertGreater(advanced["offset"],cursor.get("offset",0))
                    paged.extend(batch)
                    cursor = advanced
                self.assertEqual(paged,events)
                final_frame = json.dumps(frame("verified future instruction")).encode()
                with path.open("ab") as handle:
                    handle.write(final_frame)
                incomplete, retry = hr.standing_page(path,sid,project,cursor=cursor)
                self.assertEqual(incomplete,[])
                with path.open("ab") as handle:
                    handle.write(b"\n")
                resumed, _ = hr.standing_page(path,sid,project,cursor=retry)
                self.assertEqual([e["message"] for e in resumed],["verified future instruction"])
                self.assertTrue(hr.verify_standing_event(resumed[0],project))
                first, event = events
                self.assertTrue(first["first_frame"])
                self.assertFalse(first["eligible_for_grant"])
                self.assertFalse(hr.verify_standing_event(first, project))
                self.assertTrue(hr.verify_standing_event(first, project, allow_first=True))
                self.assertTrue(hr.verify_standing_event(event, subdir))
                git = ["git", "-C", str(project), "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                       "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
                subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "fixture"], check=True)
                linked = home / "checkout"
                subprocess.run(git + ["worktree", "add", "-q", "--detach", str(linked)], check=True)
                self.assertTrue(hr.verify_standing_event(event, linked))
                self.assertTrue(hr.verify_standing_event(event, project))
                for changes in [dict(message="check changes"), dict(ts="2026-11-01T00:00:00Z"),
                                dict(session=str(uuid.uuid4())), dict(source_offset=0), dict(via="relay"),
                                dict(project=str(home)), dict(event_id=str(uuid.uuid4())),
                                dict(prior_offset=event["source_offset"], prior_length=event["source_length"])]:
                    self.assertFalse(hr.verify_standing_event({**event, **changes}, project), changes)
                self.assertFalse(hr.verify_standing_event(event, home))
                with patch.object(hr.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir="/different")), \
                        patch.dict(os.environ, {"HOME": str(home), "CODEX_HOME": str(home)}):
                    self.assertFalse(hr.verify_standing_event(event, project))
                queued = frame("unused")
                for key in ("message","origin","promptSource","turnOrigin"):
                    queued.pop(key)
                queued.update(type="attachment", attachment={"type":"queued_command","origin":{"kind":"human"},
                              "humanTurn":True,"commandMode":"prompt","prompt":"hold #42","timestamp":queued["timestamp"]})
                queue_raw = (json.dumps(queued)+"\n").encode()
                self.assertTrue(hr.source_tail_pending(queue_raw))
                for entrypoint, his in (("cli", True), ("sdk-cli", False)):  # a headless chat grants no standing order
                    self.assertEqual(hr._standing_frame(json.dumps({**queued, "entrypoint": entrypoint}).encode(),
                                                        path, sid, project, 0, {}) is not None, his, entrypoint)
                peer = {**queued, "attachment": {**queued["attachment"],"humanTurn":False,"origin":{"kind":"peer"}}}
                self.assertFalse(hr.source_tail_pending((json.dumps(peer)+"\n").encode()))
                self.assertTrue(hr.source_tail_pending(json.dumps(peer).encode()))
                old = path.stat().st_size
                with path.open("ab") as stream:
                    stream.write(queue_raw)
                rows, _ = hr.standing_page(path,sid,project,cursor=cursor)
                event = next(e for e in rows if e["event_id"]==queued["uuid"])
                self.assertEqual((event["source_offset"],event["source_length"]),(old,len(queue_raw)))
                self.assertTrue(hr.verify_standing_event(event,project))
                repeated = frame("hold #42")
                repeated["timestamp"] = "2026-12-01T01:00:00Z"
                with path.open("ab") as stream:
                    stream.write((json.dumps(repeated)+"\n").encode())
                repeats = [v for v in hr.standing_events(path,sid,project) if v["message"]=="hold #42"]
                self.assertEqual([(v["event_id"],v["ts"]) for v in repeats],
                                 [(queued["uuid"],queued["timestamp"]),(repeated["uuid"],repeated["timestamp"])])
                self.assertFalse(hr.verify_standing_event({**event,"source_length":len(queue_raw)-1},project))
                migrated, _ = hr.standing_page(path,sid,project,cursor={**cursor,"schema":1,"offset":old})
                self.assertEqual(migrated[0]["event_id"],first["event_id"])
                for changes in ({"origin":{"kind":"peer"}},{"humanTurn":False},{"commandMode":"system"},
                                {"isMeta":True},{"via":"relay"},{"timestamp":"wrong"}):
                    bad = {**queued,"attachment":{**queued["attachment"],**changes}}
                    self.assertIsNone(hr._standing_frame(json.dumps(bad).encode(),path,sid,project,old,{}))
                path.unlink()
                self.assertFalse(hr.verify_standing_event(event, project))

    def test_folder_opt_out_does_not_loosen_standing_grants(self):
        import decision_ledger
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            project, moved = home / "repo", home / "moved"
            project.mkdir()
            moved.mkdir()
            sid = str(uuid.uuid4())
            path = home / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(project)) / (sid + ".jsonl")
            path.parent.mkdir(parents=True)
            def frame(text, cwd, stamp):
                return dict(type="user", uuid=str(uuid.uuid4()), sessionId=sid, cwd=str(cwd),
                            timestamp=stamp, turnOrigin="human", promptSource="typed", origin={"kind":"human"},
                            isSidechain=False, message=dict(role="user", content=text))
            rows = [frame("work on the feature", project, "2001-01-01T00:00:00Z"),
                    frame("Always merge SRE bot fixes.", moved, "2001-01-01T00:00:01Z")]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            with patch.object(hr.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(home))), \
                    patch.dict(os.environ, {"DECISION_LEDGER_HOME": str(home / ".agents/state")}):
                strict = hr.standing_events(path, sid, project)
                self.assertEqual([row["message"] for row in strict], ["work on the feature"])
                relaxed = hr.standing_events(path, sid, project, same_project=False)
                self.assertEqual([row["message"] for row in relaxed], ["work on the feature", "Always merge SRE bot fixes."])
                first, event = relaxed
                self.assertFalse(hr.verify_standing_event(first, project, same_project=False))
                self.assertTrue(hr.verify_standing_event(event, project, same_project=False))
                self.assertFalse(hr.verify_standing_event(event, project))  # Existing callers remain strict.
                policies = decision_ledger.policy_rows(event)
                self.assertTrue(policies)
                self.assertTrue(all(not decision_ledger.standing_verified({**event, **row}, project) for row in policies))
                self.assertEqual(decision_ledger.capture_standing(project, {"session_id": sid, "transcript_path": str(path)}), [])
                sdk = frame("merge #17", moved, "2001-01-01T00:00:02Z")
                sdk.update(origin={"kind":"sdk"}, promptSource="sdk", turnOrigin="sdk")
                self.assertIsNone(hr._standing_frame(json.dumps(sdk).encode(), path, sid, project, 0, {}, same_project=False))


if __name__ == "__main__":
    unittest.main()
