#!/usr/bin/env python3
"""The one ordered list of open work, 1 to n: open pull requests, his asks, config work, queued jobs. It stands in the config database
(`config.task`, view `task_ranked`) and nowhere else, so every machine reads the same order.

  priorities.py [--top 10]                 the first ten for the chat, the whole list on the page behind it, and which rows lack a fact
  priorities.py order "<his words>"        his order: `ok`, or moves: `menu 2`, `#12 before #34`, `reports after #12; menu 4`
  priorities.py set <name|#n> [--title "<plain words, makes a new row>"] [--said "<some of his words>"] [--parent <name|#n>]
        [--member "<what a member gets, or he>"]
        [--usd <revenue a week, 0 = none> (--measured "<where it was read>" | --guess "<what it rests on>")] [--people <a week>] [--hours <left>]
        [--due "2026-12-31 14:00"|none] [--after <name|#n> ...] [--waits "<what no machine speeds up>"] [--done|--drop "<outcome>"]
  priorities.py put "<name|#n>" "<before which one, or a number>" --why "<reason>"    a lead's own decision, shown as the lead's; his places beat it
  priorities.py join "<double>" "<the row that stays>" [<more, when its parts are several>] --why "<why the same work>"
                                           closes the double; his place of it goes to each row that stays and stood worse, as his place
  priorities.py fill                       take in this machine's queued jobs that are about no open pull request; ends those that left the queue

A row made from his words points to his message (`--said`), which stands whole and unchanged behind it; our title is only a name for it. One
message that asks five things gives five rows with the same message. A step of a plan is a row with a `--parent`.
Order: a date within a day; then a date within 7 days, or money that waits for this row; then revenue a week for each hour of work left. His
place beats all of it and holds until he changes it. Revenue a week over the people who meet it is revenue per user; at the same spend it
moves LTV:CAC alike. In a folder of a work profile the list is that profile's; anywhere else those of all profiles in one.
"""
import argparse
import collections
import concurrent.futures
import contextlib
import datetime as dt
import heapq
import html
import json
import math
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import config_db as db  # noqa: E402
from data_broker import without_sign_in_codes  # noqa: E402
import overview  # noqa: E402

REASON = 100  # the line under a name, on a phone
LINE = 120  # a source, a wait or a name: one line on a phone
NAME = 60  # the name of a row made from his words; the page has all of them
# The rows in their order, and before them the one number that a new row changes in all others: so a write brings one row to each machine, not all.
READ = """with one as materialized (select n, facts_n, to_jsonb(r) - 'n' - 'facts_n' as facts from config.task_ranked r)
  select json_agg(x.part order by x.n) from (select 0 as n, coalesce(jsonb_agg(facts_n order by n), '[]') as part from one union all select n, facts from one) x;"""
HIS = ("ok", "move")  # who gave a row its place: he agreed to the list, he moved it; "lead" is the third
FAULTS = "config-repair"  # what the config's own checks found: they take these themselves


OLD_S = 20  # what a pass may go by: bin/config_db_line.py has the copy confirmed more often than that


def read(cwd, fresh_s=0):
    """Every open row of the profiles this folder may see, in one order: as it is now, or for a pass as it was less than `fresh_s` ago."""
    profiles = overview.profiles_for(cwd)
    if not profiles:
        raise db.Away("no database is set up on this machine: config_db_setup.py setup <profile>")

    def ranked(profile):  # the two empty fields: this version can run minutes before its SQL file does
        places, *rows = db.if_changed(profile, db.login_for(profile), READ, fresh_s)
        shown = lambda r: {k: without_sign_in_codes(r[k]) for k in ("title", "said_words") if r.get(k)}  # noqa: E731
        return [{"before": None, "over": [], **r, **shown(r), "facts_n": n, "profile": profile} for r, n in zip(rows, places)]
    with concurrent.futures.ThreadPoolExecutor(len(profiles)) as many:
        lists = list(many.map(ranked, profiles))
    rows = joined(lists)
    names, asks = {r["ref"]: name(r) for r in rows if by_words(r)}, asked()
    said = lambda ref: names.get(ref, "another task of yours" if ref.startswith("ob ") else ref)  # noqa: E731
    return [{**r, "parent": r["parent"] and said(r["parent"]), "after": [*map(said, r["after"])], "blocks": [*map(said, r["blocks"])], "asks": asks.get((r["project"], r["ref"]), 0)} for r in rows]


def asked():
    """{(project, "#12"): how many of his messages still wait under that pull request}, as the pass that last read his asks left it (_enlist): the
    asks are read there and not for each look at the list, and no database is asked for them."""
    out = {}
    for file in (db.waiting_room("_all") / "enlisted").glob("*.asks"):  # none yet is no asks: reading makes no folder
        with contextlib.suppress(OSError, ValueError, KeyError):
            kept = json.loads(file.read_text(encoding="utf-8"))
            out.update({(kept["project"], f"#{n}"): many for n, many in kept["asks"].items()})
    return out


def in_work(rows):
    """The rows as he sees them: one of his asks whose lead wrote its next step, or whose pull request has ended, has somebody. For the eye alone: the
    look that hands out work reads the rows as they are. 31 Dec 2026: the load balancer, in work all day, stood there as if nobody had it."""
    steps, open_ones = {}, {(r["project"], r["ref"]) for r in rows}
    for file in (db.waiting_room("_all") / "enlisted").glob("*.asks"):
        with contextlib.suppress(OSError, ValueError, KeyError):
            kept = json.loads(file.read_text(encoding="utf-8"))
            steps.update({(kept["project"], ref): step for ref, step in kept["steps"].items()})
    def seen(row):
        if not by_words(row) or row["waits_for"] not in ("", NOBODY):
            return row
        ended = re.fullmatch(r"#\d+", row["parent"] or "") and (row["project"], row["parent"]) not in open_ones
        step = steps.get((row["project"], row["ref"])) or (f"{row['parent']} is merged or closed, its lead looks whether this is live" if ended else "")
        return {**row, "waits_for": "", "step": f"in work: {step}"} if step else row
    return [*map(seen, rows)]


def still(row):
    return f"{row['asks']} of your messages still open" if row["asks"] else ""


def joined(lists):
    """Lists of several databases as one: each keeps its own order, and his places count on one scale."""
    def key(r):  # the view's own order, so that two of them can be compared
        each_hour = -r["people"] / (r["hours_left"] or 4) if r["people"] is not None else 1
        return (r["spot"] is None, r["spot"] or 0, r["placed_by"] in HIS, r["lane"], r["by_when"] or "" if r["lane"] == 0 else "", -r["usd_hour"], r["area"] == FAULTS,
                r["usd_week"] is None, each_hour, r["facts_n"])
    def groups(some):  # a row a lead put beside another goes with the next one of its own list, wherever that lands
        group = []
        for row in some:
            group.append(row)
            if not row["before"]:
                yield key(row), group
                group = []
        if group:
            yield (True, math.inf), group
    rows = [r for _, group in heapq.merge(*map(groups, lists), key=lambda g: g[0]) for r in group]
    for n, row in enumerate(rows, 1):
        row["n"] = n
    return rows


def look(profile):
    """One question, after which the copy here is as new as this moment."""
    db.if_changed(profile, db.login_for(profile), READ)


def kept_ranks(cwd):
    return db.private(db.waiting_room("_all"), "priorities") / f"{'-'.join(overview.profiles_for(cwd)) or 'none'}.json"


def ranks(cwd=".", fresh_s=60):
    """{project: {ref: n}} of every open row, 1 goes first: the one small call for a program that asks who is number 1 and what stands above what.
    A pull request's ref is `#12`, a queued job's its label. Read again after `fresh_s`; with the database away the last answer stands. {} = none."""
    kept = kept_ranks(cwd)
    with contextlib.suppress(OSError, ValueError):
        if time.time() - kept.stat().st_mtime < fresh_s:
            return json.loads(kept.read_text(encoding="utf-8"))
    out = {}
    try:
        for row in read(cwd, OLD_S):
            out.setdefault(row["project"], {})[row["ref"] or row["title"]] = row["n"]
    except (db.Away, db.Refused):
        with contextlib.suppress(OSError, ValueError):
            out = json.loads(kept.read_text(encoding="utf-8"))
    atomic_file.write_text(kept, json.dumps(out), mode=0o600)  # after a failed read too: the next one is due in `fresh_s`, not at each call
    return out


def by_words(row):
    """Whether its ref is only our id of what he typed (`ob work-ask-...`): he never sees one, its title is its name."""
    return row["ref"].startswith("ob ")


def name(row):
    """What he reads and types back: a comma or "then" would end his move (moves)."""
    return cut(re.sub(r"[,;`]|\bthen\b", "", row["title"]), NAME).rstrip(".") if by_words(row) else row["ref"] or row["title"]


def message(profile, words):
    """The id of the one message of his that holds these words: he said it, so it is never typed again here."""
    import obligations
    rows = db.query(profile, db.login_for(profile), "select coalesce(json_agg(x), '[]') from (select id, at, left(words, 90) as words from config.fact where kind = 'said' and "
                    f"not starts_with(words, {db.literal(obligations.DICTATED)}) and (id::text = {db.literal(words)} or position(lower({db.literal(words)}) in lower(words)) > 0) order by at desc limit 9) x;")
    if len(rows) != 1:
        raise ValueError(f"--said {words!r}: " + ("no message of his holds these words" if not rows else "several do, name the id: " + "; ".join(f"{r['id']} ({r['words']})" for r in rows)))
    return rows[0]["id"]


def lacks(row):
    """The facts this row still needs before he can judge its place."""
    if row["area"] == FAULTS:
        return []
    return [flag for flag, there in (("--member", row["member"]), ("--usd", row["usd_week"] is not None), ("--hours", row["hours_left"])) if not there]


# ------------------------------------------------------------------ what he reads
def worth(row):
    if row["usd_week"] is None:
        return "**no fault of a member, found by our own checks**" if row["area"] == FAULTS else "**its number is missing**"
    each = f", ${row['usd_week'] / row['people']:.2f} per user" if row["usd_week"] and row["people"] else ""
    return (f"**${row['usd_week']:,.0f} a week{each}**" if row["usd_week"] else "**No sales effect**") + f" ({row['worth']}: {row['worth_why'].rstrip('.')})"


def waits(row):
    """What it waits for, said to him, without the parts that name only what has ended."""
    if row["waits_for"] == NOBODY:
        return ""  # said by itself
    said = re.sub(r"(?i)\b(?:his|Simon's) (merge word|word|answer|choice|ok)\b", r"your \1", row["waits_for"].rstrip("."))
    parts = re.split(r"(,\s*(?:and\s+|then\s+)?|;\s*|\s+and\s+)", said)
    left = [(gap, part) for gap, part in zip(["", *parts[1::2]], parts[::2]) if not (refs := re.findall(r"#\d+", part)) or set(refs) - set(row["over"])]
    return "".join(("" if n == 0 else gap) + part for n, (gap, part) in enumerate(left))


def by_when(row, now):
    if row["due"]:
        due = overview.when(row["due"])
        return f"must be out by {overview.clock(due, now)}" if due > now else f"overdue since {overview.clock(due, now)}"
    return f"done ~{overview.clock(overview.when(row['until']), now)}" if row["until"] and overview.when(row["until"]) > now else ""


def who_put(row):
    return {"move": "you put it here", "lead": f"the lead put it here: {row['placed_words']}"}.get(row["placed_by"], "new since your order" if row["spot"] is not None and row["placed_by"] is None else "")


def reason(row, now):
    """Why it stands where it stands, then what is left and what it waits for: all of it, for the page."""
    out = [worth(row)]
    if row["usd_freed"]:
        out.append(f"${row['usd_freed']:,.0f} a week waits for it")
    if row["parent"]:
        out.append(f"a step of {row['parent']}")
    if row["blocks"]:
        out.append("holds up " + ", ".join(row["blocks"]))
    first = [ref for ref in row["after"] if ref not in row["waits_for"]]
    if first:
        out.append("comes after " + ", ".join(first))
    out += [", ".join(filter(None, (f"{row['hours_left']:g} h left" if row["hours_left"] else "", by_when(row, now) or "no time yet")))]
    if waits(row):
        out.append(("your choice: " if row["pick"] == "his" else "waits for ") + waits(row))
    out += [who_put(row), row["waits_for"] == NOBODY and NOBODY, row.get("step"), still(row)]
    return " ".join(overview.stop(part[0].upper() + part[1:]) for part in out if part)


def cut(text, room):
    """Whole words that fit, with a mark where more follows."""
    text = " ".join(text.split())
    return text if len(text) <= room else text[:room - 1].rsplit(" ", 1)[0].rstrip(",;:.") + "\u2026"


def shortly(row, now):
    """The one line under its name on a phone: the money, then what decides its place. The rest is on the page."""
    each = f", ${row['usd_week'] / row['people']:,.2f} per user" if row["usd_week"] and row["people"] else ""
    money = f"${row['usd_week']:,.0f} a week{each}" + (" (guess)" if row["worth"] == "guess" else "") if row["usd_week"] else "no sales effect" if row["usd_week"] == 0 else worth(row).strip("*")
    after = [ref for ref in row["after"] if ref not in row["waits_for"]]
    out = money
    for part in filter(None, (by_when(row, now), row.get("step"), who_put(row), row["waits_for"] == NOBODY and NOBODY, waits(row) and ("your choice: " if row["pick"] == "his" else "waits for ") + waits(row), after and "after " + ", ".join(after),
                              row["hours_left"] and f"{row['hours_left']:g} h left")):
        room = REASON - len(out) - 2
        if len(part) <= room or room >= 25:
            out += ". " + cut(part[0].upper() + part[1:], room).rstrip(".")
    out += still(row) and ". " + still(row)  # on top of the room: in it, it took the place of "waits for your merge word"
    return overview.stop(out[0].upper() + out[1:]).replace("\u2026.", "\u2026")


def label(row):
    """What it is, in words a person knows."""
    text = row["body"] if row["area"] == FAULTS else row["member"] or re.sub(r"^(\s*\[[^\]]+\])+\s*", "", row["title"])
    return overview.stop(overview.plain(text)[:200])


def line(row, now):
    ref = f"[{row['ref']}]({row['url']}) " if row["url"] else f"`{name(row)}` " if row["ref"] else ""
    what = label(row)
    more = "" if what.rstrip(".") == row["ref"] or by_words(row) and not row["member"] else cut(what, REASON)
    return f"{row['n']}. {ref}{more}".rstrip() + f"\n   {shortly(row, now)}"


def reply(rows, now, top=10, page=""):
    empty = [r for r in rows if lacks(r)]
    faults = sum(r["area"] == FAULTS for r in rows)
    agreed = max((r["placed_at"] for r in rows if r["placed_at"]), default="")
    out = [f"**Your order for today, the first {min(top, len(rows))} of {len(rows)}.** " + (f"You last set it at {overview.clock(overview.when(agreed), now)}." if agreed else
           "Worked out from money for each hour of work left. It runs as shown until you change it."), "", *(line(r, now) for r in rows[:top]), "",
           "Say `ok`, or move rows: `" + (f"{name(rows[min(top, len(rows)) - 1])} 2" if rows else "name 2") + "`" + (f", `{name(rows[1])} before {name(rows[0])}`" if rows[1:] else "") + "."]
    if page:
        out.append(f"The whole list, 1 to {len(rows)}" + (f" ({faults} are faults our own checks found)" if faults else "") + f": [the page]({page})")
    if empty:
        out += ["", f"For the lead, before he sees this: {len(empty)} rows lack a fact.", *(f"- {r['n']}. {name(r)}: {' '.join(lacks(r))}" for r in empty)]
    return "\n".join(out) + "\n"


def page(rows, now):
    e = html.escape
    cells = ("place", "what", "why", "alone")
    body = "".join("<tr>" + "".join(f"<td data-k='{k}'>{v}</td>" for k, v in zip(cells, (
        r["n"], (f"<a href='{e(r['url'], True)}'>{e(r['ref'])}</a> " if r["url"] else f"<code>{e(name(r))}</code> " if r["ref"] and (r["member"] or not by_words(r)) else "") + e(label(r)) + (
            f"<details><summary>Your words, {overview.clock(overview.when(r['said_at']), now)}</summary><blockquote>{e(r['said_words'])}</blockquote></details>" if r["said_words"] else ""),
        re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", e(reason(r, now))), r["facts_n"]))) + "</tr>" for r in rows)
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Priorities</title><style>{overview.STYLE}</style>"
            f"<h1>Priorities, {overview.clock(now, now)}</h1><p>{len(rows)} open. The last column is the place the facts alone would give.</p>"
            f"<div class=t><table><tr><th>Place<th>What<th>Why here<th>By the facts</tr>{body}</table></div>")


def show(cwd, top=10, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = in_work(read(cwd))
    path = overview.page_file(["priorities", *overview.profiles_for(cwd)])
    atomic_file.write_text(path, page(rows, now), mode=0o600)
    return reply(rows, now, top, str(path))


# ------------------------------------------------------------------ his order
def exact(rows, words):
    """The rows with this number or printed name, typed back with or without its marks and its dots."""
    bare = lambda said: said.strip().strip("`\"'\u2026").lower()  # noqa: E731
    return [r for r in rows if bare(words) in (r["ref"].lower(), r["ref"].lower().lstrip("#"), bare(name(r)))]


def find(rows, words, say=name):
    """The one row he means: its number or name, else the only one whose words hold his. `say` names a row to the reader when several do."""
    hits, words = exact(rows, words), words.strip().strip("`\"'\u2026").lower()
    hits = hits or [r for r in rows if all(
        re.search(rf"\b{re.escape(w.rstrip('s') or w)}", f"{r['ref']} {r['title']} {r['member']}".lower()) for w in words.split())]
    if len(hits) != 1:
        raise ValueError(f"{words!r} names " + ("no open row" if not hits else "several: " + ", ".join(map(say, hits[:8]))))
    return hits[0]


def moves(rows, words):
    """[(row, how, target)] of his words. `ok` alone is none; anything else that is no move raises."""
    out = []
    for part in filter(None, (p.strip().rstrip(".") for p in re.split(r"[;,\n]|\band then\b", words))):
        if re.fullmatch(r"(?i)ok(ay)?|yes|good", part):
            continue
        near, to = re.fullmatch(r"(?i)(.+?)\s+(before|after)\s+(.+)", part), re.fullmatch(r"(?i)(.+?)\s+(?:to |goes |is |as )?(\d+)", part)
        if near and not (to and exact(rows, to[1])):  # a name may hold one of the two words itself
            out.append((find(rows, near[1]), near[2].lower(), find(rows, near[3])))
        elif to and int(to[2]):
            out.append((find(rows, to[1]), "to", int(to[2])))
        else:
            raise ValueError(f"{part!r} is no move: write `ok`, `<name> 2` or `<name> before <name>`")
    return out


def placed(rows, words):
    """(the rows in his new order, those whose place changes). Any answer agrees to the list as shown; a move then changes its one row."""
    todo, before = moves(rows, words), {r["id"]: (r["place"], r["placed_by"]) for r in rows}
    if any(r["placed_by"] not in HIS for r in rows):
        rows = [dict(r, place=n, placed_by="move" if r["placed_by"] == "move" else "ok") for n, r in enumerate(rows, 1)]
    else:
        rows = [dict(r) for r in rows]
    for row, how, target in todo:
        row = next(r for r in rows if r["id"] == row["id"])
        rows.remove(row)
        at = target - 1 if how == "to" else next(i for i, r in enumerate(rows) if r["id"] == target["id"]) + (how == "after") if target["id"] != row["id"] else None
        if at is None:
            raise ValueError(f"{name(row)} cannot stand before itself")
        at = min(at, len(rows))
        above, below = rows[at - 1]["place"] if at else None, rows[at]["place"] if at < len(rows) else None
        row.update(placed_by="move", place=1 if above is below is None else below - 1 if above is None else above + 1 if below is None else (above + below) / 2)
        rows.insert(at, row)
    for n, row in enumerate(rows, 1):
        row["n"] = n
    return rows, [r for r in rows if before[r["id"]] != (r["place"], r["placed_by"])]


def order(cwd, words, now=None):
    import obligations
    if obligations.DICTATED.strip() in words:
        raise ValueError("a dictated or pasted message moves no place: he types the move")
    now = now or dt.datetime.now(dt.timezone.utc)
    rows, changed = placed(read(cwd), words)
    for profile in dict.fromkeys(r["profile"] for r in changed):
        mine = [{"id": r["id"], "place": r["place"], "by": r["placed_by"]} for r in changed if r["profile"] == profile]
        call(profile, "task_place", {"rows": json.dumps(mine), "words": safe(words, profile)})
    return "Stored as your order:\n" + "\n".join(line(r, now) for r in rows[:10]) + "\n"


def put(cwd, words, target, why):
    """A lead's own decision: this row goes before another, or to a number, for a reason that is shown as the lead's. No row he placed moves, and
    none goes above one he moved himself."""
    if not why or len(why) > REASON:
        raise ValueError(f'--why "<your reason>", at most {REASON} characters: he reads it beside the place')
    rows = read(cwd)
    row = find(rows, words)
    if row["placed_by"] in HIS:
        raise ValueError(f"{name(row)} has his place: only his own words move it (`order`)")
    held = [name(r) for r in rows if r["before"] == row["id"]]
    if held:
        raise ValueError(f"a lead put {', '.join(held)} before {name(row)}: move that first, or its place is lost")
    rest = [r for r in rows if r["id"] != row["id"]]
    at = min(int(target), len(rest)) - 1 if target.isdigit() and int(target) else rest.index(find(rest, target))
    at = max([at, *(i + 1 for i, r in enumerate(rest) if r["placed_by"] == "move")])
    goal = next((r for r in rest[at:] if not r["before"] and r["profile"] == row["profile"]), None)
    if goal is None:
        raise ValueError(f"nothing of its own side stands behind that place: {name(row)} stays where the facts put it")
    above, below = [r["place"] for r in rest[:at] if r["before"] == goal["id"]], [r["place"] for r in rest[at:] if r["before"] == goal["id"]]
    place = (above[-1] + below[0]) / 2 if above and below else above[-1] + 1 if above else below[0] - 1 if below else 1
    call(row["profile"], "task_place", {"rows": json.dumps([{"id": row["id"], "place": place, "by": "lead", "before": goal["id"]}]), "words": safe(why, row["profile"])})
    return f"{name(row)} stands at {next(r['n'] for r in read(cwd) if r['id'] == row['id'])}, as the lead's decision: {why}"


def dropped(profile, words, keep):
    """A double that was closed before it was joined, by its ref or whole title: the list no longer shows it, its row still has its place. It counts
    only for the rows that its closing words name. `newer`: those of them that got a place after it was closed."""
    said, ids = db.literal(called(words.strip().strip("`\"'\u2026")).lower()), ", ".join(db.literal(r["id"]) for r in keep)
    found = db.query(profile, db.login_for(profile), "select coalesce(json_agg(x), '[]') from (select d.id, d.project, d.ref, d.title, d.place, d.placed_by, d.placed_words, d.said, d.outcome, "
                     f"array(select s.id from config.task s where s.id in ({ids}) and s.placed_at > d.finished_at) as newer from config.task d "
                     f"where d.status = 'dropped' and {said} in (lower(d.ref), lower(d.title))) x;")
    if len(found) != 1:
        raise ValueError(f"{words!r} names " + ("several closed rows" if found else "no open row and no closed double (its number or whole name)"))
    for row in keep:
        if not any(re.search(rf"(?<![\w#-]){re.escape(x)}(?![\w-])", found[0]["outcome"] or "", re.I) for x in (row["ref"], name(row)) if x):
            raise ValueError(f"{name(found[0])} was not closed as a double of {name(row)}: its row says {found[0]['outcome']!r}")
    return found[0]


def join(cwd, double, stays, why):
    """Two rows are the same work: the double is closed, and the place he gave it goes to each row that stays and stands worse, with his mark and
    his words of both. It gives no other place than the double's own, and none for a double that had none of his."""
    if not why or len(why) > REASON:
        raise ValueError(f'--why "<why they are the same work>", at most {REASON} characters: it stays on both rows')
    rows = read(cwd)
    keep, hits = [find(rows, words) for words in stays], exact(rows, double)  # never by some of its words: this one gets closed
    profile = keep[0]["profile"]
    if len(hits) > 1:
        raise ValueError(f"{double!r} names several: " + ", ".join(map(name, hits[:8])))
    gone = hits[0] if hits else dropped(profile, double, keep)
    if any(r["profile"] != profile for r in [*keep, *hits]):
        raise ValueError("rows of two profiles are never the same work")
    if any(r["id"] == gone["id"] for r in keep) or not gone["ref"]:
        raise ValueError(f"{name(gone)}: a double needs a ref of its own and another row that stays")
    by_id = {r["id"]: r for r in rows}

    def worse(row):
        if gone["placed_by"] not in HIS or (row["placed_by"], gone["placed_by"]) == ("move", "ok"):  # his own hand on a row is the stronger word
            return False
        if row["placed_by"] in HIS:
            return gone["place"] < row["place"]
        spot = by_id.get(row["before"], row)["spot"]  # without a place of his it may stand by the double's: that one ends now
        return spot is None or gone["place"] <= spot
    move = [r for r in keep if worse(r)]
    late = [name(r) for r in move if r["id"] in gone.get("newer", ())]
    if late:
        raise ValueError(f"he placed {', '.join(late)} after {name(gone)} was closed: that newer place stands")
    for row in keep:  # the places first: a write that fails leaves the double open, and the same call does the rest
        if row in move:
            words = f"{gone['placed_words']} [the place of its double {name(gone)}: {why}]"
            if row["placed_by"] in HIS:
                words += f" [its own place was {row['place']:g}: {row['placed_words']}]"
            call(profile, "task_place", {"rows": json.dumps([{"id": row["id"], "place": gone["place"], "by": gone["placed_by"]}]), "words": safe(words, profile)})
        if gone["said"] and not row["said"]:
            call(profile, "task_set", {"project": row["project"], "ref": row["ref"], "facts": json.dumps({"said": gone["said"]})})
    if hits:
        closed = {"status": "dropped", "outcome": f"joined into {', '.join(r['ref'] or name(r) for r in keep)}: {why}"}
        call(profile, "task_set", {"project": gone["project"], "ref": gone["ref"], "facts": safe(json.dumps(closed, ensure_ascii=False), profile)})
    after = read(cwd)
    now = {r["id"]: r["n"] for r in after}
    out = [f"{name(r)} stands at {now[r['id']]} of {len(after)} (was {r['n']}), " + (f"with his place of {name(gone)}." if r in move else "its own place kept.") for r in keep]
    out.append(f"{name(gone)} " + ("is closed as the double." if hits else "was closed before."))
    if hits and by_words(gone):
        out.append(f"His ask behind it is still open: obligations.py close {gone['ref'][3:]} ...")
    return "\n".join(out)


# ------------------------------------------------------------------ what a lead writes
def call(profile, function, values):
    """One write that needs its answer: Refused and Away go to the caller, nothing waits on this machine. The next ranks() reads anew."""
    try:
        got = db.query(profile, db.login_for(profile), db.sql_for("do", function, values))
    finally:  # one without an answer may have gone through
        db.wrote(profile)
    for kept in db.private(db.waiting_room("_all"), "priorities").glob("*.json"):
        with contextlib.suppress(OSError):
            os.utime(kept, (0, 0))
    return got


def safe(text, profile):
    import record_sync
    if record_sync.private(text, profile):
        raise ValueError("this holds what looks like a key, or names work of another profile")
    return text


def called(ref):
    return f"#{ref}" if ref.isdigit() else ref


def facts(args):
    """The facts of one `set`, or ValueError with what is missing."""
    out = {k: getattr(args, k) for k in ("title", "member", "people") if getattr(args, k) is not None}
    source = args.measured or args.guess
    if (args.usd is None) != (source is None):
        raise ValueError('--usd goes with --measured "<where it was read>" or --guess "<what it rests on>"')
    if source is not None:
        out.update(usd_week=args.usd, worth="measured" if args.measured else "guess", worth_why=source)
    if args.hours is not None:
        out["hours_left"] = args.hours
    if args.due:
        out["due"] = None if args.due == "none" else overview.until(args.due)
    if args.waits is not None:
        out["waits_for"] = args.waits
    if args.parent:
        out["parent"] = None if args.parent == "none" else called(args.parent)
    if args.after is not None:
        out["blocked_by"] = [called(a) for a in args.after if a]
    if args.done or args.drop:
        out.update(status="done" if args.done else "dropped", outcome=args.done or args.drop)
    long = [k for k in ("title", "worth_why", "waits_for") if len(str(out.get(k) or "")) > LINE] + ["member"] * (len(out.get("member") or "") > overview.LINE)
    if long:
        raise ValueError(f"{', '.join(long)}: one line on a phone, at most {LINE} characters (member {overview.LINE})")
    return out


def set_facts(cwd, ref, said, words=""):
    """Writes them, then says where the row stands now and whom it moves behind."""
    import record_sync
    profile = db.profile_here(cwd)
    ours = [r for r in read(cwd) if r["profile"] == profile]

    def ref_of(words):  # a lead tells two of one name apart by the id
        return find(ours, words, lambda r: f"{name(r)} ({r['ref']})")["ref"]
    ref = called(ref) if "title" in said and not exact(ours, ref) else ref_of(ref)  # with a title, what is no row's whole name is a new row
    said.update({k: ref_of(v) if isinstance(v, str) else [*map(ref_of, v)] for k, v in said.items() if k in ("parent", "blocked_by") and v})
    known = next((r for r in ours if r["ref"] == ref), None)
    project = known["project"] if known else record_sync.project(cwd)
    if words:
        said["said"] = message(profile, words)
    if not said:
        raise ValueError("name at least one fact")
    call(profile, "task_set", {"project": project, "ref": ref, "facts": safe(json.dumps(said, ensure_ascii=False), profile)})
    if "status" in said:
        return f"{name(known) if known else ref}: {said['status']}, off the list."
    rows = read(cwd)
    row = next(r for r in rows if r["ref"] == ref and r["project"] == project and r["profile"] == profile)
    behind = rows[row["n"]] if row["n"] < len(rows) else None
    if known:
        return f"{name(row)} stands at {row['n']} of {len(rows)}" + (f" (was {known['n']})." if known["n"] != row["n"] else ".")
    text = f"{name(row)} goes in as number {row['n']}" + (f", {name(behind)} moves behind." if behind else ", at the end.")
    out = rows[10] if row["n"] <= 10 < len(rows) else None
    return text + (f" That pushes {name(out)}, which he agreed to, out of the first ten: ask him." if out and out["placed_by"] in HIS else "")


def homes(parked):
    """({(profile, project): rows}, labels without one). A folder that stands on another machine counts by its name."""
    import record_sync
    by, lost, names = {}, [], {}
    folder = lambda row: str(row.get("project_root") or row.get("cwd") or "")  # noqa: E731
    for row in parked:
        path = Path(folder(row))
        if folder(row) and path.name not in names and path.is_dir():
            with contextlib.suppress(ValueError):  # no git origin: it counts as one without a project, the others go in
                names[path.name] = db.profile_here(path), record_sync.project(path)
    for row in parked:
        home = next((names[part] for part in reversed(Path(folder(row)).parts) if part in names), None)
        by.setdefault(home, []).append(row) if home else lost.append(row["label"])
    return by, lost


def jobs(parked, known, about):
    """{ref: title} of the queue's rows that are about no open pull request. A row of the promised results goes by its text, not by its id; a
    parked chat (`resume ...`) is a place to go on, not a task."""
    out = {}
    for row in parked:
        if row["label"].startswith("resume ") or about(row, known):
            continue
        promised = re.match(r"Open obligation [\w-]+: (.+?)(?: Next: |$)", " ".join((row.get("brief") or "").split()))
        out[row["label"]] = (promised[1] if promised else row["label"])[:LINE]
    return out


def fill(cwd):
    """This machine's queue, until the queue itself reads the list. Nothing here has a number yet: the lead gives it one."""
    import machine_allocator
    import record_sync
    import work_queue
    known = work_queue.known_prs()
    by, lost = homes(machine_allocator.read_parked())
    mark, told, open_now = f"queue of {record_sync.me()}", {"new": 0, "ended": 0, "kept here": 0}, read(cwd, OLD_S)
    for (profile, project), rows in by.items():
        if profile not in overview.profiles_for(cwd):
            continue
        here = {r["ref"]: r for r in open_now if r["profile"] == profile and r["project"] == project}
        found = jobs([r for r in rows if f"ob {r.get('typed')}" not in here], known, work_queue.job_pr)  # what he typed stands there already
        for ref, title in found.items():
            if ref in here:
                continue
            try:
                call(profile, "task_set", {"project": project, "ref": ref, "facts": safe(json.dumps({"title": title, "area": mark}, ensure_ascii=False), profile)})
                told["new"] += 1
            except ValueError:
                told["kept here"] += 1
        for ref in [r for r, row in here.items() if row["area"] == mark and r not in found]:
            call(profile, "task_set", {"project": project, "ref": ref, "facts": json.dumps({"status": "done", "outcome": "left the queue"})})
            told["ended"] += 1
    return ", ".join(f"{v} {k}" for k, v in told.items()) + (f". Add by hand, their folder names no project here: {'; '.join(lost)}" if lost else "")


# ------------------------------------------------------------------ what he types comes in by itself
# Simon, 31 Dec 2026: "so that I can just throw tasks at you and you [queue] them in the correct priority order".
PULLS_S = 600  # GitHub is asked once in ten minutes about the pull requests no other program here reads
NOBODY = "not handed out yet"  # what a typed task waits for until its lead queued it, gave it to a worker or closed it
HAND_OUT_S, AGAIN_S, TELL_MAX = 900, 86400, 20
NEEDS = {"writes": "a message to people", "pays": "a payment", "access": "access", "deletes": "a deletion", "merges": "a merge", "live": "a step in production"}  # LISTED_RULE's words
READ_S = 600  # the reading of a message has ended by then, with or without an answer
READ_SINCE = 1798680600  # 31 Dec 2026 08:30 in Bangkok: what nobody read before this went live isn't told, there were 76 of them
SAID_WAITS_S = 3600  # his message gets to the database some seconds after its task; without it after this long the task stands without the link
SENT_S = 60  # a fact is on its way this long after its chat wrote it down
SAID_AGAIN_S = 600  # one another machine wrote changes no file here: still asked for, this seldom


def its_words(row):
    """The name of the row this ask gets, "" for none: plain work, and what he asked for that its lead has to judge first."""
    return row.get("task") or row.get("judge") or ""


def not_begun(row):
    """What it waits for until its lead has it. Only plain work has a ready command; the rest names the yes it needs."""
    needs = " and ".join(dict.fromkeys(NEEDS[b] for b in row.get("brings") or [] if b in NEEDS))
    return NOBODY if row.get("task") else "its lead" + (f": {needs} needs your yes" if needs else " to say if it is work")


def meant(row, asks, listed):
    """The row that "this first" puts on top: the pull request he names, the one row his other words fit, else what he typed before it in that chat."""
    if row["names"]:
        return called(str(row["names"][0]))
    bare = " ".join(re.sub(r"(?i)\b(this|that|it|one|the|do|make|put|goes?|comes?|is|first|now|please|top|priority|highest|urgent)\b|[^\w\s]", " ", row["item"]).split())
    if bare:
        with contextlib.suppress(ValueError):
            return find(listed, bare)["ref"]
        return ""
    before = [r for r in asks if (its_words(r) or not_read(r)) and r["session"] == row["session"] and (r["ts"], r["part"]) < (row["ts"], row["part"])]
    last = max(before, key=lambda r: (r["ts"], r["part"]), default={})
    return f"ob {last['id']}" if its_words(last) else ""


def not_read(row):
    import obligations
    return row["state"] in ("open", "blocked") and obligations.unread(row)


def note(root, kind):
    """This folder's file of what went onto the list, or of what its lead was told."""
    return db.private(db.waiting_room("_all"), "enlisted") / f"{re.sub(r'[^A-Za-z0-9]+', '-', str(Path(root).resolve()))}.{kind}"


def enlist(root):
    """Each thing to do that he typed (`task` in bin/obligations.py write_parts) stands on the list from the moment it is written down until its
    row ends, and his "first" puts it on top. Nobody carries it over by hand. What fails stays due for the next pass, and one pass runs at a time."""
    done = note(root, "json")
    with db.one_sender(done.parent, done.stem) as alone:
        return _enlist(root, done) if alone else ""


def said_due(asked):
    """Whether a message that was not there at the last question (`asked`, a file) can be in the database now: a chat here wrote facts around or
    after it (bin/overview_live.py), or it is long ago. A question at every pass was most of the database traffic of a day (31 Dec 2026)."""
    if not asked.exists():
        return True
    at, wrote = asked.stat().st_mtime, 0
    with contextlib.suppress(OSError):
        wrote = (db.waiting_room("_all").parent / "facts").stat().st_mtime
    ago = time.time() - at
    return ago >= SAID_AGAIN_S or ago >= SENT_S and at < wrote + SENT_S


def said_of(profile, rows):
    """{our row: the fact of the message it came from} for those the database has, in one question."""
    wanted = ", ".join(f"({db.literal(r['id'])}, {db.literal(r['session'])}, {db.literal(dt.datetime.fromtimestamp(r['ts'], dt.timezone.utc).isoformat())}::timestamptz)" for r in rows)
    return db.query(profile, db.login_for(profile), f"select coalesce(json_object_agg(w.ours, f.id), '{{}}') from (values {wanted}) as w(ours, session, at) cross join lateral "
                    "(select id from config.fact x where x.kind = 'said' and x.session = w.session and abs(extract(epoch from x.at - w.at)) < 60 "
                    "order by abs(extract(epoch from x.at - w.at)) limit 1) f;")


def _enlist(root, done):
    import obligations
    import overview_live
    import record_sync
    sent, stamp = json.loads(done.read_text(encoding="utf-8")) if done.exists() else {}, ""
    with contextlib.suppress(OSError, ValueError):
        stamp = str(record_sync.mark(root, "obligations"))  # what another machine closed counts too
    last = note(root, "said")
    again = "no words yet" in sent.values() and said_due(last)
    if sent.pop("", None) == stamp and not again:
        return ""  # nothing was written since the last pass and no message can have come: its rows need no reading
    asks = obligations.ours(obligations.store_state(root)[0].values())
    with contextlib.suppress(ValueError):  # a folder without an origin has no pull requests
        atomic_file.write_text(note(root, "asks"), json.dumps({"project": record_sync.project(root), "asks": {
            n: len(obligations.typed_times(some)) for n, some in obligations.still_open(asks).items()}, "steps": {
            f"ob {r['id']}": overview_live.kept(str(r["reason"]), db.profile_here(root), record_sync.me()) for r in asks if its_words(r) and r["state"] == "blocked" and r.get("reason")}}), mode=0o600)
    tasks = [r for r in asks if its_words(r) or r.get("first")]
    is_open = {r["id"]: r for r in tasks if r["state"] in ("open", "blocked")}
    due = [r for r in is_open.values() if sent.get(r["id"]) is None or again and sent[r["id"]] == "no words yet"]
    ended = [i for i, was in sent.items() if i not in is_open]
    if not due and not ended:
        atomic_file.write_text(done, json.dumps({**sent, "": stamp}), mode=0o600)
        return ""
    profile, project, told = db.profile_here(root), record_sync.project(root), []
    rows = lambda: [r for r in read(root, OLD_S) if r["profile"] == profile]  # noqa: E731
    kept = lambda text: overview_live.kept(text, profile, record_sync.me())  # noqa: E731
    write = lambda ref, said: call(profile, "task_set", {"project": project, "ref": ref, "facts": json.dumps(said, ensure_ascii=False)})  # noqa: E731
    listed, waiting = rows() if ended or any(r["id"] not in sent for r in due) else [], []
    try:
        for row in sorted(due, key=lambda r: (r["ts"], r["part"])):
            if not its_words(row) and not row["names"] and any(not_read(r) and r["session"] == row["session"] and r["ts"] <= row["ts"] and time.time() - r["ts"] < READ_S for r in asks):
                continue  # what he typed just before it is being read, so nobody knows what "this" is
            ref, new = f"ob {row['id']}", row["id"] not in sent
            if new and its_words(row):
                parent = next((called(str(n)) for n in row.get("names", []) if any((r["ref"], r["project"]) == (called(str(n)), project) for r in listed)), None)
                write(ref, {"title": kept(its_words(row)[:LINE]), "area": "typed", "waits_for": not_begun(row), **({"parent": parent} if parent else {})})
                told.append(f"{ref} is on the list")
            if new and row.get("first"):
                listed = rows()
                goal = ref if row.get("task") else meant(row, asks, listed) or its_words(row) and ref
                one = next((r for r in listed if r["ref"] == goal), None)
                if one:
                    # Minus its time: the newest "first" stands above every earlier one, of another profile too.
                    call(profile, "task_place", {"rows": json.dumps([{"id": one["id"], "place": -row["ts"], "by": "move"}]), "words": kept(row["item"])})
                    told.append(f"{goal} is number 1")
            if not its_words(row):
                if one:
                    sent[row["id"]] = "moved another"
                continue  # else it stays due, and its lead hears of it (remind)
            sent[row["id"]] = "no words yet"
            waiting.append(row)
        if waiting:
            atomic_file.write_text(last, "", mode=0o600)  # before the question: a database that is away is not asked at every pass either
            found = said_of(profile, waiting)
            for row in waiting:
                if row["id"] in found:
                    write(f"ob {row['id']}", {"said": found[row["id"]]})
                if row["id"] in found or time.time() - row["ts"] > SAID_WAITS_S:
                    sent[row["id"]] = "listed"
        for ident in ended:
            if any(r["ref"] == f"ob {ident}" and r["project"] == project for r in listed):
                state = next((r for r in tasks if r["id"] == ident), {})
                write(f"ob {ident}", {"status": "done" if state.get("state") == "closed" else "dropped", "outcome": kept(str(state.get("evidence") or "its row ended")[:LINE])})
            del sent[ident]
        sent[""] = stamp
    finally:
        atomic_file.write_text(done, json.dumps(sent), mode=0o600)
    return "; ".join(told)


def has_it(row, queue, builds):
    """Whether this ask he typed is handed out: its lead queued it or wrote its next step, or he typed it to a chat that builds. No clock hands it out."""
    import obligations
    return any(q.get("typed") == row["id"] for q in queue) or not obligations.only_typed(row) or a_builder(row, builds)


def a_builder(row, builds):
    """Whether a live chat that is no lead holds this ask: leads hand work out."""
    import agent_roles
    import obligations
    owner = str(row.get("owner") or "").lower()
    if owner not in builds:
        builds[owner] = owner not in ("", *obligations.SELF) and obligations.owner_alive(owner, obligations.live_terminals(fresh=True)) is not False \
            and agent_roles.role_of(owner) not in ("orchestrator", "sub-orchestrator", "reviewer")
    return builds[owner]


def remind(root, send, now=None, ask=True):
    """What he typed that nobody has after 15 minutes: a line each to the lead, again after a day or when a hand moved it up. Only plain work comes
    with its command; for the rest the lead gets his words. Without `ask` no database is asked. No worker starts here: 1,076 typed asks had one closed within 15 minutes (31 Dec 2026).
    What is free to start in a project is the look's, started beside this one."""
    import machine_allocator
    import obligations
    import shlex
    if ask:
        judge_in_background(root)
    now, file, done = now or time.time(), note(root, "told"), note(root, "json")
    moved_it = json.loads(done.read_text(encoding="utf-8")) if done.exists() else {}
    asks = [r for r in obligations.ours(obligations.store_state(root)[0].values()) if r["state"] in ("open", "blocked")
            and (its_words(r) or r.get("unsure") or obligations.unread(r) and r["ts"] > READ_SINCE or r.get("first") and r["id"] not in moved_it)]
    if not asks:
        return ""
    told = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
    queue, builds, profile, listed, due, away = machine_allocator.read_parked(), {}, db.profile_here(root), {}, [], None
    try:
        listed = {r["ref"]: r for r in read(root, OLD_S) if r["profile"] == profile} if ask else {}
    except (db.Away, db.Refused) as why:  # without its place the lead still hears of it
        away = why
    free = {r["id"] for r in asks if not has_it(r, queue, builds)}
    for row in asks:
        there, (at, was) = listed.get(f"ob {row['id']}"), told.get(row["id"], (0, None))
        moved = there["place"] if there and there["placed_by"] in ("move", "lead") else None
        if row["id"] in free and now - row["ts"] >= HAND_OUT_S and (now - at >= AGAIN_S or moved is not None and (was is None or moved < was)):
            due.append((there["n"] if there else math.inf, row, moved))
    # Plain work of a project is judged and started without a lead (judge): it hears the verdict on what was not, and gets the command when no look came (no room, a plan used too fast). The config's own is its lead's to hand out.
    verdict = lambda row: "" if obligations.config_repo(root) or not row.get("task") else (listed.get(f"ob {row['id']}") or {}).get("waits_for") or NOBODY  # noqa: E731
    due, lines, plain = sorted((d for d in due if verdict(d[1]) != NOBODY or now - d[1]["ts"] >= UNJUDGED_S), key=lambda d: (d[0], d[1]["ts"], d[1]["part"]))[:TELL_MAX], [], {}
    for row in sorted(asks, key=lambda r: r["ts"]):
        plain.setdefault(" ".join(str(row.get("task")).lower().split()), row["id"])  # the first of those that say the same
    for n, row, _ in due:
        what = " ".join((its_words(row) or row["item"]).split())
        twin = row.get("task") and plain[what.lower()]
        label = f"{cut(what, 50).rstrip(chr(8230))} ({row['id'][-6:]})"  # two alike must not share a label: the second would take the first one's row
        lines.append(f"- {f'{n} of the list: ' if n < math.inf else ''}{overview.stop(cut(what, 160))} " + (f"({row['id']}) The look at the list says: {verdict(row)}." if verdict(row) not in ("", NOBODY) else
            f"python3 ~/.agents/bin/machine_allocator.py park --state queued --typed {row['id']} --cwd {shlex.quote(str(root))} --label {shlex.quote(label)}" if twin == row["id"]
            else f"({row['id']}) " + (f"The same words as {twin}: one of them is enough." if twin else "Nobody read it yet: what does he ask?" if obligations.unread(row)
                                      else "What goes first? Nothing on the list, or more than one, fits." if row.get("first") and row["id"] not in moved_it else "He pasted or dictated it. His own words are his merge word: read the message, then hand it to the pull request's lead." if row.get("dictated") and re.search(r"\bmerge\b", what, re.I)
                                      else "Is it work, and does it need his word?")))
    if due:
        try:
            gone = send(Path(root), "[from the priority list] Simon typed these and nobody has them. Queue one with its command (it starts when its place comes; --brief for a better one). One without a command "
                        "is yours to judge: give it to a worker (obligations.py block <id> \"<its step>\" --owner <worker>), or answer and close it. A payment, a message, access, a deletion, a merge "
                        "or production needs his word.\n" + "\n".join(lines)) is not False
        except SystemExit:  # sent, and nobody confirmed it: once more every five minutes would be worse
            gone = True
        if gone:
            told = {**{r["id"]: told[r["id"]] for r in asks if r["id"] in told}, **{row["id"]: (now, moved) for _, row, moved in due}}
            atomic_file.write_text(file, json.dumps(told), mode=0o600)
    if away:
        raise away
    for row in asks:
        there, says = listed.get(f"ob {row['id']}"), not_begun(row) if row["id"] in free else ""
        if there and there["waits_for"] in ("", not_begun(row)) and there["waits_for"] != says:
            call(profile, "task_set", {"project": there["project"], "ref": there["ref"], "facts": json.dumps({"waits_for": says})})
    return f"{len(due)} not handed out" if due else ""


# ------------------------------------------------------------------ what a free machine takes next
# Simon, 31 Dec 2026: "that should happen automatically". 174 open rows, 4 of them free to start, and a machine 82 % idle: the queue took in pull requests and promises alone.
LOOK_AT, LOOK_GAP_S, QUEUED_MAX = 10, 900, 12  # rows in one question; time between two; rows that may stand ready to start
UNJUDGED_S = 2 * 3600  # plain work that no look judged by then goes to its lead with the command
OLD_ASK_S = 7 * 86400  # asked before that: its lead says first whether it is still open (31 Dec 2026: one was done for a week and looked free)
NOTED_S, NEAR = 14 * 86400, 12  # how far back the reports and promises go that a question holds; words in common weighed by how rare they are
VERDICTS = {"done": "looks done", "double": "the same work as another", "word": "needs a word", "held": "somebody has it", "config": "work on the agents themselves, for the config lead"}
LOOK_RULES = """You sort the open rows of one work list, so that a free machine starts only what is really free to start. You see facts and have no tools. Judge each row under ROWS TO JUDGE by itself, from the facts alone.
Verdicts, the first that fits:
- done: a fact shows that all of it was built, answered or delivered (a merged pull request of the same ticket or subject, a next step that says so).
- double: another row, an open pull request or a queued job is the same work. Name it. The same subject counts, the same area does not.
- config: it is about the agents themselves: their rules, load balancer, queue, tokens, machines, models or how they work. A feature of the product that checks or repairs itself is no config.
- word: its first step needs a person or a date: an answer, a choice, a merge, money, a message to people, access, production, a deletion, a real device, a paid test, a pull request that must merge first, a day still to come.
- held: somebody works on it or built a part that is saved and waits: a next step or a note that says "mine" or names a worker or a saved ref, a worker or a chat with that subject or ticket, a colleague's pull request. A lead's name as owner alone is not held: leads hand work out and build nothing.
- start: none of these, and the words say what to do. An agent can do it, or a first part that is worth having alone (a check, a reading, a proposal, the code and its tests), with code, tests and reading; the brief then stops before what needs a person.
In doubt it is never start: say word, and what is unclear.
Answer with one JSON object: {"rows": [{"ref": "<as given>", "verdict": "<one word>", "why": "<at most 15 words, with the number, name or date that shows it>", "brief": "<only for start: two to five sentences: what to do, where it stops, what shows that it works>"}]}. One entry for each row, in the same order."""
SURE_RULES = """Each row under ROWS TO JUDGE is about to be given to a new worker. That costs a lot when the work is done already, is somebody's, or needs a person first. You see facts and have no tools. For each row look for the fact that speaks
against it: a merged or open pull request, a queued job, another row, a note or a live worker with the same subject or ticket, a next step that says it is done, saved, somebody's or for a later day, a first step that needs an answer, a merge, money, a message, access,
production, a deletion or a real device. A lead's name as owner alone speaks not against it: leads hand work out and build nothing.
Answer with one JSON object: {"rows": [{"ref": "<as given>", "free": true or false, "why": "<at most 15 words, the fact>"}]}. true only when no fact speaks against it."""
FIRST = """Its place on the one list came and a machine was free, so the queue started you; no lead wrote this. Do this first, before you change anything: check with your own tools that it is still open and that nobody has it (merged and open pull requests,
the reports in ~/.local/state/agents/worker-reports, the live chats in `hc ls`). Is it done or somebody's, then end with that and its proof.
Stop before a payment, a message to people, access, a deletion, a merge or production, and say in your report what it needs.
"""


def about(row, ask):
    """What a verdict on this row was given for: with other words, another next step or an end of what it waited for, it is due again."""
    import hashlib
    return hashlib.sha256(json.dumps([row["title"], row["over"], *(ask.get(k) for k in ("item", "next", "owner", "state"))]).encode()).hexdigest()[:16]


def to_judge(listed, asks, queue, seen, now, builds=None):
    """The rows nobody judged in this version, in order. Left out: pull requests (the queue reads GitHub), the config's own faults, what is queued, what stands behind another row, what waits by somebody else's word,
    and what he typed less than 15 minutes ago, needs his word by the reading, or belongs to a chat that builds."""
    import obligations
    taken, out, builds = {q["label"] for q in queue} | {f"ob {q.get('typed')}" for q in queue}, [], {} if builds is None else builds
    for row in listed:
        ask, was = asks.get(row["ref"][3:]) if by_words(row) else {}, seen.get(row["ref"]) or ["", ""]
        if (row["area"] == FAULTS or re.match(r"#\d+$", row["ref"]) or row["ref"] in taken or row["after"] or row["waits_for"] not in ("", NOBODY, was[1]) or ask is None or was[0] == about(row, ask)
                or ask and (ask["state"] not in ("open", "blocked") or ask.get("brings") or ask.get("merge_order") or now - ask["ts"] < HAND_OUT_S or obligations.waits_on_simon(ask) or a_builder(ask, builds))):
            continue
        out.append(row)
    return out


def facts_for(rows, listed, asks, queue, chats, prs, now):
    """What the model reads about these rows, and all it could be the same as. `chats`: {address: what it was started for}; `prs`: the open and the freshly merged ones."""
    import agent_roles
    import obligations
    said, mine = lambda text, room: cut(str(text or ""), room), {r["ref"] for r in rows}  # noqa: E731
    lead = lambda who: f"{who}, a lead" if agent_roles.role_of(str(who).lower()) in ("orchestrator", "sub-orchestrator", "reviewer") else who  # noqa: E731
    out = [f"Now: {dt.datetime.fromtimestamp(now):%A %d %B %Y %H:%M}", "ROWS TO JUDGE"]
    for r in rows:
        ask = asks.get(r["ref"][3:]) or {} if by_words(r) else {}
        out += [f"=== {r['ref']}", f"title: {said(r['title'], 200)}"] + [f"{what}: {text}" for what, text in (
            ("his words", said(ask.get("item") or r["said_words"], 600)), ("asked", ask and f"{dt.datetime.fromtimestamp(ask['ts']):%d %B}"),
            ("next step", ask and not obligations.only_typed(ask) and f"{said(ask.get('next'), 400)} (owner {lead(ask.get('owner'))})"),
            ("note", said(r["body"], 400)), ("why it counts", said(r["worth_why"], 150)), ("part of", r["parent"])) if text]
    out += ["THE OTHER OPEN ROWS (what each waits for)"] + [f"{r['ref']}: {said(r['title'], 110)}; {said(r['waits_for'], 70)}".rstrip("; ") for r in listed if r["area"] != FAULTS and r["ref"] not in mine]
    known = {r["ref"] for r in listed}
    out += ["OTHER OPEN PULL REQUESTS"] + [f"#{p['number']}: {said(p['title'], 110)}" for p in prs if p["state"] == "OPEN" and f"#{p['number']}" not in known]
    texts = {("noted", i): f"{a.get('item', '')} {a.get('next', '')}" for i, a in asks.items() if a.get("ts", 0) > now - NOTED_S}
    texts.update({("merged", p["number"]): p["title"] for p in prs if p["state"] == "MERGED"})
    words = {k: set(re.findall(r"[a-z]{3,}-\d+|[a-z]{4,}", text.lower())) for k, text in texts.items()}
    rare = {w: math.log(len(words) / n) for w, n in collections.Counter(w for some in words.values() for w in some).items()}
    out += ["WHAT IS NOTED ABOUT EACH, AND PULL REQUESTS MERGED LATELY, the nearest by their words"]
    for r in rows:
        mine_too = set(re.findall(r"[a-z]{3,}-\d+|[a-z]{4,}", f"{r['ref']} {r['title']} {r['body']} {texts.get(('noted', r['ref'][3:]), '')}".lower()))
        near = {k: sum(rare[w] + 9 * ("-" in w) for w in some & mine_too) / max(1, len(some) / 20) ** .5 for k, some in words.items() if k != ("noted", r["ref"][3:])}  # a ticket says more than words, a long text holds many
        for kind, most in (("noted", 4), ("merged", 5)):
            for score, (_, key) in sorted(((v, k) for k, v in near.items() if k[0] == kind and v > NEAR), key=lambda x: -x[0])[:most]:
                a = asks[key] if kind == "noted" else next(p for p in prs if p["number"] == key)
                out.append(f"{r['ref']} <- " + (f"{a['mergedAt'][:10]} merged #{key}: {said(a['title'], 110)}" if kind == "merged" else f"{dt.datetime.fromtimestamp(a['ts']):%d %B}, {a.get('state')}: {said(a.get('item'), 170)}"
                           + "".join(f"; {what}: {said(a.get(k), 200)}" for what, k in (("next", "next"), ("proof", "evidence")) if a.get(k))))
    out += ["LIVE CHATS"] + [f"{address}: {said(what, 110)}" for address, what in chats.items()]
    return "\n".join(out + ["QUEUED JOBS"] + [f"{q.get('state')}: {said(q['label'], 110)}" for q in queue if q["label"] not in mine | known and q.get("kind") != "resume"])


def judged(rows, text, asks, now, model):
    """({ref: (verdict, why, brief)}, tokens) of the smallest model, {} for an answer nobody can use. What it would start a second, stronger one has to find free as well; anything else than a clear yes of both waits."""
    got, meta = model(LOOK_RULES, text(rows), "mechanic")
    asked, out, tokens = {r["ref"]: r for r in rows}, {}, meta.get("tokens", 0)
    for one in (got or {}).get("rows") or []:
        if isinstance(one, dict) and one.get("ref") in asked and one.get("verdict") in (*VERDICTS, "start"):
            out[one["ref"]] = one["verdict"], cut(str(one.get("why") or ""), LINE), str(one.get("brief") or "").strip()
    old = lambda ref: by_words(asked[ref]) and now - asks[ref[3:]]["ts"] > OLD_ASK_S  # noqa: E731
    free = [ref for ref, (verdict, _, brief) in out.items() if verdict == "start" and len(brief) >= 40 and not old(ref)]
    sure = {}
    if free:
        got, meta = model(SURE_RULES, text([asked[ref] for ref in free]), "verifier")
        sure, tokens = {one.get("ref"): one for one in (got or {}).get("rows") or [] if isinstance(one, dict)}, tokens + meta.get("tokens", 0)
    for ref, (verdict, why, brief) in out.items():
        if verdict == "start" and (sure.get(ref) or {}).get("free") is not True:
            out[ref] = "word", cut("its lead: " + (str(sure[ref].get("why") or "") if ref in sure else "asked over a week ago, is it still open?" if old(ref) else "what exactly is to be done?"), LINE), ""
    return out, tokens


def room(root, now):
    """Whether a machine would start a normal job of this folder's project at this moment: the queue's own pick is asked, the plans' pace included."""
    import machine_allocator
    import subprocess
    import worker_launch
    import work_queue
    if work_queue.paused():
        return False
    data = machine_allocator.read_registry()
    boundary = worker_launch.repo_boundary(str(root), None, worker_launch.identity(), subprocess.run, strict=True)
    job = dict(label="the next row of the list", state="queued", priority="normal", boundary=boundary, cwd=str(root), where="any", brief="The next row of the list.", at=now)
    return bool(work_queue.select([job], work_queue.machines_by_name(), machine_allocator.live_loads(data)[0], now, require_headroom=True)[0])


def judge(root, now=None, model=None):
    """Judge the next rows that nobody judged in this version, and queue the ones that are free to start; the queue starts them in the list's order. Nothing is asked while no machine would start one, while QUEUED_MAX stand
    ready, or within LOOK_GAP_S of the last question. The verdict and its reason go into the row's wait; no row is closed or moved. Without a usable answer no row is touched and the next look asks again."""
    import auditor
    import machine_allocator
    import obligations
    import orchestrator_log
    import record_sync
    now, file = now or time.time(), note(root, "judged")
    with db.one_sender(file.parent, file.stem + "-look") as alone:
        kept = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {"at": 0, "rows": {}}
        queue = machine_allocator.read_parked()
        places = QUEUED_MAX - sum(map(machine_allocator.startable, queue))
        if not alone or now - kept["at"] < LOOK_GAP_S or places <= 0 or obligations.config_repo(root):
            return ""
        profile, project = db.profile_here(root), record_sync.project(root)
        listed, out, started, tokens = [], {}, [], 0
        try:
            listed, asks = [r for r in read(root, OLD_S) if (r["profile"], r["project"]) == (profile, project)], obligations.store_state(root)[0]
            rows = to_judge(listed, asks, queue, kept["rows"], now)[:LOOK_AT]
            if not rows or not room(root, now):
                return ""
            chats, prs = around(root)
            out, tokens = judged(rows, lambda some: facts_for(some, listed, asks, queue, chats, prs, now), asks, now, model or auditor.model)
            for row in rows if out else ():
                verdict, why, brief = out.get(row["ref"], ("", "", ""))
                version = about(row, asks.get(row["ref"][3:]) or {} if by_words(row) else {})
                if verdict == "start" and len(started) < places:
                    try:
                        hand_out(root, row, brief, asks)
                        started.append(row["ref"])
                    except SystemExit:  # the queue's own check says no: that is its lead's
                        verdict, why = "word", "its lead: the queue refused it"
                if row["ref"] in started:
                    clock = dt.datetime.fromtimestamp(now, dt.timezone.utc)
                    says = f"handed out {overview.clock(clock, clock)}: its lead closes it with the worker's proof"
                elif verdict in VERDICTS:
                    says = f"{VERDICTS[verdict]}: {why}".rstrip(": ")
                else:
                    if not verdict:  # it said nothing of this one: its lead hears of it, no second question
                        kept["rows"][row["ref"]] = [version, row["waits_for"]]
                    continue
                try:
                    safe(says, profile)
                except ValueError:  # the reason names what may not stand there; the verdict alone may
                    says = VERDICTS[verdict]
                kept["rows"][row["ref"]] = [version, says]
                if row["ref"] in started:
                    atomic_file.write_text(file, json.dumps(kept), mode=0o600)  # before the database, which may be away: what was handed out is never judged again
                call(profile, "task_set", {"project": project, "ref": row["ref"], "facts": json.dumps({"waits_for": says}, ensure_ascii=False)})
            orchestrator_log.signal("list-look", asked=len(rows), answered=len(out), started=started, tokens=tokens, verdicts=dict(collections.Counter(v for v, _, _ in out.values())))
        except Exception as why:
            orchestrator_log.signal("list-look", failed=type(why).__name__, started=started, tokens=tokens)
            raise
        finally:  # whatever happened, the next question waits its time
            still = {r["ref"] for r in listed}
            atomic_file.write_text(file, json.dumps({"at": now, "rows": {ref: was for ref, was in kept["rows"].items() if not still or ref in still}}), mode=0o600)
    return f"{len(out)} judged, {len(started)} handed out"


def around(root):
    """({live chat: what it was started for}, the open and lately merged pull requests), read for one question."""
    import lost_machine
    import subprocess
    import worker_liveness
    chats = {t["address"]: f"{t.get('name') or ''} {re.sub(r'[^ ]*/briefs/', '', lost_machine.receipt(t['address']).get('brief') or '')[:110]}".strip()
             for t in worker_liveness.hc_json(["ls"], timeout=30).get("terminals") or [] if t.get("agent") and t.get("state", "live") == "live"}
    prs = []
    for state, many in (("open", 200), ("merged", 400)):
        prs += json.loads(subprocess.run(["gh", "pr", "list", "--state", state, "--limit", str(many), "--json", "number,title,state,mergedAt"], cwd=root, capture_output=True, text=True, timeout=60, check=True).stdout)
    return chats, prs


def hand_out(root, row, brief, asks):
    """Queue this row as itself: an ask of his by its id, any other by its name, so that both stay one row of the list and it starts at its place."""
    import hashlib
    import machine_allocator
    folder = db.private(Path.home() / ".local" / "state" / "agents" / "briefs", "from-the-list")
    file = folder / f"{hashlib.sha256((row['ref'] + brief).encode()).hexdigest()[:12]}.txt"
    ask = asks.get(row["ref"][3:]) if by_words(row) else None
    words = f'\nSimon\'s words: "{ask["item"]}"\nIts next step on record: {ask["next"]}\n' if ask else "\n"
    atomic_file.write_text(file, f"{FIRST}\nThe task: {row['title']}{words}\nWhat to do: {brief}\n", mode=0o600)
    label = f"{cut(row['title'], 60)} ({row['ref'][-6:]})" if ask else row["ref"]
    machine_allocator.main(["park", "--state", "queued", "--label", label, "--cwd", str(root), "--priority", "normal", "--where", "any", "--brief", f"Read {file} whole: it is your task."] + (["--typed", row["ref"][3:]] if ask else []))


def judge_in_background(root):
    """Start judge() when there is something to judge; the pass waits for no model. Only the installed config does it, never for a test."""
    import host_platform
    import obligations
    import quota_resume
    import subprocess
    file = note(root, "judged")
    if db.of_a_test() or not obligations.config_repo(Path(__file__).resolve().parent.parent) or obligations.config_repo(root) or quota_resume.soft_stop("claude"):
        return ""
    if file.exists() and time.time() - json.loads(file.read_text(encoding="utf-8")).get("at", 0) < LOOK_GAP_S:
        return ""
    subprocess.Popen(host_platform.apart(["nice", "-n", "10", sys.executable, str(Path(__file__).resolve()), "--root", str(root), "judge"]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return ""


def pulls(root):
    """Ends the row of each pull request that GitHub shows merged or closed. His own do it by a trigger; a teammate's is read by nobody else."""
    import obligations
    import record_sync
    done = note(root, "pulls")
    if done.exists() and time.time() - done.stat().st_mtime < PULLS_S:
        return ""
    profile, project = db.profile_here(root), record_sync.project(root)
    ours = [r["ref"][1:] for r in read(root, OLD_S) if (r["profile"], r["project"]) == (profile, project) and re.fullmatch(r"#\d+", r["ref"]) and not r["url"]]
    over = {n: s for n, s in (obligations.pr_states(root, ours) if ours else {}).items() if s in ("MERGED", "CLOSED")}
    for n, state in over.items():
        call(profile, "task_set", {"project": project, "ref": f"#{n}", "facts": json.dumps({"status": "done" if state == "MERGED" else "dropped", "outcome": state.lower()})})
    atomic_file.write_text(done, "", mode=0o600)
    return ", ".join(f"#{n} {s.lower()}" for n, s in over.items())


def fill_when_new(cwd):
    """The queue's rows come in by themselves too, read against the list only when a row came or went since the last time here."""
    import machine_allocator
    done = db.private(db.waiting_room("_all"), "enlisted") / "queue.json"
    labels = sorted(r["label"] for r in machine_allocator.read_parked())
    if done.exists() and json.loads(done.read_text(encoding="utf-8")) == labels:
        return ""
    said = fill(cwd)
    atomic_file.write_text(done, json.dumps(labels), mode=0o600)
    return said


@db.one_line()
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".")
    parser.add_argument("--top", type=int, default=10)
    sub = parser.add_subparsers(dest="verb")
    sub.add_parser("order").add_argument("words", nargs="+")
    sub.add_parser("fill")
    sub.add_parser("judge", help="judge the next rows nobody judged, and queue those that are free to start")
    led = sub.add_parser("put")
    led.add_argument("ref")
    led.add_argument("before", help="the row it goes before, or its number")
    led.add_argument("--why", default="")
    same = sub.add_parser("join")
    same.add_argument("double")
    same.add_argument("stays", nargs="+")
    same.add_argument("--why", default="")
    one = sub.add_parser("set")
    one.add_argument("ref")
    for flag in ("--title", "--said", "--parent", "--member", "--measured", "--guess", "--due", "--waits", "--done", "--drop"):
        one.add_argument(flag)
    for flag in ("--usd", "--people", "--hours"):
        one.add_argument(flag, type=float)
    one.add_argument("--after", nargs="*")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        said = (show(root, args.top) if args.verb is None else order(root, " ".join(args.words)) if args.verb == "order" else fill(root) if args.verb == "fill" else judge(root) if args.verb == "judge"
                else put(root, args.ref, args.before, args.why) if args.verb == "put" else join(root, args.double, args.stays, args.why) if args.verb == "join"
                else set_facts(root, args.ref, facts(args), args.said))
    except (ValueError, db.Wrong, db.Refused) as why:
        print(f"priorities: {why}", file=sys.stderr)
        return db.WRONG
    except db.Away as why:
        print(f"priorities: the database gave no answer, nothing was stored: {why}", file=sys.stderr)
        return db.AWAY
    print(said.rstrip("\n"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
