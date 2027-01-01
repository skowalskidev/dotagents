#!/usr/bin/env python3
"""bash-guards.py: started by hooks/bash-guards.sh, the one PreToolUse hook for Bash. It runs every guard of contracts/bash_guards.json and answers for all.

Before, the host started 18 programs for each command. On a busy machine the starts alone passed the time limits, and a
guard that is too late lets the command through. Here Python starts once and each guard runs in its own forked copy:

- every guard sees the same input, arguments, folder and environment as before, and decides alone;
- one that crashes, hangs or is missing never takes another guard's answer away. It is written down in
  state/config-events/bash-guards.jsonl, which bin/config_health.py reads;
- the answers are put together by the host's own order, deny > defer > ask > allow
  (https://code.claude.com/docs/en/hooks, PreToolUse decision control). Every reason and every note is passed on;
- each guard has its own limit in the catalog, and this program ends itself well before the hook's limit;
- if this runner itself breaks, each guard is started as its own program, the old way: here when only the forking fails,
  by hooks/bash-guards.sh when this file is missing, cannot start or is killed;
- every reason ends with the name of the guard that gave it;
- a guard starts only for a call it can have something to say about, when the catalog names that (needed(), 31 Dec 2026: 16
  copies ran for each `ls`, and 14 of them only looked at the command and ended);
- a guard with `own_start` in the catalog is started as a program of its own for a call that holds one of these words. On a Mac one
  reading of the local time takes 1 ms and more in a forked copy, a thousand times as long as in a started program, and a merge
  is judged by thousands of them: every merge was "too slow" (30 Dec 2026);
- a heavy step inside the command (a test run, a type check, a lint, a build) gets the machine's gate in front of it, and nothing else in
  the command changes (through_the_gate, 31 Dec 2026);
- `bash-guards.py after` runs the checks after a command the same way, from contracts/bash_after.json. The command has
  run, so there is nothing to decide: combine_after() passes on every text as it was given;
- Codex stops a command when any guard fails. bin/agent_runtime.py sets AGENT_BASH_GUARDS_STRICT, and then a failed
  guard ends this program with exit 3. Claude Code lets the command go on, as its own rule for a failed hook says.
"""
from __future__ import annotations

import importlib.machinery
import json
import os
import shlex
import re
import signal
import sys
import time
import types
from pathlib import Path
# Only what each call needs: `tempfile`, `traceback`, `subprocess` and `argparse` cost more than the guards themselves.

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "contracts/bash_guards.json"
AFTER = ROOT / "contracts/bash_after.json"
ORDER = ("deny", "defer", "ask", "allow")
OUT = ROOT / "state/guards-out.json"  # what the nightly run took out on this machine (bin/guard_precision.py)
EVENT = "PreToolUse"
RECENT = 1 << 20  # bytes of the chat's end that `recent` reads
HEAVY_NAMES = re.compile(r"[jt]est|play|tsc|lint|fallow|deno|gradle|turbo|npm|yarn|bun|next|vite|pg_prove")  # a rough first look; finish_time.HEAVY decides
ENDS_AFTER = 70  # seconds; the hook has 90, so bash-guards.sh can still ask each guard itself


def catalog(path: Path = CATALOG) -> list[dict]:
    for wait in (0.05, 0.2, 0.5, None):  # a landing replaces the file; it is back in a moment
        try:
            return json.loads(path.read_text())["handlers"]
        except (OSError, ValueError):
            if wait is None:
                raise
            time.sleep(wait)
    return []


def in_use(handlers: list[dict]) -> list[dict]:
    """The guards without those taken out. A hard stop always runs, and a file that cannot be read takes nothing out."""
    try:
        out = set(json.loads(OUT.read_text()))
    except (OSError, ValueError, TypeError):
        return handlers
    return [h for h in handlers if h.get("hard_stop") or part(h["command"]) not in out]


def needed(handlers: list[dict], raw: bytes) -> list[dict]:
    """The guards this call can concern. One with none of these keys always starts; else one key that holds is enough:
    `when` the command has these words, `recent` the end of the chat has them, `chats` it is a chat of its own and no
    worker or helper, `lead` such a chat with a role, `stale` [file, seconds] nobody touched that file for so long. Each names more than
    the guard itself acts on, never less, and a call that cannot be read starts every guard."""
    try:
        payload = json.loads(raw)
        command = payload["tool_input"]["command"]
        sid, chat = str(payload.get("session_id") or ""), str(payload.get("transcript_path") or "")
        worker = os.environ.get("AGENT_DELEGATED_WORKER") == "1" or payload.get("agent_id") or payload.get("agent_type") or "/subagents/" in chat
        own, end = Path.home() / ".agents", None

        def holds(key, value):
            nonlocal end
            if key == "when":
                return re.search(value, command, re.S)
            if key == "recent":
                if end is None:
                    with open(chat, "rb") as fh:
                        fh.seek(max(0, os.fstat(fh.fileno()).st_size - RECENT))
                        end = fh.read()
                return re.search(value.encode(), end)
            if key == "stale":
                file = own / value[0]
                return not file.exists() or time.time() - file.stat().st_mtime >= value[1]
            return not worker and (key == "chats" or os.environ.get("AGENT_ROLE")
                                   or (own / "state/agent-role" / re.sub(r"[^A-Za-z0-9_.-]", "_", sid)).exists())

        def starts(handler):
            keys = [key for key in ("when", "chats", "lead", "stale", "recent") if key in handler]  # the end of the chat is read last
            try:
                return not keys or any(holds(key, handler[key]) for key in keys)
            except OSError:
                return True
        return [handler for handler in handlers if starts(handler)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return handlers


def rooted(command: str) -> str:
    """The guards of this checkout, so a worktree's test never runs the live ones."""
    return command.replace("$HOME/.agents", shlex.quote(str(ROOT)))


def argv_of(command: str) -> list[str]:
    return shlex.split(os.path.expandvars(rooted(command)))


def part(command: str) -> str:
    """hooks/<name> or bin/<name>, the name bin/config_health.py knows a guard by."""
    first = Path(argv_of(command)[0])
    return f"{first.parent.name}/{first.name}"


def _blank():
    """An unnamed file for one guard's input or output; what `tempfile` does, without loading it."""
    path = f"{os.environ.get('TMPDIR') or '/tmp'}/bash-guards.{os.getpid()}.{time.monotonic_ns()}"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        os.unlink(path)
        os.write(fd, b"x")  # a full disk shows only here
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError:  # that folder is gone or can't be written: `tempfile` finds the next one that can
        import tempfile
        return tempfile.TemporaryFile()
    return os.fdopen(fd, "w+b")


def _is_python(path: str) -> bool:
    with open(path, "rb") as fh:
        return fh.readline(80).strip() == b"#!/usr/bin/env python3"


def _python(argv: list[str]) -> int:
    """Run one guard file as the program it is: its own __main__, arguments and import folder."""
    module = types.ModuleType("__main__")
    module.__file__ = argv[0]
    module.__builtins__ = __builtins__
    sys.modules["__main__"] = module
    sys.argv = argv
    sys.path[0] = os.path.dirname(os.path.realpath(argv[0]))
    code = importlib.machinery.SourceFileLoader("__main__", argv[0]).get_code("__main__")
    try:
        exec(code, module.__dict__)
    except SystemExit as stop:
        if stop.code is None or isinstance(stop.code, int):
            return stop.code or 0
        print(stop.code, file=sys.stderr)
        return 1
    except BaseException:  # noqa: BLE001 - what the interpreter does with an uncaught error
        import traceback
        traceback.print_exc()
        return 1
    return 0


def _child(command: str, raw: bytes, out: int, err: int, own_start: str = "") -> None:
    """In the forked copy: become the guard, never return."""
    code = 1
    try:
        os.setpgid(0, 0)  # so that a guard past its time is stopped with what it started
        given = _blank()
        given.write(raw)
        given.seek(0)
        for source, target in ((given.fileno(), 0), (out, 1), (err, 2)):
            os.dup2(source, target)
        argv = argv_of(command)
        if not _is_python(argv[0]):
            os.execv("/bin/bash", ["bash", "-c", rooted(command)])
        if own_start and re.search(own_start.encode(), raw, re.I):
            try:
                os.execv(sys.executable, [sys.executable, *argv])
            except OSError:
                pass  # no start: the copy judges, slowly
        sys.stdin = open(0, encoding="utf-8", closefd=False)
        sys.stdout = open(1, "w", encoding="utf-8", closefd=False)
        sys.stderr = open(2, "w", encoding="utf-8", closefd=False)
        code = _python(argv)
        sys.stdout.flush()
        sys.stderr.flush()
    except BaseException as exc:  # noqa: BLE001
        code = 1
        os.write(2, f"{type(exc).__name__}: {exc}\n".encode())
    finally:
        os._exit(code & 0xFF)


def _stop(pid: int) -> None:
    for kill in (os.killpg, os.kill):
        try:
            kill(pid, signal.SIGKILL)
            return
        except OSError:
            continue


def _gone(pid: int) -> None:
    """Collect a stopped guard, and never wait for one the system cannot stop."""
    for _ in range(200):
        if os.waitpid(pid, os.WNOHANG)[0]:
            return
        time.sleep(0.005)


def _texts(files) -> list[str]:
    texts = []
    for fh in files:
        fh.seek(0)
        texts.append(fh.read().decode("utf-8", "replace"))
        fh.close()
    return texts


def run_forked(handlers: list[dict], raw: bytes) -> list[dict]:
    """[{part, rc, out, err, ms, limit}] in catalog order; rc None = stopped at its time limit."""
    began = time.monotonic()
    runs = []
    try:
        for handler in handlers:
            out, err = _blank(), _blank()
            pid = os.fork()
            if not pid:
                if handler.get("timeout"):  # stops itself when this program is gone and can no longer stop it
                    signal.setitimer(signal.ITIMER_REAL, handler["timeout"] + 5)
                else:
                    signal.alarm(0)
                _child(handler["command"], raw, out.fileno(), err.fileno(), handler.get("own_start", ""))
            runs.append(dict(part=part(handler["command"]), pid=pid, files=(out, err), limit=handler.get("timeout"),
                             rc=None, ms=None))
    except Exception:
        for run in runs:  # the old way starts all of them again, so none may answer twice
            _stop(run["pid"])
            _gone(run["pid"])
        raise
    waiting = list(runs)
    while waiting:
        for run in list(waiting):
            pid, status = os.waitpid(run["pid"], os.WNOHANG)
            spent = time.monotonic() - began
            if pid:
                run["rc"] = os.waitstatus_to_exitcode(status)
            elif run["limit"] and spent > run["limit"]:
                _stop(run["pid"])
                _gone(run["pid"])
            else:
                continue
            run["ms"] = round(spent * 1000)
            waiting.remove(run)
        if waiting:
            time.sleep(0.004)
    for run in runs:
        run["out"], run["err"] = _texts(run.pop("files"))
        run.pop("pid")
    return runs


def run_apart(handlers: list[dict], raw: bytes) -> list[dict]:
    """The old way, one program per guard: used only when run_forked breaks."""
    import subprocess
    began = time.monotonic()
    started = []
    for handler in handlers:
        given, out, err = _blank(), _blank(), _blank()
        given.write(raw)
        given.seek(0)
        started.append((handler, (out, err), subprocess.Popen(
            ["/bin/bash", "-c", rooted(handler["command"])], stdin=given, stdout=out, stderr=err, start_new_session=True)))
        given.close()
    runs = []
    for handler, files, process in started:
        limit = handler.get("timeout")
        try:
            rc = process.wait(None if not limit else max(0.01, limit - (time.monotonic() - began)))
        except subprocess.TimeoutExpired:
            _stop(process.pid)
            _gone(process.pid)
            process.returncode = rc = None
        out, err = _texts(files)
        runs.append(dict(part=part(handler["command"]), rc=rc, out=out, err=err, limit=limit,
                         ms=round((time.monotonic() - began) * 1000)))
    return runs


def signed(run: dict, reason: str) -> str:
    """The reason word for word, and which guard gave it."""
    return reason if run["part"] in reason else f"{reason}\n[{run['part']}]".lstrip()


def combine(runs: list[dict], tool_input: dict) -> dict:
    """One answer for all guards. Nothing a guard said is dropped, and no weaker answer covers a stronger one."""
    said: dict[str, list[str]] = {}
    notes: list[str] = []
    messages: list[str] = []
    changed: dict = {}
    top: dict = {}
    for run in runs:
        if run["rc"] == 2:
            said.setdefault("deny", []).append(signed(run, run["err"].strip()))
            continue
        if run["rc"] != 0:
            continue  # a failed guard says nothing, as before; note_failures() writes it down
        try:
            answer = json.loads(run["out"])
        except ValueError:
            continue
        if not isinstance(answer, dict):
            continue
        inner = answer.get("hookSpecificOutput") or {}
        decision = inner.get("permissionDecision") or {"block": "deny", "approve": "allow"}.get(answer.get("decision"))
        if decision in ORDER:
            said.setdefault(decision, []).append(signed(run, inner.get("permissionDecisionReason") or answer.get("reason") or ""))
        if inner.get("additionalContext"):
            notes.append(inner["additionalContext"])
        if answer.get("systemMessage"):
            messages.append(answer["systemMessage"])
        if answer.get("continue") is False and not top:
            top = {"continue": False, "stopReason": answer.get("stopReason") or ""}
        for key, value in (inner.get("updatedInput") or {}).items():
            if key not in changed and (key not in tool_input or tool_input[key] != value):
                changed[key] = value  # two guards may each repair their own field; the first in the catalog wins
    out: dict = {}
    decision = next((d for d in ORDER if d in said), None)
    if decision:
        out["permissionDecision"] = decision
        reason = "\n\n".join(dict.fromkeys(filter(None, said[decision])))
        if reason:
            out["permissionDecisionReason"] = reason
    if changed and decision != "deny":
        out["updatedInput"] = {**tool_input, **changed}
    if notes:
        out["additionalContext"] = "\n\n".join(dict.fromkeys(notes))
    answer = dict(top)
    if out:
        answer["hookSpecificOutput"] = {"hookEventName": EVENT, **out}
    if messages:
        answer["systemMessage"] = "\n".join(dict.fromkeys(messages))
    return answer


def combine_after(runs: list[dict]) -> dict:
    """One answer for the checks after a command, each text word for word and in catalog order. Exit 2 shows its stderr
    to the agent, as `decision: block` does (https://code.claude.com/docs/en/hooks, PostToolUse decision control)."""
    blocks: list[str] = []
    notes: list[str] = []
    messages: list[str] = []
    other: dict = {}
    answer: dict = {}
    for run in runs:
        if run["rc"] == 2:
            blocks.append(run["err"].strip())
        if run["rc"] != 0:
            continue
        try:
            said = json.loads(run["out"])
        except ValueError:  # Claude Code keeps plain text to itself here; the Codex adapter shows it to the agent
            if run["out"].strip() and os.environ.get("AGENT_HOOK_HOST") == "codex":
                notes.append(run["out"].strip())
            continue
        if not isinstance(said, dict):
            continue
        inner = said.get("hookSpecificOutput") or {}
        if said.get("decision") == "block":
            blocks.append(said.get("reason") or "")
        if inner.get("additionalContext"):
            notes.append(inner["additionalContext"])
        if said.get("systemMessage"):
            messages.append(said["systemMessage"])
        if said.get("continue") is False and "continue" not in answer:
            answer.update({"continue": False, "stopReason": said.get("stopReason") or ""})
        for key, value in inner.items():
            if key not in ("hookEventName", "additionalContext"):
                other.setdefault(key, value)
    if blocks:
        answer.update(decision="block", reason="\n\n".join(blocks))
    if notes:
        other["additionalContext"] = "\n\n".join(notes)
    if other:
        answer["hookSpecificOutput"] = {"hookEventName": "PostToolUse", **other}
    if messages:
        answer["systemMessage"] = "\n".join(messages)
    return answer


def note_failures(runs: list[dict], session: str, state: Path | None = None, event: str = EVENT) -> None:
    """Write down each guard that crashed or ran out of time, and its first clean run after that."""
    state = state or Path.home() / ".agents/state/config-events"
    failing = state / "bash-guards-failing"
    try:
        marked = set(os.listdir(failing))
    except OSError:
        marked = set()
    rows = []
    for run in runs:
        name = run["part"].replace("/", "__") + ("" if event == EVENT else f"@{event}")
        good = run["rc"] in (0, 2)
        if good and name not in marked:
            continue
        row = dict(ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), kind="hook_ok" if good else "hook_error",
                   component=run["part"], hook_event=event, session_id=session)
        if good:
            (failing / name).unlink(missing_ok=True)
        else:
            failing.mkdir(mode=0o700, parents=True, exist_ok=True)
            (failing / name).touch()
            if run["rc"] is None:
                row.update(outcome="timed_out", reason=f"ran {run['ms']} ms, timeout {round(run['limit'] * 1000)} ms")
            else:
                last = [line for line in run["err"].splitlines() if line.strip()][-1:] or [f"exit {run['rc']}"]
                row.update(outcome="error", reason=last[0].strip()[:200])
        rows.append(json.dumps(row))
    if rows:
        log = state / "bash-guards.jsonl"
        if log.exists() and log.stat().st_size > 2_000_000:
            log.replace(state / "bash-guards.old.jsonl")
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("\n".join(rows) + "\n")


def holds_a_slot(owner: str) -> bool:
    """True when a running step of this chat has a slot of this machine's gate. What can't be read holds none: the gate then answers itself."""
    for path in (ROOT / "state/local-capacity").glob("*lease*.json"):
        try:
            lease = json.loads(path.read_text() or "{}")
            if lease and lease["owner"] == owner:
                os.kill(lease["pid"], 0)
                return True
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return False


def through_the_gate(answer: dict, payload: dict) -> dict:
    """The same answer, with the machine's gate (bin/local-capacity.py run) in front of each heavy step of the command. On 31 Dec 2026 seven of
    ten heavy steps on the strongest machine never asked it. It gives no decision: a refused or asked command stays as typed, so does one
    that another guard changed, and the host's own rules read the changed text. What stays outside is counted in the gate's record. The time
    limit of the call grows by the gate's usual wait, or a step would end while it stands in the line."""
    given, said = payload.get("tool_input"), answer.get("hookSpecificOutput") or {}
    text = given.get("command") if isinstance(given, dict) else None
    if (payload.get("tool_name") != "Bash" or not isinstance(text, str) or not HEAVY_NAMES.search(text) or said.get("permissionDecision") or answer.get("continue") is False
            or said.get("updatedInput", given).get("command") != text or os.environ.get("LOCAL_CAPACITY_RUN_ROOT")):
        return answer
    sys.path.insert(0, str(ROOT / "bin"))
    import finish_time
    hosts = []
    if "ssh" in text:
        try:
            rows = json.loads(Path(os.environ.get("AGENT_MACHINE_REGISTRY") or "~/.config/agents/machines.json").expanduser().read_text())["machines"]
            hosts = [row[key] for row in rows for key in ("name", "ssh") if row.get(key)]
        except (OSError, ValueError, KeyError, TypeError):
            pass
    owner = re.sub(r"[^\w-]", "", str(payload.get("session_id") or "")) or "chat"
    new, left = finish_time.through_the_gate(text, owner, hosts, holds_a_slot(owner))
    if left:
        with open(ROOT / "state/local-capacity/telemetry.jsonl", "a") as record:
            record.write("".join(json.dumps(dict(event="ungated", time=time.time(), owner=owner, kind=kind, why=why)) + "\n" for kind, why in left))
    if new == text:
        return answer
    changed = {**given, **said.get("updatedInput", {}), "command": new}
    if not given.get("run_in_background") and os.environ.get("AGENT_HOOK_HOST") != "codex":
        own = given.get("timeout") if isinstance(given.get("timeout"), (int, float)) else 120_000
        changed["timeout"] = max(own, min(600_000, own + 300_000))
    return {**answer, "hookSpecificOutput": {"hookEventName": EVENT, **said, "updatedInput": changed}}


PHONE_NAMES = re.compile(r"simctl|xcodebuild|-sim\b|\b(?:axe|idb|ios)\b|(?:sh|node|python3?) \S*(?:tmp/|\.context/|\$)\S*\.(?:sh|mjs|py)")  # a rough first look; run_there.is_step decides


def to_the_phone_mac(answer: dict, payload: dict) -> dict:
    """The same answer, with a simulator or Xcode step moved to the Mac the placer names (bin/run_there.py --sim), or one line that says why it runs on
    this one. Simon, 1 Jan 2027: "the config by default should use the Mac mini for the simulator ... that should happen by default". It refuses nothing."""
    given, said = payload.get("tool_input"), answer.get("hookSpecificOutput") or {}
    text = given.get("command") if isinstance(given, dict) else None
    if (payload.get("tool_name") != "Bash" or not isinstance(text, str) or not PHONE_NAMES.search(text) or said.get("permissionDecision") or answer.get("continue") is False
            or said.get("updatedInput", given).get("command") != text or os.environ.get("LOCAL_CAPACITY_RUN_ROOT")):
        return answer
    sys.path.insert(0, str(ROOT / "bin"))
    try:
        import run_there
        new, why = run_there.sim_step(text, payload.get("cwd") or os.getcwd(), str(payload.get("session_id") or ""))
    except Exception as exc:  # noqa: BLE001 - the step then runs where it was typed, and says so: on 1 Jan 2027 a fault here went unseen
        new, why = None, f"where it should go could not be asked ({type(exc).__name__}: {str(exc)[:120]}); report it to the config"
    if not new and not why:
        return answer
    if new:
        changed = {**given, **said.get("updatedInput", {}), "command": new}
        if not given.get("run_in_background") and os.environ.get("AGENT_HOOK_HOST") != "codex":
            own = given.get("timeout") if isinstance(given.get("timeout"), (int, float)) else 120_000
            changed["timeout"] = max(own, min(600_000, own + 300_000))
        said = {**said, "updatedInput": changed}
        why = ("This step runs on the Mac for simulators: its device and built app are there, each further step of this folder goes there too, new files come back. "
               "To look at its devices: python3 ~/.agents/bin/run_there.py --sim -- 'xcrun simctl list devices'")
    else:
        why = "This simulator step runs on this Mac: " + why
    note = "\n\n".join(filter(None, [said.get("additionalContext"), why]))
    return {**answer, "hookSpecificOutput": {"hookEventName": EVENT, **said, "additionalContext": note}}


def main() -> int:
    signal.alarm(ENDS_AFTER)
    after = sys.argv[1:] == ["after"]
    raw = sys.stdin.buffer.read()
    handlers = catalog(AFTER) if after else in_use(catalog())
    if after:  # Codex runs two of them inside its own adapter (bin/agent_runtime.py) and names them here
        done = os.environ.get("AGENT_BASH_AFTER_DONE", "").split()
        handlers = [h for h in handlers if part(h["command"]) not in done]
    handlers = needed(handlers, raw)
    try:
        runs = run_forked(handlers, raw)
    except Exception:  # noqa: BLE001 - this runner's own fault never switches the guards off
        runs = run_apart(handlers, raw)
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    given = payload.get("tool_input")
    answer = combine_after(runs) if after else combine(runs, given if isinstance(given, dict) else {})
    if not after:
        try:
            answer = through_the_gate(to_the_phone_mac(answer, payload), payload)
        except Exception as exc:  # noqa: BLE001 - the command runs as typed, as it did before
            print(f"bash-guards: the gate was not asked: {type(exc).__name__}", file=sys.stderr)
    if answer:
        print(json.dumps(answer))
        sys.stdout.flush()
    try:
        note_failures([*runs, dict(part="hooks/bash-guards.py", rc=0)], str(payload.get("session_id") or ""),
                      event="PostToolUse" if after else EVENT)
    except OSError as exc:
        print(f"bash-guards: a failed guard could not be written down: {exc}", file=sys.stderr)
    failed = [run["part"] for run in runs if run["rc"] not in ((0,) if after else (0, 2))]
    if failed and os.environ.get("AGENT_BASH_GUARDS_STRICT") == "1":
        print("failed: " + ", ".join(failed), file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main() or 10)  # 10: every guard was asked. A file that is empty for the moment of a landing ends with 0
