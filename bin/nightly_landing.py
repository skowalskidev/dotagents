#!/usr/bin/env python3
"""Decide whether a config landing may go ahead, given how the run that asks for it was started.

  nightly_landing.py check --root <worktree>     print the origin and every refusal; exit 1 when refused

WHY: the nightly run may land a proven hook repair (Simon, 22 Dec 2026), under three conditions that were only
sentences in its prompt. This is the code that holds them. bin/config_land_queue.py asks it at enqueue and
bin/config-land-check.py asks it for a landing that skips the queue.

ORIGIN is read from the process tree, never from an environment variable or a file the run could write:
  nightly    a python process running nightly_learning.py is an ancestor, however that run was started
  marshal    the live land queue's own process is the nearest one; its entries passed this check when they were queued
  attended   an ancestor is a Claude or Codex process, or has a terminal
  unknown    the tree cannot be read or ends without any of these (a detached process): refused, never assumed

A NIGHTLY landing is refused when any of these holds, and each refusal is appended to proposals.md for the morning:
  1. it changes a sealed file: this check, the land queue, the land check, the nightly run, their tests, settings,
     git hooks, an approval engine, or the security, spend, connector and self-repair rules; or a line of the
     contract suite that names one of them;
  2. it adds or deletes a hook, or changes one with no recorded failure (config health or the event log), or
     brings no changed test;
  3. a guard would refuse less: a test that main holds for it fails on the new code, or a call it really refused in
     the last 60 days, replayed on both versions, gets a weaker answer now. A changed hook with no refusal to replay
     is unproven, so it waits too.
LIMIT: 3 covers what main's tests and the recorded refusals cover, and no more.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import pwd
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)  # the account's own home: $HOME is a label a run can set
CONFIG = HOME / ".agents"
SUITE = "hooks/config-contract.test.py"
ENGINES = ("nightly_landing", "config_land_queue", "config-land-check", "nightly_learning", "decision_ledger",
           "guarded_rollback", "data_broker", "pr-landing-gate")
SEALED = {f"bin/{name}{end}" for name in ENGINES for end in (".py", ".test.py")} | {
    "settings.json", "rules/security.md", "rules/spend-approval.md", "rules/connectors.md", "rules/self-healing-config.md"}
SEALED_LINE = re.compile("|".join(re.escape(name) for name in ENGINES) + "|" + "|".join(name.replace("-", "_") for name in ENGINES))
AGENT = re.compile(r"(^|/)(claude|codex)(/|$)|/claude/versions/")
NIGHTLY = re.compile(r"^\S*[Pp]ython\S*(\s+-\S+)*\s+\S*nightly_learning\.py(\s|$)")
MARSHAL = re.compile(r"^\S*[Pp]ython\S*(\s+-\S+)*\s+(\S*config_land_queue\.py)\s(.*\s)?marshal(\s|$)")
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
    return "attended" if any(AGENT.search(comm) or tty.strip("?-") for tty, comm, _ in chain) else "unknown"


def git(root, *args) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if r.returncode:
        raise ValueError(f"git {args[0]} failed: {r.stderr.strip()[:200]}")
    return r.stdout


def changes(root, base) -> dict:
    """{path: status letter} between the merge base with main and HEAD; a rename counts as a delete and an add."""
    rows = git(root, "diff", "--no-renames", "--name-status", f"{base}...HEAD").splitlines()
    return {path: status for status, path in (row.split("\t", 1) for row in rows)}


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


def guards(tree: Path) -> set:
    """The scripts settings.json runs before a tool call or at a turn's end: the events that can refuse."""
    hooks = json.loads((tree / "settings.json").read_text()).get("hooks") or {}
    return {m[0] for event in ("PreToolUse", "PermissionRequest", "Stop") for group in hooks.get(event) or []
            for h in group.get("hooks") or [] for m in [re.search(r"\b(?:hooks|bin)/[\w.-]+", h.get("command") or "")] if m}


def closure(tree: Path, script: str, depth: int = 64) -> set:
    """The script and every config script it imports, or that a shell hook names, down to `depth` steps."""
    seen, todo = set(), [(script, 0)]
    while todo:
        path, step = todo.pop(0)
        if path in seen or step > depth or not (tree / path).is_file():
            continue
        seen.add(path)
        text = (tree / path).read_text(errors="replace")
        names = {n + ".py" for n in re.findall(r"^\s*(?:import|from)\s+(\w+)", text, re.M)}
        names |= set(re.findall(r"spec_from_file_location\([^)]*?([\w-]+\.py)", text))
        if path.endswith(".sh"):
            names |= set(re.findall(r"^[^#\n]*?([\w-]+\.(?:py|sh))\b", text, re.M))
        todo += [(f"{folder}/{name}", step + 1) for folder in ("bin", "hooks") for name in names]
    return seen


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


def answer(home: Path, script: str, payload: dict) -> int:
    """2 refused, 1 asks, 0 lets the call through. Runs in a throwaway home, so no real state is read or written."""
    path = home / ".agents" / script
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_", "CLAUDE", "CODEX", "HC_"))}
    r = subprocess.run([str(path)], input=json.dumps(payload), capture_output=True, text=True, timeout=RUN_S,
                       cwd=payload["cwd"] if os.path.isdir(payload["cwd"]) else str(home), env=dict(env, HOME=str(home), AGENT_HOME=str(home / ".agents")))
    if r.returncode == 2:
        return 2
    try:
        said = json.loads(r.stdout)
    except ValueError:
        return 0
    said = said if isinstance(said, dict) else {}
    word = (said.get("hookSpecificOutput") or {}).get("permissionDecision") or said.get("decision")
    return {"deny": 2, "block": 2, "ask": 1}.get(word, 0)


def tree_at(root, rev: str, home: Path) -> Path:
    """A plain copy of the config at `rev`, as the .agents folder of a throwaway home."""
    tree = home / ".agents"
    tree.mkdir(parents=True)
    pack = subprocess.run(["git", "-C", str(root), "archive", rev], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(tree)], input=pack.stdout, check=True)
    return tree


def weaker_guards(root, base, changed: dict, state: Path, projects: Path) -> list:
    out = []
    with tempfile.TemporaryDirectory(prefix="nightly-landing-") as tmp:
        old_home, new_home = Path(tmp) / "old", Path(tmp) / "new"
        old, new = tree_at(root, git(root, "merge-base", base, "HEAD").strip(), old_home), tree_at(root, "HEAD", new_home)
        code = {p for p in changed if not is_test(p) and p.startswith(("bin/", "hooks/"))}
        reach = {g: closure(old, g) | closure(new, g) for g in sorted(guards(old))}
        touched = {g: files & code for g, files in reach.items() if files & code}
        # Main's own tests hold for a guard and the parts it uses directly; the replay covers everything below them.
        direct = set().union(*(closure(old, g, 1) for g in touched)) & code if touched else set()
        for path in sorted(direct):
            test = re.sub(r"\.(py|sh)$", r".test.\1", path)
            if not (old / test).is_file():
                continue
            (new / test).write_bytes((old / test).read_bytes())
            runner = "/bin/bash" if test.endswith(".sh") else "/usr/bin/python3"
            try:
                r = subprocess.run([runner, str(new / test)], capture_output=True, text=True, timeout=TEST_S, cwd=str(new))
                bad = r.returncode != 0
            except subprocess.TimeoutExpired:
                bad = True
            if bad:
                out.append(f"{path}: main's own {test} does not pass on the new code")
        for guard in sorted(touched):
            calls = refused_calls(guard, state, projects)
            def both(call, guard=guard):
                return answer(old_home, guard, call), answer(new_home, guard, call)
            try:
                with concurrent.futures.ThreadPoolExecutor(4) as pool:
                    results = list(pool.map(both, calls))
            except (OSError, subprocess.SubprocessError) as exc:
                out.append(f"{guard}: its refused calls could not be replayed ({type(exc).__name__})")
                continue
            weaker = sum(now < was for was, now in results)
            if weaker:
                out.append(f"{guard}: refuses less, {weaker} of {len(results)} calls it refused get a weaker answer now")
            elif guard in code and not any(was for was, _ in results):
                out.append(f"{guard}: no recorded refusal could be replayed, so nothing shows it still refuses what it did")
    return out


def refusals(root, base="origin/main", state: Path | None = None, projects: Path | None = None) -> list:
    """Why a nightly landing of this branch must wait for the morning; [] when it may land."""
    state, projects = state or CONFIG / "state", projects or HOME / ".claude" / "projects"
    changed = changes(root, base)
    out = [f"{p}: sealed, only an attended session changes it" for p in sorted(changed) if p in SEALED or p.startswith(".githooks/")]
    if SUITE in changed:
        lines = [x for x in git(root, "diff", f"{base}...HEAD", "--", SUITE).splitlines() if x[:1] in "+-" and x[:3] not in ("+++", "---")]
        if any(SEALED_LINE.search(x) for x in lines):
            out.append(f"{SUITE}: changes a line about a sealed file")
    hooks = {p: s for p, s in changed.items() if p.startswith("hooks/") and not is_test(p)}
    failed = failed_parts(state) if hooks else ""
    for path, status in sorted(hooks.items()):
        if status != "M":
            out.append(f"{path}: {'adds' if status == 'A' else 'removes'} a hook, which is no repair")
        elif path not in failed:
            out.append(f"{path}: no recorded failure in {FAILURE_DAYS} days")
    if hooks and not any(is_test(p) and s != "D" for p, s in changed.items()):
        out.append("a hook change without a changed test")
    return out or weaker_guards(root, base, changed, state, projects)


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
    if who != "nightly":
        return who, []
    try:
        reasons = refusals(root, state=state, projects=projects)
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
