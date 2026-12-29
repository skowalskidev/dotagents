#!/usr/bin/env python3
"""This machine takes the next task itself, when it has room by its own fresh reading (pull; nobody sends work here).

  config_rooms.py show [--agent claude|codex]             what this machine and this login can hold now; writes nothing
  config_rooms.py take [--agent ...] [--area A] [--lease "30 minutes"]
                                                          read again, report both rooms, take one task and its places
  config_rooms.py on|off <profile>                        from now on each start of the work queue takes its place on the machine first, or no longer
  config_rooms.py start <id> --profile P --agent A        run by the queue ON the machine it picked: read here, now, and take the place for this start
  config_rooms.py started <id> <attempt> --profile P      the agent runs (or did not start): from here the machine's own count holds it
  config_rooms.py rest                                    everything that can run out, with its reading: machines, logins, disk, simulator, database, GitHub
Prints one line of JSON. `take`: exit 0 with the task, 3 no room or nothing that fits (with the reason), 75 no database or
not reachable. It starts no agent: the caller does, and ends the claim with task_finish or task_release.

One claim takes the task and a place on the machine and on the login together (supabase/migrations/0006_rooms.sql), so two
machines never both take the last one. The places: what holds one now, plus one when there is room for one more. So each
claim needs a reading of its own, and an old one runs out after 10 minutes.
  machine  bin/machine_allocator.py fill_reason: his sleep order, memory, CPU, how many agents it can hold
  login    bin/quota_resume.py: its meter under its stop. No meter, or one without a time: unknown, so nothing is taken
The queue picks by value and by its own list of machines, as before; the machine it picked has the last word by its own reading of that moment.
Without a database, or with `off`, a start goes on as it did: a missing database stops no work. No task text goes to the database, only an id.
A login is named by a hash of its address and known organization. bin/local-capacity.py keeps the last word on this machine's heavy steps.
"""
# mainstream: workers that ask for a task only with a free slot, https://docs.temporal.io/develop/worker-performance
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config_db as db  # noqa: E402

NONE, AWAY, START, HOLD_S = 3, 75, "start", 600


def machine_room(ram_gib=None):
    """{name, free, why, offers, read_at} of this machine; `ram_gib` as in machine_allocator.fill_reason, else a whole slot."""
    import machine_allocator as alloc
    data = alloc.read_registry()
    here = next((m for m in data.get("machines", []) if m.get("local")), None)
    if here is None:
        return dict(name=None, free=False, why="this machine is not in the registry", offers=[], read_at=time.time())
    at = time.time()
    # Never live_loads: it writes the registry back, and with this one machine in hand it would drop every other row.
    load, census = alloc.probe_load(here), alloc.worker_census(data)
    if load is not None:
        if census is None and not shutil.which("hc"):
            # A shell without the user's own programs, as over ssh: no list to fail, so the reading goes on without agents.
            import work_queue
            work_queue.log_line("config_rooms: hc is not on the PATH here, so this machine's agents are not in its reading")
        else:
            alloc.note_workers(load, here["name"], census)
        pace = alloc.read_pacing().get(here["name"]) if alloc.pacing_on() else None
        if pace:
            load["pace_left"], load["pace_reason"] = alloc.admission_pacing.allowance(pace, at, alloc.thresholds())
    why = alloc.fill_reason(here, load, data["machines"], **({"ram_gib": ram_gib} if ram_gib else {}))
    can = (here.get("audit") or {}).get("capabilities") or {}
    return dict(name="machine/" + slug(here["name"]), free=why is None, why=why or "", read_at=at,
                offers=sorted({slug(k) for k, yes in can.items() if yes} | {"macos" if sys.platform == "darwin" else "linux"}))


def codex_account():
    """Which ChatGPT account this machine's Codex is signed in to, '' when it does not say. Only the account's id is read."""
    try:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        return str(json.loads((home / "auth.json").read_text())["tokens"]["account_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def login_room(agent, home=None):
    """The same of the login this session works on, or of the one whose folder is `home`; "" is the default Claude login."""
    import quota_resume as quota
    if agent == "codex":
        meter = quota.read_json(quota.state() / "codex-reading.json", {}) or {}
        who, windows, at = codex_account(), meter.get("windows") or {}, meter.get("read_at")
    else:
        meter = quota.read_json(quota.reading_file(quota.login_folder() if home is None else home), {}) or {}
        identity = quota.login_key(home)
        if not identity['account']:
            return dict(name=None, free=False, why="this login has no name or no meter reading",
                        offers=[agent], read_at=None, organization=identity.get('organization') or '')
        who, windows = identity['account'], quota.claude_windows(home)
        if identity.get('organization'):
            who += ':' + identity['organization']
        own = [v.get("read_at") for v in quota.matching_rows(meter, identity)]
        at = max([x for x in own if x], default=meter.get("read_at"))
    room = dict(name=None, free=False, why="", offers=[agent], read_at=at)
    if agent != 'codex':
        room['organization'] = identity.get('organization') or ''
    if not who or not windows or not at:
        return dict(room, why="this login has no name or no meter reading")
    room["name"] = "login/" + hashlib.sha256(f"{agent}:{who}".encode()).hexdigest()[:12]
    stop = quota.soft_stop(agent, windows, home)
    return dict(room, free=stop is None, why=f"{stop[0]} is at {stop[1]:.0f} %" if stop else "")


FRESH_S = 8 * 60  # the database takes a task only on a reading under 10 minutes old


def read_login(agent, home=None):
    """`login_room` with a reading young enough to take work on. A machine without an open chat had none: on 28 Dec 2026 a free server took
    nothing, since its login was last read 885 minutes before. Both reads ask the tool itself and run no model turn."""
    import quota_resume as quota
    room = login_room(agent, home)
    if room["name"] and room["read_at"] and time.time() - room["read_at"] < FRESH_S:
        return room
    try:
        quota.read_codex_meter() if agent == "codex" else quota.read_claude_meter(home)
    except Exception:  # noqa: BLE001 - no reading is no permission: the old one stands with its age, and the database refuses it
        return room
    return login_room(agent, home)


def slug(text):
    return re.sub(r"[^a-z0-9._-]+", "-", str(text).lower()).strip("-._")[:60]


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + f".{int(at % 1 * 1000):03d}Z"


def array(words):
    return "{" + ",".join(words) + "}"


def on_for():
    try:
        return (db.files() / "rooms").read_text(encoding="utf-8").split()
    except OSError:
        return []


def switch(profile, wanted):
    import atomic_file
    rest = [p for p in on_for() if p != profile] + [profile] * wanted
    atomic_file.write_text(db.files() / "rooms", "".join(p + "\n" for p in rest), mode=0o600)


def start(ident, agent, profile):
    """Take a place here for one start of the queue. The task holds an id and no text; its needs are the agent it starts."""
    code, got = db.run("do", "task_add", {"id": ident, "title": START, "area": START, "needs": array([agent])}, profile=profile)
    return take(agent, area=START, lease=f"{HOLD_S} seconds", profile=profile, ident=ident) if not code else (AWAY, got)


def started(ident, attempt, profile):
    return db.run("do", "task_finish", {"id": ident, "attempt": str(attempt), "outcome": "the place is counted by its machine now"}, profile=profile)


def ask_machine(machine, words, timeout=40):
    """(exit code, answer) of this program on the machine the queue picked."""
    import machine_allocator as alloc
    import shlex
    import subprocess
    command = ["python3", "bin/config_rooms.py", *words]
    argv = ["bash", "-c", "cd ~/.agents && " + shlex.join(command)] if machine.get("local") else [*alloc.ssh_argv(machine), "cd ~/.agents && " + shlex.join(command)]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return done.returncode, json.loads(done.stdout.strip().splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as why:
        return AWAY, {"away": type(why).__name__}


def place_for(claim, agent, profile, machine):
    """(why the machine says no or '', what ends the hold). Only a clear no stops a start; everything unread lets it go on as before."""
    import subprocess
    if profile not in on_for():
        return "", lambda: None
    ident = str(uuid.uuid5(uuid.NAMESPACE_URL, f"start:{claim}"))
    code, got = ask_machine(machine, ["start", ident, "--profile", profile, "--agent", agent])
    if code == NONE:
        return f"{machine.get('name')} has no place by its own reading: {got.get('why')}", lambda: None
    if code:
        return "", lambda: None

    def done():
        ask_machine(machine, ["started", ident, str(got["task"]["attempt"]), "--profile", profile], timeout=20)
    return "", done


def rest():
    """[(what, what is left, the time of the reading or why there is none)]. It counts and spends nothing."""
    import subprocess
    import quota_resume as quota
    out = []
    here = machine_room()
    out.append((here["name"] or "this machine", "room" if here["free"] else here["why"], here["read_at"]))
    for agent in ("claude", "codex"):
        room = login_room(agent)
        windows = quota.claude_windows() if agent == "claude" else (quota.read_json(quota.state() / "codex-reading.json", {}) or {}).get("windows") or {}
        out.append((f"{agent} login", ", ".join(f"{quota.window_label(k)} {w.get('pct', 0):.0f} % used" for k, w in windows.items()) or "unread", room["read_at"]))
    disk = shutil.disk_usage(Path.home())
    out.append(("disk", f"{disk.free / 2**30:.0f} of {disk.total / 2**30:.0f} GiB free", time.time()))
    for profile in db_profiles():
        out.append((f"database {profile}", f"{db.traffic(profile) / 2**20:.0f} MiB read by this machine in the plan's month", time.time()))
    for name, words in (("heavy steps and simulator", [sys.executable, str(Path(__file__).resolve().parent / "local-capacity.py"), "status"]),
                        ("GitHub requests", ["gh", "api", "rate_limit", "--jq", '"\\(.resources.core.remaining) of \\(.resources.core.limit) left this hour"'])):
        try:
            done = subprocess.run(words, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
            lines = [x.strip() for x in done.stdout.splitlines() if x.strip()]
            out.append((name, "; ".join(lines[:4])[:300] if not done.returncode and lines else "unread", time.time()))
        except (OSError, subprocess.SubprocessError) as why:
            out.append((name, f"unread: {type(why).__name__}", time.time()))
    return out


def db_profiles():
    import configparser
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(db.files() / "pg_service.conf")
    return parser.sections()


def take(agent, area=None, lease="30 minutes", cwd=None, profile=None, ident=None, home=None, ram_gib=None):
    """(exit code, answer)."""
    rooms = [machine_room(ram_gib) if ram_gib else machine_room(), read_login(agent, home)]
    if ident and not all(r["name"] for r in rooms):
        return AWAY, {"away": "this machine or login has no reading of its own"}
    known = [r for r in rooms if r["name"]]
    for room in known:
        code, got = db.run("read", "room_now", {"name": room["name"]}, cwd=cwd, profile=profile)
        if code:
            return AWAY if code == db.AWAY else code, got
        taken = got["rows"][0]["taken"] if got["rows"] else 0
        code, got = db.run("do", "room_report", {
            "name": room["name"], "places": str(taken + room["free"]), "read_at": stamp(room["read_at"]),
            "offers": array(room["offers"]), "why": room["why"]}, cwd=cwd, profile=profile)
        if code:
            return code, got
    shut = [r["why"] for r in rooms if not r["free"]]
    if shut:
        return NONE, {"ok": True, "task": None, "why": "; ".join(shut), "machine_only": all(r["free"] for r in rooms[1:])}
    claim = {"lease": lease, "rooms": array([r["name"] for r in rooms])}
    code, got = db.run("do", "task_claim", {**claim, **({"area": area} if area else {}), **({"id": ident} if ident else {})}, cwd=cwd, profile=profile)
    if code:
        return code, got
    if not got["rows"]:
        return NONE, {"ok": True, "task": None, "why": "no open task fits here, another claim was first, or a reading is over 10 minutes old"}
    return 0, {"ok": True, "task": got["rows"][0]}


def main(argv=None):
    p = argparse.ArgumentParser(prog="config_rooms.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="word", required=True)
    for word in ("show", "take"):
        one = sub.add_parser(word)
        one.add_argument("--agent", choices=("claude", "codex"), default="claude")
        if word == "take":
            one.add_argument("--area")
            one.add_argument("--lease", default="30 minutes")
    for word in ("on", "off"):
        sub.add_parser(word).add_argument("profile")
    for word in ("start", "started"):
        one = sub.add_parser(word)
        one.add_argument("id")
        one.add_argument("--profile", required=True)
        if word == "start":
            one.add_argument("--agent", choices=("claude", "codex"), required=True)
        else:
            one.add_argument("attempt", type=int)
    sub.add_parser("rest")
    a = p.parse_args(argv)
    if a.word in ("on", "off"):
        switch(a.profile, a.word == "on")
        print(json.dumps({"on": on_for()}))
        return 0
    if a.word == "rest":
        for what, left, at in rest():
            print(f"{what}: {left} ({time.strftime('%H:%M', time.localtime(at)) if at else 'no reading'})")
        return 0
    if a.word in ("start", "started"):
        code, answer = start(a.id, a.agent, a.profile) if a.word == "start" else started(a.id, a.attempt, a.profile)
        print(json.dumps(answer, ensure_ascii=False))
        return code
    code, answer = (0, [machine_room(), login_room(a.agent)]) if a.word == "show" else take(a.agent, a.area, a.lease)
    import orchestrator_log
    orchestrator_log.signal("rooms-read", took=a.word == "take", machine=bool(answer[0]["name"]) if a.word == "show" else bool(answer.get("task") or answer.get("why")))
    print(json.dumps(answer, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
