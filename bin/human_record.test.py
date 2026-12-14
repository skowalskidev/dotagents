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
                path.unlink()
                self.assertFalse(hr.verify_standing_event(event, project))


if __name__ == "__main__":
    unittest.main()
