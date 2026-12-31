#!/usr/bin/env python3
"""One look at the health of the config on this machine: every watcher's own reading, side by side, by script. What has a known safe
repair is repaired, and what stays wrong becomes a row of open work.

  config_checks.py run [--json]      run every check that belongs here, keep the result, print what is red or unknown
  config_checks.py status [--json]   the last result, no check runs
  config_checks.py list              each check, where it runs and the command it calls
  config_checks.py starts            what starts each wish that is live by itself, and when each starter last ran

It asks no model itself and installs no timer. Each check calls a reading that a part already has; CHECKS and REPAIRS below are the whole list of
commands this program can start. A repair runs when a second reading still shows the fault, at most once in 6 h, and the check is read again.
What is still wrong an hour after it turned up opens one row for this check and machine in the config's open work, owner `config`; the first
good reading closes it. Refused actions open one row a chat, which no reading closes unless the same part ran there later. A check answers
  ok       it was read and nothing is wrong
  red      it was read and these things are wrong
  unknown  it failed, ran too long, or came back empty or unreadable. Never counted as ok, and no reason to do anything.
  skip     it does not belong here (another machine's job, no database), with the reason
Where: `each` machine looks at itself; `home` reads records only the home machine has; `once` runs on one machine per
profile and hour, whichever takes the turn in the database (supabase/migrations/0005_turns.sql).

The result lies in state/checks: last.json, and changes.jsonl with a line for each thing that turned up or went away.
With a config database, a count that changed (or is a day old) also goes there as kpi_reading `check.<name>.<machine>`;
while the database is away the checks run on and the writes wait (bin/config_db.py).
Exit 0 it ran, whatever it found; 75 another run is on, or nothing was ever run.
Seams for tests: AGENT_CHECKS_STATE, AGENT_CHECKS_NOW.
"""
import argparse
import concurrent.futures
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import atomic_file  # noqa: E402

EACH_S, ALL_S, TURN = 25, 50, "config-checks"
KEEP_CHANGES, SHOWN = 2000, 5
ELSEWHERE = "another machine has the turn, or did it this hour"
AWAY_S = 86400  # a database that has not answered this long is one finding, whatever the reason: paused, refused, unreachable
STANDS_S, AGAIN_S, REPAIR_S, REFUSED_D = 3000, 6 * 3600, 120, 3
NIGHT_LATE_H, FLEET_LATE_H, FLOOR = 36, 26, 0.15
NODE_LIST = "https://raw.githubusercontent.com/nodejs/Release/main/schedule.json"
RENEW_D, WITH_D, QUARTER_D, SLOW_ROLE = 7, 30, 90, 5
NO_FAULT = {"machines", "refused", "leftovers", "roles", "node", "memories", "quota-readings"}  # work for a person's lead or with rows of its own, nothing in the config to repair


class Unknown(Exception):
    """The reading says nothing. Its text is the reason."""


class Skip(Exception):
    """The reading says the check does not belong here now. Its text is the reason."""


def now():
    return float(os.environ.get("AGENT_CHECKS_NOW") or time.time())


def state():
    return Path(os.environ.get("AGENT_CHECKS_STATE") or BIN.parent / "state" / "checks")


def machine():
    return re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().split(".")[0].lower()).strip("-") or "machine"


# --- readers: the output of one command -> [(key, what is wrong)] -------------------------------------------------------

def data(text, kind):
    """The JSON a command printed. Empty or another shape than expected is unknown, never 'nothing wrong'."""
    try:
        got = json.loads(text)
    except ValueError:
        raise Unknown("no JSON came back")
    if not isinstance(got, kind):
        raise Unknown(f"expected a {kind.__name__}")
    return got


def need(row, *names):
    lost = [n for n in names if n not in row]
    if lost:
        raise Unknown(f"no {', '.join(lost)} in the answer")
    return [row[n] for n in names]


def broken_parts(text):
    parts, at = need(data(text, dict), "parts", "scannedAt")
    late = (now() - (at if isinstance(at, (int, float)) else iso(at))) / 3600
    old = [("late", f"the last scan of the parts is {late:.0f} h old")] if late > FLEET_LATE_H else []
    return old + [(key, f"{key}: {p['why']}"[:200]) for key, p in parts.items()]


def stale_tasks(text):
    items, _ = need(data(text, dict), "items", "ts")
    return [(i["task"], f"background task {i['task']} is stale for {i['age_min'] / 60:.0f} h") for i in items]


def leftovers(text):
    """`obligations.py dropped`: parts of his messages with no living owner, or a day without movement. The nightly run gives each an owner."""
    found = re.search(r"^parts without an owner or movement: (\d+)$", text, re.M)
    dated = re.search(r"^parts dated by a living owner: (\d+)$", text, re.M)
    if not found:
        raise Unknown("no count of the parts nobody holds")
    if not dated:
        raise Unknown('no count of the parts with dated holds')
    n = int(found[1])
    return [("leftovers", f"{n} parts of his messages have no living owner or did not move for a day and {int(dated[1])} dated beside them")] if n else []


def roles():
    """A role that answers late: its next item belongs to somebody else (python3 bin/work_queue.py check names who has room)."""
    import work_queue
    got, _, unread = work_queue.role_counts(24)
    if unread:
        raise Unknown(unread[0])
    return [(f"role {who.split()[0]}", f"{who.split()[0]} answered {r['slow']} of {r['messages']} messages late, {r['unanswered']} still wait: give its next item to another")
            for who, r in got.items() if r["slow"] >= SLOW_ROLE]


def night_run(text):
    got = data(text, dict)
    last, waiting = need(got, "lastSuccess", "pending")
    out, slo, lag, last_round = [], got.get("slo") or {}, (got.get("lag") or {}).get("lagDays", 0), got.get("databaseRound") or {}
    if got.get("installed"):
        hours = (now() - last_round["at"]) / 3600 if last_round else None
        if hours is None or hours > NIGHT_LATE_H:
            out.append(("step", "no nightly database round is on record" if hours is None else f"the last nightly database round is {hours:.0f} h old"))
        elif last_round["failed"]:
            out.append(("step", f"a step of the last nightly database round failed: {', '.join(last_round['failed'])}"))
    age = (now() - iso(last)) / 3600 if last else None
    if age is None or age > NIGHT_LATE_H:
        out.append(("late", "the night run never finished" if age is None else f"the last good night run is {age:.0f} h old"))
    for name, of in (got.get("profiles") or {}).items():  # each further login has its own night (bin/nightly_learning.py passes)
        since = of.get("lastSuccess") or of.get("startedAt")
        if since and (now() - iso(since)) / 3600 > NIGHT_LATE_H:
            why = (of.get("lastSkip") or {}).get("why")
            out.append((f"late {name}", f"the last good night run of the {name} chats is {(now() - iso(since)) / 3600:.0f} h old" + (f": {why}" if why else "")))
    if waiting > slo.get("pending", 0) or slo and lag > slo["lagDays"]:  # the chats of a day wait for its night: that is no fault
        out.append(("waiting", f"{waiting} batches wait for the night run, the oldest chat for {lag} days"))
    return out


def iso(text):
    import datetime as dt
    try:
        return dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        raise Unknown(f"no time: {str(text)[:40]}")


def outcome_words(row, limit):
    """The promise of a config landing; of any other project only that there is one, since this record belongs to the config alone."""
    import outcome_verification as ov
    ours = Path(os.environ.get("AGENT_HOME") or Path.home() / ".agents").resolve()
    return " ".join(str(row.get("outcome") or row["id"]).split())[:limit] if ov.repo_of(row) == ours else "a landing of another project"


def past_outcomes(text):
    rows, = need(data(text, dict), "rows")
    return [(r["id"], f"no reading since {r.get('firstDue') or r.get('date')}: {outcome_words(r, 120)}") for r in rows]


def fleet(text):
    at, rows = need(data(text, dict), "at", "findings")
    late = (now() - float(at)) / 3600
    old = [("late", f"the last look at the machines is {late:.0f} h old")] if late > FLEET_LATE_H else []
    return old + [(f"{r['machine']}:{r['kind']}", f"{r['machine']}: {r['evidence'][:160]}") for r in rows]


def landing(text):
    rows = data(text, list)
    return [(r["branch"], f"{r['branch']} waits {r['waiting_min'] / 60:.0f} h to land: {r['state'][:120]}") for r in rows]


def current(text):
    got = re.search(r"\((\d+) behind origin/main\)", text)
    if not got:
        raise Unknown("no count of commits behind")
    return [("behind", f"{got[1]} commits behind origin/main")] if int(got[1]) else []


def database(text):
    lines = text.splitlines()
    if not lines or not lines[-1].startswith("config-db: "):
        raise Unknown("the database check did not finish")
    return [(line[6:].split(": ")[0] + ":" + line[6:].split(": ")[1] if line.count(": ") > 1 else line[6:], line[6:][:200])
            for line in lines if line.startswith("FAIL  ")]


def file_rows():
    import item_sync
    return [(name, f"{n} rows of {name} (queue, promises, lists, notes) stand only in files of this machine: item_sync.py on {name}")
            for name, n in item_sync.left_behind().items()]


def logins(text):
    """One message for one sitting: it comes 7 days before the first end and names all that end within 30. At 30 days it was red on every machine
    for good, since a Claude login lasts about four weeks (bin/login_ends.py), and a real end was overlooked (31 Dec 2026)."""
    rows, lost = need(data(text, dict), "logins", "lost")
    left = sorted(((iso(r["ends"]) - now()) / 86400, r["ends"][:10], r["what"]) for r in rows if r["ends"])
    out = [("soon", "renew in one sitting: " + "; ".join(f"{what} ends {day}" for days, day, what in left if days < WITH_D))] \
        if left and left[0][0] < RENEW_D else []
    out += [(f"off-{r['what']}", f"{r['what']}: {r['now']}, renew with {r['renew']}") for r in rows if r.get("now")]
    if lost and not out:
        raise Unknown("not read: " + ", ".join(lost))
    return out


def stopped_timer(text):
    state, why = need(data(text, dict), "state", "why")
    if state == "skip":
        raise Skip(why)
    if state == "unknown":
        raise Unknown(why)
    return [] if state == "running" else [("cleanup-timer", f"the hourly cleanup timer is enabled but not running: {why}"[:200])]


def refusals():
    """({chat: what was refused as it stopped}, {chats that went on or are settled}) of the last days, an hour after the refusal
    (bin/blocked_work.py went_on). Until 27 Dec 2026 this counted every guard by name: a held reply counted as refused work, and a row its
    owner had closed stayed red."""
    import blocked_work
    import config_events
    import obligations
    rows = [r for r in sorted(config_events.query(since=now() - REFUSED_D * 86400), key=lambda r: r["ts"])
            # "blocked" is a reply held at its end and written again: no action was refused. "user_rejected" is the no of whoever stopped the
            # call, who knows. A guard that is gone refuses nobody any more.
            if r["kind"] in ("tool_denied", "hook_block") and r.get("session_id") and r["outcome"] not in ("blocked", "user_rejected")
            and not (r["component"].startswith("hooks/") and not (BIN.parent / r["component"]).exists())]
    items = obligations.store_state(BIN.parent)[0] if rows else {}

    def settled(r):
        row = items.get(f"refused-{r['session_id'][:8]}") or {}
        return row.get("state") == "closed" and not str(row.get("evidence")).startswith(RAN_LATER) and iso(r["ts"]) <= float(row.get("since") or 0)

    # One refused call may stand under several parts, and again in each chat that was taken up from an earlier one.
    over = {r["source_ref"]["uuid"] for r in rows if settled(r) or blocked_work.went_on(r["source_ref"]["file"], r["source_ref"]["offset"])}
    shown, young, met = {}, set(), set()
    for r in rows:
        chat, call = r["session_id"][:8], r["source_ref"]["uuid"]
        old = iso(r["ts"]) < now() - 3600  # one of the last hour is too young to report
        met |= {chat} if old else set()
        if call in over:
            continue
        over.add(call)
        if old:
            parts = shown.setdefault(chat, {})
            parts[r["component"]] = parts.get(r["component"], 0) + 1
        else:
            young.add(chat)
    return shown, met - set(shown) - young


def refused_text(chat, parts):
    return f"chat {chat}: stopped at a refusal, and nothing came after it: " + ", ".join(f"{part} {n}x" for part, n in sorted(parts.items(), key=lambda x: -x[1])[:6])


def refused():
    return [(chat, refused_text(chat, parts)) for chat, parts in sorted(refusals()[0].items())]


def failed():
    """Results that were looked at in real use and did not hold: each is repaired or its landing taken back."""
    import outcome_verification as ov
    return [(r["id"], f"did not hold in use: {outcome_words(r, 110)}; repair the cause or take the landing back")
            for r in ov.read().values() if r.get("state") == "reopened" and not ov.missed_only(r)]


KEYS = (".config/agents/**/*.key", ".config/agents/**/*.pem", ".config/agents/**/*.env", ".config/agents/**/pgpass", ".config/agents/**/pg_service.conf",
        ".claude*/.credentials.json", ".codex*/auth.json", ".config/gh/hosts.yml", ".aws/credentials", ".ssh/id_*")


def keys():
    """Key files another account of this machine may read, by name and rights; no file is opened."""
    out = []
    for path in sorted({p for pattern in KEYS for p in Path.home().glob(pattern)}):
        with contextlib.suppress(OSError):
            mode = path.stat().st_mode
            if path.is_file() and path.suffix != ".pub" and mode & 0o077:
                name = str(path.relative_to(Path.home()))
                out.append((name, f"others on this machine may read {name} ({mode & 0o777:o}): chmod 600"))
    return out


def agents():
    """An agent that worked for over ten minutes on text older than what landed. An idle one is no fault: it reads the change at its next prompt."""
    import rules_reread
    got = rules_reread.behind()
    if got is None:
        raise Unknown("the records of the live agents can't be read")
    said = subprocess.run(["git", "-C", str(BIN.parent), "reflog", "-1", "--format=%ct"], capture_output=True, text=True, timeout=20).stdout.strip()
    came = float(said) if said.isdigit() else 0  # when this checkout got its newest commit
    return [(f"agent {a['terminal'] or a['pid']}", f"{a['terminal'] or a['pid']} worked {(a['seen'] - came) / 60:.0f} minutes on older rules: "
             "bin/rules_reread.py should have shown it the changed lines") for a in got["agents"] if a["behind"] and a["seen"] - came > 600]


def node():
    """A personal project pinned to a Node version that gets no security fixes any more, or stops getting them within 90 days."""
    import boundaries
    memory, now = BIN.parent / "state/config-checks/node-schedule.json", time.time()
    if not memory.exists() or now - memory.stat().st_mtime > 7 * 86400:
        import urllib.request
        with contextlib.suppress(OSError, ValueError):  # no network: last week's list does
            with urllib.request.urlopen(NODE_LIST, timeout=15) as page:
                found = json.loads(page.read())
            if found["v24"]["end"]:
                memory.parent.mkdir(parents=True, exist_ok=True)
                atomic_file.write_text(memory, json.dumps(found))
    if not memory.exists():
        raise Unknown("the list of Node versions was never read")
    table, out = json.loads(memory.read_text(encoding="utf-8")), []
    for pin in sorted({p for name in (".nvmrc", ".node-version") for p in Path.home().glob(f"dev/*/{name}")}):
        got, side = re.match(r"v?(\d+)", pin.read_text(encoding="utf-8").strip()), boundaries.folder_profile(str(pin.parent))
        if not got or not side or boundaries.profiles()[side]["class"] != "personal":
            continue
        end = table.get(f"v{got[1]}", {}).get("end")
        if end and time.mktime(time.strptime(end, "%Y-%m-%d")) - now < QUARTER_D * 86400:
            best = max((v for v in table.items() if v[1].get("lts", "9") <= time.strftime("%Y-%m-%d")), key=lambda v: v[1]["end"])[0]
            out.append((f"node {pin.parent.name}", f"{pin.parent.name} uses Node {got[1]}, which gets no security fixes after {end}: suggest {best[1:]}"))
    return out


def memories():
    """A lasting memory of the config's own login that is only true tonight or for one task. Each version of a file is judged once."""
    import learning_durability
    import nightly_learning
    folder, store = nightly_learning.own_login()[1] or str(Path.home() / ".claude"), BIN.parent / "state/config-checks/memories.json"
    try:
        kept = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        kept = {}
    seen, out = {}, []
    for path in sorted(Path(folder).glob("projects/*/memory/*.md")):
        when = path.stat().st_mtime
        if path.name == "MEMORY.md" or time.time() - when > 14 * 86400:
            continue
        key = f"{path}@{when}"
        if key not in kept:
            text = re.sub(r"\A---\n.*?\n---\n", "", path.read_text(encoding="utf-8", errors="replace"), flags=re.S).strip()
            row = learning_durability.classify(text[:3000])
            kept[key] = "" if row["lands"] else row["class"]
        seen[key] = kept[key]
        if kept[key]:
            out.append((f"memory {path.stem}", f"{path.name} is saved as a lasting memory and is {kept[key]}: delete it, or write the lasting rule behind it"))
    store.parent.mkdir(parents=True, exist_ok=True)
    atomic_file.write_text(store, json.dumps(seen))
    return out


def disk():
    here = Path.home()
    use = shutil.disk_usage(here)
    if use.total <= 0:
        raise Unknown("no size of the disk")
    free = use.free / use.total
    return [("space", f"{free:.0%} of the disk is free, the floor is {FLOOR:.0%}")] if free < FLOOR else []


def test_programs(text):
    row = data(text, dict)
    if row.get("skipped"):
        raise Unknown(row["skipped"])
    stopped, _ = need(row, "stopped", "kept")
    return [("test-programs", f"{len(stopped)} programs live on though their test is over: {'; '.join(x.removeprefix('would stop ') for x in stopped[:3])}"[:300])] if stopped else []


MANY, MANY_MIN = 20, 10
AT_ONCE = {"programs", "file-watcher"}  # its finding stands for minutes already, so no second hourly reading is waited for
OURS = re.compile(r"(?:.*/\.agents/(?:.*/)?|(?:\./)?)((?:bin|hooks)/[\w.-]+\.(?:py|sh|mjs))")
READS_A_SCRIPT = re.compile(r"-?(?:python[\d.]*|bash|sh|zsh|node)", re.I)


def our_part(command):
    """The part of the config this program IS ("bin/x.py"), "" for any other. A chat, a shell or a `tail` that only names one is another program."""
    words = command.split()
    if words and READS_A_SCRIPT.fullmatch(reader := words[0].rsplit("/", 1)[-1]):
        words, code = words[1:], ("-e", "-p", "--eval", "--print") if reader == "node" else ("-c", "-m")
        while words and words[0].startswith("-"):
            if words[0] in code or reader != "node" and re.fullmatch(r"-\w*c", words[0]):  # the code itself, or a module
                return ""
            words = words[2 if words[0] in ("-W", "-X", "-r") or re.fullmatch(r"-\w*o", words[0]) else 1:]
    part = OURS.fullmatch(words[0]) if words else None
    return part[1] if part and ("/.agents/" in words[0] or (BIN.parent / part[1]).exists()) else ""


def pile_up(text=None):
    """One part of the config that runs more than MANY times, each for MANY_MIN minutes at least: they wait for each other and never end. 28 Dec 2026:
    226 record passes stood in line for hours, and a person saw it before any check did. Of a command line only the part's own name is kept."""
    if text is None:
        text = subprocess.run(["ps", "-u", str(os.getuid()), "-ww", "-o", "etime=,command="], capture_output=True, text=True, timeout=EACH_S, check=True).stdout
    count, read = {}, 0
    for line in text.splitlines():
        age, _, command = line.strip().partition(" ")
        if not re.fullmatch(r"(\d+-)?(\d+:)?\d+:\d+", age):
            continue
        read += 1
        part = our_part(command)
        if part and ("-" in age or age.count(":") == 2 or int(age.split(":")[0]) >= MANY_MIN):
            count[part] = count.get(part, 0) + 1
    if not read:
        raise Unknown("no program could be read")
    return [(name, f"{name} runs {n} times, each for over {MANY_MIN} minutes: find what they wait for") for name, n in sorted(count.items()) if n > MANY]


WATCHER, WATCHER_SHARE, WATCHER_KIB, WATCHER_MIN = "fseventsd", 0.5, 1024 ** 2, 10


def file_watcher(text=None):
    """macOS's own service for file changes, stuck: it takes half a core or more since the last reading, or holds over 1 GB. Only a restart of the Mac
    ends that, so it is said early. 28 Dec 2026: 37 h of processor time in 23 days, while the whole disk had 11 changes a second."""
    if sys.platform != "darwin":
        raise Skip("macOS only")
    if text is None:
        text = subprocess.run(["ps", "-A", "-o", "rss=,time=,comm="], capture_output=True, text=True, timeout=EACH_S, check=True).stdout
    row = next((x.split(None, 2) for x in text.splitlines() if x.rstrip().endswith("/" + WATCHER)), None)
    if not row:
        raise Unknown(f"{WATCHER} is not in the process list")
    held, used = int(row[0]), sum(float(x) * 60 ** n for n, x in enumerate(reversed(row[1].split(":"))))
    path, said = state() / "file-watcher.json", []
    try:
        last = json.loads(path.read_text())
        if last["at"] > now() or last["used"] > used:  # the clock was set back, or the service started anew
            raise ValueError
        share = (used - last["used"]) / (now() - last["at"]) if now() - last["at"] >= WATCHER_MIN * 60 else last["share"]
    except (OSError, ValueError, KeyError, TypeError):
        last, share = {"at": 0}, 0
    if now() - last["at"] >= WATCHER_MIN * 60:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_file.write_text(path, json.dumps({"at": now(), "used": used, "share": share}))
    said += [f"{share:.0%} of a core since the last reading"] if share >= WATCHER_SHARE else []
    said += [f"{held / 1024 ** 2:.1f} GB of memory"] if held > WATCHER_KIB else []
    return [("restart", f"restart due: {WATCHER} takes {' and '.join(said)}; only a restart of the Mac ends that")] if said else []


LATER = 75  # os.EX_TEMPFAIL: a repair that waits for a better moment and changed nothing
FAR_LATE_H = 3  # the check comes once an hour there


def far_runs(argv=None):
    """{other machine: hours since its last hourly check, None when it has none}. A machine that gives no answer is not in it: the look
    at the machines names that one."""
    return {name: None if at is None else (now() - at) / 3600 for name, (at, _) in far_reads(argv).items()}


FAR = {}  # what this run read, so that two parts of it ask each machine once


def far_reads(argv=None):
    """{other machine: (when its last hourly check ended or None, that check as it stands in its file or {})}."""
    import machine_allocator as ma
    if FAR and not argv:
        return FAR
    out = {}
    for m in ma.read_registry()["machines"]:
        if m.get("local") or ma.is_ruled_out(m) or ma.quiet_active(m.get("_quiet_order")):
            continue
        try:
            got = subprocess.run([*(argv or ma.ssh_argv)(m), "cd ~/.agents/state/checks 2>/dev/null && { stat -c %Y last.json || stat -f %m last.json; } 2>/dev/null && cat last.json || echo none"],
                                 capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        said, _, text = got.stdout.strip().partition("\n")
        if got.returncode == 0 and (said.isdigit() or said == "none"):
            read = {}
            with contextlib.suppress(ValueError):
                read = json.loads(text)
            out[m["name"]] = (None, {}) if said == "none" else (int(said), read if isinstance(read, dict) else {})
    if not argv:
        FAR.update(out)
    return out


def bring_in(at):
    """The faults of a machine that has no config database for its own folder: nobody there can hand them over, and until 28 Dec 2026 they stood
    in a file no program read. (rows opened, rows closed)."""
    import boundaries
    opened = closed = 0
    mine = boundaries.folder_profile(str(BIN.parent)) or ""
    for name, (_, last) in sorted(far_reads().items()):
        if last.get("database") is not False or at - last.get("at", 0) > FAR_LATE_H * 3600:
            continue
        rows = last.get("checks") or {}
        for row in rows.values():
            for thing in row["found"].values():
                thing["text"] = boundaries.without_other(thing["text"], mine) if mine else thing["text"]
            row["found"] = {boundaries.without_other(key, mine) if mine else key: thing for key, thing in row["found"].items()}
        got = rows_of_work(rows, at, name)
        opened, closed = opened + got[0], closed + got[1]
        hand_over(rows, at, name)
    return opened, closed


def far():
    """Until 27 Dec 2026 one server never finished an hourly check and the list of starts read this machine alone."""
    return [(name, f"{name}: " + ("no hourly check ever finished there" if late is None else f"the last hourly check is {late:.0f} h old"))
            for name, late in sorted(far_runs().items()) if late is None or late > FAR_LATE_H]


STARVED_S = 3 * 3600


def balance_here():
    """This machine's standing worker order, what it read and the workers the balance started, for its own result and for the
    home machine's look."""
    import agent_setup
    import subscription_balance as sb
    order = agent_setup.worker_provider_order()
    return {"order": order, "started": sb.started_workers(by_balance=True), "accounts": sb.readable_accounts(),
            "unread": sb.unread_meters(), "first_since": sb.first_since(order[0]) if order else 0, "open": sb.open_providers(),
            "readings": sb.reading_snapshot()}


def quota_readings():
    import subscription_balance as sb
    return sb.read_on_clock()


def quota_reports(here, at=None):
    """Remote snapshots already use the hourly check transport. Only home asks or publishes daily measurements."""
    import subscription_balance as sb
    snapshots = [{key: dict(row, origin=machine()) for key, row in (here.get("readings") or {}).items()}]
    snapshots.extend({key: dict(row, origin=name) for key, row in ((last.get("balance") or {}).get("readings") or {}).items()}
                     for name, (_, last) in far_reads().items())
    return sb.report_readings(snapshots, BIN.parent, now() if at is None else at)


def waiting_long(first):
    """Queue rows the first of the order may take that have waited STARVED_S; none while the queue is paused."""
    import machine_allocator as ma
    import work_queue
    import worker_launch
    if work_queue.paused():
        return 0
    kind = worker_launch.AGENT_KIND[first]
    return sum(ma.startable(row) and row.get("state", "queued") == "queued" and now() - (row.get("asked_at") or row.get("at") or now()) >= STARVED_S
               and worker_launch.row_pin(row)[0] in (None, kind) for row in ma.read_parked())


def balance():
    """28 Dec 2026: the provider first in the order got no worker all day, and the servers had another order. The launches of every
    machine stand in its own log, so this reads them where the hourly checks of the other machines already stand."""
    import subscription_balance as sb
    here = balance_here()
    order = here["order"]
    if not order:
        raise Skip("no standing worker order here")
    others = {name: last["balance"] for name, (_, last) in sorted(far_reads().items())
              if isinstance(last.get("balance"), dict) and now() - last.get("at", 0) < STARVED_S}
    every, found, arrow = [("here", here), *others.items()], [], " > ".join
    # Machines that read other accounts rightly hold another order.
    differ = [f"{name} {arrow(got['order'])}" for name, got in others.items()
              if got.get("order") and got["order"] != order and got.get("accounts") == here.get("accounts")]
    if differ:
        found.append(("orders", f"the machines' worker orders differ: here {arrow(order)}, {', '.join(differ)}"))
    unread = [f"{name} {plan}" for name, got in every for plan in got.get("unread") or []]
    if unread:
        found.append(("unread", f"a signed-in subscription's meter was not read for {sb.READING_AGE_S // 60} minutes: {', '.join(unread)}"))
    counts = {provider: sum(got["started"].get(provider, {}).get("3h", 0) for _, got in every) for provider in here["started"]}
    first, rest = order[0], sum(n for provider, n in counts.items() if provider != order[0])
    since = max(got.get("first_since") or 0 for _, got in every if (got.get("order") or [None])[0] == first)
    # Never red for a first that no machine could start on (away, only assumed, at its stop), nor for one that only just
    # became first and had no 3 h to get a worker in.
    takes = any(first in (got.get("open") or []) for _, got in every)
    if takes and not counts.get(first) and now() - since >= STARVED_S:
        waiting = waiting_long(first)
        if rest >= 2 or waiting:
            found.append(("idle", f"the order says {first} first, but no worker started on it in the last 3 h: {rest} started on another, {waiting} queued rows wait 3 h or more"))
    return found


# What starts a part by itself, nearest first: (when, the files it begins with, the file whose time says when it last ran)
STARTS = (("in each chat, by a hook", ("settings.json", "contracts/bash_guards.json", "contracts/prompt_hooks.json"), "state/orchestrator-log.jsonl"),
          ("every hour", ("bin/config_checks.py",), "state/checks/last.json"), ("every night", ("bin/nightly_learning.py",), "state/nightly-learning"),
          ("by the timer on Linux", ("bin/session-reaper.py",), "state/session-reaper"),
          ("at each landing", ("bin/config_land_queue.py", "hooks/config-contract.test.py"), ".git/agent-config-land-queue/logs"),
          ("when a task fits", ("CLAUDE.md", "README.md", "rules", "references", "skills/sk", "dotfiles"), ""))
PART = re.compile(r"[\w-]+(?:\.(?:py|z?sh|mjs|html|json|service|timer|plist))?")


def starters(root):
    """{file: what starts it by itself}: each starter's files, what these name or import, and so on."""
    text = {}
    for place in ("settings.json", "CLAUDE.md", "README.md", "bin", "hooks", "dotfiles", "contracts", "rules", "references", "skills/sk"):
        for p in ([root / place] if (root / place).is_file() else sorted((root / place).rglob("*"))):
            if p.is_file() and p.stat().st_size < 900_000 and "node_modules" not in p.parts:
                text[p.relative_to(root).as_posix()] = p.read_text(encoding="utf-8", errors="replace")
    parts = {p.rsplit("/", 1)[1]: p for p in text if p.startswith(("bin/", "hooks/", "dotfiles/", "contracts/")) and ".test." not in p}
    modules = {name[:-3]: p for name, p in parts.items() if name.endswith(".py")}

    def named(path):
        words = set(PART.findall(text[path]))
        imported = set(re.findall(r"\w+", " ".join(re.findall(r"(?m)^\s*(?:import|from)\s+(.+)$", text[path])))) if path.endswith(".py") else set()
        return {parts[w] for w in words if w in parts} | {modules[w] for w in imported if w in modules}
    out = {}
    for when, begin, _ in STARTS:
        todo = [p for p in text if any(p == b or p.startswith(b + "/") for b in begin)]
        while todo:
            path = todo.pop()
            if path not in out:
                out[path] = when
                todo += named(path) if when != STARTS[-1][0] or not path.startswith(("bin/", "hooks/")) else ()
    return out


def wishes_started():
    """[(wish, its landing, what starts the parts of it by themselves)] for each wish that is live."""
    import ask_audit
    import kpi
    root = BIN.parent
    landed = [e["sha"] for e in sorted(kpi.config_landing_history(root, 0), key=lambda e: e.get("landed_at") or 0) if e.get("result") == "landed"]
    by, before, out = starters(root), dict(zip(landed[1:], landed)), []
    for name, row in sorted(ask_audit.clause_rows().items()):
        sha = row.get("ref") if row.get("live_at") else ""
        if not sha or row.get("root") and Path(row["root"]).resolve() != Path.home() / ".agents":
            continue
        got = subprocess.run(["git", "-C", str(root), "diff", "--name-only", next((b for full, b in before.items() if full.startswith(sha)), f"{sha}^1"), sha], capture_output=True, text=True, timeout=20)
        if got.returncode:
            continue  # its commit is not in this checkout, so nothing is known of it
        found = {by.get(p) or ("in the database" if p.startswith("supabase/") else "") for p in got.stdout.split()} - {""}
        out.append((name, sha, sorted(found)))
    return out


def unstarted():
    got = wishes_started()
    if not got:
        raise Skip("no wish that is live is known here")
    return [(name, f"nothing starts what {sha[:8]} brought") for name, sha, found in got if not found]


def show_starts():
    for when, _, trace in STARTS:
        place = Path.home() / ".agents" / trace
        times = [p.stat().st_mtime for p in ([place, *place.glob("*")] if place.is_dir() else [place]) if p.exists()] if trace else []
        print(f"{when}: " + (f"last {time.strftime('%d %b %H:%M', time.localtime(max(times)))}" if times else "read by the agent that does the task" if not trace else "no trace here"))
    for name, late in sorted(far_runs().items()):
        print(f"every hour on {name}: " + ("never" if late is None else f"{late:.1f} h ago"))
    for name, sha, found in wishes_started():
        print(f"{name} {sha[:8]} {', '.join(found) or 'NOTHING'}")


# name: (where, command or None, reader, exit codes that carry a reading)
CHECKS = {
    "quota-readings": ("each", None, quota_readings, ()),
    "parts": ("each", ["config_health.py", "open", "--json"], broken_parts, (0,)),
    "stale-tasks": ("each", ["supervisor.py", "kpi", "--json"], stale_tasks, (0, 1)),
    "disk": ("each", None, disk, ()),
    "keys": ("each", None, keys, ()),
    "programs": ("each", None, pile_up, ()),
    "file-watcher": ("each", None, file_watcher, ()),
    "test-programs": ("each", ["session-reaper.py", "orphan-tests", "--dry-run"], test_programs, (0,)),
    "failed": ("each", None, failed, ()),
    "refused": ("each", None, refused, ()),
    "logins": ("each", ["login_ends.py", "list", "--json"], logins, (0, 1)),
    "file-rows": ("each", None, file_rows, ()),
    "timers": ("each", ["session-reaper.py", "timer-state"], stopped_timer, (0,)),
    "agents": ("each", None, agents, ()),
    "node": ("home", None, node, ()),
    "memories": ("home", None, memories, ()),
    "current": ("each", ["settings_split.py", "version"], current, (0,)),
    "night-run": ("home", ["nightly_learning.py", "status"], night_run, (0,)),
    "outcomes": ("home", ["outcome_verification.py", "due"], past_outcomes, (0, 1)),
    "leftovers": ("home", ["obligations.py", "dropped"], leftovers, (0,)),
    "roles": ("home", None, roles, ()),
    "starts": ("home", None, unstarted, ()),
    "far": ("home", None, far, ()),
    "balance": ("home", None, balance, ()),
    "machines": ("home", ["machine_health.py", "status"], fleet, (0,)),
    "landing": ("home", ["config_land_queue.py", "waiting", "--json"], landing, (0,)),
    "database": ("once", ["config_db_setup.py", "check"], database, (0, 1)),
}

# (check, what its finding says, the command that repairs it, whether the home machine alone runs it and once for one finding).
# Only what a person would do without a second thought.
REPAIRS = [
    ("database", r"the database is what the SQL files make", ["config_db_setup.py", "update"], True),
    ("current", r"commits behind", ["settings_split.py", "activate"], False),
    ("night-run", r"the last good night run (is|of)|the night run never finished", ["nightly_learning.py", "again"], False),
    ("test-programs", r"their test is over", ["session-reaper.py", "orphan-tests"], False),
    ("parts", r"the last scan of the parts is", ["config_health.py", "scan"], False),  # else only a chat's start does it: none on a server
]
RAN_LATER = "the work went on after each refusal"
ROWLESS = {"parts", "machines", "refused", "quota-readings"}  # quota questions and daily reports have stable plan identities of their own


def look(name):
    """(state, [(key, text)], why) of one check. No error leaves this function."""
    _, command, reader, good = CHECKS[name]
    try:
        if command is None:
            found = reader()
        else:
            done = subprocess.run([sys.executable, str(BIN / command[0]), *command[1:]], capture_output=True, text=True,
                                  timeout=EACH_S, stdin=subprocess.DEVNULL, cwd=str(BIN.parent))
            if done.returncode not in good:
                last = (done.stderr.strip() or done.stdout.strip() or "no output").splitlines()[-1]
                raise Unknown(f"exit {done.returncode}: {last[:160]}")
            found = reader(done.stdout)
        return ("red" if found else "ok"), found, ""
    except subprocess.TimeoutExpired:
        return "unknown", [], f"no answer in {EACH_S} s"
    except Unknown as why:
        return "unknown", [], str(why)
    except Skip as why:
        return "skip", [], str(why)
    except Exception as why:  # noqa: BLE001 - one broken reader never hides the other checks
        return "unknown", [], f"{type(why).__name__}: {str(why)[:160]}"


# --- one run ------------------------------------------------------------------------------------------------------------

def is_home():
    done = subprocess.run([sys.executable, str(BIN / "config_home.py"), "is-home"], capture_output=True, timeout=EACH_S)
    return done.returncode == 0


def ask_database(verb, what, **values):
    """(exit code, answer); (75, ...) when this folder's profile has none or it cannot be reached."""
    import config_db as db
    try:
        return db.run(verb, what, values, cwd=str(BIN.parent))
    except (db.Away, db.Wrong, db.Refused, KeyError, OSError) as why:
        return 75, {"away": str(why)}


def has_database():
    import config_db as db
    try:
        return (db.files() / "pg_service.conf").is_file() and bool(db.login_for(db.profile_here(str(BIN.parent))))
    except Exception:  # noqa: BLE001 - no profile, no section, no file: the config works without one
        return False


def connected():
    """The profiles that have a connection on this machine."""
    import config_db as db
    try:
        return db.services().sections()
    except Exception:  # noqa: BLE001 - no file or a broken one: the config works without one
        return []


def take_turn():
    """(fence, why not). Without a fence the `once` checks are somebody else's."""
    code, answer = ask_database("do", "turn_take", name=TURN, machine=machine(), lease="5 minutes")
    if code:
        return None, answer.get("away") or answer.get("refused") or "the database did not answer"
    fence = (answer["rows"] or [None])[0]   # one number, or null
    return fence, "" if fence is not None else ELSEWHERE


def read_last():
    try:
        return json.loads((state() / "last.json").read_text())
    except (OSError, ValueError):
        return {}


def note_changes(before, after, at):
    """What turned up or went away since the last run. An unknown check changes nothing: its things stay as they were."""
    lines = []
    for name, row in after.items():
        old = before.get(name) or {}
        had, has = set(old.get("found", {})), set(row["found"])
        if row["state"] in ("ok", "red"):
            lines += [{"at": at, "check": name, "new": k, "text": row["found"][k]["text"]} for k in sorted(has - had)]
            lines += [{"at": at, "check": name, "gone": k} for k in sorted(had - has)]
        if row["state"] == "unknown" and old.get("state") != "unknown":
            lines.append({"at": at, "check": name, "unknown": row["why"]})
    if lines:
        path = state() / "changes.jsonl"
        kept = path.read_text().splitlines()[-KEEP_CHANGES:] if path.exists() else []
        atomic_file.write_text(path, "\n".join(kept + [json.dumps(x, ensure_ascii=False) for x in lines]) + "\n")
    return lines


def repair(after, at):
    """[(check, exit code)] of the repairs that ran. Each one is read again by its own check."""
    path, ran = state() / "repairs.json", []
    try:
        tried = json.loads(path.read_text())
    except (OSError, ValueError):
        tried = {}
    for name, says, command, home_once in REPAIRS:
        row, key = after.get(name) or {}, " ".join(command)
        due = [x for x in row.get("found", {}).values() if re.search(says, x["text"]) and x["since"] <= at - STANDS_S]
        if row.get("state") != "red" or not due or at - tried.get(key, 0) < AGAIN_S:
            continue
        found = sorted(x["text"] for x in due)
        if home_once and (tried.get(key + " for") == found or not is_home()):
            continue  # by its words: another machine's turn gives the same finding a new start
        before = dict(tried)
        tried.update({key: at, key + " for": found})
        atomic_file.write_text(path, json.dumps(tried))
        try:
            code = subprocess.run([sys.executable, str(BIN / command[0]), *command[1:]], capture_output=True, timeout=REPAIR_S,
                                  stdin=subprocess.DEVNULL, cwd=str(BIN.parent)).returncode
        except (OSError, subprocess.SubprocessError):
            code = -1
        if code == LATER:  # it did not try: the next hour asks again
            atomic_file.write_text(path, json.dumps(before))
            tried = before
            continue
        ran.append((name, code))
        got, found, why = look(name)
        if got in ("ok", "red"):
            after[name] = {**row, "state": got, "why": why, "found": {k: {"text": t, "since": row["found"].get(k, {}).get("since", at)} for k, t in found}}
    return ran


def rows_of_work(after, at, where=""):
    """Opens and closes the rows; how many of each. `where`: another machine, whose reading this is."""
    import obligations
    root, opened, closed = BIN.parent, 0, 0
    items = obligations.store_state(root)[0]
    wanted, good, far_away, where = {}, {}, bool(where), where or machine()
    for name, row in after.items():
        ident = f"check-{name}-{where}"
        stands = [x["text"] for x in row["found"].values() if name in AT_ONCE or x["since"] <= at - STANDS_S]
        if name in ROWLESS or row["state"] not in ("ok", "red"):
            continue
        if row["state"] == "ok":
            good[ident] = f"config_checks.py read {name} on {where} at {time.strftime('%d %b %H:%M', time.localtime(at))}: nothing wrong"
        elif stands:
            wanted[ident] = (f"{where}: the check {name} is red: " + "; ".join(stands[:3]) + (f"; and {len(stands) - 3} more" if len(stands) > 3 else ""),
                             "repair the cause; the first good reading closes this row")
    if after.get("refused", {}).get("state") in ("ok", "red"):
        if far_away:
            texts = {k: x["text"] for k, x in after["refused"]["found"].items()}
            # Its look goes REFUSED_D days back: a row that is older stays, since no word of it there is no sign that the work went on.
            met = {i[8:] for i, r in items.items() if i.startswith("refused-") and r.get("state") in ("open", "blocked") and str(r.get("item")).startswith(f"{where}: ")
                   and float(r.get("since") or 0) > at - (REFUSED_D - 1) * 86400} - set(texts)
        else:
            left, met = refusals()
            texts = {chat: refused_text(chat, parts) for chat, parts in left.items()}
        for chat, text in texts.items():
            wanted[f"refused-{chat}"] = (f"{where}: {text}", "for each one end: `done:` the same result by an allowed way, `not needed:` why, `right:` the refusal was right, `repaired:` its cause; `bin/blocked_work.py show <transcript>` lists them")
        good.update({f"refused-{chat}": f"{RAN_LATER} in chat {chat}" for chat in met})
    for ident, (item, following) in wanted.items():
        old = items.get(ident) or {}
        if old.get("state") in ("open", "blocked") or ident.startswith("refused-") and old and not str(old.get("evidence")).startswith(RAN_LATER):
            continue  # a chat's row that somebody closed stays closed; one that this check closed opens again
        obligations.store_add(root, {"t": "open", "id": ident, "source": "config-check", "owner": "config", "item": item[:600], "pr": "", "next": following})
        opened += 1
    for ident, evidence in good.items():
        if (items.get(ident) or {}).get("state") in ("open", "blocked"):
            obligations.store_add(root, {"t": "close", "id": ident, "evidence": evidence})
            closed += 1
    return opened, closed


def hand_over(after, at, where=""):
    """What still stands goes into the one repair queue of all machines, and leaves it with the first good reading (bin/config_repair.py)."""
    import config_repair
    seen, kept = f"{where or machine()}: ", f"handed-{where}" if where else "handed"
    was = {name: set(keys) for name, keys in config_repair.read(kept, {}).items()}
    read = {name: row for name, row in after.items() if name not in NO_FAULT and row["state"] in ("ok", "red")}
    there = config_repair.known_rows([f"{name}-{key}" for name, row in read.items() for key in {*row["found"], *was.get(name, ())}])
    for name, row in read.items():
        stands = {k: x["text"] for k, x in row["found"].items() if x["since"] <= at - STANDS_S}
        left = {key for key in was.get(name, set()) - set(row["found"])
                if config_repair.gone(f"{name}-{key}", f"config_checks.py read it good on {time.strftime('%d %b %H:%M', time.localtime(at))}", seen, there=there)}
        put = {k for k, text in stands.items() if config_repair.fault(f"{name}-{k}", seen + text, there=there)}
        was[name] = put | left | (was.get(name, set()) & set(row["found"]))
    config_repair.write(kept, {k: sorted(v) for k, v in was.items()})


def send_counts(before, after, at):
    """A changed or day-old count goes to the database; an unknown one never does."""
    for name, row in after.items():
        if row["state"] not in ("ok", "red"):
            continue
        old = before.get(name) or {}
        count = len(row["found"])
        if old.get("sent") == count and at - old.get("sent_at", 0) < 86400:
            row["sent"], row["sent_at"] = count, old["sent_at"]
            continue
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
        code, _ = ask_database("add", "kpi_reading", kpi=f"check.{name}.{machine()}", value=str(count), cases="1", measured_at=when)
        if code == 0:
            row["sent"], row["sent_at"] = count, at


def run():
    folder = state()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None
        last = read_last()
        at, before = now(), last.get("checks", {})
        FAR.clear()
        skip, fence, base, home = {}, None, has_database(), True
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            home = is_home()
            skip.update({n: "the home machine keeps these records" for n, c in CHECKS.items() if c[0] == "home" and not home})
        once = [n for n, c in CHECKS.items() if c[0] == "once"]
        # A server reads its own connections, turn or no turn: what waits there is seen nowhere else.
        server = not home and bool(connected())
        why = "no config database for this folder's profile"
        if base and not server:
            fence, why = take_turn()
        # Since when the database has not answered the turn; none once it does.
        away = (last.get("away_since") or at) if base and not server and fence is None and why != ELSEWHERE else None
        if fence is None and not server:
            skip.update({n: why for n in once})
        after = {}
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        jobs = {pool.submit(look, n): n for n in CHECKS if n not in skip}
        ready, late = concurrent.futures.wait(jobs, timeout=ALL_S)
        for job, name in jobs.items():
            got, found, reason = job.result() if job in ready else ("unknown", [], f"the run ended after {ALL_S} s")
            old = (before.get(name) or {}).get("found", {})
            rows = {k: {"text": t, "since": old.get(k, {}).get("since", at)} for k, t in found}
            if got == "unknown":
                rows = old   # shown with their age; not read this time
            after[name] = {"state": got, "found": rows, "why": reason, "read_at": at if got != "unknown" else (before.get(name) or {}).get("read_at")}
        pool.shutdown(wait=False, cancel_futures=True) if sys.version_info >= (3, 9) else pool.shutdown(wait=False)
        for name, reason in skip.items():
            after[name] = {"state": "skip", "found": {}, "why": reason, "read_at": None}
        if away and at - away >= AWAY_S:  # the database check cannot run, and until now nothing said so
            text = f"the config database has not answered this machine since {time.strftime('%d %b %H:%M', time.localtime(away))}: {why[:150]}"
            after["database"] = {"state": "red", "found": {"away": {"text": text, "since": away}}, "why": "", "read_at": at}
        ran = repair(after, at)
        note_changes(before, after, at)
        with contextlib.suppress(Exception):  # the reading is kept, whatever the store of open work says
            opened, closed = rows_of_work(after, at)
            if ran or opened or closed:
                import orchestrator_log
                orchestrator_log.signal("config-repair", repairs=len(ran), failed=sum(code != 0 for _, code in ran), opened=opened, closed=closed)
        if base:
            send_counts(before, after, at)
            with contextlib.suppress(Exception):
                if not os.environ.get("AGENT_CHECKS_NOW"):  # a test never writes into the real queue
                    hand_over(after, at)
                if after["far"]["state"] != "skip" and not os.environ.get("AGENT_CHECKS_NOW"):
                    bring_in(at)
                if after["night-run"]["state"] != "skip" and not os.environ.get("AGENT_CHECKS_NOW"):  # the home machine only
                    subprocess.Popen(["nice", "-n", "15", sys.executable, str(BIN / "config_repair.py"), "work"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True, cwd=str(BIN.parent))
        if fence is not None:
            told = ", ".join(f"{n} {after[n]['state']} {len(after[n]['found'])}" for n in once)
            ask_database("do", "turn_end", name=TURN, fence=str(fence), result=told, next_in="55 minutes")
        result = {"at": at, "machine": machine(), "seconds": round(time.time() - at, 1) if not os.environ.get("AGENT_CHECKS_NOW") else 0,
                  "database": base, "away_since": away, "checks": {n: after[n] for n in CHECKS}}
        with contextlib.suppress(Exception):  # the reading is kept without it
            result["balance"] = balance_here()
            if home and not os.environ.get("AGENT_CHECKS_NOW"):
                result["quota"] = quota_reports(result["balance"])  # use completion time, not this pass's start
        atomic_file.write_text(folder / "last.json", json.dumps(result, indent=1, ensure_ascii=False), mode=0o600)
        if not os.environ.get("AGENT_CHECKS_NOW"):
            with contextlib.suppress(Exception):
                import item_sync
                item_sync.poke(hourly=True)
            with contextlib.suppress(Exception):
                import record_sync
                for root in record_sync.shared():
                    record_sync.poke(root)
            with contextlib.suppress(Exception):
                import config_db
                config_db.report_traffic()
                config_db.poke()
        return result


def show(result):
    order = {"red": 0, "unknown": 1, "ok": 2, "skip": 3}
    rows = sorted(result["checks"].items(), key=lambda x: order[x[1]["state"]])
    print(f"{result['machine']}, {time.strftime('%d %b %H:%M', time.localtime(result['at']))}: " + ", ".join(
        f"{sum(r['state'] == s for _, r in rows)} {s}" for s in order))
    for name, row in rows:
        if row["state"] == "skip":
            print(f"skip     {name}: {row['why']}")
            continue
        print(f"{row['state']:8} {name}" + (f": {row['why']}" if row["why"] else f": {len(row['found'])}" if row["found"] else ""))
        for item in list(row["found"].values())[:SHOWN]:
            print(f"           {item['text']} (seen for {(result['at'] - item['since']) / 3600:.0f} h)")
        if len(row["found"]) > SHOWN:
            print(f"           and {len(row['found']) - SHOWN} more: config_checks.py status --json")


def main(argv=None):
    p = argparse.ArgumentParser(prog="config_checks.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="word", required=True)
    for word in ("run", "status"):
        sub.add_parser(word).add_argument("--json", action="store_true")
    sub.add_parser("list")
    sub.add_parser("starts")
    a = p.parse_args(argv)
    if a.word == "list":
        for name, (where, command, _, _) in CHECKS.items():
            print(f"{name:12} {where:5} {' '.join(command) if command else 'reads the disk itself'}")
        return 0
    if a.word == "starts":
        show_starts()
        return 0
    result = run() if a.word == "run" else read_last()
    if not result:
        print("another run is on" if a.word == "run" else "no run yet: config_checks.py run", file=sys.stderr)
        return 75
    if a.word == "run":
        import orchestrator_log
        states, piles = [c["state"] for c in result["checks"].values()], ("programs", "test-programs")
        balanced = result["checks"].get("balance") or {}
        orchestrator_log.signal("config-checks", unknown=states.count("unknown"), read=len(states), late=len((result["checks"].get("far") or {}).get("found") or {}),
                                **({"quota_unknown": result["quota"]["unknown"]} if type((result.get("quota") or {}).get("unknown")) is int else {}),
                                **({"starved": len(balanced["found"])} if balanced.get("state") in ("ok", "red") else {}),
                                **({"piles": sum(len(result["checks"][n]["found"]) for n in piles)} if all(result["checks"][n]["state"] in ("ok", "red") for n in piles) else {}))
    print(json.dumps(result, ensure_ascii=False)) if a.json else show(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
