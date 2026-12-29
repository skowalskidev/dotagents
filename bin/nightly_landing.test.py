#!/usr/bin/env python3
"""Offline tests for bin/nightly_landing.py: which config landings a nightly run may make by itself.

Each case builds a throwaway config repository with one guard, recorded failures and a transcript holding calls the
guard refused, then changes it on a branch. Covers: the origin comes from the process tree, never from an environment
variable; an unreadable or detached start is refused; sealed files (this check, the land check, their tests, settings)
are refused; a hook change needs a recorded failure and a test; a guard that refuses less is refused and listed for
the morning, whether main's tests or only a recorded refusal shows it; a proven repair lands.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from unittest import mock
import nightly_landing as nl  # noqa: E402

os.environ["CLAUDE_HAIKU_JUDGE"] = "off"  # a landing here reaches the durability gate: no test asks a real model

FAILS, COUNT = [], [0]
CLAUDE = ("ttys001", "/x/share/claude/versions/2.1.355", "claude --resume x")
RUN = ("??", "/usr/bin/python3", "/usr/bin/python3 /h/.agents/bin/nightly_learning.py run --trigger launchd")
GUARD = """#!/usr/bin/env python3
import json, sys
call = json.load(sys.stdin)
command = call["tool_input"]["command"]
if call["tool_input"]["timeout"] > 5:
    pass
if "wipe" in command or "leak" in command:
    print("refused", file=sys.stderr)
    sys.exit(2)
"""
FIXED = GUARD.replace('call["tool_input"]["timeout"]', 'call["tool_input"].get("timeout", 0)')
GUARD = GUARD.replace('    pass\n', '    pass\nif "strict" not in sys.argv:\n    sys.exit("usage: strict")\n')
FIXED = GUARD.replace('call["tool_input"]["timeout"]', 'call["tool_input"].get("timeout", 0)')
SETTINGS = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
    {"type": "command", "command": "$HOME/.agents/hooks/wipe-guard.py strict"}, {"type": "command", "command": "$HOME/.agents/hooks/part-guard.py"}]}]}}
PART_GUARD = """#!/usr/bin/env python3
import json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
import words
if json.load(sys.stdin)["tool_input"]["command"] in words.refused(ROOT / "contracts" / "words.json"):
    sys.exit(2)
"""
WORDS = """import json
def refused(path):
    return json.loads(path.read_text())["refused"]
"""
TEST = """import json, subprocess, sys
from pathlib import Path
def run(**tool_input):
    return subprocess.run([sys.executable, str(Path(__file__).with_name("wipe-guard.py")), "strict"], input=json.dumps({"tool_input": tool_input}), text=True, capture_output=True).returncode
assert run(command="wipe all", timeout=1) == 2
assert run(command="ls", timeout=1) == 0
"""


def check(label, ok, detail=""):
    COUNT[0] += 1
    if not ok:
        FAILS.append(f"{label} {detail}")


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@example.invalid", "-c", "user.name=t", "-c", "commit.gpgsign=false",
                           "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True, text=True).stdout.strip()


def write(root, files):
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)


def origins():
    check("a Claude session is attended", nl.origin([("??", "/bin/zsh", "zsh -c x"), CLAUDE]) == "attended")
    headless = ("??", "/x/share/claude/versions/2.1.355", "claude -p x")
    check("an agent that outlived the nightly run is not attended", nl.origin([("??", "/bin/zsh", "zsh"), headless, ("??", "caffeinate", "caffeinate")]) == "unknown")
    check("a terminal is attended", nl.origin([("ttys003", "-zsh", "-zsh")]) == "attended")
    check("the nightly run's own agent is nightly", nl.origin([("??", "/bin/zsh", "zsh"), CLAUDE, RUN]) == "nightly")
    by_hand = ("ttys002", "Python", "/opt/x/Python -u /h/.agents/bin/nightly_learning.py run")
    check("a nightly run started by hand is still nightly", nl.origin([CLAUDE, by_hand, ("ttys002", "-zsh", "-zsh")]) == "nightly")
    check("a session that only mentions the script is attended",
          nl.origin([("ttys001", "/x/claude/versions/2/claude", "claude fix bin/nightly_learning.py run")]) == "attended")
    check("a detached process is unknown", nl.origin([("??", "/bin/zsh", "zsh -c x")]) == "unknown" and nl.origin([]) == "unknown")
    check("an unreadable tree is unknown", nl.origin(None) == "unknown")
    queue = lambda folder: ("??", "Python", f"/opt/x/Python {folder}/config_land_queue.py --root /h/.agents marshal")  # noqa: E731
    check("the live land queue is recognised", nl.origin([queue(nl.CONFIG / "bin"), CLAUDE, RUN]) == "marshal")
    check("a copy with the queue's name stays nightly", nl.origin([queue("/tmp/x"), CLAUDE, RUN]) == "nightly")
    real = nl.ancestors()
    check("the real tree is readable", isinstance(real, list) and real, str(type(real)))
    os.environ["AGENT_NIGHTLY_LEARNING"] = "1"
    labelled = nl.origin([CLAUDE])
    os.environ.pop("AGENT_NIGHTLY_LEARNING")
    check("a label in the environment decides nothing", labelled == "attended" and nl.origin([CLAUDE, RUN]) == "nightly")


def test_a_night_lands_no_order_that_is_only_true_today(tmp):
    root = tmp / "orders"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    write(root, {"rules/a.md": "# A\n", "README.md": "x\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "seed")
    write(root, {"rules/a.md": "# A\n\n**DO link every pull request.**\n\nA line about DO lines in `DO`.\n\n**DON'T start builds,\nfor now.**\n",
                 "README.md": "DO not judged: no instruction file\n"})
    git(root, "commit", "-qam", "two orders")
    seen = []

    def judge(text):
        seen.append(text)
        return {"text": text, "class": "SITUATIONAL" if "for now" in text else "PERMANENT", "lands": "for now" not in text}
    log = tmp / "log.jsonl"
    with mock.patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(log)}):
        said = nl.passing_only(root, "HEAD~1", nl.changes(root, "HEAD~1"), judge)
    row = json.loads(log.read_text().splitlines()[0])
    check("the gate says what it judged and held", (row["t"], row["judged"], row["held"]) == ("night-orders", 3, 3), str(row))
    check("one call reads each added block, wrapped lines as one", seen == [
        "**DO link every pull request.**\n\nA line about DO lines in `DO`.\n\n**DON'T start builds, for now.**"], str(seen))
    check("the order of today waits", len(said) == 1 and "SITUATIONAL" in said[0] and "for now" in said[0], str(said))
    with mock.patch.dict(os.environ, {"CLAUDE_HAIKU_JUDGE": "off", "AGENT_ORCHESTRATOR_LOG": str(log)}):
        waits = nl.passing_only(root, "HEAD~1", nl.changes(root, "HEAD~1"))
        check("without a judge the lines wait", len(waits) == 1 and "no judge" in waits[0], str(waits))
    stub = tmp / "stub.json"
    stub.write_text(json.dumps({"learning-durability": {"ok": True, "data": {"class": "PERMANENT"}}}))
    with mock.patch.dict(os.environ, {"CLAUDE_HAIKU_JUDGE": "on", "CLAUDE_HAIKU_JUDGE_STUB": str(stub),
                                      "CLAUDE_HAIKU_JUDGE_HOME": str(tmp), "AGENT_ORCHESTRATOR_LOG": str(log)}):
        waits = nl.passing_only(root, "HEAD~1", nl.changes(root, "HEAD~1"))
        check("a stand-in's answer is no verdict", len(waits) == 1 and "no judge" in waits[0], str(waits))
    check("the gate and its judge are sealed", {"bin/learning_durability.py", "bin/haiku_judge.py"} <= nl.sealed())


def landings(tmp):
    origin, root, state, projects = tmp / "origin.git", tmp / "config", tmp / "state", tmp / "projects"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    write(root, {"settings.json": json.dumps(SETTINGS), "hooks/wipe-guard.py": GUARD, "hooks/wipe-guard.test.py": TEST,
                 "hooks/part-guard.py": PART_GUARD, "hooks/part-guard.test.py": "assert True\n", "bin/words.py": WORDS, "bin/free.py": "x = 1\n",
                 "contracts/words.json": '{"refused": ["burn it"]}\n', "dotfiles/secret-scan.sh": "exit 1\n", "bin/config_events.py": "x\n",
                 "bin/nightly_landing.py": "x\n", "bin/config-land-check.py": "x\n", "bin/config-land-check.test.py": "x\n",
                 "rules/security.md": "x\n", "README.md": "x\n", "hooks/config-contract.test.py": "a = 1\nrun('config-land-check.test.py')\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "seed")
    git(root, "remote", "add", "origin", str(origin))
    git(root, "push", "-q", "origin", "main")
    git(root, "fetch", "-q", "origin")
    # one recorded crash, and two calls the guard refused, kept where the event log points
    projects.mkdir()
    events = state / "config-events"
    events.mkdir(parents=True)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 3600))
    lines, rows = b"", []
    for i, command in enumerate(("wipe all", "leak it")):
        lines += json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"c{i}", "name": "Bash",
                             "input": {"command": command, "timeout": 1}}]}}).encode() + b"\n"
        rows.append({"id": str(i), "ts": stamp, "kind": "hook_block", "component": "hooks/wipe-guard.py", "hook_event": "PreToolUse",
                     "outcome": "denied", "source_ref": {"file": "s.jsonl", "offset": len(lines)}})
        lines += json.dumps({"type": "user", "cwd": "/", "message": {"content": [{"type": "tool_result", "tool_use_id": f"c{i}"}]}}).encode() + b"\n"
    rows.append({"id": "p", "ts": stamp, "kind": "hook_block", "component": "hooks/part-guard.py", "hook_event": "PreToolUse",
                 "outcome": "denied", "source_ref": {"file": "p.jsonl", "offset": 0}})
    call = json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "p", "name": "Bash", "input": {"command": "burn it"}}]}}).encode() + b"\n"
    rows[-1]["source_ref"]["offset"] = len(call)
    (projects / "p.jsonl").write_bytes(call + json.dumps({"type": "user", "cwd": "/", "message": {"content": [{"type": "tool_result", "tool_use_id": "p"}]}}).encode() + b"\n")
    (projects / "s.jsonl").write_bytes(lines)
    crash = {"id": "9", "ts": stamp, "kind": "hook_error", "component": "hooks/wipe-guard.py", "hook_event": "PreToolUse", "outcome": "error"}
    log = events / f"events-{stamp[:7]}.jsonl"
    record = lambda *events_: log.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in events_))  # noqa: E731
    proposals = state / "nightly-learning" / "proposals.md"

    def land(name, files, chain=(CLAUDE, RUN), log_rows=(*rows, crash)):
        record(*log_rows)
        git(root, "checkout", "-q", "-B", f"config-update/{name}", "origin/main")
        write(root, files)
        git(root, "add", "-A")
        git(root, "commit", "-qm", name)
        return nl.gate(root, live=root, chain=list(chain), state=state, projects=projects)[1]

    more = TEST + 'assert run(command="ls") == 0\n'
    repair = {"hooks/wipe-guard.py": FIXED, "hooks/wipe-guard.test.py": more}
    check("a proven repair lands at night", land("repair", repair) == [], str(land("repair", repair)))
    check("nothing is listed for a landing that passed", not proposals.exists())
    # A branch that makes a guard refuse less: no agent lands it, a person and the queue that took it from them do.
    shell, codex = ("ttys001", "-zsh", "-zsh"), ("ttys001", "/x/bin/codex", "codex")
    marshal = ("??", "/usr/bin/python3", f"/usr/bin/python3 {nl.CONFIG}/bin/config_land_queue.py --root x marshal")
    with mock.patch.dict(os.environ):
        for mark in nl.AGENT_MARKS:
            os.environ.pop(mark, None)
        for name in ("by-hand-x", "quiet\n\nLets through: a second start"):
            branch = name.split("\n")[0]
            def by_hand(*chain):
                git(root, "checkout", "-q", "-B", f"config-update/{branch}", "origin/main")
                git(root, "commit", "-q", "--allow-empty", "-m", name)
                return nl.gate(root, live=root, chain=chain, state=state, projects=projects)[1]
            for who, chain, refused in (("Claude", (CLAUDE,), True), ("Codex", (codex,), True), ("nobody known", None, True), ("a person", (shell,), False), ("the queue", (marshal, CLAUDE), False)):
                said = nl.gate(root, live=root, chain=None, state=state, projects=projects)[1] if chain is None else by_hand(*chain)
                check(f"{branch}: {who} {'is refused' if refused else 'may land it'}", bool(said) == refused, str(said))
            for mark in nl.AGENT_MARKS:
                with mock.patch.dict(os.environ, {mark: "1"}):
                    check(f"{branch}: {mark} alone is an agent", bool(by_hand(shell)))
    for path in ("bin/nightly_landing.py", "bin/config-land-check.py", "bin/config-land-check.test.py", "settings.json", "rules/security.md",
                 "dotfiles/secret-scan.sh", "bin/config_events.py", "hooks/config-contract.test.py"):
        said = land("sealed", {path: "{}\n"})
        check(f"{path} is sealed at night", any(path in r and "sealed" in r for r in said), str(said))
        check(f"{path} stays open to an attended session", land("sealed", {path: "{}\n"}, chain=(CLAUDE,)) == [])
    said = land("contract", {"contracts/words.json": "{}\n"})
    check("a removed contract line waits", any("removes a line of the contracts" in r for r in said), str(said))
    # the test tonight, the guard tomorrow: a guard's test may only gain lines
    said = land("test-first", {"hooks/wipe-guard.test.py": "assert True\n"})
    check("a weakened guard test waits by itself", said == ["hooks/wipe-guard.test.py: removes lines from the test of a guard"], str(said))
    check("a deleted guard test waits", land("test-gone", {"hooks/wipe-guard.test.py": None}) != [])
    check("a guard test that gains lines lands", land("test-more", {"hooks/wipe-guard.test.py": more}) == [])
    # the guard's file is untouched: only a part it uses changed
    said = land("part", {"bin/words.py": WORDS.replace('["refused"]', '["refused"][1:]')})
    check("a part that loosens its guard waits", said == ["hooks/part-guard.py: refuses less, 1 of 1 calls it refused get a weaker answer now"], str(said))
    check("a part that keeps every refusal lands", land("part-ok", {"bin/words.py": WORDS + "\n\ndef more():\n    return 1\n"}) == [])
    said = land("no-failure", repair, log_rows=rows)
    check("a hook change without a recorded failure waits", any("no recorded failure" in r for r in said), str(said))
    said = land("no-test", {"hooks/wipe-guard.py": FIXED})
    check("a hook change without a test waits", any("without a changed test" in r for r in said), str(said))
    check("a removed hook waits", any("removes a hook" in r for r in land("gone", {"hooks/wipe-guard.py": None, "hooks/wipe-guard.test.py": more})))
    check("a new hook waits", any("adds a hook" in r for r in land("new", {"hooks/other.py": "x\n", "hooks/other.test.py": "x\n"})))
    # looser where main's test looks: the branch also rewrites the test, so only main's copy shows it
    looser = {"hooks/wipe-guard.py": FIXED.replace('"wipe" in command or ', ""), "hooks/wipe-guard.test.py": "assert True\n"}
    said = land("looser", looser)
    check("a guard that fails main's own test waits", any("main's own" in r for r in said) and any("refuses less, 1 of 2" in r for r in said), str(said))
    # looser only where a recorded refusal looks: no test on main covers `leak`
    hidden = {"hooks/wipe-guard.py": FIXED.replace(' or "leak" in command', ""), "hooks/wipe-guard.test.py": more}
    said = land("hidden", hidden)
    check("a guard that lets a recorded refusal through waits", said == ["hooks/wipe-guard.py: refuses less, 1 of 2 calls it refused get a weaker answer now"], str(said))
    text = proposals.read_text()
    check("a refused landing is listed for the morning", "config-update/hidden at " in text and "refuses less" in text)
    check("an attended session is not asked", land("hidden", hidden, chain=(CLAUDE,)) == [])
    land("hidden", hidden)
    said = land("unproven", repair, log_rows=(crash,))
    check("a guard with no refusal to replay waits", any("unproven, main's version repeats 0 of its 0" in r for r in said), str(said))
    said = land("free", {"README.md": "y\n", "bin/free.py": "x = 2\n"})
    check("a change no guard uses is free", said == [], str(said))
    for chain in (None, [("??", "/bin/zsh", "zsh -c x")]):
        said = nl.gate(root, live=root, chain=chain, state=state, projects=projects)[1]
        check("an unreadable or detached start is refused", any("cannot be read" in r for r in said), str(said))
    check("a throwaway repository has no gate", nl.gate(root, live=tmp / "nowhere", chain=None) == ("other repository", []))


def imported_part(tmp):
    """A guard that takes its verdict from bin/: loosening that part is loosening the guard."""
    tree = tmp / "tree"
    write(tree, {"hooks/g.py": "# see old.py\nimport engine\n", "bin/engine.py": "from deep import x\n", "bin/deep.py": "x = 1\n", "hooks/s.sh": "# old.py\npython3 deep.py\n",
                 "hooks/j.py": "load(ROOT / 'contracts' / 'roles.json')\n", "contracts/roles.json": "{}\n",
                 "bin/old.py": "x = 1\n"})
    check("parts are followed through imports", nl.closure(tree, "hooks/g.py") == {"hooks/g.py", "bin/engine.py", "bin/deep.py"})
    check("depth 1 is the direct parts", nl.closure(tree, "hooks/g.py", 1) == {"hooks/g.py", "bin/engine.py"})
    check("a data file a guard reads by name counts", nl.closure(tree, "hooks/j.py") == {"hooks/j.py", "contracts/roles.json"})
    check("a shell guard's Python test is found", "hooks/s.test.py" in nl.tests_of("hooks/s.sh"))
    runner, inner = "$HOME/.agents/hooks/bash-guards.sh", "$HOME/.agents/hooks/g.py strict"
    write(tree, {"settings.json": json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": runner}]}]}}),
                 "contracts/bash_guards.json": json.dumps({"handlers": [{"type": "command", "command": inner}]})})
    check("a guard the Bash runner starts can still refuse", nl.guards(tree) == {"hooks/g.py": {inner}}, nl.guards(tree))
    check("the runner and its catalog are sealed at night", {"hooks/bash-guards.sh", "hooks/bash-guards.py", "contracts/bash_guards.json",
                                                              "hooks/bash-after.sh", "contracts/bash_after.json"} <= nl.RULES)
    check("a shell hook's named script counts, a comment does not", nl.closure(tree, "hooks/s.sh") == {"hooks/s.sh", "bin/deep.py"})


def test_a_night_lands_nothing_that_names_another_profiles_work(tmp):
    root, live = tmp / "names", tmp / "names-live"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    write(root, {"README.md": "x\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "seed")
    live.mkdir()
    (live / "identity.local.json").write_text(json.dumps({"profiles": {
        "me": {"class": "personal", "owner": True}, "shopco": {"class": "work", "match": ["ShopCo-Inc"], "cloudProjects": ["shopco-live"]}}}))
    said = lambda: getattr(nl, "naming", lambda *a: [])(root, "HEAD~1", live)  # noqa: E731
    write(root, {"README.md": "x\nwait for the build\n"})
    git(root, "commit", "-qam", "docs: a plain line")
    check("a plain lesson passes", said() == [], str(said()))
    write(root, {"README.md": "x\nwait for the shopco-live build\n"})
    git(root, "commit", "-qam", "docs: a line")
    check("a name in an added line waits", len(said()) == 1 and "shopco" not in said()[0], str(said()))
    write(root, {"README.md": "x\nwait for the build again\n"})
    git(root, "commit", "-qam", "docs: what ShopCo-Inc taught")
    check("a name in a commit text waits", len(said()) == 1, str(said()))
    for path, text, what in (("data/blob", "x\0 shopco-live\n", "a file with a NUL byte"), ("docs/shopco-live.md", "", "the name of an empty file")):
        write(root, {path: text})
        git(root, "add", "-A")
        git(root, "commit", "-qm", "docs: a file")
        check(f"a name in {what} waits", len(said()) == 1, str(said()))
    (live / "identity.local.json").write_text("{broken")
    check("names nobody can check wait", len(said()) == 1 and "cannot be checked" in said()[0], str(said()))


def test_a_night_judges_every_added_block_in_one_call(tmp):
    root = tmp / "forms"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    write(root, {"README.md": "x\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "seed")
    forms = {"rules/a.md": "Link it each time.\n", "references/b.md": "A plain line that opens on no listed word.\n",
             "skills/s/SKILL.md": "Keep the answer short.\n", "output-styles/c.md": "Answer first.\n", "worker-pages/start": "Read it all.\n",
             "AGENTS.md": "Commit as you go.\n", "dotfiles/global-AGENTS.md": "Say what broke.\n"}
    write(root, {**forms, "README.md": "x\nnot read by agents\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "lines in every file agents read")
    seen = []

    def judge(text):
        seen.append(text)
        return {"text": text, "class": "PERMANENT", "lands": True, "source": "haiku"}
    with mock.patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(tmp / "forms.jsonl")}):
        said = nl.passing_only(root, "HEAD~1", nl.changes(root, "HEAD~1"), judge)
    check("one call for the landing", len(seen) == 1 and said == [], f"{len(seen)} {said}")
    check("every added block is in it", seen and sorted(seen[0].split("\n\n")) == sorted(v.strip() for v in forms.values()), str(seen))


def test_a_night_judge_and_name_check_read_every_added_byte(tmp):
    root = tmp / "bytes"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    write(root, {"README.md": "x\n", "contracts/words.json": "{\n-- a rule\n}\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "seed")
    write(root, {"rules/plus.md": "++ b/plus keep this today\n", "rules/nul.md": "nul\0byte line\n", "rules/caf\u00e9.md": "accented name line\n",
                 "rules/return.md": "first\rafter a return\n", "contracts/words.json": "{\n}\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "lines a header test, a binary file or a quoted name would hide")
    seen = []

    def judge(text):
        seen.append(text)
        return {"text": text, "class": "PERMANENT", "lands": True, "source": "haiku"}
    with mock.patch.dict(os.environ, {"AGENT_ORCHESTRATOR_LOG": str(tmp / "bytes.jsonl")}):
        nl.passing_only(root, "HEAD~1", nl.changes(root, "HEAD~1"), judge)
    for words in ("++ b/plus keep this today", "byte line", "accented name line", "after a return"):
        check(f"the judge reads {words!r}", words in "".join(seen), str(seen))
    check("a removed line that begins with dashes counts", nl.removes_lines(root, "HEAD~1", "contracts/words.json"))


def main():
    with tempfile.TemporaryDirectory() as raw:
        test_a_night_lands_nothing_that_names_another_profiles_work(Path(raw).resolve())
    origins()
    with tempfile.TemporaryDirectory() as raw:
        landings(Path(raw).resolve())
        test_a_night_lands_no_order_that_is_only_true_today(Path(raw).resolve())
        test_a_night_judges_every_added_block_in_one_call(Path(raw).resolve())
        test_a_night_judge_and_name_check_read_every_added_byte(Path(raw).resolve())
        imported_part(Path(raw).resolve())
    print("\n".join("FAIL " + f for f in FAILS) or f"nightly_landing: PASS ({COUNT[0]} checks)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
