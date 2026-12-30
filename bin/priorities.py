#!/usr/bin/env python3
"""The one ordered list of open work, 1 to n: open pull requests, his asks, config work, queued jobs. It stands in the config database
(`config.task`, view `task_ranked`) and nowhere else, so every machine reads the same order.

  priorities.py [--top 10]                 the first ten for the chat, the whole list on the page behind it, and which rows lack a fact
  priorities.py order "<his words>"        his order: `ok`, or moves: `menu 2`, `#12 before #34`, `reports after #12; menu 4`
  priorities.py set <name|#n> [--title "<plain words, makes a new row>"] [--said "<some of his words>"] [--parent <name|#n>]
        [--member "<what a member gets, or he>"]
        [--usd <revenue a week, 0 = none> (--measured "<where it was read>" | --guess "<what it rests on>")] [--people <a week>] [--hours <left>]
        [--due "2026-12-31 14:00"|none] [--after <name|#n> ...] [--waits "<what no machine speeds up>"] [--done|--drop "<outcome>"]
  priorities.py fill                       take in this machine's queued jobs that are about no open pull request; ends those that left the queue

A row made from his words points to his message (`--said`), which stands whole and unchanged behind it; our title is only a name for it. One
message that asks five things gives five rows with the same message. A step of a plan is a row with a `--parent`.
Order: a date within a day; then a date within 7 days, or money that waits for this row; then revenue a week for each hour of work left. His
place beats all of it and holds until he changes it. Revenue a week over the people who meet it is revenue per user; at the same spend it
moves LTV:CAC alike. In a folder of a work profile the list is that profile's; anywhere else those of all profiles in one.
"""
import argparse
import concurrent.futures
import contextlib
import datetime as dt
import heapq
import html
import json
import os
from pathlib import Path
import re
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import config_db as db  # noqa: E402
import overview  # noqa: E402

LINE = 120  # a source, a wait or a name: one line on a phone
READ = "select coalesce(json_agg(r order by r.n), '[]') from config.task_ranked r;"
FAULTS = "config-repair"  # what the config's own checks found: they take these themselves


def read(cwd):
    """Every open row of the profiles this folder may see, in one order."""
    profiles = overview.profiles_for(cwd)
    if not profiles:
        raise db.Away("no database is set up on this machine: config_db_setup.py setup <profile>")
    with concurrent.futures.ThreadPoolExecutor(len(profiles)) as many:
        lists = list(many.map(lambda p: [dict(r, profile=p) for r in db.query(p, db.login_for(p), READ)], profiles))
    return joined(lists)


def joined(lists):
    """Lists of several databases as one: each keeps its own order, and his places count on one scale."""
    def key(r):  # the view's own order, so that two of them can be compared
        each_hour = -r["people"] / (r["hours_left"] or 4) if r["people"] is not None else 1
        return (r["spot"] is None, r["spot"] or 0, r["place"] is not None, r["lane"], r["by_when"] or "" if r["lane"] == 0 else "", -r["usd_hour"], r["area"] == FAULTS,
                r["usd_week"] is None, each_hour, r["facts_n"])
    rows = list(heapq.merge(*lists, key=key))
    for n, row in enumerate(rows, 1):
        row["n"] = n
    return rows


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
        for row in read(cwd):
            out.setdefault(row["project"], {})[name(row)] = row["n"]
    except (db.Away, db.Refused):
        with contextlib.suppress(OSError, ValueError):
            out = json.loads(kept.read_text(encoding="utf-8"))
    atomic_file.write_text(kept, json.dumps(out), mode=0o600)  # after a failed read too: the next one is due in `fresh_s`, not at each call
    return out


def name(row):
    return row["ref"] or row["title"]


def message(profile, words):
    """The id of the one message of his that holds these words: he said it, so it is never typed again here."""
    rows = db.query(profile, db.login_for(profile), "select coalesce(json_agg(x), '[]') from (select id, at, left(words, 90) as words from config.fact where kind = 'said' and "
                    f"(id::text = {db.literal(words)} or position(lower({db.literal(words)}) in lower(words)) > 0) order by at desc limit 9) x;")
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


def reason(row, now):
    """Why it stands where it stands, then what is left and what it waits for."""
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
    left = f"{row['hours_left']:g} h left" if row["hours_left"] else ""
    ends = f"must be out by {overview.clock(overview.when(row['due']), now)}" if row["due"] else (
        f"done ~{overview.clock(overview.when(row['until']), now)}" if row["until"] and overview.when(row["until"]) > now else "no time yet")
    out += [", ".join(filter(None, (left, ends)))]
    if row["waits_for"]:
        out.append(("your choice: " if row["pick"] == "his" else "waits for ") + row["waits_for"].rstrip("."))
    return " ".join(overview.stop(part[0].upper() + part[1:]) for part in out) + (" You put it here." if row["placed_by"] == "move" else " New since your order." if row["spot"] is not None and row["place"] is None else "")


def label(row):
    """What it is, in words a person knows."""
    text = row["body"] if row["area"] == FAULTS else row["member"] or re.sub(r"^(\s*\[[^\]]+\])+\s*", "", row["title"])
    return overview.stop(overview.plain(text)[:200])


def line(row, now):
    ref = f"[{row['ref']}]({row['url']}) " if row["url"] else f"`{row['ref']}` " if row["ref"] else ""
    what = label(row)
    return f"{row['n']}. {ref}{what if what.rstrip('.') != row['ref'] else ''}\n   {reason(row, now)}"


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
        r["n"], (f"<a href='{e(r['url'], True)}'>{e(r['ref'])}</a> " if r["url"] else f"<code>{e(r['ref'])}</code> " if r["ref"] else "") + e(label(r)) + (
            f"<details><summary>Your words, {overview.clock(overview.when(r['said_at']), now)}</summary><blockquote>{e(r['said_words'])}</blockquote></details>" if r["said_words"] else ""),
        re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", e(reason(r, now))), r["facts_n"]))) + "</tr>" for r in rows)
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Priorities</title><style>{overview.STYLE}</style>"
            f"<h1>Priorities, {overview.clock(now, now)}</h1><p>{len(rows)} open. The last column is the place the facts alone would give.</p>"
            f"<div class=t><table><tr><th>Place<th>What<th>Why here<th>By the facts</tr>{body}</table></div>")


def show(cwd, top=10, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = read(cwd)
    path = overview.page_file(["priorities", *overview.profiles_for(cwd)])
    atomic_file.write_text(path, page(rows, now), mode=0o600)
    return reply(rows, now, top, str(path))


# ------------------------------------------------------------------ his order
def find(rows, words):
    """The one row he means: its number or name, else the only one whose words hold his."""
    words = words.strip().strip("`\"'").lower()
    hits = [r for r in rows if r["ref"].lower() in (words, f"#{words}")] or [r for r in rows if all(
        re.search(rf"\b{re.escape(w.rstrip('s') or w)}", f"{r['ref']} {r['title']} {r['member']}".lower()) for w in words.split())]
    if len(hits) != 1:
        raise ValueError(f"{words!r} names " + ("no open row" if not hits else "several: " + ", ".join(name(r) for r in hits[:8])))
    return hits[0]


def moves(rows, words):
    """[(row, how, target)] of his words. `ok` alone is none; anything else that is no move raises."""
    out = []
    for part in filter(None, (p.strip().rstrip(".") for p in re.split(r"[;,\n]|\band then\b", words))):
        if re.fullmatch(r"(?i)ok(ay)?|yes|good", part):
            continue
        near, to = re.fullmatch(r"(?i)(.+?)\s+(before|after)\s+(.+)", part), re.fullmatch(r"(?i)(.+?)\s+(?:to |goes |is |as )?(\d+)", part)
        if near:
            out.append((find(rows, near[1]), near[2].lower(), find(rows, near[3])))
        elif to and int(to[2]):
            out.append((find(rows, to[1]), "to", int(to[2])))
        else:
            raise ValueError(f"{part!r} is no move: write `ok`, `<name> 2` or `<name> before <name>`")
    return out


def placed(rows, words):
    """(the rows in his new order, those whose place changes). Any answer agrees to the list as shown; a move then changes its one row."""
    todo, before = moves(rows, words), {r["id"]: (r["place"], r["placed_by"]) for r in rows}
    if any(r["place"] is None for r in rows):
        rows = [dict(r, place=n, placed_by=r["placed_by"] or "ok") for n, r in enumerate(rows, 1)]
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
    now = now or dt.datetime.now(dt.timezone.utc)
    rows, changed = placed(read(cwd), words)
    for profile in dict.fromkeys(r["profile"] for r in changed):
        mine = [{"id": r["id"], "place": r["place"], "by": r["placed_by"]} for r in changed if r["profile"] == profile]
        call(profile, "task_place", {"rows": json.dumps(mine), "words": safe(words, profile)})
    return "Stored as your order:\n" + "\n".join(line(r, now) for r in rows[:10]) + "\n"


# ------------------------------------------------------------------ what a lead writes
def call(profile, function, values):
    """One write that needs its answer: Refused and Away go to the caller, nothing waits on this machine. The next ranks() reads anew."""
    got = db.query(profile, db.login_for(profile), db.sql_for("do", function, values))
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
    ref = called(ref)
    known = next((r for r in read(cwd) if r["ref"] == ref and r["profile"] == profile), None)
    project = known["project"] if known else record_sync.project(cwd)
    if words:
        said["said"] = message(profile, words)
    if not said:
        raise ValueError("name at least one fact")
    call(profile, "task_set", {"project": project, "ref": ref, "facts": safe(json.dumps(said, ensure_ascii=False), profile)})
    if "status" in said:
        return f"{ref}: {said['status']}, off the list."
    rows = read(cwd)
    row = next(r for r in rows if r["ref"] == ref and r["project"] == project and r["profile"] == profile)
    behind = rows[row["n"]] if row["n"] < len(rows) else None
    if known:
        return f"{ref} stands at {row['n']} of {len(rows)}" + (f" (was {known['n']})." if known["n"] != row["n"] else ".")
    text = f"{ref} goes in as number {row['n']}" + (f", {name(behind)} moves behind." if behind else ", at the end.")
    out = rows[10] if row["n"] <= 10 < len(rows) else None
    return text + (f" That pushes {name(out)}, which he agreed to, out of the first ten: ask him." if out and out["place"] is not None else "")


def homes(parked):
    """({(profile, project): rows}, labels without one). A folder that stands on another machine counts by its name."""
    import record_sync
    by, lost, names = {}, [], {}
    folder = lambda row: str(row.get("project_root") or row.get("cwd") or "")  # noqa: E731
    for row in parked:
        path = Path(folder(row))
        if folder(row) and path.name not in names and path.is_dir():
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
    mark, told, open_now = f"queue of {record_sync.me()}", {"new": 0, "ended": 0, "kept here": 0}, read(cwd)
    for (profile, project), rows in by.items():
        if profile not in overview.profiles_for(cwd):
            continue
        here = {r["ref"]: r for r in open_now if r["profile"] == profile and r["project"] == project}
        found = jobs(rows, known, work_queue.job_pr)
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".")
    parser.add_argument("--top", type=int, default=10)
    sub = parser.add_subparsers(dest="verb")
    sub.add_parser("order").add_argument("words", nargs="+")
    sub.add_parser("fill")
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
        said = (show(root, args.top) if args.verb is None else order(root, " ".join(args.words)) if args.verb == "order" else fill(root) if args.verb == "fill"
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
