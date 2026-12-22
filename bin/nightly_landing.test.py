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
import nightly_landing as nl  # noqa: E402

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
TEST = """import json, subprocess, sys
from pathlib import Path
def run(**tool_input):
    return subprocess.run([sys.executable, str(Path(__file__).with_name("wipe-guard.py"))], input=json.dumps({"tool_input": tool_input}), text=True, capture_output=True).returncode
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


def landings(tmp):
    origin, root, state, projects = tmp / "origin.git", tmp / "config", tmp / "state", tmp / "projects"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    settings = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "$HOME/.agents/hooks/wipe-guard.py"}]}]}}
    write(root, {"settings.json": json.dumps(settings), "hooks/wipe-guard.py": GUARD, "hooks/wipe-guard.test.py": TEST,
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
    for path in ("bin/nightly_landing.py", "bin/config-land-check.py", "bin/config-land-check.test.py", "settings.json", "rules/security.md"):
        said = land("sealed", {path: "{}\n"})
        check(f"{path} is sealed at night", any(path in r and "sealed" in r for r in said), str(said))
        check(f"{path} stays open to an attended session", land("sealed", {path: "{}\n"}, chain=(CLAUDE,)) == [])
    said = land("suite", {"hooks/config-contract.test.py": "a = 1\n"})
    check("a suite line that runs a sealed test is sealed", any("line about a sealed file" in r for r in said), str(said))
    check("another suite line is free", land("suite2", {"hooks/config-contract.test.py": "a = 2\nrun('config-land-check.test.py')\n"}) == [])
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
    check("a guard with no refusal to replay waits", any("no recorded refusal could be replayed" in r for r in said), str(said))
    # the guard's answer moves with a part it imports, though no hook file changed
    said = land("engine", {"README.md": "y\n"})
    check("a change no guard uses is free", said == [], str(said))
    for chain in (None, [("??", "/bin/zsh", "zsh -c x")]):
        said = nl.gate(root, live=root, chain=chain, state=state, projects=projects)[1]
        check("an unreadable or detached start is refused", any("cannot be read" in r for r in said), str(said))
    check("a throwaway repository has no gate", nl.gate(root, live=tmp / "nowhere", chain=None) == ("other repository", []))


def imported_part(tmp):
    """A guard that takes its verdict from bin/: loosening that part is loosening the guard."""
    tree = tmp / "tree"
    write(tree, {"hooks/g.py": "import engine\n", "bin/engine.py": "from deep import x\n", "bin/deep.py": "x = 1\n", "hooks/s.sh": "# old.py\npython3 deep.py\n",
                 "bin/old.py": "x = 1\n"})
    check("parts are followed through imports", nl.closure(tree, "hooks/g.py") == {"hooks/g.py", "bin/engine.py", "bin/deep.py"})
    check("depth 1 is the direct parts", nl.closure(tree, "hooks/g.py", 1) == {"hooks/g.py", "bin/engine.py"})
    check("a shell hook's named script counts, a comment does not", nl.closure(tree, "hooks/s.sh") == {"hooks/s.sh", "bin/deep.py"})


def main():
    origins()
    with tempfile.TemporaryDirectory() as raw:
        landings(Path(raw).resolve())
        imported_part(Path(raw).resolve())
    print("\n".join("FAIL " + f for f in FAILS) or f"nightly_landing: PASS ({COUNT[0]} checks)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
