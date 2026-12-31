#!/usr/bin/env python3
"""Every open pull request of his in one answer, from the raw facts in the config database: which to merge, what each other one waits for,
which choice is his, which to close. No chat is opened and nobody writes a state: this program works it out from the facts each time.

  overview.py                                    print the answer for the chat and write the page behind it
  overview.py pick <n> merge|wait|close|his --member "<what a member gets>" --why "<why>" [--holds "<the one thing>"] [--until 21:15]
              [--rank money|member|inside]
              [--ask "<question>" --option "<reply words> = <what it does>" ... --ours "<reply words>"] [--head <sha>]
                                                 the recommendation of the lead who owns the pull request, for its newest commit
  overview.py about <id of his message> <n> ...  his message was about these, though he named no number (ids: the page, behind each message)
  overview.py github                             read the open ones from GitHub now (the queue does it after each of its own reads)

Inside a group: what buyers pay for, then what members see, then our own tools (`--rank`). A time in it is a lead's guess, and says so.
One that changes a screen says whether its pictures and video show the newest version of that screen, and stands under Merge only when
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
GROUPS = (("merge", "Merge"), ("wait", "Wait for one thing"), ("his", "Your choice"), ("close", "Close"))
READ = "select coalesce(json_agg(config.overview(p.project)), '[]') from (select distinct project from config.pr where state = 'OPEN') p;"
PICTURE = re.compile(r'!\[([^\]]*)\]\((https://[^)\s]+)\)|<img\b[^>]*?\bsrc="(https://[^"]+)"', re.I)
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
    pictures = [{"url": u, "name": plain(m[1] or "")[:80]} for m in PICTURE.finditer(body or "") if OURS.match(u := m[2] or m[3])]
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
            "checks": {"state": "red" if red else "running" if running else "green" if checks else "none", "red": red},
            **clean({"title": p.get("title") or "", "before_after": p.get("before_after") or [], "pictures": p.get("pictures") or []})}})
    return out


def put(profile, project, rows, whole=False):
    import record_sync
    said = db.query(profile, db.login_for(profile), f"select config.pr_put({db.literal(project)}, {db.literal(record_sync.me())}, "
                    f"{db.literal(json.dumps(rows, ensure_ascii=False))}::jsonb, {'true' if whole else 'false'});", 30)
    return said


def send_prs(root, held):
    """Writes one good read of the open list (the queue's own cache). One that left the list is read once more: merged or closed."""
    import guarded_rollback
    if not held.get("ok") or not held.get("repo"):
        raise ValueError("GitHub gave no complete list")
    profile, project = db.profile_here(root), held["repo"].lower()
    route = guarded_rollback.github(root, "github.read")
    screens = screens_of(route, held["repo"], held["prs"], root)
    stamp = lambda at: dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()  # noqa: E731
    said = put(profile, project, rows_of(held["prs"], stamp(held["read_at"]), profile, screens), whole=True)
    gone = []
    if said["left"]:
        for number in said["left"]:
            pull = route(["api", f"repos/{held['repo']}/pulls/{int(number)}"])
            if pull.get("state") == "closed":
                gone.append({"number": number, "state": "MERGED" if pull.get("merged") else "CLOSED", "head": pull["head"]["sha"],
                             "seen_at": stamp(held["read_at"]), "data": {"url": pull["html_url"], "title": ""}})
        if gone:
            put(profile, project, gone)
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


def fetch(profile, limit_s=LIMIT_S):
    answers = db.query(profile, db.login_for(profile), READ, limit_s)
    atomic_file.write_text(buffer(profile), json.dumps(answers), mode=0o600)
    return answers


def read(profile):
    """(answers, why the database gave none now or ""). Then the answers are the last ones kept here, None when there are none."""
    try:
        return fetch(profile), ""
    except (db.Away, db.Refused) as why:
        try:
            return json.loads(buffer(profile).read_text(encoding="utf-8")), str(why)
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
    replies = {q["reply"] for q in answer.get("asked") or [] if q["reply"] and number in q["prs"]}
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


def ordered(words, number):
    """When he last ordered this merge in his own words, or None: a later hold of his takes it back. Read from what he typed, each time: a
    pasted message orders nothing, and can still hold."""
    import typed_messages
    at = None
    for said, _ in words:
        if not dictated(said) and typed_messages.explicit_order(said["words"], str(number)):
            at = when(said["at"])
        elif at and typed_messages.holds(said["words"], str(number)):
            at = None
    return at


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
           "old": False, "by": "", "options": [], "ours": "", "ask": "", "at": "", "alone": False, "ordered": False, "effect": data.get("effect") or 0}
    out["rank"] = RANKS.index((pick or {"data": {}})["data"].get("rank") or ("money" if out["effect"] else "member"))
    out["shown"], stale = shown(data, now)
    last = [q for q in answer.get("asked") or [] if number in q["prs"]][-1:]
    asked = [q for q in last if not any(when(s["at"]) > when(q["at"]) and not dictated(s) for s, _ in words) and (not pick or when(q["at"]) > when(pick["at"]))]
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
                   until=when(said["until"]) if said.get("until") else None, ask=said.get("ask") or "", options=said.get("options") or [], ours=said.get("ours") or "",
                   group={"merge": "merge", "close": "close", "his": "his"}.get(said["pick"], "wait"))
        if out["group"] == "merge":
            unread = [s for s, told in words if when(s["at"]) > when(pick["at"]) and not told]
            bad = "our second look: a newer commit came after we said merge" if out["old"] else trouble(pr) or (
                f"our answer to what you wrote at {clock(when(unread[-1]['at']), now)}" if unread else stale)
            if bad:
                out.update(group="wait", holds=bad, until=None, old=False)
        elif out["group"] == "wait":
            out["holds"] = out["holds"] or trouble(pr) or "our next look"
    github = by_itself(pr)
    if github and out["group"] in ("merge", "wait"):
        out.update(group="wait", holds=f"GitHub alone: {github}", until=None, old=False, alone=True)
    elif data.get("landing") and out["group"] in ("merge", "wait"):
        out.update(group="wait", holds=f"us, GitHub can't merge it yet. Left: {trouble(pr, True)}", alone=False)
    if asked:
        q = asked[0]
        out.update(group="his", ask=q["words"], options=q["data"].get("options") or [], ours=q["data"].get("pick") or "")
    order = ordered(words, number)
    if order:
        left = trouble(pr, True) or ("" if out["group"] == "merge" or not pick else pick["data"].get("holds") or "")
        said_at = f"you said merge at {clock(order, now)}"
        out.update(group="wait", ordered=True, ask="", options=[], old=False, until=None if github else out["until"], alone=bool(github) or not out["until"],
                   holds=f"GitHub alone, {said_at}: {github}" if github else f"us, {said_at}" + (f". Left: {left}" if left else ""))
    out["late"] = bool(out["until"] and out["until"] < now)
    return out


def groups(answer, now):
    """{group: [item]}: every open pull request in exactly one."""
    out = {key: [] for key, _ in GROUPS}
    for pr in answer.get("prs") or []:
        one = item(answer, pr, now)
        out[one["group"]].append(one)
    far = now + dt.timedelta(days=9999)
    for key, some in out.items():
        some.sort(key=(lambda i: (not i["ordered"], i["rank"], i["until"] or far, -i["number"])) if key == "wait" else (lambda i: (i["rank"], -i["effect"], i["at"], i["number"])))
    return out


# ------------------------------------------------------------------ the answer for the chat
def choice(one):
    ways = "; ".join(f"`{o['reply']}` = {o['effect']}" for o in one["options"])
    return (stop(one["ask"]) if one["ask"] else "") + (f" Say {ways}." if ways else "") + (f" We'd pick `{one['ours']}`." if one["ours"] else "")


def line(one, now):
    text = f"- [#{one['number']}]({one['url']}) {one['member']} Why: {one['why']}"
    if one["group"] == "wait":
        due = f", was due {clock(one['until'], now)} and is late" if one["late"] else f", ~{clock(one['until'], now)}, a guess" if one["until"] else ", no time yet"
        text += f" **Waits for** {one['holds'].rstrip('.')}{'' if one['alone'] else due}."
    elif one["group"] == "his":
        text += f" **You choose:** {choice(one)}" if one["ask"] or one["options"] else ""
    elif one["group"] == "close":
        text += f" Say `close #{one['number']}`."
    elif one["data"]["conflict"]:
        text += " Ready, tested here, joins on your word."
    elif one["data"]["checks"]["state"] != "green":
        text += " Its checks run after your word."
    return text + (f" {one['shown']}" if one["shown"] else "") + (" (Said before its newest commit.)" if one["old"] else "")


def reply(answers, now, page="", away=""):
    """What stands in the chat: every open pull request once, one line each, then one line to paste."""
    out = []
    for answer in answers:
        got = groups(answer, now)
        seen = min((when(p["seen_at"]) for p in answer.get("prs") or []), default=now)
        old = (now - seen).total_seconds() > OLD_READ_S
        count = sum(map(len, got.values()))
        out.append(f"**{count} open pull request{'s' * (count != 1)}" + (f" in {answer['project']}" if len(answers) > 1 else "") + ": "
                   + ", ".join(f"{len(got[k])} {w}" for k, w in (("merge", "to merge"), ("wait", "wait"), ("his", "your choice"), ("close", "to close"))) + ".** "
                   + f"GitHub was read at {clock(seen, now)}" + (", so newer changes are missing." if old else "."))
        for key, title in GROUPS:
            if got[key]:
                out += ["", f"**{title} ({len(got[key])})**", *(line(one, now) for one in got[key])]
        paste = ", ".join(f"#{one['number']}" for one in got["merge"])
        told = sum(one["ordered"] for one in got["wait"])
        out += ["", "To merge all that we recommend, paste:", "```", f"merge {paste}", "```", ""] if paste else ["", "Nothing new is ready to merge right now." + (f" The {told} you ordered stand first under wait." if told else ""), ""]
    if away:
        at = min((when(a["at"]) for a in answers), default=now)
        out.append(f"The database did not answer in time, so this is how it stood at {clock(at, now)}. A new read runs now: ask again in a minute.")
    if page:
        out.append(f"Before and after, pictures, your words and the answers: [the page]({page})")
    return "\n".join(out).strip() + "\n"


# ------------------------------------------------------------------ the page behind it
STYLE = """:root{color-scheme:light dark}body{font:16px/1.45 system-ui;max-width:820px;margin:24px auto;padding:0 16px;overflow-wrap:anywhere}h2{margin-top:36px}
article{border-top:1px solid #8886;padding:14px 0}h3{margin:0 0 6px}.t{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
td,th{border:1px solid #8886;padding:6px;vertical-align:top;text-align:left;min-width:90px}blockquote{margin:12px 0 4px;padding-left:12px;border-left:3px solid #8b5cf6;white-space:pre-wrap}
.a{white-space:pre-wrap;margin:4px 0 12px 15px}@media(max-width:600px){table,tbody,tr,td{display:block}tr:first-child{display:none}
tr{border:1px solid #8886;margin:8px 0;padding:4px 8px}td{border:0;padding:3px 0}td:not(:first-child)::before{content:attr(data-k)': ';opacity:.7}td:first-child{font-weight:600}td:empty{display:none}}small{opacity:.7}code{background:#8883;padding:1px 4px;border-radius:4px}nav a{margin-right:14px}"""


def article(one, now):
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
    out.append("<p>" + (" ".join(f"<a href='{e(p['url'], True)}'>{e(p['name'] or f'Picture {n}')}</a> " for n, p in enumerate(pictures, 1))
                        if pictures else "<small>No picture in its text.</small>") + "</p>")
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


def page(answers, now):
    out = [f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Open pull requests</title><style>{STYLE}</style>",
           f"<h1>Open pull requests, {clock(now, now)}</h1><p>Your words stand here whole when you named the number or a lead tied them to it.</p>"]
    for answer in answers:
        got = groups(answer, now)
        name = html.escape(answer["project"])
        out.append((f"<h2>{name}</h2>" if len(answers) > 1 else "") + "<nav>" + "".join(f"<a href='#{name}-{k}'>{t} ({len(got[k])})</a>" for k, t in GROUPS if got[k]) + "</nav>")
        for key, title in GROUPS:
            if got[key]:
                out += [f"<h2 id='{name}-{key}'>{title}</h2>", *(article(one, now) for one in got[key])]
    return "\n".join(out)


def page_file(profiles):
    base = Path(os.environ.get("CONFIG_DB_STATE") or Path.home() / ".local/state/agents")
    (base / "overview").mkdir(parents=True, exist_ok=True, mode=0o700)
    return base / "overview" / f"{'-'.join(profiles)}.html"


def show(cwd, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    wanted = profiles_for(cwd)
    if not wanted:
        raise db.Away("no database is set up on this machine: config_db_setup.py setup <profile>")
    with concurrent.futures.ThreadPoolExecutor(len(wanted)) as many:
        got = dict(zip(wanted, many.map(read, wanted)))
    answers = [a for some, _ in got.values() for a in some or []]
    away = "; ".join(f"{p}: {why}" for p, (_, why) in got.items() if why)
    if away and not db.of_a_test():
        subprocess.Popen(host_platform.apart([sys.executable, str(Path(__file__).resolve()), "fetch", "--root", str(cwd)]), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    if not answers:
        lost = [p for p, (some, _) in got.items() if some is None]
        if lost:
            raise db.Away(f"no answer and none kept here ({away})")
        return "No pull request of yours is open in the database.\n"
    path = page_file(wanted)
    atomic_file.write_text(path, page(answers, now), mode=0o600)
    return reply(answers, now, str(path), away)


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


def pick_data(pick, member, why, head, holds="", until_at="", ask="", options=(), ours="", rank=""):
    """The body of a pick, or ValueError with what is missing or too long."""
    said = {"pick": pick, "member": member, "why": why, "head": head, "holds": holds, "until": until_at, "ask": ask, "ours": ours, "rank": rank}
    long = [k for k in ("member", "why", "holds", "ask") if len(said[k]) > LINE]
    if long:
        raise ValueError(f"{', '.join(long)}: at most {LINE} characters, it is one line on a phone")
    if pick == "wait" and not holds:
        raise ValueError("wait needs --holds: the one thing it waits for")
    if pick == "his" and not (ask and options):
        raise ValueError("his needs --ask with the question and an --option for each reply")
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
    if not rows:
        raise ValueError(f"#{number} is not in the database yet: overview.py github, or name its commit with --head")
    return rows[0]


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
    for name in ("--holds", "--until", "--ask", "--ours", "--head"):
        pick.add_argument(name, default="")
    pick.add_argument("--option", action="append", default=[])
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
            code, said = add(root, "pick", [args.number], pick_data(args.pick, args.member, args.why, args.head or newest_head(root, args.number), args.holds,
                                                                  until(args.until) if args.until else "", args.ask, args.option, args.ours, args.rank))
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
