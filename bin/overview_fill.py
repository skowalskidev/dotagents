#!/usr/bin/env python3
"""Fills the raw facts behind bin/overview.py once, from where they stood before: what he typed about each open pull request and the answer he
got (this machine's chats), the questions still open in the work record, and one lead's picks from a private file. Safe to run again: each
fact has the same id every time, so nothing is written twice. Goes away once the live writers have been proven.

  overview_fill.py --root <checkout> [--picks <file.json>] [--days 45] [--only chats|asked|picks] [--dry]

Run `overview.py github` first: the open pull requests are read from the database, on any machine. On a second machine: `--only chats`.
The file: {"session": "...", "at": "<ISO time>", "picks": [{"pr", "pick", "member", "why", "holds", "until", "ask", "options", "ours", "head"}],
"about": [{"pr": 12, "words": ["words of a message that names no number"]}]}. Prints counts, never a word of his.
His words are the proven ones of bin/typed_messages.py; an agent's report that stands in a chat as if typed is none. A message that looks like
it holds a key, or names another profile's work, goes as a note that it stayed here.
"""
import argparse
import concurrent.futures
import contextlib
import datetime as dt
import json
from pathlib import Path
import re
import subprocess
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config_db as db  # noqa: E402
import overview  # noqa: E402
import pr_status  # noqa: E402
import record_sync  # noqa: E402
import typed_messages  # noqa: E402

BATCH = 100


def ident(session, at, kind):
    return str(uuid.uuid5(overview.FACTS, f"{session}|{int(at.timestamp())}|{kind}"))


def answer_of(ident_):
    return str(uuid.uuid5(overview.FACTS, f"{ident_}|replied"))


def finals(path):
    """[(time, text)] of the last reply of each turn in a chat, oldest first."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if '"end_turn"' not in line or '"assistant"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            message = row.get("message") or {}
            text = typed_messages.part_text(message.get("content")).strip()
            if row.get("type") == "assistant" and message.get("stop_reason") == "end_turn" and not row.get("isSidechain") and text and row.get("timestamp"):
                out.append((overview.when(row["timestamp"]), text))
    return out


def names(path, pattern):
    """Whether a line of the chat that can be a typed message matches: a cheap look before the chat is read in full (10 GB of them, 30 Dec 2026)."""
    with contextlib.suppress(OSError), open(path, "rb") as lines:
        for line in lines:
            if (b'"user"' in line or b'"queued_command"' in line) and b'"tool_result"' not in line and pattern.search(line):
                return True
    return False


def worth_reading(paths, wanted, about):
    """The chats in which he may have typed about one of these: a number, or the first words of a message a lead tied by hand."""
    first = {" ".join(parts[0].split()[:4]) for _, parts in about if parts}
    pattern = re.compile("|".join([r"(?<!\d)(?:%s)(?!\d)" % "|".join(sorted(wanted)), *map(re.escape, sorted(first))]).encode(), re.I)
    with concurrent.futures.ProcessPoolExecutor(4) as many:
        return [path for path, hit in zip(paths, many.map(names, paths, [pattern] * len(paths), chunksize=4)) if hit]


def kept(words, profile, machine):
    """The words as they may go out: whole, or a note that they stay on this machine."""
    return f"[kept on {machine}: looks like a key or names other work]" if record_sync.private(json.dumps(words, ensure_ascii=False), profile) else words


def chat_facts(paths, wanted, root, repo, project, profile, about=()):
    """(rows, ties): what he typed about the open pull requests with its answer, and which message each word in ABOUT was found in."""
    machine, rows, ties = record_sync.me(), {}, []
    for path in paths:
        found, _ = typed_messages.typed_messages(str(path))
        mine = []
        for (text, *_), stamp in zip(found, found.times):
            if not stamp or not pr_status.his_words(text) or pr_status.AGENT_OPENING.match(text):
                continue  # a brief or a report of an agent that stands in the chat as if typed
            text = re.sub(r"[ \t]*[\u2500-\u257f][\u2500-\u257f \t]*", " ", text).strip()  # the lines of a table copied from the terminal
            numbers = sorted(int(n) for n in pr_status.prompt_prs(text, root, wanted, repo))
            flat = " ".join(text.lower().split())
            tied = [n for n, parts in about if n not in numbers and all(p in flat for p in parts)]
            if numbers or tied:
                mine.append((overview.when(stamp), text, numbers, tied))
        ends = finals(path) if mine else []
        for at, text, numbers, tied in mine:
            said = ident(path.stem, at, "said")
            base = {"project": project, "session": path.stem, "machine": machine}
            rows[said] = {"id": said, "kind": "said", "at": at.isoformat(), "prs": numbers, "words": kept(text, profile, machine), **base}
            ties += [(n, said, at) for n in tied]
            told = next(((t, words) for t, words in ends if t > at), None)
            if told:
                rows[answer_of(said)] = {"id": answer_of(said), "kind": "replied", "at": told[0].isoformat(), "prs": [], "reply_to": said,
                                         "words": kept(told[1], profile, machine), **base}
    return list(rows.values()), ties


def once(rows):
    """One row for a message that stands in two chats: a resumed or copied chat repeats its older messages with their times."""
    seen, twin = {}, {}
    for r in sorted((r for r in rows if r["kind"] == "said"), key=lambda r: (r["at"], r["session"])):
        first = seen.setdefault((r["at"], r["words"]), r["id"])
        twin[r["id"]] = first
    return [r for r in rows if twin.get(r["id"] if r["kind"] == "said" else r["reply_to"]) == (r["id"] if r["kind"] == "said" else r["reply_to"])], twin


def asked_facts(root, project, wanted):
    import asked_questions
    out = []
    for r in asked_questions.open_rows(root):
        prs = sorted(int(n) for n in r.get("prs") or [] if n in wanted)
        words = (r.get("question") or r.get("about") or "").strip()
        if prs and words and not r.get("act"):
            at = dt.datetime.fromtimestamp(r["ts"], dt.timezone.utc)
            effects = r.get("effects") or {}
            out.append({"id": ident(r.get("session") or r["id"], at, f"asked {r['id']}"), "kind": "asked", "at": at.isoformat(), "project": project, "prs": prs,
                        "session": r.get("session") or "", "machine": record_sync.me(), "words": words,
                        "data": {"options": [{"reply": w, "effect": effects[w]} for w in effects], "pick": r.get("pick") or ""}})
    return out


def pick_facts(given, heads, project, ties):
    """The lead's picks in their order, and his messages that a lead tied to a pull request by hand. A closed one is left out."""
    at, rows = overview.when(given["at"]), []
    base = {"project": project, "session": given["session"], "machine": record_sync.me()}
    for place, p in enumerate(p for p in given["picks"] if p["pr"] in heads):
        data = overview.pick_data(p["pick"], p["member"], p["why"], p.get("head") or heads[p["pr"]], p.get("holds") or "", p.get("until") or "", p.get("ask") or "",
                                  [f"{o['reply']} = {o['effect']}" for o in p.get("options") or []], p.get("ours") or "")
        rows.append({"id": ident(given["session"], at, f"pick {p['pr']}"), "kind": "pick", "at": (at + dt.timedelta(milliseconds=place)).isoformat(), "prs": [p["pr"]], "data": data, **base})
    for number, said, _ in ties:
        if number in heads:
            rows.append({"id": ident(said, at, f"about {number}"), "kind": "about", "at": at.isoformat(), "prs": [number], "reply_to": said, **base})
    return rows


def write(profile, rows, login):
    """Adds the rows in batches; a row that is there already stays as it is. Returns how many were new."""
    columns, new = ("id", "kind", "at", "project", "prs", "session", "machine", "reply_to", "words", "data"), 0
    for start in range(0, len(rows), BATCH):
        values = ", ".join("(" + ", ".join(db.literal(
            "{" + ",".join(map(str, r["prs"])) + "}" if c == "prs" else json.dumps(r.get("data") or {}, ensure_ascii=False) if c == "data" else
            (r.get(c) or "").replace("\0", "") if c in ("words", "session") else r.get(c)) for c in columns) + ")" for r in rows[start:start + BATCH])
        new += db.query(profile, login, f"with x as (insert into config.fact ({', '.join(columns)}) values {values} on conflict (id) do nothing returning 1) select count(*) from x;", 60)
    return new


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".")
    parser.add_argument("--picks", type=Path)
    parser.add_argument("--days", type=int, default=45)
    parser.add_argument("--only", choices=["chats", "asked", "picks"], action="append")
    parser.add_argument("--dry", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    profile, project = db.profile_here(root), record_sync.project(root)
    login = db.login_for(profile)
    heads = {r["number"]: r["head"] for r in db.query(profile, login, "select coalesce(json_agg(json_build_object('number', number, 'head', head)), '[]') from config.pr "
                                                      f"where state = 'OPEN' and project = {db.literal(project)};")}
    if not heads:
        print("no open pull request of this project is in the database: overview.py github", file=sys.stderr)
        return 1
    wanted, does = {str(n) for n in heads}, lambda part: not args.only or part in args.only
    given = json.loads(args.picks.read_text(encoding="utf-8")) if args.picks else None
    about = [(a["pr"], [" ".join(w.lower().split()) for w in a["words"]]) for a in (given or {}).get("about") or []]
    counts, ties = {"open": len(heads)}, []
    if does("chats"):
        trees = subprocess.run(["git", "-C", str(root), "worktree", "list", "--porcelain"], capture_output=True, text=True, check=True, timeout=30).stdout
        roots = [root, *map(Path, re.findall(r"^worktree (.+)$", trees, re.M))]
        paths = worth_reading(pr_status.repo_transcripts(roots, args.days), wanted, about)
        rows, ties = chat_facts(paths, wanted, root, project, project, profile, about)
        rows, twin = once(rows)
        ties = sorted({(n, twin[said], at) for n, said, at in ties})
        counts.update(chats=len(paths), said=sum(r["kind"] == "said" for r in rows), replied=sum(r["kind"] == "replied" for r in rows),
                      stayed=sum(r["words"].startswith("[kept on ") for r in rows), tied=len(ties), about_not_found=sorted({n for n, _ in about} - {n for n, _, _ in ties}))
        if not args.dry:
            counts["new_words"] = write(profile, rows, db.login_for(profile, "hook"))
    if does("asked"):
        rows = asked_facts(root, project, wanted)
        counts["asked"] = len(rows)
        if not args.dry:
            write(profile, rows, login)
    if given and does("picks"):
        rows = pick_facts(given, heads, project, ties)
        counts["picks"], counts["no_pick"] = sum(r["kind"] == "pick" for r in rows), sorted(set(heads) - {p["pr"] for p in given["picks"]})
        if not args.dry:
            write(profile, rows, login)
    print(json.dumps(counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
