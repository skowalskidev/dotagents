#!/usr/bin/env python3
"""Both directions for hooks/ready-claim-guard.py, driven the way the harness drives it, replaying the
2026-12-10 hand-backs: #2076 "ready" over a BLOCKED standard record, #2036 over a PASS light on a branch
gated at standard, #2057 with CI red (no PASS recorded)."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

GUARD = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "ready-claim-guard.py"
FAILS = []
H = "566ec260b" + "1" * 31
H2 = "2e6acd14c" + "2" * 31


def check(name, cond):
    print(("ok    " if cond else "FAIL  ") + name)
    if not cond:
        FAILS.append(name)


def ledger_text(gates, session="s1"):
    return "".join(f"\n## 2026-12-10T10:00:{k:02d}Z · session {session} · gate\n\ngate: {g}\n"
                   for k, g in enumerate(gates))


def run(t: Path, command: str, gates=(), session="s1", writer="") -> str:
    repo = t / "repo"
    (repo / ".context").mkdir(parents=True, exist_ok=True)
    (repo / ".context" / "intent-ledger.md").write_text(ledger_text(gates, writer or session))
    env = {k: v for k, v in os.environ.items() if k not in (
        "AGENT_DELEGATED_WORKER", "AGENT_INTENT_LEDGER", "CLAUDE_PROJECT_DIR", "AGENT_HOME")}
    env["HOME"] = str(t / "home")
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo), "session_id": session}
    p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload), text=True, capture_output=True,
                       cwd=repo, env=env, timeout=60)
    if not p.stdout.strip():
        return ""
    return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecisionReason"]


with tempfile.TemporaryDirectory() as d:
    t = Path(d)
    (t / "home" / ".agents").mkdir(parents=True)  # intent-ledger.sh redirects every root while it is absent
    (t / "repo").mkdir()
    subprocess.run(["git", "init", "-q", str(t / "repo")], check=True)
    (t / "repo" / ".gitignore").write_text(".context/\n")

    ready = 'hc send t1 "ready: merge #2076 at 566ec260b (CI green, landing gate 16/16)"'
    why = run(t, ready, [f"feat-2466 {H} BLOCKED standard Not run: ship-review"])
    check("#2076 replay: ready over a BLOCKED standard record is denied, naming the record: " + why,
          "BLOCKED standard" in why and "566ec260b" in why and "ship-review" in why)
    why = run(t, ready, [f"feat-2466 {H} PASS standard All stages ran",
                         f"feat-2466 {H} BLOCKED standard Not run: ship-review"])
    check("a BLOCKED recorded after the PASS on the same head wins", "BLOCKED standard" in why)
    why = run(t, ready, [f"feat-2466 {'9' * 40} BLOCKED standard All stages ran", f"feat-2466 {H} PASS light ok"])
    check("#2036 replay: a PASS light on a branch gated at standard is denied, naming both tiers",
          "light, below standard" in why)
    why = run(t, 'hc send t1 "ready: gate PASS at 2e6acd14c"', [])
    check("#2057 replay: CI red left no PASS record, so the ready is denied", "no gate record is at 2e6acd14c" in why)
    check("a PASS at the branch's tier on that head passes",
          run(t, ready, [f"feat-2466 {H} BLOCKED standard Not run: ship-review",
                         f"feat-2466 {H} PASS standard All stages ran"]) == "")
    check("the queue hand-back shape is held to the same bar",
          "no gate record" in run(t, f'hc send mac/t1 "queue #2076 at {H2}"', [f"feat-2466 {H} PASS standard x"]))
    check("a ready naming no head is denied, asking for the sha",
          "names no head" in run(t, 'hc send t1 "ready: merge #2076"', [f"feat-2466 {H} PASS standard x"]))
    check("hc send options before the terminal are skipped",
          run(t, f'hc send --if idle t1 "ready: merge #2076 at {H}"', [f"feat-2466 {H} PASS deep x"]) == "")
    check("a ready with no PR, merge, gate or PASS is not a hand-back",
          run(t, 'hc send t1 "ready for the next task"') == "")
    check("a progress line is not a hand-back", run(t, 'hc send t1 "gate running at 566ec260b"') == "")
    check("a command that is not hc send passes", run(t, 'echo "ready: merge #2076 at 566ec260b"') == "")
    check("another session's PASS does not back this session's claim",
          "no gate record" in run(t, ready, [f"feat-2466 {H} PASS standard x"], writer="s2"))

    def stop(text, gates=(), env_extra=None, event="Stop"):
        repo = t / "repo"
        (repo / ".context" / "intent-ledger.md").write_text(ledger_text(gates))
        tr = t / "transcript.jsonl"
        tr.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "go"}}) + "\n" + json.dumps(
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}) + "\n")
        env = {k: v for k, v in os.environ.items() if k not in (
            "AGENT_DELEGATED_WORKER", "AGENT_INTENT_LEDGER", "CLAUDE_PROJECT_DIR", "AGENT_HOME")}
        env.update({"HOME": str(t / "home"), **(env_extra or {})})
        payload = {"session_id": "s1", "cwd": str(repo), "transcript_path": str(tr), "hook_event_name": event}
        p = subprocess.run([sys.executable, str(GUARD), "stop"], input=json.dumps(payload), text=True,
                           capture_output=True, cwd=repo, env=env, timeout=60)
        return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"] if p.stdout.strip() else ""

    def advice(tool, data, delegated=False):
        payload = {"tool_name": tool, "tool_input": data, "cwd": str(t / "repo"), "session_id": "s1"}
        env = dict(os.environ, AGENT_DELEGATED_WORKER="1" if delegated else "0")
        p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload), text=True,
                           capture_output=True, env=env, timeout=30)
        check("advisory hook exits cleanly", p.returncode == 0)
        output = json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}
        check("dependency advisory does not deny the dispatch", "permissionDecision" not in output)
        return output.get("additionalContext", "")

    for tool, field in (("Agent", "prompt"), ("Task", "prompt"), ("spawn_agent", "message")):
        for status in ("approved", "queued"):
            text = f"Dependency #42 is {status}. Wait for #42 to merge, then adapt #99."
            check(f"{tool}: {status} parent wait flags immediate adaptation",
                  "adapt, test and push" in advice(tool, {field: text}))
    for tool, field in (("Bash", "command"), ("exec_command", "cmd")):
        text = 'hc send t1 "#42 is queued. Wait for #42 to merge, then start #99."'
        check(f"{tool}: hand-back flags queued parent wait", "#42" in advice(tool, {field: text}))
        check(f"{tool}: delegated hand-back retains advisory", "#42" in advice(tool, {field: text}, True))
    check("immediate adaptation brief passes quietly",
          advice("Agent", {"prompt": "#42 is approved. Merge its head into #99, adapt, test and push."}) == "")
    check("a prohibition on merge waits passes quietly",
          advice("Agent", {"prompt": "#42 is queued. Never wait for #42 to merge. Integrate its head."}) == "")
    check("CI wait passes quietly", advice("Agent", {"prompt": "Wait for #42 CI to finish."}) == "")
    check("undecided design wait passes quietly",
          advice("Agent", {"prompt": "Wait for #42's undecided design: choose the storage model."}) == "")
    check("unrelated shell text passes quietly",
          advice("Bash", {"command": 'echo "wait for #42 to merge"'}) == "")
    check("next-input context flags plain hand-back dependency wait",
          "Dependency wait advisory" in stop("#42 is approved. Wait for #42 to merge.", event="UserPromptSubmit"))
    check("Stop remains nonblocking for dependency waits", stop("Wait for #42 to merge.") == "")

    report = "Gate done.\nREPORT TO ORCHESTRATOR: ready: merge #2076 at 566ec260b (CI green, landing gate 16/16)"
    check("Stop: an unbacked remote ready report cannot block the reply",
          stop(report, [f"feat-2466 {H} BLOCKED standard Not run: ship-review"]) == "")
    check("Stop: the same report line over a PASS at the tier ends the turn",
          stop(report, [f"feat-2466 {H} PASS standard All stages ran"]) == "")
    check("Stop: a ready outside a REPORT TO ORCHESTRATOR line is the rule's, not the hook's",
          stop("ready: merge #2076 at 566ec260b", []) == "")
    check("Stop: a delegated print-mode worker keeps no ledger; its parent verifies",
          stop(report, [], {"AGENT_DELEGATED_WORKER": "1"}) == "")

    check("An unbacked report reaches the next prompt as context", "BLOCKED standard" in stop(report, [f"feat-2466 {H} BLOCKED standard Not run: ship-review"], event="UserPromptSubmit"))

    led = t / "worker-ledger.md"
    led.write_text(ledger_text([f"feat-2466 {H} BLOCKED standard Not run: ship-review"]))
    v = subprocess.run([sys.executable, str(GUARD), "verify", "566ec260b", "--ledger", "-"], text=True,
                       capture_output=True, input=led.read_text())
    check("orchestrator verify: a BLOCKED head exits 1 with NOT READY", v.returncode == 1 and "NOT READY" in v.stdout)
    led.write_text(ledger_text([f"feat-2466 {H} PASS standard All stages ran"]))
    v = subprocess.run([sys.executable, str(GUARD), "verify", "566ec260b", "--ledger", str(led)], text=True,
                       capture_output=True)
    check("orchestrator verify: a PASS at the tier exits 0 naming tier, head and branch",
          v.returncode == 0 and v.stdout.startswith(f"PASS standard at {H} on feat-2466"))

if FAILS:
    print(f"\n{len(FAILS)} failed")
    sys.exit(1)
print("\nall passed")
