#!/usr/bin/env python3
"""bin/config_health.py both ways: every broken-part class it exists for is found, and a healthy config,
a stale session's old failure and a one-session blip stay silent. Transcript failures arrive through the event log
(bin/config_events.py, state under the throwaway HOME), so they outlive a deleted transcript and age out of the
window; a failing extractor is itself reported. Runs in a throwaway HOME."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TOOL = Path(__file__).with_name("config_health.py")


def run(home, *args, launchctl=""):
    fake = Path(home) / "launchctl.txt"
    fake.write_text(launchctl)
    env = dict(os.environ, CONFIG_HEALTH_HOME=str(home), CONFIG_HEALTH_LAUNCHCTL=str(fake),
               CLAUDE_MODEL_CATALOG_DIR=str(Path(home) / "catalog"))
    p = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


def make_home(tmp):
    home = Path(tmp)
    agents = home / ".agents"
    (agents / "hooks").mkdir(parents=True)
    (agents / "state").mkdir()
    good = agents / "hooks" / "good.sh"
    good.write_text("#!/bin/bash\nexit 0\n")
    good.chmod(0o755)
    badpy = agents / "hooks" / "broken.py"
    badpy.write_text("#!/usr/bin/env python3\ndef (:\n")
    badpy.chmod(0o755)
    noexec = agents / "hooks" / "noexec.sh"
    noexec.write_text("#!/bin/bash\n")
    settings = {"hooks": {"PreToolUse": [{"hooks": [
        {"command": "$HOME/.agents/hooks/good.sh"},
        {"command": "$HOME/.agents/hooks/missing.sh"},
        {"command": "$HOME/.agents/hooks/broken.py"},
        {"command": "$HOME/.agents/hooks/noexec.sh"},
        {"command": "python3 $HOME/.agents/hooks/good.sh --flag SECRET_ARG"}]}]}}
    (agents / "settings.json").write_text(json.dumps(settings))
    venv = home / "tool" / ".venv" / "bin"
    venv.mkdir(parents=True)
    os.symlink(str(home / "gone" / "python3.99"), str(venv / "python"))
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {
        "venvtool": {"command": str(venv / "python"), "args": ["--token", "SECRET_ARG"]},
        "fine": {"command": "/bin/sh"},
        "remote": {"type": "http", "url": "https://example.invalid"}}}))
    proj = home / ".claude" / "projects" / "p"
    proj.mkdir(parents=True)
    now = time.time()

    def hook_err(ts, cmd, event="Stop"):
        return {"timestamp": iso(ts), "cwd": "/w", "attachment": {"type": "hook_non_blocking_error", "hookEvent": event,
                "hookName": event, "command": cmd, "stderr": "Traceback\nKeyError: 'x'", "exitCode": 1}}

    def hook_ok(ts, cmd, event="Stop"):
        return {"timestamp": iso(ts), "cwd": "/w", "attachment": {"type": "hook_success", "hookEvent": event,
                "hookName": event, "command": cmd, "stderr": "", "exitCode": "0"}}

    def mcp_err(ts, name, err):
        return {"timestamp": iso(ts), "attachment": {"type": "deferred_tools_delta", "failedMcpServers": [
                {"name": name, "errorCode": err.split(":")[0], "error": err}]}}

    sessions = {
        "s1.jsonl": [hook_err(now - 600, "$HOME/.agents/bin/crashy.py hook"), mcp_err(now - 600, "dead", "CONNECTION_CLOSED"),
                     mcp_err(now - 500, "blip", "CONNECTION_CLOSED"), mcp_err(now - 400, "blip", "CONNECTION_CLOSED"),
                     mcp_err(now - 300, "blip", "CONNECTION_CLOSED"),
                     mcp_err(now - 200, "repaired", "ENOENT: no such file or directory, posix_spawn '/bin/sh'")],
        "s2.jsonl": [hook_err(now - 300, "$HOME/.agents/bin/crashy.py hook"), mcp_err(now - 300, "dead", "CONNECTION_CLOSED"),
                     mcp_err(now - 250, "repaired", "ENOENT: no such file or directory, posix_spawn '/bin/sh'"),
                     hook_err(now - 90000, "$HOME/.agents/bin/old.py hook"), hook_err(now - 90000, "$HOME/.agents/bin/old.py")],
        # healed: crashed in two sessions, then ran clean after the repair (auto-resolves)
        # halfhealed: crashed on Stop and UserPromptSubmit, ran clean only on UserPromptSubmit (still broken)
        "s3.jsonl": [hook_err(now - 900, "$HOME/.agents/bin/healed.py hook"),
                     hook_err(now - 900, "$HOME/.agents/bin/halfhealed.py hook"),
                     hook_err(now - 890, "$HOME/.agents/bin/halfhealed.py hook", "UserPromptSubmit")],
        "s4.jsonl": [hook_err(now - 800, "$HOME/.agents/bin/healed.py hook"),
                     hook_err(now - 800, "$HOME/.agents/bin/halfhealed.py hook"),
                     hook_ok(now - 700, "$HOME/.agents/bin/healed.py hook"),
                     hook_ok(now - 700, "$HOME/.agents/bin/halfhealed.py hook", "UserPromptSubmit")],
    }
    for name, recs in sessions.items():
        (proj / name).write_text("".join(json.dumps(r) + "\n" for r in recs) + "not json\n")
    return home


def main():
    failures, passes = [], 0

    def check(label, ok, detail=""):
        nonlocal passes
        if ok:
            passes += 1
        else:
            failures.append(f"{label}: {detail[:400]}")

    with tempfile.TemporaryDirectory() as tmp:
        home = make_home(tmp)
        rc, out = run(home, "scan")
        check("scan exits 1 when broken", rc == 1, out)
        for want in ("hooks/missing.sh", "file missing", "hooks/broken.py", "does not compile", "hooks/noexec.sh",
                     "not executable", "mcp:venvtool", "broken symlink", "recreate that virtualenv",
                     "bin/crashy.py", "2 sessions", "mcp:dead", "bin/halfhealed.py"):
            check(f"finds {want}", want in out, out)
        for bad in ("hooks/good.sh", "mcp:fine", "mcp:remote", "bin/old.py", "mcp:blip", "mcp:repaired", "SECRET_ARG",
                    "bin/healed.py"):
            check(f"silent on {bad}", bad not in out, out)
        state = json.loads((home / ".agents" / "state" / "config-health.json").read_text())
        check("state keeps streaks", "hooks/missing.sh" in state["parts"] and state["parts"]["hooks/missing.sh"]["firstSeen"] > 0)
        lessons = home / ".agents" / "state" / "config-health.md"
        check("lessons file lists open parts", lessons.exists() and "- open · config health · hooks/missing.sh" in lessons.read_text())
        m1 = lessons.stat().st_mtime_ns
        time.sleep(0.05)
        run(home, "scan")
        check("unchanged findings keep the lessons mtime", lessons.stat().st_mtime_ns == m1)
        rc, line = run(home, "session-line")
        check("session-line names broken parts", rc == 0 and line.startswith("CONFIG BROKEN (") and "hooks/missing.sh" in line, line)
        check("session-line orders config parts first", line.find("hooks/missing.sh") < line.find("mcp:dead"), line)
        # repair everything: findings clear, resolved parts are listed, lessons file goes away
        (home / ".agents" / "hooks" / "missing.sh").write_text("#!/bin/bash\n")
        (home / ".agents" / "hooks" / "missing.sh").chmod(0o755)
        (home / ".agents" / "hooks" / "broken.py").write_text("#!/usr/bin/env python3\n")
        (home / ".agents" / "hooks" / "noexec.sh").chmod(0o755)
        (home / ".claude.json").write_text(json.dumps({"mcpServers": {"fine": {"command": "/bin/sh"}}}))
        for f in (home / ".claude" / "projects" / "p").iterdir():
            f.unlink()
        rc, out = run(home, "scan")
        check("repaired parts listed as resolved", "resolved: hooks/missing.sh" in out, out)
        check("events outlive their deleted transcripts", "bin/crashy.py" in out and "mcp:dead" in out, out)
        rc, out = run(home, "scan", "--hours", "0.001")  # the failures age out of the window
        check("clean config exits 0", rc == 0 and "0 broken" in out, out)
        check("aged-out failures listed as resolved", "resolved: bin/crashy.py" in out, out)
        check("lessons file removed when clean", not lessons.exists())
        rc, line = run(home, "session-line")
        check("session-line silent when clean", rc == 0 and line.strip() == "", line)
        # heartbeat: a failed scheduled job and a nightly run with no recent success are broken
        jobs = "PID\tStatus\tLabel\n-\t0\tcom.agents.nightly-learning\n-\t78\tcom.agents.quota-resume\n-\t5\tcom.other.x\n"
        rc, out = run(home, "scan", "--hours", "0.001", launchctl=jobs)
        check("finds a failed com.agents job", "launchd:com.agents.quota-resume" in out and "status 78" in out, out)
        check("ignores other launchd jobs", "com.other.x" not in out, out)
        rc, out = run(home, "scan", "--hours", "0.001", launchctl=jobs.replace("78", "0"))
        check("clean jobs pass", rc == 0, out)
        # a new model release: the global effortLevel does not reach it, so a missing entry is a broken part
        def catalog(*ids):
            (home / "catalog").mkdir(exist_ok=True)
            (home / "catalog" / "a-cc.json").write_text(json.dumps({"catalog": {"config": {"models": [
                {"id": i, "section": "main", "runtime": {"default_effort": "medium"}} for i in ids]}}}))
        settings = home / ".agents" / "settings.json"
        kept = json.loads(settings.read_text())
        settings.write_text(json.dumps(dict(kept, effortLevel="high", modelSettings={
            "claude-opus-9-1": {"effortLevel": "high"}})))
        catalog("claude-opus-9-1")
        rc, out = run(home, "scan", "--hours", "0.001")
        check("a model with an effort entry passes", rc == 0, out)
        catalog("claude-opus-9-2")
        rc, out = run(home, "scan", "--hours", "0.001")
        check("a new model with no effort entry is broken", rc == 1 and "effort:claude-opus-9-2" in out
              and "instead of high" in out, out)
        rc, line = run(home, "session-line")
        check("session start names the missing effort entry", "effort:claude-opus-9-2" in line, line)
        settings.write_text(json.dumps(kept))
        (home / "catalog" / "a-cc.json").unlink()
        # the extractor itself: an update that cannot write is a broken part, never a silent gap
        events = home / ".agents" / "state" / "config-events"
        events.chmod(0o500)
        try:
            rc, out = run(home, "scan", "--hours", "0.001")
        finally:
            events.chmod(0o700)
        check("a failing extractor is reported", rc == 1 and "bin/config_events.py" in out and "update failed" in out,
              out)
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)  # no config at all: never crashes, never claims health it cannot see
        rc, line = run(home, "session-line")
        check("empty home does not crash", rc == 0 and "Traceback" not in line, line)
    for f in failures:
        print("FAIL", f)
    print(f"{passes} pass, {len(failures)} fail")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
