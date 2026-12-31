#!/usr/bin/env python3
"""Decide whether a config landing may go ahead, given how the run that asks for it was started.

  nightly_landing.py check --root <worktree>     print the origin and every refusal; exit 1 when refused

WHY: the nightly run may land a proven hook repair (Simon, 22 Dec 2026), under three conditions that were only
sentences in its prompt. This is the code that holds them. bin/config_land_queue.py asks it at enqueue and
bin/config-land-check.py asks it for a landing that skips the queue.

ORIGIN is read from the process tree, never from an environment variable or a file the run could write:
  nightly    a python process running nightly_learning.py is an ancestor, however that run was started
  marshal    the live land queue's own process is the nearest one; its entries passed this check when they were queued
  attended   an ancestor has a terminal
  unknown    the tree cannot be read or ends without any of these, such as an agent that outlived the run that
             started it: refused, never assumed

A branch that makes a guard refuse less (its name says by-hand, or a commit says what it `Lets through:`) is refused from any agent:
the human says yes in dotfiles/set-up-once.py, and the queue then lands it.

A NIGHTLY landing also waits when its added lines or commit texts name another profile's work (bin/boundaries.py names_other).

A NIGHTLY landing is refused when any of these holds, and each refusal is appended to proposals.md for the morning:
  1. it changes a sealed file: the landing path (this check, the land queue, the land check and every config file they
     use directly), the nightly run, the approval engines, all their tests, the contract suite, settings, git hooks,
     or the security, spend, connector and self-repair rules; or it removes a line from contracts/;
  2. it adds or deletes a hook, or changes one with no recorded failure (config health or the event log), or
     brings no changed test; or it removes a line from the test of a guard or of a part a guard uses directly;
  3. a guard would refuse less: a test that main holds for it does not pass on the new code, or a call it really
     refused in the last 60 days, replayed on both versions, gets a weaker answer now. A changed guard in hooks/ is
     unproven, and waits, when it has no recorded refusal or main's version repeats fewer than half of them here;
  4. lines added to what agents read (rules, references, skills, output styles, worker pages, CLAUDE.md, KPIS.md and both
     AGENTS.md files) that bin/learning_durability.py does not class as PERMANENT, or that no judge gave a verdict on.
LIMITS: 3 covers what main's tests and the recorded refusals cover, and no more. A guard in bin/ with no recorded
refusal rests on main's tests alone. Same-user files are no proof: a queue entry written by hand is not detected.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)  # the account's own home: $HOME is a label a run can set
CONFIG = HOME / ".agents"
APPROVALS = ("nightly_learning", "decision_ledger", "guarded_rollback", "data_broker", "pr-landing-gate", "learning_durability", "haiku_judge")
LANDING = ("bin/nightly_landing.py", "bin/config_land_queue.py", "bin/config-land-check.py")
RULES = {"settings.json", "contracts/bash_guards.json", "hooks/bash-guards.sh", "hooks/bash-guards.py", "hooks/config-contract.test.py",
         "contracts/bash_after.json", "hooks/bash-after.sh",
         "rules/security.md", "rules/spend-approval.md", "rules/connectors.md", "rules/self-healing-config.md"}
PARTS = ("bin", "hooks", "contracts", "dotfiles")
NIGHTLY = re.compile(r"^\S*[Pp]ython\S*(\s+-\S+)*\s+\S*nightly_learning\.py(\s|$)")
MARSHAL = re.compile(r"^\S*[Pp]ython\S*(\s+-\S+)*\s+(\S*config_land_queue\.py)\s(.*\s)?marshal(\s|$)")
AGENT = re.compile(r"(^|/)(claude|codex)([.-][\w.-]*|/versions/[^/]+)?$")
AGENT_MARKS = ("CLAUDECODE", "AGENT_DELEGATED_WORKER", "CODEX_THREAD_ID", "CODEX_SANDBOX")
LOOSENS = re.compile(r"^Lets through: ", re.M)  # the line a commit carries when it makes a guard refuse less
# The files an agent reads as its instructions.
INSTRUCTION = re.compile(r"CLAUDE\.md|KPIS\.md|AGENTS\.md|dotfiles/global-AGENTS\.md|(?:rules|references|skills)/.+\.md|(?:output-styles|worker-pages)/.+")
NO_VERDICT, JUDGE_S = ("cues", "stub"), 90  # read off the words alone, or a stand-in's answer, is no verdict; one long text takes a while
REPLAY_DAYS, REPLAY_MAX, RUN_S, TEST_S = 60, 40, 20, 300
FAILURE_DAYS = 30


def ancestors(pid: int | None = None) -> list | None:
    """[(terminal, executable, command line)] from the parent up to pid 1; None when any step cannot be read. The
    command lines are matched here and never printed."""
    out, pid = [], pid or os.getppid()
    for _ in range(64):
        if pid <= 1:
            return out
        try:
            rows = [subprocess.run(["/bin/ps", "-ww", "-o", field, "-p", str(pid)], capture_output=True, text=True, timeout=5)
                    for field in ("ppid=", "tty=", "comm=", "args=")]
        except (OSError, subprocess.SubprocessError):
            return None
        if any(r.returncode or not r.stdout.strip() for r in rows):
            return None
        parent, tty, comm, args = (r.stdout.strip() for r in rows)
        out.append((tty, comm, args))
        pid = int(parent)
    return None


def origin(chain="read") -> str:
    chain = ancestors() if chain == "read" else chain
    if chain is None:
        return "unknown"
    for _, _, args in chain:
        queue = MARSHAL.search(args)
        if queue and Path(queue[2]).resolve() == (CONFIG / "bin" / "config_land_queue.py").resolve():
            return "marshal"  # only the live script: a copy with its name is a label
        if NIGHTLY.search(args):
            return "nightly"
    return "attended" if any(tty.strip("?-") for tty, _, _ in chain) else "unknown"


def agent_here(chain="read") -> bool:
    """True when Claude Code or Codex started this process, or nobody can tell. LIMIT: a shell window that an agent opens and types into
    looks like a person's, and so does a tmux server. The rules forbid that; no code here sees it."""
    chain = ancestors() if chain == "read" else chain
    return chain is None or any(os.environ.get(k) for k in AGENT_MARKS) or any(AGENT.search(comm) for _, comm, _ in chain)


def person_here() -> bool:
    """The one guard before a step that only the human takes: a terminal, and no agent started this. Same LIMIT as agent_here()."""
    return sys.stdin.isatty() and not agent_here()


def loosens(root) -> bool:
    """A branch that makes a guard refuse less, by its name or by a commit's own line."""
    return git(root, "rev-parse", "--abbrev-ref", "HEAD").startswith("config-update/by-hand-") or bool(
        LOOSENS.search(git(root, "log", "--format=%B", "refs/remotes/origin/main..HEAD")))


def git(root, *args) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if r.returncode:
        raise ValueError(f"git {args[0]} failed: {r.stderr.strip()[:200]}")
    return r.stdout


def changes(root, base) -> dict:
    """{path: status letter} between the merge base with main and HEAD; a rename counts as a delete and an add."""
    got = git(root, "diff", "--no-renames", "--name-status", "-z", f"{base}...HEAD").split("\0")  # -z: each name as it is
    return dict(zip(got[1::2], got[::2]))


def hunks(root, base, *paths) -> list:
    """The body lines of each hunk of `base...HEAD`, signs kept. A header is told by its place, never by how a line begins, a
    file git would call binary is read too, and only a newline ends a line."""
    r = subprocess.run(["git", "--literal-pathspecs", "-C", str(root), "diff", "--text", "--submodule=short", "--no-ext-diff", "--no-textconv", "--no-color",
                        "-U0", "--no-renames", f"{base}...HEAD", "--", *paths], capture_output=True)
    if r.returncode:
        raise ValueError(f"git diff failed: {r.stderr.decode(errors='replace').strip()[:200]}")
    out, inside = [], False
    for line in r.stdout.decode("utf-8", "replace").split("\n"):
        if line.startswith("@@"):
            out.append([])
            inside = True
        elif line.startswith("diff --git "):
            inside = False
        elif inside and line.startswith(("+", "-")):
            out[-1].append(line)
    return out


def is_test(path: str) -> bool:
    return ".test." in path


def failed_parts(state: Path) -> str:
    """The names of every part with a recorded failure, one per line."""
    sys.path.insert(0, str(HERE))
    import config_events
    try:
        health = json.loads((state / "config-health.json").read_text())
    except (OSError, ValueError):
        health = {}
    names = set(health.get("parts") or {}) | set(health.get("closed") or {})
    names |= {str(e.get("component")) for e in config_events.query("hook_error", time.time() - FAILURE_DAYS * 86400, state / "config-events")
              if e.get("outcome") in ("error", "timed_out")}
    return "\n".join(names)


def guards(tree: Path) -> dict:
    """{script: its PreToolUse command lines} for the scripts settings.json runs where a hook can refuse."""
    sys.path.insert(0, str(HERE))
    import config_events
    raw, out = json.loads((tree / "settings.json").read_text()).get("hooks") or {}, {}
    hooks = config_events.expand(raw, tree)
    for event in ("PreToolUse", "PermissionRequest", "Stop"):
        for command in (h.get("command") or "" for group in hooks.get(event) or [] for h in group.get("hooks") or []):
            found = re.search(r"\b(?:hooks|bin)/[\w.-]+", command)
            if found:
                out.setdefault(found[0], set()).update({command} if event == "PreToolUse" else ())
    return out


def names(tree: Path) -> dict:
    """{file name: its paths} for every config part that is no test."""
    out = {}
    for path in (p for folder in PARTS for p in (tree / folder).rglob("*") if p.is_file() and not is_test(p.name)):
        out.setdefault(path.name, []).append(path.relative_to(tree).as_posix())
    return out


def closure(tree: Path, script: str, depth: int = 64, index: dict | None = None) -> set:
    """The script and every config file it imports, loads or reads by name, down to `depth` steps."""
    index, seen, todo = index or names(tree), set(), [(script, 0)]
    while todo:
        path, step = todo.pop(0)
        if path in seen or step > depth or not (tree / path).is_file():
            continue
        seen.add(path)
        text = (tree / path).read_text(errors="replace")
        if path.endswith(".py"):  # a name in a comment or a sentence is no use of the file
            used = {n + ".py" for n in re.findall(r"^\s*(?:import|from)\s+(\w+)", text, re.M)}
            used |= set(re.findall(r"""["'](?:[\w./-]*/)?([\w-]+\.\w+)["']""", text))
        else:
            used = {m.rsplit("/", 1)[-1] for m in re.findall(r"^[^#\n]*?([\w./-]*[\w-]+\.(?:py|sh|json|mjs|zsh))\b", text, re.M)}
        todo += [(p, step + 1) for name in used for p in index.get(name, ())]
    return seen


def tests_of(path: str) -> set:
    stem = path.rsplit(".", 1)[0]
    return {stem + ".test.py", stem + ".test.sh"}


def sealed(tree: Path = HERE.parent) -> set:
    """Read from the copy of the config this check runs from: the live one, not the branch."""
    index = names(tree)
    code = {f"bin/{name}.py" for name in APPROVALS}.union(LANDING, *(closure(tree, p, 1, index) for p in LANDING))
    return RULES | code | {t for p in code for t in tests_of(p)}


def refused_calls(script: str, state: Path, projects: Path) -> list:
    """Hook payloads of calls this guard refused, newest first, rebuilt from the transcripts the event log points to."""
    sys.path.insert(0, str(HERE))
    import config_events
    out, seen = [], set()
    for e in reversed(config_events.query("hook_block", time.time() - REPLAY_DAYS * 86400, state / "config-events")):
        if e.get("component") != script or e.get("hook_event") != "PreToolUse" or len(out) >= REPLAY_MAX:
            continue
        ref = e.get("source_ref") or {}
        try:
            with (projects / ref["file"]).open("rb") as fh:
                fh.seek(ref["offset"])
                row = json.loads(fh.readline())
                call_id = next(b["tool_use_id"] for b in row["message"]["content"] if b.get("type") == "tool_result")
                start = max(0, ref["offset"] - (4 << 20))
                fh.seek(start)
                before = fh.read(ref["offset"] - start).splitlines()
            call = next(b for line in reversed(before) if call_id.encode() in line and b'"tool_use"' in line
                        for b in json.loads(line)["message"]["content"] if b.get("id") == call_id)
        except (OSError, ValueError, KeyError, TypeError, StopIteration):
            continue
        key = json.dumps([call["name"], call["input"]], sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(dict(hook_event_name="PreToolUse", tool_name=call["name"], tool_input=call["input"], tool_use_id=call_id,
                            session_id=e.get("session_id") or "replay", cwd=row.get("cwd") or "/", permission_mode="auto"))
    return out


def answer(home: Path, commands: set, payload: dict, role: str = "") -> int:
    """2 refused, 1 asks, 0 lets the call through: the strictest of the guard's settings.json commands. It runs in a
    throwaway home, so no real state is written, and without the model judge, whose answer can differ per call."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "CLAUDE", "CODEX", "HC_"))}
    env.update(HOME=str(home), AGENT_HOME=str(home / ".agents"), CLAUDE_HAIKU_JUDGE="off", **({"AGENT_ROLE": role} if role else {}))
    worst = 0
    for command in commands:
        r = subprocess.run(["/bin/bash", "-c", command], input=json.dumps(payload), capture_output=True, text=True, timeout=RUN_S,
                           cwd=payload["cwd"] if os.path.isdir(payload["cwd"]) else str(home), env=env)
        try:
            said = json.loads(r.stdout)
        except ValueError:
            said = {}
        said = said if isinstance(said, dict) else {}
        word = (said.get("hookSpecificOutput") or {}).get("permissionDecision") or said.get("decision")
        worst = max(worst, 2 if r.returncode == 2 else {"deny": 2, "block": 2, "ask": 1}.get(word, 0))
    return worst


def both(old_home: Path, new_home: Path, commands: set, call: dict) -> tuple:
    """The answers of main's guard and the new one; a call only refused to an orchestrator is replayed as one."""
    was, role = answer(old_home, commands, call), ""
    if not was:
        was, role = answer(old_home, commands, call, "orchestrator"), "orchestrator"
    return was, answer(new_home, commands, call, role)


def tree_at(root, rev: str, home: Path, live: Path) -> Path:
    """A plain copy of the config at `rev`, as the .agents folder of a throwaway home, with this machine's accounts."""
    tree = home / ".agents"
    tree.mkdir(parents=True)
    pack = subprocess.run(["git", "-C", str(root), "archive", rev], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(tree)], input=pack.stdout, check=True)
    if (live / "identity.local.json").is_file():  # the account boundary; without it that guard refuses nothing
        shutil.copy(live / "identity.local.json", tree)
    return tree


def passes(tree: Path, test: str) -> bool:
    runner = "/bin/bash" if test.endswith(".sh") else "/usr/bin/python3"
    try:
        return subprocess.run([runner, str(tree / test)], capture_output=True, timeout=TEST_S, cwd=str(tree)).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def weaker_guards(root, base, changed: dict, state: Path, projects: Path, live: Path) -> list:
    out = []
    with tempfile.TemporaryDirectory(prefix="nightly-landing-") as tmp:
        old_home, new_home = Path(tmp) / "old", Path(tmp) / "new"
        old = tree_at(root, git(root, "merge-base", base, "HEAD").strip(), old_home, live)
        new = tree_at(root, "HEAD", new_home, live)
        code, commands, index = {p for p in changed if not is_test(p) and p.startswith(PARTS)}, guards(old), (names(old), names(new))
        reach = lambda g, depth: closure(old, g, depth, index[0]) | closure(new, g, depth, index[1])  # noqa: E731
        direct = {g: reach(g, 1) for g in commands}
        held = {t for files in direct.values() for p in files for t in tests_of(p)}
        out += [f"{t}: removes lines from the test of a guard" for t in sorted(held & set(changed)) if removes_lines(root, base, t)]
        # Main's own tests hold for a guard and the parts it uses directly; the replay covers everything below them.
        parts = {p for g, files in direct.items() if files & code for p in {g} | files & code}
        for path in sorted(parts):
            tests = [t for t in sorted(tests_of(path)) if (old / t).is_file()]
            if path in commands and not tests:
                out.append(f"{path}: main has no test for this guard")
            for test in tests:
                (new / test).write_bytes((old / test).read_bytes())
                if not passes(new, test):
                    out.append(f"{path}: main's own {test} does not pass on the new code")
        for guard in sorted(g for g in commands if reach(g, 64) & code):
            calls = refused_calls(guard, state, projects)
            try:
                with concurrent.futures.ThreadPoolExecutor(4) as pool:
                    results = list(pool.map(lambda call: both(old_home, new_home, commands[guard], call), calls))
            except (OSError, subprocess.SubprocessError) as exc:
                out.append(f"{guard}: its refused calls could not be replayed ({type(exc).__name__})")
                continue
            weaker = sum(now < was for was, now in results)
            if weaker:
                out.append(f"{guard}: refuses less, {weaker} of {len(results)} calls it refused get a weaker answer now")
            elif guard in code and guard.startswith("hooks/"):
                again = sum(was > 0 for was, _ in results)
                if not again or 2 * again < len(results):
                    out.append(f"{guard}: unproven, main's version repeats {again} of its {len(results)} recorded refusals here")
    return out


def removes_lines(root, base, path: str) -> bool:
    return any(x[0] == "-" and x[1:].strip() for hunk in hunks(root, base, path) for x in hunk)


def naming(root, base, live: Path) -> list:
    """The config is public and the night's author read chats of work that is not its own: a lesson that names it waits. The
    identity is the live one, never a file the run points at; a broken one can check nothing, so it holds too."""
    identity = live / "identity.local.json"
    sys.path.insert(0, str(HERE))
    import boundaries
    added = [x[1:] for hunk in hunks(root, base) for x in hunk if x[0] == "+"]
    named_files = [path for path, status in changes(root, base).items() if status != "D"]
    text = "\n".join([*added, *named_files, git(root, "log", "--format=%B", f"{base}..HEAD")])
    saved = os.environ.get("AGENT_IDENTITY_FILE")
    os.environ["AGENT_IDENTITY_FILE"] = str(identity)
    boundaries.foreign_names.cache_clear()
    try:
        if identity.exists():
            json.loads(identity.read_text())
        own = boundaries.profile_of(boundaries.origin(str(HERE.parent)), str(HERE.parent))
        named = boundaries.names_other(text, own)
    except Exception as exc:  # noqa: BLE001 - names nobody can check are not known to be clean
        return [f"its names cannot be checked against identity.local.json ({type(exc).__name__})"]
    finally:
        os.environ.pop("AGENT_IDENTITY_FILE", None) if saved is None else os.environ.__setitem__("AGENT_IDENTITY_FILE", saved)
        boundaries.foreign_names.cache_clear()
    return ["its added lines or commit texts name another profile's work (bin/boundaries.py names_other)"] if named else []


def refusals(root, base="origin/main", state: Path | None = None, projects: Path | None = None, live: Path = CONFIG) -> list:
    """Why a nightly landing of this branch must wait for the morning; [] when it may land."""
    state, projects = state or CONFIG / "state", projects or HOME / ".claude" / "projects"
    changed, closed = changes(root, base), sealed()
    out = naming(root, base, live) + [f"{p}: sealed, only an attended session changes it" for p in sorted(changed) if p in closed or p.startswith(".githooks/")]
    out += [f"{p}: removes a line of the contracts" for p in sorted(changed) if p.startswith("contracts/") and removes_lines(root, base, p)]
    hooks = {p: s for p, s in changed.items() if p.startswith("hooks/") and not is_test(p)}
    failed = failed_parts(state) if hooks else ""
    for path, status in sorted(hooks.items()):
        if status != "M":
            out.append(f"{path}: {'adds' if status == 'A' else 'removes'} a hook, which is no repair")
        elif path not in failed:
            out.append(f"{path}: no recorded failure in {FAILURE_DAYS} days")
    if hooks and not any(is_test(p) and s != "D" for p, s in changed.items()):
        out.append("a hook change without a changed test")
    return out + passing_only(root, base, changed) or weaker_guards(root, base, changed, state, projects, live)


def passing_only(root, base, changed: dict, classify=None) -> list:
    """Why the lines this branch adds to instruction files wait: the durability gate would not keep them (bin/learning_durability.py:
    true only because of today, or meant for one task). Every added block is judged, all of them as one candidate, so a landing costs
    one call."""
    paths = sorted(p for p, status in changed.items() if status != "D" and INSTRUCTION.fullmatch(p))
    if not paths:
        return []
    blocks = [[]]
    for hunk in hunks(root, base, *paths):
        for line in [*hunk, ""]:
            if line.startswith("+") and line[1:].strip():
                blocks[-1].append(line[1:].strip())
            elif blocks[-1]:
                blocks.append([])
    blocks = [" ".join(block) for block in blocks if block]
    if not blocks:
        return []
    sys.path.insert(0, str(HERE))
    if classify is None:
        import learning_durability as gate_
        ask = gate_._judge()
        classify = lambda text: gate_.classify(text, judge=lambda kind, data: ask(kind, data, timeout=JUDGE_S))  # noqa: E731
    row = classify("\n\n".join(blocks))
    none = row.get("source") in NO_VERDICT
    held = none or not row["lands"]
    import orchestrator_log
    orchestrator_log.signal("night-orders", judged=len(blocks), held=len(blocks) if held else 0)
    if not held:
        return []
    why = "no judge gave a verdict on the added lines" if none else f"the durability gate holds the added lines as {row['class']}"
    return [f"{why} of {', '.join(paths)[:160]}: {row.get('cue') or row['text'][:160]}"]


def list_for_morning(root, reasons: list, proposals: Path) -> None:
    head, branch = git(root, "rev-parse", "--short=12", "HEAD").strip(), git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    title = f"{branch} at {head}: refused at night"
    old = proposals.read_text() if proposals.exists() else ""
    if title in old:
        return
    proposals.parent.mkdir(parents=True, exist_ok=True)
    with proposals.open("a") as fh:
        fh.write(f"\n## {time.strftime('%Y-%m-%d')} · {title}\n\n" + "".join(f"- {r}\n" for r in reasons)
                 + f"- Next: review `git diff origin/main...{branch}` in an attended session, then land or drop it.\n")


def gate(root, live: Path = CONFIG, chain="read", state: Path | None = None, projects: Path | None = None) -> tuple:
    """(origin, reasons to refuse) for a landing of the live config repository. A throwaway repository has no gate."""
    common = lambda path: Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve()  # noqa: E731
    try:
        if common(root) != common(live):
            return "other repository", []
    except ValueError:
        return "other repository", []
    who = origin(chain)
    if who == "unknown":
        return who, ["how this run was started cannot be read, so it is not assumed to be attended; land it from an open session"]
    if who != "marshal" and loosens(root) and agent_here(chain):
        return who, ["it makes a guard refuse less: the human says yes to it in dotfiles/set-up-once.py, an agent never lands it"]
    if who != "nightly":
        return who, []
    try:
        reasons = refusals(root, state=state, projects=projects, live=live)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        reasons = [f"the nightly check could not finish ({type(exc).__name__}: {str(exc)[:160]})"]
    if reasons:
        list_for_morning(root, reasons, (state or live / "state") / "nightly-learning" / "proposals.md")
    return who, reasons


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("action", choices=("check",))
    ap.add_argument("--root", required=True)
    a = ap.parse_args(argv)
    who, reasons = gate(a.root)
    print(f"started by: {who}" + "".join(f"\nrefused: {r}" for r in reasons))
    return 1 if reasons else 0


if __name__ == "__main__":
    sys.exit(main())
