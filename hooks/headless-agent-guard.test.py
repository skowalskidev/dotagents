#!/usr/bin/env python3
"""Both directions for hooks/headless-agent-guard.py, driven the way the harness drives it."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

GUARD = Path(__file__).parent / "headless-agent-guard.py"
FAILS = []


def decision(command, cwd):
    p = subprocess.run([sys.executable, str(GUARD)], capture_output=True, text=True,
                       input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd}),
                       env={**os.environ, "AGENT_MACHINE_REGISTRY": str(Path(cwd) / "machines.json")})
    return "deny" if '"deny"' in p.stdout else "allow"


def check(name, cond):
    print(("ok    " if cond else "FAIL  ") + name)
    if not cond:
        FAILS.append(name)


with tempfile.TemporaryDirectory() as d:
    t = Path(d)
    (t / "machines.json").write_text(json.dumps({"machines": [
        {"name": "home", "local": True}, {"name": "asus", "herdr": "asus", "runs": None},
        {"name": "box-1", "herdr": "box", "runs": ["none"]}, {"name": "vps", "herdr": "vps", "runs": None}]}))
    (t / "matrix.py").write_text("import subprocess\nsubprocess.run(['claude', '-p', '--output-format', 'json', 'ok'])\n")
    (t / "marked.py").write_text("import os,subprocess\nsubprocess.run(['claude','-p','ok'], env={**os.environ, 'AGENT_DELEGATED_WORKER': '1'})\n")
    (t / "probe.sh").write_text("#!/bin/sh\nfor i in 1 2; do claude --print hi; done\n")
    (t / "cx.sh").write_text("codex exec 'review this'\n")
    (t / "names.py").write_text("print('run claude -p yourself if you like')\nHELP = 'claude -p'\n")
    (t / "plain.py").write_text("print('hello')\n")

    must_fire = [
        ("the incident: a script spawning claude -p in an argv list", "python3 matrix.py ~/.agents out.json"),
        ("an interpreter with flags", "/usr/bin/python3 -u matrix.py"),
        ("a shell script spawning claude --print", "bash probe.sh"),
        ("a script spawning codex exec", "sh cx.sh"),
        ("timeout reaches the binary", "timeout 120 claude -p 'reply ok'"),
        ("env reaches the binary", "env FOO=1 claude -p hi"),
        ("command builtin skips the function", "command claude --print hi"),
        ("an absolute path to the binary", "/opt/homebrew/bin/claude -p hi"),
        ("codex exec under timeout", "cd /tmp && timeout 60 codex exec 'hi'"),
        ("a later stage of a chain", "cd /tmp && timeout 120 claude -p --output-format json 'x' > o.json"),
        ("the incident: a Reviewer started as the Orchestrator's child (2026-12-08)",
         "hc run --bg --name reviewer --cwd /r claude 'You are the Reviewer'"),
        ("a role label even with --no-parent", "hc run --bg --no-parent --label role=reviewer claude 'brief'"),
        ("a template named for a role", "hc run --bg reviewer 'review #12'"),
        ("a brief naming the reviewer skill", "hc run --bg --name r2 claude '/sk:meta-reviewer-conveyor-belt-review-priority-queue go'"),
        ("an orchestrator role agent", "hc run --bg --name orchestrator claude 'x'"),
        ("the incident: a machine verify agent started in its own space (2026-12-11)",
         """herdr-app do space.new '{"name":"verify asus (server)","folder":"/home/s/r","machine":"asus","argv":["/home/s/.local/bin/claude"],"focus":false}'"""),
        ("a codex agent in a new tab", """herdr-app do tab.new '{"space":"sp1","argv":["codex"],"folder":"/r"}'"""),
        ("the launcher in a new space", """herdr-app do space.new '{"name":"x","argv":["/Users/s/.agents/bin/claude-launch.py"]}'"""),
        ("hc run --no-parent of a worker", "hc run --bg --no-parent --name pr12-gate --cwd /r claude 'gate #12'"),
        ("hc run --no-parent on another machine", "hc run --bg --no-parent --on asus --name v codex 'verify'"),
    ]
    must_pass = [
        ("the launcher function as typed", "claude -p 'reply ok'"),
        ("the launcher function after cd", "cd /tmp && claude -p hi"),
        ("the marker as a prefix", "AGENT_DELEGATED_WORKER=1 timeout 120 claude -p hi"),
        ("the launcher by path", "~/.agents/bin/claude-launch.py -p hi"),
        ("a script that sets the marker", "python3 marked.py"),
        ("a script that only names the command in text", "python3 names.py"),
        ("an unrelated script", "python3 plain.py"),
        ("interactive claude, no print flag", "timeout 30 claude --version"),
        ("grep for the words", "grep -rn 'claude -p' docs/"),
        ("quoted text naming the commands", "printf 'guard (unmarked claude -p/codex exec) landed' > n.md"),
        ("a double-quoted message", 'git commit -m "timeout 60 claude -p is now blocked"'),
        ("a heredoc body naming the commands", "cat > n.md <<'EOF'\nrun timeout 60 claude -p here\nEOF\nwc -l n.md"),
        ("a task worker under the Orchestrator", "hc run --bg --name pr1931-gate --cwd /r claude 'gate #1931'"),
        ("a Reviewer's prep worker", "hc run --bg --name review-1922 claude 'prepare #1922; report to the Reviewer'"),
        ("the role helper itself", "python3 ~/.agents/bin/agent_roles.py send reviewer --cwd /r 'walk #1922'"),
        ("a remote worker started as the caller's child", "hc run --bg --on asus --outlive-parent --name verify-asus claude 'verify'"),
        ("the worker launcher", "python3 ~/.agents/bin/worker_launch.py --name v --on asus --cwd /home/s/r 'verify'"),
        ("a shell-only space", """herdr-app do space.new '{"name":"logs","folder":"/r","focus":false}'"""),
        ("a space Simon asked for", """HERDR_TOP_LEVEL=simon-asked herdr-app do space.new '{"name":"mine","argv":["claude"]}'"""),
        ("hc run --no-parent of a non-agent program", "hc run --bg --no-parent --name srv npm run dev"),
        ("reading spaces", "herdr-app ls | grep claude"),
        ("the config's own bin script", f"python3 {GUARD.parent.parent / 'bin' / 'haiku_judge.py'} --help"),
    ]
    must_fire += [
        ("the incident: base64 piped into hc exec with no -i", "base64 f | hc exec --on asus -- sh -c 'base64 -d > /tmp/f'"),
        ("a redirect into hc exec with no -i", "hc exec --on asus -- sh -c 'cat > /tmp/f' < local.txt"),
    ]
    must_pass += [
        ("a pipe into hc exec -i", "cat f | hc exec -i --on asus -- tee /tmp/f"),
        ("a pipe into hc exec --stdin", "cat f | hc exec --stdin --on asus -- tee /tmp/f"),
        ("hc exec with no stdin, piped onward", "hc exec --on asus -- cat /tmp/f | head -3"),
        ("hc exec whose program takes -i", "hc exec --on asus -- grep -i foo /tmp/f"),
    ]
    must_fire += [
        ("hc exec on a machine Simon ruled out", "hc exec --on box -- ls"),
        ("its registry name, with other flags first", "cat f | hc exec --timeout 9 -i --on=box-1 python3 -"),
        ("the incident: a loop over machines that names it (23 Dec 2026)",
         "for m in vps box; do (hc exec --on $m -i sh -c 'x' < f) & done; wait"),
        ("hc put beside one of its terminals", "hc put box/t5 notes.md"),
        ("hc file write on it", "hc file write --on box /home/u/f"),
    ]
    must_pass += [
        ("another machine", "hc exec --on vps -- ls"),
        ("a loop that leaves it out", "for m in vps asus; do hc exec --on $m -- ls; done"),
        ("a longer name that only starts the same", "hc exec --on box-2 -- ls"),
        ("its name inside the program's own words", "hc exec --on vps -- grep box notes.md"),
        ("a message to a worker there, and the list", "hc send box/t5 'stop now' && hc ls --all"),
    ]
    login = {'machine':'box','folder':'/home/test/.agents','name':'Login box','tab':'claude-login',
             'argv':['claude','/login'],'focus':True}
    import shlex
    must_pass.append(('visible native Claude login JSON', 'herdr-app do space.new '+shlex.quote(json.dumps(login))))
    flags = """herdr-app do space.new --machine box --folder /home/test/.agents --name 'Login box' --tab claude-login --focus false --argv '["claude","/login"]'"""
    must_pass.append(('visible native Claude login flags', flags))
    must_pass.append(('pane title alone is not an agent', '''herdr-app do space.new --name 'claude notes' --argv '["bash"]' '''))
    must_fire.append(('worker parent guard also parses --argv', flags.replace('/login','implement task')))
    must_fire.append(('login exception has no task', flags+' --task "write code"'))
    spawner = Path(d) / "spawns.py"
    spawner.write_text("import subprocess\nsubprocess.run(['claude', '-p', 'x'])\n")
    must_pass += [
        ("a search in a script that spawns", f"grep -n claude {spawner}"),
        ("two reads of it", f"sed -n 1,5p {spawner} | head -2; wc -l {spawner}"),
        ("its removal", f"rm {spawner}"),
        ("a hook of this config that names the words", f"python3 {GUARD.parent}/outbound-message-guard.py"),
        ("a role skill named beside an hc run", "python3 x.py decline sk:orchestrator-status 'read'; hc run --on vps --name w1 -- claude 'fix #12'"),
        ("an hc run named in a note", "cat >> notes.md <<'E'\nhc run --name orchestrator claude\nE"),
    ]
    must_fire += [
        ("the same script run by its path", str(spawner)),
        ("run after a search in it", f"grep -n claude {spawner} && {spawner}"),
        ("read into a shell", f"cat {spawner} | sh"),
        ("read into python", f"cat {spawner} | python3 -"),
        ("run on the line after a read", f"wc -l {spawner}\n{spawner}"),
        ("a role skill in the hc run itself", "hc run --name w1 -- claude 'run sk:orchestrator-status'"),
        ("a role skill in the brief file the hc run reads", "echo orchestrator-status > b.md; hc run --name w1 -- claude \"$(cat b.md)\""),
        ("a brief written and read in one command", "cat > b.md <<'E'\norchestrator-status\nE\nhc run --name w1 -- claude \"$(cat b.md)\""),
        ("an hc run a shell reads from a heredoc", "bash <<'E'\nhc run --name orchestrator claude\nE"),
    ]
    for name, cmd in must_fire:
        check("fires: " + name, decision(cmd, d) == "deny")
    for name, cmd in must_pass:
        check("passes: " + name, decision(cmd, d) == "allow")
    order = Path(d) / "sleep-order.json"
    for asleep in (True, False):
        order.write_text(json.dumps({"machine": "vps", "quiet": asleep, "until": None, "ordered_at": 1, "event_id": "e"}))
        for cmd in ("hc exec --on vps -- uptime", "hc file read --on vps /etc/hosts", "for m in vps other; do hc exec --on $m -- ls; done",
                    "hc send vps/t3 'next step'", "hc get vps/t3 --json", "hc run --bg --on vps --name w1 npm test", "ssh -o BatchMode=yes me@vps uptime", "ssh vps", "scp a.txt vps:/tmp/"):
            check(f"a machine under his sleep order, asleep {asleep}: {cmd[:24]}", decision(cmd, d) == ("deny" if asleep else "allow"))
        for cmd in ("hc exec --on other -- ls", "hc send t5 'vps/t3 sleeps, leave vps alone'", "for t in t1 t2; do hc read $t; done; grep vps notes.md", "ssh other grep vps /etc/hosts",
                    "rsync -a vps/ other:/x", "git commit -m 'ssh vps is refused'", "hc ls --all"):
            check(f"stays open, asleep {asleep}: {cmd[:40]}", decision(cmd, d) == "allow")
    p = subprocess.run([sys.executable, str(GUARD)], capture_output=True, text=True, input="not json")
    check("fails open on a malformed payload", p.returncode == 0 and p.stdout == "")

print(f"\n{'ALL PASSED' if not FAILS else str(len(FAILS)) + ' FAILED'}")
sys.exit(1 if FAILS else 0)
