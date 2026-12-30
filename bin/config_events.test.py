#!/usr/bin/env python3
"""bin/config_events.py: every event kind is extracted from a fixture transcript with allowlisted fields only, a
replay adds nothing (watermarks lost, file rewritten), a run reads only appended bytes, a secret in hook stderr is
masked, ids and timestamps survive untouched, a crash between log append and watermark save never duplicates, and
freshness fires when the extract lags. A control proves the dedupe check fails against a mutant without dedupe.

Run:  /usr/bin/python3 ~/.agents/bin/config_events.test.py
"""
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
import herdr_fake  # noqa: E402
herdr_fake.quiet()  # its prompt events start no background reader

HERE = Path(__file__).resolve().parent
SRC = HERE / "config_events.py"
FIELDS = {"id", "ts", "kind", "component", "outcome", "error_class", "hook_event", "reason", "input_shape",
          "session_id", "host", "cc_version", "git_branch", "cwd_project", "source_ref"}
GHP = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
ANT = "sk-ant-" + "api03-abcdefghijklmnopqrstuvwxyz0123"
SESSION = "a" * 40  # a hex-shaped id: the old redactor masked shapes like this one
TS = "2026-12-11T09:15:02.123Z"
failures, passes = [], 0


def check(label, ok, detail=""):
    global passes
    if ok:
        passes += 1
    else:
        failures.append(f"{label}: {str(detail)[:400]}")


def load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ts(i):
    return f"2026-12-11T09:{i // 60:02d}:{i % 60:02d}.000Z"


def records(home: str):
    base = {"sessionId": SESSION, "version": "2.1.99", "gitBranch": "feat/x", "cwd": f"{home}/dev/proj"}
    deny = ("PreToolUse:Bash hook error: Blocked: `ps with command arguments` can print a credential value into "
            "the transcript. rules/security.md: never surface a secret value.")
    rows = [
        {"type": "attachment", "uuid": "u1", "timestamp": TS, "attachment": {
            "type": "hook_non_blocking_error", "hookEvent": "SessionStart", "hookName": "SessionStart:resume",
            "command": "$HOME/.agents/bin/crashy.py hook", "exitCode": 1,
            "stderr": f"Traceback\nRuntimeError: bad {GHP} {ANT} token=hunter2xyz at {home}/.agents/bin/crashy.py"}},
        {"type": "attachment", "uuid": "u2", "timestamp": ts(2), "attachment": {
            "type": "hook_cancelled", "hookEvent": "Stop", "hookName": "Stop", "timedOut": True, "durationMs": 5703,
            "timeoutMs": 5000, "command": "$HOME/.agents/hooks/slow-gate.py"}},
        {"type": "attachment", "uuid": "u3", "timestamp": ts(3), "attachment": {
            "type": "hook_blocking_error", "hookEvent": "Stop", "hookName": "Stop", "command": "command hook",
            "blockingError": {"blockingError": "This worktree has recorded input newer than its last reconciliation."}}},
        {"type": "attachment", "uuid": "u3b", "timestamp": ts(3), "attachment": {
            "type": "hook_additional_context", "hookEvent": "Stop", "hookName": "Stop", "content": ["Missing: his part."]}},
        {"type": "attachment", "uuid": "u3c", "timestamp": ts(3), "attachment": {
            "type": "hook_additional_context", "hookEvent": "PostToolUse", "hookName": "PostToolUse:Bash", "content": ["advice"]}},
        {"type": "attachment", "uuid": "u4", "timestamp": ts(4), "attachment": {
            "type": "hook_success", "hookEvent": "UserPromptSubmit", "command": "$HOME/.agents/bin/obligations.py hook"}},
        {"type": "attachment", "uuid": "u5", "timestamp": ts(5), "attachment": {
            "type": "deferred_tools_delta", "failedMcpServers": [{"name": "pal", "errorCode": "ENOENT",
             "error": f"ENOENT: no such file or directory, posix_spawn '{home}/tools/pal/.venv/bin/python'"}]}},
        {"type": "assistant", "uuid": "u6", "timestamp": ts(6), "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": "sk:agent-config-update"}},
            {"type": "tool_use", "id": "old1", "name": "Skill", "input": {"skill": "sk:claude-config-update"}},
            {"type": "tool_use", "id": "old2", "name": "Skill", "input": {"skill": "/claude-config-sync"}},
            {"type": "tool_use", "id": "manual", "name": "Read", "input": {"file_path": f"{home}/.agents/skills/sk/skills/agent-config-self-development-research/SKILL.md"}},
            {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": f"{home}/.agents/references/research.md"}},
            {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "python3 ~/.agents/bin/kpi.py --days 1"}}]}},
        {"type": "data-flow-records", "records": [{"tool_name": "Bash", "tool_use_id": "t3"}]},  # not a result
        {"type": "user", "uuid": "u7", "timestamp": ts(7), "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t3", "is_error": True, "content": "Exit code 1\nTraceback: boom"}]}},
        {"type": "assistant", "uuid": "u8", "timestamp": ts(8), "message": {"content": [
            {"type": "tool_use", "id": "t4", "name": "Bash", "input": {"command": "ps -eo pid,command"}},
            {"type": "tool_use", "id": "t5", "name": "Bash", "input": {"command": "rm -rf /tmp/SECRET_INPUT_VALUE"}},
            {"type": "tool_use", "id": "t6", "name": "mcp__supabase__execute_sql", "input": {"query": "select 1"}},
            {"type": "tool_use", "id": "t7", "name": "Bash", "input": {"command": "false"}}]}},
        {"type": "user", "uuid": "u9", "timestamp": ts(9), "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t4", "is_error": True, "content": [{"type": "text", "text": deny}]},
            {"type": "tool_result", "tool_use_id": "t5", "is_error": True,
             "content": "Permission to use Bash with command rm -rf /tmp/SECRET_INPUT_VALUE has been denied."},
            {"type": "tool_result", "tool_use_id": "t6", "is_error": True, "content": '{"error":{"message":"down"}}'},
            {"type": "tool_result", "tool_use_id": "t7", "is_error": True, "content": "Exit code 1"}]}},
        {"type": "api-request-blob", "sessionId": SESSION, "message": {"content": [
            {"type": "tool_use", "id": "t9", "name": "Skill", "input": {"skill": "sk:agent-config-update"}}]}},
    ]
    return [{**base, **r} for r in rows]


def write(path: Path, rows, mode="w"):
    with open(path, mode) as fh:
        for r in rows:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")


def lines(state: Path) -> list:
    return [json.loads(x) for p in sorted(state.glob("events-*.jsonl")) for x in p.read_text().splitlines() if x]


def setup(tmp: str):
    home = Path(tmp) / "home"
    (home / ".agents" / "bin").mkdir(parents=True)
    projects = home / ".claude" / "projects"
    (projects / "-proj").mkdir(parents=True)
    t = projects / "-proj" / "s1.jsonl"
    write(t, records(str(home)))
    return home, projects, t, home / ".agents" / "state" / "config-events"


def scenario_dedupe(mod, tmp: str) -> tuple:
    """(count after first update, after a second update, after a replay with the watermarks lost)."""
    home, projects, t, state = setup(tmp)
    kw = dict(projects=projects, state=state, home=home)
    mod.update(**kw)
    a = len(lines(state))
    mod.update(**kw)
    b = len(lines(state))
    (state / "watermarks.json").unlink()
    mod.update(**kw)
    return a, b, len(lines(state))


def main() -> int:
    ce = load(SRC, "config_events")
    with tempfile.TemporaryDirectory() as tmp:
        home, projects, t, state = setup(tmp)
        kw = dict(projects=projects, state=state, home=home)
        r1 = ce.update(**kw)
        ev = lines(state)
        kinds = {e["kind"] for e in ev}
        check("every kind is extracted", kinds == set(ce.KINDS), sorted(kinds))
        check("only allowlisted fields", all(set(e) == FIELDS for e in ev), [sorted(set(e) - FIELDS) for e in ev])
        by = {}
        for e in ev:
            by.setdefault((e["kind"], e["component"]), e)
        he = by.get(("hook_error", "bin/crashy.py"), {})
        check("hook error names the config part", he.get("outcome") == "error" and he.get("error_class") == "exit 1"
              and he.get("hook_event") == "SessionStart", he)
        reason = he.get("reason") or ""
        check("secret in hook stderr is masked", GHP not in reason and ANT not in reason and "hunter2xyz" not in reason
              and "[secret]" in reason, reason)
        check("home folder shows as ~", str(home) not in reason and "~/.agents/bin/crashy.py" in reason, reason)
        check("ts is the record's own timestamp, unchanged", he.get("ts") == TS, he.get("ts"))
        want_id = hashlib.sha1(f"-proj/s1.jsonl\0u1\0hook_error\0{0}".encode()).hexdigest()
        check("id is the stable sha1 of file+uuid+kind+index", he.get("id") == want_id, he.get("id"))
        check("session id survives untouched", all(e["session_id"] == SESSION for e in ev),
              {e["session_id"] for e in ev})
        check("source_ref points back", he.get("source_ref", {}).get("uuid") == "u1"
              and he.get("source_ref", {}).get("file") == "-proj/s1.jsonl", he.get("source_ref"))
        check("cwd_project is the basename only", he.get("cwd_project") == "proj", he.get("cwd_project"))
        check("timeout is a hook_error", by.get(("hook_error", "hooks/slow-gate.py"), {}).get("outcome") == "timed_out")
        check("stop block is a hook_block", any(e["kind"] == "hook_block" and e["outcome"] == "blocked" for e in ev))
        held = [e.get("reason") for e in ev if e["kind"] == "hook_block" and e.get("hook_event") == "Stop"]
        check("a turn held without the error label is a hook_block, other added context is none", len(held) == 2
              and "Missing: his part." in held, held)
        deny = by.get(("hook_block", "hooks/secret-echo-guard.py"), {})
        check("PreToolUse deny attributed to its guard", deny.get("outcome") == "denied"
              and deny.get("error_class") == "Bash" and (deny.get("reason") or "").startswith("Blocked: `ps"), deny)
        mcp = by.get(("mcp_failed", "mcp:pal"), {})
        check("mcp failure keeps its code and path as ~", mcp.get("error_class") == "ENOENT"
              and "posix_spawn '~/tools/pal/.venv/bin/python'" in (mcp.get("reason") or ""), mcp)
        check("skill, reference and script runs", ("skill_run", "agent-config-update") in by
              and ("reference_read", "references/research.md") in by and ("config_script_run", "bin/kpi.py") in by)
        check("api-request-blob copies are not counted twice",
              sum(1 for e in ev if e["kind"] == "skill_run") == 2
              and ("skill_run", "agent-config-self-development-research") in by)
        check("input_shape holds lengths only", by[("config_script_run", "bin/kpi.py")]["input_shape"]
              == {"command": len("python3 ~/.agents/bin/kpi.py --days 1")})
        check("tool error lands on the part, past a data-flow record naming its call",
              by.get(("tool_error", "bin/kpi.py"), {}).get("error_class") == "exit 1")
        check("mcp tool error lands on the server", by.get(("tool_error", "mcp:supabase"), {}).get("error_class") == "http")
        check("a plain failed command is not an event", not any(e["kind"] == "tool_error" and e["component"] == "Bash"
                                                                 for e in ev))
        den = by.get(("tool_denied", "Bash"), {})
        check("permission denial never stores the command", den.get("outcome") == "rule_denied"
              and "SECRET_INPUT_VALUE" not in json.dumps(ev), den)
        runs = ce.hook_runs(state=state)
        check("hook successes are counted, not logged", runs.get("bin/obligations.py") == [1, "2026-12-11"]
              and not any(e["component"] == "bin/obligations.py" for e in ev), runs)
        counted = Path(tmp) / "counted"
        counted.mkdir()
        (counted / "watermarks.json").write_text(json.dumps({"files": {"t": {"r": {"2026-12-11": {"hooks/bash-guards.sh": 3, "hooks/bash-after.sh": 2}}}}}))
        runs = ce.hook_runs(state=counted)
        check("a run before and a run after a command count for the parts each one starts", (runs["hooks/secret-echo-guard.py"][0],
              runs["bin/decision_ledger.py"][0], runs["bin/connector_fallback.py"][0]) == (3, 2, 2), runs)
        check("query filters kind and since", len(ce.query("mcp_failed", ce.parse_ts(ts(5)) - 1, state)) == 1
              and ce.query("mcp_failed", ce.parse_ts(ts(5)) + 1, state) == [])
        n1 = len(ev)

        # replay: a second run reads nothing new
        r2 = ce.update(**kw)
        check("second run adds nothing", len(lines(state)) == n1 and r2["added"] == {} and r2["files_read"] == 0, r2)

        # appended bytes only, partial line waits
        rec = {"type": "attachment", "uuid": "u20", "timestamp": ts(20), "sessionId": SESSION, "attachment": {
            "type": "deferred_tools_delta", "failedMcpServers": [{"name": "dead", "errorCode": "CONNECTION_CLOSED",
                                                                  "error": "Connection closed"}]}}
        raw = (json.dumps(rec, separators=(",", ":")) + "\n").encode()
        with open(t, "ab") as fh:
            fh.write(raw[:40])
        r3 = ce.update(**kw)
        check("a partial last line waits", len(lines(state)) == n1 and r3["bytes_read"] == 0, r3)
        with open(t, "ab") as fh:
            fh.write(raw[40:])
        r4 = ce.update(**kw)
        check("only the appended record is added", len(lines(state)) == n1 + 1 and r4["added"] == {"mcp_failed": 1}
              and r4["bytes_read"] == len(raw), r4)

        # crash between log append and watermark save: the next run cuts the unsaved bytes
        log = sorted(state.glob("events-*.jsonl"))[-1]
        with open(log, "ab") as fh:
            fh.write(b'{"id":"unsaved","kind":"hook_error"}\n')
        ce.update(**kw)
        check("unsaved log bytes are cut", len(lines(state)) == n1 + 1 and b"unsaved" not in log.read_bytes())

        # a rewritten file (new first block) replays from byte 0 and dedupes by id
        rows = records(str(home))
        rows[0] = {**rows[0], "attachment": {**rows[0]["attachment"], "stderr": "changed first block"}}
        write(t, rows + [rec, {**rec, "uuid": "u21"}])
        r5 = ce.update(**kw)
        check("a rewritten file adds only its new record", len(lines(state)) == n1 + 2 and r5["added"] == {"mcp_failed": 1},
              r5)

        # freshness: quiet after an extract, fires when the extract lags, and when an update holds the lock too long
        check("fresh extract is quiet", ce.freshness(projects, state) == "")
        st = json.loads((state / "status.json").read_text())
        st["extractedAt"] = time.time() - 7 * 3600
        (state / "status.json").write_text(json.dumps(st))
        os.utime(t, None)
        line = ce.freshness(projects, state)
        check("freshness fires when the watermark lags", line.startswith("EVENT LOG STALE") and "h newer" in line, line)
        with open(state / "update.lock", "a+") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            lk.seek(0)
            lk.truncate()
            lk.write(f"1 {time.time() - 7 * 3600}\n")
            lk.flush()
            check("a held lock skips the update", ce.update(**kw) == {"skipped": "locked"})
            line = ce.freshness(projects, state)
            check("a lock held past 6 h is a stall", line.startswith("EVENT LOG STALLED"), line)
        ce.update(**kw)
        check("a complete run clears freshness", ce.freshness(projects, state) == "")

        # another projects root never writes into this state dir
        try:
            ce.update(projects=Path(tmp) / "elsewhere", state=state, home=home)
            check("a second root is refused", False)
        except ValueError:
            check("a second root is refused", True)

        # CLI: query and stats run under /usr/bin/python3
        env = dict(os.environ, CONFIG_EVENTS_HOME=str(state), CLAUDE_PROJECTS_DIR=str(projects))
        import subprocess
        p = subprocess.run(["/usr/bin/python3", str(SRC), "query", "--kind", "mcp_failed", "--json"], env=env,
                           capture_output=True, text=True, timeout=60)
        check("CLI query --json", p.returncode == 0 and len(json.loads(p.stdout)) == 3, p.stdout[-300:] + p.stderr[-300:])
        p = subprocess.run(["/usr/bin/python3", str(SRC), "stats"], env=env, capture_output=True, text=True, timeout=60)
        check("CLI stats", p.returncode == 0 and json.loads(p.stdout)["events"] == n1 + 2, p.stdout[-300:])

    # dedupe on a replay with the watermarks lost, and the control: the same check fails against a mutant
    with tempfile.TemporaryDirectory() as tmp:
        a, b, c = scenario_dedupe(ce, tmp)
        check("replay with watermarks lost adds nothing", a == b == c and a > 0, (a, b, c))
    with tempfile.TemporaryDirectory() as tmp:
        mdir = Path(tmp) / "mutant"
        mdir.mkdir()
        shutil.copy(HERE / "data_broker.py", mdir / "data_broker.py")
        src = SRC.read_text()
        cut = "            if e[\"id\"] in seen:\n                continue\n"
        check("mutant: dedupe line found", cut in src)
        (mdir / "config_events.py").write_text(src.replace(cut, ""))
        mutant = load(mdir / "config_events.py", "config_events_mutant")
        a, b, c = scenario_dedupe(mutant, tmp)
        check("control: the dedupe check fails against a mutant without dedupe", not (a == b == c), (a, b, c))
        print(f"control: mutant without dedupe gave {a}, {b}, {c} lines (real: equal counts)")
    for f in failures:
        print("FAIL", f)
    print(f"{passes} pass, {len(failures)} fail")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
