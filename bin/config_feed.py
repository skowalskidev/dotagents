#!/usr/bin/env python3
"""What the config measures about itself also goes to its database, for the profile this config belongs to. Counts and results only, but for
messages between agents, whose text goes along when the profile is on in bin/item_sync.py and the text names no other profile's work.

  config_feed.py talk         messages between agents for each finished row, yesterday
  config_feed.py decisions [n]  n random decisions of the last day with their folder and source, for the nightly reader
  config_feed.py days [n]     the ten KPIs of the last n recorded days (default 1) as kpi_reading rows `kpi<n>.<name>`
  config_feed.py week         yesterday's ten KPIs beside the seven days before, from the record on this machine

Each write waits in a private folder and bin/config_db.py sends it later (a message with its hourly drain), so nobody waits for the database here. A row has an id
made from what it says: the same row sent twice stands there once. Nothing in here raises: the caller's own work is done.
"""
import json
import os
from pathlib import Path
import sys
import time
import uuid

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))

SPACE = uuid.UUID("5a7e6a0e-6e0b-4a39-8a43-6a5f0b6d8c11")
TEXT_MAX, WEEK = 2000, 7
LEVEL = {"orchestrator": "orchestrator", "sub-orchestrator": "lead", "reviewer": "lead"}


def later(verb, what, values, says, cwd=None, wanted=None):
    """Keeps one write for the next sender. False when this folder's profile has no database."""
    try:
        import config_db as db
        if db.of_a_test() or not (db.files() / "pg_service.conf").is_file():
            return False
        profile = db.profile_here(cwd or str(BIN.parent))
        row = {"verb": verb, "what": what, "values": {"id": str(uuid.uuid5(SPACE, says)), **values}, "login": db.login_for(profile, wanted)}
        db.keep(db.waiting_room(profile), row)
        return True
    except Exception:  # noqa: BLE001 - a feed never stops the work it reports on
        return False


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def evidence(sha, check, passed):
    """What one check said about one commit of the config."""
    return later("add", "evidence", {"commit_sha": sha, "check_name": check, "result": "pass" if passed else "fail"}, f"{sha} {check} {passed}")


def message(sender, recipient, text, cwd=None, at=None):
    """One message between two agents, by their roles."""
    try:
        import boundaries
        import config_db as db
        import item_sync
        import record_sync
        cwd = cwd or os.getcwd()
        profile = db.profile_here(cwd)
        text = str(text)[:TEXT_MAX]
        if not text.strip() or not profile in item_sync.on_for() or boundaries.names_other(text, profile) or record_sync.private(text, profile):
            return False
        to = LEVEL.get(recipient.split(" ")[-1], "worker")
        own = LEVEL.get(sender.split(" ")[-1], "worker")
        return later("do", "message_send", {"to": db.login_for(profile, to).partition(".")[0], "body": text}, f"{at or time.time()} {recipient} {text}", cwd, own)
    except Exception:  # noqa: BLE001 - the message itself goes out whatever happens here
        return False


def role_row(entry, terminal):
    """A message to a role as its row, from the kept form of bin/agent_roles.py kept_as. The same message gives the same id on every way."""
    import record_sync
    return dict(id=str(uuid.uuid5(SPACE, f"{terminal} {entry['at']} {entry['text']}")), sender=f"{terminal} on {record_sync.me()}", at=entry["at"], body=entry["text"],
                role=entry.get("area") or ("config" if entry.get("scope") == "config" else entry["role"]))


def role_message(profile, row, read_at=None):
    """Writes one message to a role, whole and at once, and with read_at that its holder has it. True when that stands there. False: a profile
    that is off, a text with a secret or another profile's work, or no database now."""
    try:
        import config_db as db
        import item_sync
        import record_sync
        if profile not in item_sync.on_for() or record_sync.private(row["body"], profile):
            return False
        values = {**row, "at": stamp(row["at"]), "read_at": read_at and stamp(read_at)}
        db.query(profile, db.login_for(profile), db.sql_for("do", "role_message", values))
        return True
    except Exception:  # noqa: BLE001 - away, over the plan, or a database without this function
        return False


def role_messages():
    """[(profile, row)] of the messages that wait for whoever holds their role. None when a database gave no answer."""
    try:
        import config_db as db
        return [(profile, row) for profile in db.services().sections() for row in db.query(profile, db.login_for(profile), (
            "select coalesce(json_agg(x), '[]') from (select id, role, sender, body, extract(epoch from created_at)::float8 as at from config.message "
            "where role is not null and read_at is null order by created_at limit 200) x;"))]
    except Exception:  # noqa: BLE001 - a later look asks again
        return None


def ten(row):
    return {int(k): v for k, v in (row.get("ten") or {}).items() if v.get("value") is not None and not v.get("unread")}


def days(count=1):
    """How many readings were kept back for the sender: the ten of the Orchestrator's row of each of the last days."""
    import kpi
    rows, sent = kpi.day_rows(), 0
    for date in sorted({r["day"] for r in rows})[-count:]:
        row = kpi.lead_row(rows, date) or {}
        at = kpi.day_start(date) + 86399 if row else 0
        for number, got in ten(row).items():
            sent += later("add", "kpi_reading", {"kpi": f"kpi{number}.{kpi.TEN[number - 1]}", "value": str(got["value"]),
                                                 "cases": str(max(1, int(row.get("requests") or 1))), "measured_at": stamp(at)}, f"kpi{number} {date} {got['value']}")
    return sent


def week(rows=None):
    """{number: (yesterday, mean of the seven days before, how many days that rests on, True when it got worse past its target)}."""
    import kpi
    rows = kpi.day_rows() if rows is None else rows
    dates = sorted({r["day"] for r in rows})
    if not dates:
        return {}
    last, before = ten(kpi.lead_row(rows, dates[-1]) or {}), [ten(kpi.lead_row(rows, d) or {}) for d in dates[-1 - WEEK:-1]]
    out = {}
    for number, got in sorted(last.items()):
        old = [b[number]["value"] for b in before if number in b]
        mean = sum(old) / len(old) if old else None
        target, up = kpi.DAY_TARGETS[number][:2]
        worse = mean is not None and bool(got.get("miss")) and (got["value"] < mean if up else got["value"] > mean)
        out[number] = (got["value"], mean, len(old), worse)
    return out


def talk():
    """Yesterday's messages between agents for each finished row, kept as kpi_reading `messages.per_finished`."""
    import agent_door
    sent, ended = agent_door.per_finished()
    if sent is None or ended is None:
        return "messages per finished row: unread"
    if not ended:
        return "messages per finished row: no row was finished"
    later("add", "kpi_reading", {"kpi": "messages.per_finished", "value": f"{sent / ended:.2f}", "cases": str(ended),
                                 "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, time.strftime("%Y-%m-%d messages.per_finished"))
    return f"{sent} messages between agents for {ended} finished rows: {sent / ended:.1f} each"


def decisions(n=10, now=None):
    """N random decisions of the last day, by the ledger that holds them: what a fresh reader compares with their source."""
    import random
    import agent_door
    import decision_ledger
    import obligations
    since, found = (now or time.time()) - 86400, []
    for root in map(str, obligations.store_roots()):
        try:
            for ident, row in decision_ledger.replay(Path(root)).items():
                at = row.get("ts") or row.get("at") or 0
                if (agent_door._at(at) if isinstance(at, str) else float(at)) >= since:
                    found.append((root, ident, " ".join(str(row.get("quote") or "").split())[:300], str(row.get("source_message") or row.get("session") or "")))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return random.sample(found, min(n, len(found)))


def week_line(rows=None):
    import kpi
    got = week(rows)
    if not got:
        return "KPIs against the week before: unread (no recorded day)"
    return "KPIs against the 7 days before: " + ", ".join(
        f"{kpi.TEN[n - 1]} {now:g} ({'no day before' if mean is None else f'{mean:.3g} over {count}'}){' WORSE' if worse else ''}" for n, (now, mean, count, worse) in got.items())


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["days"]:
        print(f"config-feed: {days(int(argv[1]) if argv[1:] else 1)} readings kept for the database")
        return 0
    if argv == ["week"]:
        print(week_line())
        return 0
    if argv == ["talk"]:
        print(talk())
        return 0
    if argv[:1] == ["decisions"]:
        for root, ident, quote, source in decisions(int(argv[1]) if argv[1:] else 10):
            print(f"{ident} | {root} | from {source or 'NO SOURCE'} | {quote}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
