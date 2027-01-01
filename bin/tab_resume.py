#!/usr/bin/env python3
"""After a restart of the machine or of Herdr each chat comes back by itself: same tab, same address, same conversation, and at work again.

Herdr recovers a kept terminal (`hc run --keep`, `hc keep`) in place with the command its program reported by the Program Resume Protocol
(OSC 7577), else as a bare shell. Claude Code does not report one yet (https://github.com/anthropics/claude-code/issues/112408) and Codex
leaves it out on a second login folder (https://github.com/openai/codex/issues/69890). When both do, report() goes.

  tab_resume.py                          the async SessionStart hook: it reports the command, keeps the terminal of a role and writes its page;
                                         the first one after a start of Herdr also starts `pass`
  tab_resume.py back <since> <command>   what Herdr runs then: it takes its turn, adds one line on what the stop cut, and starts the chat
  tab_resume.py pass                     once for each start of Herdr, over after some minutes: it opens the keys of the other machines, logs
                                         them in again and starts a lead that did not come back
  tab_resume.py look                     a machine that is away gets its saved key and its login again (from the five-minute look)
  tab_resume.py ready                    before a restart: each machine whose key nobody could open after it, and what he types once
  tab_resume.py key <file>               does this key open with nobody there: opens, shut (the keychain was read) or unseen (it could not be read)
  tab_resume.py page [<address>]         write the page of the lead in this terminal, or in that one, after it saved its return note

The page of a lead, resume-notes/<profile>-<role>-<area>.md, says who leads, where and in which chat, and holds the end of its return note.
bin/item_sync.py shares it like every page there, so the lead can go on elsewhere (`agent_roles.py start <role> --from-page`) when its machine stays away.
An error here never reaches the chat. Test: bin/tab_resume.test.py. How it fits together: references/agent-hosts.md § After a restart.
"""
import base64
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import termios
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
FRAME_MAX = 8192  # herdr-core drops a longer one
ARGS_MAX = 64
ASK = b"\x1b]7501;?\x1b\\\x1b[c"  # may a program show its status here, and a question every terminal answers, so that no answer is one too
PROMPT_S, WAIT_S, UNKNOWN_S = 1.0, 60, 5
TTY = "/dev/tty"
SPACING_S = 5
LINKS_S, LEADS_AFTER_S = (0, 5, 10, 20, 40, 80, 145), 15
NOTE_END, NOTE_MAX = 6000, 20_000
CLAUDE = re.compile(r"claude|\d+\.\d+\.\d+")  # the name of its process: Linux takes it from the file, which is named after the version
RETURN_NOTE = re.compile(r"[\w./~-]*\.context/resume-rotate[\w.-]*\.md")  # the one in use; an older part is put away elsewhere
STARTED = re.compile(r"in background with ID: ([\w-]+)|moved to the background \(ID: ([\w-]+)\)|^Monitor started \(task ([\w-]+)")
ENDED = re.compile(r"<task-id>([\w-]+)</task-id>")


# ------------------------------------------------------------------ before a start: wait until the terminal answers at once
def wait_for_terminal(limit=WAIT_S, path=TTY):
    """Seconds waited until the terminal answered at once, None where nobody has to. Claude Code asks it one time, at its start, whether it
    may show its status, and gives up after some seconds: a chat that started while Herdr was still busy stood without a status, and so
    outside the list of agents, until its next start (31 Dec 2026)."""
    if not os.environ.get("HC_TERMINAL_ID"):
        return None
    try:
        tty = os.open(path, os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return None
    began = time.monotonic()
    try:
        if os.tcgetpgrp(tty) != os.getpgrp():
            return None
        was = termios.tcgetattr(tty)
        raw = [*was[:3], was[3] & ~(termios.ICANON | termios.ECHO), *was[4:]]
        termios.tcsetattr(tty, termios.TCSANOW, raw)
        try:
            speaks = False
            while (left := began + limit - time.monotonic()) > 0:
                asked = time.monotonic()
                os.write(tty, ASK)
                answer = _answer(tty, left)
                speaks = speaks or b"]7501;" in answer
                if b"]7501;" in answer and time.monotonic() - asked < PROMPT_S:
                    break
                if not speaks and time.monotonic() - began > UNKNOWN_S:
                    break  # a terminal without this report
                time.sleep(0.3)
                while select.select([tty], [], [], 0)[0] and os.read(tty, 4096):
                    pass  # an answer that came late is not one to the next question
        finally:
            termios.tcsetattr(tty, termios.TCSANOW, was)
    except (OSError, termios.error):
        pass
    finally:
        os.close(tty)
    return round(time.monotonic() - began, 1)


def _answer(tty, left):
    """What came until the second question was answered, which every terminal does."""
    got, end = b"", time.monotonic() + left
    while not re.search(rb"\x1b\[\?[\d;]*c", got) and (rest := end - time.monotonic()) > 0:
        if select.select([tty], [], [], rest)[0]:
            got += os.read(tty, 4096)
    return got


# ------------------------------------------------------------------ the report to the terminal
def frame(argv, cwd, pid, token, now):
    """The report as bytes, or None for a command that Herdr would drop."""
    def coded(text):
        return base64.b64encode(text.encode()).decode()
    if not argv or len(argv) > ARGS_MAX or any(ord(c) < 32 or ord(c) == 127 for a in (*argv, cwd) for c in a):
        return None
    body = f"pid={pid}:time={int(now)}:argv={','.join(map(coded, argv))}:cwd={coded(cwd)}"
    made = f"\x1b]7577;{body}:mac={hashlib.sha256(f'{body}:{token}'.encode()).hexdigest()}\x07".encode()
    return made if len(made) < FRAME_MAX else None


def tell(since, argv, cwd, pid, tty, token):
    """Report the way back to Herdr, False for a command it would drop."""
    made = frame([str(HERE / "tab_resume.py"), "back", str(since), *argv], cwd, pid, token, time.time())
    if made:
        out = os.open(tty, os.O_WRONLY | os.O_NOCTTY)
        try:
            os.write(out, made)
        finally:
            os.close(out)
    return bool(made)


def seen(pid):
    """[parent, terminal, program] of a process, [] when it is gone."""
    got = subprocess.run(["ps", "-o", "ppid=,tty=,ucomm=", "-p", str(pid)], capture_output=True, text=True, timeout=3).stdout.split(None, 2)
    return got if len(got) == 3 else []


def agent_of(pid, look=seen):
    """(pid, terminal) of the one Claude Code above this hook. None with a second one above it: a chat that a program of the tab's own chat
    started would report itself as the tab's, and its end would clear the report."""
    found = []
    for _ in range(24):
        got = look(pid)
        if not got or pid <= 1:
            break
        if CLAUDE.match(got[2].strip()):
            found.append((pid, got[1]))
        pid = int(got[0])
    return (found[0][0], "/dev/" + found[0][1]) if len(found) == 1 and found[0][1].strip("?") else None


def chat_of(info, said=None):
    """(chat id, folder, what starts it again) of the chat in this terminal, ("", "", []) when none runs. `said` is what the hook was told;
    without it the record counts that Claude Code keeps of each running chat. The command is the one bin/session_rotate.py restarts it with, so
    the same login folder, launcher, flags and chat id and never its first prompt."""
    import session_park
    import session_rotate as sr
    if said:
        session, cwd, home = said["session_id"], said.get("cwd") or os.getcwd(), os.environ.get("CLAUDE_CONFIG_DIR") or ""
    else:
        session, cwd = session_park.claude_session([info["pid"], *session_park.descendants(info["pid"])],
                                                   [Path(h).expanduser() / "sessions" for h in sr.login_homes()])
        if not session:
            return "", "", []
        home = sr.home_of(session)
    made = sr.relaunch_argv(info, "claude-code", session, home=home)
    return session, cwd, [str(Path(a).expanduser()) if a.startswith("~/") else a for a in made]


def report(payload, now=None):
    token, address, now = os.environ.get("OSC7577_TOKEN"), os.environ.get("HC_TERMINAL_ID"), now or time.time()
    if not (token and address and payload.get("session_id")) or os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk"):
        return ""  # not in a Herdr tab
    agent = agent_of(os.getppid())
    if not agent:
        return ""
    import session_rotate as sr
    info = sr.detail(address)
    given = sr.launch_parts(info, {})[0]
    if given and sr.ENV_LABEL not in (info.get("labels") or {}):  # after a return Herdr knows only the shell the chat runs in
        sr.hc("label", address, f"{sr.ENV_LABEL}={json.dumps(given)}")
    session, cwd, argv = chat_of(info, payload)
    made = tell(int(now), argv, cwd, *agent, token)
    if leads(info):
        if not info.get("keep"):
            sr.hc("keep", address)  # one that was started by hand
        write_page(info, session, cwd, argv)
    first_after_start()
    return "reported" if made else "the command is too long"


# ------------------------------------------------------------------ what the stop cut
def leads(info):
    """The Orchestrator, the Reviewer or a lead of an area."""
    return (info.get("labels") or {}).get("role") in ("orchestrator", "reviewer", "sub-orchestrator")


def works(info):
    return "AGENT_DELEGATED_WORKER=1" in (info.get("argv") or []) or bool((info.get("labels") or {}).get("launch_id"))


def turn():
    """Wait for this chat's turn: a machine that just came up gets a chat every few seconds and not all of them in one."""
    with alone("tab-turn") as lock:
        with contextlib.suppress(ValueError):
            rest = float(lock.read() or 0) + SPACING_S - time.time()
            time.sleep(rest if 0 < rest <= SPACING_S else 0)
        write_over(lock, str(time.time()))


def cut(path, since):
    """{cut, shells}: whether the last turn was still running, and the background commands and watches started since then that had not ended."""
    rests, asked, open_ = True, {}, {}
    with open(path, encoding="utf-8", errors="replace") as lines:
        for line in lines:
            for done in ENDED.findall(line) if "<task-id>" in line else ():
                open_.pop(done, None)
            try:
                row = json.loads(line)
                at = dt.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
                message = row["message"]
                parts = message["content"]
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if row.get("isSidechain") or row.get("isMeta") or row.get("type") not in ("user", "assistant"):
                continue
            parts = parts if isinstance(parts, list) else [dict(type="text", text=str(parts))]
            text = " ".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
            rests = (message.get("stop_reason") in ("end_turn", "stop_sequence") if row["type"] == "assistant"
                     else text.startswith(("[Request interrupted", "<local-command", "<command-name>")))
            for part in parts:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use":
                    asked[part["id"]] = part.get("input") or {}
                    if part.get("name") in ("TaskStop", "KillShell"):
                        open_.pop(str(asked[part["id"]].get("task_id") or asked[part["id"]].get("shell_id")), None)
                elif part.get("type") == "tool_result" and at >= since:
                    said = part.get("content")
                    said = said if isinstance(said, str) else " ".join(str(p.get("text") or "") for p in said or [] if isinstance(p, dict))
                    if got := STARTED.search(said[:400]):
                        given = asked.get(part.get("tool_use_id")) or {}
                        open_[next(filter(None, got.groups()))] = _plain(given.get("description") or given.get("command") or "no title")
    return dict(cut=not rests, shells=list(open_.values()))


def _plain(text, size=60):
    return " ".join(re.sub(r"[^\w .,:/#-]", " ", str(text)).split())[:size]


def all_terminals():
    import session_rotate as sr
    return json.loads(sr.hc("ls", "--all", "--json", timeout=20).stdout or "{}").get("terminals", [])


def ended_with_it(address, listed, back_soon=()):
    """The terminals this chat had started that ended with the stop, without the leads that `pass` starts again."""
    return [f"{t['address']} {t.get('name') or ''}".strip() for t in listed
            if t.get("parent") == address and t.get("state") == "finished" and t.get("reason") == "stopped_by_restart" and t["address"] not in back_soon]


def on_return(address, session, since):
    """The one line a lead or a worker returns with, "" when nothing was open: it then rests as it did before."""
    import record_sync
    import scheduled_tasks
    import session_park
    import session_rotate as sr
    info, path = sr.detail(address), sr.transcript(session)
    if not (leads(info) or works(info)) or not path or sr.left_alone():
        return ""
    cwd = (info.get("foreground") or {}).get("cwd") or info.get("cwd") or ""
    listed = all_terminals()
    back_soon = [old["address"] for _, old in missing(sorted(pages().glob("*.md")), listed, record_sync.me())]
    stopped = dt.datetime.fromtimestamp(path.stat().st_mtime)
    open_ = dict(cut(path, since), helpers=sr.open_helpers(path, since, cwd), ended=ended_with_it(address, listed, back_soon),
                 timers=[t for t in session_park.pending_timers([path], stopped) if t.startswith("wakes ")])
    crons = [t for t in scheduled_tasks.load(Path(cwd)) if t.get("session") == session and t.get("status") == "pending"]
    if not any(open_.values()) and not crons:
        return ""
    page = page_path(info)
    return sr.restart_brief(info, note=str(page) if leads(info) and page.is_file() else "", before=open_,
                            why="This machine or Herdr restarted and brought this chat back by itself%s. " % (
                                "; it stopped in the middle of a turn" if open_["cut"] else ""))


def back(since, argv):
    """Start the chat. Whatever fails before costs only the line or the turn, never the start."""
    began, said = time.monotonic(), ""
    with contextlib.suppress(Exception):  # Herdr uses a command once, and a second stop may come before the chat reports its own
        tell(since, argv, os.getcwd(), os.getpid(), TTY, os.environ["OSC7577_TOKEN"])
    try:
        turn()
        said = on_return(os.environ.get("HC_TERMINAL_ID", ""), argv[argv.index("--resume") + 1], float(since))
        how = "told" if said else "at rest"
    except Exception as why:  # noqa: BLE001
        how = type(why).__name__
    with contextlib.suppress(Exception):
        import orchestrator_log
        orchestrator_log.signal("tab-back", address=os.environ.get("HC_TERMINAL_ID", ""), how=how, seconds=round(time.monotonic() - began, 1))
    os.execvp(argv[0], [*argv, said] if said else argv)


# ------------------------------------------------------------------ the page of a lead
def pages():
    """Where the pages lie: the folder bin/item_sync.py shares."""
    import item_sync
    return Path(os.environ.get("AGENT_RESUME_NOTES") or item_sync.Note.pages("resume-notes"))


def page_path(info):
    labels = info.get("labels") or {}
    area = "" if labels.get("role") != "sub-orchestrator" else "-" + (labels.get("area") or labels.get("scope") or "area")
    return pages() / re.sub(r"[^\w.-]", "-", f"{labels.get('profile') or 'any'}-{labels.get('role')}{area}.md")


def head_of(text):
    """The `name: value` lines on top of a page."""
    return dict(line.split(": ", 1) for line in text.split("\n\n", 1)[0].splitlines() if ": " in line)


def return_note(path, cwd):
    """The return note this chat used last, "" without one. A chat names it from its folder or in full."""
    found = ""
    with open(path, encoding="utf-8", errors="replace") if path else contextlib.nullcontext(()) as lines:
        for line in lines:
            if "resume-rotate" in line and '"tool_use"' in line and '"type":"assistant"' in line.replace(" ", ""):
                found = next((str(p) for name in reversed(RETURN_NOTE.findall(line)) if (p := Path(cwd) / Path(name).expanduser()).is_file()), found)
    return found


def shared_page(role, scope, area, profile):
    """(its row in the shared database, what a lead that starts in its place reads). The one its machine changed last counts."""
    import config_db as db
    import record_sync
    key = "resume-notes/" + page_path(dict(labels=dict(role=role, scope=scope, area=area, profile=profile))).name
    rows = record_sync.ask(profile, db.login_for(profile, "hook"), "(select id, home, body from config.item where store = 'note' and not gone and key = "
                           f"{db.literal(key)} and home <> {db.literal(record_sync.me())} order by updated_at desc limit 1)")
    if not rows:
        raise SystemExit(f"tab_resume: no page of another machine for {key}: start it with a brief of its own")
    row = rows[0]
    return row, (f"You lead in place of a lead whose machine, {row['home']}, stays away. You do not have its chat: this is its page, with the end of "
                 "its return note. Its files and its uncommitted work are on that machine. Read the open tasks and the records of the project "
                 "first, set its watches again, and go on.\n\n" + row["body"]["text"])


def moved(profile, row, address):
    """Say on its page where it is led now: its machine reads that when it is back (tell_moved)."""
    import item_sync
    import record_sync
    item_sync.change(profile, row["id"], dict(text=f"moved: {address} on {record_sync.me()}\n" + row["body"]["text"]))


def tell_moved(pages, me):
    """A lead that came back while another one leads its area hears it, once."""
    import session_rotate as sr
    for page in pages:
        head = head_of(page.read_text(encoding="utf-8", errors="replace"))
        if head.get("moved") and head.get("machine") == me and not head["moved"].endswith(" told") and sr.detail(head.get("address", "-")).get("state") == "live":
            if sr.hc("send", head["address"], f"[from agent-roles] While this machine was away {head['moved']} took over your area. Send it what only you "
                     "know, start nothing new, and end when it has answered.", timeout=90).returncode == 0:
                page.write_text(page.read_text(encoding="utf-8").replace(f"moved: {head['moved']}", f"moved: {head['moved']} told", 1), encoding="utf-8")


def codex_chat(info):
    """Only the caller's live native thread, never a sibling's launch arguments or a saved page."""
    address, session = os.environ.get("HC_TERMINAL_ID", ""), os.environ.get("CODEX_THREAD_ID", "")
    if (not re.fullmatch(r"t[\w-]+", address) or info.get("address") != address or info.get("state") != "live"
            or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", session)):
        raise SystemExit("tab_resume: Codex must save its own live terminal with a native thread id")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
    paths = list((home / "sessions").glob(f"*/*/*/rollout-*{session}.jsonl"))
    if len(paths) != 1 or any(p.is_symlink() for p in (paths[0], *paths[0].parents)):
        raise SystemExit("tab_resume: no unique native Codex session metadata")
    try:
        with paths[0].open(encoding="utf-8") as source:
            meta = json.loads(source.readline())
        data = meta["payload"]
        cwd = data["cwd"]
        if (meta.get("type") != "session_meta" or data.get("id") != session or data.get("originator") != "codex-tui"
                or data.get("source") != "cli"
                or not isinstance(cwd, str) or not Path(cwd).is_absolute() or Path(cwd).resolve() != Path.cwd().resolve()
                or any(ord(c) < 32 or ord(c) == 127 for c in cwd)):
            raise ValueError("native metadata does not match")
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("tab_resume: Codex native metadata does not match this thread and folder") from None
    return session, cwd, [str(Path.home() / ".agents/bin/codex-launch.py"), "resume", session]


def codex_note(cwd, address):
    """The current return note at its exact local address, without following links."""
    path = Path(cwd) / ".context" / f"resume-rotate-{address}.md"
    if any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file():
        raise SystemExit("tab_resume: save this terminal's return note without symlinks first")
    return str(path)


def write_page(info, session, cwd, argv, *, codex=False):
    """No word of the chat stands in the head, and of its timers only when they run. The end of the return note is what the lead wrote for
    its successor. Written only when something changed, since each change goes to the shared database."""
    import atomic_file
    import record_sync
    import scheduled_tasks
    import session_rotate as sr
    labels, path = info.get("labels") or {}, page_path(info)
    if codex and any(p.is_symlink() for p in (path, *path.parents)):
        raise SystemExit("tab_resume: the saved page must not use symlinks")
    note = codex_note(cwd, info["address"]) if codex else return_note(sr.transcript(session), cwd)
    crons = [f"{t.get('cron')}{'' if t.get('recurring') else ' once'}" for t in ([] if codex else scheduled_tasks.load(Path(cwd)))
             if t.get("session") == session and t.get("status") == "pending"]
    head = dict(role=labels.get("role"), scope=labels.get("scope") or "project", area=labels.get("area") or "", profile=labels.get("profile") or "",
                machine=record_sync.me(), address=info["address"].split("/")[-1], chat=session, folder=cwd, command=json.dumps(argv),
                watches=", ".join((["five-minute observer"] if labels.get("role") == "orchestrator" else []) + crons), note=note)
    was = path.read_text(encoding="utf-8") if path.is_file() else ""
    if head_of(was).get("chat") == session:
        head["moved"] = head_of(was).get("moved")
    text = "\n".join(f"{k}: {v}" for k, v in head.items() if v) + "\n"
    if note:
        end = Path(note).read_text(encoding="utf-8", errors="replace")[-NOTE_END:]
        text += f"\n# The end of its return note\n\n{end if len(end) < NOTE_END else end.partition(chr(10))[2]}"
    if was == text:
        return False
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_file.write_text(path, text, mode=0o600)
    return True


def page_of(address):
    """Write the page of the lead in this terminal. Nobody types into its chat for it, and whoever has no page hears why."""
    import session_rotate as sr
    if "/" in address:
        raise SystemExit(f"tab_resume: run it on that machine, only there is it known which chat runs in {address}")
    info = sr.detail(address) if address else {}
    if not info:
        raise SystemExit(f"tab_resume: Herdr has no terminal {address or 'here'}")
    if not leads(info):
        raise SystemExit(f"tab_resume: {address} leads nothing, so it has no page")
    try:
        status = info.get("status") or {}
        agent = info.get("agent") or (status.get("app") if isinstance(status, dict) else "")
        codex = agent == "codex"
        if os.environ.get("CODEX_THREAD_ID") and address == os.environ.get("HC_TERMINAL_ID") and agent != "claude-code":
            if not codex:
                raise SystemExit("tab_resume: this terminal is not verified as Codex")
        session, cwd, argv = codex_chat(info) if codex else chat_of(info)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"tab_resume: this machine is too busy to say which chat runs in {address}, try again") from None
    if not session:
        raise SystemExit(f"tab_resume: there is no running chat of Claude Code in {address} that a page could name")
    print("written" if write_page(info, session, cwd, argv, codex=codex) else "no change")
    note = head_of(page_path(info).read_text(encoding="utf-8")).get("note")
    if note and (size := Path(note).stat().st_size) > NOTE_MAX:
        print(f"Its return note is {size // 1000} kB, and each change sends all of it to the shared database: keep what is needed to go on today, "
              f"under {NOTE_MAX // 1000} kB, with the path of the older part ({note})")


# ------------------------------------------------------------------ once after a start of Herdr
@contextlib.contextmanager
def alone(name, wait=True):
    """The file of this name, for one program at a time; the next one waits, or fails without `wait`."""
    import orchestrator_log
    path = Path(orchestrator_log.log_path()).parent / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        lock.seek(0)
        yield lock


def write_over(lock, text):
    lock.seek(0)
    lock.truncate()
    lock.write(text)


def first_after_start():
    """Start `pass` when this Herdr has had none yet."""
    import session_rotate as sr
    now = json.loads(sr.hc("server", "status", "--json", timeout=15).stdout)
    core = f"{now['core']['id']} {now['pid']} {round((time.time() * 1000 - now['uptime_ms']) / 60000)}"
    with alone("tab-start") as mark:
        had = mark.read()
        if had.rsplit(" ", 1)[0] == core.rsplit(" ", 1)[0] and abs(int(had.rsplit(" ", 1)[1]) - int(core.rsplit(" ", 1)[1])) < 2:
            return False
        write_over(mark, core)
    subprocess.Popen([sys.executable, str(HERE / "tab_resume.py"), "pass"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    return True


# ------------------------------------------------------------------ the keys of the other machines
def his_mac():
    """This is the Mac a person logs in to. A server and a Mac given to agents have no keychain that opens with his login."""
    import config_home
    return sys.platform == "darwin" and config_home.is_home()[0]


def keys():
    """{machine: the key files its row or Host block names, [] without one}. No machine is asked, so one that rests on his order is in it too."""
    import machine_allocator as alloc
    rows = [m for m in alloc.read_registry().get("machines", []) if m.get("ssh") and not m.get("local") and not alloc.is_ruled_out(m)]
    return {m.get("herdr") or m["name"]: alloc.ssh_keys(m) for m in rows}


ADD = ("/usr/bin/ssh-add", "--apple-use-keychain")
OPENS, SHUT, UNSEEN = "opens", "shut", "unseen"
# What Apple's ssh-add says once it has read the keychain and there is no passphrase in it, or a wrong one. Any other answer says nothing about what is
# in it: behind a locked screen it is "Unexpected keychain error while searching for an item: User interaction is not allowed" (31 Dec 2026, 14:06; the
# same key opened at 15:03 with the screen open). That day four agents took it for "he never stored it" and asked him for what was there since 10 Dec.
NOT_STORED = re.compile("Passphrase not found in the keychain|Could not unlock key with the passphrase retrieved from the keychain")


def in_agent(key):
    """The ssh agent holds this key. There it works behind a locked screen too, until the next restart."""
    return subprocess.run(["/usr/bin/ssh-add", "-T", f"{key}.pub"], stdin=subprocess.DEVNULL, capture_output=True, timeout=15).returncode == 0


def opens(key, agent=()):
    """OPENS: it needs nobody, since it has no passphrase or his keychain holds it, and it is in the ssh agent now. SHUT: ssh-add looked, and it is not
    stored. UNSEEN: it could not look. Without a terminal and without a window ssh-add asks nobody, and it stores only what somebody typed. Not
    `--apple-load-keychain`: that takes every key he ever stored, his private ones too, and an agent offers what it holds to each server."""
    done = subprocess.run([*agent, *ADD, "-vv", str(key)], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
                          start_new_session=True, env=dict(os.environ, SSH_ASKPASS_REQUIRE="never"))
    return OPENS if done.returncode == 0 else SHUT if NOT_STORED.search(done.stderr) else UNSEEN


def opens_after_a_restart(key):
    """The same in an agent of its own, which holds nothing, as after a restart, and ends with this question."""
    folder = tempfile.mkdtemp(prefix="keys-")
    try:
        return opens(key, ("/usr/bin/ssh-agent", "-a", f"{folder}/agent"))
    finally:
        shutil.rmtree(folder, ignore_errors=True)  # the agent takes its own socket away in the same moment


def verdict(files, ahead=False):
    """What stands for these key files now, or after the next restart. One that opens is enough."""
    said = set()
    for f in files:
        said.add(opens_after_a_restart(f) if ahead else OPENS if in_agent(f) else opens(f))
        if OPENS in said:
            return OPENS
    return SHUT if said == {SHUT} else UNSEEN


def shut(ahead=False):
    """({machine: what he does once}, [machines whose key could not be read now]). The first are only those where the keychain was read and does not
    hold it; `ahead`: or would not give it out after the next restart. Each key that opens is in the ssh agent then. No machine is asked."""
    waits, unseen = {}, []
    for name, files in keys().items() if his_mac() else ():
        if not files:
            continue
        do = (f"his keychain was read at {time.strftime('%H:%M')} and holds no passphrase that opens its key {files[0]}. Once, typed by him into ssh-add's own "
              f"question in a Terminal on this Mac: `{shlex.join([*ADD, str(files[0])])}`")
        now = verdict(files)
        if now == OPENS and ahead:
            now, do = verdict(files, ahead=True), "it works until the next restart only: " + do
        if now == SHUT:
            waits[name] = do
        elif now == UNSEEN:
            unseen.append(name)
    return waits, unseen


def away():
    """The machines whose login Herdr gave up on. It is asked on this machine alone."""
    import session_rotate as sr
    return [m["name"] for m in json.loads(sr.hc("machine", "ls", "--json", timeout=20).stdout or "{}").get("machines", []) if m.get("state") == "needs_login"]


def start_look():
    """Part of the five-minute look (bin/scheduled_tasks.py): one short read, and a program of its own only while a machine is away."""
    if his_mac() and (away() or asked()):  # a question that is out ends with the look that finds the key open
        subprocess.Popen([sys.executable, str(HERE / "tab_resume.py"), "look"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


def look():
    """A machine that dropped off, after a restart or later, gets its key and then its login, at each look until it is back. So it also comes back
    when his rest order for it ends or his screen opens, with nobody there. 31 Dec 2026: one was away from 05:13 to 15:00. It rested until 14:00,
    nothing tried again when that ended, and the screen was locked from 06:57 to 14:56."""
    import orchestrator_log
    try:
        with alone("tab-look", wait=False):
            waits, unseen = shut()  # also of one that rests: the screen may be locked when its rest ends
            tried = links(skip=[*waits, *unseen])
            gone = away()
            told = ask_him({n: why for n, why in waits.items() if n in gone}, unseen)
            orchestrator_log.signal("tab-look", away=gone, tried=tried, not_stored=sorted(waits), not_read=sorted(unseen), told=told)
    except BlockingIOError:
        pass  # the look before this one still runs


def asked():
    """{machine: the question that is out}, as ask_him left it."""
    with alone("tab-asked") as mark:
        return json.loads(mark.read() or "{}")


def ask_him(waits, unseen):
    """The config lead hears once what only he can type, and the one two-hour row keeps it (bin/machine_health.py). A question stays out while nobody
    could look again, and is over when the key opens. Returns the machines it went out for."""
    import agent_roles
    with alone("tab-asked") as mark:
        was = json.loads(mark.read() or "{}")
        out = {n: why for n, why in was.items() if n in waits or n in unseen}
        new = {n: why for n, why in waits.items() if n not in out}
        if new:
            line = "[from tab-resume] Away, and no saved key opens it. " + " ".join(f"{n}: {why}." for n, why in sorted(new.items()))
            try:
                sent = agent_roles.send(agent_roles.load(), agent_roles.SUB, str(HERE), line, scope="config", wake=False)[0] == 0
            except (Exception, SystemExit):  # noqa: BLE001 - nobody there yet: the next look says it
                sent = False
            new = new if sent else {}
        if {**out, **new} != was:
            write_over(mark, json.dumps({**out, **new}))
    return sorted(new)


def links(skip=()):
    """The machines whose login Herdr gave up on, logged in again. At a start it asks before the network or the key is there and then tries
    every ten minutes. `hc machine login` wants a terminal, so it gets one of its own; nobody types into it, and a machine that wants a
    password stays as it is. Not one that rests on his order, nor one of `skip`, whose key is not there."""
    import session_rotate as sr
    lost = [name for name in away() if name not in skip and not sr.left_alone(name)]
    for name in lost:
        sr.hc("run", "--rm", "--no-notify", "--timeout", "20", "--name", f"link-{name}"[:32], "hc", "machine", "login", name, timeout=40)
    return lost


def missing(pages, listed, me):
    """[(page's head, its old terminal)] of this machine's leads that the restart ended. One that somebody ended or closed is not missing."""
    gone = {t["address"]: t for t in listed if t.get("state") == "finished" and t.get("reason") == "stopped_by_restart"}
    heads = [head_of(p.read_text(encoding="utf-8", errors="replace")) for p in pages]
    return [(h, gone[h["address"]]) for h in heads if h.get("machine") == me and h.get("chat") and not h.get("moved") and h.get("address") in gone]


def start_lead(head, old):
    """The lead in a new terminal: its chat, its labels, under the one it was under, and its workers under it."""
    import agent_roles
    import session_rotate as sr
    labels = sr.detail(old["address"]).get("labels") or {k: head[k] for k in ("role", "scope", "area", "profile") if head.get(k)}
    live = agent_roles.find(agent_roles.load(), head["role"], profile=head.get("profile"), cwd=head["folder"], scope=head.get("scope", "project"),
                            area=head.get("area", ""))
    if live or open_chat(head["chat"]):
        return ""
    parent = old.get("parent") if sr.detail(old.get("parent") or "-").get("state") == "live" else None
    made = sr.hc("run", "--bg", "--keep", "--outlive-parent", "--name", old.get("name") or head["role"], "--cwd", head["folder"],
                 *(["--parent", parent] if parent else []), *(x for k, v in labels.items() for x in ("--label", f"{k}={v}")),
                 "--", str(HERE / "tab_resume.py"), "back", str(int(time.time()) - 86400), *json.loads(head["command"]))
    new = json.loads(made.stdout or "{}").get("address") or ""
    if new:
        agent_roles.repoint(old["address"], new)
    return new


def open_chat(session):
    """True while a Claude Code of this machine holds this chat: never a second one on the same."""
    import session_rotate as sr
    for home in [Path.home() / ".claude", *map(Path, sr.login_homes())]:
        for path in (home.expanduser() / "sessions").glob("*.json"):
            with contextlib.suppress(OSError, ValueError):
                if json.loads(path.read_text()).get("sessionId") == session and CLAUDE.match((seen(int(path.stem)) or [""] * 3)[2].strip()):
                    return True
    return False


def after_start(pauses=LINKS_S, leads_after=LEADS_AFTER_S):
    """One pass at a time: with two of them at once each missing lead would start twice. The later one finds it live."""
    import item_sync
    import orchestrator_log
    import record_sync
    import session_rotate as sr
    with alone("tab-pass"):
        if sr.left_alone():
            return 0
        began, looked, again, started, folder, no_key = time.monotonic(), False, set(), [], pages(), ()
        for pause in pauses:
            time.sleep(pause)
            with contextlib.suppress(OSError, ValueError, KeyError, subprocess.SubprocessError):
                waits, unseen = shut()  # first of all: he has just logged in, and some minutes later the screen may be locked
                no_key = [*waits, *unseen]
            with contextlib.suppress(OSError, ValueError, KeyError, subprocess.SubprocessError):
                again |= set(links(no_key))
            if time.monotonic() - began < leads_after:
                continue
            if not looked:
                looked = True
                for profile in item_sync.on_for():  # what another machine changed while this one was away
                    with contextlib.suppress(subprocess.TimeoutExpired):  # its leads start all the same
                        subprocess.run([sys.executable, str(HERE / "item_sync.py"), "run", profile], capture_output=True, timeout=120)
            started += filter(None, [start_lead(*one) for one in missing(sorted(folder.glob("*.md")), all_terminals(), record_sync.me())])
            tell_moved(sorted(folder.glob("*.md")), record_sync.me())
        orchestrator_log.signal("tab-pass", links=sorted(again), leads=started, no_key=sorted(no_key), seconds=round(time.monotonic() - began))
    with contextlib.suppress(OSError, ValueError, KeyError, subprocess.SubprocessError):
        if his_mac() and away():
            look()
    return 0


def main(argv=()):
    if argv[:1] == ["back"]:
        return back(argv[1], argv[2:])
    if argv[:1] == ["pass"]:
        return after_start()
    if argv[:1] == ["look"]:
        look()
        return 0
    if argv[:1] == ["key"]:
        print(verdict([Path(argv[1])]) if sys.platform == "darwin" else "")
        return 0
    if argv[:1] == ["ready"]:
        if not his_mac():
            print("not checked: only the Mac he logs in to has keys in a keychain")
            return 2
        waits, unseen = shut(ahead=True)
        unnamed = sorted(n for n, files in keys().items() if not files)
        said = [f"{n}: {why}" for n, why in sorted(waits.items())]
        said += [f"{n}: not checked yet, the keychain can't be read now, as behind a locked screen. Nothing is missing by that: ask again when it is open" for n in unseen]
        said += [f"{n}: not checked, neither its row nor ~/.ssh/config names a key for it" for n in unnamed]
        print("\n".join(said) or "every machine comes back by itself")
        return 1 if waits else 2 if unseen or unnamed else 0
    if argv[:1] == ["page"]:
        page_of((argv[1:] or [os.environ.get("HC_TERMINAL_ID", "")])[0])
        return 0
    if argv:
        print(__doc__)
        return 0 if argv[0] in ("-h", "--help") else 2
    told = {}
    try:
        told = json.load(sys.stdin)
        said = report(told)
    except Exception as why:  # noqa: BLE001 - a chat without this still works, it only comes back as a shell
        said = type(why).__name__
    if said:
        import orchestrator_log
        orchestrator_log.signal("tab-resume", said=said, reported=said == "reported", terminal=os.environ.get("HC_TERMINAL_ID"), source=told.get("source"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
