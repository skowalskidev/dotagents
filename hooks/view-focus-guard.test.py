#!/usr/bin/env python3
"""Both directions for hooks/view-focus-guard.py, driven the way the harness drives it (a payload on stdin), with a
stand-in `herdr-app` so Simon's window is never read or touched."""
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GUARD = HERE / "view-focus-guard.py"
sys.path.insert(0, str(ROOT / "bin"))
import herdr_fake  # noqa: E402
spec = importlib.util.spec_from_file_location("vfg", GUARD)
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
_KEPT = tempfile.TemporaryDirectory()
os.environ["WORKER_LIVENESS_STATE"] = _KEPT.name  # no test keeps a text where the real hand-over looks
FAILS, NUM = [], count()


def check(cond, name):
    print(("ok    " if cond else "FAIL  ") + name)
    if not cond:
        FAILS.append(name)


LAYOUT = {"spaces": [
    {"id": "sp" + "a" * 32, "name": "shopfront", "tabs": [{"id": "t" + "b" * 32, "name": "Reviewer", "terminals": [
        {"terminal": "t17x", "pane": "p" + "c" * 32, "name": None}]}]},
    {"id": "sp" + "d" * 32, "name": "Acme", "tabs": [{"id": "t" + "e" * 32, "name": "Orchestrator", "terminals": [
        {"terminal": "t17y", "pane": "p" + "f" * 32, "name": None}]}]}]}
SPACE = '{"id":"sp' + "a" * 32 + '"}'


def stamp(age):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - age))


def typed(text, age=5):
    return {"type": "user", "timestamp": stamp(age), "origin": {"kind": "human"}, "message": {"role": "user", "content": text}}


def queued(text, age=5):
    return {"type": "attachment", "timestamp": stamp(age), "attachment": {
        "type": "queued_command", "prompt": text, "commandMode": "prompt", "origin": {"kind": "human"}}}


with tempfile.TemporaryDirectory() as d:
    tmp = Path(d)
    (tmp / "herdr-app").write_text("#!/bin/sh\ncat <<'E'\n" + json.dumps(LAYOUT) + "\nE\n")
    (tmp / "herdr-app").chmod(0o755)
    (tmp / "jump.py").write_text("import subprocess\nsubprocess.run(['herdr-app', 'do', 'space.select', '{}'])\n")
    (tmp / "show.sh").write_text("herdr-app do agent.focus --terminal t17x\n")
    (tmp / "plain.py").write_text("print('herdr-app shows spaces')\n")

    def denied(command, rows=(), env=None, raw=None):
        log = tmp / f"{next(NUM)}.jsonl"
        log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        clean = {k: v for k, v in os.environ.items() if k not in ("AGENT_DELEGATED_WORKER", "HERDR_APP_HOME")}
        p = subprocess.run([sys.executable, str(GUARD)], capture_output=True, text=True,
                           env={**clean, "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}", **(env or {})},
                           input=raw if raw is not None else json.dumps({
                               "tool_name": "Bash", "tool_input": {"command": command}, "cwd": d, "transcript_path": str(log)}))
        assert p.returncode == 0, p.stderr
        return '"deny"' in p.stdout

    def each(cases):  # one process per case, four at a time
        with ThreadPoolExecutor(4) as pool:
            return zip(cases, pool.map(lambda c: denied(c[-1]), cases))

    for (name, command), got in each([
            ("the cause: selecting a space", f"herdr-app do space.select '{SPACE}'"),
            ("the 17 Dec call, with a timeout and a redirect", "timeout 8 herdr-app do agent.focus --terminal t17x >/dev/null 2>&1; echo focused"),
            ("a JSON object naming the command", """herdr-app do '{"command":"pane.focus","terminal":"t17x"}'"""),
            ("a key-style argument", "herdr-app do tab.select:2"),
            ("a login opened in front", """herdr-app do space.new --name l --argv '["claude","/login"]' --focus true"""),
            ("a new tab with no focus field: Herdr shows it at once", """herdr-app do tab.new '{"name":"logs"}'"""),
            ("a new space with a shell-filled object", 'herdr-app do space.new "{\\"name\\":\\"$N\\"}"'),
            ("inside sh -c", "bash -lc 'cd /tmp && herdr-app do space.next'"),
            ("inside a substitution", 'echo "$(herdr-app do agent.next)"'),
            ("over ssh", "ssh mac 'PATH=/opt/homebrew/bin:$PATH herdr-app do agent.focus --terminal t7'"),
            ("through hc exec", "hc exec --on mac -- herdr-app do agent.focus --terminal t7"),
            ("through eval and a prefix", "eval 'env A=1 herdr-app do space.prev'"),
            ("a script it wrote", "python3 jump.py"), ("a shell script it wrote", "sh ./show.sh"), ("run by path", "./show.sh"),
            ("inline code", """python3 -c "import subprocess; subprocess.run(['herdr-app','do','tab.select','{}'])" """),
            ("a heredoc program", "python3 - <<'E'\nimport subprocess\nsubprocess.run(['herdr-app','do','agent.focus','{}'])\nE"),
            ("a script after a cd", f"cd {d} && cd . && python3 jump.py"),
            ("a timeout with a unit", "timeout 8s herdr-app do space.next"), ("a pane split where he is", "herdr-app do pane.split:right"),
            ("a terminal opened as a tab", """herdr-app do terminal.open '{"place":"tab"}'"""),
            ("through xargs", "ls out/*.png | xargs open"), ("through find", "find out -name '*.png' -exec open {} \\;"),
            ("a PR page in his browser", "gh pr view 12 --web"), ("the short flag", "gh pr view 12 -w"),
            ("a run in his browser", "gh run view 5 -w"), ("a list in his browser", "gh run list --web"),
            ("a process made frontmost", """osascript -e 'tell application "System Events" to set frontmost of process "Safari" to true'"""),
            ("an osascript heredoc", "osascript <<'E'\ntell application \"Safari\" to activate\nE"),
            ("open in code", """python3 -c "import subprocess; subprocess.run(['open', 'a.pdf'])" """),
            ("open in a shell string", """node -e "require('child_process').execSync('open a.pdf')" """),
            ("open <file>", "cd out && open 1.png 2.png"), ("open -a", 'open -a "Device Hub"'), ("open -R", "open -R a.pdf"),
            ("an app told to activate", """osascript -e 'tell application "Safari" to activate'"""),
            ("a dialog", """osascript -e 'display dialog "done"'"""),
            ("the login tool asked to show", "python3 ~/.agents/bin/claude_login.py open --show"),
            ("an agent-typed excuse", "HERDR_TOP_LEVEL=simon-asked herdr-app do space.select '{}'"),
            ("his own window named as if it were another", "HERDR_APP_HOME=~/.config/herdr-app herdr-app do space.next")]):
        check(got, "denied: " + name)

    for (name, command), got in each([
            ("a new tab behind", """herdr-app do tab.new '{"name":"logs","focus":false}'"""),
            ("a new space behind", "herdr-app do space.new --name x --focus false"),
            ("reading the window", "herdr-app ls; herdr-app status"), ("closing a finished space", "herdr-app do space.close '{\"id\":\"x\"}'"),
            ("open -g", 'open -g -a Docker'), ("open -ga", "open -ga Simulator"),
            ("a hidden browser", "open -gna Chrome --args --headless"),
            ("a search for the words", 'grep -rn "space.select\\|agent.focus" bin; git log --grep "open report"'),
            ("words in an echo", 'echo "herdr-app do space.select moves the view"'),
            ("words in a note", "cat > n.md <<'E'\nherdr-app do agent.focus --terminal t1\nopen a.pdf\nE"),
            ("a message to an agent", 'hc send t1 "never run herdr-app do agent.focus"'),
            ("a search over ssh", "ssh box 'grep -rn open src'"), ("an edit that names the call", """python3 - <<'E'\ns = s.replace('herdr-app do space.select', 'x')\nE"""),
            ("an exported throwaway window", "export HERDR_APP_HOME=/tmp/throwaway && herdr-app do space.next"),
            ("this test itself", f"python3 {Path(__file__).resolve()}"), ("a split of a named pane", "herdr-app do pane.split --direction right --pane p1"),
            ("reading a PR", "gh pr view 12 --json title"),
            ("the runs of one workflow", "gh run list -w deploy.yml --limit 5"), ("installing the theme", "herdr-app do layout.switch --name dark-night"),
            ("code that only holds the word", """python3 - <<'E'\ns = s.replace("['open', 'closed']", "x")\nE"""),
            ("open behind, in code", """python3 -c "import subprocess; subprocess.run(['open', '-g', 'a.pdf'])" """),
            ("a script with no view call", "python3 plain.py"), ("the login tool behind", "python3 ~/.agents/bin/claude_login.py open"),
            ("a throwaway window", "HERDR_APP_HOME=/tmp/throwaway herdr-app do space.next"),
            ("a quiet osascript", "osascript -e 'input volume of (get volume settings)'"),
            ("quitting an app", """osascript -e 'quit app "Docker Desktop"'""")]):
        check(not got, "passes: " + name)

    go = f"herdr-app do space.select '{SPACE}'"
    for name, rows, command, want in [
            ("show me the Reviewer", [typed("show me the reviewer")], go, False),
            ("put me through to the Reviewer", [typed("ok, put me through to the reviewer pls")], go, False),
            ("typed while the agent worked", [typed("fix it", 900), queued("open the shopfront space")], go, False),
            ("by its address", [typed("switch to t17x")], "herdr-app do agent.focus --terminal t17x", False),
            ("could you open it", [typed("could you open the reviewer")], go, False),
            ("show it", [typed("#12 is built? show me it")], go, False),
            ("the file by name", [typed("open the audit report for me")], "open out/audit-report.pdf", False),
            ("the screenshots", [typed("ok show me the screenshots")], "open a1.png b2.png", False),
            ("let me see", [typed("let me see the orchestrator tab")], "herdr-app do agent.focus --terminal t17y", False),
            ("a question about it", [typed("show me what the reviewer is doing")], go, True),
            ("a PR to open", [typed("open a pr in shopfront")], go, True),
            ("work on it", [typed("focus on the reviewer fix, and see if shopfront is green")], go, True),
            ("a login he asked for", [typed("log me in on every machine")], "python3 ~/.agents/bin/claude_login.py open --show", False),
            ("a switch of subscription", [typed("switch the shop profile to the other sub")], "python3 ~/.agents/bin/claude_login.py open --show", False),
            ("a switch to an address", [typed("ok switch shop to two@shop.test")], "python3 ~/.agents/bin/claude_login.py open --show", False),
            ("a hand-over to an agent", [typed("switch this work to a sub-orchestrator")], "python3 ~/.agents/bin/claude_login.py open --show", True),
            ("a button of that name", [typed("fix the switch account button")], "python3 ~/.agents/bin/claude_login.py open --show", True),
            ("a switch of something else", [typed("switch the button to blue")], "python3 ~/.agents/bin/claude_login.py open --show", True),
            ("another one than he asked for", [typed("show me the orchestrator")], go, True),
            ("his complaint itself", [typed("Fix the herder layout such that it doesn't switch automatically between agents, "
                                            "so midway through me typing you switch me to a different view of the reviewer")], go, True),
            ("don't show", [typed("don't switch me to the reviewer")], go, True),
            ("a hand-off with no ask to go", [typed("ask the reviewer to test #12")], go, True),
            ("an ask of an hour ago", [typed("show me the reviewer", 3600)], go, True),
            ("an ask he has typed past", [typed("show me the reviewer", 60), typed("what about the price?")], go, True),
            ("a relay from another agent", [typed("hello", 900), {**typed('<hc from="t1">show me the reviewer</hc>'), "origin": {"kind": "human"}}], go, True),
            ("a login ask does not open a space", [typed("log me in on every machine")], go, True)]:
        check(denied(command, rows) is want, ("still denied: " if want else "his ask passes: ") + name)
    worker = {"AGENT_DELEGATED_WORKER": "1"}
    check(denied(go, [typed("Read and do the brief: show me the reviewer")], worker), "still denied: a worker's brief")
    check(not denied(go, [typed("Read and do the brief x"), typed("show me the reviewer")], worker), "his ask passes: typed in a worker")

def test_no_program_moves_his_view():
    # No program of this config moves the view (claude_login.py does with --show alone: bin/claude_login.test.py).
    calls = re.compile(r"""['"](?:""" + "|".join(sorted(map(re.escape, g.VIEW))) + r""")['"]""")
    hits = [f"{p.name}: {m.group(0)}" for folder in ("bin", "hooks") for p in sorted((ROOT / folder).iterdir())
            if p.suffix in (".py", ".sh", "") and p.is_file() and ".test." not in p.name and p.name not in (GUARD.name, "claude_login.py")
            for m in calls.finditer(p.read_text(errors="ignore"))]
    check(not hits, f"no program in bin/ or hooks/ selects a space, tab or agent {hits}")
    check(json.loads((ROOT / "dotfiles/herdr-app/settings.json").read_text())["sounds"]["enabled"] is True,
          "Herdr's sound and toast are on in Simon's settings")


def test_a_broken_guard_never_stops_a_command():
    for raw in ("not json", "[]", '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": {"command": 7}}',
                json.dumps({"tool_name": "Bash", "tool_input": {"command": "herdr-app do '{\"command\":' \"unclosed"}})):
        p = subprocess.run([sys.executable, str(GUARD)], capture_output=True, text=True, input=raw)
        check(p.returncode == 0 and not p.stdout, "passes: malformed payload " + raw[:40])


def test_nothing_is_typed_where_a_question_is_open():
    """29 Dec 2026: an agent's `hc keys` answered a question, and the answer read like his. The terminals are a stand-in."""
    def agent(address, state=None, kind=""):
        return {"address": address, "foreground": {"argv": ["claude"]}, **({"status": dict(state=state, kind=kind)} if state else {})}
    terminals = [agent("t1", "blocked", "question"), agent("t2", "blocked", "permission"), agent("t3", "working"), agent("t4", "idle"),
                 agent("t5"), {"address": "t6", "foreground": {"argv": ["zsh"]}}, agent("box/t7", "blocked", "question"), agent("box/t8", "idle"),
                 {"address": "t9", "foreground": {"argv": ["/x/Python", "/x/bin/claude-launch.py"]}},
                 {"address": "t10", "foreground": {"argv": ["/x/claude/versions/9.9.9"]}},
                 {"address": "t11", "foreground": {"argv": ["/x/Python", "/x/bin/scheduled_tasks.py"]}}]
    with herdr_fake.Herdr(terminals=terminals) as fake, tempfile.TemporaryDirectory() as d:
        typing = Path(d, "answer.py")
        typing.write_text("import subprocess\nsubprocess.run(['hc', 'keys', 't4', 'enter'])\n")
        Path(d, "answer.sh").write_text("hc keys t1 2\n")

        def said(command, words="show me everything", tool="Bash", guard=(sys.executable, str(GUARD))):
            log = Path(d, f"{next(NUM)}.jsonl")
            log.write_text(json.dumps(typed(words)) + "\n")
            p = subprocess.run(list(guard), capture_output=True, text=True, cwd=d,
                               env={**os.environ, "HOME": d, "AGENT_ORCHESTRATOR_LOG": f"{d}/events.jsonl"}, input=json.dumps(
                                   {"tool_name": tool, "tool_input": {"command": command}, "cwd": d, "transcript_path": str(log)}))
            assert p.returncode == 0, p.stderr
            return p.stdout

        for name, command in (
                ("a number key on an open question", "hc keys t1 2"), ("Enter on a permission or plan dialog", "hc keys t2 enter"),
                ("Ctrl-C there", "hc keys t2 ctrl+c"), ("Escape there", "hc keys t1 esc"), ("the stop key", "hc interrupt t1"),
                ("a forced send", "hc send t1 'go on' --force"), ("a forced send, the option first", "hc send --force t2 yes"),
                ("a raw stream", "hc attach t1"), ("a full path after a wait", "sleep 1 && /opt/x/bin/hc keys t1 enter"),
                ("in a shell's text", "bash -c 'hc keys t1 enter'"), ("in a shell's heredoc", "bash <<'E'\nhc keys t1 enter\nE"),
                ("in a substitution", "echo $(hc keys t1 enter)"), ("under timeout", "timeout 5 hc keys t1 enter"),
                ("through the gateway", "python3 ~/.agents/bin/herdr.py --timeout 5 keys t1 enter"),
                ("imported in inline code", "python3 -c 'import herdr; herdr.keys(\"t4\", \"enter\")'"),
                ("in a script it runs", "python3 answer.py"), ("in a shell script it runs", "bash answer.sh"),
                ("on another machine", "hc keys box/t7 enter"), ("inside hc exec there", "hc exec --on box -- hc keys t7 enter"),
                ("as one line of hc run there", "hc run --on box 'hc keys t7 enter'"), ("over ssh, unread", "ssh box hc keys t8 enter"),
                ("a terminal that does not exist", "hc keys t99 enter"), ("a name held in a variable", "hc keys $T enter"),
                ("no terminal named", "hc interrupt"), ("a loop", "for t in t3 t4; do hc keys \"$t\" enter; done"),
                ("an agent that says no state", "hc keys t5 enter"), ("its launcher, no state yet", "hc keys t9 enter"),
                ("its versioned program, no state", "hc keys t10 enter"),
                ("the app's key on an open question", "herdr-app do terminal.send_key --keys 1 --terminal t1"),
                ("the same as JSON", "herdr-app do terminal.send_key '{\"keys\": \"1\", \"terminal\": \"t1\"}'"),
                ("the same, all in one object", "herdr-app do '{\"command\": \"terminal.send_key\", \"keys\": \"1\", \"terminal\": \"t2\"}'"),
                ("JSON nobody can read", "herdr-app do \"{\\\"command\\\": \\\"terminal.send_key\\\", $REST}\""),
                ("the app's key, no terminal", "herdr-app do terminal.send_key --keys 1"),
                ("the app's paste", "herdr-app do terminal.paste"), ("its image paste", "herdr-app do terminal.paste_image"),
                ("from a throwaway window", "HERDR_APP_HOME=/x/y herdr-app do terminal.send_key --keys 1 --terminal t1"),
                ("the app's key from code", "python3 -c \"import subprocess; subprocess.run(['herdr-app','do','terminal.paste'])\""),
                ("one string to os.system", "python3 -c \"import os; os.system('hc keys t4 2')\""),
                ("one string to a shell", "python3 -c \"import subprocess; subprocess.run('sleep 1; hc keys t4 2', shell=True)\""),
                ("a forced send in one string", "python3 -c \"import os; os.system('hc send t4 yes --force')\""),
                ("Node", "node -e \"require('child_process').execSync('hc keys t4 2')\""),
                ("Perl", "perl -e 'system(\"hc keys t4 2\")'"), ("Perl without brackets", "perl -e 'system \"hc keys t4 2\"'"),
                ("the gateway's stop key", "python3 -c 'import herdr; herdr.interrupt(\"t4\")'"),
                ("the gateway's key, imported by name", "python3 - <<'E'\nfrom herdr import keys\nkeys('t4', 'enter')\nE"),
                ("the gateway as a module", "python3 -m herdr keys t1 enter"),
                ("the gateway behind options", "python3 -u -B /x/bin/herdr.py keys t1 enter")):
            check(g.OPEN_THERE in said(command), "typing refused: " + name)
        for name, command in (
                ("a working agent", "hc keys t3 ctrl+c"), ("an idle agent", "hc keys t4 enter"), ("a plain shell", "hc keys t6 up enter"),
                ("a forced send to an idle one", "hc send --force t4 hello"), ("a send that is not forced", "hc send t1 hello"),
                ("another machine, no dialog", "hc keys box/t8 enter"), ("the same inside hc exec", "hc exec --on box -- hc keys t8 enter"),
                ("text that is --force", "hc send t1 -- --force"), ("the help", "hc keys --help"), ("a read", "hc read t1"),
                ("watching only", "hc attach --observe t1"), ("a script that is no agent", "hc keys t11 enter"),
                ("the app's key on an idle agent", "herdr-app do terminal.send_key --keys 1 --terminal t4"),
                ("the app's copy", "herdr-app do terminal.copy"), ("the module, a read", "python3 -m herdr get t1 --json"),
                ("a string that only reads", "python3 -c \"import os; os.system('hc read t1')\""),
                ("a mention", "grep -n 'hc keys' notes.md"), ("a quoted mention", "echo 'press hc keys t1 enter'"),
                ("a written file", "cat > notes.md <<'E'\nhc keys t1 enter\nE"),
                ("Python that only edits such text", "python3 - <<'E'\np = open('x').read().replace('a', \"['hc', 'keys']\")\nE")):
            check(not said(command), "passes: " + name)
        hook = ("/bin/bash", str(HERE / "bash-guards.sh"))
        check(g.OPEN_THERE in said("until hc keys t1 2; do sleep 5; done", tool="Monitor", guard=hook),
              "typing refused: a Monitor command")
        check('"deny"' in said("herdr-app do space.select '{}'", words="carry on", tool="Monitor", guard=hook),
              "his view: a Monitor command too")
        fake_calls = [c for c in fake.calls if c[:1] in (["keys"], ["send"], ["interrupt"], ["attach"])]
        check(not fake_calls, "the guard itself only reads")
        for old in Path(_KEPT.name).rglob("*.json"):
            old.unlink()
        handed = Path(_KEPT.name) / "reaper"
        with patch.dict(os.environ, HC_TERMINAL_ID="t4", AGENT_SESSION_REAPER_STATE=str(handed)):
            told = said("hc send --force t1 'the brief is wrong'")
        check(any(c[:3] == ["label", "t4", "report.lost=1"] for c in fake.calls), f"the kept message is marked for the home machine: {fake.calls[-4:]}")
        for _ in range(100):
            if (handed / "relay-lost.lock").exists():
                break
            time.sleep(.1)
        check((handed / "relay-lost.lock").exists(), "a hand-over starts at once")
        kept = [r["text"] for f in Path(_KEPT.name).rglob("*.json") for r in json.loads(f.read_text())]
        check(g.OPEN_THERE in told and "is kept" in told and "goes out by itself" in told and kept == ["the brief is wrong"], f"a refused message is kept: {told} {kept}")
        check("is kept" not in said("hc keys t1 2"), "a key press is not kept")
        check(g.closed_to_keys("t4") is False, "open terminal reads as open")
        rows = [json.loads(line) for line in Path(d, "events.jsonl").read_text().splitlines()]
        check({(r["t"], r["refused"]) for r in rows} == {("typed-call", True), ("typed-call", False)}, "each judged call is counted")
        with herdr_fake.Herdr(terminals=[agent("t4", "idle")], refuse={"t4": ("failed", "no answer")}):
            check(g.OPEN_THERE in said("hc keys t4 enter"), "typing refused: the state can't be read")


def test_w_is_a_filter_only_when_gh_lists_runs():
    # gh's own help: `run list -w` filters by workflow; -w opens the browser on every other command that has it.
    check(not g.view_changes("gh run list -w deploy.yml --limit 5"), "passes: the runs of one workflow, read alone")
    for command in ("gh run list -w deploy.yml --web", "gh run view 5 -w", "gh pr view 12 -w", "gh workflow view 3 -w"):
        check(g.view_changes(command), "still denied: " + command)


def test_code_that_only_quotes_the_call():
    quoted = "python3 - <<'E'\nfrom pathlib import Path\np = Path('x.py')\np.write_text(p.read_text().replace('a', \"\"\"subprocess.run(['open', url])\"\"\"))\nE"
    reads = "python3 - <<'E'\nrows = [l for l in open('notes.md')]\nprint(rows)\nE"
    function = "open() { xcrun simctl openurl \"$U\" \"$1\"; }\nopen http://localhost:3000"
    for name, text in (("a call quoted in a text it edits", quoted), ("Python's own open", reads), ("a shell function named open", function)):
        check(not g.view_changes(text), "passes: " + name)
    for name, text in (("the call in a heredoc", "python3 - <<'E'\nimport subprocess\nsubprocess.run(['open', 'x.png'])\nE"),
                       ("the call in -c", "python3 -c \"import os; os.system('open x.png')\""),
                       ("a call beside a quoted one", quoted.replace("p = Path", "import os; os.system('open x.png'); p = Path")),
                       ("code that does not parse", "python3 - <<'E'\nsubprocess.run(['open', 'x.png']\nE"),
                       ("the real one by its path beside such a function", function + "; /usr/bin/open x.png"),
                       ("open with no function of that name", "reopen() { true; }\nopen x.png")):
        check(g.view_changes(text), "still found: " + name)


test_nothing_is_typed_where_a_question_is_open()
test_w_is_a_filter_only_when_gh_lists_runs()
test_code_that_only_quotes_the_call()
test_no_program_moves_his_view()
test_a_broken_guard_never_stops_a_command()

# His words, from the 22 Dec independent try at this guard (311 inputs) and his own complaint.
for text in ("I want you to open the reviewer", "i need you to show me the reviewer", "why don't you show me the reviewer",
             "if you could show me the reviewer", "stop. show me the reviewer", "not that one, show me the reviewer",
             "it does not load. switch to the reviewer", "go back to the reviewer", "jump over to the reviewer",
             "can i see the reviewer", "bring the reviewer up", "select the reviewer tab", "switch me back to the reviewer"):
    check(g.asked(text, {"reviewer"}), "an ask: " + text)
for text in ("show me the diff for reviewer", "open a new PR in reviewer", "switch the reviewer to opus", "why did it switch to the reviewer",
             "auto switch to the reviewer is annoying", "never open the reviewer", "it keeps switching, you switch me to the reviewer",
             "the reviewer should open it later today", "tell the reviewer it's fine"):
    check(not g.asked(text, {"reviewer"}), "no ask: " + text)
print(f"\n{len(FAILS)} failures")
sys.exit(1 if FAILS else 0)
