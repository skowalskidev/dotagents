#!/usr/bin/env python3
"""Every open pull request of his in one answer, from the raw facts in the config database: which to merge, what each other one waits for,
which choice is his, which to close. No chat is opened and nobody writes a state: this program works it out from the facts each time.

  overview.py                                    print the answer for the chat and write the page behind it
  overview.py pick <n> merge|wait|close|his --member "<what a member gets>" --why "<why>" [--holds "<the one thing>"] [--until 21:15]
              [--rank money|member|inside]
              [--answered-at <exact pasted input ISO timestamp, including date and timezone>] (wait only; display acknowledgement)
              [--ask "<question>" --option "<reply words> = <what it does>" ... --ours "<reply words>"] [--look "<name> = <picture>" ...] [--head <sha>]
                                                 the recommendation of the lead who owns the pull request, for its newest commit
  overview.py about <id of his message> <n> ...  his message was about these, though he named no number (ids: the page, behind each message)
  overview.py github                             read the open ones from GitHub now (the queue does it after each of its own reads)

First what he can answer now: a pick to merge, to close or `his`, and what a reply of ours asked him in a chat (bin/overview_live.py). What a chat asked
stands until he writes about it or its lead picks `wait` or a newer `his` choice. A merge pick with `--holds` asks him while tests, a second look or the join of main are left,
never while a build, a change of his or new pictures are. A question about a look stands there only with its picture (`--look "<name> = <picture>"`, two at
most): one file that shows today's screen and every option side by side; without it the lead owes the picture. The texts of a pick speak to him: "you".
Then what he answered already, then the rest.
Inside a group: what buyers pay for, then what members see, then our own tools (`--rank`). A time in it is a lead's guess, and says so.
One that changes a screen says whether its pictures and video show the newest version of that screen, and is asked as a merge only when
both do. When main changed one of its screens since, they are called older than today's app: that is told and holds nothing up, new ones come
once, after his merge word. An order of his stands either way. Which files are screens: SCREEN, or `screens` (one pattern) in the project's registry entry.

Facts: `config.pr` (what GitHub said) and `config.fact` (what he typed, the answers, our questions, picks), supabase/migrations/0016_facts.sql.
In a folder of a work profile: the pull requests of that profile alone. Anywhere else: those of every profile set up on this machine.
A database that gives no answer within 2.5 s: the last answer stands in, with its time, and a new one is fetched behind it.
"""
import argparse
import concurrent.futures
import datetime as dt
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_file  # noqa: E402
import boundaries  # noqa: E402
import config_db as db  # noqa: E402
import host_platform  # noqa: E402

LIMIT_S = 2.5
LINE = 200  # one line of a pick: longer is no longer read on a phone
OLD_READ_S = 20 * 60
ZONE = dt.timezone(dt.timedelta(hours=7))  # his, as in bin/reply_watch.py: a server runs on UTC
FACTS = uuid.uuid5(uuid.NAMESPACE_URL, "config.fact")
RANKS = ("money", "member", "inside")  # the order inside a group
GROUPS = (("merge", "Merge"), ("his", "Your choice"), ("close", "Close"), ("wait", "Wait for one thing"))
QUESTIONS = ("merge", "his", "close")  # what he can answer now
# A question about a look: he answers it from one picture that shows today's screen and every option side by side, never from words.
A_LOOK = re.compile(r"\b(?:re)?designs?\b|\blayouts?\b|\bmock-?ups?\b|\bvariants?\b|\blooks? (?:right|good|better|best|like)\b|\bwhich (?:look|screen|picture|version)\b", re.I)
IMAGE = (b"\x89PNG", b"\xff\xd8\xff", b"RIFF", b"GIF8")  # how the file of a picture begins; a film names its kind at byte 4
NO_PICTURE = "its picture: today's screen and every option side by side"
COMPARES = re.compile(r"\b(?:before|after|today|side by side|compar\w+|main and|options?|designs?)\b", re.I)
OTHER_SIZE = re.compile(r"\b320\b|\bsmall|\bdesktop\b|\bdark\b|\bwebkit\b", re.I)
# A merge can be asked while tests, a second look or the join of main are left. While one of these is left he would answer about another version.
UNBUILT = re.compile(r"\b(?:pictures?|videos?|screenshots?|sizes?|(?:re)?buil[dt]\w*|chang\w+|fix\w*|repairs?|designs?|copy|texts?)\b", re.I)
NOT_TO_HIM = re.compile(r"\b(?:Simon|[Hh]e|[Hh]im|[Hh]is|Orchestrator|SHIP|gate PASS)\b")
READ = """select coalesce(json_agg(config.overview(p.project)::jsonb || jsonb_build_object('merged_numbers',
  (select coalesce(json_agg(number), '[]') from config.pr m where m.project = p.project and m.state = 'MERGED'))), '[]')
  from (select distinct project from config.pr where state = 'OPEN') p"""
PICTURE = re.compile(r'!\[([^\]]*)\]\((https://[^)\s]+)\)|<img\b[^>]*?\bsrc="(https://[^"]+)"[^>]*', re.I)
VIDEO = re.compile(r"^\s*https://github\.com/user-attachments/assets/\S+\s*$|https://[^\s)\"'>]+\.(?:mp4|mov|webm)\b|<video\b", re.I | re.M)
SCREEN = r"\.(?:tsx|jsx|vue|svelte|css|scss|html|swift|kt|xib|storyboard|strings|xcstrings)$|(?:^|/)(?:locales?|i18n|ui-text)/"  # a project's own: `screens` in its registry entry
NO_SCREEN = re.compile(r"(?:^|/)design/|Tests?(?:/|\.\w+$)")  # beside native_reach.NO_SCREEN
KINDS = ((r"\.(?:swift|kt|xib|storyboard)$", "the phone app"), (r"\.s?css$", "the styling"), (r"strings$|(?:^|/)(?:locales?|i18n|ui-text)/", "the wording"), ("", "a page"))
OURS = re.compile(r"https://(?:github\.com/(?:user-attachments/|[^/]+/[^/]+/(?:assets|blob|raw)/)|(?:user-images|raw|private-user-images)\.githubusercontent\.com/)")


# ------------------------------------------------------------------ what GitHub says
def plain(text):
    """One line without Markdown, for a table cell or a title."""
    text = re.sub(r"<br\s*/?>", " · ", PICTURE.sub("", text or ""), flags=re.I)
    text = re.sub(r"\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)", r"\1", re.sub(r"</?[a-z][^>]*>", "", text, flags=re.I))
    return " ".join(re.sub(r"\*\*|__|`", "", text).replace("\\|", "|").split())


def of_body(body):
    """{before_after: [{what, before, after, why}], pictures: [{url, name}]} of a pull request's text."""
    rows, lines = [], (body or "").replace("\r", "").split("\n")
    cells = lambda line: [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]  # noqa: E731
    for at, line in enumerate(lines[:-1]):
        head = [plain(c).lower() for c in cells(line)]
        if not line.lstrip().startswith("|") or "after" not in head or "before" not in head or not re.fullmatch(r"\s*\|[-:| ]+", lines[at + 1]):
            continue
        place = {name: head.index(name) for name in ("before", "after", "why") if name in head}
        for row in lines[at + 2:]:
            if not row.lstrip().startswith("|") or len(rows) == 6:
                break
            got = cells(row)
            rows.append({"what": plain(got[0])[:600], **{k: plain(got[i])[:600] for k, i in place.items() if i < len(got)}})
        break
    alt = lambda m: m[1] or html.unescape(next(iter(re.findall(r'\balt="([^"]*)"', m[0])), ""))  # noqa: E731
    pictures = [{"url": u, "name": textwrap.shorten(plain(alt(m)), 90, placeholder=" …")} for m in PICTURE.finditer(body or "") if OURS.match(u := m[2] or m[3])]
    return {"before_after": rows, "pictures": pictures[:8]}


def shots_of(body):
    """{pictures: {found, names}, video: {found, names}}: how many a text shows, and every commit-like word beside them, those of its own section
    first, then those of the other half's: one evidence set stands for one version. A Screenshots section that says `AFTER is <sha>` means that one."""
    text = (body or "").replace("\r", "")
    parts = re.split(r"(?m)^(?=## )", text)
    names = lambda head: sorted({n for part in parts if re.match(rf"## .*(?:{head})", part, re.I)  # noqa: E731
                                 for n in re.findall(r"\b[0-9a-f]{7,40}\b", re.sub(r"https?://\S+", "", part))})
    stills, runs = names("screenshot|picture"), names("verification run|video")
    stills = [n for n in stills if re.search(rf"\bafter\b[^\n.|]{{0,25}}\b{n}\b", text, re.I)] or stills
    return {"pictures": {"found": sum(bool(OURS.match(m[2] or m[3])) for m in PICTURE.finditer(text)), "names": [stills, runs]},
            "video": {"found": len(VIDEO.findall(text)), "names": [runs, stills]}}


def screen_rule(repo):
    """Whether a file is one a person sees: the project's own rule, else the usual endings."""
    import monitoring_only
    import native_reach
    rule = re.compile(((monitoring_only.project_manifest(repo)[0] or {}).get("screens") or SCREEN))
    return lambda path: rule.search(path) and not native_reach.NO_SCREEN.search(path) and not NO_SCREEN.search(path)


def moved_on_main(root, commit, files):
    """How many of these files the default branch changed since it and `commit` parted; None when git here can't say."""
    git = lambda *args: subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=20)  # noqa: E731
    base = git("merge-base", commit, "origin/HEAD").stdout.strip()
    got = git("diff", "--name-only", "--no-renames", "-z", base, "origin/HEAD") if base else None
    return len(set(files) & set(got.stdout.split("\0"))) if got and not got.returncode else None


def screens_of(route, repo, prs, root=None):
    """{number: the raw facts its pictures are judged by}, for those that change a screen. `behind` counts the commits after one, 0 is the head.

    Asked for all of them together, never one by one: files and commits (100 a page), then the newest change of each screen file. GitHub knows no
    files of a commit, only the commits of a file, and is slow at it (14 s for 174 files on 30 Dec 2026), so that is asked only where the pictures
    name an older commit. A merge of main is no change of ours."""
    owner, name = repo.split("/")
    ask = lambda parts: route.graphql(f"query {{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{{' '.join(parts)}}}}}", timeout=60)["data"]["repository"]  # noqa: E731
    shows, files, own, page = screen_rule(repo), {}, {}, {p["number"]: None for p in prs}
    while page:
        got = ask([f"p{n}:pullRequest(number:{n}){{files(first:100,after:{json.dumps(at)}){{nodes{{path}} pageInfo{{hasNextPage endCursor}}}} "
                   "commits(last:100){nodes{commit{oid}}}}" for n, at in page.items()])
        for n in list(page):
            pull = got[f"p{n}"]
            files.setdefault(n, []).extend(f["path"] for f in pull["files"]["nodes"] if shows(f["path"]))
            own[n] = {c["commit"]["oid"]: behind for behind, c in enumerate(reversed(pull["commits"]["nodes"]))}
            page[n] = pull["files"]["pageInfo"]["endCursor"]
            if not pull["files"]["pageInfo"]["hasNextPage"]:
                del page[n]
    out = {}
    for p in prs:
        n = p["number"]
        ours = lambda names: {name: behind for name in names for oid, behind in own[n].items() if oid.startswith(name)}  # noqa: B023, E731
        if files[n]:
            out[n] = {"files": files[n][:12], "count": len(files[n]), "newest": None, **{
                half: {"found": shot["found"], "commits": next(filter(None, map(ours, shot["names"])), {})} for half, shot in p["shots"].items()}}
            for half in ("pictures", "video"):
                if root and (named := out[n][half]["commits"]) and out[n][half]["found"]:
                    out[n][half]["moved"] = moved_on_main(root, min(named, key=named.get), files[n])
    older = [n for n, s in out.items() if any(s[half]["found"] and s[half]["commits"] and min(s[half]["commits"].values()) for half in ("pictures", "video"))]
    changes_of = lambda n: " ".join(f"f{i}:history(first:20,path:{json.dumps(path)}){{nodes{{oid committedDate parents(first:2){{totalCount}}}}}}"  # noqa: E731
                                    for i, path in enumerate(files[n]))
    try:
        got = ask([f"p{n}:object(oid:{json.dumps(next(iter(own[n])))}){{... on Commit{{{changes_of(n)}}}}}" for n in older]) if older else {}
        for n in older:
            changes = [(own[n][c["oid"]], c, path) for i, path in enumerate(files[n]) for c in got[f"p{n}"][f"f{i}"]["nodes"]
                       if c["oid"] in own[n] and c["parents"]["totalCount"] < 2]
            if changes:
                behind, commit, path = min(changes, key=lambda change: change[0])
                out[n]["newest"] = {"commit": commit["oid"], "behind": behind, "at": commit["committedDate"], "file": path}
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError):  # the rest of the reading goes out all the same
        out.update({n: {"unread": True} for n in older})
    return out


def rows_of(prs, seen_at, profile, screens=None):
    """The rows for `config.pr` from one read of the open list. A text that names another profile's work goes without those names."""
    import pr_status
    import record_sync
    def clean(value):
        if isinstance(value, str):
            value = boundaries.without_other(value, profile)
            return "" if record_sync.private(json.dumps(value)) else value
        return [clean(v) for v in value] if isinstance(value, list) else {k: v if k == "url" else clean(v) for k, v in value.items()}
    out = []
    for p in prs:
        checks = p.get("statusCheckRollup") or []
        red = [] if p.get("baseFailureChecks") else sorted({c.get("name") or c.get("context") or "" for c in pr_status.failed_checks(p)})
        running = any((c.get("status") or "COMPLETED") != "COMPLETED" or c.get("state") in ("PENDING", "EXPECTED") for c in checks)
        seen = (screens or {}).get(p["number"])
        if seen and "files" in seen:  # its commits stay as they are: to `clean` they look like keys
            seen = {**seen, "files": clean(seen["files"]), "newest": seen["newest"] and {**seen["newest"], "file": clean(seen["newest"]["file"])}}
        out.append({"number": p["number"], "state": p.get("state") or "OPEN", "head": p["headRefOid"], "seen_at": seen_at, "data": {
            "url": p["url"], "draft": bool(p.get("isDraft")), "conflict": p.get("mergeStateStatus") == "DIRTY", "landing": p.get("landing"), "effect": p.get("effect"), "screens": seen,
            "reviewCurrent": p.get('reviewCurrent'),
            "checks": {"state": "red" if red else "running" if running else "green" if checks else "none", "red": red},
            **clean({"title": p.get("title") or "", "before_after": p.get("before_after") or [], "pictures": p.get("pictures") or []})}})
    return out


def put(profile, project, rows, whole=False):
    import record_sync
    said = db.query(profile, db.login_for(profile), f"select config.pr_put({db.literal(project)}, {db.literal(record_sync.me())}, "
                    f"{db.literal(json.dumps(rows, ensure_ascii=False))}::jsonb, {'true' if whole else 'false'});", 30)
    return said


def send_prs(root, held):
    """Writes one good read of the open list (the queue's own cache). One the list lacks is read by its number: merged, closed or another's."""
    import guarded_rollback
    if not held.get("ok") or not held.get("repo"):
        raise ValueError("GitHub gave no complete list")
    profile, project = db.profile_here(root), held["repo"].lower()
    route = guarded_rollback.github(root, "github.read")
    import ship_evidence
    ship_evidence.annotate(root, held['repo'], held['prs'], route)
    screens = screens_of(route, held["repo"], held["prs"], root)
    stamp = lambda at: dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()  # noqa: E731
    said = put(profile, project, rows_of(held["prs"], stamp(held["read_at"]), profile, screens), whole=True)
    gone = []
    if said["left"]:
        import pr_status
        pulls = pr_status.by_number(route, held["repo"], said["left"])
        gone = [{"number": p["number"], "state": p["state"], "head": p["headRefOid"], "seen_at": stamp(held["read_at"]), "data": {"url": p["url"], "title": ""}} for p in pulls if p["state"] != "OPEN"]
        others = [p for p in pulls if p["state"] == "OPEN"]  # opened by a bot of ours or a teammate: `pick` took it in
        rows = gone + (rows_of(others, stamp(held["read_at"]), profile, screens_of(route, held["repo"], others, root)) if others else [])
        if rows:
            put(profile, project, rows)
    return {"open": len(held["prs"]), "changed": said["changed"], "left": len(gone)}


def share(root):
    """Called after each good read of the open list: sends it in the background. Never raises, never waits."""
    try:
        if not db.of_a_test() and db.profile_here(root) in db.services().sections():
            subprocess.Popen(host_platform.apart([sys.executable, str(Path(__file__).resolve()), "github", "--kept", "--root", str(root)]), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:  # noqa: BLE001, S110 - side work: the next read sends it again
        pass


# ------------------------------------------------------------------ the one read
def buffer(profile):
    return db.private(db.waiting_room(profile), "overview") / "last.json"


def fetch(profile, limit_s=LIMIT_S, include_history=True):
    if not include_history:
        return db.query(profile, db.login_for(profile), READ + ";", limit_s)
    try:
        previous = json.loads(buffer(profile).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = []
    # created_at, rather than the message's time, also catches late hook uploads. An inclusive cursor deduplicates ties by UUID.
    cursor = max((a.get("history_cursor") or "1970-01-01T00:00:00Z" for a in previous), default="1970-01-01T00:00:00Z")
    query = f"""select json_build_object('overview', ({READ}), 'open_asks', (
      select coalesce(json_agg(json_build_object('at', said_at, 'session', session, 'words', words)), '[]') from config.ask_open
      where said_at >= (date_trunc('day', now() at time zone 'Asia/Bangkok') at time zone 'Asia/Bangkok')), 'facts', (
      select coalesce(json_agg(json_build_object('id', id, 'kind', kind, 'project', project, 'at', at,
        'created_at', created_at, 'prs', prs, 'session', session, 'words', words, 'to', reply_to, 'data', data)
        order by created_at, id), '[]') from config.fact
      where created_at >= {db.literal(cursor)}::timestamptz and
        (kind in ('said', 'replied', 'about') or kind = 'work' and data ? 'answer_to' and data ? 'answer_id')));"""
    got = db.query(profile, db.login_for(profile), query, limit_s)
    answers = merge_history(got["overview"], previous, got["facts"])
    for answer in answers:
        answer.setdefault("history", {})["open_asks"] = got.get("open_asks") or []
    atomic_file.write_text(buffer(profile), json.dumps(answers), mode=0o600)
    return answers


def merge_history(current, previous, facts):
    """Merge only newly uploaded facts into the private read cache. No transcript text is copied into Git."""
    histories = {a["project"]: dict(a.get("history") or {}) for a in previous}
    for answer in current:
        histories.setdefault(answer["project"], {})
    indexed = {(project, key): {r["id"]: r for r in history.get(key) or []}
               for project, history in histories.items() for key in ("said", "replied", "links", "about")}
    cursor = max([a.get("history_cursor") or "1970-01-01T00:00:00Z" for a in previous] +
                 [f["created_at"] for f in facts] + ["1970-01-01T00:00:00Z"])
    for fact in facts:
        history = histories.setdefault(fact["project"], {})
        kind, data = fact["kind"], fact.get("data") or {}
        key = "links" if kind == "work" else kind
        rows = indexed.setdefault((fact["project"], key), {})
        row = ({"id": fact["id"], "question": data["answer_to"], "answer": data["answer_id"], "at": fact["at"]} if kind == "work" else
               {"id": fact["id"], "said": fact["to"], "prs": fact["prs"]} if kind == "about" else
               {**{k: fact[k] for k in ("id", "at", "words", "session", "prs", "to")},
                **({"final": data.get("final", True), "to": data.get("question") or fact["to"]} if kind == "replied" else {}),
                **({"replaces": data["replaces"]} if data.get("replaces") else {})})
        rows[fact["id"]] = row
    for (project, key), rows in indexed.items():
        histories[project][key] = list(rows.values())
    for history in histories.values():
        for key in ("said", "replied", "links", "about"):
            history.setdefault(key, [])
    projects = {a["project"]: a for a in current}
    for project, history in histories.items():
        projects.setdefault(project, {"project": project, "at": cursor, "prs": []})["history"] = history
    return [{**a, "history_cursor": cursor} for a in projects.values()]


def read(profile, include_history=True):
    """(answers, why the database gave none now or ""). Then the answers are the last ones kept here, None when there are none."""
    try:
        return fetch(profile, include_history=include_history), ""
    except (db.Away, db.Refused) as why:
        try:
            cached = json.loads(buffer(profile).read_text(encoding="utf-8"))
            return ([{k: v for k, v in a.items() if k != "history"} for a in cached] if not include_history else cached), str(why)
        except (OSError, ValueError):
            return None, str(why)


def profiles_for(cwd):
    here, all_here = db.profile_here(cwd), db.services().sections()
    return [here] if boundaries.profiles()[here]["class"] == "work" else [here, *(p for p in all_here if p != here)] if here in all_here else all_here


# ------------------------------------------------------------------ what the reader works out
def when(text):
    text = re.sub(r"\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), str(text).replace("Z", "+00:00"))  # the Mac's own Python reads 3 or 6 digits
    return dt.datetime.fromisoformat(text)


def clock(at, now):
    at, now = at.astimezone(ZONE), now.astimezone(ZONE)
    return at.strftime("%H:%M") if at.date() == now.date() else f"{at.day} {at:%b %H:%M}"


def stop(text):
    text = str(text).strip()
    return text if text.endswith((".", "?", "!")) else text + "."


def his_words(answer, number):
    """[(message, its answer or None)] about this pull request, oldest first: he named it, a lead tied it to it, or it answers our question on it."""
    tied = {a["said"] for a in answer.get("about") or [] if number in a["prs"]}
    questions = answer.get("asked") or []
    replies = {q["reply"] for q in questions if q["reply"] and number in q["prs"] and not any(o["reply"] == q["reply"] and set(o["prs"]) - {number} for o in questions)}
    told = {r["to"]: r for r in answer.get("replied") or []}
    out = {}
    for s in answer.get("said") or []:
        if number in s["prs"] or s["id"] in tied or s["reply_to"] in replies:
            key = s["at"], s["words"]  # a resumed chat holds a copy of his older messages
            out[key] = s, told.get(s["id"]) or out.get(key, (0, None))[1]
    return list(out.values())


def dictated(said):
    """Whether this message of his arrived as pasted text (bin/overview_live.py marks it): it gives no yes and answers no question."""
    import obligations
    return said["words"].startswith(obligations.DICTATED)


def answer_time(text):
    """An explicit source instant, never a time of day guessed from today's date."""
    if not re.fullmatch(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", text):
        raise ValueError("--answered-at needs the exact source timestamp including date, seconds and timezone")
    return when(text)


def acknowledged(answer, number, text, before):
    """Display evidence only: the lead selected a real PR-linked paste with an actual reply.
    No interpretation of its text supplies an order, consent or a decision."""
    source_at = answer_time(text)
    if not isinstance(answer, dict):
        raise ValueError("--answered-at needs the existing project overview")
    words = his_words(answer, number)
    sources = [(s, reply) for s, reply in words if when(s["at"]) == source_at]
    if len(sources) != 1:
        raise ValueError("--answered-at must match one prior pasted input for this PR")
    source, reply = sources[0]
    if not dictated(source) or not reply or not source_at < when(reply["at"]) <= before:
        raise ValueError("--answered-at needs a prior pasted input and its linked reply, not the lead's words")
    if any(when(s["at"]) > source_at for s, _ in words):
        raise ValueError("--answered-at was reset by newer input for this PR; the lead must recheck")
    if any(number in q["prs"] and when(q["at"]) > source_at for q in answer.get("asked") or []):
        raise ValueError("--answered-at was reset by a newer choice for this PR")
    if any(p["pr"] == number and p["data"]["pick"] == "his" and when(p["at"]) > source_at for p in answer.get("picks") or []):
        raise ValueError("--answered-at was reset by a newer lead choice for this PR")
    return source


def merged_dependency(answer, holds):
    """Clear only a whole dependency phrase backed by this project's verified merged state."""
    match = re.fullmatch(r"#([1-9]\d*)(?: goes (?:in )?first|, which goes first)?[.]?", holds.strip(), re.I)
    return int(match[1]) if match and int(match[1]) in (answer.get("merged_numbers") or []) else None


def ordered(words, number, pasted=False):
    """When he last ordered this merge in his own words, or None: a later hold of his takes it back. Read from what he typed, each time: a
    pasted message orders nothing, and can still hold. With PASTED one counts too: only to say on the list that he answered."""
    import obligations
    import typed_messages
    at = None
    for said, _ in words:
        if (pasted or not dictated(said)) and typed_messages.explicit_order(said["words"].removeprefix(obligations.DICTATED), str(number)):
            at = when(said["at"])
        elif at and typed_messages.holds(said["words"], str(number)):
            at = None
    return at


def opens(look):
    """Whether the picture behind a link is there: a file on this machine is opened, and what stands in the text of a pull request GitHub showed us."""
    if look.startswith("https://"):
        return True
    try:
        with open(Path(look).expanduser(), "rb") as file:
            start = file.read(12)
    except OSError:
        return False
    return start.startswith(IMAGE) or start[4:8] == b"ftyp"


def meant(reply, number, whole):
    """Whether he gave these reply words in his own order: `B for 3454`, `3454, silent please`, or `B` alone under the question."""
    rest = re.sub(rf"#?\b{number}\b", "", reply).strip().lower()
    if not rest or rest == reply.lower() or re.fullmatch(r"merge|close", rest):
        return False
    parts = [part for part in re.split(r"(?<=\?)|[,;!\n]|\.(?=\s|$)", whole) if "?" not in part]
    named = [part for part in parts if re.search(rf"\b{number}\b", part)] or (parts if len(whole.split()) <= 4 else [])
    for part in named:
        flat = " ".join(re.sub(rf"#?\b{number}\b|[:\"'`]", " ", part).lower().split())
        if len(rest) == 1 and rest in "ai":  # words of their own
            if re.search(rf"\b(?:option|design|version|variant) {rest}\b|^{rest}(?: for| please)?$", flat):
                return True
        elif re.search(rf"(?<!\bnot )(?<!n't )(?<!\w){re.escape(rest)}(?!\w)", flat):
            return True
    return False


def chosen(one, words, since):
    """(his message, the reply words in it) when he answered this question after SINCE: it holds the words of one reply and of no other. A paste
    counts when it is reply words and nothing else, as our line for all picks is. For the list alone: no order comes from here."""
    import obligations
    import typed_messages
    for said, _ in reversed(words):
        if when(said["at"]) <= since:
            return None
        whole = said["words"].removeprefix(obligations.DICTATED)
        parts = [part for part in re.split(r"(?<=[?!;\n])|\.(?=\s|$)", whole) if part.strip(" ;\n")]
        text, got = "\n".join(typed_messages._flat(part) for part in parts if "?" not in part), []  # what he asks us answers nothing
        for reply in (o["reply"] for o in one["options"]):
            verb = re.fullmatch(r"(merge|close) #?(\d+)", reply.lower())
            if re.search(rf"(?<!\bnot )(?<!n't )\b{verb[1]}\b(?:[\s,&#\d]|\band\b)*\b{verb[2]}\b" if verb else rf"(?<!\w){re.escape(typed_messages._flat(reply))}(?!\w)" + (r"(?=\s*(?:$|[,;.!\n]|please|and\b))" if re.search(r" [ai]$", reply.lower()) else ""), text):
                got.append(reply)
        got = got or [o["reply"] for o in one["options"] if meant(o["reply"], one["number"], whole)]
        bare = all(re.search(r"\d", part) and len(re.findall(r"[a-z']+", part.lower())) <= 4 for part in parts)
        if len(got) == 1 and (bare or not dictated(said)) and (not got[0].startswith("merge ") or typed_messages.explicit_order(whole, got[0].split()[1].lstrip("#"))):
            return said, got[0]
    return None


def trouble(pr, ordered=False):
    """The one thing GitHub itself names against a merge, or "". A conflict with main is one only once it has his word: it is joined then."""
    data = pr["data"]
    red = data["checks"]["red"]
    if data["conflict"] and ordered:
        return "main to be joined: they conflict"
    return f"a fix for the check {red[0]}" + (f" and {len(red) - 1} more" if red[1:] else "") if red else ""


def by_itself(pr):
    """What GitHub does next with a pull request that merges without us, or "": a red check or a conflict stops that, and then it is ours. One in the
    queue had every check it needs green before it got there, so a red one beside them stops nothing."""
    landing = pr["data"].get("landing")
    if pr["data"]["conflict"] or landing != "queued" and trouble(pr):
        return ""
    return {"queued": "it is in the merge queue and goes in by itself", "armed": "it merges by itself when its checks are green"}.get(landing, "")


def shown(data, now):
    """(what its pictures and video show, in words, what of them a merge still needs or ""); nothing to say without a changed screen."""
    screens = data.get("screens")
    if not screens:
        return "", ""
    if screens.get("unread"):
        return "Its pictures could not be read this time.", "our next read of its pictures and video"
    newest, is_ = screens["newest"], {}
    for half in ("pictures", "video"):
        found, at = screens[half]["found"], screens[half]["commits"].values()
        is_[half] = "none" if not found else "unnamed" if not at else "old" if min(at) and newest and min(at) > newest["behind"] else "passed" if screens[half].get("moved") else "new"
    words = []
    for state, form in (("new", "{} of the newest version"), ("passed", "{} older than today's app"), ("old", "old {}"), ("unnamed", "{} that name no version"), ("none", "no {}")):
        some = [half for half in is_ if is_[half] == state]
        if some:
            words.append(form.format((" or " if state == "none" else " and ").join(some)))
            if state == "old":
                words[-1] += f" ({next(kind for rule, kind in KINDS if re.search(rule, newest['file']))} changed after, {clock(when(newest['at']), now)})"
            if state == "passed":
                many = max(screens[half]["moved"] for half in some)
                words[-1] += f" ({many} screen{'s' if many > 1 else ''} changed on main)"
    text = ", ".join(words)
    left = " and ".join(half for half in is_ if is_[half] not in ("new", "passed"))
    return stop(text[0].upper() + text[1:]), left and f"{left} of the newest version"


def item(answer, pr, now):
    """One pull request with its group and the one thing it waits for, from the facts alone."""
    number, data = pr["number"], pr["data"]
    pick = next((p for p in answer.get("picks") or [] if p["pr"] == number), None)
    words = his_words(answer, number)
    out = {"number": number, "url": data["url"], "title": re.sub(r"^\s*\[[^\]]+\]\s*", "", data["title"]), "data": data, "words": words, "holds": "", "until": None,
           "old": False, "by": "", "options": [], "ours": "", "ask": "", "at": "", "alone": False, "ordered": False, "look": [], "effect": data.get("effect") or 0}
    out["rank"] = RANKS.index((pick or {"data": {}})["data"].get("rank") or ("money" if out["effect"] else "member"))
    out["shown"], stale = shown(data, now)
    last = [q for q in answer.get("asked") or [] if number in q["prs"]][-1:]
    # A newer his pick replaces the entire older chat choice; a newer chat question still stands.
    asked = [q for q in last if not pick or when(q["at"]) > when(pick["at"]) or pick["data"]["pick"] not in ("wait", "his") and not any(when(s["at"]) > when(q["at"]) for s, _ in words)]
    if not pick:
        row = next(iter(data["before_after"]), {})
        out.update(member=stop(out["title"]), why=stop(row.get("why") or "its text gives no reason"), alone=True, group="wait")
        bad = trouble(pr) or stale
        if bad:
            out["holds"] = bad
        elif data["conflict"]:
            out["holds"] = "a lead's look. Our guess: merge, it joins on your word"
        elif data["checks"]["state"] == "running":
            out["holds"] = "its checks, running now. Our guess: merge once they are green"
        else:
            out["holds"] = "a lead's look. Our guess: merge, because nothing conflicts and " + (
                "its checks are green" if data["checks"]["state"] == "green" else "no check is red")
    else:
        said = pick["data"]
        out.update(member=stop(said["member"]), why=stop(said["why"]), at=pick["at"], by=pick["by"], old=said["head"] != pr["head"], holds=said.get("holds") or "",
                   until=when(said["until"]) if said.get("until") else None, ask=said.get("ask") or "", look=said.get("look") or [], options=said.get("options") or [], ours=said.get("ours") or "",
                   group={"merge": "merge", "close": "close", "his": "his"}.get(said["pick"], "wait"))
        if out["group"] == "merge":
            # A lead that names what is left (`--holds`) asks him ahead of it: the last tests run while he answers.
            bad = "" if out["holds"] else "our second look: a newer commit came after we said merge" if out["old"] else trouble(pr) or stale
            if bad:
                out.update(group="wait", holds=bad, until=None)
            out["old"] = False
        elif out["group"] == "wait":
            out["holds"] = out["holds"] or trouble(pr) or "our next look"
    github = by_itself(pr)
    if github and out["group"] in ("merge", "wait"):
        out.update(group="wait", holds=f"GitHub alone: {github}", until=None, old=False, alone=True)
    elif data.get("landing") and out["group"] in ("merge", "wait"):
        out.update(group="wait", holds=f"us, GitHub can't merge it yet. Left: {trouble(pr, True)}", alone=False)
    newer_close = bool(asked and pick and pick["data"]["pick"] == "close" and when(pick["at"]) > when(asked[0]["at"]))
    if asked and not newer_close:
        q, does = asked[0], {o["reply"]: o["effect"] for o in out["options"]}
        options = [{"reply": o["reply"], "effect": o["effect"] or does.get(o["reply"]) or ""} for o in q["data"].get("options") or []]
        if len(out["options"]) > len(options) and out["ours"] == q["data"].get("pick"):
            options = out["options"]
        if q["data"].get("look") and out["holds"] == stale:  # the chat linked the picture he decides from
            out["holds"] = ""
        out.update(group="his", ask=q["words"], options=options, ours=q["data"].get("pick") or next((o["reply"] for o in options if o["reply"] == out["ours"]), ""), why=stop(q["data"].get("why") or out["why"]), old=False, at=q["at"], look=pick and when(pick["at"]) > when(q["at"]) and out["look"] or q["data"].get("look") or out["look"],
                   holds=out["holds"] if pick and out["group"] in ("merge", "wait") else "")
    if out["group"] in ("merge", "close"):
        out.update(ask="Merge it?" if out["group"] == "merge" else "Close it?", ours=f"{out['group']} {number}", options=[{"reply": f"{out['group']} {number}", "effect": ""}])
    if out["group"] in QUESTIONS and out["at"]:
        merges, closes = (out["ours"].startswith(verb) for verb in ("merge ", "close "))
        if out["look"]:
            missing = "" if all(opens(one["url"]) for one in out["look"]) else NO_PICTURE
        elif merges:
            missing = stale
        elif not closes and re.search(r"\bold pictures\b", out["shown"], re.I):
            missing = "pictures of the newest version"
        else:
            missing = NO_PICTURE if A_LOOK.search(" ".join([out["ask"], *(o["effect"] for o in out["options"])])) and not closes else "" if closes or not data.get("screens") or data["pictures"] else "its pictures"
        if merges and UNBUILT.search(out["holds"]):
            out.update(group="wait", old=False)
        elif missing:
            out.update(group="wait", holds=missing, until=None, old=False)
    if out["group"] in QUESTIONS and out["at"]:
        answered = chosen(out, words, when(out["at"]))
        unread = [s for s, told in words if when(s["at"]) > when(out["at"]) and not told]
        if answered:
            out.update(group="wait", ordered=True, alone=True, until=None, holds=f"us, you {'pasted' if dictated(answered[0]) else 'said'} `{answered[1]}` at {clock(when(answered[0]['at']), now)}")
        elif unread:
            out.update(group="wait", holds=f"our answer to what you wrote at {clock(when(unread[-1]['at']), now)}", until=None, old=False)
    order = ordered(words, number)
    # Reopen presentation only when his newer doubt was followed by an actual fresh decision question.
    # ordered() and every execution/approval guard still see the original order unchanged.
    reopened = bool(order and asked and when(asked[0]["at"]) > order and
                    any(order < when(s["at"]) < when(asked[0]["at"]) for s, _ in words))
    if order and not reopened:
        left = trouble(pr, True) or ("" if out["group"] == "merge" or not pick or
                                     pick["data"]["pick"] == "wait" and merged_dependency(answer, pick["data"].get("holds") or "") else pick["data"].get("holds") or "")
        said_at = f"you said merge at {clock(order, now)}"
        out.update(group="wait", ordered=True, ask="", options=[], old=False, until=None if github else out["until"], alone=bool(github) or not out["until"],
                   holds=f"GitHub alone, {said_at}: {github}" if github else f"us, {said_at}" + (f". Left: {left}" if left else ""))
    if pick and pick["data"]["pick"] == "wait" and (dependency := merged_dependency(answer, pick["data"].get("holds") or "")):
        # The dependency is over, not the lead's job. Keep independently observed holds.
        recheck = f"our lead to recheck after #{dependency} merged"
        if out["holds"] == pick["data"]["holds"]:
            independent = trouble(pr, True) or stale
            out.update(holds=f"{independent}. {recheck}" if independent else recheck, until=None, alone=True)
        else:
            out["holds"] += f". {recheck}"
        out["until"] = None  # The old dependency estimate says nothing about the lead's next look.
    if pick and pick["data"]["pick"] == "wait" and pick["data"].get("answered_at"):
        try:
            source = acknowledged(answer, number, pick["data"]["answered_at"], when(pick["at"]))
        except ValueError:
            pass  # Missing or superseded evidence leaves the ordinary display intact.
        else:
            out.update(group="wait", display_answered=True, answered_at=source["at"], ask="", ours="", options=[], old=False,
                       holds=f"us, you pasted an answer at {clock(when(source['at']), now)}. Left: {out['holds']}")
    out["late"] = bool(out["until"] and out["until"] < now)
    import ship_evidence
    newer_material_ask = any(when(s['at']) > when(pr['seen_at']) and ship_evidence.material_request(s.get('words') or '') for s, _ in words)
    if newer_material_ask and not out['ordered'] and (out['group'] == 'merge' or out['ours'].startswith('merge ')):
        out.update(group='wait', ours='', ask='', options=[], holds='our refresh after your newer requested change')
    if not out['ordered'] and (out['group'] == 'merge' or out['ours'].startswith('merge ')) and data.get('reviewCurrent') != []:
        out.update(group='wait', ours='', ask='', options=[],
                   holds='our refresh of the hosted review proof' if data.get('reviewCurrent') else 'our read of the hosted review version')
    return out


def groups(answer, now):
    """{group: [item]}: every open pull request in exactly one."""
    out = {key: [] for key, _ in GROUPS}
    for pr in answer.get("prs") or []:
        one = item(answer, pr, now)
        out[one["group"]].append(one)
    far = now + dt.timedelta(days=9999)
    for key, some in out.items():
        some.sort(key=(lambda i: (not (i["ordered"] or i.get("display_answered")), i["rank"], i["until"] or far, -i["number"])) if key == "wait" else (lambda i: (i["rank"], -i["effect"], i["at"], i["number"])))
    return out


# ------------------------------------------------------------------ the answer for the chat
def about_time(one, now, mark=", a guess"):
    return f", was due {clock(one['until'], now)} and is late" if one["late"] else f", ~{clock(one['until'], now)}{mark}" if one["until"] else ""


def question(one, now):
    """All he needs to answer: the question and what a member gets, our pick and the other replies, then the reason and the picture."""
    does = {o["reply"]: o["effect"].rstrip(".") for o in one["options"]}
    say = lambda reply: f"`{reply}`" + (f" = {does[reply]}" if does.get(reply) else "")  # noqa: E731
    others = [f" {'Or' if n or one['ours'] else 'Say'} {say(reply)}." for n, reply in enumerate(r for r in does if r != one["ours"])]
    merge = one["ours"].startswith("merge ")
    left = f" Before it goes in: {one['holds'].rstrip('.')}{about_time(one, now)}." if one["holds"] and merge else "" if one["group"] != "merge" else \
        " It takes in main on your word." if one["data"]["conflict"] else "" if one["data"]["checks"]["state"] == "green" else " Its checks run after your word."
    # Two at most, the comparison first; the rest are in the pull request.
    seen = (one["look"] or sorted(one["data"]["pictures"], key=lambda p: (not COMPARES.search(p["name"]), bool(OTHER_SIZE.search(p["name"])))))[:2]
    look = " See it: " + ", ".join(f"[{re.sub(r'[][]', '', p['name']).rstrip('.') or 'a picture without a name'}]({p['url']})" for p in seen) + "." if seen else ""
    return (f"**{stop(one['ask']) if one['ask'] else 'Which one?'}** {one['member']}\n  " + (f"Our pick: {say(one['ours'])}." if one["ours"] else "We have no pick yet.") + "".join(others)
            + f"\n  Why: {one['why']}{look}{left}")


def line(one, now):
    """One pull request whole, for the page."""
    asks = one["group"] in QUESTIONS
    text = question(one, now) if asks else f"{one['member']} Why: {one['why']} **Waits for** {one['holds'].rstrip('.')}{'' if one['alone'] else about_time(one, now) or ', no time yet'}."
    # Beside a question only what is wrong with the pictures he shall decide from.
    quiet = asks and (one["look"] or not one["ours"].startswith("merge ") or re.fullmatch(r"[^,]* of the newest version\.", one["shown"]))
    return f"- [#{one['number']}]({one['url']}) {text}" + (f" {one['shown']}" if one["shown"] and not quiet else "") + (" (Said before its newest commit.)" if one["old"] else "")


def conversations(answers, now):
    """Every proven human message, today first in Bangkok, with separate actual replies. Links only attribute existing words."""
    import obligations
    out, seen = [], set()
    for project in answers:
        history = project.get("history") or {}
        replies = history.get("replied") or []
        links = history.get("links") or []
        replaced = {r["replaces"]: r["id"] for r in [*(history.get("said") or []), *replies] if r.get("replaces") and r["replaces"] != r["id"]}
        canonical_ids = {}
        def canonical(ident):
            if ident in canonical_ids:
                return canonical_ids[ident]
            original = ident
            seen_ids = set()
            while ident in replaced and ident not in seen_ids:
                seen_ids.add(ident)
                ident = replaced[ident]
            if ident not in seen_ids:
                for old in seen_ids:
                    canonical_ids[old] = ident
                canonical_ids[original] = ident
            return ident
        links_by_answer, links_by_question = {}, {}
        for link in links:
            answer_id, question_id = canonical(link["answer"]), canonical(link["question"])
            links_by_answer.setdefault(answer_id, []).append(link["question"])
            links_by_question.setdefault(question_id, set()).add(answer_id)
        explicit = set(links_by_answer)
        reply_sources = {r["id"]: r for r in replies}
        linked_replies = {}
        questions_by_answer = {}
        for question_id, answer_ids in links_by_question.items():
            for answer_id in answer_ids:
                questions_by_answer.setdefault(answer_id, []).append(question_id)
        for r in replies:
            for question_id in questions_by_answer.get(r["id"], []):
                linked_replies.setdefault(question_id, []).append(r)
        reply_refs = {r["id"]: display_prs(r["words"]) for r in replies}
        by_question = {}
        for reply_ in replies:
            if reply_["id"] in replaced:
                continue
            source, visited = reply_, set()
            while not source.get("to") and source.get("replaces") in reply_sources and source["id"] not in visited:
                visited.add(source["id"])
                source = reply_sources[source["replaces"]]
            targets = links_by_answer[reply_["id"]] if reply_["id"] in explicit else [source.get("to")]
            for target in targets:
                by_question.setdefault(canonical(target), []).append(reply_)
        open_prs = {p["number"] for p in project.get("prs") or []}
        open_asks = history.get("open_asks") or []
        open_ids = {canonical(a) for a in open_asks if isinstance(a, str)}
        open_messages = {(a.get("session"), when(a["at"]), a["words"]) for a in open_asks if isinstance(a, dict)}
        originals = {s["id"]: s for s in history.get("said") or []}
        subjects = {}
        for source in originals.values():
            subjects.setdefault(canonical(source["id"]), set()).update(set(source.get("prs") or []) | display_prs(source["words"]))
        for about in [*(history.get("about") or []), *(project.get("about") or [])]:
            subjects.setdefault(canonical(about["said"]), set()).update(about["prs"])
        delayed = {}
        for r in replies:
            if r["id"] in replaced or not r.get("final", True) or status_answer(r["words"]) or r["words"].startswith("[kept on "):
                continue
            target = canonical(r.get("to"))
            target_subjects = subjects.get(target, set())
            for number in reply_refs[r["id"]]:
                if target in originals and number not in target_subjects:
                    continue  # A direct answer to another subject cannot answer this question by mentioning its PR.
                if len(r["words"].strip()) < 400 and number not in target_subjects:
                    continue  # Only delayed fallback has a size floor; short direct/shared human answers remain valid.
                bucket = delayed.setdefault(number, {})
                session, at = r.get("session"), when(r["at"])
                previous = bucket.get(session)
                if previous is None or at > previous[0]:
                    bucket[session] = at, r
        for said in history.get("said") or []:
            if said["id"] in replaced:
                continue
            words = said["words"].removeprefix(obligations.DICTATED)
            if not display_human(words):
                continue
            key = said["id"]
            if key in seen:
                continue
            seen.add(key)
            # Display-only recovery inherits original ties. Explicit PR references here never reach the order parser.
            named = display_prs(words)
            subject_prs = subjects.get(key, set()) | named
            attached = list(by_question.get(key, []))
            # Explicit links remain the lead's correction even when the reply contains no PR number.
            tied_ids = links_by_question.get(key, set())
            attached += linked_replies.get(key, [])
            told = sorted({(message_time(r["at"]), r["words"].strip()): r for r in attached}.values(), key=lambda r: (when(r["at"]), r.get("id") or ""))
            candidates = [r for r in told if r.get("final", True) and not status_answer(r["words"]) and not r["words"].startswith("[kept on ") and
                          (not subject_prs or not reply_refs[r["id"]] or subject_prs & reply_refs[r["id"]] or r["id"] in tied_ids)]
            latest = next(iter(reversed(candidates)), None)
            if latest is None:
                fallback = [candidate[1] for number in subject_prs
                            if (candidate := delayed.get(number, {}).get(said.get("session"))) and candidate[0] > when(said["at"])]
                latest = max(fallback, key=lambda r: when(r["at"]), default=None)
                if latest and latest not in told:
                    told.append(latest)
                    told.sort(key=lambda r: when(r["at"]))
            subject_open = bool((subjects.get(key, set()) | named) & open_prs or key in open_ids or
                                (said.get("session"), when(said["at"]), words) in open_messages)
            out.append({"question": {**said, "words": words}, "answers": told, "project": project["project"],
                        "subject_open": subject_open, "latest_answer": latest, "state": "answered" if latest else "open"})
    return sorted(out, key=lambda row: (-when(row["question"]["at"]).astimezone(ZONE).date().toordinal(),
                                       when(row["question"]["at"]), row["question"]["id"]))


def display_human(words):
    """Presentation of hook-proven said facts has no length cap. Authorization parsers keep their own limits."""
    import human_record
    import pr_status
    import typed_messages
    return bool(words.strip() and typed_messages.own_text(words) and not pr_status.BRIEF_MARKERS.search(words)
                and not pr_status.AGENT_OPENING.match(words) and not pr_status._reports_a_result(words)
                and not human_record.is_brief(words, native=False)
                and not words.lstrip().startswith(("# AGENTS.md", "<environment_context", "<INSTRUCTIONS", "SESSION WAKE [")))


def display_prs(words):
    """Exact PR references for display only. Image counters and bare numbers are not PRs."""
    body = re.sub(r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)", "", words, flags=re.S)
    body = "\n".join(line for line in body.splitlines() if not re.match(r"\s*(?:[|│┃┌└├┬┴┼─]|>)", line))
    body = re.sub(r"\[Image\s*#?\d+\]", "", body, flags=re.I)
    return {int(n) for n in re.findall(r"(?:/pull/|(?<![\w/])#|\bPR\s*#?)(\d+)\b", body, re.I)}


def message_time(at):
    """The legacy fact identity is second-granularity; preserve text to distinguish real parts within a second."""
    return when(at).astimezone(dt.timezone.utc).replace(microsecond=0)


def status_answer(words):
    """A generated inventory is history, never a fresh answer to every PR it happens to name."""
    marked = any(mark in words for mark in ("**Questions and answers:", "/overview/", "For all our picks at once, say:",
                                            "**Not for you yet**", "Before and after, pictures, reasons, your words and the answers:"))
    table = len(re.findall(r"(?m)^\s*\|.+\|\s*$", words)) >= 3
    commands = len(re.findall(r"\b(?:merge|close)\s+#?\d+", words, re.I)) >= 3
    numbers = set(re.findall(r"(?:/pull/|(?<![\w/])#|\bPR\s*#?)(\d+)\b", words, re.I))
    return marked or table and commands and len(numbers) >= 3


def verbatim(text):
    """A fence longer than any fence in the text: preserve whitespace, Markdown and literal delimiters."""
    fence = "~" * max(3, 1 + max((len(m[0]) for m in re.finditer(r"~+", text)), default=0))
    return fence + "text\n" + text + "\n" + fence


def history_reply(answers, now, page="", *, rows=None):
    rows, out, grouped = conversations(answers, now) if rows is None else rows, [], {}
    today = now.astimezone(ZONE).date()
    shown = 0
    for row in rows:
        question = row["question"]
        if when(question["at"]).astimezone(ZONE).date() != today or not row["subject_open"]:
            continue
        words = question["words"].strip()
        # Commands remain on the complete page, along with closed subjects and earlier days.
        if re.fullmatch(r"/[\w:-]+(?:\s+[^?]*)?|(?:merge|close|hold)\s+#?\d+(?:[\s,;#\d]|and)*[.!]?|"
                        r"(?:\$\s*)?(?:python3?|git|bash|zsh|node|npm|pnpm|yarn|rg|cat|hc)\s+[^?]+", words, re.I):
            continue
        final = row["latest_answer"]
        key = (message_time(final["at"]), final["words"].strip()) if final else ("open", question["id"])
        group = grouped.setdefault(key, {"questions": [], "answer": final})
        group["questions"].append(row)
        shown += 1
    if grouped:
        out += ["", "**Questions and answers: today (Bangkok), still-open subjects**", ""]
    for group in grouped.values():
        for row in group["questions"]:
            question = row["question"]
            out += [f"**Question · {clock(when(question['at']), now)} · {row['state']}**", verbatim(question["words"])]
        final = group["answer"]
        out += ([f"**Answer · {clock(when(final['at']), now)}**", verbatim(final["words"])] if final else ["**Answer:** No final answer is linked yet."])
        out.append("")
    more_today = sum(when(row["question"]["at"]).astimezone(ZONE).date() == today for row in rows) - shown
    if rows:
        out.append(f"{more_today} more of today and all earlier days: " + (f"[the page]({page}#history)." if page else "the complete history page."))
    return "\n".join(out)


def reply(answers, now, page="", away="", *, rows=None):
    """What stands in the chat: what he can answer now, a line that gives all our picks, what he ordered, then the rest, each open one once."""
    out = []
    for answer in answers:
        if not answer.get("prs"):
            continue
        got = groups(answer, now)
        asks = sorted((one for key in QUESTIONS for one in got[key]), key=lambda one: (not one["ours"].startswith("merge "), one["ours"].startswith("close ")))
        told, rest = [i for i in got["wait"] if i["ordered"] or i.get("display_answered")], [i for i in got["wait"] if not (i["ordered"] or i.get("display_answered"))]
        seen = min((when(p["seen_at"]) for p in answer.get("prs") or []), default=now)
        old = (now - seen).total_seconds() > OLD_READ_S
        link = lambda one: f"[#{one['number']}]({one['url']})"  # noqa: E731
        out += [f"**{len(asks) or 'No'} pull request{'s' * (len(asks) != 1)} for you to answer" + (f" in {answer['project']}" if len(answers) > 1 else "") + ".** "
                + f"{len(told)} you answered already, {len(rest)} wait for us. GitHub was read at {clock(seen, now)}" + (", so newer changes are missing." if old else "."), "",
                *(line(one, now) for one in asks)]
        picks = [one["ours"] for one in asks if one["ours"]]
        if picks:
            merges, closes = ([p.split()[1].lstrip("#") for p in picks if re.fullmatch(rf"{verb} #?\d+", p)] for verb in ("merge", "close"))
            rest_of = [p for p in picks if not re.fullmatch(r"(?:merge|close) #?\d+", p)]
            # "say" stands before it because bin/typed_messages.py takes a long line of ours for his only when we asked him to say it.
            out += ["", "For all our picks at once, say:", "```", "; ".join([f"{verb} {', '.join(some)}" for verb, some in (("merge", merges), ("close", closes)) if some] + rest_of), "```"]
        if told:
            out += ["", "**You answered, nothing needed:** " + ", ".join(link(i) + (f" (source {clock(when(i['answered_at']), now)})" if i.get("answered_at") else "") + (f" ~{clock(i['until'], now)}" if i["until"] and not i["late"] else "") for i in told) + "."]
        if rest:
            out += ["", "**Not for you yet** (times are guesses)", *(f"- {link(i)} {i['member'].rstrip('.')}: {i['holds'].rstrip('.')}{'' if i['alone'] else about_time(i, now, '')}." for i in rest)]
        out.append("")
    if away:
        at = min((when(a["at"]) for a in answers), default=now)
        out.append(f"The database did not answer in time, so this is how it stood at {clock(at, now)}. A new read runs now: ask again in a minute.")
    if page:
        out.append(f"Before and after, pictures, reasons, your words and the answers: [the page]({page})")
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    history = history_reply(answers, now, page, rows=rows)
    if not any(a.get("prs") for a in answers):
        text = ("Open pull requests could not be verified.\n" if away else "No pull request of yours is open in the database.\n") + text
    return text + "\n" + history + ("\n" if not history else "")


# ------------------------------------------------------------------ the page behind it
STYLE = """:root{color-scheme:light dark}body{font:16px/1.45 system-ui;max-width:820px;margin:24px auto;padding:0 16px;overflow-wrap:anywhere}h2{margin-top:36px}
article{border-top:1px solid #8886;padding:14px 0}h3{margin:0 0 6px}.t{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
td,th{border:1px solid #8886;padding:6px;vertical-align:top;text-align:left;min-width:90px}blockquote{margin:12px 0 4px;padding-left:12px;border-left:3px solid #8b5cf6;white-space:pre-wrap}
.a{white-space:pre-wrap;margin:4px 0 12px 15px}@media(max-width:600px){table,tbody,tr,td{display:block}tr:first-child{display:none}
tr{border:1px solid #8886;margin:8px 0;padding:4px 8px}td{border:0;padding:3px 0}td:not(:first-child)::before{content:attr(data-k)': ';opacity:.7}td:first-child{font-weight:600}td:empty{display:none}}small{opacity:.7}code{background:#8883;padding:1px 4px;border-radius:4px}nav a{margin-right:14px}"""


def article(one, now, with_words=True):
    e = html.escape
    ticks = lambda text: re.sub(r"\[([^\]\n]+)\]\((https://[^)\s]+)\)", r"<a href='\2'>\1</a>",  # noqa: E731
                                re.sub(r"`([^`\n]+)`", r"<code>\1</code>", re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", e(text))))
    out = [f"<article id=pr{one['number']}><h3><a href='{e(one['url'], True)}'>#{one['number']}</a> {e(one['title'])}</h3>",
           f"<p>{ticks(line(one, now).partition(') ')[2])}</p>"]
    rows = one["data"]["before_after"]
    if rows:
        out.append("<div class=t><table><tr><th>What<th>Before<th>After<th>Why</tr>" + "".join(
            "<tr>" + "".join(f"<td data-k={k.title()}>{e(r.get(k) or '')}</td>" for k in ("what", "before", "after", "why")) + "</tr>" for r in rows) + "</table></div>")
    else:
        out.append("<p><small>Its text has no before and after table.</small></p>")
    pictures = one["data"]["pictures"]
    out += [f"<p><a href='{e(p['url'], True)}'><img src='{e(p['url'], True)}' alt='{e(p['name'], True)}' style='max-width:100%'></a></p>" for p in one["look"] if not p["url"].startswith("https://")]
    out.append("<p>" + (" ".join(f"<a href='{e(p['url'], True)}'>{e(p['name'] or f'Picture {n}')}</a> " for n, p in enumerate(pictures, 1))
                        if pictures else "<small>No picture in its text.</small>") + "</p>")
    if not with_words:
        return "\n".join(out) + "</article>"
    for said, told in one["words"]:
        out.append(f"<blockquote><small title='{e(said['id'], True)}'>You, {clock(when(said['at']), now)}</small>\n{e(said['words'])}</blockquote>")
        if not told:
            out.append("<p class=a><small>No answer found.</small></p>")
        elif len(told["words"]) > 900:
            out.append(f"<details class=a><summary>Answer: {e(plain(told['words'])[:300])}…</summary>{ticks(told['words'])}</details>")
        else:
            out.append(f"<div class=a>Answer: {ticks(told['words'])}</div>")
    if not one["words"]:
        out.append("<p><small>No message of yours names it.</small></p>")
    return "\n".join(out) + "</article>"


def page(answers, now, *, rows=None):
    out = [f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Open pull requests</title><style>{STYLE}</style>",
           f"<h1>Open pull requests, {clock(now, now)}</h1><p>Your words stand here whole when you named the number or a lead tied them to it.</p>"]
    for answer in answers:
        got = groups(answer, now)
        name = html.escape(answer["project"])
        out.append((f"<h2>{name}</h2>" if len(answers) > 1 else "") + "<nav>" + "".join(f"<a href='#{name}-{k}'>{t} ({len(got[k])})</a>" for k, t in GROUPS if got[k]) + "</nav>")
        for key, title in GROUPS:
            if got[key]:
                out += [f"<h2 id='{name}-{key}'>{title}</h2>", *(article(one, now, with_words=not bool(answer.get('history') or answer.get('hide_history'))) for one in got[key])]
    out.append("<h2 id=history>Complete questions and answers</h2>")
    emitted = {}
    for row in conversations(answers, now) if rows is None else rows:
        question = row["question"]
        out += [f"<h2 id='question-{html.escape(question['id'], quote=True)}'>Question, {clock(when(question['at']), now)} ({row['state']})</h2>",
                f"<pre style='white-space:pre-wrap'>{html.escape(question['words'])}</pre>"]
        for index, told in enumerate(row["answers"], 1):
            key = message_time(told["at"]), told["words"].strip()
            anchor = "answer-" + (told.get("id") or str(uuid.uuid5(FACTS, str(key))))
            if key in emitted:
                out.append(f"<p>Answer {index}: <a href='#{html.escape(emitted[key], quote=True)}'>shared answer above</a></p>")
                continue
            emitted[key] = anchor
            out += [f"<h3 id='{html.escape(anchor, quote=True)}'>Answer {index}, {clock(when(told['at']), now)}</h3>",
                    f"<pre style='white-space:pre-wrap'>{html.escape(told['words'])}</pre>"]
    return "\n".join(out)


def page_file(profiles):
    base = Path(os.environ.get("CONFIG_DB_STATE") or Path.home() / ".local/state/agents")
    (base / "overview").mkdir(parents=True, exist_ok=True, mode=0o700)
    return base / "overview" / f"{'-'.join(profiles)}.html"


def local_overlay(answers, cwd, now, *, session=None, path=None):
    """Recover only this native session for display in memory. Never upload or cache its recovered text."""
    import copy
    import human_record
    import overview_live as live
    import record_sync
    sid = session or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
    if not sid or not re.fullmatch(r"[A-Za-z0-9_-]{6,100}", sid):
        return answers
    profile, project = db.profile_here(cwd), record_sync.project(cwd)
    if path is None:
        # Exact session filenames only. Never discover or replay sibling chats at status time.
        claude = boundaries.own_chats() / re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve())) / f"{sid}.jsonl"
        path = str(claude) if claude.is_file() else human_record.transcript_for(sid, "")
    if not path or not Path(path).is_file():
        return answers
    verified = False
    with Path(path).open(encoding="utf-8") as stream:
        size = 0
        for _ in range(32):
            line = stream.readline(256 * 1024)
            size += len(line)
            if not line or size > 1024 * 1024:
                break
            try:
                row = json.loads(line)
            except ValueError:
                continue
            native = row.get("payload") or {}
            identity = native.get("id") if row.get("type") == "session_meta" else row.get("sessionId")
            folder = native.get("cwd") if row.get("type") == "session_meta" else row.get("cwd")
            if identity == sid and folder:
                # Both native session and project/profile must match. Billing provider is not a service boundary.
                verified = db.profile_here(folder) == profile and record_sync.project(folder) == project
                break
    if not verified:
        return answers
    # The complete page survives midnight. history_reply alone limits the compact chat to today.
    said, replies, _, _ = live.read(str(path), 0, replay=True, indexed=True)
    display = getattr(said, "display", {})
    if not display:
        return answers
    import functools
    @functools.lru_cache(maxsize=512)
    def safe(text):
        return local_display_safe(text, profile)
    copied = copy.deepcopy(answers)
    target = next((a for a in copied if a["project"] == project), None)
    if target is None:
        target = {"project": project, "at": now.isoformat(), "prs": []}
        copied.append(target)
    history = target.setdefault("history", {})
    questions = history.setdefault("said", [])
    actual = history.setdefault("replied", [])
    prior = {(s.get("session"), message_time(s["at"])): s for s in questions}
    question_at = {}
    for at, words in display.items():
        if not safe(words):
            continue
        original = prior.get((sid, message_time(at.isoformat())))
        original_id = original["id"] if original else live.ident(sid, at, "said")
        own = str(uuid.uuid5(FACTS, f"{original_id}|local-display|{words}"))
        questions.append({"id": own, "at": at.isoformat(), "session": sid, "words": words, "prs": [], "replaces": original_id})
        question_at[at] = own
    prior_replies = {}
    for r in actual:
        if r.get("session") == sid:
            prior_replies.setdefault(message_time(r["at"]), []).append(r)
    cutoffs = set(getattr(replies, "boundaries", set())) | set(display)
    first = min(question_at, default=None)
    # Direct human windows survive leading nonhuman context. A later peer input ends the window after the first assistant text.
    humans = sorted(display)
    boundaries_ = sorted(cutoffs - set(display))
    human_index = boundary_index = 0
    first_reply, stopped = None, False
    end = now + dt.timedelta(seconds=1)
    # Both replay streams are chronological. Walk each once, including unsafe input
    # boundaries so filtered questions never donate their replies to an earlier one.
    for at, words in replies:
        while human_index + 1 < len(humans) and humans[human_index + 1] <= at:
            human_index += 1
            first_reply, stopped = None, False
        while boundary_index < len(boundaries_) and boundaries_[boundary_index] <= at:
            if first_reply is not None and boundaries_[boundary_index] > first_reply:
                stopped = True
            boundary_index += 1
        human = humans[human_index]
        to = None
        if human < at < end:
            if first_reply is None:
                first_reply = at
            if not stopped:
                to = question_at.get(human)
        if not first or at <= first:
            continue
        final = at in replies.completed
        matching = [r for r in prior_replies.get(message_time(at.isoformat()), []) if
                    r["words"].strip() == words.strip() or final and
                    re.fullmatch(r"\[kept on [^:\]\n]+: looks like a key or names other work\]", r["words"])]
        # An unknown generic response stays unlinked. Exact PR references may be matched by the display reader later.
        if not to and not display_prs(words) and not matching:
            continue
        if not safe(words):
            continue
        own = live.reply_ident(sid, at, words)
        if matching:
            # The old writer copied one final onto several human inputs. Recover all of those links, not just one dictionary winner.
            for previous in matching:
                corrected = str(uuid.uuid5(FACTS, f"{previous['id']}|local-reply|{own}"))
                actual.append({"id": corrected, "at": at.isoformat(), "session": sid, "words": words,
                               "to": previous.get("to") or to, "final": final, "replaces": previous["id"]})
        else:
            actual.append({"id": own, "at": at.isoformat(), "session": sid, "words": words, "to": to, "final": final})
    return copied


def local_display_safe(words, profile):
    """Only verified local display disambiguates the ordinary adjective. Original secret/code checks still run first."""
    import record_sync
    from data_broker import without_sign_in_codes
    encoded = json.dumps(words, ensure_ascii=False)
    if without_sign_in_codes(words) != words:
        return False
    filtering_copy = re.sub(r"\ba personal code\b", "a code", words)
    if filtering_copy == words:
        return not record_sync.private(encoded, profile) and not boundaries.names_other(words, profile)
    return (not record_sync.private(encoded, None) and not boundaries.names_other(filtering_copy, profile)
            and not record_sync.private(json.dumps(filtering_copy, ensure_ascii=False), profile))


def show(cwd, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    wanted = profiles_for(cwd)
    if not wanted:
        raise db.Away("no database is set up on this machine: config_db_setup.py setup <profile>")
    here = db.profile_here(cwd)
    with concurrent.futures.ThreadPoolExecutor(len(wanted)) as many:
        got = dict(zip(wanted, many.map(lambda profile: read(profile, include_history=profile == here), wanted)))
    answers = [{**{k: v for k, v in a.items() if k != "history" or profile == here}, **({"hide_history": True} if profile != here else {})}
               for profile, (some, _) in got.items() for a in some or []]
    away = "; ".join(f"{p}: {why}" for p, (_, why) in got.items() if why)
    lost = [p for p, (some, _) in got.items() if some is None]
    if lost and not answers:
        raise db.Away(f"no answer and none kept here ({away})")
    try:
        answers = local_overlay(answers, cwd, now)
    except (OSError, ValueError, KeyError, TypeError):
        pass  # Missing or unverified local evidence never changes the shared facts or an execution guard.
    if away and not db.of_a_test():
        subprocess.Popen(host_platform.apart([sys.executable, str(Path(__file__).resolve()), "fetch", "--root", str(cwd)]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    if not answers:
        lost = [p for p, (some, _) in got.items() if some is None]
        if lost:
            raise db.Away(f"no answer and none kept here ({away})")
        return "No pull request of yours is open in the database.\n"
    path = page_file(wanted)
    rows = conversations(answers, now)
    atomic_file.write_text(path, page(answers, now, rows=rows), mode=0o600)
    return reply(answers, now, str(path), away, rows=rows)


# ------------------------------------------------------------------ what a lead writes
def until(text, now=None):
    """`21:15` (the next one) or `2026-12-31 14:00` in his zone, or an ISO time with its own, as UTC."""
    now = (now or dt.datetime.now(ZONE)).astimezone(ZONE)
    if re.fullmatch(r"\d{1,2}:\d\d", text):
        at = now.replace(hour=int(text.split(":")[0]), minute=int(text.split(":")[1]), second=0, microsecond=0)
        at += dt.timedelta(days=at < now - dt.timedelta(hours=1))
    else:
        at = dt.datetime.fromisoformat(text)
        at = at if at.tzinfo else at.replace(tzinfo=ZONE)
    return at.astimezone(dt.timezone.utc).isoformat()


def pick_data(pick, member, why, head, holds="", until_at="", ask="", options=(), ours="", rank="", look=(), pictures=(), answered_at=""):
    """The body of a pick, or ValueError with what is missing or too long."""
    said = {"pick": pick, "member": member, "why": why, "head": head, "holds": holds, "until": until_at, "ask": ask, "ours": ours, "rank": rank, "look": look}
    if answered_at:
        answer_time(answered_at)
        if pick != "wait":
            raise ValueError("--answered-at is a display-only lead acknowledgement on a wait pick")
        said["answered_at"] = answered_at
    named = [(name.strip(), path.strip()) if path else ("", name.strip()) for name, _, path in (one.partition(" = ") for one in look)]
    look = [path for _, path in named]
    said["look"] = [{"name": name or ("today and every option" if pick == "his" else "before and after"), "url": path} for name, path in named]
    long = [k for k in ("member", "why", "holds", "ask") if len(said[k]) > LINE]
    if long:
        raise ValueError(f"{', '.join(long)}: at most {LINE} characters, it is one line on a phone")
    wrong = NOT_TO_HIM.search(" ".join([member, why, holds, ask, *options]))
    if wrong:
        raise ValueError(f"{wrong[0]!r}: he reads this himself. Write 'you', and a reason that means something to him")
    if pick == "merge" and UNBUILT.search(holds):
        raise ValueError(f"{UNBUILT.search(holds)[0]!r} is still left, so he would answer about another version: pick wait. merge --holds is for tests, a second look and the join of main")
    if len(named) > 1 and not all(name for name, _ in named):
        raise ValueError("--look: with two pictures each needs its name: '<name> = <picture>'")
    if pick == "wait" and not holds:
        raise ValueError("wait needs --holds: the one thing it waits for")
    if pick == "his" and not (ask and options):
        raise ValueError("his needs --ask with the question and an --option for each reply")
    if pick == "his" and not ours:
        raise ValueError("his needs --ours: the reply words we would pick, for he answers with a yes to it")
    if not all(path in pictures if path.startswith("https://") else Path(path).is_absolute() and opens(path) for path in look):
        raise ValueError("--look: no picture opens there. The full path of a picture on this machine, or the link of one that stands in the pull request's text")
    if pick == "his" and not look and A_LOOK.search(" ".join([ask, *options])):
        raise ValueError("a question about a look needs --look: one picture that shows today's screen and every option side by side")
    ways = []
    for option in options:
        words, eq, effect = option.partition(" = ")
        if not eq:
            raise ValueError(f"--option {option!r}: write '<reply words> = <what it does>'")
        ways.append({"reply": words.strip(), "effect": effect.strip()})
    if ours and ours not in [w["reply"] for w in ways]:
        raise ValueError("--ours names no --option")
    return {k: v for k, v in {**said, "options": ways}.items() if v}


def add(root, kind, prs, data=None, **more):
    """One fact of an agent, in the database of the folder's profile; it waits here while that is away."""
    import record_sync
    profile = db.profile_here(root)
    if record_sync.private(json.dumps(data or {}, ensure_ascii=False), profile):
        raise ValueError("this holds what looks like a key, or names work of another profile")
    session = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("HC_TERMINAL_ID") or ""
    return db.run("add", "fact", {"kind": kind, "at": dt.datetime.now(dt.timezone.utc).isoformat(), "project": record_sync.project(root),
                                  "prs": "{" + ",".join(str(int(n)) for n in prs) + "}", "session": session, "machine": record_sync.me(),
                                  "data": json.dumps(data or {}, ensure_ascii=False), **more}, profile=profile)


def newest_head(root, number):
    import record_sync
    profile = db.profile_here(root)
    rows = db.query(profile, db.login_for(profile), f"select coalesce(json_agg(head), '[]') from config.pr where project = {db.literal(record_sync.project(root))} and number = {int(number)};")
    return rows[0] if rows else take_in(root, number)


def take_in(root, number):
    """A pull request the list by author lacks (a bot of ours opened it) comes onto it with its first pick; each read of the list renews it."""
    import guarded_rollback
    import monitoring_only
    import pr_status
    repo, route = monitoring_only.origin_slug(root), guarded_rollback.github(root, "github.read")
    pulls = [p for p in pr_status.by_number(route, repo, [number]) if p["state"] == "OPEN"]
    if not pulls:
        raise ValueError(f"#{number} is not open")
    profile = db.profile_here(root)
    import ship_evidence
    ship_evidence.annotate(root, repo, pulls, route)
    put(profile, repo.lower(), rows_of(pulls, dt.datetime.now(dt.timezone.utc).isoformat(), profile, screens_of(route, repo, pulls, root)))
    return pulls[0]["headRefOid"]


def pictures_of(root, number):
    import record_sync
    profile = db.profile_here(root)
    return db.query(profile, db.login_for(profile), "select coalesce(json_agg(p ->> 'url'), '[]') from config.pr, jsonb_array_elements(data -> 'pictures') p "
                    f"where project = {db.literal(record_sync.project(root))} and number = {int(number)};")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="verb")
    sub.add_parser("fetch", help=argparse.SUPPRESS).add_argument("--root", default=argparse.SUPPRESS)
    github = sub.add_parser("github")
    github.add_argument("--kept", action="store_true", help="send the queue's last read; GitHub is asked for its pictures alone")
    pick = sub.add_parser("pick")
    pick.add_argument("number", type=int)
    pick.add_argument("pick", choices=["merge", "wait", "close", "his"])
    for name in ("--member", "--why"):
        pick.add_argument(name, required=True)
    for name in ("--holds", "--until", "--ask", "--ours", "--head", "--answered-at"):
        pick.add_argument(name, default="")
    for name in ("--option", "--look"):
        pick.add_argument(name, action="append", default=[])
    pick.add_argument("--rank", choices=RANKS, default="", help="its place in the group; without it: money with an Effect line in its text, else member")
    about = sub.add_parser("about")
    about.add_argument("said", type=uuid.UUID)
    about.add_argument("numbers", type=int, nargs="+")
    for one in (github, pick, about):
        one.add_argument("--root", default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        if args.verb is None:
            sys.stdout.write(show(root))
            return 0
        if args.verb == "fetch":
            for profile in profiles_for(root):
                fetch(profile, 60)
            return 0
        if args.verb == "github":
            import work_queue
            if not args.kept:
                work_queue.open_prs(root, timeout=90, fresh=True)
            import monitoring_only
            print(json.dumps({"ok": True, **send_prs(root, work_queue.read_pr_cache(root, monitoring_only.origin_slug(root)))}))
            return 0
        if args.verb == "pick":
            acknowledged_head = ""
            if args.answered_at:
                # Reuse the existing project overview, and validate before writing the lead's pick.
                if args.pick != "wait":
                    raise ValueError("--answered-at is only for wait")
                import record_sync
                profile = db.profile_here(root)
                source = db.query(profile, db.login_for(profile), f"select config.overview({db.literal(record_sync.project(root))});")
                acknowledged(source, args.number, args.answered_at, dt.datetime.now(dt.timezone.utc))
                row = next((p for p in source.get("prs") or [] if p["number"] == args.number), None)
                if not row:
                    raise ValueError("--answered-at needs an existing open PR pick")
                if not any(p["pr"] == args.number for p in source.get("picks") or []):
                    raise ValueError("--answered-at needs an existing lead pick")
                acknowledged_head = row["head"]
            if args.pick == 'merge' or args.ours.startswith('merge '):
                import ship_evidence
                import monitoring_only
                rows = ship_evidence.observe_current(str(root), monitoring_only.origin_slug(root), args.number, args.head)
                if rows:
                    raise ValueError(ship_evidence.refresh_reason(rows))
            code, said = add(root, "pick", [args.number], pick_data(args.pick, args.member, args.why, args.head or acknowledged_head or newest_head(root, args.number), args.holds,
                                                                  until(args.until) if args.until else "", args.ask, args.option, args.ours, args.rank, args.look,
                                                                  pictures_of(root, args.number) if any(path.startswith("https://") for path in args.look) else (), args.answered_at))
        else:
            code, said = add(root, "about", args.numbers, reply_to=str(args.said))
        said.pop("rows", None)
    except (ValueError, db.Wrong, db.Refused) as why:
        code, said = db.WRONG, {"ok": False, "wrong": str(why)}
    except db.Away as why:
        code, said = db.AWAY, {"ok": False, "away": str(why)}
    print(json.dumps(said, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
