#!/usr/bin/env python3
"""Offline tests for bin/worker_liveness.py: fixture transcripts, a fixed clock, a scratch state dir."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "worker_liveness.py"
FAILS = []
NOW = "2026-12-09T12:00:00Z"
SESSION = "11111111-2222-3333-4444-555555555555"


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


def entry(kind, ts, content, cwd="/nowhere"):
    return {"type": kind, "timestamp": ts, "cwd": cwd, "message": {"role": kind, "content": content}}


def write_agent(d, agent, entries, description="a task", finished=True):
    (d / f"agent-{agent}.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))
    (d / f"agent-{agent}.meta.json").write_text(json.dumps({"description": description, "finished": finished}))


with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    projects, state, repo = base / "projects", base / "state", base / "wt-feature"
    subs = projects / "-Users-x-dev-app" / SESSION / "subagents"
    subs.mkdir(parents=True)
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    (repo / "a.txt").write_text("a")
    subprocess.run([*git, "add", "a.txt"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "a"], check=True)
    for name in ("b.txt", "c.txt"):
        (repo / name).write_text("uncommitted")

    write_agent(subs, "done1", [
        entry("assistant", "2026-12-09T09:00:00Z", [{"type": "tool_use", "name": "SubagentHandback",
                                                      "input": {"message": "report"}}]),
        entry("user", "2026-12-09T09:00:01Z", [{"type": "tool_result", "content": "delivered"}])])
    write_agent(subs, "run1", [
        entry("assistant", "2026-12-09T11:55:00Z", [{"type": "tool_use", "name": "Bash",
                                                      "input": {"command": "npm test"}}])], finished=False)
    # The incident shape: the turn ended on a wait, no hand-back, the harness never resumed it.
    write_agent(subs, "dead1", [
        entry("assistant", "2026-12-09T10:00:00Z", [{"type": "tool_use", "name": "Bash",
                                                      "input": {"command": f"cd {repo} && flutter test"}}]),
        entry("assistant", "2026-12-09T10:00:05Z", [{"type": "text", "text": "Waiting for the test run to finish."}])],
        description="notes feature", finished=False)
    # Meta finished flag: a finished worker with no hand-back is STALLED at once, whatever its age.
    write_agent(subs, "fin1", [
        entry("assistant", "2026-12-09T11:58:00Z", [{"type": "text", "text": "Waiting for CI to finish."}])])
    write_agent(subs, "finbg1", [
        entry("assistant", "2026-12-09T11:57:00Z", [{"type": "tool_use", "name": "Bash",
                                                      "input": {"command": "sleep 900", "run_in_background": True}}]),
        entry("assistant", "2026-12-09T11:58:00Z", [{"type": "text", "text": "Waiting for the job."}])])
    write_agent(subs, "finbgdone1", [
        entry("assistant", "2026-12-09T11:57:00Z", [{"type": "tool_use", "name": "Bash",
                                                      "input": {"command": "make", "run_in_background": True}}]),
        entry("user", "2026-12-09T11:58:00Z", "<task-notification>job completed</task-notification>"),
        entry("assistant", "2026-12-09T11:58:30Z", [{"type": "text", "text": "Waiting."}])])
    write_agent(subs, "finok1", [
        entry("assistant", "2026-12-09T11:58:00Z", [{"type": "tool_use", "name": "SubagentHandback",
                                                      "input": {"message": "report"}}])])
    env = {**os.environ, "WORKER_LIVENESS_PROJECTS": str(projects), "WORKER_LIVENESS_STATE": str(state),
           "WORKER_LIVENESS_NOW": NOW, "HOME": str(base / "home")}

    def run(*args, stdin=None):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env,
                              input=stdin)

    r = run("check", "--session", SESSION)
    out = r.stdout
    check(r.returncode == 1, f"a stalled worker did not exit 1: {r.returncode} {out}{r.stderr}")
    check("DONE agent-done1" in out, f"a handed-back worker was not DONE: {out}")
    check("RUNNING agent-run1" in out, f"a worker active 5 min ago was not RUNNING: {out}")
    check("STALLED agent-dead1" in out and "Waiting for the test run to finish." in out,
          f"a worker that ended on a wait with no hand-back was not STALLED with its last words: {out}")
    check(f"checkout {repo}, 2 uncommitted" in out, f"the stalled worker's checkout and dirty count are missing: {out}")
    check("Take each STALLED worker over in this turn" in out, f"no takeover instruction: {out}")

    for agent, want in (("fin1", "STALLED"), ("finbg1", "WAITING"), ("finbgdone1", "STALLED"),
                        ("finok1", "DONE"), ("run1", "RUNNING")):
        r = run("check", "--session", SESSION, "--agent", agent)
        check(r.stdout.startswith(want + " agent-" + agent), f"{agent} was not {want}: {r.stdout}")
    r = run("check", "--session", SESSION, "--agent", "finbg1")
    check(r.returncode == 0, f"a WAITING worker exited non-zero: {r.returncode}")
    r = run("check", "--session", SESSION, "--agent", "fin1")
    check(r.returncode == 1, f"a finished worker with no hand-back did not exit 1: {r.returncode}")
    r = run("check", "--session", SESSION, "--agent", "agent-run1", "--agent", "done1")
    check(r.returncode == 0 and "dead1" not in r.stdout, f"--agent did not filter: {r.returncode} {r.stdout}")
    r = run("check", "--session", SESSION, "--agent", "dead1", "--quiet-min", "200")
    check(r.returncode == 0 and "RUNNING agent-dead1" in r.stdout, f"--quiet-min was ignored: {r.stdout}")
    r = run("check", "--session", SESSION, "--json")
    rows = json.loads(r.stdout) if r.stdout.strip().startswith("[") else []
    got = {x["agent"]: x["verdict"] for x in rows}
    check({k: got.get(k) for k in ("done1", "run1", "dead1")} == {"done1": "DONE", "run1": "RUNNING", "dead1": "STALLED"},
          f"--json verdicts wrong: {r.stdout}")
    r = run("check", "--session", "no-such-session")
    check(r.returncode == 2, f"a session with no workers did not exit 2: {r.returncode}")

    # Prompt guidance emits each stall once; a new worker entry updates the guidance.
    payload = json.dumps({"session_id": SESSION, "cwd": str(repo), "hook_event_name":"UserPromptSubmit", "transcript_path": str(subs.parent) + ".jsonl"})
    for p in subs.glob("*.jsonl"):
        os.utime(p, None)  # recent on disk, so inside the hook's horizon
    r = run("hook", stdin=payload)
    decision = json.loads(r.stdout) if r.stdout.strip() else {}
    check("agent-dead1" in decision.get("hookSpecificOutput", {}).get("additionalContext", "")
          and "agent-run1" not in decision.get("hookSpecificOutput", {}).get("additionalContext", ""), f"the prompt missed the stall: {r.stdout}")
    r = run("hook", stdin=payload)
    check(r.stdout.strip() == "", f"the prompt repeated the same stall: {r.stdout}")
    write_agent(subs, "dead1", [entry("assistant", "2026-12-09T11:00:00Z",
                                      [{"type": "text", "text": "Still waiting."}])])
    r = run("hook", stdin=payload)
    check('"additionalContext"' in r.stdout, f"a changed stall did not update context: {r.stdout}")
    # A worker whose transcript has not changed in over a day never blocks a Stop.
    old = 1_000_000_000
    for p in subs.glob("*.jsonl"):
        os.utime(p, (old, old))
    check(run("hook", stdin=json.dumps(dict(json.loads(payload), hook_event_name="Stop"))).stdout.strip()=="", "Stop is silent for stalled workers")
    r = run("hook", stdin=payload)
    check(r.stdout.strip() == "", f"a day-old stall blocked a Stop: {r.stdout}")
    r = run("hook", stdin="not json")
    check(r.returncode == 0 and r.stdout.strip() == "", "a malformed payload broke the hook")

from worker_liveness import inspect_terminal

for address, line in (("t12g", "• Working (1h 55m)"), ("t12b", "• Compacting (4m 2s)")):
    term = {"agent": "codex", "address": address, "state": "live", "status": "working"}
    screen = line + "\n›\nMessages to be submitted after next tool call"
    check(inspect_terminal(term, screen)["verdict"] == "RUNNING", address + " queued while active")
    cached_idle = {**term, "status":{"state":"idle"}}
    check(inspect_terminal(cached_idle, screen)["verdict"] == "RUNNING",
          address + " live status lost to cached idle")
    check(inspect_terminal(cached_idle, screen[len(line):])["verdict"] == "WEDGED",
          address + " queued at actual idle should still be detected")
    for historical in ("> "+line, line+"\n›\nPrevious turn finished.", line+"\nThat was the previous turn.", "```\n"+line+"\n```"):
        old = historical + "\n›\nMessages to be submitted after next tool call"
        check(inspect_terminal(cached_idle, old)["verdict"] == "WEDGED",
              address + " historical quoted status mistaken for a live footer")
    check(inspect_terminal(term, screen[len(line):])["verdict"] == "WEDGED", address + " queued at idle")

check(inspect_terminal({"agent":"claude-code","state":"live","status":"working"},
                       "❯\n⏵⏵ auto mode on · 1 shell · esc to interrupt")["verdict"] == "RUNNING",
      "Claude auto-mode footer remains active with a background shell")
for f in FAILS:
    print("FAIL", f)
print("worker_liveness.test: " + ("PASS" if not FAILS else f"{len(FAILS)} failure(s)"))
sys.exit(1 if FAILS else 0)
