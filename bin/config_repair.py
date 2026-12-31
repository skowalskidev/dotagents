#!/usr/bin/env python3
"""The config repairs and improves itself: one queue of faults for all machines, one trial at a time, and a brake.

  config_repair.py fault <key> <what is wrong> [--known]   put a fault into the queue; the same key is one row until it is closed
  config_repair.py work [--dry-run]                        one pass (the hourly check calls it): start the repair of one fault, if it may
  config_repair.py work --again                            the look a pass that found no room asked for: does nothing before it is due
  config_repair.py trial start <trials/name.json>          begin a trial: its question, its measure, its end and the way back
  config_repair.py trial verdict                           end the trial that is due: kept, or taken back by a revert that lands
  config_repair.py brake                                   exit 1 and the reason when only repairs may land
  config_repair.py numbers                                 faults open, repaired, tried twice, hours to repair, plan room used

The queue is `task` rows of area `config-repair` in the config database (title = the key). Scripts come first: bin/config_checks.py repairs what
has a known safe repair, and only what still stands reaches this queue. A model starts for one fault at a time, on the home machine, when
  1. the watching is over: a whole day, and three different faults written down that it would have started on; seven days at most
     (state/config-repair/begun). Waiting rests on cases seen, not on days alone (sources: the line `mainstream` below),
  2. a login may pay: its meter is not at its stop, and its repairs of the last 7 days (for a further profile: repairs and
     nightly learning) used under 5 % of its week. The config's own login comes
     first, then the profiles in `configRepairLogins` of identity.local.json; each is counted for itself, and one that is not the config's
     own never gets a fault that names another profile's work,
  3. the fault was not tried twice. Two tries that failed give it to the config lead.
It lands nothing: a repair in files is a finished branch, which the nightly run or the next session lands through its own checks
(bin/nightly_landing.py). The live config Sub-orchestrator hears of it in one line, once per head
(state/config-repair/ready.json); with none live, or when the send fails, the next hourly pass tries again.
It never touches approvals, money, access, production, its own limits or running work, and posts nowhere else.

No room: on the hour a machine is often full. That pass leaves the time of its next look in state/config-repair/again.json, 10 minutes on;
the supervisor's pass (bin/supervisor.py, on the hook events) starts it when due, until one finds room or the next hourly check comes.
Such a look waits up to 8 minutes for a quiet moment: it is started beside the hooks that fill the machine for some seconds.
It holds no lock meanwhile. The threshold for room is the same at every look.

Brake: two changes taken back within 7 days (a revert on main, or a trial that harmed a KPI), or the settling week after a rebuild
(state/config-repair/settling holds its end), leave repairs only: no trial starts, and the nightly run is told. A human's order is not held.
A trial file: {"question", "measure": "kpi2.quality", "better": "lower|higher", "days": 7, "cases": 3, "commit": "<sha>", "back": "revert"}.
It is kept only when its measure got better and no KPI got worse past its target. Too few readings: once the same time again, then taken back.
It ends before its last day when the answer is clear: with `cases` readings, each one better (or worse) than every reading before the trial.
"uses": {"agent": "<name>", "least": 5} counts how often agents started the part; under that at the end it is taken back, nobody needs it.
A trial starts only when its measure has `cases` readings from the days before: without them no end could judge it.
Seams for tests: CONFIG_REPAIR_STATE, CONFIG_REPAIR_NOW.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import mmap
import os
from pathlib import Path
import re
import signal
import statistics
import subprocess
import sys
import time
import uuid

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import atomic_file  # noqa: E402
import machine_allocator  # noqa: E402

AREA = "config-repair"
ASK_ROWS = 500
SPACE = uuid.UUID("c0a1f0c8-9d9b-4b0e-8a3e-6f1f4f5b2d10")
WATCH_LEAST_D, WATCH_FAULTS = 1, 3
DAY, WATCH_D, WEEK_ROOM, TRIES, RUN_S, AGAIN = 86400, 7, 5.0, 2, 2700, "2 hours"
TELL_S = 3000  # a line that did not go out is tried at the next hourly pass, not at each look in between
LOOK_S, LOOKS_S = 600, 3600  # no room: look again this much later, for this long after the hourly pass
QUIET_S, READ_S = 480, 20  # such a look stays this long and reads the machine this often: its load goes from 9 to 45 within three minutes
HARMS, HARM_D = 2, 7
FIELDS = {"question", "measure", "better", "days", "cases", "commit", "back"}


class Stop(ValueError):
    pass


def now():
    return float(os.environ.get("CONFIG_REPAIR_NOW") or time.time())


def state():
    return Path(os.environ.get("CONFIG_REPAIR_STATE") or BIN.parent / "state" / "config-repair")


def read(name, empty):
    try:
        return json.loads((state() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty


def write(name, value):
    state().mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_file.write_text(state() / name, json.dumps(value, ensure_ascii=False, indent=1), mode=0o600)


def log(**row):
    state().mkdir(parents=True, exist_ok=True, mode=0o700)
    path, cut = state() / "runs.jsonl", False
    with contextlib.suppress(OSError), open(path, "rb") as had:  # no file yet, or an empty one
        had.seek(-1, os.SEEK_END)
        cut = had.read(1) != b"\n"
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as out:
        out.write("\n" * cut + json.dumps({"at": now(), **row}, ensure_ascii=False) + "\n")  # a cut row never takes the next one with it


def waits(why):
    """The hourly run throws its answer away, so why nothing started stood nowhere (28 Dec 2026: the machine was full). Numbers change
    each hour, so the same reason stands once until something else happens."""
    last = next(reversed(runs(WATCH_D)), {})
    if last.get("what") != "waits" or re.sub(r"[\d.]+", "#", last["why"]) != re.sub(r"[\d.]+", "#", why[:300]):
        log(what="waits", why=why[:300])


def torn(line, at, place):
    """The held share a cut line of runs.jsonl stands for, or None. It may have been the start row of a run (reserve), which
    then used the share: what the line no longer says counts as the most it can be, for every further login."""
    line = line.strip("\x00 ")
    start, seen = '{"at": N, "what": "hold"', re.sub(r'^\{"at": [\d.e+]*', '{"at": N', line)
    if not (seen.startswith(start) or start.startswith(seen)):
        return None
    said = [re.search(p, line) for p in (r'"at": ([\d.]+),', r'"login": "([^"]*)"', r'"hold": "([0-9a-f]{32})"')]
    return {"at": float(said[0][1]) if said[0] else at, "what": "hold", "login": said[1][1] if said[1] else "*",
            "hold": said[2][1] if said[2] else f"torn-{place}", "room": WEEK_ROOM}


def again_due():
    """True when a pass that found no room is due to look again."""
    return read("again.json", {}).get("at", now() + 1) <= now()


def runs(days):
    path, rows, cut = state() / "runs.jsonl", [], []
    try:
        text, written = path.read_text(encoding="utf-8", errors="replace"), path.stat().st_mtime
    except FileNotFoundError:  # only no file is no run: rows nobody can read are no fresh share, so that raises
        return []
    for n, line in enumerate(text.split("\n")):  # not splitlines: a row's own words may hold other line ends
        if line.strip():
            try:
                row = json.loads(line)
                row["at"] + 0
                rows.append(row)
            except (ValueError, KeyError, TypeError):
                cut.append((len(rows), line, n))
    for after, line, n in reversed(cut):
        if held := torn(line, rows[after]["at"] if after < len(rows) else written, n):
            rows.insert(after, held)
    return [r for r in rows if r["at"] >= now() - days * DAY]


def ask(verb, what, **values):
    """(exit code, answer) of the database of the profile this config belongs to."""
    import config_db as db
    try:
        return db.run(verb, what, values, limit=ASK_ROWS, cwd=str(BIN.parent))
    except (db.Away, db.Wrong, db.Refused, KeyError, OSError) as why:
        return 75, {"away": str(why)}


# ------------------------------------------------------------------ the queue
def slug(key):
    return re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:120]


def rows(**where):
    code, got = ask("read", "task", area=AREA, **where)
    return got["rows"] if not code else None


def known_rows(keys):
    """{key: its rows, without their long texts} of many faults, in one question: the hourly check asked once for each of a hundred, and that
    was the most this database was read for (30 Dec 2026). {} when it cannot say all, and then each is asked for itself."""
    titles = sorted({slug(key) for key in keys})
    code, got = ask("read", "task_known", area=AREA, title=titles) if titles else (75, {})
    if code or len(got["rows"]) >= ASK_ROWS:
        return {}
    return {title: [row for row in got["rows"] if row["title"] == title] for title in titles}


def fault(key, text, known=False, priority=3, there=None):
    """The id of the row of this fault, new or old; None while there is no database (bin/config_checks.py keeps its own row then).
    `there`: what known_rows() said a moment ago."""
    key = slug(key)
    had = rows(title=key) if there is None or key not in there else there[key]
    if had is None:
        return None
    for row in had:
        if row["status"] not in ("done", "dropped") or row["status"] == "dropped" and age_h(row["finished_at"]) < HARM_D * 24:
            return row["id"]  # one that two tries did not repair is not tried again for a week: its work row has an owner
    ident = str(uuid.uuid5(SPACE, f"{key}#{len(had)}"))  # the same on every machine, so two that see it at once make one row
    code, got = ask("do", "task_add", id=ident, title=key, body=text[:4000], area=AREA, priority=str(1 if had else 2 if known else priority), needs="{claude}")
    if code and "CF004" not in str(got):
        return None
    if had:
        log(what="came back", key=key, times=len(had))
    return ident


def end(row, outcome, status="done"):
    """Take the row and end it in one go; False when another holds it."""
    code, got = ask("do", "task_claim", id=row["id"], area=AREA, lease="5 minutes")
    if code or not got["rows"]:
        return False
    return not ask("do", "task_finish", id=row["id"], attempt=str(got["rows"][0]["attempt"]), outcome=outcome[:600], status=status)[0]


def gone(key, shown, seen_by="", there=None):
    """The reading is good again: the fault's row ends, whoever repaired it. A row of another machine ends by that machine's reading.
    True when it could not end now (it rests after a try, an agent holds it, the database is away): the caller asks again."""
    had = rows(title=slug(key)) if there is None or slug(key) not in there else there[slug(key)]
    left = had is None
    for row in had or []:
        if row["status"] not in ("open", "claimed") or not row["body"].startswith(seen_by):
            continue
        if end(row, shown):
            log(what="repaired", key=row["title"], hours=round(age_h(row["created_at"]), 1))
        else:
            left = True
    return left


def at_epoch(text):
    text = re.sub(r"\.\d+", "", str(text)).replace("Z", "+00:00")
    return dt.datetime.fromisoformat(re.sub(r"([+-]\d\d)$", r"\1:00", text)).timestamp()


def age_h(text):
    return max(0.0, (now() - at_epoch(text)) / 3600)


# ------------------------------------------------------------------ the brake
def reverts(days=HARM_D):
    done = subprocess.run(["git", "-C", str(BIN.parent), "log", "--first-parent", f"--since={int(now() - days * DAY)}", "--format=%h %s", "origin/main"],
                          capture_output=True, text=True, timeout=20)
    if done.returncode:
        raise Stop("main cannot be read: " + done.stderr.strip()[-200:])
    return [line for line in done.stdout.splitlines() if re.match(r"\w+ (?:revert\b|Revert \")", line) and was_live(line.split()[0])]


def was_live(sha):
    """Did main hold the change before the landing that takes it back? One undone inside its own branch never ran anywhere. Not known: yes."""
    def git(*words):
        return subprocess.run(["git", "-C", str(BIN.parent), *words], capture_output=True, text=True, timeout=20)
    named = re.search(r"This reverts commit ([0-9a-f]{7,40})", git("log", "-1", "--format=%B", sha).stdout)
    heads = git("reflog", "show", "--format=%H", "origin/main").stdout.split()
    if not named or not heads:
        return True
    before = next((h for h in heads if git("merge-base", "--is-ancestor", sha, h).returncode == 1), None)  # newest state of main without it
    return before is None or git("merge-base", "--is-ancestor", named[1], before).returncode != 1


def brake():
    """Why only repairs may land now, or ''. Unknown brakes: a change that nobody can judge is no improvement."""
    until = read("settling", 0)
    if now() < until:
        return f"settling until {time.strftime('%d %b %H:%M', time.localtime(until))}: repairs only"
    try:
        harmed = reverts() + [r["key"] for r in runs(HARM_D) if r.get("what") == "trial taken back" and r.get("harm")]
    except (Stop, OSError, subprocess.SubprocessError) as why:
        return f"unread: {why}"
    return f"{len(harmed)} changes were taken back in {HARM_D} days: repairs only until fewer than {HARMS} are left" if len(harmed) >= HARMS else ""


# ------------------------------------------------------------------ one repair
PROMPT = """You repair ONE fault of the agent config. No person is at the keyboard and nothing may ask one a question.

Fault `{key}`, open for {hours:.0f} h, try {attempt} of {tries}:
{text}

0. Read that check again first, fresh, on the machine the text starts with. Good there: change nothing, status "repaired", and `shown` is that
   reading with its time. You cannot read it there: go on with 1.
1. Find the cause: the check that names it is `bin/config_checks.py` (or the event it quotes). Read what it reads. Write the cause down first.
2. No cause after 20 minutes, or the repair is one of these: approvals, money, access, production, a guard, permissions, settings, the landing
   path, this program's own limits, another session's running work. Then change nothing and say so in the result.
3. Otherwise the smallest repair at its source: through `/sk:agent-config-update` in its own worktree `config-update/repair-{slug}`, the test of
   the part you touched once, a row for this fault in `contracts/past_faults.json`, then commit with its receipts and stop there. DON'T land, queue or push it: the nightly run or the next session does.
   A repair that only needs a command (a stopped job, a full folder of ours) needs no branch.
   You were given 2 GiB: a build, a suite or a browser runs only through `python3 ~/.agents/bin/local-capacity.py run --owner repair-{slug} -- <command>`.
4. Read the check again. A check you did not see turn good is not repaired; a finished branch is "branch ready".
Write {result} as JSON and stop: {{"status": "repaired" | "branch ready" | "not repaired", "cause": "<one line>", "shown": "<what shows it: commit and the reading>"}}
"""


def logins():
    """[(profile, folder of its Claude login)] that may pay for a repair, the config's own first."""
    import boundaries
    import nightly_learning as night
    own, known = night.own_login(), boundaries.profiles()
    listed = boundaries.identity().get("configRepairLogins")
    also = [name for name in listed if isinstance(name, str) and name in known and name != own[0]] if isinstance(listed, list) else []
    return [own, *((name, boundaries.login_home(name, "claude")) for name in also)]


def used_room(days=7, login=""):
    """Percent of this login's week that the repairs and the learning of these days used, at most: another session's use in the same minutes counts too.
    A try that names no login was paid by the config's own. A held row (reserve) counts until the row of its run replaces it; one
    cut before it named a login ("*", torn) counts for each further login."""
    own, rows = logins()[0][0], runs(days)
    closed = {r["hold"] for r in rows if r.get("hold") and r.get("what") != "hold"}
    return sum(max(0.0, r.get("room", 0.0)) for r in rows
               if (r.get("what") in ("try", "learning") or r.get("what") == "hold" and r["hold"] not in closed)
               and ((r.get("login") or own) == (login or own) or r.get("login") == "*" and (login or own) != own))


def fresh_week(folder):
    """The week window /usage gives now for the login in `folder` ('' the default), or None: no answer is no number."""
    import quota_resume as quota
    try:
        return quota.read_claude_meter(folder, unused=True).get("seven_day")  # `/usage`: no model turn
    except Exception:  # noqa: BLE001 - whatever kept it from answering, there is no reading
        return None


WEEKS = {}  # folder: (when, reading), of this process alone


def look_week(folder):
    """fresh_week, asked once in one look. The tool that answers takes half a GiB and the memory needs 30 seconds to come back, so a
    claim right after it found no room, each time (29 Dec 2026). As old as a meter may be when a task is taken (config_rooms.FRESH_S)."""
    import config_rooms
    at, week = WEEKS.get(folder, (0, None))
    if not week or not 0 <= now() - at < config_rooms.FRESH_S:
        at, week = now(), fresh_week(folder)
        WEEKS[folder] = at, week
    return week


def reserve(name, folder, what, key, fresh):
    """(why not, ticket): before an agent starts on a further login, all that is left of its share is written as held, under one
    lock: a run that is killed has counted, and a repair and the learning never both start on the last of it. The row the
    caller writes afterwards with the ticket's `hold` replaces it."""
    state().mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state() / "share.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if why := why_not(name, folder, fresh):
            return why, None
        ticket = {"hold": uuid.uuid4().hex, "room": round(WEEK_ROOM - used_room(login=name), 2)}
        log(what="hold", of=what, key=key, login=name, **ticket)
    return "", ticket


def taken(before, after, held):
    """(percent of the week a run took, marks) from its two fresh readings: at most, since another session's use counts too. A
    reading nobody got counts all that was held, never 0; a week that reset in between counts what the new one shows."""
    if not before or not after:
        return held, {"unread": True}
    if abs(after["resets_at"] - before["resets_at"]) > 120:
        return after["pct"], {"reset": True}
    return round(max(0.0, after["pct"] - before["pct"]), 1), {}


def meter(folder=None, fresh=None):
    """(why it is at its stop or cannot be read, percent of the week used). `fresh`: a week window read just now, over the one on file."""
    import quota_resume as quota
    folder = logins()[0][1] if folder is None else folder  # the login the repair agent starts on
    windows = {**quota.claude_windows(folder), **({"seven_day": fresh} if fresh else {})}
    stop = quota.soft_stop("claude", windows, folder=folder)
    week = (windows.get("seven_day") or {}).get("pct")
    if stop:
        return f"{stop[0]} is at {stop[1]:.0f} %", week
    return ("" if week is not None else "the meter cannot be read"), week


def why_not(name, folder, fresh=None):
    """Why this login pays nothing more for the config now, or '': its meter is at its stop or cannot be read, or what is counted
    for it (used_room) reached WEEK_ROOM percent of its week. The config's own learning is not counted."""
    used = used_room(login=name)
    return (meter(folder, fresh) if fresh else meter(folder))[0] or (f"repairs and learning of 7 days used {used:.1f} % of a week" if used >= WEEK_ROOM else "")


def payer(text=""):
    """((profile, folder) of the login that pays for this fault, ""), or (None, why none does)."""
    import boundaries
    import nightly_learning
    if fault := nightly_learning.identity_fault():
        return None, fault  # nobody can say whose login a folder is
    said = []
    for place, (name, folder) in enumerate(logins()):
        if place and text and boundaries.names_other(text, name):
            said.append(f"{name}: the fault names another profile's work")
            continue
        why = why_not(name, folder)
        if not why:
            return (name, folder), ""
        said.append(f"{name}: {why}" if name else why)
    return None, "; ".join(said)


def would_start():
    """The faults the watching wrote down, each once: a check by the hour must not make one fault count as many."""
    return {r["key"] for r in runs(WATCH_D + 1) if r.get("what") == "would start"}


def may_start():
    """Why no repair may start now, or ''."""
    import config_home
    if not config_home.is_home()[0]:
        return "the home machine repairs"
    if short := machine_allocator.share_short():
        return "the Mac is his first: " + short
    begun = read("begun", 0)
    if not begun:
        begun = now()
        write("begun", begun)
    if not payer()[0]:
        return payer()[1]
    seen = len(would_start())
    if now() < begun + (WATCH_LEAST_D if seen >= WATCH_FAULTS else WATCH_D) * DAY:
        return f"watching: {seen} of {WATCH_FAULTS} different faults seen, a day at least and until {time.strftime('%d %b', time.localtime(begun + WATCH_D * DAY))} at most"
    return ""


def start_agent(prompt, folder, login=None):
    import nightly_learning as night
    with (folder / "agent.log").open("w") as out:
        proc = subprocess.Popen(night.agent_command(prompt), cwd=str(BIN.parent), env=night.agent_env(login), stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            return proc.wait(timeout=RUN_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):  # it ended at that moment: its run counts, and an error here would give the share back
                os.killpg(proc.pid, signal.SIGTERM)
            return proc.wait()


def git_says(*words):
    return subprocess.run(["git", "-C", str(BIN.parent), *words], capture_output=True, text=True, timeout=20)


def ready(key, said):
    """Keep what the config lead has to hear about a finished branch. The text is made once: a send still under way is known by its words."""
    branch = f"config-update/repair-{slug(key)[:40]}"
    try:
        head = git_says("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").stdout.strip() or "no commit found under that name"
    except (OSError, subprocess.SubprocessError):
        head = "commit not read"
    had = read("ready.json", {})
    had = had if isinstance(had, dict) else {}
    if not isinstance(had.get(branch), dict) or had[branch].get("head") != head:
        line = (f"[from config-repair] Branch ready, not landed: {branch} at {head[:12] if re.fullmatch('[0-9a-f]{40}', head) else head}. "
                f"Fault {key}: {str(said.get('cause', ''))[:300]} | Its check: {str(said.get('shown', ''))[:400]} | Please read its diff and land it; else the nightly run does.")
        write("ready.json", {**had, branch: {"key": key, "head": head, "text": " ".join(line.split())}})


def tell_ready():
    """One line per finished branch to the live config lead. A message that cannot go out never ends a repair run: agent_roles ends with
    SystemExit when hc does not answer, so that is caught too."""
    try:
        had = read("ready.json", {})
        rows_ = {b: r for b, r in had.items() if isinstance(r, dict)} if isinstance(had, dict) else {}
        for branch, row in list(rows_.items()):
            if re.fullmatch("[0-9a-f]{40}", row.get("head", "")) and (
                    git_says("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 1
                    or git_says("merge-base", "--is-ancestor", row["head"], "origin/main").returncode == 0):
                del rows_[branch]  # landed or taken away: nothing left to say
            elif not row.get("told") and now() - row.get("tried", 0) >= TELL_S:
                row["tried"], row["answer"] = now(), tell_lead(row["text"])
                if not row["answer"]:
                    row["told"] = now()
                write("ready.json", rows_)  # at once: what comes after it may fail, and a line that went out is not said again
                if not row["answer"]:
                    log(what="told", key=row["key"], branch=branch, head=row["head"][:12])
        if rows_ != had:
            write("ready.json", rows_)
    except (Exception, SystemExit) as why:
        print(f"config-repair: the config lead was not told: {type(why).__name__}: {str(why)[:200]}", file=sys.stderr)


def tell_lead(text):
    """'' when the live config Sub-orchestrator has the text, else why not. It is looked up now, and nobody is started for it."""
    try:
        import agent_roles
        roles = agent_roles.load()
        if not agent_roles.find(roles, agent_roles.SUB, cwd=str(BIN.parent), scope="config"):
            return "no config Sub-orchestrator is live"  # send() would make a new fault of the text on a machine that is not the home
        code, line = agent_roles.send(roles, agent_roles.SUB, str(BIN.parent), text, scope="config", wake=False)
        return "" if code in (0, agent_roles.KEPT) else str(line)[:300]
    except (Exception, SystemExit) as why:
        return f"{type(why).__name__}: {str(why)[:300]}"




def quiet_look(sleep=time.sleep, clock=time.monotonic, ends=None, first=0):
    """True at the first reading of this machine that has room, when a look is due. It holds no lock and has read nothing yet, so the pass
    after it judges everything afresh and the hourly pass is never shut out. The next look is written first: one look waits at a time, and
    one that dies loses no other. An hourly pass meanwhile has taken over."""
    import config_rooms
    asked = read("again.json", {})
    if not again_due():
        return False
    until = asked.get("until", 0)
    mine = {"at": now() + (LOOK_S if now() + LOOK_S < until else DAY), "until": until}
    write("again.json", mine)
    if first:  # only now: while the file says "due", a supervisor's pass starts a second look
        sleep(first)
    ends = clock() + QUIET_S if ends is None else ends
    while True:
        if clock() >= ends:  # one look, however often its claim is refused
            return False
        with contextlib.suppress(Exception):  # a reading that fails is no room
            if config_rooms.machine_room()["free"]:
                break
        if clock() + READ_S >= ends:
            return False
        sleep(READ_S)
    if read("again.json", {}) != mine:
        return False
    write("again.json", {"at": now(), "until": until})
    return True


def next_look(until, after=LOOK_S):
    """The next look stands `after` seconds from now while the hour of `until` lasts; else none does."""
    if now() + after < until:
        write("again.json", {"at": now() + after, "until": until})
    else:
        (state() / "again.json").unlink(missing_ok=True)


def work(dry=False, start=start_agent, again=False):
    """One line that says what this pass did. `again`: the look a pass without room asked for, which keeps that pass's end."""
    if again and not again_due():
        return "no look is due"
    until = read("again.json", {}).get("until", 0) if again else now() + LOOKS_S
    if not dry:
        next_look(until)  # it stands while the database is away or something raises; an answer below takes it back
        tell_ready()
    try:
        runs(WATCH_D)
    except OSError as exc:
        return f"not now: the run rows cannot be read ({type(exc).__name__})"
    waiting = []
    there = rows(status="open")
    if there is None:
        waits("the database gave no answer")
    for row in there or []:
        if row["attempt"] < TRIES:
            waiting.append(row)
        elif end(row, f"{TRIES} tries did not repair it", "dropped"):
            log(what="given up", key=row["title"])
            import obligations
            obligations.store_add(BIN.parent, {"t": "open", "id": f"repair-{row['title'][:80]}", "source": "config-repair", "owner": "config", "pr": "",
                                               "item": f"{TRIES} tries did not repair: {row['body']}"[:600], "next": "find the cause; what was tried stands in state/config-repair/runs"})
    if there is not None and not dry:
        next_look(0)
    if not waiting:
        return "no fault waits" if there is not None else "the database gave no answer"
    # A fault that was tried rests for some hours and the database gives it to nobody then. It must not hold the turn of the others.
    due = [r for r in waiting if at_epoch(r["not_before"]) <= now()]
    if not due:
        ends = min(at_epoch(r["not_before"]) for r in waiting)
        why = f"no fault is due: the first rests until {time.strftime('%d %b %H:%M', time.localtime(ends))}"
        if not dry:
            waits(why)
            next_look(until, max(1, ends - now()))  # a rest that ends within the hour does not wait for the next hour
        return f"{len(waiting)} faults wait: {why}"
    waiting = due
    why = may_start()
    pays = {r["id"]: payer(f"{r['title']} {r['body']}") for r in waiting} if not why else {}
    if pays and not any(who for who, _ in pays.values()):
        why = next(iter(pays.values()))[1]
    waiting = [r for r in waiting if why or pays[r["id"]][0]]
    first = min(waiting, key=lambda r: (why.startswith("watching") and r["title"] in would_start(), r["priority"], r["created_at"]))
    if why or dry:
        if why.startswith("watching") and not dry and first["title"] not in would_start():
            log(what="would start", key=first["title"])
        elif why and not dry and not why.startswith("watching"):
            waits(why)
        return f"{len(waiting)} faults wait, first {first['title']}: {why or 'may start'}"
    import config_rooms
    login, home = pays[first["id"]][0]
    held, week = None, None
    if login != logins()[0][0]:  # a further login: its share is held before anything starts
        week = look_week(home)
        no, held = reserve(login, home, "try", first["title"], week) if week else ("its limit cannot be read now", None)
        if no:
            waits(f"{login}: {no}")
            return f"{len(waiting)} faults wait: {login}: {no}"
    release = lambda: held and log(what="released", login=login, hold=held["hold"])  # noqa: E731 - nothing started
    try:
        next_look(until)
        code, got = config_rooms.take("claude", area=AREA, lease="1 hour", cwd=str(BIN.parent), ident=first["id"], home=home)
    except BaseException:
        release()
        raise
    if code:
        release()
        waits(str(got.get("why") or got))
        next_look(until, 0 if again and got.get("machine_only") else LOOK_S)  # the room went between two readings: the same look goes on
        return f"{len(waiting)} faults wait: {got.get('why') or got}"
    next_look(0)
    task = got["task"]
    try:
        folder = state() / "runs" / f"{time.strftime('%Y%m%dT%H%M%S')}-{slug(task['title'])[:40]}-{task['attempt']}"
        folder.mkdir(parents=True, mode=0o700)
        prompt, result = folder / "prompt.md", folder / "result.json"
        prompt.write_text(PROMPT.format(key=task["title"], hours=age_h(task["created_at"]), attempt=task["attempt"], tries=TRIES, text=task["body"], slug=slug(task["title"])[:40], result=result))
        before = meter(home)[1] or 0
        WEEKS.clear()  # what this agent uses is in no earlier reading
        start(prompt, folder, home)
    except Exception as exc:
        if isinstance(exc, OSError):  # the agent never ran; after any other end it may have used the share, which stays held
            release()
        ask("do", "task_release", id=task["id"], attempt=str(task["attempt"]), not_before=stamp(now() + 2 * 3600))
        raise
    said = {}
    with contextlib.suppress(OSError, ValueError):
        said = json.loads(result.read_text(encoding="utf-8"))
    done = said.get("status") == "repaired"
    room, marks = taken(week, fresh_week(home), held["room"]) if held else (round((meter(home)[1] or before) - before, 1), {})
    log(what="try", key=task["title"], attempt=task["attempt"], result=said.get("status", "no result"), login=login, room=room,
        cause=str(said.get("cause", ""))[:300], **marks, **({"hold": held["hold"]} if held else {}))
    import orchestrator_log
    orchestrator_log.signal("config-repair-try", unsaid=int(not said))
    if done:
        ask("do", "task_finish", id=task["id"], attempt=str(task["attempt"]), outcome=f"{said.get('cause', '')}; {said.get('shown', '')}"[:600])
    else:
        ask("do", "task_release", id=task["id"], attempt=str(task["attempt"]), not_before=stamp(now() + (30 if said.get("status") == "branch ready" else 2) * 3600))
    if said.get("status") == "branch ready":
        try:
            ready(task["title"], said)
        except (OSError, ValueError) as exc:  # the branch stands, and the nightly run finds it by its name
            print(f"config-repair: the finished branch was not noted: {type(exc).__name__}", file=sys.stderr)
        tell_ready()
    return f"{task['title']}: {said.get('status', 'no result')}"


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


# ------------------------------------------------------------------ one trial
def trial_file(slug_):
    path = BIN.parent / "trials" / f"{slug_}.json"
    got = json.loads(path.read_text(encoding="utf-8"))
    if lacks := FIELDS - got.keys():
        raise Stop(f"{path.name} lacks {', '.join(sorted(lacks))}")
    if got["better"] not in ("lower", "higher") or got["back"] != "revert" or not re.fullmatch(r"[0-9a-f]{40}", got["commit"]):
        raise Stop(f"{path.name}: better is lower or higher, back is revert, commit is a full id")
    return got


def running():
    code, got = ask("read", "trial")
    if code:
        raise Stop(f"the database gave no answer: {got}")
    return next((t for t in got["rows"] if t["outcome"] is None), None)


def trial_start(path):
    name = Path(path).stem
    got = trial_file(name)
    if why := brake():
        raise Stop(why)
    if now_on := running():
        raise Stop(f"{now_on['slug']} is still running: one trial at a time")
    if len(old := readings(got["measure"], now() - got["days"] * DAY, now())) < got["cases"]:
        raise Stop(f"{got['measure']} has {len(old)} readings in the {got['days']} days before, {got['cases']} are needed: nothing could judge the trial")
    code, answer = ask("add", "trial", slug=name, commit_sha=got["commit"], ends_at=stamp(now() + got["days"] * DAY))
    if code:
        raise Stop(str(answer))
    log(what="trial started", key=name)
    return f"{name} runs {got['days']} days: {got['question']}"


def readings(measure, since, until):
    code, got = ask("read", "kpi_reading", kpi=measure)
    if code:
        raise Stop(f"no readings: {got}")
    return [float(r["value"]) for r in got["rows"] if since <= at_epoch(r["measured_at"]) < until]


def clear(got, began, ended):
    """Is the answer clear before the last day? Every reading of the trial on one side of every reading before it, for its measure or for a KPI
    that then misses its target. Three against seven do that by chance once in 120 times (rank test); less than clear runs to its last day."""
    import kpi
    for number, name in [(None, got["measure"]), *((n, f"kpi{n}.{k}") for n, k in enumerate(kpi.TEN, 1))]:
        old, new = readings(name, began - 7 * DAY, began), readings(name, began, ended)
        if len(new) < got["cases"] or len(old) < 5:
            continue
        lower, higher = max(new) < min(old), min(new) > max(old)
        if number is None and (lower or higher):
            return True
        if number and (lower if kpi.DAY_TARGETS[number][1] else higher):
            target, up = kpi.DAY_TARGETS[number][:2]
            if (max(new) < target) if up else (min(new) > target):
                return True
    return False


def uses(got, since):
    """How often agents started the part on trial, or None when the trial names none. The part is new, so every start counts."""
    named = got.get("uses")
    if not named:
        return None
    start, count = re.compile(rb'"subagent_type": ?"%s"' % re.escape(named["agent"]).encode()), 0
    for chat in Path.home().glob(".claude*/projects/**/*.jsonl"):
        with contextlib.suppress(OSError, ValueError):  # gone meanwhile, or empty
            if chat.stat().st_mtime >= since:
                with chat.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as text:
                    count += len(start.findall(text))
    return count


def judge(got, began, ended):
    """(keep, why, harm). Harm: a KPI is worse than in the days before and past its target."""
    import kpi
    before, during = readings(got["measure"], began - got["days"] * DAY, began), readings(got["measure"], began, ended)
    for number, name in enumerate(kpi.TEN, 1):
        was, is_ = readings(f"kpi{number}.{name}", began - 7 * DAY, began), readings(f"kpi{number}.{name}", began, ended)
        target, up = kpi.DAY_TARGETS[number][:2]
        if was and is_ and f"kpi{number}.{name}" != got["measure"]:
            a, b = statistics.mean(was), statistics.mean(is_)
            if (b < a and b < target) if up else (b > a and b > target):
                return False, f"{name} got worse: {a:.3g} to {b:.3g}", True
    if len(during) < got["cases"] or not before:
        return None, f"{len(before)} readings before and {len(during)} during it: {got['cases']} are needed", False
    a, b = statistics.mean(before), statistics.mean(during)
    better = b < a if got["better"] == "lower" else b > a
    return better, f"{got['measure']} {a:.3g} before, {b:.3g} during it", not better and a != b


def take_back(name, got, land=True):
    """A branch that reverts the trial's commit, handed to the normal landing."""
    root, branch = BIN.parent, f"config-update/back-{name}"
    place = root / ".claude" / "worktrees" / f"config-update-back-{name}"

    def git(*args, cwd=root):
        done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=60)
        if done.returncode:
            raise Stop(f"git {args[0]}: {done.stderr.strip()[-300:]}")
        return done.stdout.strip()
    git("fetch", "-q", "origin")
    git("worktree", "add", "-q", str(place), "-b", branch, "origin/main")
    git("revert", "--no-edit", *(["-m", "1"] if len(git("rev-list", "--parents", "-n", "1", got["commit"]).split()) > 2 else []), got["commit"], cwd=place)
    if land:
        fault(f"trial-back-{name}", f"The trial {name} did not hold. Its revert waits in {place} on {branch}: add the receipts and land it.", known=True)
    return branch


def trial_verdict(revert=take_back):
    row = running()
    if not row:
        return "no trial is running"
    got, began = trial_file(row["slug"]), at_epoch(row["created_at"])
    used, left = uses(got, began), at_epoch(row["ends_at"]) - now()
    enough = used is None or used >= got["uses"]["least"]
    if left > 0 and not (enough and clear(got, began, now())):
        return f"{row['slug']} runs {left / DAY:.1f} more days at most" + ("" if used is None else f", used {used} of {got['uses']['least']} times")
    keep, why, harm = judge(got, began, now())
    if not enough and not harm:
        keep, why = False, f"used {used} times, {got['uses']['least']} are needed: nobody needs it"
    if keep is None and now() < at_epoch(row["ends_at"]) + got["days"] * DAY:
        return f"{row['slug']}: {why}; it runs on until {time.strftime('%d %b', time.localtime(at_epoch(row['ends_at']) + got['days'] * DAY))}"
    if not keep:
        revert(row["slug"], got)
    ask("do", "trial_end", slug=row["slug"], outcome="kept" if keep else "taken_back")
    log(what="trial kept" if keep else "trial taken back", key=row["slug"], why=why, harm=bool(harm))
    return f"{row['slug']} {'kept' if keep else 'taken back'}: {why}"


# ------------------------------------------------------------------ numbers
def numbers():
    all_rows = rows()
    if all_rows is None:
        return "repairs: unread (no database)"
    week = [r for r in all_rows if r["finished_at"] and age_h(r["finished_at"]) <= 7 * 24]
    hours = [age_h(r["created_at"]) - age_h(r["finished_at"]) for r in week]
    said = f"repairs: {sum(r['status'] in ('open', 'claimed') for r in all_rows)} open, {sum(r['status'] == 'waiting' for r in all_rows)} with the config lead, {len(week)} done in 7 days"
    said += f", {statistics.median(hours):.1f} h each in the middle" if hours else ""
    held = brake()
    paid = ", ".join(f"{used_room(login=name):.1f} % of a week" + (f" of {name}" if name else "") for name, _ in logins())
    return said + f", {paid} used" + (f"; brake: {held}" if held else "")


def nightly():
    try:
        return trial_verdict() + "; " + numbers()
    except (Stop, OSError, ValueError, KeyError, subprocess.SubprocessError) as why:
        return f"FAILED {type(why).__name__}: {str(why)[:200]}"


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="word", required=True)
    one = sub.add_parser("fault")
    one.add_argument("key")
    one.add_argument("text")
    one.add_argument("--known", action="store_true")
    one = sub.add_parser("work")
    one.add_argument("--dry-run", action="store_true")
    one.add_argument("--again", action="store_true")
    one = sub.add_parser("trial")
    one.add_argument("what", choices=("start", "verdict"))
    one.add_argument("file", nargs="?")
    sub.add_parser("brake")
    sub.add_parser("numbers")
    a = p.parse_args(argv)
    try:
        if a.word == "fault":
            got = fault(a.key, a.text, a.known)
            print(got or "no database answered: nothing kept")
            return 0 if got else 75
        if a.word == "work":
            looks, ends = a.again and not a.dry_run, time.monotonic() + QUIET_S
            if looks and not quiet_look(ends=ends):
                print("no look is due, or the machine stayed full")
                return 0
            state().mkdir(parents=True, exist_ok=True, mode=0o700)
            while True:
                with (state() / "lock").open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        print("a repair is already running")
                        return 0
                    print(work(a.dry_run, again=a.again))
                if not (looks and again_due()):
                    return 0
                if not quiet_look(ends=ends, first=READ_S):
                    return 0
        elif a.word == "trial":
            if a.what == "start" and not a.file:
                p.error("trial start needs its file")
            print(trial_start(a.file) if a.what == "start" else trial_verdict())
        elif a.word == "brake":
            why = brake()
            print(why or "no brake: a trial may start")
            return 1 if why else 0
        else:
            print(numbers())
        return 0
    except (Stop, OSError, KeyError) as why:
        print(f"config-repair: {why}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
