#!/usr/bin/env python3
"""Bring a project's record files into its profile's config database, and compare the two. Guide: references/config-database.md

  config_db_move.py run <project root>       add what is missing, finish what was closed since. Safe to run every night.
  config_db_move.py compare <project root>   exit 0 when both sides hold the same, else 1
The nightly job runs the first for each folder named in the file `moving` beside pg_service.conf, one a line; delete the file to end it.

Three kinds of record, each with an id made from the file's own id, so a second run adds nothing:
  words      each order in .context/decisions.jsonl with the exact words of the human   -> ask, by the hook's login
  decisions  what that order said to do, resting on those words; a cancelled one is replaced -> decision
  open work  each open or blocked row of bin/obligations.py                            -> task; one that asks the human waits for them
It prints counts and ids, never a text of a record. The files are only read.
"""
# mainstream: idempotent load by natural key, https://www.postgresql.org/docs/current/sql-insert.html (ON CONFLICT DO NOTHING)
import argparse
import json
from pathlib import Path
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config_db as db  # noqa: E402
import obligations  # noqa: E402

SPACE, BATCH, AREA = uuid.UUID("7c1f3a52-0a5e-4f0b-9d1e-2b6f7e9f4c11"), 100, "moved"
LIVE = ("open", "blocked")


def made(kind, key):
    return str(uuid.uuid5(SPACE, f"{kind}:{key}"))


def when(value):
    return value if isinstance(value, str) else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(value or 0))


def orders(root):
    """(asks, decisions) of the project's order file, as rows for the database."""
    asks, chosen, ended = {}, {}, []
    try:
        lines = (Path(root) / ".context/decisions.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        row = json.loads(line)
        if row.get("t") in ("decision", "standing") and str(row.get("quote") or "").strip():
            ask, about = made("ask", row["id"]), {k: row[k] for k in ("target", "target_text", "scope", "supersedes", "exclude") if row.get(k)}
            asks[ask] = dict(id=ask, said_at=when(row["ts"]), words=row["quote"], session=str(row.get("session") or "unknown"), signature=str(row["sig"]))
            mine = made("decision", row["id"])
            chosen[mine] = dict(id=mine, context=f"{row['t']} {json.dumps(about, ensure_ascii=False, sort_keys=True)}", choice=str(row.get("action") or "see the words")
                                + (f", when {row['condition']}" if row.get("condition") else ""), why="the human's own words", can_undo="false", certainty="sure", ask_id=ask)
        elif row.get("t") == "cancel":
            ended.append(row)
    for row in ended:
        old, new = made("decision", row["id"]), made("cancel", row["id"])
        if old in chosen and new not in chosen:
            chosen[new] = dict(id=new, context="cancelled " + when(row["ts"]), choice="cancelled", why=str(row.get("reason") or "no reason written"),
                               can_undo="false", certainty="sure", ask_id=chosen[old]["ask_id"], replaces=old)
    return asks, chosen


def work(root):
    """({id: task}, {id: how it ended}) of the project's open-work file."""
    tasks, closed = {}, {}
    for row in obligations.store_state(Path(root))[0].values():
        mine = made("task", row["id"])
        if row.get("state") not in LIVE:
            closed[mine] = f"{row.get('state')}: {row.get('evidence') or row.get('reason') or 'nothing written'}"[:2000]
            continue
        more = {k: row[k] for k in ("id", "state", "source", "owner", "due", "pr", "repo", "link", "reason", "next") if row.get(k)}
        text = str(row.get("item") or row["id"])
        tasks[mine] = dict(id=mine, title=" ".join(text.split())[:200], body=json.dumps({**more, "item": text}, ensure_ascii=False, sort_keys=True, default=str),
                           area=AREA, human=obligations.owner_kind(row.get("owner")) == "simon")
    return tasks, closed


def read(profile, login, table, columns, where="true"):
    return {r["id"]: r for r in db.query(profile, login, f"select coalesce(json_agg(x), '[]') from (select {columns} from config.{table} where {where}) x;")}


def add(profile, login, table, rows):
    rows = list(rows)
    for at in range(0, len(rows), BATCH):
        part = rows[at:at + BATCH]
        names = sorted({k for r in part for k in r})
        db.query(profile, login, f"with x as (insert into config.{table} ({', '.join(names)}) values "
                 + ", ".join("(" + ", ".join(db.literal(r.get(k)) for k in names) + ")" for r in part)
                 + " on conflict (id) do nothing returning 1) select count(*) from x;")


def sides(root, profile, login):
    asks, chosen = orders(root)
    tasks, closed = work(root)
    return (asks, chosen, tasks, closed, read(profile, login, "ask", "id, words, signature"), read(profile, login, "decision", "id, choice, ask_id, replaces"),
            read(profile, login, "task", "id, body, status, attempt", f"area = '{AREA}'"))


def run(root, profile):
    hook, lead = db.login_for(profile, "hook"), db.login_for(profile, "orchestrator")
    asks, chosen, tasks, closed, has_asks, has_chosen, has_tasks = sides(root, profile, lead)
    add(profile, hook, "ask", (r for i, r in asks.items() if i not in has_asks))
    fresh = [r for i, r in chosen.items() if i not in has_chosen]
    add(profile, hook, "decision", (r for r in fresh if "replaces" not in r))
    add(profile, hook, "decision", (r for r in fresh if "replaces" in r))
    new = [t for i, t in tasks.items() if i not in has_tasks]
    for task in new:
        call = ", ".join(f"p_{k} => {db.literal(task[k])}" for k in ("id", "title", "body", "area"))
        db.query(profile, lead, f"select to_json(config.task_add({call}));")
        if task["human"]:
            hold(profile, lead, task["id"], "config.task_ask({id}, {attempt}, 'human', 'see the task')")
    ended = [i for i, t in has_tasks.items() if i in closed and t["status"] not in ("done", "dropped")]
    for i in ended:
        if has_tasks[i]["status"] == "waiting":
            answer(profile, i, lead)
        hold(profile, lead, i, "config.task_finish({id}, {attempt}, " + db.literal(closed[i]) + ")")
    return dict(words=len(asks.keys() - has_asks.keys()), decisions=len(fresh), tasks=len(new), finished=len(ended))


def hold(profile, login, task, then):
    got = db.query(profile, login, f"select coalesce(json_agg(x), '[]') from config.task_claim(p_id => '{task}') x;")
    if not got:
        raise db.Away(f"task {task} is held by an agent: run again later")
    db.query(profile, login, "select to_json(true) from " + then.format(id=f"'{task}'", attempt=got[0]["attempt"]) + ";")


def answer(profile, task, _):
    """A question that was settled in the files: the human-level login records that, so the task can be finished."""
    hook, mine = db.login_for(profile, "hook"), made("settled", task)
    ask = db.query(profile, hook, "select coalesce(json_agg(id), '[]') from (select id from config.ask order by said_at desc limit 1) x;")
    if not ask:
        raise db.Refused("no words of the human are here, so nothing can settle a question")
    db.query(profile, hook, "with x as (insert into config.decision (id, context, choice, why, can_undo, certainty, ask_id, task_id) values "
             f"('{mine}', 'moved', 'settled in the files', 'closed there', false, 'sure', '{ask[0]}', '{task}') on conflict (id) do nothing returning 1) select count(*) from x;")
    db.query(profile, hook, f"select to_json(true) from config.task_answer('{task}', '{mine}');")


def compare(root, profile):
    """{kind: {missing, extra, different}} with ids only."""
    asks, chosen, tasks, closed, has_asks, has_chosen, has_tasks = sides(root, profile, db.login_for(profile, "orchestrator"))
    live = {i: t for i, t in has_tasks.items() if t["status"] not in ("done", "dropped")}

    def of(ours, theirs, same):
        return dict(both=len(ours.keys() & theirs.keys()), missing=sorted(ours.keys() - theirs.keys()), different=sorted(i for i in ours.keys() & theirs.keys() if not same(ours[i], theirs[i])))
    return dict(words=of(asks, has_asks, lambda a, b: (a["words"], a["signature"]) == (b["words"], b["signature"])),
                decisions=of(chosen, has_chosen, lambda a, b: (a["choice"], a.get("replaces")) == (b["choice"], b["replaces"])),
                tasks=dict(of(tasks, live, lambda a, b: json.loads(a["body"])["item"] == json.loads(b["body"])["item"] and (b["status"] == "waiting") == a["human"]),
                           extra=sorted(live.keys() - tasks.keys())))


def nightly():
    """The nightly run and comparison of each project whose folder stands in `moving` beside the connection files (one a line), until
    agents read the database alone. A line for the nightly log; no such file means nothing is moving."""
    import contextlib
    import io
    try:
        roots = [r for r in (db.files() / "moving").read_text(encoding="utf-8").split("\n") if r.strip()]
    except OSError:
        return "no project is moving"
    said = []
    for root in roots:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["run", root.strip()])
        said.append(f"{Path(root).name} " + ("equal on both sides" if not code else "DIFFERS: " + " ".join(out.getvalue().split())[-200:]))
    return "; ".join(said)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "compare"))
    parser.add_argument("root")
    args = parser.parse_args(argv)
    try:
        profile = db.profile_here(args.root)
        if args.command == "run":
            print("moved: " + ", ".join(f"{n} {kind}" for kind, n in run(args.root, profile).items()))
        got, off = compare(args.root, profile), 0
        for kind, found in got.items():
            both = found.pop("both")
            off += sum(map(len, found.values()))
            print(f"{kind}: {both} on both sides" + "".join(f", {len(ids)} {what} ({', '.join(ids[:3])})" for what, ids in found.items() if ids))
        import orchestrator_log
        orchestrator_log.signal("config-db-compare", profile=profile, off=off)
        return 1 if off else 0
    except (db.Away, db.Refused, db.Wrong, ValueError, KeyError, OSError) as why:
        print(f"config-db-move: {type(why).__name__}: {str(why)[:300]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
