#!/usr/bin/env python3
"""Both directions for hooks/view-focus-guard.py, driven the way the harness drives it (a payload on stdin), with
stand-in terminals so Simon's window is never read or touched."""
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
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


def stamp(age):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - age))


def typed(text, age=5):
    return {"type": "user", "timestamp": stamp(age), "origin": {"kind": "human"}, "message": {"role": "user", "content": text}}


def test_which_window_he_sees_is_no_longer_refused():
    # 30 Dec 2026: the reason stands in rules/communication.md; only typing into an open question is stopped here.
    for command in ("herdr-app do space.select '{}'", "herdr-app do agent.focus --terminal t1", "open a.pdf", "gh pr view 12 --web",
                    "python3 ~/.agents/bin/claude_login.py open --show", "osascript -e 'tell application \"Safari\" to activate'"):
        check(g.typed_calls(command) == [], "passes: " + command)


def test_ending_the_app_stays_refused():
    # Other sessions work in it, whatever window he looks at.
    def answer(command):
        p = subprocess.run([sys.executable, str(GUARD)], capture_output=True, text=True, input=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/"}), env={**os.environ, "AGENT_ORCHESTRATOR_LOG": f"{_KEPT.name}/events.jsonl"})
        return p.stdout
    for command in ("herdr-app do app.quit", "herdr-app do app.restart", "herdr-app do app.reset", "herdr-app do window.close",
                    "cd /tmp && herdr-app do '{\"command\": \"app.quit\"}'", "bash -c 'herdr-app do app.quit'", "ssh mac herdr-app do app.quit",
                    "hc exec --on mac -- herdr-app do app.restart", "HERDR_APP_HOME=~/.config/herdr-app herdr-app do app.quit",
                    "python3 -c \"import subprocess; subprocess.run(['herdr-app', 'do', 'app.quit'])\""):
        check(g.ENDS_WORK in answer(command), "ending it refused: " + command)
    for command in ("HERDR_APP_HOME=/tmp/throwaway herdr-app do app.quit", "export HERDR_APP_HOME=/tmp/throwaway && herdr-app do app.quit",
                    "echo 'herdr-app do app.quit'", "herdr-app do space.close '{\"id\":\"x\"}'"):
        check(not answer(command), "passes: " + command)


def test_no_program_moves_his_view():
    # No program of this config moves the view (claude_login.py does with --show alone: bin/claude_login.test.py).
    calls = re.compile(r"""['"](?:(?:space|tab)\.(?:select|next|prev)|agent\.(?:focus|select|next|prev)|pane\.(?:focus|go|zoom))['"]""")
    hits = [f"{p.name}: {m.group(0)}" for folder in ("bin", "hooks") for p in sorted((ROOT / folder).iterdir())
            if p.suffix in (".py", ".sh", "") and p.is_file() and ".test." not in p.name and p.name != "claude_login.py"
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
        # The hand-over keeps its own notes in `handed`; on a busy machine they are there before this line reads (the shared Mac mini, 31 Dec 2026).
        kept = [r["text"] for f in Path(_KEPT.name).rglob("*.json") if handed not in f.parents for r in json.loads(f.read_text())]
        check(g.OPEN_THERE in told and "is kept" in told and "goes out by itself" in told and kept == ["the brief is wrong"], f"a refused message is kept: {told} {kept}")
        check("is kept" not in said("hc keys t1 2"), "a key press is not kept")
        check(g.closed_to_keys("t4") is False, "open terminal reads as open")
        rows = [json.loads(line) for line in Path(d, "events.jsonl").read_text().splitlines()]
        check({(r["t"], r["refused"]) for r in rows} == {("typed-call", True), ("typed-call", False)}, "each judged call is counted")
        with herdr_fake.Herdr(terminals=[agent("t4", "idle")], refuse={"t4": ("failed", "no answer")}):
            check(g.OPEN_THERE in said("hc keys t4 enter"), "typing refused: the state can't be read")


test_which_window_he_sees_is_no_longer_refused()
test_ending_the_app_stays_refused()
test_nothing_is_typed_where_a_question_is_open()
test_no_program_moves_his_view()
test_a_broken_guard_never_stops_a_command()
print(f"\n{len(FAILS)} failures")
sys.exit(1 if FAILS else 0)
