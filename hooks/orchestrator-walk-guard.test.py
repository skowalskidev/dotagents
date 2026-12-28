#!/usr/bin/env python3
"""Both directions for hooks/orchestrator-walk-guard.py: in the Orchestrator a walk ask gets the Reviewer
context and a spawn that sets up a walk for Simon is denied; other spawns, a Reviewer-asked setup, a worker
and an unmarked session pass (2026-12-10)."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "orchestrator-walk-guard.py"
FAILS = []


def run(payload, state, **env):
    base = {k: v for k, v in os.environ.items() if k not in ("AGENT_ROLE", "AGENT_DELEGATED_WORKER")}
    p = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), text=True, capture_output=True,
                       env={**base, "AGENT_ROLE_STATE_DIR": state, **env}, timeout=20)
    if p.returncode:
        FAILS.append(f"exit {p.returncode}: {p.stderr[-300:]}")
    return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {}


def check(cond, msg):
    if not cond:
        FAILS.append(msg)


def agent(prompt, session="orch", tool="Agent", **extra):
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "session_id": session,
            "tool_input": {"description": "setup", "prompt": prompt}, **extra}


def prompt(text, session="orch"):
    return {"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": text}


WALK_BRIEFS = [
    "Set up the local stack for PR #2038 so Simon can test the happy path in test Chrome.",
    "Boot the simulator and prepare the walk for #2038, then report the URL.",
    "Pace Simon through the happy path of #2038 one step at a time.",
    "Run /sk:test-copilot on #2038 with Simon.",
]
OTHER_BRIEFS = [
    "Fix the flaky deno test on #2038 and push.",
    "Run the e2e suite on #2038 and report failures to your parent.",
    "The Reviewer asked for this: set up the walk for #2038 so Simon can test.",
]


def typed_words_contract():
    """Only words Simon typed ask for a walk (22 and 23 Dec 2026: 121 notes in a day answered agents' messages)."""
    with tempfile.TemporaryDirectory() as state:
        (Path(state) / "orch").write_text("orchestrator\n")
        for text in ('<hc from="t9">READY, preview up, ready for review</hc>',
                     "[from t9] READY #1: preview is up, what to test is in the PR",
                     "<task-notification><summary>Hand Simon's walk of #1 over</summary></task-notification>",
                     "SESSION WAKE [x]: reconcile every walk", "Base directory for this skill: /s\n\nwalk me through it",
                     '<pasted_content id="a">let me test it myself</pasted_content>\nwhat broke here?'):
            check(run(prompt(text), state) == {}, f"a message Simon did not type asks for no walk: {text!r}")
        check(run(prompt('<pasted_content id="a">log</pasted_content>\nlet me test #2038 myself'), state),
              "his own words beside a paste still route")


typed_words_contract()

with tempfile.TemporaryDirectory() as state:
    (Path(state) / "orch").write_text("orchestrator\n")
    for brief in WALK_BRIEFS:
        for tool in ("Agent", "Task"):
            out = run(agent(brief, tool=tool), state)
            check(out.get("permissionDecision") == "deny", f"{tool} walk setup must be denied: {brief!r}")
            check("send it to the Reviewer: agent_roles.py send reviewer" in out.get("permissionDecisionReason", ""),
                  "the deny names agent_roles.py send reviewer")
    bash = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "orch",
            "tool_input": {"command": "hc run --bg --name walk-2038 --cwd /r 'boot the stack so Simon can walk #2038'"}}
    check(run(bash, state).get("permissionDecision") == "deny", "an hc run walk setup must be denied")
    send = dict(bash, tool_input={"command": "python3 ~/.agents/bin/agent_roles.py send reviewer --cwd /r "
                                             "'so Simon can walk #2038'"})
    check(run(send, state) == {}, "the Reviewer send itself must pass")
    for brief in OTHER_BRIEFS:
        check(run(agent(brief), state) == {}, f"a non-walk or Reviewer-asked spawn must pass: {brief!r}")
    check(run(agent(WALK_BRIEFS[0], agent_id="a1"), state) == {}, "a subagent's own spawn passes")
    check(run(agent(WALK_BRIEFS[0]), state, AGENT_DELEGATED_WORKER="1") == {}, "a delegated worker passes")
    check(run(agent(WALK_BRIEFS[0], session="other"), state) == {}, "an unmarked session passes")

    ctx = run(prompt("i wqant to test it quickly to verify the happy path"), state).get("additionalContext", "")
    check("agent_roles.py send reviewer" in ctx, "the incident prompt gets the Reviewer routing context")
    for text in ("run the tests on main", "do you need me to test?", "update the config"):
        check(run(prompt(text), state) == {}, f"no routing context for {text!r}")
    check(run(prompt("i want to test it", session="other"), state) == {}, "no context outside the Orchestrator")


def area_contract():
    """24 Dec 2026: the Orchestrator hands an area's work on; everybody else keeps writing and reading."""
    fleet = json.dumps([{"address": "top", "labels": {"role": "orchestrator"}},
                        {"address": "t4", "parent": "top", "labels": {"role": "sub-orchestrator", "area": "pay"}},
                        {"address": "w1", "parent": "t4", "labels": {}}])
    with tempfile.TemporaryDirectory() as state:
        (Path(state) / "orch").write_text("orchestrator\n")
        log = Path(state) / "log.jsonl"
        env = {"AGENT_SEATS": fleet, "HC_TERMINAL_ID": "top", "AGENT_ORCHESTRATOR_LOG": str(log)}

        def call(command, session="orch", tool="Bash", **extra):
            return {"hook_event_name": "PreToolUse", "tool_name": tool, "session_id": session, "tool_input": {"command": command}, **extra}
        for payload in (call('hc send w1 "go on"'), call("gcloud logging read x"), call("", tool="mcp__supabase__execute_sql"),
                        call('python3 ~/.agents/bin/worker_launch.py --name fix "go"'), dict(call("", tool="SendMessage"), tool_input={"to": "w1", "message": "go on"})):
            out = run(payload, state, **env)
            check(out.get("permissionDecision") == "deny" and "t4" in out["permissionDecisionReason"], f"handed to the lead: {payload} {out}")
        lines = log.read_text().splitlines()
        check([json.loads(line)["kind"] for line in lines] == ["worker-message", "production-read", "production-read", "worker-start", "session-message"],
              f"each refusal is one row: {lines}")
        check(not any("go on" in line for line in lines), "a row holds no text")
        for payload in (call('hc send t4 "go on"'), call("git status"), call('hc send w1 "x"', session="other"),
                        call('hc send w1 "x"', agent_id="a1")):
            check(run(payload, state, **env) == {}, f"passes: {payload}")
        out = run(call('hc send w1 "Stop all your tests now."'), state, **env)
        check("t4" in out.get("permissionDecisionReason", ""), f"this refusal speaks before the one about the owner of a decision: {out}")
        check(run(call('hc send w1 "x"'), state, **env, AGENT_DELEGATED_WORKER="1") == {}, "a lead is a delegated worker and passes")


def live_write_contract():
    """28 Dec 2026: the host cut this guard 47 times in five days, and a cut hook lets the call go."""
    root = HOOK.parent.parent
    mcp = [h for g in json.loads((root / "settings.json").read_text())["hooks"]["PreToolUse"] if "supabase" in (g.get("matcher") or "") for h in g["hooks"]]
    bash = json.loads((root / "contracts/bash_guards.json").read_text())["handlers"]
    for where, handlers in (("the MCP entry of settings.json", mcp), ("contracts/bash_guards.json", bash)):
        limits = [h["timeout"] for h in handlers if h["command"].endswith("orchestrator-walk-guard.py")]
        check(limits == [15], f"{where} gives the guard 15 s: {limits}")
    with tempfile.TemporaryDirectory() as state:
        (Path(state) / "orch").write_text("orchestrator\n")
        hc = Path(state) / "hc"
        # Each read stays under its own 2 s, and the six together pass the guard's time.
        reads = """#!/bin/sh
sleep 1.65
case "$*" in
  "get t4 --json") echo '{"labels": {"role": "sub-orchestrator", "area": "pay"}}';;
  "get "*) echo '{"labels": {"role": "orchestrator"}}';;
  *role=sub-orchestrator*) echo '{"terminals": [{"address": "t4"}]}';;
  *role=orchestrator*) echo '{"terminals": [{"address": "top"}]}';;
  *role=reviewer*) echo '{"terminals": []}';;
  *) echo '{"terminals": [{"address": "top"}, {"address": "t4", "parent": "top"}]}';;
esac
"""
        hc.write_text(reads)
        hc.chmod(0o755)

        def ask(tool, **given):
            began = time.time()
            out = run({"hook_event_name": "PreToolUse", "tool_name": tool, "session_id": "orch", "tool_input": given}, state,
                      HC_TERMINAL_ID="top", PATH=f"{state}:{os.environ['PATH']}", AGENT_ORCHESTRATOR_LOG=state + "/log.jsonl",
                      AGENT_DOOR_STATE=state + "/door")
            return out, time.time() - began
        out, took = ask("mcp__supabase__apply_migration", name="x")
        check("not through in time" in out.get("permissionDecisionReason", "") and took < 12, f"slow reads refuse in time: {took:.1f} s, {out}")
        hc.write_text("#!/bin/sh\nexec sleep 20\n")
        out, took = ask("Bash", command="gcloud run deploy api")
        check("could not be read" in out.get("permissionDecisionReason", "") and took < 9, f"hanging reads refuse a write: {took:.1f} s, {out}")
        for command in ("git status", 'psql -h localhost -c "delete from flags"', "gcloud logging read x"):
            out, took = ask("Bash", command=command)
            check(out == {}, f"hanging reads refuse no other call: {command}: {out}")


def across_contract():
    """26 Dec 2026: between two profiles only the Orchestrators talk, whichever agent sends and with whichever tool."""
    fleet = {"a-top": {"role": "orchestrator", "profile": "a"}, "a-rev": {"role": "reviewer", "profile": "a"},
             "b-top": {"role": "orchestrator", "profile": "b"}, "b-rev": {"role": "reviewer", "profile": "b"}}
    with tempfile.TemporaryDirectory() as state:
        (Path(state) / "orch").write_text("orchestrator\n")
        hc = Path(state) / "hc"
        hc.write_text("#!/usr/bin/env python3\nimport json, sys\nF = json.loads(%r)\nT = [{'address': a, 'name': a + '-name', 'agent': 'claude-code', 'labels': l} for a, l in F.items()]\n"
                      "a = sys.argv[1:]\nif a[0] == 'get': print(json.dumps(next((t for t in T if t['address'] == a[1]), {})))\n"
                      "else: print(json.dumps({'terminals': [t for t in T if '--label' not in a or a[a.index('--label') + 1] in [k + '=' + v for k, v in t['labels'].items()]]}))\n" % json.dumps(fleet))
        hc.chmod(0o755)

        def ask(me, to, tool="Bash", session="any", text="look at this"):
            given = {"command": f'hc send {to} "{text}"'} if tool == "Bash" else {"to": to + "-name", "message": text}
            return run({"hook_event_name": "PreToolUse", "tool_name": tool, "session_id": session, "tool_input": given}, state,
                       HC_TERMINAL_ID=me, PATH=f"{state}:{os.environ['PATH']}", AGENT_ORCHESTRATOR_LOG=state + "/log.jsonl")
        for me, to, session in (("a-top", "b-rev", "orch"), ("a-rev", "b-rev", "any"), ("a-rev", "b-top", "any")):
            for tool in ("Bash", "SendMessage"):
                out = ask(me, to, tool, session)
                check(out.get("permissionDecision") == "deny" and "another profile" in out["permissionDecisionReason"], f"{me} to {to} by {tool}: {out}")
        for me, to, session in (("a-top", "b-top", "orch"), ("a-rev", "a-top", "any"), ("a-top", "gone", "orch")):
            check(ask(me, to, session=session) == {}, f"{me} to {to} passes")
        # A list that answers slowly, and a text the last check has to look up: this refusal is never the one that runs out of time.
        fast = hc.read_text()
        hc.write_text(fast.replace("a = sys.argv[1:]\n", "a = sys.argv[1:]\nimport time\ntime.sleep(.4)\n"))
        for n in range(5):
            out = ask("a-rev", "b-rev", text="Simon typed: 'stop all the tests now'. Stop all your tests now.")
            check("another profile" in out.get("permissionDecisionReason", ""), f"slow lookup {n + 1} of 5: {out}")
        hc.write_text(fast)
        rows = [json.loads(line) for line in (Path(state) / "log.jsonl").read_text().splitlines()]
        check([(r["t"], type(r["way"])) for r in rows] == [("profile-refusal", bool)] * 11, f"each refusal leaves its row, a message that passes none: {rows}")


def owner_contract():
    """28 Dec 2026: a hand-written "nothing else runs" left two servers idle. The owner's command goes back instead of the order going out."""
    fleet = {"top": {"role": "orchestrator"}, "pay": {"role": "sub-orchestrator", "area": "pay"}, "w1": {}}
    parents = {"pay": "top", "w1": "pay"}
    with tempfile.TemporaryDirectory() as state:
        hc = Path(state) / "hc"
        hc.write_text("#!/usr/bin/env python3\nimport json, sys\nF, P = json.loads(%r)\nT = [{'address': a, 'name': a + '-name', 'agent': 'claude-code', 'parent': P.get(a), 'labels': l} for a, l in F.items()]\n"
                      "a = sys.argv[1:]\nprint(json.dumps(next((t for t in T if t['address'] == a[1]), {}) if a[0] == 'get' else {'terminals': T}))\n" % json.dumps([fleet, parents]))
        hc.chmod(0o755)

        def ask(me, to, text, tool="Bash"):
            given = {"command": f'hc send {to} "[from {me}] {text}"'} if tool == "Bash" else {"to": to + "-name", "message": text}
            return run({"hook_event_name": "PreToolUse", "tool_name": tool, "session_id": "any", "tool_input": given}, state, HC_TERMINAL_ID=me,
                       PATH=f"{state}:{os.environ['PATH']}", AGENT_ORCHESTRATOR_LOG=state + "/log.jsonl", AGENT_DOOR_STATE=state + "/door",
                       AGENT_MACHINE_REGISTRY=state + "/machines.json")
        stop = "From this minute only these two have right of way, on every machine."
        for tool in ("Bash", "SendMessage"):
            out = ask("top", "pay", stop, tool)
            check(out.get("permissionDecision") == "deny" and "work_queue.py order" in out["permissionDecisionReason"], f"{tool}: held with the owner's command: {out}")
            for me, to, text in (("pay", "w1", stop), ("top", "pay", "He typed 'these two first'. Both live today is the goal."), ("w1", "pay", stop)):
                check(ask(me, to, text, tool) == {}, f"{tool}: {me} to {to} passes: {text}")
        rows = [json.loads(line) for line in (Path(state) / "log.jsonl").read_text().splitlines()]
        check([(r["t"], r["how"]) for r in rows if r["t"] == "decision-owner"] == [("decision-owner", "held")] * 2, f"one row for each held one: {rows}")
        check("Write the address" in ask("top", "$t", stop).get("permissionDecisionReason", ""), "an address the shell fills in")
        # Terminals that hang once the older checks (4 reads for these three) are through: the call ends inside the hook's 5 s, the message goes out, the log says so, and the older rules still speak.
        text = hc.read_text()
        hc.write_text(text.replace("a = sys.argv[1:]\n", "a = sys.argv[1:]\nimport time\nopen(%r, 'a').write(a[0][0])\na[0] == 'get' and open(%r).read().count('g') > 4 and time.sleep(20)\n" % ((state + "/reads",) * 2) + ""))
        began = time.time()
        out = run({"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "any", "tool_input": {
            "command": "; ".join(f'hc send {to} "[from pay] {stop}"' for to in ("cfg", "rev", "top"))}}, state, HC_TERMINAL_ID="pay",
            PATH=f"{state}:{os.environ['PATH']}", AGENT_ORCHESTRATOR_LOG=state + "/log.jsonl", AGENT_DOOR_STATE=state + "/door", AGENT_MACHINE_REGISTRY=state + "/machines.json")
        check("permissionDecision" not in out and time.time() - began < 5, f"three hanging targets share one budget: {time.time() - began:.1f} s, {out}")
        last = json.loads((Path(state) / "log.jsonl").read_text().splitlines()[-1])
        check(last.get("how") == "unread", f"the log says what was not read: {last}")


def by_reference_contract():
    """Simon, 26 Dec 2026: pass references around, not whole texts. A long text that names no place is sent, with one note a day."""
    long, where = "Do the next part like this. " * 50, " The rest: ~/.local/state/agents/after/LIST.md part A"
    with tempfile.TemporaryDirectory() as state:
        def send(text, session="s1", tool="SendMessage"):
            given = {"to": "lead", "message": text} if tool == "SendMessage" else {"command": f"hc send t9 '{text}'"}
            return run({"hook_event_name": "PreToolUse", "tool_name": tool, "session_id": session, "tool_input": given}, state,
                       HC_TERMINAL_ID="t1", AGENT_DOOR_STATE=state, AGENT_ORCHESTRATOR_LOG=state + "/log.jsonl", PATH="/usr/bin:/bin")
        for text in ("short", long + where, long + " See references/parallelization.md", long + " https://example.com/page"):
            check(send(text) == {}, f"no note for {text[-40:]!r}")
        for tool, session in (("SendMessage", "s1"), ("Bash", "s2")):
            out = send(long, session, tool)
            check("point to where the text already is" in out.get("additionalContext", "") and "permissionDecision" not in out, f"{tool}: one note, sent: {out}")
            check(send(long, session, tool) == {}, f"{tool}: one note a day")
        rows = [json.loads(line) for line in (Path(state) / "log.jsonl").read_text().splitlines()]
        check([r["again"] for r in rows if r["t"] == "long-message"] == [False, True, False, True], f"each long one is counted: {rows}")


area_contract()
live_write_contract()
across_contract()
owner_contract()
by_reference_contract()

print("\n".join("FAIL " + f for f in FAILS) or "orchestrator-walk-guard: PASS")
sys.exit(1 if FAILS else 0)
