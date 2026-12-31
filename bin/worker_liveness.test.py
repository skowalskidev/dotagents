#!/usr/bin/env python3
"""Offline tests for bin/worker_liveness.py: fixture transcripts, a fixed clock, a scratch state dir."""
import json
import os
import subprocess
import sys
import tempfile
from io import BytesIO
from unittest.mock import patch
from pathlib import Path
import atexit, os as _state_os, shutil as _state_shutil, tempfile as _state_tempfile  # noqa: E401,E402
_state = _state_tempfile.mkdtemp()  # a test never writes into the live message count or start lock
atexit.register(_state_shutil.rmtree, _state, True)
_state_os.environ.update(AGENT_DOOR_STATE=_state + "/door", AGENT_ROLES_LOCK=_state + "/lock", AGENT_SENDS_STORE=_state + "/sends.jsonl")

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
    check("check before you call it running" in out, f"no word on what a silent worker means: {out}")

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

# 21 Dec incident: an approval dialog under a native "done" status, and a first turn that did no work.
APPROVAL = " Do you want to proceed?\n ❯ 1. Yes\n   2. No, and tell Claude what to do differently (esc)\n"
claude_done = {"agent": "claude-code", "address": "vps/t1", "state": "live", "status": "done", "turn": 1}
check(inspect_terminal(claude_done, APPROVAL)["verdict"] == "BLOCKED", "approval dialog at done was not BLOCKED")
check(inspect_terminal(dict(claude_done, status={"state": "blocked", "kind": "permission"}), "❯ ")["verdict"]
      == "BLOCKED", "native blocked status was not BLOCKED")
check(inspect_terminal({"agent": "codex", "address": "c", "state": "live", "status": "idle", "turn": 0},
                       "Would you like to run the following command?\n› 1. Yes, proceed\n  2. No")["verdict"]
      == "BLOCKED", "Codex approval menu was not BLOCKED")
check(inspect_terminal(dict(claude_done, status="working"), APPROVAL + "✻ Thinking… (3s · esc to interrupt)\n"
                       "⏵⏵ auto mode on · esc to interrupt")["verdict"] == "RUNNING", "an old menu above live work")
check(inspect_terminal(claude_done, "● I cannot find /Users/x/brief.md on this machine.\n❯ \n")["verdict"]
      == "NO_WORK", "a first turn with no tool call was not NO_WORK")
check(inspect_terminal(claude_done, "  Read 3 files, ran 2 shell commands\n● Ran 4 shell commands\n❯ \n")["verdict"]
      == "STALLED", "a worker that ran tools was NO_WORK")
check(inspect_terminal(dict(claude_done, turn=5), "● All done.\n❯ \n")["verdict"] == "STALLED",
      "a later-turn idle worker was NO_WORK")


def fake_hc(cmd, **kw):
    terms = [{"address": "t1", "agent": "claude-code", "status": "working"},
             {"address": "vps/t2", "agent": "claude-code", "parent": "t1", "status": "done", "turn": 1, "name": "a"},
             {"address": "vps/t3", "agent": "claude-code", "parent": "t1", "status": "working", "turn": 0, "name": "b"},
             {"address": "t9", "agent": "claude-code", "parent": "t8", "status": "done", "turn": 1}]
    screens = {"vps/t2": APPROVAL, "vps/t3": "✻ Working… (3s · esc to interrupt)\n⏵⏵ auto mode on · esc to interrupt"}
    out = {"terminals": terms} if cmd[1] == "ls" else {"text": screens.get(cmd[2], "")}
    return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")


import argparse as _ap
with tempfile.TemporaryDirectory() as tmp, patch.object(wl_mod := __import__("worker_liveness"), "state_dir",
                                                        return_value=Path(tmp)):
    import contextlib as _cl, io as _io
    buf = _io.StringIO()
    with _cl.redirect_stdout(buf):
        rc = wl_mod.cmd_terminals(_ap.Namespace(parent="t1", json=True), run=fake_hc)
    rows = {r["address"]: r["verdict"] for r in json.loads(buf.getvalue())}
    check(rc == 1 and rows == {"vps/t2": "BLOCKED", "vps/t3": "RUNNING"},
          f"terminals check missed the blocked remote child or listed a stranger: {rc} {rows}")

# The 15 Dec incident: a rebuild was reported pending after the requested asset was already served.
import worker_liveness as wl
check(any('BARE_HOST_TIME' in f for f in wl.report_flags('Waiting on preview rebuild, due about 20:50')),
      'bare host ETA was not flagged')
import tempfile as _tempfile
os.environ['AGENT_SENDS_STORE'] = os.path.join(_tempfile.mkdtemp(), 'sends.jsonl')  # never the machine's own notes
with patch.dict(os.environ):
    os.environ.pop('HC_TERMINAL_ID', None)
    check(wl.untagged_sender('w-1: #7 accepted')[0].startswith(wl.UNTAGGED), 'a send with no sender was let through')
    check(not wl.untagged_sender('[from w-1] #7 accepted') and not wl.untagged_sender('/compact'), 'a named sender was refused')
    os.environ['HC_TERMINAL_ID'] = 't1'
    check(not wl.untagged_sender('#7 accepted', get=lambda *_: {'reported': True}), 'a tagged send was refused')
    check(wl.untagged_sender('#7 accepted', get=lambda *_: {'reported': False}), 'a session hc does not know sent with no name')
    known = lambda command, **_: {'reported': command[-1] != 'box/t2'}  # noqa: E731 - t2 is a chat hc shows as a plain shell
    check(wl.untagged_sender('REPORT: done', get=known, to='box/t2')[0].endswith('send it again.'),
          'a send with no name reached a chat hc does not know')
    check(not wl.untagged_sender('REPORT: done', get=known, to='t3') and not wl.untagged_sender('[from w-1] done', get=known, to='box/t2'),
          'a tagged or a named send was refused')
    check(not wl.untagged_sender('done', get=lambda c, **_: {} if c[-1] == 't4' else {'reported': True}, to='t4'),
          'a receiver nobody could look up was called unknown')
    with patch.object(wl, 'hc_json', side_effect=lambda c, *a, **k: known(c)):
        import contextlib as _cl
        import io as _io
        import agent_sends as _sends
        import time
        def hooked(command):
            out, payload = _io.StringIO(), {'hook_event_name': 'PreToolUse', 'session_id': 'abcdef1234', 'tool_input': {'command': command}}
            with _cl.redirect_stdout(out), patch('sys.stdin', _io.StringIO(json.dumps(payload))), patch.object(wl, 'count_sends'), \
                    patch('machine_allocator.restart_holds', return_value=''):
                wl.main(['delivery-hook'])
            return json.loads(out.getvalue() or '{}').get('hookSpecificOutput', {})
        for bare, want in (("hc send box/t2 'REPORT: done'", "hc send box/t2 '[from t1] REPORT: done'"),
                           ('hc send box/t2 "the plan is wrong" && hc send --force box/t2 "[from w-1] x"',
                            'hc send box/t2 "[from t1] the plan is wrong" && hc send --force box/t2 "[from w-1] x"'),
                           ("hc send box/t2 \"$(cat <<'E'\nthe plan is wrong\nE\n)\"", "hc send box/t2 \"[from t1] $(cat <<'E'\nthe plan is wrong\nE\n)\"")):
            got = hooked(bare)
            check(got.get('updatedInput', {}).get('command') == want and 'permissionDecision' not in got
                  and want in got.get('additionalContext', ''), f'an unnamed send does not get its name: {got}')
        with patch.dict(os.environ, AGENT_HOOK_HOST='codex'):
            got = hooked("hc send box/t2 'REPORT: from codex'")
            check(got.get('permissionDecision') == 'deny' and got['permissionDecisionReason'].startswith(wl.UNTAGGED) and 'updatedInput' not in got,
                  f'Codex drops a rewrite, so an unnamed send would go out bare: {got}')
        check(_sends.seen(_sends.digests('REPORT: done'), time.time()) and _sends.seen(_sends.digests('[from t1] REPORT: done'), time.time()),
              'a labelled send is not known as an agent\'s, with and without its label')
        for unsure in ("hc send box/t2 $WORDS", "echo \"hc send box/t2 'x'\"; hc send box/t2 $(cat f)", "hc send box/t2 '/sk:ship-pr merge #12'"):
            check(hooked(unsure).get('permissionDecision') == 'deny', f'a send nobody can label went out bare: {unsure}')
        with patch.object(wl, 'pending_path', return_value=wl.Path('/nonexistent/x')), patch('machine_allocator.restart_holds', side_effect=RuntimeError('past the label')):
            try:
                refused = wl.dispatch('box/t2', 'REPORT: done')
            except RuntimeError:
                refused = {}
            check(not refused, f"our own sender still refuses instead of adding the name: {refused}")
            check(wl.dispatch('box/t2', '/sk:x merge #12')['next'].startswith(wl.UNTAGGED), 'a command got a label that breaks it')
check(wl.report_flags('ETA in 8 minutes', 'Asia/Bangkok') == [], 'relative duration was flagged')
check(wl.report_flags('READY at 03:09 +07', 'Asia/Bangkok') == [], 'Simon-zone time was flagged')
check(wl.report_flags('READY at 03:09 Asia/Bangkok', 'Asia/Bangkok') == [], 'named Simon zone was flagged')
check(wl.report_flags('READY 2026-12-15T03:09:00+07:00', 'Asia/Bangkok') == [], 'RFC3339 offset was read as another clock')
check(any('WRONG_REPORT_ZONE' in f for f in wl.report_flags('READY at 20:09 UTC', 'Asia/Bangkok')),
      'qualified host-zone time escaped normalization')
check(any('BARE_HOST_TIME' in f for f in wl.report_flags('20:06 UTC; ETA 20:50')),
      'a previous clock zone qualified a later bare clock')
with tempfile.TemporaryDirectory() as tmp:
    artifact = Path(tmp) / 'story.js'
    artifact.write_text('build=head-new; plane=E; onSeeking')
    seen = wl.probe_artifact(asset=str(artifact), expected=['head-new', 'plane=E'])
    replay = wl.assess_report('Waiting on preview rebuild, due about 20:50', 'Asia/Bangkok', seen, 40)
    check(replay['verdict'] == 'READY' and any('STALE_WAIT' in f for f in replay['flags']),
          'already-serving preview was relayed as pending')
    check('send READY immediately' in replay['action'], 'ready artifact did not demand immediate delivery')
    check(wl.probe_artifact(asset=str(artifact), expected=['head-old']) is False,
          'stale build marker passed readiness')
    check(wl.probe_artifact(asset=str(artifact), expected=['']) is None, 'empty marker proved readiness')
    missing = wl.assess_report('ETA in 40 minutes', 'Asia/Bangkok')
    check(missing['verdict'] == 'UNVERIFIED' and any('CHALLENGE_ETA' in f for f in missing['flags']),
          'a long human-blocking ETA was not challenged immediately')
    check(wl.assess_report('ETA in 8 minutes', 'Asia/Bangkok', False)['flags'] == [],
          'observed pending short job was flagged')
    cli = subprocess.run([sys.executable, str(SCRIPT), 'report', '--text', 'Waiting on rebuild; ETA in 40 minutes',
                          '--timezone', 'Asia/Bangkok', '--asset', str(artifact), '--expect', 'head-new'],
                         capture_output=True, text=True)
    check(cli.returncode == 1 and json.loads(cli.stdout)['verdict'] == 'READY', 'CLI did not catch stale wait')
    with patch.object(wl, 'state_dir', return_value=Path(tmp)), patch.object(wl, 'hc_json', return_value={'turn':1}), \
            patch.dict(os.environ, HC_TERMINAL_ID='t1'):  # a plain shell on a server has none
        quiet = wl.send_hook({'hook_event_name':'PreToolUse', 'session_id':'s1',
                              'tool_input':{'command':"hc send t1 'Waiting on rebuild, due 20:50'"}})
        check(quiet == '', 'a send got a remark on its wording')
    # A worker's refused report is kept and marked on its own terminal (asus/t9c, #1757, 22 Dec 2026).
    refused = 'Exit code 3\n{"error":{"hint":"see `hc ls --all`","kind":"not_found","message":"no terminal \\"t1\\""}}'
    parents, ran, handed = {'box/t9': 't1', 't5': 'box/t9'}, [], []
    def label(argv, **_):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, '', '')
    def failed(command, error=refused, me='box/t9', event='PostToolUseFailure'):
        with patch.object(wl, 'state_dir', return_value=Path(tmp)), patch.dict(os.environ, HC_TERMINAL_ID=me), \
                patch.object(wl.subprocess, 'run', side_effect=label), \
                patch.object(wl, 'hc_json', side_effect=lambda c, *a, **k: {'parent': parents.get(c[-1])}):
            return wl.lost_report({'hook_event_name': event, 'tool_input': {'command': command}, 'error': error}, run=label, start=lambda *a, **_: handed.append(a[0][-1]))
    said = failed("hc send t1 '#1757 done, PASS'")
    kept = Path(tmp) / 'lost-reports' / 'box_t9.json'
    check('REPORT NOT DELIVERED to t1' in said and 'final message' in said, f'a refused report stayed silent: {said}')
    texts = lambda path: [r['text'] for r in json.loads(path.read_text())]  # noqa: E731
    check(kept.exists() and texts(kept) == ['#1757 done, PASS'], 'the refused report was not kept')
    check(handed == ['relay-lost'], f'the hand-over did not start at once: {handed}')
    check(ran[0][:5] == ['hc', 'label', 'box/t9', 'report.lost=1', f'report.file={kept}'] and ran[0][5].startswith('report.at='), f'the terminal was not marked: {ran}')
    for why, got in (('its own worker', failed("hc send t5 'go on'")), ('another failure', failed("hc send t1 'x'; false", error='Exit code 1')), ('no send', failed('false'))):
        check(got == '', f'marked as a lost report: {why}')
    check(len(ran) == 1, 'a message that is no lost report marked a terminal')
    failed("hc send t1 'a' ; hc send t2 'b'")
    check(texts(kept) == ['#1757 done, PASS', 'a', 'b'], f'of two sends each is kept, and the first report stays: {texts(kept)}')
    failed("hc send t8 'the walk is wrong'", me='t1')
    check(texts(kept.with_name('t1.json')) == ['the walk is wrong'], 'a sender with no parent lost its message')
class Response(BytesIO):
    status = 200
with patch('urllib.request.urlopen', return_value=Response(b'head-new plane=E')) as request:
    check(wl.probe_artifact(url='https://preview.invalid/story.js', expected=['head-new','plane=E']) is True,
          'served asset was not observed')
    check(request.call_args.kwargs['timeout'] == 5, 'preview probe has no bound')
with patch('urllib.request.urlopen', side_effect=TimeoutError):
    check(wl.probe_artifact(url='https://preview.invalid/story.js', expected=['head-new']) is None,
          'probe failure was treated as a verified wait')

def test_a_report_returned_in_the_parent_agent_call_is_done():
    import transcript_index
    import io
    import obligations
    for label,status,error,tool,returned_id,want in [
            ('returned','completed',False,'Agent','worker','DONE'),
            ('active-task-alias','completed',False,'Task','worker','DONE'),
            ('async','async_launched',False,'Agent','worker','STALLED'),
            ('error','completed',True,'Agent','worker','STALLED'),
            ('other-tool','completed',False,'Bash','worker','STALLED'),
            ('other-agent','completed',False,'Agent','other','STALLED'),
            ('stale','completed',False,'Agent','worker','STALLED'),
            ('empty','completed',False,'Agent','worker','STALLED'),
            ('resumed','completed',False,'Agent','worker','RUNNING'),
            ('index-busy','completed',False,'Agent','worker','STALLED')]:
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);subs=base/'project'/SESSION/'subagents';subs.mkdir(parents=True)
            write_agent(subs,'worker',[entry('assistant','2026-12-09T11:58:00Z',[dict(type='text',text='Checked the requested page and returned the result.')])],finished=label!='resumed')
            parent=subs.parent.with_suffix('.jsonl')
            launched=entry('assistant','2026-12-09T11:57:00Z',[dict(type='tool_use',id='agent-call',name=tool,input={})])
            response=entry('user','2026-12-09T11:58:01Z',[dict(type='tool_result',tool_use_id='agent-call',is_error=error,content='Returned the requested report.')])
            response['toolUseResult']=dict(status=status,agentId=returned_id,content=[dict(type='text',text='Returned the requested report.')])
            if label=='stale':response['timestamp']='2026-12-09T11:57:30Z'
            if label=='empty':response['toolUseResult']['content']=[]
            trace=json.dumps(launched)+'\n'+json.dumps(response)+'\n'
            if label=='resumed':
                trace+=json.dumps(entry('assistant','2026-12-09T11:58:02Z',[dict(type='tool_use',id='resume-call',name='Agent',input={'resume':'worker'})]))+'\n'
            parent.write_text(trace)
            from contextlib import nullcontext
            blocked=patch.object(transcript_index,'fold',side_effect=transcript_index.Deferred('fixture')) if label=='index-busy' else nullcontext()
            with patch.object(transcript_index,'HOME',str(base/'index')),blocked:
                result=wl.inspect(subs/'agent-worker.jsonl',20,wl.parse_ts(NOW),checkout=False)
            check(result['verdict']==want,'returned Agent recognition '+label+': '+result['verdict'])
            if label=='index-busy':check('not yet readable' in result['last_said'],'an unread return receipt was not named')
            if want=='DONE':
                payload=dict(hook_event_name='UserPromptSubmit',session_id=SESSION,transcript_path=str(parent),cwd=str(base))
                with patch.object(sys,'stdin',io.StringIO(json.dumps(payload))),patch.object(obligations,'quiet_context',return_value='') as note,patch.object(transcript_index,'HOME',str(base/'index')):
                    wl.cmd_hook()
                check(not note.call_args.args[3],'the prompt hook called a returned helper stalled')

test_a_report_returned_in_the_parent_agent_call_is_done()


# The note tells an agent's message from Simon's words: the message counter never delays or drops it.
@patch.dict('os.environ', {'HC_TERMINAL_ID': 't-fixture'})  # an unattended run has no terminal of its own
def test_the_send_is_noted_before_it_is_counted_and_a_bad_counter_costs_nothing():
    import time
    sys.path.insert(0, str(SCRIPT.parent))
    import agent_door
    import agent_sends
    import worker_liveness as wl
    payload = {'hook_event_name': 'PreToolUse', 'session_id': 's1',
               'tool_input': {'command': "hc send t1 'one' ; hc send t2 'two' ; hc send t3 'three'"}}
    for label, counter in (('slow', lambda *a: time.sleep(3)), ('broken', RuntimeError('fixture'))):
        order = []
        def count(*a, counter=counter):
            order.append('count')
            if isinstance(counter, Exception):
                raise counter
            counter()
        began = time.monotonic()
        with patch.object(agent_door, 'check', side_effect=count), patch.object(wl, 'hc_json', return_value={}), \
                patch.object(agent_sends, 'note', side_effect=lambda sends: order.append('note')), \
                patch.object(wl, 'state_dir', return_value=Path(_state)):
            try:
                wl.send_hook(payload)
            except RuntimeError:
                pass
        took = time.monotonic() - began
        check(order[:1] == ['note'], f'a {label} counter ran before the send was noted: {order}')
        check(took < 2.8, f'a {label} counter delayed the send hook {took:.1f} s')


test_the_send_is_noted_before_it_is_counted_and_a_bad_counter_costs_nothing()

for f in FAILS:
    print("FAIL", f)
print("worker_liveness.test: " + ("PASS" if not FAILS else f"{len(FAILS)} failure(s)"))
sys.exit(1 if FAILS else 0)
